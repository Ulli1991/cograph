"""Source snapshot at a git ref and the project's own compile lines.

The snapshot is a `git archive` of one commit in the stage directory, so the source repo is only read.
For Makefile projects the project's own Makefile runs in dry-run mode inside the snapshot (any config
header it generates is written there), and the real compile lines are read from `make -n` output.
"""
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

from .guard import clean_env, die

SRC_EXT = (".c", ".cc", ".cpp", ".cxx", ".C", ".cu", ".hip")
MPI_WRAPPERS = {"mpicc", "mpicxx", "mpic++", "mpiCC", "mpiicc", "mpiicpc", "mpiicpx", "mpiicx", "h5pcc", "h5c++"}
CODE_EXT = SRC_EXT + (".h", ".hh", ".hpp", ".hxx", ".inc", ".cuh", ".tpp", ".ipp")
DOC_EXT = (".md", ".rst", ".txt", ".pdf", ".png", ".jpg", ".svg", ".ipynb", ".tex", ".bib")
MARK = ".cograph-complete"
COPIED_LIST = ".cograph-copied"
# environment variables that differ between jobs without changing what make prints
_VOLATILE_ENV = re.compile(r"^(SLURM_|SBATCH_|SSH_|XDG_|BASH_FUNC_|PMIX_|KRB5|TMUX|STY$|TMPDIR$|PWD$|OLDPWD$|SHLVL$|_$|"
                           r"HOSTNAME$|HOST$|TERM|DISPLAY$|LS_COLORS$|COLUMNS$|LINES$|PS1$|PROMPT_COMMAND$|HIST|MAIL$|"
                           r"COGRAPH_CONFIG$)")
DEVICE_WRAPPERS = {"hipcc", "nvcc", "nvcc_wrapper", "hipcc.pl", "amdclang++"}
# flags that change what the front end sees; everything else (optimisation, warnings, codegen) is dropped
KEEP_PREFIX = ("-I", "-D", "-U", "-isystem", "-iquote", "-idirafter", "-include", "-std=", "--std=", "-x")
KEEP_EXACT = {"-fopenmp", "-pthread", "-qopenmp", "-fopenmp-simd"}
TAKES_ARG = {"-I", "-D", "-U", "-isystem", "-iquote", "-idirafter", "-include", "-x"}


def run(cmd, cwd=None, extra_env=None):
    try:
        p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=clean_env(extra_env), universal_newlines=True)
    except OSError as exc:
        die("cannot run %s: %s (is the build environment loaded, e.g. compiler/MPI modules?)" % (cmd[0], exc))
    out, err = p.communicate()
    return p.returncode, out, err


def sha1_file(path):
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_ref(repo, ref):
    rc, out, err = run(["git", "-C", repo, "rev-parse", "--verify", ref + "^{commit}"])
    if rc:
        die("git ref %r not found in %s: %s" % (ref, repo, err.strip()))
    return out.strip()


def _extract(repo, full, dest, paths=None):
    """git archive <full> [-- paths] | tar -x -C dest (existing files are replaced)."""
    chunks = [None] if paths is None else [paths[i:i + 500] for i in range(0, len(paths), 500)]
    for chunk in chunks:
        if chunk == []:
            continue
        cmd = ["git", "-C", repo, "archive", "--format=tar", full] + (["--"] + chunk if chunk else [])
        arch = subprocess.Popen(cmd, stdout=subprocess.PIPE, env=clean_env())
        tar = subprocess.Popen(["tar", "-x", "-C", dest], stdin=arch.stdout)
        arch.stdout.close()
        if tar.wait() or arch.wait():
            return False
    return True


def _latest_tree(base, dest):
    best = None
    for d in os.listdir(base):
        p = os.path.join(base, d)
        m = os.path.join(p, MARK)
        if d.startswith("tree-") and p != dest and os.path.isfile(m):
            if best is None or os.path.getmtime(m) > os.path.getmtime(os.path.join(best, MARK)):
                best = p
    return best


