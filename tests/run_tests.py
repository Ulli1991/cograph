#!/usr/bin/env python3
"""Known-answer tests on a synthetic fixture, then a mutation gate on cograph itself.

Usage (needs libclang: profile-free, set LIBCLANG_PATH or have llvm-config/clang on PATH):
    python3 tests/run_tests.py --work <scratch dir>
Exit 0 only if every check passes on the real package AND every planted mutation makes a named check fail.
"""
import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PKG_ROOT = os.path.dirname(HERE)
FIXTURE = os.path.join(HERE, "fixtures", "mini")

# (file, old, new, check that must FAIL); old/new may be tuples for several edits in one file
MUTATIONS = [
    ("cograph/build.py", "key = cmake_key(prof, entries, copied, libclang)", 'key = ""', "cmake_noop"),
    ("cograph/tree.py", 'if not src.startswith("tree:") and os.path.isfile(d) and sha1_file(d) != sha1_file(s):',
     "if False:", "copy_in_live_warns"),
    ("cograph/tree.py", 'if not src.startswith("tree:") and os.path.isfile(d) and sha1_file(d) != sha1_file(s):',
     "if os.path.isfile(d) and sha1_file(d) != sha1_file(s):", "copy_in_tree_quiet"),
    ("cograph/cli.py", 'args.max = 10 ** 9 if getattr(args, "list", False) else 20', "args.max = 20", "diff_list_all"),
    ("cograph/cli.py", '"-p", args.target, "--max", str(args.max)] + toks[1:] +',
     '"-p", args.target] + toks[1:] + ["--max", str(args.max)] +', "batch_item_max"),
    ("cograph/clangidx.py", ("        if parent:\n", "for _ in range(12):"),
     ("        if False:\n", "for _ in range(0):"), "lambda_caller"),
    ("cograph/clangidx.py", "if bits & ROLE_WRITE:", "if False:", "field_writer"),
    ("cograph/build.py", "and not any(changed(p) for p in deps[rel])", "", "header_refresh"),
    ("cograph/build.py", 'norm = [a.replace(tree, "$TREE") for a in args]', "norm = list(args)", "one_tu_refresh"),
    ("cograph/tree.py", ('        env[prof["systype_var"]] = prof["systype"]\n', 'if prof.get("systype") and prof["systype_check"]:'),
     ('        cmd.append("%s=%s" % (prof["systype_var"], prof["systype"]))\n', "if False:"), "build_a"),
    ("cograph/tree.py", "if rc2 == 0 and _signature(out2) == _signature(out):", "if False:", "systype_no_block"),
    ("cograph/query.py", 'partial=%d/%d%s"', '%d/%d%s"', "short_header"),
    ("cograph/tree.py", 'env = {prof["systype_var"]: None}', "env = {}", "shell_systype_ignored"),
    ("cograph/tree.py", 'args = _retarget(_filter(argv[1:], cwd, drop_res), prof["repo"], tree)',
     'args = _filter(argv[1:], cwd, drop_res)', "cmake_snapshot_headers"),
    ("cograph/tree.py", "p = os.path.realpath(p)", "p = p", "cmake_symlinked_repo"),
    ("cograph/tree.py", 'if a in ("-Xpreprocessor", "-Xclang") and i + 1 < len(args):', "if False:", "xpreprocessor_openmp"),
    ("cograph/tree.py", 'return ["--gcc-install-dir=" + d] if d else []', "return []", "gcc_install_args"),
    ("cograph/build.py", 'and st.get("compile_key") == key and', 'and False and', "refresh_noop"),
    ("cograph/build.py", 'and st.get("indexer") == indexer_hash()):', "):", "indexer_change_rebuilds"),
    ("cograph/tree.py", "(path if path.endswith(CODE_EXT) else line)", "line", "header_refresh"),
    ("cograph/tree.py", "(path if path.endswith(CODE_EXT) else line)", "path", "makefile_change"),
    ("cograph/tree.py", "if not os.path.isfile(p) or sha1_file(p) != sha:", "if False:", "fresh_tree_regenerates"),
    ("cograph/tree.py", 'if st.startswith("D"):', 'if st.startswith("Z"):', "snapshot_incremental"),
    ("cograph/query.py", 'out = [(k, s, q, (_norm(f, pa if s == "A only" else pb), ln)) for k, s, q, (f, ln) in out]',
     "pass", "diff_prefix"),
    ("cograph/tree.py", '"-nogpulib", "-D__HIP_PLATFORM_AMD__=1"]', '"-nogpulib", "-nogpuinc"]', "hip_host_args"),
    ("cograph/tree.py", "    except OSError as exc:\n        die(\"cannot run", "    except ValueError as exc:\n        die(\"cannot run",
     "missing_program"),
    ("cograph/build.py", 'k = (-row[6], row[4] == "", row[4], row[5])', "k = (-row[6], row[4], row[5])", "symbol_choice"),
    ("cograph/tree.py", "if prof[\"systype\"] not in texts:", "if False:", "bad_systype"),
    ("cograph/query.py", "if len(by_q) > 1:", "if False:", "ambiguous"),
    ("cograph/query.py", "return \"absence is not proof", "return \"(", "absence"),
    ("cograph/tree.py", "    run(cmd, cwd=mdir, extra_env=env)\n    rc, out, err", "    rc, out, err", "build_a"),
]


