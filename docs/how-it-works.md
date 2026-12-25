# How litecodegraph works

Indexing is local: tree-sitter parses each source file (some
languages are parsed again to collect dependencies), a resolver
turns call/import/extends sites into edges between qualified
symbol IDs, and everything lands in one SQLite file (with an FTS5
index for symbol search). Queries are indexed SQLite lookups,
opened read-only. There is no daemon, no cloud call, and no LLM
anywhere in the pipeline — the same source produces the same
graph.

The design rule is **conservative resolution**: when a call target
cannot be determined statically (dynamic dispatch, an external
package, an ambiguous receiver), the indexer aims to store no
edge rather than guess one. That is the intent, not yet a
guarantee: some import-derived edges can still point at symbols
that were not indexed (for example a renamed JS default import or
an import of a missing module), and some unknown-receiver calls
are attributed by a unique-name heuristic. Absence of an edge is
not proof that a call does not exist; treat the graph as a
strong, fast hint and verify before a refactor.

## Where the database lives (DB binding)

Default DB path: `~/.codegraph/<project_name>-<root-hash>.db`, where the
hash is of the project's absolute root path — so two same-named projects
in different directories get distinct DBs instead of sharing (and
pruning) one. Each DB also stores its project root and last-indexed
time (`codegraph stats` shows both).

Bare queries (no `--db`) resolve the DB bound to the current directory
or a parent directory; they never fall back to the most recently
modified DB, so running a query outside an indexed project errors
instead of silently answering from another project. Pass
`--db <path>` to query a specific DB from anywhere.

Databases from before root binding (`~/.codegraph/<project_name>.db`)
are not used automatically — re-run `codegraph index <project>` to
create a bound DB (or pass the old file explicitly with `--db`).
Indexing a different project into an existing DB rebinds it with a full
reindex rather than merging the two projects.

Queries open the DB read-only (`mode=ro`): a query never creates
or migrates a database, an explicitly passed `--db` must already
exist and be a litecodegraph index, and a plain-text or foreign
file errors instead of being mutated. Symmetrically, indexing
refuses to overwrite an existing destination that is not a
litecodegraph database — `--force` will not destroy an unrelated
file that a typo'd `--db` points at.

The stored project root is DB-controlled input, and how far it
is trusted depends on how the DB was chosen. For an auto-bound
DB (a bare query resolved through your cwd or a parent
directory) the stored root must match that binding, and a
default-named DB (`<name>-<root-hash>.db`) in the default
location must match its filename binding — in those flows a
crafted DB cannot redirect `show` source reads to a root of its
own choosing. With an explicit `--db` at a custom path, you
chose that DB file, so its stored root is trusted as the
project root, subject to the root existing and being a
directory, the source path staying inside it (symlinks
resolved), and the content hash matching the indexed hash.
That hash is itself DB-controlled, so a crafted explicit DB
that sets root and hash consistently can direct `show` at
source under that root — only pass `--db` for a DB you trust.

## Qualified symbol IDs

Symbols are identified by qualified IDs:

- `file.py::Class.method` for Python/JS/TS methods (nested classes
  included, e.g. `file.py::Outer.Inner.deep`)
- `file.go::Type::Method` / `file.rs::Type::method` for Go/Rust

`callers`/`blast`/`show`/`search` accept a bare name (`run`), a
qualified name (`A.run`, partial `Inner.deep` included), or a full ID
(`mod.py::A.run`). `blast` also accepts a file path as its target.

### Ambiguity is reported, never narrowed

A bare name that matches several symbols is never silently narrowed to
one: `show`/`blast` report all candidates (qualified ID, file, line),
and `callers` lists callers separately per candidate. Re-run with a
qualified name or full ID to pick one.

### Which call sites resolve

- Call sites whose receiver type cannot be determined and whose
  method name is ambiguous (e.g. `obj.run()` where two classes
  define `run`) get no edge. When exactly one class defines the
  method, a unique-name heuristic attributes the call to it —
  usually right, not guaranteed.
- `self.run()`/`this.run()`, `ClassName.method()`, and
  `ClassName().method()` resolve to the named class; an explicit
  container without the method gets no edge rather than a guessed one.
- Python `import mod` / `from mod import A as B` calls resolve to the
  original symbol (`mod.py::A.run`), and `from mod import *` calls
  resolve to the names `mod` actually exports (its literal `__all__`,
  or public top-level names when it has none) — names it does not
  export get no edge.
