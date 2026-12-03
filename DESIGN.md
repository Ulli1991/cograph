# Design decisions

Each rule here was paid for by a mistake in a real workflow; the reason is given with it.

## What is indexed

- **The build's own view.** A `git archive` snapshot of one commit, with the local Config/systype files
  copied in; the project's Makefile runs (`make -n -B`) inside the snapshot, so anything it generates at
  parse time (config headers) lands there and never in the source tree. A test checks the source tree is
  byte-unchanged afterwards.
- **Real compile lines.** Flags come from the dry run, MPI/HDF5 wrappers are expanded by the wrapper itself.
  Only front-end flags are kept (-I/-D/-U/-std/-include/-x/-fopenmp...).
- **One database per Config and systype.** Device TUs are parsed as their compiler sees the host side
  (`-x hip --offload-host-only` for hipcc, `-x cuda --cuda-host-only` for nvcc). Stripping device flags
  and parsing as plain C++ would give a macro set that matches no build. Compare systypes with `diff`.
- **Fail closed.** No compile lines, a failed dry run, a systype that no Makefile mentions, a missing
  libclang: exit 2. Never an empty graph that looks like an answer.

## Freshness and safety

- **Content hashes, not mtimes.** `git archive` stamps files with the commit time. A TU is re-indexed
  when its front-end arguments or the content of any file it includes changed.
- **Atomic replacement.** Built on node-local storage, copied beside the final name, renamed. Queries
  open `mode=ro&immutable=1`: no lock traffic on Lustre/GPFS/NFS; safe because a rebuild is a new inode.
- **Every query starts with the commit, Config digest, systype and build time,** and `STALE` when the
  ref has moved since.
- **No model call reachable.** API-key variables are removed from this process and every subprocess.

## Output

- Header line, one verdict line, then one line per hit with `file:line`; `--max` caps the text,
  `--json` prints everything as JSON instead, `--json-out FILE` also writes it.
- Hits from TUs that parsed with errors are marked `[partial]`. An empty answer states how many TUs were
  partial or not indexed: a missing edge is not proof.
- Ambiguous names list every candidate and exit 3; nothing is picked silently.
- `path`, `callers`, `callees` follow call edges only (CALL, DYNAMIC). Containment or include
  relations never enter a call path.

## Tests

Known answers on a synthetic fixture, each derived from the fixture source itself (line numbers and
writers can be read off the files). Then a mutation gate: each planted break in cograph must make a named
check fail, and that check must pass on the unmutated package first.

## Planned

- v0.2: LAUNCH edges (functor constructed and passed to a parallel dispatch -> its `operator()`) and
  INSTANTIATES edges (specialisation -> primary template), so kernels dispatched through named functors have
  callers; ADDR split into mutable and const; writes through array-view `operator()` and atomic macros as
  WRITE on the target; acceptance against the object list of a real build of the same Config and systype.
- Effective macro sets by calling an external macro-state script given in the profile (no second implementation),
  symmetric two-sided diff.
- `affected <git range>`: changed lines -> functions -> callers.
- Profile-extensible environment whitelist for subprocesses (module, MPI and loader variables), API keys always removed.
- Not planned: MCP server, clustering, any language-model pass, HTML reports.