def sh(cmd, cwd=None, env=None):
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         universal_newlines=True)
    out = p.communicate()[0]
    return p.returncode, out


def setup(work):
    if os.path.isdir(work):
        shutil.rmtree(work)
    repo = os.path.join(work, "repo")
    shutil.copytree(FIXTURE, repo)
    genv = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                GIT_COMMITTER_EMAIL="t@t")
    for c in (["git", "init", "-q"], ["git", "add", "-A"], ["git", "commit", "-qm", "fixture"]):
        sh(c, cwd=repo, env=genv)
    base = {"repo": repo, "db_dir": os.path.join(work, "db"), "stage_dir": os.path.join(work, "stage"),
            "ref": "HEAD", "local_build_ok": True, "systype": "Demo_CPU", "jobs": 2,
            "index_prefixes": ["include/", "main.cc", "physics.cc", "extra.cc"],
            "copy_in": {"tree:Config.sh": "Config.sh"}}
    profiles = {
        "a": dict(base),
        "b": dict(base, copy_in={"tree:Config_b.sh": "Config.sh"}),
        "badsys": dict(base, systype="Nope_CPU"),
        "noblock": dict(base, systype="Demo_ARM"),
        "inherit_b": {"base": "a", "copy_in": {"tree:Config_b.sh": "Config.sh"}},
        "nosys": dict(base, systype=None),
        "b_strip": dict(base, copy_in={"tree:Config_b.sh": "Config.sh"}, path_prefix="extra"),
        "gpu": dict(base, systype="Demo_GPU"),
        "strict": dict(base, local_build_ok=False),
        "badmake": dict(base, make_args=["no_such_target"]),
    }
    # CMake-style profile: compile_commands.json pointing into the LIVE checkout, header in another directory
    cc_dir = os.path.join(work, "cmake")
    os.makedirs(cc_dir)
    with open(os.path.join(cc_dir, "demo_config.h"), "w") as fh:
        fh.write("#define FEATURE_A\n#define VALUE 3\n")
    with open(os.path.join(cc_dir, "compile_commands.json"), "w") as fh:
        json.dump([{"directory": repo, "file": f, "arguments": ["c++", "-std=c++17", "-I" + os.path.join(repo, "include"),
                                                                 "-c", f, "-o", f + ".o"]} for f in ("main.cc", "physics.cc")], fh)
    profiles["cmake"] = dict(base, systype=None, compile_commands=cc_dir,
                             copy_in={os.path.join(cc_dir, "demo_config.h"): "demo_config.h"})
    # the same, with compile_commands.json reaching the checkout through a symlink (macOS /var -> /private/var, a
    # symlinked $HOME on a cluster): the profile's repo is resolved, the compile lines are not
    link = os.path.join(work, "repo_link")
    os.symlink(repo, link)
    cc_link = os.path.join(work, "cmake_link")
    os.makedirs(cc_link)
    with open(os.path.join(cc_link, "compile_commands.json"), "w") as fh:
        json.dump([{"directory": link, "file": f, "arguments": ["c++", "-std=c++17", "-I" + os.path.join(link, "include"),
                                                                 "-c", f, "-o", f + ".o"]} for f in ("main.cc", "physics.cc")], fh)
    profiles["cmake_link"] = dict(base, systype=None, compile_commands=cc_link,
                                  copy_in={os.path.join(cc_dir, "demo_config.h"): "demo_config.h"})
    # a file from outside the snapshot replacing a committed one with other content
    live_cfg = os.path.join(work, "live_Config.sh")
    shutil.copyfile(os.path.join(repo, "Config_b.sh"), live_cfg)
    profiles["live_cfg"] = dict(base, copy_in={live_cfg: "Config.sh"})
    profiles["tree_cfg"] = dict(base, copy_in={"tree:Config_b.sh": "Config.sh"})  # built once, on a fresh snapshot
    cfg = os.path.join(work, "config.json")
    with open(cfg, "w") as fh:
        json.dump({"profiles": profiles}, fh, indent=1)
    return repo, cfg, genv


