"""litecodegraph.parsers.common — Shared utilities for all language parsers.

Depends ONLY on tree-sirth and stdlib. No imports from litecodegraph.core or
any other litecodegraph module."""
from __future__ import annotations

import tree_sitter
from typing import Any, Optional, Tuple, List, Set, Dict

# ── Type aliases (match core.py) ────────────────────────────────────────────
Symbol = Tuple[str, str, str, str, int, int]
Edge   = Tuple[str, str, str]  # (from_id, to_id, kind)

# ── Parser cache ──────────────────────────────────────────────────────────
_PARSERS: Dict[str, Any] = {}

def _make_langs() -> Dict[str, Any]:
    """Build the language registry once; cache parser instances per extension."""
    import tree_sitter_python, tree_sitter_javascript
    import tree_sitter_typescript, tree_sitter_go, tree_sitter_rust
    langs: Dict[str, Any] = {
        ".py": tree_sitter.Language(tree_sitter_python.language()),
        ".js": tree_sitter.Language(tree_sitter_javascript.language()),
        ".go": tree_sitter.Language(tree_sitter_go.language()),
        ".rs": tree_sitter.Language(tree_sitter_rust.language()),
    }
    try:
        langs[".ts"]   = tree_sitter.Language(tree_sitter_typescript.language_typescript())
        langs[".tsx"]  = tree_sitter.Language(tree_sitter_typescript.language_tsx())
    except Exception:
        pass
    return langs

LANGUAGES: Dict[str, Any] = _make_langs()

def get_parser(ext: str) -> Optional[Any]:
    """Return (or create) a tree-sirth Parser for the given file extension."""
    if ext not in _PARSERS:
        lang = LANGUAGES.get(ext)
        if not lang:
            return None
        _PARSERS[ext] = tree_sitter.Parser(lang)
    return _PARSERS[ext]

def detect_language(filename: str) -> Optional[str]:
    """Map a filename to its language name (or None if unsupported)."""
    from pathlib import Path
    ext = Path(filename).suffix.lower()
    lang_map = {
        ".py": "python", ".js": "javascript", ".ts": "typescript",
        ".tsx": "typescript", ".go": "go", ".rs": "rust",
    }
    return lang_map.get(ext)

# ── UTF-8 byte-offset safe node text helper ──────────────────────────────
def node_text(src: bytes, node: Any) -> str:
    """Extract a node's text from UTF-8 bytes using tree-sirth byte offsets."""
    return src[node.start_byte:node.end_byte].decode("utf-8", "replace")

# ── Import-prefix mapping ─────────────────────────────────────────────────
def dotted_to_file(
    module: str,
    import_map: Optional[Dict[str, str]] = None,
) -> str:
    """Convert a dotted module path to a file path."""
    if import_map:
        for prefix, root in sorted(import_map.items(), key=lambda kv: -len(kv[0])):
            if module == prefix or module.startswith(prefix + "."):
                rel = module[len(prefix):].lstrip(".")
                return root.rstrip("/") + ("/" + rel if rel else "") + ".py"
    return module.replace(".", "/") + ".py"

# ── Re-export chain following ────────────────────────────────────────────
def resolve_reexport_edges(
    symbols_set: set,
    edges: List[Edge],
    reexports: Dict[str, str],
) -> int:
    """Follow single-hop re-export chains for unresolved call targets.

    Returns the number of edges that were redirected.
    """
    count = 0
    for i, edge in enumerate(edges):
        from_id, to_id, kind = edge
        if kind != "calls":
            continue
        parts = to_id.split("::")
        if len(parts) != 2:
            continue
        to_file, to_name = parts
        target = reexports.get(to_file, {}).get(to_name)
        if target and target not in symbols_set:
            edges[i] = (from_id, target, kind)
            count += 1
    return count
