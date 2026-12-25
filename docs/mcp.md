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
| `codegraph_search` | `query` (required), `db` | FTS5 full-text search over symbols: kind, qualified name, file and line. |
| `codegraph_callers` | `symbol` (required), `db` | All symbols that call the given symbol. Accepts a bare name, a qualified name (`Class.method`), or a full ID (`file.py::Class.method`); an ambiguous bare name reports all candidates with callers per candidate. |
| `codegraph_blast` | `target` (required), `hops` (default 2), `db` | N-hop blast radius: which symbols are affected by changes to a symbol (or file path). An ambiguous bare name reports candidates instead of picking one. |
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

A typical agent flow: `codegraph_index` once, then
`codegraph_search` to find a symbol, `codegraph_callers` /
`codegraph_blast` before editing it.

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
  `codegraph_index`, which returns JSON.
- There is no `show` tool yet — agents get source by reading the file
  at the location `codegraph_search` reports. (The CLI has
  `codegraph show`.)
