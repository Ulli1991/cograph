"""libclang indexer (ctypes, stable C API): symbols and CALL/READ/WRITE/ADDR edges per translation unit.

Ported from cpp_graph.py (U. Steinwandel). Additions: include tracking per TU (for header-aware refresh),
DYNAMIC marking of virtual calls, no platform defaults, Python 3.6.
"""
import ctypes
import ctypes.util
import glob
import os
import re
import subprocess
import sys

from .guard import clean_env, die

KIND_NAMES = {1: "typedef", 2: "fn", 3: "var", 4: "field", 5: "enum_const", 13: "enum", 14: "struct",
              15: "union", 16: "class", 17: "namespace", 19: "static_var", 20: "static_method",
              21: "method", 22: "ctor", 23: "dtor", 24: "conv_fn", 25: "type_alias", 27: "concept"}
CALLABLE = {"fn", "method", "static_method", "ctor", "dtor", "conv_fn"}
DATA = {"field", "var", "static_var"}
ROLE_READ, ROLE_WRITE, ROLE_CALL, ROLE_DYNAMIC, ROLE_ADDR = 1 << 3, 1 << 4, 1 << 5, 1 << 6, 1 << 7
_SCOPE_RE = re.compile(r"@(?:N|S|ST>[^@]*|U|E)@([A-Za-z_][A-Za-z0-9_]*)")


def qname_of(usr, name):
    if not usr or not name:
        return name or ""
    scopes = _SCOPE_RE.findall(usr.split("#", 1)[0])
    if scopes and scopes[-1] == name:
        scopes = scopes[:-1]
    return "::".join(scopes + [name])


def _out(cmd):
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             env=clean_env(), universal_newlines=True)
        o, _ = p.communicate()
        return o.strip() if p.returncode == 0 else ""
    except OSError:
        return ""


def find_libclang(prof):
    """Profile path, then LIBCLANG_PATH, llvm-config, clang on PATH, xcrun (macOS); absolute path only."""
    cands = [prof.get("libclang"), os.environ.get("LIBCLANG_PATH")]
    libdir = _out(["llvm-config", "--libdir"])
    if libdir:
        cands += sorted(glob.glob(os.path.join(libdir, "libclang.*")))
    clang = _out(["which", "clang"])
    if clang:
        cands += sorted(glob.glob(os.path.join(os.path.dirname(os.path.realpath(clang)), "..", "lib", "libclang.*")))
    if sys.platform == "darwin":
        xc = _out(["xcrun", "--find", "clang"])
        if xc:
            cands.append(os.path.join(os.path.dirname(xc), "..", "lib", "libclang.dylib"))
    for c in cands:
        if c and os.path.isfile(c):
            return os.path.realpath(c)
    die("libclang not found: set \"libclang\" in the profile or LIBCLANG_PATH (e.g. module load clang/21)")


def resource_dir(libclang):
    """Clang's builtin headers next to the library (stddef.h, omp.h if shipped)."""
    base = os.path.dirname(libclang)
    for d in sorted(glob.glob(os.path.join(base, "clang", "*")), reverse=True):
        if os.path.isdir(os.path.join(d, "include")):
            return d
    return None


def macos_sysroot():
    return _out(["xcrun", "--show-sdk-path"]) if sys.platform == "darwin" else ""


class CXString(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p), ("private_flags", ctypes.c_uint)]


class CXCursor(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_int), ("xdata", ctypes.c_int), ("data", ctypes.c_void_p * 3)]


class CXIdxLoc(ctypes.Structure):
    _fields_ = [("ptr_data", ctypes.c_void_p * 2), ("int_data", ctypes.c_uint)]


class CXIdxContainerInfo(ctypes.Structure):
    _fields_ = [("cursor", CXCursor)]


class CXIdxEntityInfo(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_int), ("templateKind", ctypes.c_int), ("lang", ctypes.c_int),
                ("name", ctypes.c_char_p), ("USR", ctypes.c_char_p), ("cursor", CXCursor),
                ("attributes", ctypes.c_void_p), ("numAttributes", ctypes.c_uint)]


class CXIdxDeclInfo(ctypes.Structure):
    _fields_ = [("entityInfo", ctypes.POINTER(CXIdxEntityInfo)), ("cursor", CXCursor), ("loc", CXIdxLoc),
                ("semanticContainer", ctypes.POINTER(CXIdxContainerInfo)),
                ("lexicalContainer", ctypes.POINTER(CXIdxContainerInfo)),
                ("isRedeclaration", ctypes.c_int), ("isDefinition", ctypes.c_int), ("isContainer", ctypes.c_int),
                ("declAsContainer", ctypes.POINTER(CXIdxContainerInfo)), ("isImplicit", ctypes.c_int),
                ("attributes", ctypes.c_void_p), ("numAttributes", ctypes.c_uint), ("flags", ctypes.c_uint)]


