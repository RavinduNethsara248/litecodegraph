<p align="center">
  <img src="https://raw.githubusercontent.com/RavinduNethsara248/litecodegraph/main/assets/logo.svg" alt="litecodegraph logo" width="420">
</p>

<h1 align="center">litecodegraph</h1>

<p align="center">
  <strong>Who calls this? What breaks if I change it?</strong><br>
  A local, zero-cloud code-graph indexer for AI agents — tree-sitter + SQLite + FTS5.<br>
  No daemon, no cloud, no LLM in the indexer. Just a file on disk.
</p>

<p align="center">
  <a href="https://github.com/RavinduNethsara248/litecodegraph/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/RavinduNethsara248/litecodegraph/ci.yml?branch=main" alt="CI status"></a>
  <a href="https://pypi.org/project/litecodegraph/"><img src="https://img.shields.io/pypi/v/litecodegraph" alt="PyPI version"></a>
  <a href="https://pypi.org/project/litecodegraph/"><img src="https://img.shields.io/pypi/dm/litecodegraph" alt="PyPI downloads per month"></a>
  <a href="https://pypi.org/project/litecodegraph/"><img src="https://img.shields.io/badge/python-3.9%2B-blue" alt="Python 3.9+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/RavinduNethsara248/litecodegraph" alt="MIT license"></a>
</p>

```bash
pip install litecodegraph        # or: pipx install litecodegraph

cd ~/my-project                  # queries resolve the DB bound to this project
codegraph index .                # build the graph (SQLite, under ~/.codegraph/)
codegraph stats                  # files / symbols / edges in the index
# Symbol names below are examples — use ones from your own project:
codegraph blast format_tokens --hops 2   # what breaks if I change this?
codegraph show run_pipeline      # source + callers + callees in one view
codegraph explore --question 'how does run_pipeline work' --json  # budgeted agent context
codegraph search compress --json # FTS5 symbol search, machine-readable
```

<p align="center">
  <img src="https://raw.githubusercontent.com/RavinduNethsara248/litecodegraph/main/assets/demo.svg" alt="Demo: indexing a project, then blast radius and show queries" width="720">
</p>

## What it does

AI agents that navigate code by reading files one at a time waste tokens on
discovery. `litecodegraph` pre-computes the answers, deterministically —
same source in, same graph out. No embeddings, no probabilistic ranking.
Resolution is conservative and endpoint-validated: every stored edge
references two indexed symbols (foreign-key enforced), and a reference
that cannot be resolved — missing module or symbol, ambiguous name,
unknown receiver, external package — is stored separately in an
`unresolved_edges` table with a machine-readable reason (surfaced by
`stats` and `export`), never as an edge and never guessed by unique
name. That is not a proof every edge is correct: resolution is still
◐ Partial — dynamic
dispatch is invisible, and absence of an edge is not proof a call does
not exist. Treat the graph as a strong, fast hint and verify before a
refactor.

- **Who calls X?** — `codegraph callers X`
- **What breaks if I change Y?** — `codegraph blast Y --hops N`
- **What symbols match Z?** — `codegraph search Z` (FTS5 full-text)
- **Show me the code** — `codegraph show X` (numbered source window +
  callers/callees/unresolved, budgeted structured JSON with `--json`)
- **One-call context for agents** — `codegraph explore X` or
  `codegraph explore --question '...'` (keywords → candidate roots →
  multi-root traversal), packed whole within a `--max-chars` budget
- **For agents** — the same graph over MCP (stdio), see [docs/mcp.md](docs/mcp.md)

Real captured output — litecodegraph indexing its own repository
(v0.5.0 from PyPI, 2026-12-25; your numbers will differ by project):

```
$ codegraph index ./litecodegraph --db ./demo.db
Indexed 28 files | 135 symbols | 364 edges | 0.13s → ./demo.db
```


*Concept inspired by Google's SpannerCG. SpannerCG can also run locally
(Spanner Omni in Docker); litecodegraph's difference is that there is no
Docker container or database service to run — just a pip install and a
single SQLite file. Not affiliated with Google, and no claim of parity
with a system built for monorepo scale.*

## Why not grep / Sourcegraph / embeddings?