def _update_tree(repo, prev, full, dest):
    """Turn the snapshot of an earlier commit into the snapshot of <full>: only changed paths are rewritten;
    files copy_in placed there are restored from the commit or removed first."""
    with open(os.path.join(prev, MARK)) as fh:
        old = fh.read().strip()
    if not old:
        return False
    rc, out, _ = run(["git", "-C", repo, "diff", "--name-status", "--no-renames", "-z", old, full])
    if rc:
        return False
    toks = out.split("\0")
    changes = list(zip(toks[0::2], toks[1::2]))
    copied_prev = []
    cl = os.path.join(prev, COPIED_LIST)
    if os.path.isfile(cl):
        with open(cl) as fh:
            copied_prev = [x for x in fh.read().splitlines() if x]
    os.remove(os.path.join(prev, MARK))
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    os.rename(prev, dest)
    extract = []
    for st, p in changes:
        if st.startswith("D"):
            if os.path.lexists(os.path.join(dest, p)):
                os.remove(os.path.join(dest, p))
        elif p:
            extract.append(p)
    for p in copied_prev:
        if run(["git", "-C", repo, "cat-file", "-e", "%s:%s" % (full, p)])[0] == 0:
            extract.append(p)
        elif os.path.lexists(os.path.join(dest, p)):
            os.remove(os.path.join(dest, p))
    return _extract(repo, full, dest, sorted(set(extract)))


def snapshot(prof, ref):
    """Snapshot of <ref> in <stage_dir>/<profile>/tree-<hash>: reused when complete, else made from the
    profile's previous snapshot by applying the commit diff, else by a full git archive."""
    full = resolve_ref(prof["repo"], ref)
    os.makedirs(os.path.join(prof["stage_dir"], prof["name"]), exist_ok=True)
    base = os.path.realpath(os.path.join(prof["stage_dir"], prof["name"]))
    dest = os.path.join(base, "tree-" + full[:12])
    done = os.path.join(dest, MARK)
    if os.path.isfile(done):
        return full, dest, "reused"
    prev = _latest_tree(base, dest) if prof.get("incremental_snapshot", True) else None
    if prev and _update_tree(prof["repo"], prev, full, dest):
        mode = "updated"
    else:
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        os.makedirs(dest)
        if not _extract(prof["repo"], full, dest):
            die("git archive %s failed" % full[:12])
        mode = "full"
    with open(done, "w") as fh:
        fh.write(full + "\n")
    return full, dest, mode


def copy_in(prof, tree):
    """Place Config/systype files into the snapshot; returns {dest: sha1} for the DB record."""
    rec = {}
    for src, dst in sorted(prof["copy_in"].items()):
        s = os.path.join(tree, src[5:]) if src.startswith("tree:") else os.path.expanduser(src)
        if not os.path.isfile(s):
            die("copy_in source missing: %s" % src)
        d = os.path.join(tree, dst)
        os.makedirs(os.path.dirname(d) or tree, exist_ok=True)
        if not src.startswith("tree:") and os.path.isfile(d) and sha1_file(d) != sha1_file(s):
            sys.stderr.write("cograph: warning: copy_in replaces %s, committed at this ref, with %s; a file from outside "
                             "the snapshot fits only refs near the one it was written for (use tree:%s to take it "
                             "from the indexed commit)\n" % (dst, src, dst))
        if os.path.realpath(s) != os.path.realpath(d):
            shutil.copyfile(s, d)
        rec[dst] = sha1_file(d)
    with open(os.path.join(tree, COPIED_LIST), "w") as fh:
        fh.write("".join(d + "\n" for d in sorted(rec)))
    return rec


def compile_key(prof, full, copied, libclang):
    """What the dry run's output can depend on: content of every non-code file at the commit (Makefiles,
    scripts, Configs), the list of code files, the copied files, the profile's build keys, the environment
    without per-job variables, libclang and this module. Code file content is not in it (make -n -B does
    not read it)."""
    rc, out, err = run(["git", "-C", prof["repo"], "ls-tree", "-r", full])
    if rc:
        die("git ls-tree %s failed: %s" % (full[:12], err.strip()))
    h = hashlib.sha1()
    for line in out.splitlines():
        path = line.split("\t", 1)[-1]
        if path.endswith(DOC_EXT):
            continue
        h.update((path if path.endswith(CODE_EXT) else line).encode("utf-8", "replace") + b"\n")
    env = sorted((k, v) for k, v in clean_env().items() if not _VOLATILE_ENV.search(k))
    keys = {k: prof.get(k) for k in ("make_dir", "make_args", "systype", "systype_var", "systype_check", "drop_flags",
                                     "gcc_install_dir", "rocm_path", "extra_args_by_compiler", "extra_args",
                                     "index_prefixes")}
    h.update(json.dumps([keys, sorted(copied.items()), env, libclang, sha1_file(__file__)], sort_keys=True).encode())
    return h.hexdigest()


