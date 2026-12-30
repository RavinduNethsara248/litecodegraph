"""MCP server for litecodegraph.

Exposes 7 tools over stdio JSON-RPC:
  - codegraph_index
  - codegraph_search
  - codegraph_callers
  - codegraph_blast
  - codegraph_show
  - codegraph_explore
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

from litecodegraph import __version__
from litecodegraph.core import (
    default_db_path,
    connect_readonly,
    index_project,
    query_callers,
    query_blast,
    query_search,
    query_stats,
    DEFAULT_RESULT_LIMIT,
    DEFAULT_SEARCH_LIMIT,
    _check_bool,
    _validate_blast_hops,
    _validate_limit,
    context_show,
    context_explore,
    _check_text,
    _dumps,
    _error_envelope,
    _find_db,
    _find_db_bound,
    _unknown_problem,
)

# Whitelists for the structured tools: only these argument
# names may reach the context functions.  Anything else —
# including names that collide with the functions' own
# parameters (`conn`, `expected_root`), which would raise a
# duplicate-keyword TypeError if splatted through — is an
# INVALID_ARGUMENT envelope, never an internal error.
_SHOW_ARGS = frozenset({
    "symbol", "max_chars", "limit", "max_source_lines",
    "include_source", "include_callers", "include_callees",
    "include_unresolved", "cursor"})
_EXPLORE_ARGS = frozenset({
    "symbol", "question", "direction", "depth", "max_chars",
    "max_symbols", "max_roots", "source", "max_source_lines",
    "include_unresolved", "cursor"})

PROTOCOL = "2024-11-05"


def _tool_schema(name: str, description: str, params: dict,
                 strict: bool = False) -> dict:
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
            **({"additionalProperties": False} if strict else {}),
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
        "is incomplete or its completeness is unknown. "
        "Output is capped (default 30); truncated output ends with a "
        "(+ N more) line, never silently partial.",
        {"query": {"type": "string", "description": "Search term", "required": True},
         "limit": {"type": "integer", "minimum": 1, "description": "Max symbols shown (at least 1, default 30)"},
         "db": {"type": "string", "description": "DB path (default: DB bound to the server cwd or a parent directory; never another project's DB)"}},
    ),
    _tool_schema(
        "codegraph_callers",
        "Find all symbols that call the given symbol. Warns when the "
        "index is incomplete or its completeness is unknown. "
        "Accepts a bare name, "
        "a qualified name ('Class.method'), or a full ID ('file.py::Class.method'); "
        "an ambiguous bare name reports all candidates with callers per candidate. "
        "Output is capped per matched symbol (default 200); truncated "
        "output ends with a (+ N more) line, never silently partial.",
        {"symbol": {"type": "string", "description": "Symbol name, qualified name, or full ID", "required": True},
         "limit": {"type": "integer", "minimum": 1, "description": "Max callers shown per matched symbol (at least 1, default 200)"},
         "db": {"type": "string", "description": "DB path (default: DB bound to the server cwd or a parent directory; never another project's DB)"}},
    ),
    _tool_schema(
        "codegraph_blast",
        "N-hop blast radius: which symbols are affected by changes to a symbol. "
        "Warns when the index is incomplete or its completeness is unknown. "
        "An ambiguous bare name reports candidates instead of picking one. "
        "Output is capped per hop (default 200); truncated output ends "
        "with a (+ N more) line, never silently partial.",
        {"target": {"type": "string", "description": "Symbol (bare, qualified, or full ID) or file path", "required": True},
         "hops": {"type": "integer", "minimum": 1, "maximum": 10,
                  "description": "Max hops (1-10, default 2)"},
         "limit": {"type": "integer", "minimum": 1, "description": "Max affected symbols shown per hop (at least 1, default 200)"},
         "db": {"type": "string", "description": "DB path (default: DB bound to the server cwd or a parent directory; never another project's DB)"}},
    ),
    _tool_schema(
        "codegraph_show",
        "One-call structured context for one symbol: signature, numbered "
        "source window, callers/callees/extends/unresolved with full IDs "
        "and file:line, packed whole within max_chars of serialized JSON "
        "(schema_version 1 envelope; truncation and stale/incomplete "
        "state are flagged in coverage/index). An ambiguous name returns "
        "an AMBIGUOUS_SYMBOL error with candidates, never a ranked pick. "
        "next_cursor continues relation pages on the same index generation.",
        {"symbol": {"type": "string", "description": "Bare name, qualified name, or full ID", "required": True},
         "max_chars": {"type": "integer", "description": "Char budget for the serialized JSON envelope, 2048-100000 (default 12000)"},
         "limit": {"type": "integer", "description": "Max relation items per page, 1-200 (default 40)"},
         "max_source_lines": {"type": "integer", "description": "Max source lines, 0-300 (default 80)"},
         "include_source": {"type": "boolean", "description": "Include the source window (default true; first page only)"},
         "include_callers": {"type": "boolean", "description": "Include callers (default true)"},
         "include_callees": {"type": "boolean", "description": "Include callees and extends (default true)"},
         "include_unresolved": {"type": "boolean", "description": "Include unresolved outgoing references (default true)"},
         "cursor": {"type": "string", "description": "Continuation cursor from a previous show page"},
         "db": {"type": "string", "description": "DB path (default: DB bound to the server cwd or a parent directory; never another project's DB)"}},
        strict=True,
    ),
    _tool_schema(
        "codegraph_explore",
        "One-call budgeted exploration (schema_version 1 envelope). Entry "
        "is exactly one of symbol (unique lookup; ambiguity returns "
        "candidates, never a ranked pick) or question (keywords propose "
        "ranked candidate roots, explored multi-root; candidates are "
        "proposals, not identity claims). Breadth-first callers/callees "
        "with full IDs, file:line, signatures for roots/direct neighbours, "
        "root source windows, edges, unresolved references, and explicit "
        "truncation/stale/incomplete signalling, packed whole within "
        "max_chars of serialized JSON (symbols pack before candidates/"
        "source; candidates and source windows are first page only). "
        "next_cursor continues symbol pages on the same index generation.",
        {"symbol": {"type": "string", "description": "Bare name, qualified name, or full ID (exactly one of symbol/question)"},
         "question": {"type": "string", "description": "Natural-language question; keywords propose candidate roots"},
         "direction": {"type": "string", "enum": ["both", "callers", "callees"], "description": "Traversal direction (default both)"},
         "depth": {"type": "integer", "description": "Traversal depth 0-4 (default 2)"},
         "max_chars": {"type": "integer", "description": "Char budget for the serialized JSON envelope, 2048-100000 (default 12000)"},
         "max_symbols": {"type": "integer", "description": "Max symbols per page, 1-200 (default 50); char budget is primary"},
         "max_roots": {"type": "integer", "description": "Max candidate roots for a question, 1-5 (default 3)"},
         "source": {"type": "string", "enum": ["none", "root"], "description": "Root source windows (default root; first page only)"},
         "max_source_lines": {"type": "integer", "description": "Max source lines per root, 0-300 (default 40)"},
         "include_unresolved": {"type": "boolean", "description": "Include unresolved references from roots (default true)"},
         "cursor": {"type": "string", "description": "Continuation cursor from a previous explore page"},
         "db": {"type": "string", "description": "DB path (default: DB bound to the server cwd or a parent directory; never another project's DB)"}},
        strict=True,
    ),
    _tool_schema(
        "codegraph_stats",
        "Index statistics: files, symbols, resolved edges, unresolved reference count, per-kind edge counts, project root, indexed-at time.",
        {"db": {"type": "string", "description": "DB path (default: DB bound to the server cwd or a parent directory; never another project's DB)"}},
    ),
]


_LEGACY_TOOLS = frozenset({
    "codegraph_index", "codegraph_search", "codegraph_callers",
    "codegraph_blast", "codegraph_stats"})


def _legacy_problems(name: str, args: dict) -> list:
    """Every argument problem in a legacy (plain-text) tool
    call, collected before any DB lookup or indexing.

    The legacy contract stays plain text — an ``ERROR: ...``
    result with isError, never the show/explore envelope —
    but invalid arguments are no longer discovered by
    KeyError/TypeError deep in a query, silently defaulted
    (``db: ""``, ``force: "false"``), or masked by a missing
    index.  Unknown arguments are still ignored (the legacy
    schemas are not strict), and blast gains no ``force``.
    """
    problems = []

    def check_db():
        db = args.get("db")
        if db is not None and (not isinstance(db, str) or not db):
            problems.append("db must be a non-empty string path.")

    def check_text(field):
        problem = _check_text(field, args.get(field))
        if problem:
            problems.append(problem)

    def check_limit():
        if "limit" in args:
            try:
                _validate_limit(args["limit"])
            except ValueError as e:
                problems.append(str(e))

    if name == "codegraph_index":
        # path is a filesystem path, not lookup text: any
        # non-empty string is legal here (even " "), and the
        # 2048-char/surrogate text rules do not apply; a
        # missing/empty/non-string path is the error.
        path = args.get("path")
        if not isinstance(path, str) or not path:
            problems.append("path must be a non-empty string.")
        if "force" in args:
            problem = _check_bool("force", args["force"])
            if problem:
                problems.append(problem)
        check_db()
    elif name == "codegraph_search":
        check_text("query")
        check_limit()
        check_db()
    elif name == "codegraph_callers":
        check_text("symbol")
        check_limit()
        check_db()
    elif name == "codegraph_blast":
        check_text("target")
        if "hops" in args:
            try:
                _validate_blast_hops(args["hops"])
            except ValueError as e:
                problems.append(str(e))
        check_limit()
        check_db()
    elif name == "codegraph_stats":
        check_db()
    return problems


def _handle_tool(name: str, args: dict) -> str:
    # Legacy tools validate every argument up front, like
    # show/explore: an invalid call is a plain-text ERROR
    # (isError), reported in full, whether or not the index
    # exists — never a missing-DB error masking it, and
    # never a structured envelope.
    if name in _LEGACY_TOOLS:
        problems = _legacy_problems(name, args)
        if problems:
            return "ERROR: " + " ".join(problems), True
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

    # Structured show/explore: every outcome, including a
    # missing index and invalid arguments, is a schema_version 1
    # envelope; isError mirrors ok=false.  Unknown arguments are
    # rejected, never ignored — checked here against a
    # whitelist before the DB lookup, so colliding names
    # (`conn`, `expected_root`) cannot reach the context
    # functions as duplicate keywords.  Symbol/question text
    # is likewise validated up front (a lone surrogate is
    # INVALID_ARGUMENT, not an internal error, whether or
    # not the index exists).
    if name in ("codegraph_show", "codegraph_explore"):
        kwargs = {k: v for k, v in args.items() if k != "db"}
        max_chars = kwargs.get("max_chars", 12000)
        if isinstance(max_chars, bool) \
                or not isinstance(max_chars, int) \
                or not 2048 <= max_chars <= 100000:
            max_chars = 12000
        allowed = _SHOW_ARGS if name == "codegraph_show" \
            else _EXPLORE_ARGS
        unknown = {k: v for k, v in kwargs.items()
                   if k not in allowed}
        problems = []
        if unknown:
            problems.append(_unknown_problem(unknown))
        for field in ("symbol", "question"):
            if field in allowed and field in kwargs \
                    and kwargs[field] is not None:
                problem = _check_text(field, kwargs[field])
                if problem:
                    problems.append(problem)
        if problems:
            env = _error_envelope(
                None, max_chars, "INVALID_ARGUMENT",
                " ".join(problems))
            return _dumps(env), True
        if db_path is not None and not isinstance(db_path, str):
            env = _error_envelope(
                None, max_chars, "INVALID_ARGUMENT",
                "db must be a string path.")
            return _dumps(env), True
        try:
            resolved, expected_root = _find_db_bound(db_path)
            conn = connect_readonly(resolved)
        except Exception as e:
            env = _error_envelope(
                None, max_chars, "INDEX_NOT_FOUND", str(e),
                hint="Index the project first, or pass db.")
            return _dumps(env), True
        try:
            if name == "codegraph_show":
                env = context_show(conn, expected_root=expected_root,
                                   **kwargs)
            else:
                env = context_explore(conn,
                                      expected_root=expected_root,
                                      **kwargs)
        except Exception:
            env = _error_envelope(
                conn, max_chars, "INTERNAL_ERROR",
                "Unexpected error while building context.")
        finally:
            conn.close()
        return _dumps(env), not env["ok"]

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
            return query_search(
                conn, args["query"],
                limit=args.get("limit", DEFAULT_SEARCH_LIMIT)), False
        if name == "codegraph_callers":
            return query_callers(
                conn, args["symbol"],
                limit=args.get("limit", DEFAULT_RESULT_LIMIT),
                raise_on_missing=True), False
        if name == "codegraph_blast":
            return query_blast(
                conn, args["target"], hops=args.get("hops", 2),
                limit=args.get("limit", DEFAULT_RESULT_LIMIT),
                raise_on_missing=True), False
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


def _send(response) -> None:
    """Serialize and write one response; a response that
    cannot be serialized (deeply nested echoed id, lone
    surrogate under a non-ASCII-safe encoder, ...) degrades
    to a plain Internal error instead of killing the loop."""
    try:
        text = json.dumps(response)
    except (ValueError, RecursionError, TypeError):
        text = json.dumps(
            _rpc_error(None, -32603, "Internal error"))
    print(text, flush=True)


def main():
    """Stdio JSON-RPC loop (MCP protocol 2024-11-05).

    The loop survives malformed input and keeps serving:
    unparseable lines — bad JSON, an integer past Python's
    digit limit (ValueError, not JSONDecodeError), nesting
    past the recursion limit, undecodable bytes — get a
    -32700 Parse error; a handler or serialization failure
    gets -32603.  One hostile line must never end the
    session."""
    while True:
        # Read bytes when available so undecodable input is
        # a parse error per line, not a UnicodeDecodeError
        # that tears down the text stream.
        stream = sys.stdin
        buffer = getattr(stream, "buffer", None)
        raw = buffer.readline() if buffer is not None \
            else stream.readline()
        if not raw:
            break
        if isinstance(raw, bytes):
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError:
                _send(_rpc_error(None, -32700, "Parse error"))
                continue
        else:
            line = raw
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            _send(_rpc_error(None, -32700, "Parse error"))
            continue
        try:
            response = _handle_message(msg)
        except Exception:
            rid = msg.get("id") if isinstance(msg, dict) else None
            if not (rid is None or isinstance(
                    rid, (str, int, float, bool))):
                rid = None
            response = _rpc_error(rid, -32603, "Internal error")
        if response is not None:
            _send(response)


if __name__ == "__main__":
    main()
