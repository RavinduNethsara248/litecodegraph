# Changelog

All notable changes to litecodegraph.

## 0.3.1 — 2026-12-24

### Changed
- Release-pipeline verification: no functional change. Published via the
  GitHub Actions `release.yml` workflow to confirm the automated
  build-and-upload path (with the `PYPI_API_TOKEN` secret) works end-to-end.

## 0.4.0 — 2026-12-24

### Added
- **Cycle-safe `query_blast`**: depth-bounded `WITH RECURSIVE` CTE with
  `GROUP BY id`, `MIN(depth)`, and `LIMIT 500` to prevent ping-pong cycles
  and avoid `SQLITE_MAX_VARIABLE_NUMBER` limit on wide fan-ins.
- **External-content FTS5**: `symbols_fts` migrated to `content='symbols',
  content_rowid='rowid'` with `AFTER INSERT/DELETE/UPDATE` triggers for truly
  incremental indexing proportional to files changed (no full rebuild).
- **MCP pagination**: `limit` (default 25) and `offset` (default 0) parameters
  on `codegraph_search`, `codegraph_callers`, `codegraph_callees`,
  `codegraph_outline`, and `codegraph_implementors`. Compact one-line output
  with overflow marker format.
- **`meta` schema version**: tracks `schema_version` for clean v0.3.x → v0.4.0
  migration.

### Changed
- Refactored `query_*` functions to support `limit`/`offset` pagination.
- Added `_conn_cache` in MCP to avoid reopening SQLite + re-running SCHEMA
  per request.

### Fixed
- `connect()`: bare filename crash via `os.path.abspath()` + parent-dir guard.
- `query_blast`: recursive CTE with cycle protection (`r.depth < ?`).
- GraphML export: removed `<nodeList>`/`<edgeList>` wrappers.

### Changed
- Release-pipeline verification: no functional change. Published via the
  GitHub Actions `release.yml` workflow to confirm the automated
  build-and-upload path (with the `PYPI_API_TOKEN` secret) works end-to-end.
## 0.3.0 — 2026-12-24

### Added
- **`import_map` config** — `.litecodegraph.json` (auto-detected at the project
  root) or `--import-map <file>` remaps import prefixes to filesystem roots.
  Fixes package-root mismatches where the import name differs from the on-disk
  layout (monorepos, `src/` trees, `crates/` layouts).
- **Re-export chain following** — single-hop deterministic pass
  (`resolve_reexport_edges`) redirects unresolved call/extends targets through
  per-file re-export tables, so `from x.server import Y` (where `server`
  re-exports `Y` from elsewhere) resolves to the defining module.
  `index_project()` now reports a `reexports_followed` count.
- **`codegraph diff <before.db> <after.db>`** — compare two indexes: new/
  removed symbols and edges plus a per-file call-graph impact summary. Text and
  `--json` output. For PR review: "what did this change do to the call graph?"

### Notes
- Re-export following is intentionally single-hop; depth >1 chains, wildcard
  `import *` re-exports, and relative-import re-export targets are deferred.

## 0.2.0 — 2026-12-23

### Fixed
- **Import path resolution (Python).** `from lib.utils import X` in `src/`
  now resolves to `lib/utils.py`, not the broken `src/lib.utils.py`. Dotted
  module names are converted to paths; no more hardcoded `src/` prefix.
  Cross-file call edges now match real symbol IDs.

### Added
- **Go call-edge extraction.** Named imports (`import utils "demo/utils"`),
  import aliases, cross-package calls (`pkg.Func()`), and local method calls.
- **Rust call-edge extraction.** `use mymod::fn` imports resolve to module
  files; intra- and cross-module function calls.
- **`codegraph watch <dir>`** — dependency-free polling file watcher for live
  incremental reindexing (`--once`, `--interval`, `--quiet`).
- **`codegraph export`** — dump the graph as JSON or GraphML (for Neo4j,
  Gephi, etc.).
- **Tests.** 21 passing tests covering all four languages, the import fix,
  export, and watch.

## 0.1.0 — 2026-12-23

Initial release. Local, zero-cloud code-graph indexer.

- tree-sitter + SQLite + FTS5. No daemon, no cloud, no LLM in the indexer.
- 6 CLI commands: `index`, `callers`, `blast`, `search`, `show`, `stats`.
- All commands support `--json`.
- N-hop blast radius (`--hops N`), class-hierarchy (`extends`) edges,
  attribute/method call tracking, batch inserts.
- MCP server exposing 5 tools over stdio JSON-RPC.
