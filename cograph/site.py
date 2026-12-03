"""Local site configuration: everything project- or machine-specific lives here, outside the repository.

File: $COGRAPH_CONFIG, else ~/.config/cograph/config.json.  JSON (Python 3.6 has no tomllib).
See examples/config.example.json for the keys.
"""
import json
import os

from .guard import die

DEFAULTS = {
    "make_dir": ".",          # directory (relative to the tree root) where `make -n` runs
    "make_args": [],          # extra make arguments, e.g. ["CONFIG=Config.sh"]
    "copy_in": {},            # {source: tree-relative destination}; source "tree:<path>" = file inside the snapshot
    "systype": None,          # value passed as <systype_var>=<systype> to make
    "systype_var": "SYSTYPE",
    "systype_check": True,    # fail unless the Makefiles mention the systype string
    "index_prefixes": [""],   # tree-relative prefixes whose symbols/edges are kept ("src/" for src only)
    "jobs": 8,
    "local_build_ok": False,
    "libclang": None,
    "compile_commands": None, # CMake projects: path to compile_commands.json instead of make
    "drop_flags": [],         # extra compiler flags to drop before parsing (regexes)
    "extra_args": [], "gcc_install_dir": True, "rocm_path": None, "extra_args_by_compiler": {},
    "path_prefix": None, "incremental_snapshot": True,         # front-end flags added to every TU (include paths of libraries, OpenMP headers)
}


def config_path():
    return os.environ.get("COGRAPH_CONFIG") or os.path.expanduser("~/.config/cograph/config.json")


def load_profile(name):
    path = config_path()
    if not os.path.isfile(path):
        die("no site config at %s (copy examples/config.example.json)" % path)
    with open(path) as fh:
        try:
            cfg = json.load(fh)
        except ValueError as exc:
            die("site config %s is not valid JSON: %s" % (path, exc))
    profiles = cfg.get("profiles", {})
    if name not in profiles:
        die("profile %r not in %s (have: %s)" % (name, path, ", ".join(sorted(profiles)) or "none"))
    chain, cur = [], name
    while cur:
        if cur in chain:
            die("profile inheritance loop: %s" % " -> ".join(chain + [cur]))
        if cur not in profiles:
            die("profile %r (base of %r) not in %s" % (cur, chain[-1], path))
        chain.append(cur)
        cur = profiles[cur].get("base")
    prof = dict(DEFAULTS)
    prof.update(cfg.get("defaults", {}))
    for p in reversed(chain):
        prof.update(profiles[p])
    prof["name"] = name
    for key in ("repo", "db_dir", "stage_dir"):
        if not prof.get(key):
            die("profile %r needs %r" % (name, key))
    prof["repo"] = os.path.realpath(os.path.expanduser(prof["repo"]))
    for key in ("db_dir", "stage_dir"):
        prof[key] = os.path.realpath(os.path.expanduser(prof[key]))
        if prof[key] == prof["repo"] or prof[key].startswith(prof["repo"] + os.sep):
            die("%s must be outside the source repo (zero writes to the tree)" % key)
    return prof


def db_path(prof):
    return os.path.join(prof["db_dir"], prof["name"] + ".sqlite")