| | litecodegraph | grep / ripgrep | Sourcegraph | Embedding search |
|---|---|---|---|---|
| Setup | `pip install`, one `index` command | None | Hosted service / self-host deployment | Model + vector store pipeline |
| Where your code goes | Nowhere — local SQLite file | Nowhere | A server (theirs or yours) | Wherever the model/store runs |
| "Who calls X?" | Direct call-edge lookup | Text matches; you filter false positives | Yes — precise, cross-repo, at org scale | Approximate; similarity, not call edges |
| Blast radius (N-hop) | Built in, over indexed call edges | Manual, hop by hop | Yes, via code intelligence | No |
| Semantic / fuzzy "find code like…" | No — exact symbols + FTS5 | No | Partial | Yes — its real strength |
| Deterministic | Yes — same source, same graph | Yes | Yes | Implementation-dependent — a fixed model + corpus can be repeatable |
| Languages | Python, JS/TS, Go, Rust (all ◐ Partial) | Anything text | Very broad | Anything embeddable |
| Cost | Free, MIT | Free | Paid tiers for full features | API/compute cost |

Fair credit: ripgrep needs zero setup and searches anything; Sourcegraph
does precise cross-repository navigation at a scale this tool doesn't
attempt; embeddings find conceptually similar code that no symbol graph
can. litecodegraph's niche is narrower: a deterministic call graph for
one local project, queryable by an agent over MCP. litecodegraph
itself makes no network calls; when used through MCP, your AI
client controls how returned context is processed and
transmitted.

## Languages

All four are **◐ Partial** — useful today, with named limits. Detail and
the exact unresolved cases: [docs/languages.md](docs/languages.md).

| Language | Status | Covers | Known gaps |
|---|---|---|---|
| Python | ◐ Partial | functions, classes, methods, imports incl. aliases and `import *` (literal `__all__` honored), attribute calls, AST class bases | dynamic dispatch; conditional/dynamic `__all__`; `from . import submodule` ambiguity |
| JavaScript / TypeScript | ◐ Partial | functions, classes, methods, relative imports incl. aliases/default/re-exports, extensionless specifiers, top-level relative `require` bindings to ES and simple CommonJS exports, TSX | bare/external imports recorded unresolved (`external`), type-only imports/exports (incl. TS syntax in `.js`) `missing_symbol`, re-export chains past 100 hops `ambiguous_symbol`; dynamic/ambiguous CommonJS exports and heritage edges unresolved |
| Go | ◐ Partial | functions, methods, imports incl. aliases and dot imports; cross-package and sibling-package calls within the module | external/unresolved imports produce no resolved edge (recorded unresolved with a reason); promoted/interface methods unresolved |
| Rust | ◐ Partial | functions, structs, traits/impls, nested/aliased `use` trees, cross-module calls, local/imported macros | wildcard `use` unresolved; `std`/`core`/`alloc` recorded unresolved (`external`), other external crates/macros produce no resolved edge (`missing_module`) |

## CLI

```bash
codegraph index <dir> [--db PATH] [--force] [--json] [--import-map FILE]
codegraph callers <symbol> [--db PATH] [--json]
codegraph blast <target> [--hops N] [--db PATH] [--json]   # N >= 1, default 2 hops
codegraph search <query> [--db PATH] [--json]
codegraph show <symbol> [--db PATH] [--json] [--max-chars N] [--limit N] [--max-source-lines N] [--no-source] [--cursor C]
codegraph explore [<symbol>] [--question TEXT] [--depth N] [--direction both|callers|callees] [--max-chars N] [--max-symbols N] [--max-roots N] [--source none|root] [--max-source-lines N] [--cursor C] [--db PATH] [--json | --format mermaid]
codegraph stats [--db PATH] [--json]
codegraph watch [--db PATH] <dir> [--interval N] [--once] [--quiet]    # polling interval is finite and > 0 seconds
codegraph export [--format json|graphml] [--db PATH] [--out FILE]
codegraph diff <before.db> <after.db> [--json]             # call-graph changes
```

