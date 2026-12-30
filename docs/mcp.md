# MCP server

litecodegraph exposes its graph to AI agents over the Model Context
Protocol (stdio transport, JSON-RPC). The server is a plain Python
module — no daemon, no port, no account:

```bash
python -m litecodegraph.mcp
```

> **Which `python`?** The one where `litecodegraph` is installed. If
> you installed into a virtualenv (or with pipx), point the config at
> that environment's Python by full path, e.g.
> `/path/to/venv/bin/python`. A bare `python` only works if the package
> is installed for the `python` on your `PATH`.

## Tools

| Tool | Arguments | What it returns |
|---|---|---|
| `codegraph_index` | `path` (required), `db`, `force` | Index a project directory into SQLite; returns the index result as JSON (files/symbols/resolved-edges/unresolved counts, DB path). Default DB: `~/.codegraph/<name>-<root-hash>.db`, bound to the project root. |
| `codegraph_search` | `query` (required), `limit` (minimum 1, default 30), `db` | FTS5 full-text search over symbols: kind, qualified name, file and line; truncated output ends with a `(+ N more)` line. |
| `codegraph_callers` | `symbol` (required), `limit` (minimum 1, default 200), `db` | Symbols that call the given symbol, capped per matched symbol; truncated output ends with a `(+ N more)` line. Accepts a bare name, a qualified name (`Class.method`), or a full ID (`file.py::Class.method`); an ambiguous bare name reports all candidates with callers per candidate. |
| `codegraph_blast` | `target` (required), `hops` (1-10, default 2), `limit` (minimum 1, default 200), `db` | N-hop blast radius: which symbols are affected by changes to a symbol (or file path), capped per hop with a `(+ N more)` line when truncated. An ambiguous bare name reports candidates instead of picking one. |
| `codegraph_show` | `symbol` (required), `max_chars`, `limit`, `max_source_lines`, `include_source`, `include_callers`, `include_callees`, `include_unresolved`, `cursor`, `db` | One-call structured context (schema_version 1 envelope, JSON text): signature, numbered source window, callers/callees/extends/unresolved with full IDs and `file:line`, packed whole within `max_chars` of serialized JSON. Ambiguity returns an `AMBIGUOUS_SYMBOL` error with candidates. |
| `codegraph_explore` | exactly one of `symbol` / `question`, `direction`, `depth`, `max_chars`, `max_symbols`, `max_roots`, `source`, `max_source_lines`, `include_unresolved`, `cursor`, `db` | One-call budgeted exploration (same envelope): symbol entry, or question entry (keywords → ranked candidate roots → multi-root breadth-first neighbours). Candidates are proposals with scores, never identity claims. |
| `codegraph_stats` | `db` | Index statistics: files, symbols, resolved edges, unresolved reference count, per-kind edge counts, project root, last-indexed time. |

For the query tools, omitting `db` resolves the DB bound to the server
process's current directory or a parent directory — never another
project's DB. Indexing does **not** change the server's working
directory or establish an active project binding for later calls:
if your agent launches the server from outside the indexed
project, pass `db` explicitly on every query (the `db` path in
the `codegraph_index` result), or launch the server from inside
the project. An incomplete index (some files or `go.mod`
unreadable) returns `isError: true` with `failed`/`complete` in
the payload, and the incompleteness is persisted so later
queries surface it: `codegraph_stats` reports it, and
`codegraph_search`/`codegraph_callers`/`codegraph_blast`
prepend a warning line when the index is incomplete (or its
completeness is unknown, for a DB that predates tracking)
instead of silently answering from a partial graph.

`codegraph_callers` and `codegraph_blast` return `isError: true`
when the target cannot be found. A known symbol with no callers
or affected symbols still returns a successful empty result.

