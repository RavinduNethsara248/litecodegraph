"""MCP server for litecodegraph.

Exposes 5 tools over stdio JSON-RPC:
  - codegraph_index
  - codegraph_search
  - codegraph_callers
  - codegraph_blast
  - codegraph_stats

Run directly:
    python -m litecodegraph.mcp

Or via Freehand config:
    "mcp_servers": {
      "codegraph": {
        "command": ["python", "-m", "litecodegraph.mcp"]
      }
    }
"""

import json
import sys
import os

from litecodegraph import __version__
from litecodegraph.core import (
    default_db_path,
    connect_readonly,
    index_project,
    query_callers,
    query_blast,
    query_search,
    query_stats,
    _find_db,
)

PROTOCOL = "2024-11-05"


def _tool_schema(name: str, description: str, params: dict) -> dict:
    # Strip the non-standard "required": True from each property entry;
    # the top-level "required" array is the correct place.
    clean_props = {}
    for k, v in params.items():
        clean_props[k] = {kk: vv for kk, vv in v.items() if kk != "required"}
    required = [k for k, v in params.items() if v.get("required")]
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": clean_props,
            "required": required,
        },
    }


TOOLS = [
    _tool_schema(
        "codegraph_index",
        "Index a project directory into SQLite (tree-sitter + FTS5).",
        {"path": {"type": "string", "description": "Project directory to index", "required": True},
         "db": {"type": "string", "description": "Output DB path (default: ~/.codegraph/<name>-<root-hash>.db, bound to the project root)"},
         "force": {"type": "boolean", "description": "Clear tables before indexing (default: false)"}},
    ),
    _tool_schema(
        "codegraph_search",
        "FTS5 full-text search over symbols. Warns when the index "
        "is incomplete or its completeness is unknown.",
        {"query": {"type": "string", "description": "Search term", "required": True},
         "db": {"type": "string", "description": "DB path (default: DB bound to the server cwd or a parent directory; never another project's DB)"}},
    ),
    _tool_schema(
        "codegraph_callers",
        "Find all symbols that call the given symbol. Warns when the "
        "index is incomplete or its completeness is unknown. "
        "Accepts a bare name, "
        "a qualified name ('Class.method'), or a full ID ('file.py::Class.method'); "
        "an ambiguous bare name reports all candidates with callers per candidate.",
        {"symbol": {"type": "string", "description": "Symbol name, qualified name, or full ID", "required": True},
         "db": {"type": "string", "description": "DB path (default: DB bound to the server cwd or a parent directory; never another project's DB)"}},
    ),
    _tool_schema(
        "codegraph_blast",
        "N-hop blast radius: which symbols are affected by changes to a symbol. "
        "Warns when the index is incomplete or its completeness is unknown. "
        "An ambiguous bare name reports candidates instead of picking one.",
        {"target": {"type": "string", "description": "Symbol (bare, qualified, or full ID) or file path", "required": True},
         "hops": {"type": "integer", "description": "Max hops (default 2)"},
         "db": {"type": "string", "description": "DB path (default: DB bound to the server cwd or a parent directory; never another project's DB)"}},
    ),
    _tool_schema(
        "codegraph_stats",
        "Index statistics: files, symbols, resolved edges, unresolved reference count, per-kind edge counts, project root, indexed-at time.",
        {"db": {"type": "string", "description": "DB path (default: DB bound to the server cwd or a parent directory; never another project's DB)"}},
    ),
]


def _handle_tool(name: str, args: dict) -> str:
    db_path = args.get("db")

    if name == "codegraph_index":
        try:
            out_db = db_path or default_db_path(args["path"])
            result = index_project(args["path"], out_db, force=args.get("force", False))
            # An incomplete index is an error result, not apparent
            # success; the payload still carries failed/complete.
            return json.dumps(result, indent=2), bool(result.get("failed"))
        except Exception as e:
            return f"ERROR: {e}", True

    # For query tools, resolve the db
    try:
        resolved = _find_db(db_path)
        # Queries are read-only: no schema creation/migration,
        # and a non-index file errors instead of being mutated.
        conn = connect_readonly(resolved)
    except Exception as e:
        return f"ERROR: {e}", True

    try:
        if name == "codegraph_search":
            return query_search(conn, args["query"]), False
        if name == "codegraph_callers":
            return query_callers(conn, args["symbol"]), False
        if name == "codegraph_blast":
            return query_blast(conn, args["target"], hops=args.get("hops", 2)), False
        if name == "codegraph_stats":
            return query_stats(conn), False
    except Exception as e:
        return f"ERROR: {e}", True
    finally:
        conn.close()
    return f"ERROR: unknown tool '{name}'", True


def _rpc_result(rid, result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _rpc_error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _handle_message(msg):
    """Handle one decoded JSON-RPC message.

    Returns the response dict to send, or None for notifications.
    A non-object message (`[]`, `"x"`, `42`, `null`, ...) is an
    Invalid Request (-32600), never a crash: the stdio loop must
    survive malformed input and keep serving later messages.
    """
    if not isinstance(msg, dict):
        return _rpc_error(None, -32600, "Invalid Request: message must be a JSON object")

    rid = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _rpc_error(rid, -32602, "Invalid params: params must be an object")

    if method == "initialize":
        return _rpc_result(rid, {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "litecodegraph", "version": __version__},
        })
    if method == "ping":
        return _rpc_result(rid, {})
    if method == "tools/list":
        return _rpc_result(rid, {"tools": TOOLS})
    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments", {})
        if tool_args is None:
            tool_args = {}
        if not isinstance(tool_args, dict):
            return _rpc_error(rid, -32602, "Invalid params: arguments must be an object")
        try:
            result, is_error = _handle_tool(tool_name, tool_args)
        except Exception as e:
            result, is_error = f"ERROR: {e}", True
        return _rpc_result(rid, {
            "content": [{"type": "text", "text": result}],
            "isError": is_error,
        })
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    return _rpc_error(rid, -32601, f"Method not found: {method}")


def main():
    """Stdio JSON-RPC loop (MCP protocol 2024-11-05)."""
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            print(json.dumps(_rpc_error(None, -32700, "Parse error")), flush=True)
            continue
        response = _handle_message(msg)
        if response is not None:
            print(json.dumps(response), flush=True)


if __name__ == "__main__":
    main()
