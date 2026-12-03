"""cograph command line. Queries are read-only; build/refresh run inside a batch job."""
import argparse
import os
import sys

from . import __version__
from .guard import die, scrub_own_env


def _ctx(target, args):
    from .query import Ctx
    from .site import db_path, load_profile
    if target.endswith(".sqlite") or os.sep in target:
        return Ctx(target, None, args.max, args.json_out, args.json)
    prof = load_profile(target)
    return Ctx(db_path(prof), prof["repo"], args.max, args.json_out, args.json)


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
            p.add_argument(a)
        p.add_argument("--max", type=int, default=20, help="hits printed (all go to --json)")
        p.add_argument("--json", action="store_true", help="print the full result as JSON instead of text")
        p.add_argument("--json-out", help="also write the full result as JSON to this file")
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
    d.add_argument("--what", choices=("all", "functions", "writers"), default="all")

    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        sys.exit(2)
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
        Q.cmd_diff(c, other, args.what)
        return
    c.header()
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
        die("unknown command %s" % args.cmd)
