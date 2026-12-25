# litecodegraph



Local, zero-cloud code-graph indexer for AI agents.

**Concept inspired by Google's SpannerCG (Dec 2026).**

## What it does

```
$ codegraph index ~/my-project
  Indexed 1247 files | 18902 symbols | 14336 edges | 0.8s → ~/.codegraph/my-project-<root-hash>.db

$ codegraph blast format_tokens --hops 2
  1-hop: run_pipeline, main
  2-hop:  (none)

$ codegraph show run_pipeline
  === run_pipeline (src/main.py:4-9) ===
  Called by: main
  Calls: compress, format_tokens

$ codegraph search compress --json
  [{"kind": "function", "name": "compress", "file": "lib/utils.py", ...}]
```

Index your codebase with tree-sitter. Query symbols, call edges, and blast
radius with SQLite. Expose the result to AI agents over MCP. No daemon, no
cloud, no LLM in the indexer. Just a file on disk.

## Why

AI agents that navigate code by reading files one at a time waste tokens on
discovery. `litecodegraph` pre-computes the answer:

- **Who calls X?** — call-edge lookup in <10ms
- **What breaks if I change Y?** — N-hop blast radius
- **What symbols match Z?** — FTS5 full-text search
- **Show me the code** — source snippet + callers + callees in one view

The graph is deterministic: same source → same DB. No LLM, no embeddings,
no probabilistic ranking.

## Languages

| Language | Status | Notes |
|---|---|---|
| Python | ◐ Partial | functions, classes, methods, imports (incl. aliases and `import *`, honoring a plain top-level literal `__all__` or public exports, with module binding order: a wildcard shadows earlier local/explicit bindings it exports), attribute calls, AST class bases (keyword arguments and subscript type arguments are not bases); dynamic dispatch, conditional/dynamic `__all__`, and `from . import submodule` module-vs-symbol ambiguity are unresolved |
| JavaScript / TypeScript | ◐ Partial | functions, classes, methods, relative imports (incl. aliases), TSX; bare/external imports are unresolved (no fabricated edge); no `require`, namespace-import, re-export, or heritage edges yet |
| Go | ◐ Partial | functions, methods, imports (incl. aliases); cross-package calls within the module resolve to real symbols, external/unresolved imports produce no edge |
| Rust | ◐ Partial | functions, structs, traits/impls, `use` imports incl. nested/aliased trees (`use crate::helper::{square, cube as cb}`), cross-module calls with file-as-module `self::`/`super::` semantics (`main.rs`/`lib.rs` root, `mod.rs`, `helper.rs` submodules in `helper/`), local/imported macro invocations; wildcard `use` is unresolved and external crates/macros produce no edge and never fall back to a same-named local/imported callee (candidate interpretations of one call site dedupe at index time to the first existing target, submodule before crate-root namesake, lib/main by crate membership) |

## Install

```bash
pip install litecodegraph
# or from source
git clone https://github.com/RavinduNethsara248/litecodegraph
pip install -e .
```

Requires: Python 3.9+, `tree-sitter` and language grammars (auto-installed).

## CLI

```bash
codegraph index <dir> [--db PATH] [--force] [--json]
codegraph callers <symbol> [--db PATH] [--json]
codegraph blast <target> [--hops N] [--db PATH] [--json]
codegraph search <query> [--db PATH] [--json]
codegraph show <symbol> [--db PATH] [--json]
codegraph stats [--db PATH] [--json]
codegraph watch <dir> [--interval N] [--once] [--quiet]
codegraph export [--format json|graphml] [--db PATH] [--out FILE]
codegraph diff <before.db> <after.db> [--json]
codegraph index <dir> --import-map <file.json>   # remap import prefixes
```

Default DB path: `~/.codegraph/<project_name>-<root-hash>.db`, where the
hash is of the project's absolute root path — so two same-named projects
in different directories get distinct DBs instead of sharing (and
pruning) one. Each DB also stores its project root and last-indexed
time (`stats` shows both). Bare queries (no `--db`) resolve the DB
bound to the current directory or a parent directory; they never fall
back to the most recently modified DB, so running a query outside an
indexed project errors instead of silently answering from another
project. Pass `--db <path>` to query a specific DB from anywhere.
Databases from before root binding (`~/.codegraph/<project_name>.db`)
are not used automatically — re-run `codegraph index <project>` to
create a bound DB (or pass the old file explicitly with `--db`).
Indexing a different project into an existing DB rebinds it with a full
reindex rather than merging the two projects.