To share a diagram on GitHub, run
`codegraph explore run_pipeline --depth 1 --format mermaid` and paste the
output into a `mermaid` code block. Arrows show the relation and its
direction, for example from a subclass to its base class. The diagram
omits unresolved references and edges to symbols outside the current page.
A `%% Results truncated` comment lists any limits reached.

Symbols can be named three ways — bare (`run`), qualified (`A.run`), or
full ID (`mod.py::A.run`). An ambiguous bare name is never silently
narrowed to one symbol: candidates are reported, and `callers` lists
callers separately per candidate. How DB binding and qualified IDs work:
[docs/how-it-works.md](docs/how-it-works.md).

Requires Python 3.9+. `tree-sitter` and the language grammars install
automatically. From source:

```bash
git clone https://github.com/RavinduNethsara248/litecodegraph
cd litecodegraph
pip install -e .
```

## MCP server

```bash
python -m litecodegraph.mcp
```

Seven stdio tools — `codegraph_index`, `codegraph_search`,
`codegraph_callers`, `codegraph_blast`, `codegraph_show`,
`codegraph_explore`, `codegraph_stats` — with
ready-to-paste configs for Claude Code, Cursor, and VS Code in
[docs/mcp.md](docs/mcp.md).

## How it works

```mermaid
flowchart LR
    SRC["Your project<br/>Python · JS/TS · Go · Rust"] --> TS["tree-sitter parsers"]
    TS --> RES["Resolver<br/>imports, aliases, qualified IDs<br/>best-effort, ◐ Partial"]
    RES --> DB[("SQLite + FTS5<br/>~/.codegraph/&lt;project&gt;-&lt;root-hash&gt;.db")]
    DB --> CLI["codegraph CLI<br/>callers · blast · show · search"]
    DB --> MCP["MCP server (stdio)<br/>7 tools for AI agents"]
    DB --> EXP["export / diff<br/>JSON · GraphML · graph changes"]
```

Indexing is local (tree-sitter parsing — some languages are parsed again
to collect dependencies — plus SQLite batch inserts); queries are indexed
SQLite lookups. Re-running `index` is incremental: unchanged files are
skipped, and importers of a changed/new/deleted file are re-resolved
transitively, aiming to match a force index; that equivalence is a
design goal with known gaps, so `--force` remains the from-scratch
rebuild when in doubt. An index that could not read some files is
reported incomplete (nonzero CLI exit, persisted in the DB, and
surfaced by later queries — `stats`/`show`/`callers`/`blast`
JSON fields and warning lines in text/MCP output; `search
--json` keeps its bare-list stdout and warns on stderr) rather
than silently partial. `codegraph watch` keeps the DB fresh by
polling (no external deps), and `codegraph diff before.db
after.db` summarises two indexes — counts and capped samples of new/removed symbols and
edges, plus per-file impact — handy in PR review.

If your import names don't match your filesystem layout (monorepos,
`src/` layouts), an import-prefix remap fixes resolution — see
[docs/how-it-works.md](docs/how-it-works.md#import-prefix-remapping).

## Docs

- [How it works](docs/how-it-works.md) — DB binding, qualified IDs,
  ambiguity rules, incremental indexing, import remapping
- [Languages](docs/languages.md) — per-language coverage and limits
- [MCP](docs/mcp.md) — Claude Code / Cursor / VS Code configs, tool table
- [FAQ](docs/faq.md) — wrong-project errors, missing edges, old DBs
- [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)

## Roadmap

Directions, not promises or dates:

- A published benchmark harness on a pinned corpus, so performance
  numbers can be claimed honestly (none are claimed today).
- Deeper language coverage within the ◐ Partial honesty rule — e.g.
  more JS/TS CommonJS export forms and heritage edges, Rust wildcard `use`.
- A docs site, once the docs outgrow `docs/`.

Deliberately out of scope: embeddings/semantic search (deterministic
only), multi-repo cross-project graphs, and any cloud component.

## Contributors

Thanks to everyone who has contributed to litecodegraph!

[![Contributors](https://contrib.rocks/image?repo=RavinduNethsara248/litecodegraph)](https://github.com/RavinduNethsara248/litecodegraph/graphs/contributors)

## License

MIT — see [LICENSE](LICENSE).