def run_suite(pkg, work):
    repo, cfg, genv = setup(work)
    env = dict(os.environ, COGRAPH_CONFIG=cfg, PYTHONPATH=pkg)
    env.pop("SLURM_JOB_ID", None)

    def cg(*a):
        return sh([sys.executable, "-m", "cograph"] + list(a), cwd=work, env=env)

    results = {}

    def check(name, rc_out, rc=0, has=(), lacks=()):
        code, out = rc_out
        ok = code == rc and all(re.search(h, out) for h in has) and not any(re.search(l, out) for l in lacks)
        results[name] = (ok, "" if ok else "exit %d (want %d)\n%s" % (code, rc, out[-1500:]))

    check("build_a", cg("build", "-p", "a"), 0, [r"BUILD OK", r"TUs=2 re-indexed=2", r"skipped=0"])
    check("lambda_caller", cg("callers", "-p", "a", "kernel"), 0, [r"1 direct", r"<- kick\s+physics\.cc:5"])
    check("field_writer", cg("fields", "-p", "a", "Particle::vel", "--writes-only"), 0, [r"WRITE\s+kick\s+physics\.cc:5"])
    check("dead_branch", cg("fields", "-p", "a", "Particle::energy", "--writes-only"), 0,
          [r"WRITE\s+drift\s+physics\.cc:9"], [r"extra_write"])
    check("absence", cg("fields", "-p", "a", "Particle::mass", "--writes-only"), 0,
          [r"none found; absence is not proof: 0 of 2 TUs"])
    check("ambiguous", cg("callers", "-p", "a", "run"), 3, [r"AMBIGUOUS", r"legacy::run", r"\n  run \[fn\]"])
    check("qualified", cg("callers", "-p", "a", "legacy::run"), 0, [r"<- run\s+main\.cc:4"])
    check("path", cg("path", "-p", "a", "main", "drift"), 0, [r"2 call hops", r"main -> run", r"run -> drift"])
    check("dynamic", cg("callers", "-p", "a", "Base::step"), 0, [r"<- run\s+main\.cc:4 \(dynamic\)"])
    check("outline_inactive", cg("outline", "-p", "a", "extra.cc"), 0, [r"no symbols"])
    check("inactive_in_source", cg("callers", "-p", "a", "extra_write"), 4,
          [r"'extra_write' occurs 1 times in the source at \w+ \(first extra\.cc:2\)"])
    check("not_in_source", cg("callers", "-p", "a", "no_such_function"), 4, [r"does not occur in the source"])
    # KNOWN GAP (v0.2 LAUNCH edges): the functor's operator() is called inside a library template outside the
    # indexed tree, so reset -> ZeroVel::operator() is missing. Expected to FAIL until LAUNCH edges exist.
    check("gap_functor_launch", cg("callees", "-p", "a", "reset", "--depth", "2"), 0, [r"ZeroVel"])
    code, out = cg("callers", "-p", "a", "kernel", "--json")
    try:
        j = json.loads(out)
        ok = j["verdict"].startswith("callers of kernel") and j["hits"][0]["qname"] == "kick" and bool(j["meta"]["hash"])
    except Exception as exc:
        ok, out = False, "%s\n%s" % (exc, out)
    results["json_sidecar"] = (ok, "" if ok else out)
    check("refresh_noop", cg("refresh", "-p", "a"), 0, [r"BUILD UNCHANGED: .*re-indexed=0"])
    with open(os.path.join(repo, "include", "data.h"), "a") as fh:
        fh.write("inline void cool(int i) { P[i].energy *= 0.5; }\n")
    with open(os.path.join(repo, "notes.md"), "w") as fh:
        fh.write("scratch\n")
    sh(["git", "add", "notes.md"], cwd=repo, env=genv)
    sh(["git", "commit", "-qam", "header change"], cwd=repo, env=genv)
    check("stale_header", cg("stats", "-p", "a"), 0, [r"STALE\(HEAD now"])
    check("header_refresh", cg("refresh", "-p", "a"), 0,
          [r"re-indexed=2", r"snapshot [\d.]+s updated", r"compile lines [\d.]+s cached"])
    check("header_edge", cg("fields", "-p", "a", "Particle::energy", "--writes-only"), 0,
          [r"WRITE\s+cool\s+include/data\.h:10"])
    with open(os.path.join(repo, "main.cc"), "a") as fh:
        fh.write("// comment only\n")
    sh(["git", "rm", "-q", "notes.md"], cwd=repo, env=genv)
    sh(["git", "commit", "-qam", "touch main.cc"], cwd=repo, env=genv)
    one_tu = cg("refresh", "-p", "a")
    one_tu_out = one_tu[1]
    check("one_tu_refresh", one_tu, 0, [r"re-indexed=1"])
    sdir = os.path.join(work, "stage", "a")
    trees = [d for d in os.listdir(sdir) if d.startswith("tree-")]
    ok = len(trees) == 1 and not os.path.exists(os.path.join(sdir, trees[0], "notes.md"))
    if ok:
        with open(os.path.join(sdir, trees[0], "main.cc")) as f1, open(os.path.join(repo, "main.cc")) as f2:
            ok = f1.read() == f2.read()
    ok = ok and bool(re.search(r"snapshot [\d.]+s updated", one_tu_out))
    results["snapshot_incremental"] = (ok, "" if ok else "trees %s\n%s" % (trees, one_tu_out))
    with open(os.path.join(repo, "Makefile"), "a") as fh:
        fh.write("# build note\n")
    sh(["git", "commit", "-qam", "Makefile comment"], cwd=repo, env=genv)
    check("makefile_change", cg("refresh", "-p", "a"), 0, [r"compile lines [\d.]+s dry run", r"re-indexed=0"])
    shutil.rmtree(sdir)
    with open(os.path.join(repo, "main.cc"), "a") as fh:
        fh.write("// second comment\n")
    sh(["git", "commit", "-qam", "touch main.cc again"], cwd=repo, env=genv)
    check("fresh_tree_regenerates", cg("refresh", "-p", "a"), 0,
          [r"BUILD OK", r"partial=0", r"snapshot [\d.]+s full", r"compile lines [\d.]+s dry run"])
    # same environment in both runs (the package path is part of it); only the indexer code differs
    pkg2 = os.path.join(work, "pkg2")
    shutil.copytree(os.path.join(pkg, "cograph"), os.path.join(pkg2, "cograph"))
    env2 = dict(env, PYTHONPATH=pkg2)
    sh([sys.executable, "-m", "cograph", "refresh", "-p", "a"], cwd=work, env=env2)
    with open(os.path.join(pkg2, "cograph", "clangidx.py"), "a") as fh:
        fh.write("# changed indexer\n")
    check("indexer_change_rebuilds", sh([sys.executable, "-m", "cograph", "refresh", "-p", "a"], cwd=work, env=env2),
          0, [r"BUILD OK", r"compile lines [\d.]+s cached"], [r"UNCHANGED"])
    check("build_b", cg("build", "-p", "b"), 0, [r"TUs=3"])
    check("find_kind", cg("find", "-p", "a", "run", "--kind", "fn"), 0, [r"find 'run': 2 symbols"])
    check("short_header", cg("callers", "-p", "a", "kernel"), 0, [r"^# repo@\w{12} Config\.sh=\w{6} Demo_CPU partial=0/2\n"])
    check("meta_header", cg("callers", "-p", "a", "kernel", "--meta"), 0, [r"^# .* built=\S+ TUs=2 .*libclang="])
    code, out = cg("q", "-p", "a", "callers kernel", "fields Particle::vel --writes-only", "callers run")
    ok = (code == 3 and out.count("\n# ") + out.startswith("# ") == 1 and "> callers kernel" in out
          and "1 direct" in out and "WRITE kick" in out.replace("  ", " ") and "AMBIGUOUS" in out)
    results["batch"] = (ok, "" if ok else "exit %d\n%s" % (code, out[-1500:]))
    check("agent_help", cg("agent-help"), 0, [r"Absence is not proof"])
    check("inherit", cg("build", "-p", "inherit_b"), 0, [r"TUs=3"])
    code, out = sh([sys.executable, "-m", "cograph", "build", "-p", "nosys"], cwd=work,
                   env=dict(env, SYSTYPE="Demo_GPU"))
    try:
        cc = open(os.path.join(work, "db", "nosys.sqlite.compile_commands.json")).read()
        ok = code == 0 and "DEMO_CPU" in cc and "cuda" not in cc
    except OSError as exc:
        ok, out = False, "%s\n%s" % (exc, out)
    results["shell_systype_ignored"] = (ok, "" if ok else out[-1500:])
    check("cmake_build", cg("build", "-p", "cmake"), 0, [r"BUILD OK"])
    check("copy_in_live_warns", cg("build", "-p", "live_cfg"), 0,
          [r"warning: copy_in replaces Config\.sh, committed at this ref", r"BUILD OK"])
    check("copy_in_tree_quiet", cg("build", "-p", "tree_cfg"), 0, [r"BUILD OK"], [r"warning: copy_in"])
    try:
        con = sqlite3.connect(os.path.join(work, "db", "cmake.sqlite"))
        deps = {r[0] for r in con.execute("SELECT path FROM tu_deps WHERE tu='physics.cc'")}
        args = con.execute("SELECT args FROM tus WHERE tu='physics.cc'").fetchone()[0]
        con.close()
        ok = "include/data.h" in deps and repo + os.sep not in args
        msg = "deps %s args %s" % (sorted(deps), args)
    except Exception as exc:
        ok, msg = False, repr(exc)
    results["cmake_snapshot_headers"] = (ok, "" if ok else msg)
    code, out = cg("build", "-p", "cmake_link")
    try:
        con = sqlite3.connect(os.path.join(work, "db", "cmake_link.sqlite"))
        args = con.execute("SELECT args FROM tus WHERE tu='physics.cc'").fetchone()[0]
        con.close()
        link = os.path.join(work, "repo_link")
        ok = (code == 0 and "BUILD OK" in out and "partial=0 " in out
              and link + os.sep not in args and os.path.realpath(repo) + os.sep not in args)
        msg = "%s\nargs %s" % (out[-1500:], args)
    except Exception as exc:
        ok, msg = False, "%r\n%s" % (exc, out[-1500:])
    results["cmake_symlinked_repo"] = (ok, "" if ok else msg)
    check("cmake_noop", cg("build", "-p", "cmake"), 0, [r"BUILD UNCHANGED"])
    probe = ("import cograph.tree as T; "
             "a = T._filter(['-Xpreprocessor', '-fopenmp', '-O2', '-Xclang', '-mllvm'], '/', [], darwin=False); "
             "b = T._filter(['-fopenmp'], '/', [], darwin=True); c = T._filter(['-fopenmp'], '/', [], darwin=False); "
             "print(a, b, c); assert a == ['-Xpreprocessor', '-fopenmp'] and b == ['-Xclang', '-fopenmp'] and c == ['-fopenmp']")
    try:
        con = sqlite3.connect(os.path.join(work, "db", "a.sqlite"))
        args = con.execute("SELECT args FROM tus WHERE tu='physics.cc'").fetchone()[0]
        con.close()
        gv = subprocess.Popen(["c++", "--version"], stdout=subprocess.PIPE, universal_newlines=True).communicate()[0]
        is_gcc = "Free Software Foundation" in gv
        ok = ("--gcc-install-dir=" in args) == is_gcc
        msg = "gcc=%s args %s" % (is_gcc, args)
    except Exception as exc:
        ok, msg = False, repr(exc)
    results["gcc_install_dir"] = (ok, "" if ok else msg)
    check("xpreprocessor_openmp", sh([sys.executable, "-c", probe], cwd=work, env=env), 0)
    # platform-independent: a cached GCC directory must reach the arguments, and the profile key must turn it off
    gprobe = ("import cograph.tree as T; T._GCC_DIRS['fake-g++'] = '/opt/gcc/lib/gcc/x86_64/13'; "
             "a = T._toolchain({'gcc_install_dir': True}, 'fake-g++', 'g++'); b = T._toolchain({'gcc_install_dir': False}, 'fake-g++', 'g++'); "
             "print(a, b); assert a == ['--gcc-install-dir=/opt/gcc/lib/gcc/x86_64/13'] and b == []")
    check("gcc_install_args", sh([sys.executable, "-c", gprobe], cwd=work, env=env), 0)
    check("missing_program", sh([sys.executable, "-c", "import cograph.tree as T; T.run(['__cograph_no_such_program__'])"],
                                cwd=work, env=env), 2, [r"cannot run __cograph_no_such_program__"], [r"Traceback"])
    probe = ("import sqlite3, cograph.build as B; c = sqlite3.connect(':memory:'); c.executescript(B.SCHEMA); "
             "c.executemany('INSERT INTO tu_symbols VALUES (?,?,?,?,?,?,?,?)', ["
             "('z.cc','u1','f','f','fn','',0,0), ('a.cc','u1','f','f','fn','inc/f.h',4,0), "
             "('m.cc','u2','g','g','fn','inc/g.h',2,0), ('n.cc','u2','g','g','fn','g.cc',7,1)]); "
             "B.rebuild_symbols(c); r = sorted(c.execute('SELECT usr, file, line, is_def FROM symbols')); print(r); "
             "assert r == [('u1','inc/f.h',4,0), ('u2','g.cc',7,1)]")
    check("symbol_choice", sh([sys.executable, "-c", probe], cwd=work, env=env), 0)
    check("b_strip_build", cg("build", "-p", "b_strip"), 0, [r"BUILD OK"])
    check("diff_prefix", cg("diff", "-p", "a", "b_strip", "--list", "--only", r"^\.cc$"), 0,
          [r"keeps 2 entries", r"by qualified name"])
    probe = ("import cograph.tree as T; h = T._lang('x.cc', 'hipcc', {'rocm_path': '/opt/rocm'}, ['hipcc', '-c', 'x.cc']); "
             "c = T._lang('x.cc', 'amdclang++', {}, ['amdclang++', '-c', 'x.cc']); "
             "x = T._lang('x.cc', 'amdclang++', {}, ['amdclang++', '-x', 'hip', '-c', 'x.cc']); print(h, c, x); "
             "assert '--rocm-path=/opt/rocm' in h and '-D__HIP_PLATFORM_AMD__=1' in h and '-nogpuinc' not in h; "
             "assert c == ['-x', 'c++'] and x[:2] == ['-x', 'hip']")
    check("hip_host_args", sh([sys.executable, "-c", probe], cwd=work, env=env), 0)
    check("diff_grouped", cg("diff", "-p", "a", "b"), 0, [r"fn\s+B only\s+\./\s+1\n"])
    check("diff_only", cg("diff", "-p", "a", "b", "--list", "--only", "extra"), 0,
          [r"--only 'extra' keeps 2 entries", r"fn\s+B only\s+extra_write"])
    check("diff", cg("diff", "-p", "a", "b", "--list"), 0,
          [r"functions A-only 0 B-only 1", r"calls A-only 0 B-only 0", r"fn\s+B only\s+extra_write\s+extra\.cc:2",
           r"write B only\s+Particle::energy <- extra_write"])
    probe = ("import cograph.cli as C, cograph.query as Q; seen = []; "
             "Q.cmd_diff = lambda ca, cb, *a: seen.append(ca.maxn); "
             "C.main(['diff', '-p', 'a', 'b', '--list']); C.main(['diff', '-p', 'a', 'b']); print(seen); "
             "assert seen[0] >= 10 ** 6 and seen[1] == 20")
    check("diff_list_all", sh([sys.executable, "-c", probe], cwd=work, env=env), 0)
    probe = ("import cograph.cli as C; seen = []; C._dispatch = lambda Q, c, a: seen.append(c.maxn)\n"
             "try:\n    C.main(['q', '-p', 'a', '--max', '7', 'find energy --max 3', 'find energy'])\n"
             "except SystemExit:\n    pass\nprint(seen); assert seen == [3, 7]")
    check("batch_item_max", sh([sys.executable, "-c", probe], cwd=work, env=env), 0)
    check("bad_systype", cg("build", "-p", "badsys"), 2, [r"appears in no Makefile"])
    check("systype_no_block", cg("build", "-p", "noblock"), 2, [r"no systype block matched"])
    check("device_host", cg("build", "-p", "gpu"), 0, [r"TUs=2 re-indexed=2", r"skipped=0"])
    check("strict_host", cg("build", "-p", "strict"), 2, [r"only inside a Slurm job"])
    check("make_fail", cg("build", "-p", "badmake"), 2, [r"make dry run failed"])
    code, out = sh(["git", "status", "--porcelain", "--ignored"], cwd=repo)
    results["tree_unchanged"] = (code == 0 and out.strip() == "", out)
    check("model_keys_blanked", sh([sys.executable, "-c",
                                    "import os,cograph.guard as g; g.scrub_own_env(); "
                                    "print(sorted(k for k in os.environ if 'API_KEY' in k), os.environ['GRAPHIFY_BACKEND'])"],
                                   cwd=work, env=dict(env, ANTHROPIC_API_KEY="x", OPENAI_API_KEY="y")), 0, [r"^\[\] none"])
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", required=True)
    args = ap.parse_args()
    work = os.path.abspath(args.work)
    res = run_suite(PKG_ROOT, os.path.join(work, "real"))
    gaps = {k: res.pop(k) for k in list(res) if k.startswith("gap_")}
    bad = [k for k, (ok, _) in res.items() if not ok]
    for k, (ok, why) in res.items():
        print("%-20s %s" % (k, "PASS" if ok else "FAIL"))
        if not ok:
            print("    " + why.replace("\n", "\n    "))
    gate_ok = True
    for i, (f, old, new, must_fail) in enumerate(MUTATIONS):
        if not res.get(must_fail, (False,))[0]:
            print("MUTATION %d: check %s does not pass on the real package, so the gate proves nothing" % (i, must_fail))
            gate_ok = False
            continue
        mdir = os.path.join(work, "mut%d" % i)
        if os.path.isdir(mdir):
            shutil.rmtree(mdir)
        shutil.copytree(os.path.join(PKG_ROOT, "cograph"), os.path.join(mdir, "pkg", "cograph"))
        path = os.path.join(mdir, "pkg", f)
        src = open(path).read()
        olds, news = (old, new) if isinstance(old, tuple) else ((old,), (new,))
        bad_pat = [o for o in olds if src.count(o) != 1]
        if bad_pat:
            print("MUTATION %d %s: pattern %r not found exactly once" % (i, f, bad_pat[0][:40]))
            gate_ok = False
            continue
        for o, n_ in zip(olds, news):
            src = src.replace(o, n_)
        open(path, "w").write(src)
        old = olds[-1]
        mres = run_suite(os.path.join(mdir, "pkg"), os.path.join(mdir, "run"))
        caught = not mres[must_fail][0]
        gate_ok &= caught
        print("MUTATION %d %-28s -> %-16s %s" % (i, old[:28], must_fail, "caught" if caught else "NOT CAUGHT"))
    for k, (ok, why) in gaps.items():
        print("%-20s %s" % (k, "GAP CLOSED: move it to the checks" if ok else "KNOWN GAP (fails as expected)"))
    verdict = not bad and gate_ok
    print("VERDICT %s: %d/%d checks pass, mutation gate %s, known gaps open %d" % (
        "PASS" if verdict else "FAIL", len(res) - len(bad), len(res), "ok" if gate_ok else "FAILED",
        sum(1 for ok, _ in gaps.values() if not ok)))
    sys.exit(0 if verdict else 1)


if __name__ == "__main__":
    main()
