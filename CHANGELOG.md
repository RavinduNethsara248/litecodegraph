# Changelog

All notable changes to litecodegraph.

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