The five legacy tools (`codegraph_index`, `codegraph_search`,
`codegraph_callers`, `codegraph_blast`, `codegraph_stats`)
validate their arguments before any DB lookup or indexing —
`query`/`symbol`/`target` must be a non-empty string of at most
2048 characters without lone surrogates, index `path` a
non-empty string, `db` a non-empty string or null, `force` a
boolean, `limit` an integer of at least 1, and `hops` an
integer between 1 and 10, inclusive — and report
every problem found as one plain-text `ERROR: ...` result with
`isError: true`, never a structured envelope; unknown
arguments are still ignored.

A typical agent flow: `codegraph_index` once, then
`codegraph_explore` with a question (or a symbol) for one-call
context, `codegraph_show` for one symbol in depth, and
`codegraph_callers` / `codegraph_blast` before editing.

## Structured show / explore contract

`codegraph_show` and `codegraph_explore` return a versioned
JSON envelope (`schema_version: 1`) as the tool text, with
`isError: true` exactly when `ok` is false:

- `index`: `generation` (content hash of the stored graph;
  `null` for a DB that predates it), `complete`/`failed`
  (persisted completeness; `complete: null` = unknown), and
  `indexed_at`. `failed` is a bounded sample (at most 3
  echo-capped paths) with `failed_count` and
  `failed_truncated`, so many/long failed paths cannot break
  the budget; `show` mirrors it in the legacy
  `index_failed`/`index_failed_count`/
  `index_failed_truncated` aliases.
- `budget`: `{"unit": "characters", "limit": max_chars,
  "used": N}` where `used` is the exact length of the escaped,
  compact serialized envelope and never exceeds `limit`
  (default 12000, range 2048–100000) — including error
  envelopes, whose echoed symbol/question/DB-path text and
  validation messages are capped. Items are packed whole
  or omitted; IDs are never truncated.
- `coverage`: returned/total counts per section, `truncated`,
  and `reasons` (`max_chars`, `limit`, `max_symbols`,
  `max_source_lines`, `traversal_cap`, `edge_cap`,
  `candidate_cap`, `unresolved_cap`). Unknown totals are
  `null`, never fabricated.
- `next_cursor`: opaque continuation for the relation list
  (show) or symbol list (explore), pinned to the index
  generation and a fingerprint of the query parameters.
  Replaying it after the graph changes returns
  `STALE_CURSOR`; a cursor from another query returns
  `INVALID_CURSOR`. Cursors are unsigned — they carry no
  authority (the caller chooses the DB, and tool, parameter
  fingerprint and generation must all match) — but the
  offset is validated against the recomputed result length,
  so a forged, negative, non-integer or beyond-the-end
  offset is `INVALID_CURSOR`, never a silently empty page.
  Page-size arguments (`max_chars`, `limit`, `max_symbols`)
  may change between pages. Source windows and question
  candidates are included on the first page only.
- Show adds `root` (full ID, kind, `file:line`, signature,
  `source_status`, numbered `source` window or `null` when
  withheld) plus `callers`/`callees`/`extends`/`unresolved`
  relation lists. Explore adds `entry`, `roots`,
  `candidates` (question entry: ranked proposals with
  `score`, `matched_keywords`, `is_root`), `symbols`
  (distance, relation, path count; signatures for direct
  neighbours), `edges`, and `unresolved`. A `caller` is an
  incoming `calls` edge and a `callee` is an outgoing `calls`
  edge. Inheritance uses `subclass` or `superclass`. Other
  single relations use their direction and kind as the label.
  Entries with a non-call edge or multiple relationships
  include `relations`, a list of distinct `{direction, kind}`
  pairs from shortest paths. An entry with more than one
  pair has `relation: "mixed"`.
