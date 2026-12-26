# How litecodegraph works

Indexing is local: tree-sitter parses each source file (some
languages are parsed again to collect dependencies), a resolver
turns call/import/extends sites into edges between qualified
symbol IDs, and everything lands in one SQLite file (with an FTS5
index for symbol search). Queries are indexed SQLite lookups,
opened read-only. There is no daemon, no cloud call, and no LLM
anywhere in the pipeline — the same source produces the same
graph.

The design rule is **conservative, endpoint-validated
resolution**: every stored edge references two indexed symbols
(foreign-key enforced), and a reference that cannot be
determined statically (dynamic dispatch, an external package, an
ambiguous name, an unknown receiver, a missing module/symbol) is
stored separately in `unresolved_edges` with a machine-readable
reason rather than guessed or stored as a dangling edge.
`stats` counts unresolved references by reason and
`export --format json` lists them. That still does not make
every edge correct — resolution is ◐ Partial — and absence of an
edge is not proof that a call does not exist; treat the graph as
a strong, fast hint and verify before a refactor.

Each edge/unresolved row carries `owner_file`, the file whose
declaration site generated it (for a Rust `implements` edge, the
impl file — not the type's file). Purging on reindex/delete is
owner-driven: deleting or reindexing one file never deletes
incoming edges owned by other files; if their target vanished
they are demoted to `unresolved_edges` with the owner preserved,
and promoted back if the target reappears. Promotion is narrow:
only a `missing_module`/`missing_symbol` row whose raw target
was emitted as a concrete candidate symbol ID (candidate
provenance, stored in `unresolved_edges.promotable`) can
promote. `external`, `ambiguous_symbol`, `unknown_receiver`,
and `incomplete_index` rows — and missing rows that only carry
a raw spelling — never promote, even when the spelling
coincides with an existing symbol ID (an external Go import
path `utils.go` beside a local `utils.go::Compute` stays
unresolved external). Rows in DBs predating the provenance
column default to never-promote until their owner is
re-resolved by dependency invalidation or a reindex. Endpoint foreign keys
are deferred `NO ACTION` (not `CASCADE`) for exactly this
reason; the indexer revalidates stored edges before commit and
the FK check at commit is the backstop.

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
- `file.rs::<Type as Trait>::method` for Rust trait impls
- `file.py::@module` for module-level references (synthetic
  sentinel; a real `def file()` keeps `file.py::file`)

`callers`/`blast`/`show`/`search` accept a bare name (`run`), a
qualified name (`A.run`, partial `Inner.deep` included), or a full ID
(`mod.py::A.run`). `blast` also accepts a file path as its target:
it seeds every declaration in the file (plus its `@module`
node, listed as `seed_ids` in JSON), so callers of any
declaration are reported; intra-file callers are seeds, not
affected nodes. A target that is neither a symbol nor an
indexed file is an error, not an empty result. JSON output
carries canonical full IDs everywhere (`blast` hops,
`callers`, `show`/`explore` relations and symbols); only the
text rendering shortens them for display.

### Structured show / explore

`show` and `explore` (CLI `--json`, MCP `codegraph_show` /
`codegraph_explore`) return a versioned envelope
(`schema_version: 1`) designed for one-call agent context:
root symbol(s) with signature, `file:line` and a numbered
source window; caller/callee/extends/unresolved relations
(show) or breadth-first symbols + edges (explore), all with
full IDs. `explore` also accepts a question: keywords are
extracted deterministically (no embeddings, no LLM), symbols
are scored by name/qualified/file matches, and the best
candidates above a score floor become traversal roots (the
single best candidate always roots, however weak — the one
exception to the floor) — candidates are labelled proposals
with scores, never identity claims, and a symbol lookup that
is ambiguous still returns candidates instead of a ranked
pick. Candidate caps: at most 500 matching rows are scanned
(hitting the cap nulls `candidates_total`), at most 10
candidates are returned, and candidates appear on the first
page only, packed after symbols so they cannot starve them.

`max_chars` (default 12000, range 2048–100000) is the primary
budget and bounds the exact escaped, compact serialized JSON
envelope. Items are packed whole or omitted — IDs are never
truncated and the JSON is never cut mid-string — and
`coverage` reports returned/total counts, `truncated`, and
the reasons (`max_chars`, `limit`, `max_symbols`,
`max_source_lines`, `traversal_cap`, `edge_cap`,
`candidate_cap`, `unresolved_cap`). The budget invariant
holds for error envelopes too: echoed symbols, questions, DB
paths and validation messages are capped, and `index.failed`
is a bounded sample (3 echo-capped paths plus
`failed_count`/`failed_truncated`). `limit`/`max_symbols`
are secondary per-page caps. `next_cursor` continues the
deterministic item order; a cursor is pinned to the index
generation (a content hash of the stored graph, also reported
by `stats` and the index result) and to a fingerprint of the
query parameters, so a changed index yields `STALE_CURSOR`
and a mismatched cursor `INVALID_CURSOR` rather than silently
duplicated or omitted items. Cursors are unsigned (they carry
no authority: the caller chooses the DB and the fingerprint
must match), but the offset is validated against the
recomputed result length, so a forged or beyond-the-end
offset is `INVALID_CURSOR`, not an empty page. A no-op
reindex keeps the same generation. Source windows and
question candidates appear on the first page only; in
explore, symbols pack before candidates and source, which
fill leftover space.
Signatures come only from hash-verified fresh source (roots
and, in explore, direct neighbours); stale/missing/unverified
source is withheld and labelled via `source_status`, and
index completeness rides in `index.complete`/`index.failed`
(`null` = a DB that predates tracking). Errors are structured
too: `ok: false` with `error.code` (`INVALID_ARGUMENT`,
`SYMBOL_NOT_FOUND`, `AMBIGUOUS_SYMBOL`, `INDEX_NOT_FOUND`,
`INVALID_CURSOR`, `STALE_CURSOR`, `BUDGET_TOO_SMALL`,
`INTERNAL_ERROR`); the CLI prints the envelope and exits
nonzero, MCP returns it with `isError: true`. Unknown
arguments to the two MCP tools are rejected, not ignored.
Traversal is server-side capped (2000 symbols, 4000 traversed
edges collected, 20000 edge rows examined, 1000 unresolved
references from the roots) so a small response budget never
authorizes unbounded work; when a cap bites, the affected
total is `null` (unknown), never a fabricated count.
Signature source reads are cached per file within one query,
so a page of same-file symbols reads and hash-verifies that
file once. Known limits: edges/unresolved/candidates that do not
fit the budget are flagged truncated but have no cursor of
their own (raise `max_chars`); question scoring is keyword
matching over names and paths, so it misses synonyms and
concept-only questions — grep remains better for arbitrary
strings.

The CLI text rendering of `show` is a rendering of the same
envelope and changed with it (**breaking** for scripts that
parse it): the header carries the full symbol ID, a signature
line follows, relations list full IDs with
`(returned of total)` counts (previously shortened names,
capped at 10), unresolved references get their own section,
source lines are numbered and budget-capped (previously the
whole unnumbered body), truncation is noted, errors print as
`Error [CODE]: ...`, and `show`/`explore` exit nonzero on a
structured error. Use `--json` for anything machine-read.

### Ambiguity is reported, never narrowed

A bare name that matches several symbols is never silently narrowed to
one: `show`/`blast` report all candidates (qualified ID, file, line),
and `callers` lists callers separately per candidate. Re-run with a
qualified name or full ID to pick one.

### Which call sites resolve

- Call sites whose receiver type cannot be determined
  (`obj.run()`) are recorded `unknown_receiver` — even when
  exactly one class defines `run`. A unique name is not
  evidence. Recording is noise-gated: an unknown-receiver call
  is stored when the method name is defined or imported in
  the file, or when the receiver head shadows an explicit
  module/package/container/import (a shadowed module or
  package, e.g. Python `os = make(); os.getcwd()` or Go
  `utils := makeThing(); utils.Compute()`, is always recorded
  `unknown_receiver`); a plain unknown receiver whose method
  name appears nowhere in the file is dropped rather than
  flooding `unresolved_edges` with library calls.
- `self.run()`/`this.run()`, `ClassName.method()`,
  `ClassName().method()`, a straightforward local assignment to
  a known constructor (`x = ClassName(); x.run()`,
  `const x = new A(); x.run()`, `h := Handler{}; h.Serve()`,
  `let w = Worker; w.run()`), typed Go/Rust parameters, Go
  named results, and the Go receiver variable resolve to the
  named type. Python `self`/`cls` and Rust `mut self` are
  ordinary receiver evidence subject to rebinding invalidation;
  JS `this` resets in nested non-arrow functions and object
  methods, with static/instance members kept distinct; an explicit
  container, known local type, or `self`/`this` receiver
  without the method is recorded `missing_symbol` in every
  language (even when the method name is defined nowhere in
  the file) rather than guessed or silently dropped. Rust
  `self.run()` inside `impl Trait for Type` is trait-aware:
  inherent and own-trait candidates only, both present is
  `ambiguous_symbol`.
- Known-receiver evidence is invalidated by every rebinding
  form in each language (plain/augmented/update/compound
  reassignment, parameters, destructuring and pattern
  bindings, imports/`use`/item declarations, nested
  function/class/type names, hoisted and TDZ-shadowed
  declarations — see [languages.md](languages.md) for the
  per-language lists). Closures inherit the evidence, but
  conservatively lose it if the name is rebound anywhere
  after the closure is created in the enclosing scope,
  because a closure captures the variable, not its value at
  creation time.
- Python `import mod` / `from mod import A as B` calls resolve to the
  original symbol (`mod.py::A.run`), and `from mod import *` calls
  resolve to the names `mod` actually exports (its literal `__all__`,
  or public top-level names when it has none) — names it does not
  export get no edge.
- JS/TS imports resolve through the target file's export
  table: default imports under any alias, re-export and
  `export *` chains (past 100 hops, or when a target's
  export table cannot be read, `ambiguous_symbol` — never
  a by-name edge to an intermediate/local symbol),
  type-only imports/exports as `missing_symbol` (no
  runtime value exists to call — including a type-only
  declaration export shadowing a same-named local, and
  TS type-only syntax in a `.js` file, which is then
  parsed as TypeScript), and extensionless
  specifiers with exactly
  one eligible indexed candidate file (several is
  `ambiguous_symbol`, none is `missing_module`). Go bare and
  known-type calls resolve to sibling files of the same
  package. Python re-exports are module-level only. See
  [languages.md](languages.md) for the exact limits.
- Blast radius reports each caller once, at its shortest hop, so call
  cycles do not repeat nodes across hops.

Databases created before qualified IDs are detected (no `id_version`
marker) and force-reindexed once automatically on the next
`index`/`watch` run. The same one-time rebuild applies when the
persisted `resolver_version` marker is missing or differs from
the current resolver: extraction/resolution semantics can change
without the ID scheme changing (literal relative `require()`
edges are one example), and stored edges from an older resolver
cannot be trusted incrementally. The rebuild persists the new
marker, so it happens exactly once; a second no-change index is
incremental again. Databases from before graph integrity are
migrated atomically when opened for writing (valid rows
preserved, dangling legacy edges moved to `unresolved_edges`,
`file::file` renamed to `file::@module`) and then force-reindexed
once for the current ID scheme; queries never migrate a DB.

## Incremental indexing

Re-running `index` skips unchanged files (mtime + content-hash check),
but re-resolves unchanged importers of a changed/new/deleted file
(transitively), aiming to match a force index — changing a
wildcard target or a Rust/Go target symbol should update callers
the same way, and stored edges/unresolved rows are revalidated
(demoted/promoted) before commit. A differential test checks
incremental == force tables after every step of a multi-language
edit/delete/rename/recreate sequence; that is evidence for the
covered constructs (including extensionless JS/TS imports,
JS/Python re-export facades, and Go sibling-package and
module-root calls), not a universal guarantee, so use
`--force` for a from-scratch rebuild when in doubt. JS/TS
dependency specifiers (imports, re-exports, literal
`require`/`import()`) are read from the syntax tree, so legal
trivia such as a comment between `from` and the specifier
cannot hide a facade's dependency on its target.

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

- `codegraph export --format graphml` dumps the resolved graph as
  GraphML for Neo4j, Gephi, or any graph visualizer;
  `--format json` (the default) emits `{"files": [...],
  "symbols": [...], "edges": [...], "unresolved_edges": [...]}`
  with `owner_file` on each edge/unresolved row. Use
  `--out FILE` to write to a file instead of stdout.
- `codegraph diff before.db after.db` reports what changed in the call
  graph between two indexes — new/removed symbols, edges, and
  unresolved references, plus a per-file impact summary. Use it
  in PR review to answer *"what did this change do to the call
  graph?"*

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
  mcp.py           # stdio JSON-RPC MCP server (7 tools)
  tests/
    fixtures/      # Python/JS, Go, Rust, re-export test fixtures
    test_indexer.py
```