- Blast radius reports each caller once, at its shortest hop, so call
  cycles do not repeat nodes across hops.

Databases created before qualified IDs are detected (no `id_version`
marker) and force-reindexed once automatically on the next
`index`/`watch` run.

## Incremental indexing

Re-running `index` skips unchanged files (mtime + content-hash check),
but re-resolves unchanged importers of a changed/new/deleted file
(transitively), aiming to match a force index — changing a
wildcard target or a Rust/Go target symbol should update callers
the same way. That equivalence is a design goal with known gaps,
not a guarantee; use `--force` for a from-scratch rebuild when in
doubt.

Symlinks: directory symlinks are never followed. A file symlink
whose target resolves inside the project root is indexed under
the link's path; a file symlink resolving outside the root is
neither indexed nor read, and is reported in the index result's
`skipped_outside_root` list. The same policy applies to `watch`
snapshots, `go.mod`/`.litecodegraph.json` config reads, and
`show` source reads.

If files (or `go.mod`) cannot be read, the index is incomplete:
the result reports `failed`/`complete: false`, the CLI exits
nonzero (the MCP index tool returns `isError`), and the
incompleteness is persisted in the DB so later queries surface
it: `stats` JSON carries `complete`/`failed`, `show`/`callers`/
`blast` JSON carries `index_complete`/`index_failed`
(`null` = a DB that predates completeness tracking), and the
text renderings (CLI text and the MCP search/callers/blast/
stats tools) carry a warning line when incomplete
(callers/blast/search/stats also when completeness is
unknown). The one exception is
`search --json`, whose stdout stays a bare list of symbol rows
for compatibility; its completeness warning goes to stderr
instead. An unreadable `go.mod` is not treated as an
absent one: Go cross-package edges are dropped rather than
guessed by directory-suffix matching.

`codegraph watch <dir>` is a polling file watcher (no external deps)
that keeps the DB fresh as you edit; add `--once` for a single check
(CI-friendly), `--interval N` to change the poll period (default
2 seconds), or `--quiet` for scripting.

## Import-prefix remapping

When a project's *import names* don't match its *filesystem layout* (a
package `myorg` that lives under `crates/myorg/`, a monorepo, a `src/`
layout with a different top-level name), drop a `.litecodegraph.json`
at the project root — it's auto-detected there (not in the directory
you run the command from) — or pass `--import-map <file>`:

```json
{ "import_map": { "myorg": "crates/myorg", "acme": "libs/acme" } }
```

Now `from myorg.util.x import y` resolves to `crates/myorg/util/x.py`
instead of the default `myorg/util/x.py`.

## Export and diff

- `codegraph export --format graphml` dumps the graph as GraphML for
  Neo4j, Gephi, or any graph visualizer; `--format json` (the default)
  emits `{"files": [...], "symbols": [...], "edges": [...]}`. Use
  `--out FILE` to write to a file instead of stdout.
- `codegraph diff before.db after.db` reports what changed in the call
  graph between two indexes — new/removed symbols and edges, plus a
  per-file impact summary. Use it in PR review to answer *"what did
  this change do to the call graph?"*

## Performance

Indexing is local tree-sitter parsing (some languages are parsed
again to collect dependencies) plus SQLite batch inserts;
queries are indexed SQLite lookups. No benchmark harness is
published yet, so no index-time or query-time numbers are claimed in
this documentation. (The `index` command prints the elapsed time of
your own run — that's your number, on your repo.)

## Design decisions

- **SQLite over Spanner** — local file, zero cost, no GCP lock-in.
  The concept is inspired by Google's SpannerCG; the implementation is
  deliberately the smallest thing that answers the same questions for
  one local project.
- **tree-sitter** — deterministic parsing, no LLM in the indexer.
- **FTS5** — full-text symbol search without an external search engine.
- **Batch inserts** (`executemany`) for indexing throughput.
- **N-hop blast** — configurable depth, not just 2 hops.
- **`show` command** — source + callers + callees in one view.

## Source layout

```
litecodegraph/
  __init__.py      # version
  __main__.py      # python -m litecodegraph
  cli.py           # argparse CLI entry point
  core.py          # DB schema, indexer, all query functions
  mcp.py           # stdio JSON-RPC MCP server (5 tools)
  tests/
    fixtures/      # Python/JS, Go, Rust, re-export test fixtures
    test_indexer.py
```
