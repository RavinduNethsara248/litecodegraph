"""litecodegraph — local, zero-cloud code-graph indexer.

Index a codebase with tree-sitter, query symbols and call edges with
SQLite + FTS5, and expose the result over MCP for AI agents.

No daemon. No cloud. No LLM in the indexer. Just a file on disk.
"""

__version__ = "0.6.0"