def cmake_key(prof, entries, copied, libclang):
    """No-op key for a compile_commands.json profile: the database's content, the entries derived from it, the copied
    files, the profile's flag keys, libclang and this module."""
    cc = os.path.expanduser(prof["compile_commands"])
    cc = os.path.join(cc, "compile_commands.json") if os.path.isdir(cc) else cc
    keys = {k: prof.get(k) for k in ("drop_flags", "gcc_install_dir", "rocm_path", "extra_args_by_compiler", "extra_args",
                                     "index_prefixes")}
    h = hashlib.sha1(b"cmake\n")
    h.update(json.dumps([sha1_file(cc), entries, keys, sorted(copied.items()), libclang, sha1_file(__file__)],
                        sort_keys=True).encode())
    return h.hexdigest()


def generated_files(prof, tree, full):
    """Files in the snapshot that are neither in the commit nor copied in: made while make parsed."""
    rc, out, _ = run(["git", "-C", prof["repo"], "ls-tree", "-r", "--name-only", "-z", full])
    known = set(out.split("\0"))
    cl = os.path.join(tree, COPIED_LIST)
    if os.path.isfile(cl):
        with open(cl) as fh:
            known |= set(fh.read().splitlines())
    gen = {}
    for root, _, files in os.walk(tree):
        for f in files:
            rel = os.path.relpath(os.path.join(root, f), tree)
            if rel not in known and not rel.startswith(".cograph"):
                gen[rel] = sha1_file(os.path.join(root, f))
    return gen


def cached_lines(path, key, tree):
    """Compile entries from the cache when the key matches and every generated file is present unchanged."""
    if not os.path.isfile(path):
        return None
    try:
        with open(path) as fh:
            c = json.load(fh)
    except (OSError, ValueError):
        return None
    if c.get("key") != key:
        return None
    for rel, sha in c.get("generated", {}).items():
        p = os.path.join(tree, rel)
        if not os.path.isfile(p) or sha1_file(p) != sha:
            return None
    return [(rel, [a.replace("$TREE", tree) for a in args], st) for rel, args, st in c["entries"]]


def save_lines(path, key, tree, entries, generated):
    data = {"key": key, "generated": generated,
            "entries": [(rel, [a.replace(tree, "$TREE") for a in args], st) for rel, args, st in entries]}
    with open(path + ".tmp", "w") as fh:
        json.dump(data, fh)
    os.rename(path + ".tmp", path)


def _wrapper_flags(compiler):
    """Front-end flags an MPI/HDF5 wrapper adds, from the wrapper itself."""
    for probe in (["--showme:compile"], ["-compile_info"], ["-show"]):
        rc, out, _ = run([compiler] + probe)
        if rc == 0 and out.strip():
            toks = shlex.split(out)
            if probe[0] != "--showme:compile":
                toks = toks[1:]
            return [t for t in toks if t.startswith(("-I", "-D", "-isystem", "-pthread"))]
    die("cannot expand compiler wrapper %s (tried --showme:compile, -compile_info, -show)" % compiler)


_GCC_DIRS = {}


def _gcc_install_dir(compiler):
    """GCC installation the build compiler (or the GCC behind a wrapper) uses, so libclang reads the same
    C++ standard library headers; None for non-GCC compilers."""
    if compiler not in _GCC_DIRS:
        rc, ver, _ = run([compiler, "--version"])
        d = None
        if rc == 0 and "Free Software Foundation" in ver:
            rc, out, _ = run([compiler, "-print-libgcc-file-name"])
            cand = os.path.dirname(out.strip()) if rc == 0 else ""
            if cand and os.path.isdir(cand):
                d = os.path.realpath(cand)
        _GCC_DIRS[compiler] = d
    return _GCC_DIRS[compiler]


def _toolchain(prof, argv0, comp):
    if not prof.get("gcc_install_dir", True) or comp in DEVICE_WRAPPERS:
        return []
    d = _gcc_install_dir(argv0)
    return ["--gcc-install-dir=" + d] if d else []


