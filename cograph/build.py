"""build/refresh: snapshot -> compile entries -> libclang index -> SQLite, atomically swapped in.

Incremental: a TU is re-indexed when its front-end args changed or any file it includes changed content
(sha1), so header edits are caught. The DB is written as a copy under a lock and renamed when complete;
a DB marked incomplete is never reused.
"""
import datetime
import fcntl
import hashlib
import json
import multiprocessing
import os
import shutil
import sqlite3
import time

from . import __version__
from .clangidx import clang_version, find_libclang, index_tu, macos_sysroot, resource_dir, worker_init
from .guard import die, require_build_host
from .site import db_path
from .tree import (cached_lines, cmake_entries, cmake_key, compile_key, copy_in, generated_files, make_dryrun, save_lines,
                   sha1_file, snapshot)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, val TEXT);
CREATE TABLE IF NOT EXISTS tus (tu TEXT PRIMARY KEY, args_hash TEXT, status TEXT, rc INT,
                                n_errors INT, n_fatal INT, first_err TEXT, args TEXT);
CREATE TABLE IF NOT EXISTS tu_deps (tu TEXT, path TEXT, PRIMARY KEY (tu, path));
CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, sha1 TEXT);
CREATE TABLE IF NOT EXISTS tu_symbols (tu TEXT, usr TEXT, name TEXT, qname TEXT, kind TEXT, file TEXT,
                                       line INT, is_def INT, PRIMARY KEY (tu, usr));
CREATE TABLE IF NOT EXISTS edges (src TEXT, dst TEXT, role TEXT, file TEXT, line INT, tu TEXT,
                                  PRIMARY KEY (src, dst, role, file, line, tu));
CREATE TABLE IF NOT EXISTS symbols (usr TEXT PRIMARY KEY, name TEXT, qname TEXT, kind TEXT, file TEXT,
                                    line INT, is_def INT);