class CXIdxEntityRefInfo(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_int), ("cursor", CXCursor), ("loc", CXIdxLoc),
                ("referencedEntity", ctypes.POINTER(CXIdxEntityInfo)),
                ("parentEntity", ctypes.POINTER(CXIdxEntityInfo)),
                ("container", ctypes.POINTER(CXIdxContainerInfo)), ("role", ctypes.c_uint)]


class CXIdxIncludedFileInfo(ctypes.Structure):
    _fields_ = [("hashLoc", CXIdxLoc), ("filename", ctypes.c_char_p), ("file", ctypes.c_void_p),
                ("isImport", ctypes.c_int), ("isAngled", ctypes.c_int), ("isModuleImport", ctypes.c_int)]


DIAG_CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
INC_CB = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(CXIdxIncludedFileInfo))
DECL_CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.POINTER(CXIdxDeclInfo))
REF_CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.POINTER(CXIdxEntityRefInfo))


class IndexerCallbacks(ctypes.Structure):
    _fields_ = [("abortQuery", ctypes.c_void_p), ("diagnostic", DIAG_CB), ("enteredMainFile", ctypes.c_void_p),
                ("ppIncludedFile", INC_CB), ("importedASTFile", ctypes.c_void_p),
                ("startedTranslationUnit", ctypes.c_void_p), ("indexDeclaration", DECL_CB),
                ("indexEntityReference", REF_CB)]


_W = {}


def _bind(lib):
    P = ctypes.POINTER
    sig = {
        "clang_createIndex": ([ctypes.c_int, ctypes.c_int], ctypes.c_void_p),
        "clang_IndexAction_create": ([ctypes.c_void_p], ctypes.c_void_p),
        "clang_indexLoc_getFileLocation": ([CXIdxLoc, P(ctypes.c_void_p), P(ctypes.c_void_p), P(ctypes.c_uint),
                                            P(ctypes.c_uint), P(ctypes.c_uint)], None),
        "clang_getFileName": ([ctypes.c_void_p], CXString),
        "clang_getCursorSemanticParent": ([CXCursor], CXCursor),
        "clang_getCursorSpelling": ([CXCursor], CXString),
        "clang_getCursorUSR": ([CXCursor], CXString),
        "clang_getNumDiagnosticsInSet": ([ctypes.c_void_p], ctypes.c_uint),
        "clang_getDiagnosticInSet": ([ctypes.c_void_p, ctypes.c_uint], ctypes.c_void_p),
        "clang_getDiagnosticSeverity": ([ctypes.c_void_p], ctypes.c_uint),
        "clang_getDiagnosticSpelling": ([ctypes.c_void_p], CXString),
        "clang_disposeDiagnostic": ([ctypes.c_void_p], None),
        "clang_getCString": ([CXString], ctypes.c_char_p),
        "clang_disposeString": ([CXString], None),
        "clang_getClangVersion": ([], CXString),
        "clang_indexSourceFileFullArgv": ([ctypes.c_void_p, ctypes.c_void_p, P(IndexerCallbacks), ctypes.c_uint,
                                           ctypes.c_uint, ctypes.c_char_p, P(ctypes.c_char_p), ctypes.c_int,
                                           ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint],
                                          ctypes.c_int),
    }
    for name, (args, res) in sig.items():
        fn = getattr(lib, name)
        fn.argtypes = args
        fn.restype = res


def _s(lib, cx):
    v = lib.clang_getCString(cx)
    r = v.decode("utf-8", "replace") if v else ""
    lib.clang_disposeString(cx)
    return r


def clang_version(libclang):
    lib = ctypes.CDLL(libclang)
    _bind(lib)
    return _s(lib, lib.clang_getClangVersion())


def worker_init(libclang, tree, prefixes, extra_args):
    lib = ctypes.CDLL(libclang)
    _bind(lib)
    idx = lib.clang_createIndex(0, 0)
    _W.update(lib=lib, act=lib.clang_IndexAction_create(idx), tree=tree.rstrip(os.sep) + os.sep,
              prefixes=tuple(prefixes), extra=list(extra_args))


