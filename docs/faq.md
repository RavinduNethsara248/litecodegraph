# FAQ

## Does my code leave my machine?

No. Indexing and querying are entirely local: tree-sitter parses your
files, the graph is stored in a SQLite file under `~/.codegraph/`, and
the MCP server is a local stdio process. There is no cloud component,
no telemetry, and no LLM in the indexer.

## Why does a query say it can't find a database / project?

Bare queries (no `--db`) only answer from the DB bound to your current
directory or a parent directory. They deliberately never fall back to
the most recently modified DB, so a query outside an indexed project
errors instead of silently answering from another project. Fix: `cd`
into the project, run `codegraph index <project>` first, or pass
`--db <path>` explicitly. `codegraph stats` shows which project a DB
is bound to and when it was last indexed.

## Why is there no edge for a call I can see in the source?

Because the target couldn't be resolved honestly, and litecodegraph
never fabricates an edge. Common cases, by language, are listed in
[languages.md](languages.md) — e.g. Python dynamic dispatch, JS/TS
bare/external imports (`react`), Go external packages, Rust wildcard
`use` and external crates. A missing edge means "not statically
resolvable", not "not called".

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
  `index`/`watch` run.

## How fresh is the graph after I edit files?

Re-running `codegraph index` is incremental: unchanged files are
skipped, and importers of changed/new/deleted files are re-resolved
transitively, so the result matches a `--force` rebuild. Or run
`codegraph watch <dir>` to keep it fresh by polling while you work
(`--once` for a single CI-friendly check).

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

Yes — that's the point. `python -m litecodegraph.mcp` serves five MCP
tools over stdio; configs for Claude Code, Cursor, and VS Code are in
[mcp.md](mcp.md).

## Can I export the graph or compare two indexes?

Yes: `codegraph export --format json|graphml` (GraphML imports into
Neo4j/Gephi), and `codegraph diff before.db after.db` reports
new/removed symbols and edges plus a per-file impact summary.