CREATE INDEX IF NOT EXISTS i_sym_name ON symbols(name);
CREATE INDEX IF NOT EXISTS i_sym_qname ON symbols(qname);
CREATE INDEX IF NOT EXISTS i_sym_file ON symbols(file, line);
CREATE INDEX IF NOT EXISTS i_edge_src ON edges(src, role);
CREATE INDEX IF NOT EXISTS i_edge_dst ON edges(dst, role);
CREATE INDEX IF NOT EXISTS i_edge_tu ON edges(tu);
CREATE INDEX IF NOT EXISTS i_tusym_tu ON tu_symbols(tu);
CREATE INDEX IF NOT EXISTS i_tusym_usr ON tu_symbols(usr);
"""


def _args_hash(args, tree):
    """Hash of the front-end arguments with the snapshot path replaced, so it is commit-independent."""
    norm = [a.replace(tree, "$TREE") for a in args]
    return hashlib.sha1("\x00".join(norm).encode("utf-8")).hexdigest()[:16]


def indexer_hash():
    """The code that decides what the database contains (indexer, build, compile-line extraction)."""
    h = hashlib.sha1()
    here = os.path.dirname(os.path.abspath(__file__))
    for f in ("clangidx.py", "build.py", "tree.py"):
        h.update(sha1_file(os.path.join(here, f)).encode())
    return h.hexdigest()


def _read_meta(path):
    try:
        c = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        st = dict(c.execute("SELECT key, val FROM meta").fetchall())
        c.close()
        return st
    except sqlite3.Error:
        return {}


def rebuild_symbols(conn):
    """One row per USR: a definition first, then a real location, then the smallest file and line.
    One pass in Python (same answer on every SQLite version; a per-row subquery is quadratic in practice)."""
    conn.execute("DELETE FROM symbols")
    best = {}
    for row in conn.execute("SELECT usr, name, qname, kind, file, line, is_def FROM tu_symbols"):
        k = (-row[6], row[4] == "", row[4], row[5])
        cur = best.get(row[0])
        if cur is None or k < cur[0]:
            best[row[0]] = (k, row)
    conn.executemany("INSERT INTO symbols VALUES (?,?,?,?,?,?,?)", [v[1] for v in best.values()])


def build(prof, ref, jobs=None, full=False):
    require_build_host(prof)
    t0 = time.time()
    final = db_path(prof)
    os.makedirs(prof["db_dir"], exist_ok=True)
    os.makedirs(prof["stage_dir"], exist_ok=True)
    lock = open(final + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        die("another build holds %s.lock" % final)

    full_hash, tree, snap_mode = snapshot(prof, ref)
    copied = copy_in(prof, tree)
    t_snap = time.time()
    libclang = find_libclang(prof)
    key = ""
    if prof.get("compile_commands"):
        entries, lines_mode = cmake_entries(prof, tree), "compile_commands.json"
        key = cmake_key(prof, entries, copied, libclang)
    else:
        key = compile_key(prof, full_hash, copied, libclang)
        entries, lines_mode = cached_lines(final + ".compile-lines.json", key, tree), "cached"
        if entries is None:
            entries, lines_mode = make_dryrun(prof, tree), "dry run"
            save_lines(final + ".compile-lines.json", key, tree, entries, generated_files(prof, tree, full_hash))
    t_lines = time.time()
    if key and not full and os.path.isfile(final):
        st = _read_meta(final)
        if (st.get("status") == "complete" and st.get("profile") == prof["name"] and st.get("hash") == full_hash
                and st.get("compile_key") == key and st.get("track", "") == (prof.get("track") or "")
                and st.get("indexer") == indexer_hash()):
            lock.close()
            print("BUILD UNCHANGED: %s@%s re-indexed=0 (same commit, copied files, compile lines and indexer; database kept) "
                  "%.1fs [snapshot %.1fs %s; compile lines %.1fs %s]" % (
                      st.get("repo_name"), full_hash[:12], time.time() - t0, t_snap - t0, snap_mode,
                      t_lines - t_snap, lines_mode))
            return 0
    extra = list(prof.get("extra_args") or [])
    rdir = resource_dir(libclang)
    if rdir:
        extra += ["-resource-dir", rdir]
    sysroot = macos_sysroot()
    if sysroot:
        extra += ["-isysroot", sysroot]

    # node-local build (Lustre/NFS locking is unreliable), then copy beside the final name and rename
    local = os.environ.get("TMPDIR") if prof.get("build_local", True) else None
    tmp = os.path.join(local or prof["db_dir"], "cograph-%s-%d.sqlite" % (prof["name"], os.getpid()))
    reuse = False
    if os.path.isfile(final) and not full:
        c = sqlite3.connect(final)
        try:
            st = dict(c.execute("SELECT key, val FROM meta").fetchall())
            reuse = st.get("status") == "complete" and st.get("profile") == prof["name"]
        except sqlite3.Error:
            reuse = False
        c.close()
    if reuse:
        shutil.copyfile(final, tmp)
    elif os.path.exists(tmp):
        os.remove(tmp)
    conn = sqlite3.connect(tmp)
    conn.executescript(SCHEMA)
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('status', 'incomplete')")
    conn.commit()

    old_args = dict(conn.execute("SELECT tu, args_hash FROM tus").fetchall())
    old_files = dict(conn.execute("SELECT path, sha1 FROM files").fetchall())
    deps = {}
    for tu, p in conn.execute("SELECT tu, path FROM tu_deps"):
        deps.setdefault(tu, []).append(p)
    new_hash_cache = {}

    def changed(path):
        if path not in new_hash_cache:
            full_p = os.path.join(tree, path)
            new_hash_cache[path] = sha1_file(full_p) if os.path.isfile(full_p) else None
        return new_hash_cache[path] != old_files.get(path)

    active = {rel for rel, _, _ in entries}
    tasks, skipped = [], []
    for rel, args, status in entries:
        ah = _args_hash(args + extra + [status], tree)
        if status != "ok":
            skipped.append((rel, ah, status))
            continue
        if old_args.get(rel) == ah and rel in deps and not any(changed(p) for p in deps[rel]):
            continue
        tasks.append((rel, args, ah))
    gone = (set(old_args) - active) | {t[0] for t in tasks} | {s[0] for s in skipped}
    for tu in gone:
        for table in ("edges", "tu_symbols", "tu_deps", "tus"):
            conn.execute("DELETE FROM %s WHERE tu = ?" % table, (tu,))
    for rel, ah, status in skipped:
        conn.execute("INSERT INTO tus VALUES (?,?,?,?,?,?,?,?)", (rel, ah, status, -1, 0, 0, "", "[]"))

    nj = max(1, min(jobs or prof["jobs"], len(tasks) or 1))
    init = (libclang, tree, prof["index_prefixes"], extra)
    work = [(rel, args) for rel, args, _ in tasks]
    ahash = {rel: ah for rel, _, ah in tasks}
    targs = {rel: args for rel, args, _ in tasks}
    if work:
        if nj == 1:
            worker_init(*init)
            results = map(index_tu, work)
            pool = None
        else:
            pool = multiprocessing.Pool(nj, initializer=worker_init, initargs=init)
            results = pool.imap_unordered(index_tu, work, chunksize=1)
        for rel, rc, ne, nf, first, syms, edgs, tdeps in results:
            conn.execute("INSERT INTO tus VALUES (?,?,?,?,?,?,?,?)",
                         (rel, ahash[rel], "ok", rc, ne, nf, first, json.dumps(targs[rel])))
            conn.executemany("INSERT OR IGNORE INTO tu_symbols VALUES (?,?,?,?,?,?,?,?)",
                             [(rel,) + s for s in syms])
            conn.executemany("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?,?)",
                             [e + (rel,) for e in edgs])
            conn.executemany("INSERT OR IGNORE INTO tu_deps VALUES (?,?)", [(rel, p) for p in tdeps])
        if pool:
            pool.close()
            pool.join()

    t_index = time.time()
    # file hashes for every dependency now recorded; symbols rebuilt from the per-TU rows
    conn.execute("DELETE FROM files")
    for (p,) in conn.execute("SELECT DISTINCT path FROM tu_deps").fetchall():
        full_p = os.path.join(tree, p)
        if os.path.isfile(full_p):
            conn.execute("INSERT INTO files VALUES (?,?)", (p, new_hash_cache.get(p) or sha1_file(full_p)))
    t_sym = time.time()
    rebuild_symbols(conn)
    t_sym = time.time() - t_sym

    meta = {
        "status": "complete", "profile": prof["name"], "repo_name": os.path.basename(prof["repo"]),
        "ref": ref, "track": prof.get("track") or "", "hash": full_hash, "built_at": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%MZ"),
        "systype": prof.get("systype") or "", "copied": ";".join("%s=%s" % (k, v[:12]) for k, v in sorted(copied.items())),
        "libclang": clang_version(libclang), "cograph": __version__, "repo_path": prof["repo"],
        "extra_args": " ".join(prof.get("extra_args") or []), "compile_key": key, "indexer": indexer_hash(),
        "path_prefix": prof.get("path_prefix") if prof.get("path_prefix") is not None else (
            "" if prof["make_dir"].strip("./") == "" else prof["make_dir"].strip("/") + "/"),
    }
    conn.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", sorted(meta.items()))
    conn.commit()
    conn.execute("PRAGMA journal_mode=DELETE")
    n = dict(tus=conn.execute("SELECT COUNT(*) FROM tus WHERE status='ok'").fetchone()[0],
             partial=conn.execute("SELECT COUNT(*) FROM tus WHERE n_errors>0").fetchone()[0],
             skipped=len(skipped), edges=conn.execute("SELECT COUNT(*) FROM %s" % "(SELECT DISTINCT src, dst, role, file, line FROM edges)").fetchone()[0],
             symbols=conn.execute("SELECT COUNT(*) FROM symbols WHERE file!=''").fetchone()[0])
    worst = conn.execute("SELECT tu, n_errors, first_err FROM tus WHERE n_errors>0 "
                         "ORDER BY n_fatal DESC, n_errors DESC LIMIT 5").fetchall()
    ccdb = [{"directory": tree, "file": os.path.join(tree, tu), "arguments": ["clang"] + json.loads(a) + extra + ["-c", os.path.join(tree, tu)]}
            for tu, a in conn.execute("SELECT tu, args FROM tus WHERE status='ok' ORDER BY tu")]
    conn.close()
    with open(final + ".compile_commands.json", "w") as fh:
        json.dump(ccdb, fh, indent=1)
    staged = "%s.new-%d" % (final, os.getpid())
    shutil.copyfile(tmp, staged)
    os.remove(tmp)
    os.rename(staged, final)
    lock.close()
    t_end = time.time()
    print("BUILD %s: %s@%s TUs=%d re-indexed=%d partial=%d skipped=%d symbols=%d edges=%d %.1fs "
          "[snapshot %.1fs %s; compile lines %.1fs %s; index %.1fs; write %.1fs (symbols %.1fs)]" % (
              "OK" if not n["partial"] else "PARTIAL", meta["repo_name"], full_hash[:12], n["tus"], len(tasks),
              n["partial"], n["skipped"], n["symbols"], n["edges"], t_end - t0, t_snap - t0, snap_mode,
              t_lines - t_snap, lines_mode, t_index - t_lines, t_end - t_index, t_sym))
    for tu, ne, first in worst:
        print("  partial %s (%d errors): %s" % (tu, ne, first))
    return 0