def index_tu(task):
    """task = (rel_tu, front_end_args) -> (rel_tu, rc, n_err, n_fatal, first_err, symbols, edges, deps)."""
    rel_tu, fe_args = task
    lib, tree, prefixes = _W["lib"], _W["tree"], _W["prefixes"]
    tu_path = os.path.join(tree, rel_tu)
    argv = ["clang"] + fe_args + _W["extra"] + ["-Wno-everything", "-ferror-limit=50", "-c", tu_path]
    fcache, symbols, edges, deps = {}, {}, set(), set()
    diag = [0, 0, ""]

    def rel_of(path):
        if not path:
            return None
        p = os.path.realpath(path)
        if not p.startswith(tree):
            return None
        r = p[len(tree):]
        return r if r.startswith(prefixes) else None

    def loc(l):
        fp, cf = ctypes.c_void_p(), ctypes.c_void_p()
        ln, col, off = ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint()
        lib.clang_indexLoc_getFileLocation(l, ctypes.byref(fp), ctypes.byref(cf), ctypes.byref(ln),
                                           ctypes.byref(col), ctypes.byref(off))
        if not cf.value:
            return None, 0
        if cf.value not in fcache:
            fcache[cf.value] = rel_of(_s(lib, lib.clang_getFileName(cf)))
        return fcache[cf.value], ln.value

    def caller(container, parent):
        if parent:
            p = parent.contents
            nm = p.name.decode("utf-8", "replace") if p.name else ""
            if nm and nm != "operator()" and not nm.startswith("(lambda"):
                return (p.USR.decode("utf-8", "replace") if p.USR else ""), nm
        if container:
            cur = container.contents.cursor
            for _ in range(12):  # walk out of lambdas (Kokkos::parallel_for bodies) to the named function
                sp = _s(lib, lib.clang_getCursorSpelling(cur))
                if sp and sp != "operator()" and not sp.startswith(("(lambda", "(unnamed")):
                    usr = _s(lib, lib.clang_getCursorUSR(cur))
                    if usr:
                        return usr, sp
                cur = lib.clang_getCursorSemanticParent(cur)
        return "", ""

    @DIAG_CB
    def on_diag(client, dset, reserved):
        for i in range(lib.clang_getNumDiagnosticsInSet(dset)):
            d = lib.clang_getDiagnosticInSet(dset, i)
            sev = lib.clang_getDiagnosticSeverity(d)
            if sev >= 3:
                diag[0] += 1
                diag[1] += sev >= 4
                if not diag[2]:
                    diag[2] = _s(lib, lib.clang_getDiagnosticSpelling(d))[:300]
            lib.clang_disposeDiagnostic(d)

    @INC_CB
    def on_inc(client, info):
        f = info.contents.file
        if f:
            r = rel_of(_s(lib, lib.clang_getFileName(f)))
            if r:
                deps.add(r)
        return None

    @DECL_CB
    def on_decl(client, info_p):
        info = info_p.contents
        f, ln = loc(info.loc)
        if f is None:
            return
        ent = info.entityInfo.contents
        kind = KIND_NAMES.get(ent.kind)
        if not kind or kind == "namespace" or not ent.name or not ent.USR:
            return
        name = ent.name.decode("utf-8", "replace")
        if name.startswith("operator"):
            return
        usr = ent.USR.decode("utf-8", "replace")
        isdef = 1 if info.isDefinition else 0
        prev = symbols.get(usr)
        if prev is None or (isdef and not prev[6]) or not prev[4]:
            symbols[usr] = (usr, name, qname_of(usr, name), kind, f, ln, isdef)

    @REF_CB
    def on_ref(client, ref_p):
        r = ref_p.contents
        f, ln = loc(r.loc)
        if f is None:
            return
        ent = r.referencedEntity.contents
        if not ent.name or not ent.USR:
            return
        t_usr = ent.USR.decode("utf-8", "replace")
        if t_usr.startswith("c:@N@std@"):
            return
        t_kind = KIND_NAMES.get(ent.kind, "other")
        t_name = ent.name.decode("utf-8", "replace")
        if t_name.startswith("operator") and t_kind in CALLABLE:
            return
        s_usr, _ = caller(r.container, r.parentEntity)
        if not s_usr or s_usr == t_usr:
            return
        roles, bits = [], r.role
        if bits & ROLE_CALL:
            roles.append("DYNAMIC" if bits & ROLE_DYNAMIC else "CALL")
        if t_kind in DATA:
            if bits & ROLE_WRITE:
                roles.append("WRITE")
            elif bits & ROLE_ADDR:
                roles.append("ADDR")
            elif bits & ROLE_READ:
                roles.append("READ")
        if not roles:
            return
        if t_usr not in symbols:
            symbols[t_usr] = (t_usr, t_name, qname_of(t_usr, t_name), t_kind, "", 0, 0)
        for rl in roles:
            edges.add((s_usr, t_usr, rl, f, ln))

    cbs = IndexerCallbacks(diagnostic=on_diag, ppIncludedFile=on_inc, indexDeclaration=on_decl,
                           indexEntityReference=on_ref)
    cargs = (ctypes.c_char_p * len(argv))(*[a.encode("utf-8") for a in argv])
    rc = lib.clang_indexSourceFileFullArgv(_W["act"], None, ctypes.byref(cbs), ctypes.sizeof(cbs),
                                           0x4, None, cargs, len(argv), None, 0, None, 0)
    deps.add(rel_tu)
    return rel_tu, rc, diag[0], diag[1], diag[2], list(symbols.values()), list(edges), sorted(deps)
