"""cograph command line. Queries are read-only; build/refresh run inside a batch job."""
import argparse
import os
import sys

from . import __version__
from .guard import die, scrub_own_env


AGENT_HELP = """cograph: compiler-accurate call/field graph of ONE commit + Config + systype (header line says which).
  cograph q -p PROF "callers F" "fields S::m --writes-only" "path A B"   several questions, one header
  callers|callees F [--depth N]   path A B   fields S::m [--writes-only]   explain X   outline FILE   find PAT [--kind fn]
  diff -p PROF OTHER [--what functions|writers|calls]     stats (partial / not-indexed TUs)
Rules: ask cograph first, then read only the file:line ranges it gives. Bare names that are ambiguous list candidates
(exit 3): repeat with the qualified name. NOT FOUND says whether the name occurs in the source at that commit.
Absence is not proof: check the partial count in the header. STALE in the header = the branch moved; refresh first.
Calls through functors launched inside library templates are not yet edges (v0.2). No model is ever called."""


def _ctx(target, args):
    from .query import Ctx
    from .site import db_path, load_profile
    meta = getattr(args, "meta", False)
    if target.endswith(".sqlite") or os.sep in target:
        return Ctx(target, None, args.max, args.json_out, args.json, meta)
    prof = load_profile(target)
    return Ctx(db_path(prof), prof["repo"], args.max, args.json_out, args.json, meta)


def _dispatch(Q, c, args):
    if args.cmd in ("callers", "callees"):
        Q.cmd_callers(c, args.symbol, args.depth, "in" if args.cmd == "callers" else "out")
    elif args.cmd == "path":
        Q.cmd_path(c, args.src, args.dst, args.hops)
    elif args.cmd == "fields":
        Q.cmd_fields(c, args.symbol, args.writes_only)
    elif args.cmd == "explain":
        Q.cmd_explain(c, args.symbol)
    elif args.cmd == "find":
        Q.cmd_find(c, args.pattern, set(args.kind) if args.kind else None)
    elif args.cmd == "outline":
        Q.cmd_outline(c, args.file)
    elif args.cmd == "stats":
        Q.cmd_stats(c)
    else:
        die("command %s is not available here" % args.cmd)


def main(argv=None):
    scrub_own_env()
    ap = argparse.ArgumentParser(prog="cograph", description=__doc__)
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd")

    for name in ("build", "refresh"):
        b = sub.add_parser(name, help="index the profile's tree at a git ref (incremental; inside a batch job)")
        b.add_argument("-p", "--profile", required=True)
        b.add_argument("--ref", help="git ref (default: the profile's \"ref\", else HEAD)")
        b.add_argument("-j", "--jobs", type=int)
        b.add_argument("--full", action="store_true", help="ignore the existing database")

    def q(name, helptext, *pos, **extra):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("-p", "--profile", dest="target", required=True, help="profile name or path to a .sqlite")
        for a in pos:
            if isinstance(a, tuple):
                p.add_argument(a[0], nargs=a[1])
            else:
                p.add_argument(a)
        p.add_argument("--max", type=int, default=None, help="hits printed (default 20, diff --list: all; all go to --json)")
        p.add_argument("--json", action="store_true", help="print the full result as JSON instead of text")
        p.add_argument("--json-out", help="also write the full result as JSON to this file")
        p.add_argument("--meta", action="store_true", help="full header (build time, libclang, not-indexed count)")
        for k, v in extra.items():
            p.add_argument("--" + k.replace("_", "-"), **v)
        return p

    q("callers", "functions calling SYMBOL (CALL edges only)", "symbol", depth=dict(type=int, default=1))
    q("callees", "functions SYMBOL calls (CALL edges only)", "symbol", depth=dict(type=int, default=1))
    q("path", "shortest call path SRC -> DST (CALL edges only)", "src", "dst", hops=dict(type=int, default=12))
    q("fields", "functions reading/writing a field or global", "symbol",
      writes_only=dict(action="store_true"))
    q("explain", "callers, callees, writes and reads of a symbol; members of a type", "symbol")
    q("find", "symbols whose name contains PATTERN", "pattern",
      kind=dict(action="append", help="only these kinds (fn, method, static_method, field, var, struct, class, ...)"))
    q("outline", "symbols defined in FILE under the active configuration", "file")
    q("stats", "edge counts, partial and not-indexed TUs")
    d = q("diff", "functions and field writers present in only one of two databases", "other")
    d.add_argument("--what", choices=("all", "functions", "writers", "calls"), default="all")
    d.add_argument("--only", help="keep entries whose name or file matches this regex")
    d.add_argument("--list", action="store_true", help="list entries instead of counts per directory")
    q("q", "several queries in one call: cograph q -p PROF \"callers X\" \"fields Y --writes-only\"", ("items", "+"))
    sub.add_parser("agent-help", help="usage card for agent briefs")

    args = ap.parse_args(argv)
    if getattr(args, "max", 0) is None:
        args.max = 10 ** 9 if getattr(args, "list", False) else 20
    if not args.cmd:
        ap.print_help()
        sys.exit(2)
    if args.cmd == "agent-help":
        print(AGENT_HELP)
        return
    if args.cmd in ("build", "refresh"):
        from .build import build
        from .site import load_profile
        prof = load_profile(args.profile)
        sys.exit(build(prof, args.ref or prof.get("ref") or "HEAD", args.jobs, args.full))

    from . import query as Q
    c = _ctx(args.target, args)
    if args.cmd == "diff":
        other = _ctx(args.other, args)
        c.header()
        other.header()
        Q.cmd_diff(c, other, args.what, args.only, args.list)
        return
    c.header()
    if args.cmd != "q":
        _dispatch(Q, c, args)
        return
    import shlex
    worst = 0
    for item in args.items:
        toks = shlex.split(item)
        if not toks or toks[0] in ("q", "diff", "build", "refresh", "agent-help"):
            print("> %s\nskipped: not a single query" % item)
            continue
        try:
            sub_args = ap.parse_args([toks[0], "-p", args.target, "--max", str(args.max)] + toks[1:] +
                                     (["--json"] if args.json else []))
        except SystemExit as exc:
            worst = max(worst, exc.code or 0)
            continue
        if not args.json:
            print("> %s" % item)
        c.reset()
        c.maxn = sub_args.max
        try:
            _dispatch(Q, c, sub_args)
        except SystemExit as exc:
            worst = max(worst, exc.code or 0)
    sys.exit(worst)
