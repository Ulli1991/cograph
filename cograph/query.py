"""Read-only queries. Output: header line, verdict line, one line per hit (file:line), --max cap.

Every hit from a TU that parsed with errors is marked [partial]; an empty result says how many TUs were
partial or not indexed, because absence of an edge is not proof of absence in the code.
"""
import collections
import json
import re
import os
import sqlite3
import subprocess

from .clangidx import CALLABLE, DATA
from .guard import clean_env, die

CALL_ROLES = ("CALL", "DYNAMIC")


class Ctx(object):
    def __init__(self, db, repo=None, maxn=20, json_out=None, json_stdout=False, full_meta=False):
        if not os.path.isfile(db):
            die("no database at %s (run build first)" % db)
        # immutable: no lock syscalls on Lustre/NFS; safe because builds replace the file by rename
        self.conn = sqlite3.connect("file:%s?mode=ro&immutable=1" % os.path.abspath(db), uri=True)
        self.meta = dict(self.conn.execute("SELECT key, val FROM meta").fetchall())
        if self.meta.get("status") != "complete":
            die("database %s is incomplete (an interrupted build); rebuild it" % db)
        self.partial = {r[0] for r in self.conn.execute("SELECT tu FROM tus WHERE n_errors > 0")}
        self.n_tus = self.conn.execute("SELECT COUNT(*) FROM tus WHERE status='ok'").fetchone()[0]
        self.n_skip = self.conn.execute("SELECT COUNT(*) FROM tus WHERE status!='ok'").fetchone()[0]
        self.repo, self.maxn, self.json_out, self.json_stdout = repo, maxn, json_out, json_stdout
        self.full_meta = full_meta
        self.record = {"meta": self.meta, "hits": []}

    def header(self):
        m = self.meta
        stale = ""
        track = m.get("track") or m.get("ref")
        repo = self.repo or m.get("repo_path")
        if repo and track:
            p = subprocess.Popen(["git", "-C", repo, "rev-parse", track], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env=clean_env(), universal_newlines=True)
            now = p.communicate()[0].strip()
            if now and now != m.get("hash"):
                stale = " STALE(%s now %s)" % (track, now[:12])
        self.record["header_stale"] = stale.strip()
        if self.json_stdout:
            return
        if self.full_meta or stale:
            print("# %s@%s %s systype=%s built=%s TUs=%d partial=%d not-indexed=%d libclang=%s%s" % (
                m.get("repo_name"), m.get("hash", "")[:12], m.get("copied", ""), m.get("systype") or "-",
                m.get("built_at"), self.n_tus, len(self.partial), self.n_skip, m.get("libclang", "?").split()[-1], stale))
        else:
            cfg = ",".join(x.split("=")[0].split("/")[-1] + "=" + x.split("=")[-1][:6] for x in m.get("copied", "").split(";") if x)
            print("# %s@%s %s %s partial=%d/%d%s" % (m.get("repo_name"), m.get("hash", "")[:12], cfg or "-",
                                                    m.get("systype") or "-", len(self.partial), self.n_tus,
                                                    " not-indexed=%d" % self.n_skip if self.n_skip else ""))

    def absence(self):
        return "absence is not proof: %d of %d TUs parsed with errors, %d not indexed" % (
            len(self.partial), self.n_tus, self.n_skip)

    def in_source(self, name):
        """Does the identifier occur in the source at the database's commit? (git grep, read-only)"""
        repo, h = self.repo or self.meta.get("repo_path"), self.meta.get("hash")
        ident = name.split("::")[-1]
        if not repo or not h or not ident.replace("_", "a").isalnum():
            return "source not checked"
        p = subprocess.Popen(["git", "-C", repo, "grep", "-n", "-w", "-I", "-e", ident, h, "--"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=clean_env(), universal_newlines=True)
        lines = [l for l in p.communicate()[0].splitlines() if l]
        if not lines:
            return "%r does not occur in the source at %s" % (ident, h[:12])
        first = lines[0].split(":", 3)
        return ("%r occurs %d times in the source at %s (first %s:%s) but in no indexed symbol: inactive #ifdef "
                "branch, file not compiled under this Config, or only in strings/comments" % (
                    ident, len(lines), h[:12], first[1], first[2]))

    def verdict(self, text):
        if not self.json_stdout:
            print(text)
        self.record["verdict"] = text

    def hit(self, text, **fields):
        self.record["hits"].append(fields)
        if not self.json_stdout and len(self.record["hits"]) <= self.maxn:
            print(text)

    def reset(self):
        self.record = {"meta": self.meta, "hits": []}

    def done(self):
        n = len(self.record["hits"])
        if self.json_stdout:
            print(json.dumps(self.record, sort_keys=True))
        elif n > self.maxn:
            print("... %d more (--max %d)" % (n - self.maxn, n))
        if self.json_out:
            with open(self.json_out, "w") as fh:
                json.dump(self.record, fh, indent=1, sort_keys=True)

    def mark(self, tu):
        return " [partial]" if tu in self.partial else ""

    def resolve(self, name, kinds=None):
        """A bare name matches every symbol of that name; 'a::b' matches that qualified name, then '::a::b' suffixes.
        More than one distinct symbol -> list them and exit 3."""
        cols = "usr, name, qname, kind, file, line, is_def"
        rows = []
        tries = (("qname = ?", name), ("qname LIKE ?", "%::" + name)) if "::" in name else (("name = ?", name),)
        for where, arg in tries:
            rows = self.conn.execute("SELECT %s FROM symbols WHERE %s AND file != ''" % (cols, where), (arg,)).fetchall()
            if kinds:
                rows = [r for r in rows if r[3] in kinds]
            if rows:
                break
        if not rows:
            self.verdict("NOT FOUND: no %s named %r in the indexed TUs; %s; %s" % (
                "/".join(sorted(kinds)) if kinds else "symbol", name, self.in_source(name), self.absence()))
            self.done()
            raise SystemExit(4)
        by_q = collections.OrderedDict()
        for r in sorted(rows, key=lambda r: (-r[6], r[2])):
            by_q.setdefault(r[2], r)
        if len(by_q) > 1:
            self.verdict("AMBIGUOUS: %r names %d symbols; repeat with a qualified name" % (name, len(by_q)))
            for q, r in by_q.items():
                self.hit("  %s [%s] %s:%d" % (q, r[3], r[4], r[5]), qname=q, kind=r[3], file=r[4], line=r[5])
            self.done()
            raise SystemExit(3)
        q = list(by_q)[0]
        usrs = [r[0] for r in rows if r[2] == q]
        return usrs, by_q[q]


def _ph(n):
    return ",".join("?" * n)


def cmd_callers(c, name, depth, direction="in"):
    usrs, s = c.resolve(name, CALLABLE)
    col_self, col_other = ("dst", "src") if direction == "in" else ("src", "dst")
    seen, frontier, n_direct = set(usrs), [(u, 0) for u in usrs], 0
    lines = []
    while frontier:
        u, d = frontier.pop(0)
        if d >= depth:
            continue
        rows = c.conn.execute(
            "SELECT e.%s, s.qname, e.role, e.file, e.line, MIN(e.tu) FROM edges e JOIN symbols s ON s.usr = e.%s "
            "WHERE e.%s = ? AND e.role IN ('CALL','DYNAMIC') GROUP BY e.%s, e.role, e.file, e.line "
            "ORDER BY e.file, e.line" % (col_other, col_other, col_self, col_other),
            (u,)).fetchall()
        for ou, q, role, f, ln, tu in rows:
            if d == 0:
                n_direct += 1
            lines.append((d, q, role, f, ln, tu))
            if ou not in seen:
                seen.add(ou)
                frontier.append((ou, d + 1))
    word = "callers" if direction == "in" else "callees"
    if not lines:
        c.verdict("%s of %s: none found; %s" % (word, s[2], c.absence()))
    else:
        npart = sum(1 for l in lines if l[5] in c.partial)
        c.verdict("%s of %s (%s:%d): %d direct, %d within depth %d%s" % (
            word, s[2], s[4], s[5], n_direct, len(lines), depth,
            "; %d from partial TUs" % npart if npart else ""))
    arrow = "<-" if direction == "in" else "->"
    for d, q, role, f, ln, tu in lines:
        c.hit("%s%s %s  %s:%d%s%s" % ("  " * d, arrow, q, f, ln, " (dynamic)" if role == "DYNAMIC" else "", c.mark(tu)),
              depth=d + 1, qname=q, role=role, file=f, line=ln, partial=tu in c.partial)
    c.done()


def cmd_path(c, src, dst, max_hops):
    su, s = c.resolve(src, CALLABLE)
    du, t = c.resolve(dst, CALLABLE)
    targets = set(du)
    prev = {u: None for u in su}
    q = collections.deque((u, 0) for u in su)
    hit = None
    while q:
        u, d = q.popleft()
        if u in targets:
            hit = u
            break
        if d >= max_hops:
            continue
        for v, role, f, ln, tu in c.conn.execute(
                "SELECT dst, role, file, line, tu FROM edges WHERE src = ? AND role IN ('CALL','DYNAMIC')", (u,)):
            if v not in prev:
                prev[v] = (u, role, f, ln, tu)
                q.append((v, d + 1))
    if hit is None:
        c.verdict("path %s -> %s: none within %d call hops; %s" % (s[2], t[2], max_hops, c.absence()))
        c.done()
        return
    chain = []
    while prev[hit] is not None:
        u, role, f, ln, tu = prev[hit]
        chain.append((u, hit, role, f, ln, tu))
        hit = u
    chain.reverse()
    qn = dict(c.conn.execute("SELECT usr, qname FROM symbols WHERE usr IN (%s)" % _ph(len(chain) * 2),
                             [x for ch in chain for x in ch[:2]]).fetchall())
    c.verdict("path %s -> %s: %d call hops (CALL edges only)" % (s[2], t[2], len(chain)))
    for u, v, role, f, ln, tu in chain:
        c.hit("  %s -> %s  %s:%d%s%s" % (qn.get(u, u), qn.get(v, v), f, ln, " (dynamic)" if role == "DYNAMIC" else "",
                                         c.mark(tu)), src=qn.get(u, u), dst=qn.get(v, v), file=f, line=ln, role=role)
    c.done()


def cmd_fields(c, name, writes_only):
    usrs, s = c.resolve(name, DATA)
    roles = ("WRITE", "ADDR") if writes_only else ("WRITE", "ADDR", "READ")
    rows = c.conn.execute(
        "SELECT s.qname, e.role, e.file, MIN(e.line), COUNT(*), e.tu FROM edges e JOIN symbols s ON s.usr = e.src "
        "WHERE e.dst IN (%s) AND e.role IN (%s) GROUP BY s.qname, e.role, e.file ORDER BY e.role DESC, e.file, MIN(e.line)"
        % (_ph(len(usrs)), _ph(len(roles))), list(usrs) + list(roles)).fetchall()
    fns = {r[0] for r in rows}
    if not rows:
        c.verdict("%s of %s: none found; %s" % ("writers" if writes_only else "accessors", s[2], c.absence()))
    else:
        cnt = collections.Counter(r[1] for r in rows)
        c.verdict("%s (%s:%d): %d functions; %s" % (s[2], s[4], s[5], len(fns),
                                                   ", ".join("%s %d" % kv for kv in sorted(cnt.items()))))
    for q, role, f, ln, n, tu in rows:
        c.hit("  %-5s %s  %s:%d%s%s" % (role, q, f, ln, " (x%d)" % n if n > 1 else "", c.mark(tu)),
              role=role, qname=q, file=f, line=ln, count=n, partial=tu in c.partial)
    c.done()


def cmd_explain(c, name):
    usrs, s = c.resolve(name)
    c.verdict("%s [%s] %s:%d" % (s[2], s[3], s[4], s[5]))
    if s[3] in ("struct", "class", "union"):
        for q, k, f, ln in c.conn.execute("SELECT qname, kind, file, line FROM symbols WHERE qname LIKE ? "
                                          "ORDER BY kind, line", (s[2] + "::%",)):
            c.hit("  %-6s %s  %s:%d" % (k, q, f, ln), qname=q, kind=k, file=f, line=ln)
        c.done()
        return
    ph = _ph(len(usrs))
    for label, sql in (
            ("caller", "SELECT s.qname, e.file, e.line, e.tu FROM edges e JOIN symbols s ON s.usr=e.src "
                       "WHERE e.dst IN (%s) AND e.role IN ('CALL','DYNAMIC') ORDER BY e.file, e.line" % ph),
            ("callee", "SELECT s.qname, e.file, MIN(e.line), e.tu FROM edges e JOIN symbols s ON s.usr=e.dst "
                       "WHERE e.src IN (%s) AND e.role IN ('CALL','DYNAMIC') GROUP BY s.qname ORDER BY MIN(e.line)" % ph),
            ("writes", "SELECT s.qname, e.file, MIN(e.line), e.tu FROM edges e JOIN symbols s ON s.usr=e.dst "
                       "WHERE e.src IN (%s) AND e.role IN ('WRITE','ADDR') GROUP BY s.qname ORDER BY MIN(e.line)" % ph),
            ("reads", "SELECT s.qname, e.file, MIN(e.line), e.tu FROM edges e JOIN symbols s ON s.usr=e.dst "
                      "WHERE e.src IN (%s) AND e.role = 'READ' GROUP BY s.qname ORDER BY MIN(e.line)" % ph)):
        for q, f, ln, tu in c.conn.execute(sql, usrs):
            c.hit("  %-6s %s  %s:%d%s" % (label, q, f, ln, c.mark(tu)), rel=label, qname=q, file=f, line=ln)
    c.done()


def cmd_find(c, pattern, kinds=None):
    rows = c.conn.execute("SELECT qname, kind, file, line FROM symbols WHERE file != '' AND (qname LIKE ? OR name LIKE ?) "
                          "ORDER BY length(qname), qname", ("%" + pattern + "%",) * 2).fetchall()
    if kinds:
        rows = [r for r in rows if r[1] in kinds]
    c.verdict("find %r: %d symbols" % (pattern, len(rows)) if rows else "find %r: none; %s" % (pattern, c.absence()))
    for q, k, f, ln in rows:
        c.hit("  %-6s %s  %s:%d" % (k, q, f, ln), qname=q, kind=k, file=f, line=ln)
    c.done()


def cmd_outline(c, path):
    rows = c.conn.execute("SELECT line, kind, qname, is_def, file FROM symbols WHERE file = ? OR file LIKE ? "
                          "ORDER BY file, line", (path, "%/" + path)).fetchall()
    c.verdict("outline %s: %d symbols in the active configuration" % (path, len(rows)) if rows
              else "outline %s: no symbols (file not compiled under this Config, or not indexed); %s" % (path, c.absence()))
    for ln, k, q, d, f in rows:
        c.hit("  %s:%d %-6s %s %s" % (f, ln, k, "def " if d else "decl", q), file=f, line=ln, kind=k, qname=q)
    c.done()


def cmd_stats(c):
    roles = c.conn.execute("SELECT role, COUNT(*) FROM (SELECT DISTINCT src, dst, role, file, line FROM edges) GROUP BY role ORDER BY role").fetchall()
    nsym = c.conn.execute("SELECT COUNT(*) FROM symbols WHERE file != ''").fetchone()[0]
    c.verdict("symbols=%d edges: %s" % (nsym, " ".join("%s=%d" % r for r in roles)))
    for tu, ne, msg in c.conn.execute("SELECT tu, n_errors, first_err FROM tus WHERE n_errors > 0 ORDER BY n_errors DESC"):
        c.hit("  partial %s (%d errors): %s" % (tu, ne, msg), tu=tu, errors=ne, first=msg)
    for tu, st in c.conn.execute("SELECT tu, status FROM tus WHERE status != 'ok' ORDER BY tu"):
        c.hit("  not indexed %s: %s" % (tu, st), tu=tu, status=st)
    c.done()


def _sets(conn):
    fns = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT qname, file, line FROM symbols WHERE is_def=1 AND kind IN (%s)" % _ph(len(CALLABLE)), sorted(CALLABLE))}
    writers = {(r[0], r[1]): (r[2], r[3]) for r in conn.execute(
        "SELECT t.qname, s.qname, e.file, MIN(e.line) FROM edges e JOIN symbols s ON s.usr=e.src "
        "JOIN symbols t ON t.usr=e.dst WHERE e.role IN ('WRITE','ADDR') AND t.kind IN ('field','var','static_var') "
        "GROUP BY t.qname, s.qname")}
    calls = {(r[0], r[1]): (r[2], r[3]) for r in conn.execute(
        "SELECT s.qname, t.qname, e.file, MIN(e.line) FROM edges e JOIN symbols s ON s.usr=e.src "
        "JOIN symbols t ON t.usr=e.dst WHERE e.role IN ('CALL','DYNAMIC') GROUP BY s.qname, t.qname")}
    return fns, writers, calls


def _norm(path, prefix):
    return path[len(prefix):] if prefix and path and path.startswith(prefix) else path


def cmd_diff(ca, cb, what, only=None, listing=False):
    """Same extraction applied to both databases (one function, so the comparison is symmetric)."""
    fa, wa, xa = _sets(ca.conn)
    fb, wb, xb = _sets(cb.conn)
    ma, mb = ca.meta, cb.meta
    tag_a = "A=%s@%s" % (ma.get("repo_name"), ma.get("hash", "")[:12])
    tag_b = "B=%s@%s" % (mb.get("repo_name"), mb.get("hash", "")[:12])
    out = []
    if what in ("all", "functions"):
        out += [("fn", "A only", q, fa[q]) for q in sorted(set(fa) - set(fb))]
        out += [("fn", "B only", q, fb[q]) for q in sorted(set(fb) - set(fa))]
    if what in ("all", "writers"):
        out += [("write", "A only", "%s <- %s" % k, wa[k]) for k in sorted(set(wa) - set(wb))]
        out += [("write", "B only", "%s <- %s" % k, wb[k]) for k in sorted(set(wb) - set(wa))]
    if what in ("all", "calls"):
        out += [("call", "A only", "%s -> %s" % k, xa[k]) for k in sorted(set(xa) - set(xb))]
        out += [("call", "B only", "%s -> %s" % k, xb[k]) for k in sorted(set(xb) - set(xa))]
    ca.verdict("diff %s vs %s (by qualified name; paths relative to each source root): functions A-only %d B-only %d; field writers A-only %d B-only %d; "
               "calls A-only %d B-only %d (partial TUs A %d B %d: one-sided entries there may be parse loss)" % (
                   tag_a, tag_b, len(set(fa) - set(fb)), len(set(fb) - set(fa)),
                   len(set(wa) - set(wb)), len(set(wb) - set(wa)), len(set(xa) - set(xb)), len(set(xb) - set(xa)),
                   len(ca.partial), len(cb.partial)))
    pa, pb = ca.meta.get("path_prefix", ""), cb.meta.get("path_prefix", "")
    out = [(k, s, q, (_norm(f, pa if s == "A only" else pb), ln)) for k, s, q, (f, ln) in out]
    if only:
        rx = re.compile(only)
        out = [o for o in out if rx.search(o[2]) or rx.search(o[3][0] or "")]
        ca.verdict("  --only %r keeps %d entries" % (only, len(out)))
    if listing:
        for kind, side, q, (f, ln) in out:
            ca.hit("  %-5s %s  %s  %s:%d" % (kind, side, q, f, ln), kind=kind, side=side, item=q, file=f, line=ln)
    else:
        groups = collections.Counter((k, s, os.path.dirname(f) or ".") for k, s, q, (f, ln) in out)
        for (k, s, d), n in sorted(groups.items(), key=lambda kv: (-kv[1], kv[0])):
            ca.hit("  %-5s %s  %-40s %d" % (k, s, d + "/", n), kind=k, side=s, dir=d, count=n)
    ca.done()
