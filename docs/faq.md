# FAQ

## Does my code leave my machine?

litecodegraph itself makes no network calls: tree-sitter parses your
files locally, the graph is stored in a SQLite file under
`~/.codegraph/`, and the MCP server is a local stdio process. There
is no cloud component, no telemetry, and no LLM in the indexer.
One boundary to be clear about: when you use it through MCP, your
AI client controls how the context litecodegraph returns is
processed and transmitted — a local MCP server does not by itself
keep returned context local.

## Why does a query say it can't find a database / project?

Bare queries (no `--db`) only answer from the DB bound to your current
directory or a parent directory. They deliberately never fall back to
the most recently modified DB, so a query outside an indexed project
errors instead of silently answering from another project. Fix: `cd`
into the project, run `codegraph index <project>` first, or pass
`--db <path>` explicitly. `codegraph stats` shows which project a DB
is bound to and when it was last indexed. Note the trust
difference: a bare query's auto-bound DB (and a default-named DB
in `~/.codegraph/`) has its stored project root checked against
that binding before `show` reads source, but an explicit `--db`
at a custom path is your own choice, so its stored root is
trusted subject to containment inside that root and the indexed
content-hash check — a hash the DB itself controls. Only pass
`--db` for a DB you trust.

## Why is there no edge for a call I can see in the source?

Usually because the target couldn't be resolved statically.
Resolution is conservative and endpoint-validated: every stored
edge references two indexed symbols, and an unresolvable
reference (missing module/symbol, ambiguous name, unknown
receiver, external package) is stored separately in
`unresolved_edges` with a reason — `codegraph stats` counts them
by reason and `codegraph export --format json` lists them — never
as an edge and never guessed by unique name. Common unresolved
cases, by language, are listed in [languages.md](languages.md) —
e.g. Python dynamic dispatch, JS/TS bare/external imports
(`react`), Go external packages, Rust wildcard `use` and external
crates. Absence of an edge is not proof that a call does not
exist, and presence of an edge is a strong hint, not a proof:
resolution is still ◐ Partial, so an edge can be a
statically-plausible attribution rather than a certainty.

If your import names don't match your filesystem layout, an
[import-prefix remap](how-it-works.md#import-prefix-remapping)
(`.litecodegraph.json` / `--import-map`) may fix resolution.

## Two classes define `run` — which one does `codegraph show run` pick?

Neither. An ambiguous bare name reports all candidates (qualified ID,
file, line) instead of silently narrowing to one; `callers` lists
callers separately per candidate. Disambiguate with a qualified name
(`A.run`) or full ID (`mod.py::A.run`).

## I have a DB from an old version. Will it still work?

- Databases from before root binding (`~/.codegraph/<project_name>.db`)
  are not used automatically. Re-run `codegraph index <project>` to
  create a bound DB, or pass the old file explicitly with `--db`.
- Databases from before qualified IDs are detected (no `id_version`
  marker) and force-reindexed once automatically on the next
  `index`/`watch` run. A missing or mismatched `resolver_version`
  marker (resolver semantics changed since the DB was built)
  triggers the same one-time rebuild.
- Databases from before graph integrity (no `owner_file` /
  `unresolved_edges`, `file::file` sentinel) are migrated
  atomically when opened for writing: valid rows are preserved,
  dangling legacy edges move to `unresolved_edges` with a reason,
  and the next `index` force-reindexes once for the current ID
  scheme (`file::@module`, trait-qualified Rust methods). Queries
  are read-only and never migrate; on a legacy DB `stats` reports
  `unresolved: null` (unknown) until it is indexed again.

## How fresh is the graph after I edit files?

Re-running `codegraph index` is incremental: unchanged files are
skipped, and importers of changed/new/deleted files are re-resolved
transitively, aiming to match a `--force` rebuild; that equivalence
is a design goal with known gaps, so `--force` remains the
from-scratch rebuild when in doubt. Or run `codegraph watch <dir>`
to keep it fresh by polling while you work (`--once` for a single
CI-friendly check).

If some files (or `go.mod`) cannot be read, the index is
incomplete: `index` prints the result, warns on stderr, and exits
nonzero, and the incompleteness is stored in the DB so later
queries surface it instead of silently answering from a partial
graph: `stats` JSON carries `complete: false`/`failed`, and
`show`/`explore` JSON carries it in the envelope's `index` block
(`failed` there is a bounded sample with `failed_count`/
`failed_truncated`; `show` keeps the `index_complete` alias),
`callers`/`blast`
JSON carries `index_complete: false`/
`index_failed` (`null` means a DB that predates completeness
tracking). The text renderings — CLI text and the MCP
search/callers/blast/stats tools — carry a warning line when
incomplete (callers/blast/search/stats also when completeness
is unknown). The
one exception is `search --json`: its stdout stays a bare list
of symbol rows for compatibility, so it cannot carry the fields
in-band; the CLI prints the completeness warning to stderr
instead, and `stats --json` is the in-band check. `show`
likewise reports an explicit `source_status` (`fresh`, `modified`, `missing`, `unreadable`,
`outside_project`, `unverified`) and withholds source that is not
verified fresh.

## Why no embeddings / semantic search?

Deliberate. The graph is deterministic — same source, same graph — so an
agent (or a human) can trust that "no callers" means no resolvable
call sites, not "the model ranked it low". Semantic search answers a
different question ("find code *like* this") and is out of scope; see
the comparison table in the [README](../README.md#why-not-grep--sourcegraph--embeddings).

## How fast is it?

No benchmark harness is published yet, so no index-time or query-time
numbers are claimed. The `index` command prints the elapsed time of
your own run on your own repo.

## Can I use it from an AI agent?

Yes — that's the point. `python -m litecodegraph.mcp` serves seven MCP
tools over stdio (listed in the table in [mcp.md](mcp.md)); configs for Claude Code, Cursor, and VS Code are in
[mcp.md](mcp.md).

## Can I export the graph or compare two indexes?

Yes: `codegraph export --format json|graphml` (GraphML imports into
Neo4j/Gephi), and `codegraph diff before.db after.db` reports
new/removed symbols and edges plus a per-file impact summary.