- Errors: `ok: false`, `error.code` one of
  `INVALID_ARGUMENT` (including unknown arguments — they are
  rejected, never ignored), `SYMBOL_NOT_FOUND`,
  `AMBIGUOUS_SYMBOL` (with `candidates`; ranking never
  settles identity; `candidate_count` is the exact total
  while at most 50 candidates are fetched, more setting
  `candidate_cap`), `INDEX_NOT_FOUND`, `INVALID_CURSOR`,
  `STALE_CURSOR`, `BUDGET_TOO_SMALL`, `INTERNAL_ERROR`.
  Raw exception text is not part of the contract.

Signatures and source come only from hash-verified fresh
source under the same trust boundary as CLI `show`; stale,
missing or unverifiable source is withheld and labelled, not
presented as current. Question keywords are matched
deterministically against symbol names, qualified names and
file paths (no embeddings or LLM). Candidate caps: the scan
examines at most 500 matching rows (deterministic ID order;
hitting the cap sets `candidate_cap` and
`candidates_total: null`), at most 10 candidates are
returned (more matches also set `candidate_cap`), and
candidates pack after symbols/edges on the first page only,
so they can never starve the symbol result. Roots must
clear a score floor (a name-token match, or a third of the
top score) and weaker matches remain candidates for the
caller to judge — with one exception: the single best
candidate always roots, however weak its score, so a
question with any match explores something. Traversal is
capped at 2000 symbols, 4000 traversed edges collected
(`edge_cap`, `edges_total: null`) and 20000 edge rows
examined (`traversal_cap`, both totals `null`); unresolved
references from the roots are capped at 1000
(`unresolved_cap`, `unresolved_total: null`). Edges,
unresolved references and candidates that do not fit the
budget are flagged truncated but have no cursor of their
own — raise `max_chars` for them.

## Client configs

### Claude Code

```bash
claude mcp add codegraph -- python -m litecodegraph.mcp
```

Or commit a project-scoped `.mcp.json` at your repo root:

```json
{
  "mcpServers": {
    "codegraph": {
      "command": "python",
      "args": ["-m", "litecodegraph.mcp"]
    }
  }
}
```

### Cursor

Add to `.cursor/mcp.json` in your project (or `~/.cursor/mcp.json`
globally):

```json
{
  "mcpServers": {
    "codegraph": {
      "command": "python",
      "args": ["-m", "litecodegraph.mcp"]
    }
  }
}
```

### VS Code

Add to `.vscode/mcp.json` in your workspace:

```json
{
  "servers": {
    "codegraph": {
      "type": "stdio",
      "command": "python",
      "args": ["-m", "litecodegraph.mcp"]
    }
  }
}
```

### Zed

Add a `codegraph` entry to Zed's user `settings.json` (open it
from the Command Palette with `zed: open settings file`), under
`context_servers`:

```json
{
  "context_servers": {
    "codegraph": {
      "command": "python",
      "args": ["-m", "litecodegraph.mcp"]
    }
  }
}
```

Zed uses `context_servers` for MCP servers; local servers are
configured with a `command` string and a separate `args` array.
If `litecodegraph` is installed in a virtualenv or with pipx, set
`command` to that environment's Python executable instead of
`python` (see the `Which python?` note above).

To check the connection, open Settings → AI → MCP Servers in Zed.
The indicator next to `codegraph` should be green and report
`Server is active`.

See the [official Zed MCP documentation](https://zed.dev/docs/ai/mcp)
and [Zed settings reference](https://zed.dev/docs/reference/all-settings)
for the current configuration format.

### Generic stdio / Freehand

Any MCP client that launches a stdio server can run
`python -m litecodegraph.mcp`. Freehand-style config:

```json
{
  "mcp_servers": {
    "codegraph": {
      "command": ["python", "-m", "litecodegraph.mcp"]
    }
  }
}
```

## Notes

- The server speaks MCP protocol version `2024-11-05` and implements
  `initialize`, `ping`, `tools/list`, and `tools/call`.
- Tool results are plain text (the same rendering as the CLI), except
  `codegraph_index`, `codegraph_show` and `codegraph_explore`, which
  return JSON (the structured envelope above for show/explore).