def _filter(args, cwd, drop_res, darwin=None):
    darwin = sys.platform == "darwin" if darwin is None else darwin
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if any(r.search(a) for r in drop_res):
            i += 1 + (1 if a in TAKES_ARG else 0)
            continue
        if a in ("-Xpreprocessor", "-Xclang") and i + 1 < len(args):
            val = args[i + 1]
            if val in KEEP_EXACT or val.startswith(KEEP_PREFIX):
                out += [a, val]
            i += 2
            continue
        if a == "-fopenmp" and darwin:
            out += ["-Xclang", "-fopenmp"]
            i += 1
            continue
        if a in TAKES_ARG and i + 1 < len(args):
            val = args[i + 1]
            if a in ("-I", "-isystem", "-iquote", "-idirafter") and not os.path.isabs(val):
                val = os.path.normpath(os.path.join(cwd, val))
            out += [a, val]
            i += 2
            continue
        if a.startswith(("-I", "-iquote")) and len(a) > 2 and not a.startswith("-isystem"):
            flag = "-I" if a.startswith("-I") else "-iquote"
            path = a[len(flag):]
            out.append(flag + (path if os.path.isabs(path) else os.path.normpath(os.path.join(cwd, path))))
        elif a.startswith("--std="):
            out.append(a[1:])
        elif a == "-qopenmp":
            out.append("-fopenmp")
        elif a in KEEP_EXACT or a.startswith(KEEP_PREFIX):
            out.append(a)
        i += 1
    return out


def _lang(path, comp="", prof=None, argv=()):
    """Language as the build's compiler sees the host side (one DB per systype; never a mixed macro set)."""
    prof = prof or {}
    hip_x = any(argv[i] == "-x" and argv[i + 1] == "hip" for i in range(len(argv) - 1))
    if comp.startswith("hipcc") or path.endswith(".hip") or hip_x:
        out = ["-x", "hip", "--offload-host-only", "-nogpulib", "-D__HIP_PLATFORM_AMD__=1"]
        rocm = prof.get("rocm_path") or os.environ.get("ROCM_PATH")
        if rocm:
            out.append("--rocm-path=" + rocm)
        return out
    if comp in ("nvcc", "nvcc_wrapper") or path.endswith(".cu"):
        return ["-x", "cuda", "--cuda-host-only", "-nocudainc", "-nocudalib"]
    if path.endswith(".c"):
        return ["-x", "c"]
    return ["-x", "c++"]


def _signature(text):
    """Compile lines with source and object names removed: what a systype block decides."""
    sig = set()
    for argv in _compile_lines(text):
        skip, toks = False, []
        for t in argv:
            if skip:
                skip = False
                continue
            if t == "-o":
                skip = True
                continue
            if not t.endswith(SRC_EXT):
                toks.append(t)
        sig.add(" ".join(toks))
    return sig


def _compile_lines(text):
    """Yield argv lists of commands in make -n output that compile one source file."""
    for raw in text.replace("\\\n", " ").splitlines():
        line = raw.strip().lstrip("@")
        if " -c " not in " %s " % line:
            continue
        for part in re.split(r"\s*(?:&&|;|\|\|)\s*", line):
            try:
                argv = shlex.split(part)
            except ValueError:
                continue
            if "-c" in argv:
                yield argv