Symbols are identified by qualified IDs: `file.py::Class.method` for
Python/JS/TS methods (nested classes included, e.g.
`file.py::Outer.Inner.deep`), `file.go::Type::Method` / `file.rs::Type::method`
for Go/Rust. `callers`/`blast`/`show`/`search` accept a bare name (`run`), a
qualified name (`A.run`, partial `Inner.deep` included), or a full ID
(`mod.py::A.run`). A bare name that matches several symbols is never silently
narrowed to one: `show`/`blast` report all candidates (qualified ID, file,
line), and `callers` lists callers separately per candidate. Call sites whose
receiver type cannot be determined (e.g. `obj.run()` where two classes define
`run`) get no fabricated edge; `self.run()`/`this.run()`,
`ClassName.method()`, and `ClassName().method()` resolve to the named class,
and an explicit container without the method gets no edge rather than a
guessed one. Python `import mod` / `from mod import A as B` calls resolve to
the original symbol (`mod.py::A.run`), and `from mod import *` calls resolve
to the names `mod` actually exports (its literal `__all__`, or public
top-level names when it has none) — names it does not export get no edge.
Blast radius reports each caller once, at its shortest hop, so call cycles
do not repeat nodes across hops. Databases created before qualified IDs
are detected (no `id_version` marker) and force-reindexed once automatically
on the next `index`/`watch` run.

## Live reindexing and export

- **`codegraph watch <dir>`** — polling file watcher (no external deps). Keeps
  the DB fresh as you edit; add `--once` to run a single check (CI-friendly)
  or `--quiet` for scripting.
- **`codegraph export --format graphml`** — dump the graph as GraphML for
  import into Neo4j, Gephi, or any graph visualizer. `--format json` for
  machine processing.

## Import-prefix remapping (`import_map`)

When a project's *import names* don't match its *filesystem layout* (a
package `myorg` that lives under `crates/myorg/`, a monorepo, a `src/`
layout with a different top-level name), drop a `.litecodegraph.json` at the
project root — it's auto-detected there (not in the directory you
run the command from) — or pass `--import-map <file>`:

```json
{ "import_map": { "myorg": "crates/myorg", "acme": "libs/acme" } }
```

Now `from myorg.util.x import y` resolves to `crates/myorg/util/x.py`
instead of the default `myorg/util/x.py`.

## Comparing indexes (`diff`)

`codegraph diff before.db after.db` reports what changed in the call graph
between two indexes — new/removed symbols and edges, plus a per-file impact
summary. Use it in PR review to answer *"what did this change do to the
call graph?"* without re-reading every diff hunks manually.

## MCP server

```bash
python -m litecodegraph.mcp
```

Five tools: `codegraph_index`, `codegraph_search`, `codegraph_callers`,
`codegraph_blast`, `codegraph_stats`.

### Freehand config

```json
{
  "mcp_servers": {
    "codegraph": {
      "command": ["python", "-m", "litecodegraph.mcp"]
    }
  }
}
```

## Performance

Indexing is a single local pass (tree-sitter parse + SQLite batch inserts);
queries are indexed SQLite lookups. No benchmark harness is published yet,
so no index-time numbers are claimed here.

Incremental indexing: re-running `index` skips unchanged files (mtime +
content-hash check), but re-resolves unchanged importers of a
changed/new/deleted file (transitively), so changing a wildcard target
or a Rust/Go target symbol updates callers exactly as a force index
would. Use `--force` to clear and rebuild.

## Architecture

```
litecodegraph/
  __init__.py      # version
  __main__.py      # python -m litecodegraph
  cli.py           # argparse CLI entry point
  core.py          # DB schema, indexer, all query functions
  mcp.py           # stdio JSON-RPC MCP server (5 tools)
  tests/
    fixtures/demo/ # 5-file Python+JS test fixture
    test_indexer.py
```

## Design decisions

- **SQLite over Spanner** — local file, zero cost, no GCP lock-in
- **tree-sitter** — deterministic parsing, no LLM in the indexer
- **FTS5** — full-text symbol search without an external search engine
- **Batch inserts** (`executemany`) — 10s for 2,200 files
- **N-hop blast** — configurable depth, not just 2 hops
- **`show` command** — source + callers + callees in one view

## License

MIT
