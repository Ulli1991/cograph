# cograph

Compiler-accurate code graphs for large C/C++ (and Kokkos) codes, built with libclang under the
project's real build configuration and queried from SQLite in milliseconds.

- **What is compiled is what is indexed.** The graph is built from a `git archive` snapshot of one commit,
  with your Config and systype files copied in; the project's own Makefile runs in dry-run mode there and
  its real compile lines are used. Inactive `#ifdef` branches and files the configuration does not compile
  are not in the graph. CMake projects use `compile_commands.json`.
- **Nothing is written to your source tree**, and no step can call a language model (API-key variables
  are removed from every subprocess).
- **Edges:** CALL, DYNAMIC (virtual call), READ, WRITE, ADDR on fields and globals. Calls inside lambdas
  (e.g. `Kokkos::parallel_for` bodies) are attributed to the enclosing function.
- **Honest output:** every query starts with the commit, configuration and build date (and `STALE` if the
  branch has moved), then one verdict line, then one line per hit with `file:line`. Hits from translation
  units that parsed with errors are marked `[partial]`; an empty answer says how many units were partial or
  not indexed, because a missing edge is not proof. Ambiguous names list the candidates instead of picking one.
- **Incremental and safe:** `refresh` re-indexes a unit when its compile line or any file it includes
  changed. Builds write a copy under a lock and swap it in when complete; queries open the database
  read-only.

Python 3.6+, standard library only. Needs libclang (any recent LLVM; `module load clang` on clusters,
`xcrun --find clang` → `../lib/libclang.dylib` on macOS).

## Quick start

1. Copy `examples/config.example.json` to `~/.config/cograph/config.json` (or point `COGRAPH_CONFIG` at it)
   and describe your checkout as a profile. The file stays on your machine; nothing in it goes into this repo.
2. Build (inside a batch job on clusters; set `"local_build_ok": true` on a workstation):

       python3 -m cograph build -p mycode_cpu

3. Query:

       python3 -m cograph callers -p mycode_cpu some_function
       python3 -m cograph fields  -p mycode_cpu MyStruct::some_field --writes-only

Other queries: `callees`, `path SRC DST` (call edges only), `explain`, `find`, `outline FILE`, `stats`,
`diff OTHER` (functions and field writers present in only one of two databases). All take `--max N` (default 20; `diff --list` prints all) and
`--json FILE` (full result as JSON).

A minimal Slurm job:

    #!/bin/bash
    #SBATCH -n 1 -c 8 -t 00:15:00
    module load clang
    python3 -m cograph refresh -p mycode_cpu -j 8

## Notes

- **The snapshot is the committed state.** Uncommitted local files are not in it. On cluster checkouts the
  systype block (or a local `Makefile.systype`) is often deliberately uncommitted: bring every such file in
  with `copy_in` (`{"/path/to/local/file": "tree/relative/destination"}`), or the systype check fails.
  A local file is written for the checkout it lives in: indexing a much older or newer ref with it can fail
  (e.g. a Makefile naming sources that ref does not have) or describe another build. Take files that are
  committed with `"tree:path"` (read from the indexed commit); cograph warns when a local file replaces a
  committed one with different content.
- **The systype is passed in make's environment**, never on the make command line (a command-line variable
  overrides the Makefile's own assignments, e.g. one that adds quotes). A profile without a systype removes
  any systype variable from the environment, so the caller's shell cannot change the graph.
- **C++ standard library headers come from the build compiler.** For a GCC compiler (also behind an MPI
  wrapper) cograph passes `--gcc-install-dir` from `<compiler> -print-libgcc-file-name`, so libclang does not
  fall back to an older system GCC (symptom: C++20 names such as `std::type_identity` unknown). Needs
  libclang >= 16; `"gcc_install_dir": false` in the profile turns it off.
- **Refresh cost.** The make dry run is cached under a key over the commit's non-code files (Makefiles,
  scripts, Configs), the list of code files, the copied files, the profile's build keys and the environment
  without per-job variables; editing a `.cc` or header reuses it. Files the Makefile generates while it is
  parsed must be present unchanged, else the dry run is repeated. A refresh of the same commit with the same
  compile lines keeps the database untouched. A new commit's snapshot is made from the profile's previous one
  by applying the commit diff. The BUILD line prints the time of each phase.
- **HIP.** TUs compiled by hipcc are parsed host-side as HIP with the HIP headers visible and
  `__HIP_PLATFORM_AMD__` defined; set `rocm_path` (or `ROCM_PATH`). `extra_args_by_compiler`
  (`{"hipcc": [...]}`) adds flags to one compiler's TUs only.
- **diff** compares qualified names (functions, field writers, calls); file paths are context only, shown
  relative to each side's source root (`path_prefix`, default the profile's `make_dir`).
- **An edge** is one (caller or accessor, target, role, file, line). A header line included by several
  translation units counts once.

## Limits (v0.1)

- Units compiled by device compiler wrappers (hipcc, nvcc) are listed as not indexed; index the CPU
  build of the same sources.
- Writes through macros that expand to atomic library calls are not yet WRITE edges on the target field.
- A virtual call is an edge to the base declaration (marked dynamic), not to every override.

## Tests

    python3 tests/run_tests.py --work /scratch/dir

Known-answer checks on a synthetic project, then a mutation gate: each planted break in cograph itself must
make a named check fail.