def make_dryrun(prof, tree):
    """Compile entries [(rel_tu, front_end_args, status)] from the project's own Makefile."""
    mdir = os.path.join(tree, prof["make_dir"])
    cmd = ["make", "-n", "-B"] + list(prof["make_args"])
    env = {prof["systype_var"]: None}  # never a systype from the caller's shell: the profile decides
    if prof.get("systype"):
        if prof["systype_check"]:
            texts = ""
            for fn in os.listdir(mdir):
                if fn.startswith("Makefile"):
                    with open(os.path.join(mdir, fn), errors="replace") as fh:
                        texts += fh.read()
            if prof["systype"] not in texts:
                die("systype %r appears in no Makefile* in %s: the dry run would use a default block"
                    % (prof["systype"], prof["make_dir"]))
        env[prof["systype_var"]] = prof["systype"]
    # two passes: files a Makefile generates while it is parsed ($(shell ...)) are missing from make's
    # directory cache in the first pass, which can switch a pattern rule to a built-in one silently
    run(cmd, cwd=mdir, extra_env=env)
    rc, out, err = run(cmd, cwd=mdir, extra_env=env)
    if rc:
        die("make dry run failed (exit %d) in %s:\n%s" % (rc, prof["make_dir"], "\n".join(err.splitlines()[-15:])))
    if prof.get("systype") and prof["systype_check"]:
        # the systype must select something: an unknown systype must give different compile lines
        probe = dict(env)
        probe[prof["systype_var"]] = "__cograph_no_such_systype__"
        rc2, out2, _ = run(cmd, cwd=mdir, extra_env=probe)
        if rc2 == 0 and _signature(out2) == _signature(out):
            die("systype %r selects the same compile lines as an unknown systype: no systype block matched "
                "(check its spelling and quoting against the Makefile)" % prof["systype"])
    drop_res = [re.compile(x) for x in prof["drop_flags"]]
    wrap_cache, entries, seen = {}, [], set()
    for argv in _compile_lines(out):
        comp = os.path.basename(argv[0])
        srcs = [t for t in argv if t.endswith(SRC_EXT)]
        if not srcs:
            obj = argv[argv.index("-o") + 1] if "-o" in argv[:-1] else "?"
            entries.append(("<unrecognised source for %s>" % obj, [], "skipped: compile line without a recognised "
                            "source extension (%s): %s" % (", ".join(SRC_EXT), " ".join(argv)[:200])))
            continue
        src = srcs[-1]
        path = os.path.realpath(os.path.join(mdir, src))
        if not path.startswith(tree + os.sep) or path in seen:
            continue
        seen.add(path)
        rel = path[len(tree) + 1:]
        if not os.path.isfile(path):
            entries.append((rel, [], "skipped: source does not exist at dry-run time (generated by the build)"))
            continue
        extra = []
        if comp in MPI_WRAPPERS:
            if comp not in wrap_cache:
                wrap_cache[comp] = _wrapper_flags(argv[0])
            extra = wrap_cache[comp]
        entries.append((rel, _lang(path, comp, prof, argv) + _filter(argv[1:], mdir, drop_res) + extra +
                        _toolchain(prof, argv[0], comp) + list(prof.get("extra_args_by_compiler", {}).get(comp, [])),
                        "ok"))
    if not entries:
        die("make dry run printed no compile lines in %s (is the Makefile target right? make_args=%s)"
            % (prof["make_dir"], prof["make_args"]))
    return entries


def _retarget(args, repo, tree):
    """Paths into the live checkout point into the snapshot instead (headers must come from the indexed commit).
    repo is resolved (site.py); a compile line may reach it through a symlink (macOS /var, a symlinked $HOME), so an
    absolute path is compared resolved."""
    repo, tree = repo.rstrip(os.sep), tree.rstrip(os.sep)
    out = []
    for a in args:
        for flag in ("", "-I", "-isystem", "-iquote", "-idirafter", "-include"):
            p = a[len(flag):]
            if a.startswith(flag) and os.path.isabs(p):
                p = os.path.realpath(p)
            if a.startswith(flag) and (p == repo or p.startswith(repo + os.sep)):
                a = flag + tree + p[len(repo):]
                break
        out.append(a)
    return out


def cmake_entries(prof, tree):
    """Compile entries from a CMake compile_commands.json whose paths point into the snapshot or the repo."""
    path = os.path.expanduser(prof["compile_commands"])
    if os.path.isdir(path):
        path = os.path.join(path, "compile_commands.json")
    if not os.path.isfile(path):
        die("compile_commands.json not found: %s" % path)
    with open(path) as fh:
        data = json.load(fh)
    drop_res = [re.compile(x) for x in prof["drop_flags"]]
    entries, seen = [], set()
    for e in data:
        cwd = e.get("directory", tree)
        f = os.path.realpath(os.path.join(cwd, e["file"]))
        for root in (tree, prof["repo"]):
            if f.startswith(root + os.sep):
                rel = f[len(root) + 1:]
                break
        else:
            continue
        if rel in seen:
            continue
        seen.add(rel)
        argv = e.get("arguments") or shlex.split(e["command"])
        comp = os.path.basename(argv[0])
        args = _retarget(_filter(argv[1:], cwd, drop_res), prof["repo"], tree) + _toolchain(prof, argv[0], comp)
        entries.append((rel, _lang(f, comp, prof, argv) + args + list(prof.get("extra_args_by_compiler", {}).get(comp, [])),
                        "ok"))
    if not entries:
        die("no compile entries under the repo in %s" % path)
    return entries
