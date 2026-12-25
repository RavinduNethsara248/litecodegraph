#!/usr/bin/env python3
"""
litecodegraph — Local SQLite code-graph indexer and query tool for AI agents.

Usage:
  python -m codegraph index <project_dir> [--db <path>] [--force] [--json]
  python -m codegraph callers <symbol> [--db <path>] [--json]
  python -m codegraph blast <target> [--hops N] [--db <path>] [--json]
  python -m codegraph search <query> [--db <path>] [--json]
  python -m codegraph show <symbol> [--db <path>] [--json]
  python -m codegraph stats [--db <path>] [--json]
"""
from __future__ import annotations

import sys
import os
import json
import sqlite3
import hashlib
import time
import re
import posixpath
from pathlib import Path
from typing import Any, Optional

# ── Tree-sitter ─────────────────────────────────────────────────────────────────
import tree_sitter
import tree_sitter_python
import tree_sitter_javascript
import tree_sitter_typescript
import tree_sitter_go
import tree_sitter_rust

# ── Language registry ───────────────────────────────────────────────────────────
def _make_langs() -> dict[str, tree_sitter.Language]:
    langs: dict[str, tree_sitter.Language] = {
        ".py":  tree_sitter.Language(tree_sitter_python.language()),
        ".js":  tree_sitter.Language(tree_sitter_javascript.language()),
        ".go":  tree_sitter.Language(tree_sitter_go.language()),
        ".rs":  tree_sitter.Language(tree_sitter_rust.language()),
    }
    try:
        langs[".ts"]   = tree_sitter.Language(tree_sitter_typescript.language_typescript())
        langs[".tsx"]  = tree_sitter.Language(tree_sitter_typescript.language_tsx())
    except Exception:
        pass
    return langs

LANGUAGES: dict[str, tree_sitter.Language] = _make_langs()

EXT_MAP: dict[str, str] = {
    "python": ".py", "javascript": ".js", "typescript": ".ts",
    "go": ".go", "rust": ".rs",
}

def get_parser(ext: str) -> Optional[tree_sitter.Parser]:
    lang = LANGUAGES.get(ext)
    return tree_sitter.Parser(lang) if lang else None

def detect_language(filename: str) -> Optional[str]:
    ext = Path(filename).suffix.lower()
    lang_map = {
        ".py": "python", ".js": "javascript", ".ts": "typescript",
        ".tsx": "typescript", ".go": "go", ".rs": "rust",
    }
    return lang_map.get(ext)

# ── DB schema (with FTS5) ──────────────────────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path       TEXT PRIMARY KEY,
    language   TEXT,
    mtime      REAL,
    size       INTEGER,
    hash       TEXT
);
CREATE TABLE IF NOT EXISTS symbols (
    id        TEXT PRIMARY KEY,
    name      TEXT,
    kind      TEXT,
    file      TEXT,
    line_start INTEGER,
    line_end   INTEGER
);
CREATE TABLE IF NOT EXISTS edges (
    from_id  TEXT,
    to_id    TEXT,
    kind     TEXT,
    PRIMARY KEY (from_id, to_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_edges_to   ON edges(to_id);
CREATE INDEX IF NOT EXISTS idx_edges_from ON edges(from_id);
CREATE INDEX IF NOT EXISTS idx_sym_name   ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_sym_file   ON symbols(file);
CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(name, file, kind);
"""

def default_db_path(project_dir: str) -> str:
    return os.path.expanduser(f"~/.codegraph/{Path(project_dir).resolve().name}.db")

def connect(db_path: str) -> sqlite3.Connection:
    db_path = os.path.expanduser(db_path)
    db_path = os.path.abspath(db_path)
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
    if "hash" not in cols:
        conn.execute("ALTER TABLE files ADD COLUMN hash TEXT")
        conn.commit()
    return conn

# ── Symbol / Edge data types (tuples) ──────────────────────────────────────────
Symbol = tuple[str, str, str, str, int, int]
Edge   = tuple[str, str, str]

# Per-file re-export table, populated during extraction and consulted by the
# re-export resolution pass.  Shape: {rel_path: {local_name: source_module_path}}
_REEXPORTS: dict[str, dict[str, str]] = {}
_WILDCARD_IMPORTS: dict[str, list[str]] = {}

# Optional import-prefix -> filesystem-root remap, loaded from a config file.
# Shape: {prefix: root} e.g. {"myorg": "crates/myorg"}.  Set by index_project().
_IMPORT_MAP: dict[str, str] = {}


def dotted_to_file(module: str) -> str:
    """Convert a dotted module name to a project-relative file path.

    Honors the active _IMPORT_MAP: the longest matching prefix is remapped to
    its configured root before the remaining dotted segments become path
    segments.  Without a matching prefix, the default `a.b -> a/b.py` applies.
    """
    if _IMPORT_MAP:
        for prefix, root in sorted(_IMPORT_MAP.items(), key=lambda kv: -len(kv[0])):
            root = root.rstrip("/")
            if module == prefix:
                return root + ".py"
            if module.startswith(prefix + "."):
                rest = module[len(prefix) + 1:]
                return root + "/" + rest.replace(".", "/") + ".py"
    return module.replace(".", "/") + ".py"


def load_import_map(path: Optional[str]) -> dict:
    """Load an import_map config.  Auto-detects `.litecodegraph.json` too.

    Accepts either {"import_map": {...}} or a bare {...}.
    """
    if path is None:
        # auto-detect in cwd
        cand = ".litecodegraph.json"
        if not os.path.exists(cand):
            return {}
        path = cand
    with open(path) as f:
        data = json.load(f)
    if isinstance(data, dict) and "import_map" in data:
        data = data["import_map"]
    # normalize: ensure values are strings
    return {str(k): str(v) for k, v in (data or {}).items()}

# ── Language extractors ─────────────────────────────────────────────────────────

def node_text(src: bytes, node: Any) -> str:
    """Extract a node's text from UTF-8 bytes using tree-sitter byte offsets.

    tree-sitter reports UTF-8 *byte* offsets; slicing a decoded `str` with
    them is only correct for pure-ASCII source.  Slicing the original bytes
    (and decoding with replace) is correct for any UTF-8 file, so this is
    the single place every extractor reads node text from.
    """
    return src[node.start_byte:node.end_byte].decode("utf-8", "replace")



# ── PR 2: Relative import resolution ───────────────────────────────────

def _resolve_relative_module(rel_path: str, level: int, mod_name: Optional[str]) -> str:
    """Resolve `from . / ..sub import X` relative to rel_path."""
    cur_dir = posixpath.dirname(rel_path.replace("\\", "/"))
    parts = [p for p in cur_dir.split("/") if p and p != "."]
    up = max(level - 1, 0)
    base = parts[:-up] if up and up <= len(parts) else (parts if up == 0 else [])
    if mod_name:
        return posixpath.join(*base, *mod_name.split(".")) + ".py"
    return posixpath.join(*base, "__init__.py") if base else "__init__.py"
def extract_python(code: str, rel_path: str) -> tuple[list[Symbol], list[Edge]]:
    parser = get_parser(".py")
    if not parser:
        return [], []
    src = code.encode("utf-8")
    tree = parser.parse(src)
    symbols: list[Symbol] = []
    edges: list[Edge] = []
    local_names: set[str] = set()
    imported_names: dict[str, str] = {}
    class_parents: dict[str, list[str]] = {}  # class_name -> [parent_class_names]

    def collect(node: Any) -> None:
        nonlocal src
        if node.type in ("function_definition", "class_definition"):
            m = re.search(r"(?:def|class)\s+(\w+)", node_text(src, node))
            if m:
                name = m.group(1)
                local_names.add(name)
                kind = "function" if node.type == "function_definition" else "class"
                symbols.append((f"{rel_path}::{name}", name, kind, rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
                # Track class inheritance
                if node.type == "class_definition":
                    for child in node.children:
                        if child.type == "argument_list":
                            text = node_text(src, child)
                            for parent in re.findall(r"(\w+)", text):
                                if parent not in ("object", "str", "int", "float", "list", "dict", "set", "tuple", "bool"):
                                    # Support multiple inheritance: store all parents
                                    class_parents.setdefault(name, []).append(parent)
        elif node.type == "import_from_statement":
            # PR 2: Support relative imports (from . / ..sub), aliased, and wildcard
            mod_node = node.child_by_field_name("module_name")
            target_file: Optional[str] = None
            if mod_node:
                if mod_node.type == "dotted_name":
                    target_file = dotted_to_file(node_text(src, mod_node))
                elif mod_node.type == "relative_import":
                    level = 0
                    mod_name = None
                    for sub in mod_node.children:
                        if sub.type == "import_prefix":
                            level = len(node_text(src, sub))
                        elif sub.type == "dotted_name":
                            mod_name = node_text(src, sub)
                    target_file = _resolve_relative_module(rel_path, level, mod_name)

            if target_file:
                reexports = _REEXPORTS.setdefault(rel_path, {})
                wildcard_imports_list = _WILDCARD_IMPORTS.setdefault(rel_path, [])
                seen_import = False
                for child in node.children:
                    if child.type == "import":
                        seen_import = True
                        continue
                    if not seen_import:
                        continue

                    if child.type == "dotted_name":
                        nm = node_text(src, child)
                        local_names.add(nm)
                        imported_names[nm] = target_file
                        reexports[nm] = target_file

                    elif child.type == "aliased_import":
                        orig_n = child.child_by_field_name("name")
                        alias_n = child.child_by_field_name("alias")
                        if orig_n and alias_n:
                            orig = node_text(src, orig_n)
                            alias = node_text(src, alias_n)
                            local_names.add(alias)
                            imported_names[alias] = target_file
                            reexports[alias] = target_file

                    elif child.type == "wildcard_import":
                        wildcard_imports_list.append(target_file)
        elif node.type == "import_statement":
            for child in node.children:
                if child.type in ("dotted_name", "identifier"):
                    full_mod = node_text(src, child)
                    mod = full_mod.split(".")[0]
                    local_names.add(mod)
                    # Bind the top-level package name to its __init__ path
                    imported_names[mod] = dotted_to_file(full_mod)
        for child in node.children:
            collect(child)

    collect(tree.root_node)

    def find_calls(node: Any, enclosing: Optional[str] = None) -> None:
        nonlocal src
        if node.type in ("function_definition", "class_definition"):
            m = re.search(r"(?:def|class)\s+(\w+)", node_text(src, node))
            if m:
                enclosing = m.group(1)
        if node.type == "call":
            func_node = node.child_by_field_name("function")
            if func_node and func_node.type in ("identifier", "attribute"):
                if func_node.type == "identifier":
                    callee = node_text(src, func_node)
                else:
                    # Attribute call: obj.method() -> extract the method name
                    # (the last identifier/attribute, not the object).
                    idents = [node_text(src, c) for c in func_node.children
                              if c.type in ("identifier", "attribute")]
                    callee = idents[-1] if idents else None
                if callee and callee in local_names:
                    caller_id = f"{rel_path}::{enclosing}" if enclosing else f"{rel_path}::file"
                    callee_id = (f"{imported_names[callee]}::{callee}"
                                 if callee in imported_names
                                 else f"{rel_path}::{callee}")
                    edges.append((caller_id, callee_id, "calls"))
        for child in node.children:
            find_calls(child, enclosing)

    find_calls(tree.root_node)

    # Class hierarchy edges
    for child_name, parent_names in class_parents.items():
        for parent_name in parent_names:
            parent_file = imported_names.get(parent_name, rel_path)
            edges.append((f"{rel_path}::{child_name}", f"{parent_file}::{parent_name}", "extends"))

    symbols.append((f"{rel_path}::file", "file", "file", rel_path, 1, code.count("\n") + 1))
    return symbols, edges


def extract_js_ts(code: str, rel_path: str, lang: str) -> tuple[list[Symbol], list[Edge]]:
    ext = ".ts" if lang == "typescript" else ".js"
    parser = get_parser(ext)
    if not parser:
        return [], []
    src = code.encode("utf-8")
    tree = parser.parse(src)
    symbols: list[Symbol] = []
    edges: list[Edge] = []
    local_names: set[str] = set()
    imported_names: dict[str, str] = {}

    def collect(node: Any) -> None:
        nonlocal src
        if node.type in ("function_declaration", "class_declaration"):
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                local_names.add(name)
                kind = "function" if node.type == "function_declaration" else "class"
                symbols.append((f"{rel_path}::{name}", name, kind, rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "method_definition":
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                local_names.add(name)
                symbols.append((f"{rel_path}::{name}", name, "method", rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if name_node and val_node and val_node.type in ("arrow_function", "function_expression"):
                name = node_text(src, name_node)
                local_names.add(name)
                symbols.append((f"{rel_path}::{name}", name, "function", rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "import_statement":
            src_node = node.child_by_field_name("source")
            if src_node:
                import_src = node_text(src, src_node).strip("\"'")
                file_dir = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
                if import_src.startswith("."):
                    parts = ((file_dir + "/" + import_src) if file_dir else import_src).split("/")
                    resolved = []
                    for p in parts:
                        if p == "..":
                            if resolved:
                                resolved.pop()
                        elif p not in (".", ""):
                            resolved.append(p)
                    target_file = "/".join(resolved)
                else:
                    # Bare specifier (react, lodash, @org/pkg): treat as external
                    # unless import_map explicitly remaps it. Don't create phantom
                    # src/{pkg}.ts files for third-party modules.
                    target_file = import_src
                if not any(target_file.endswith(e) for e in (".js", ".ts", ".tsx")):
                    target_file += ext

                def find_names(n: Any) -> None:
                    if n.type == "named_imports":
                        for sub in n.children:
                            if sub.type == "import_specifier":
                                for subsub in sub.children:
                                    if subsub.type == "identifier":
                                        name = node_text(src, subsub)
                                        local_names.add(name)
                                        imported_names[name] = target_file
                                        break
                    elif n.type == "import_clause":
                        for sub in n.children:
                            find_names(sub)
                        for sub in n.children:
                            if sub.type == "identifier":
                                name = node_text(src, sub)
                                local_names.add(name)
                                imported_names[name] = target_file
                for child in node.children:
                    find_names(child)
        for child in node.children:
            collect(child)

    collect(tree.root_node)

    def find_calls(node: Any, enclosing: Optional[str] = None) -> None:
        nonlocal src
        if node.type in ("function_declaration", "method_definition"):
            name_node = node.child_by_field_name("name")
            if name_node:
                enclosing = node_text(src, name_node)
        if node.type == "call_expression":
            func_node = node.child_by_field_name("function")
            if func_node and func_node.type in ("identifier", "member_expression", "member_expression_chain"):
                if func_node.type == "identifier":
                    callee = node_text(src, func_node)
                else:
                    # member_expression: obj.method (or obj.property_identifier)
                    # The method/property name is a property_identifier (or the
                    # last identifier in the chain), not the object name.
                    children = list(func_node.children)
                    callee = None
                    for c in reversed(children):
                        if c.type in ("property_identifier", "identifier"):
                            callee = node_text(src, c)
                            break
                if callee and callee in local_names:
                    caller_id = f"{rel_path}::{enclosing}" if enclosing else f"{rel_path}::file"
                    callee_id = (f"{imported_names[callee]}::{callee}"
                                 if callee in imported_names
                                 else f"{rel_path}::{callee}")
                    edges.append((caller_id, callee_id, "calls"))
        for child in node.children:
            find_calls(child, enclosing)

    find_calls(tree.root_node)
    symbols.append((f"{rel_path}::file", "file", "file", rel_path, 1, code.count("\n") + 1))
    return symbols, edges


def extract_go(code: str, rel_path: str) -> tuple[list[Symbol], list[Edge]]:
    parser = get_parser(".go")
    if not parser:
        return [], []
    src = code.encode("utf-8")
    tree = parser.parse(src)
    symbols: list[Symbol] = []
    edges: list[Edge] = []
    local_names: set[str] = set()
    imported_names: dict[str, str] = {}
    method_owners: dict[str, list[str]] = {}

    def collect(node: Any) -> None:
        nonlocal src
        if node.type in ("function_declaration", "method_declaration"):
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                # Qualify method names with the receiver type: Type::method
                if node.type == "method_declaration":
                    recv_node = node.child_by_field_name("receiver")
                    recv_type = "recv"
                    if recv_node:
                        # Extract the type name from the receiver (handles pointer/value).
                        # The receiver is a parameter_list; the type is inside a
                        # parameter_declaration, possibly wrapped in pointer_type.
                        for c in recv_node.children:
                            if c.type == "parameter_declaration":
                                for cc in c.children:
                                    if cc.type == "pointer_type":
                                        for ccc in cc.children:
                                            if ccc.type == "type_identifier":
                                                recv_type = node_text(src, ccc)
                                                break
                                    elif cc.type == "type_identifier":
                                        recv_type = node_text(src, cc)
                                        break
                            if recv_type != "recv":
                                break
                    full_name = f"{recv_type}::{name}"
                    local_names.add(name)  # allow simple name calls
                    method_owners.setdefault(name, []).append(recv_type)
                    symbols.append((f"{rel_path}::{full_name}", name, "method", rel_path,
                                    node.start_point[0] + 1, node.end_point[0] + 1))
                else:
                    local_names.add(name)
                    symbols.append((f"{rel_path}::{name}", name, "function", rel_path,
                                    node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "type_declaration":
            for child in node.children:
                if child.type == "type_spec":
                    name_node = child.child_by_field_name("name")
                    if name_node:
                        name = node_text(src, name_node)
                        local_names.add(name)
                        symbols.append((f"{rel_path}::{name}", name, "type", rel_path,
                                        node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "import_declaration":
            # Walk the import specs (handles both single and block imports).
            def _import_specs(n: Any) -> None:
                for c in n.children:
                    if c.type == "import_spec":
                        path_node = c.child_by_field_name("path")
                        name_node = c.child_by_field_name("name")
                        if not path_node:
                            continue
                        import_path = node_text(src, path_node).strip('"')
                        # Named import: import foo "path" -> alias foo; else last segment
                        if name_node:
                            alias = node_text(src, name_node)
                        else:
                            alias = import_path.split("/")[-1]
                        if alias == "_":
                            continue
                        local_names.add(alias)
                        # Point the alias at the full import path so cross-package
                        # call edges carry a meaningful target identifier.
                        imported_names[alias] = import_path
                    elif c.type in ("import_spec_list", "import_declaration"):
                        _import_specs(c)
            _import_specs(node)
        for child in node.children:
            collect(child)

    collect(tree.root_node)

    def find_calls(node: Any, enclosing: Optional[str] = None) -> None:
        nonlocal src
        if node.type in ("function_declaration", "method_declaration"):
            name_node = node.child_by_field_name("name")
            if name_node:
                m_name = node_text(src, name_node)
                if node.type == "method_declaration":
                    recv_node = node.child_by_field_name("receiver")
                    recv_type = "recv"
                    if recv_node:
                        for c in recv_node.children:
                            if c.type == "parameter_declaration":
                                for cc in c.children:
                                    if cc.type == "pointer_type":
                                        for ccc in cc.children:
                                            if ccc.type == "type_identifier":
                                                recv_type = node_text(src, ccc)
                                                break
                                    elif cc.type == "type_identifier":
                                        recv_type = node_text(src, cc)
                                        break
                            if recv_type != "recv":
                                break
                    enclosing = f"{recv_type}::{m_name}"
                else:
                    enclosing = m_name
        if node.type == "call_expression":
            func_node = node.child_by_field_name("function")
            if not func_node:
                for child in node.children:
                    if child.type in ("identifier", "selector_expression"):
                        func_node = child
                        break
            if func_node:
                if func_node.type == "identifier":
                    callee = node_text(src, func_node)
                    if callee in local_names:
                        caller_id = f"{rel_path}::{enclosing}" if enclosing else f"{rel_path}::file"
                        callee_id = f"{rel_path}::{callee}"
                        if callee_id != caller_id:
                            edges.append((caller_id, callee_id, "calls"))
                elif func_node.type == "selector_expression":
                    idents = [node_text(src, c) for c in func_node.children
                              if c.type in ("identifier", "package_identifier",
                                            "type_identifier", "field_identifier")]
                    if len(idents) >= 2:
                        pkg_alias, fn = idents[0], idents[-1]
                        caller_id = f"{rel_path}::{enclosing}" if enclosing else f"{rel_path}::file"
                        if pkg_alias in imported_names:
                            edges.append((caller_id, f"{imported_names[pkg_alias]}::{fn}", "calls"))
                        elif fn in local_names:
                            owners = method_owners.get(fn, [])
                            if len(owners) == 1:
                                edges.append((caller_id, f"{rel_path}::{owners[0]}::{fn}", "calls"))
                            else:
                                edges.append((caller_id, f"{rel_path}::{fn}", "calls"))
        for child in node.children:
            find_calls(child, enclosing)

    find_calls(tree.root_node)
    symbols.append((f"{rel_path}::file", "file", "file", rel_path, 1, code.count("\n") + 1))
    return symbols, edges


def extract_rust(code: str, rel_path: str) -> tuple[list[Symbol], list[Edge]]:
    parser = get_parser(".rs")
    if not parser:
        return [], []
    src = code.encode("utf-8")
    tree = parser.parse(src)
    symbols: list[Symbol] = []
    edges: list[Edge] = []
    local_names: set[str] = set()
    imported_names: dict[str, str] = {}

    def collect(node: Any) -> None:
        nonlocal src
        if node.type == "function_item":
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                local_names.add(name)
                symbols.append((f"{rel_path}::{name}", name, "function", rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "impl_item":
            # impl Trait for Type { ... }
            type_node = node.child_by_field_name("type")
            trait_node = node.child_by_field_name("trait")
            if type_node:
                type_name = node_text(src, type_node).split("<")[0].strip()
                if trait_node:
                    trait_name = node_text(src, trait_node).split("<")[0].strip()
                    # Edge: type implements trait
                    edges.append((f"{rel_path}::{type_name}", f"{rel_path}::{trait_name}", "implements"))
                # Index methods in the impl block
            for child in node.children:
                if child.type == "declaration_list":
                    for sub in child.children:
                        if sub.type == "function_item":
                            # Qualify method names with the type: Type::method
                            m_name_node = sub.child_by_field_name("name")
                            if m_name_node and type_node:
                                m_name = node_text(src, m_name_node)
                                full_m_name = f"{type_name}::{m_name}"
                                local_names.add(m_name) # allow simple name calls
                                symbols.append((f"{rel_path}::{full_m_name}", m_name, "method", rel_path,
                                                sub.start_point[0] + 1, sub.end_point[0] + 1))
        elif node.type in ("trait_item", "enum_item", "type_item", "struct_item"):
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                local_names.add(name)
                kind = node.type.replace("_item", "")
                symbols.append((f"{rel_path}::{name}", name, kind, rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "macro_definition":
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                local_names.add(name)
                symbols.append((f"{rel_path}::{name}", name, "macro", rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "use_declaration":
            # use a::b::c;  ->  c is imported from a::b
            for c in node.children:
                if c.type == "scoped_identifier":
                    segs = [node_text(src, i) for i in c.children if i.type == "identifier"]
                    if len(segs) >= 2:
                        mod, fn = "::".join(segs[:-1]), segs[-1]
                        local_names.add(fn)
                        imported_names[fn] = f"{mod}.rs"
                elif c.type == "identifier":
                    # use foo;  ->  foo is imported from crate root
                    name = node_text(src, c)
                    local_names.add(name)
                    imported_names[name] = f"{name}.rs"
        elif node.type == "macro_invocation":
            # macro!(...)  ->  record as a call to the macro
            name_node = node.child_by_field_name("macro")
            if name_node:
                macro_name = node_text(src, name_node)
                if macro_name in local_names:
                    # We'll handle this in find_calls or just add to local names
                    pass
        elif node.type == "struct_item":
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                local_names.add(name)
                symbols.append((f"{rel_path}::{name}", name, "struct", rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "use_declaration":
            # use mymod::myfunc;  ->  myfunc is imported from mymod.
            # The path lives in a scoped_identifier whose identifiers are
            # [mymod, myfunc]; first is the module, last is the name.
            for c in node.children:
                if c.type == "scoped_identifier":
                    segs = [node_text(src, i) for i in c.children
                             if i.type == "identifier"]
                    if len(segs) >= 2:
                        mod, fn = segs[0], segs[-1]
                        local_names.add(fn)
                        # Best-effort module file: mymod -> mymod.rs (or mymod/ dir)
                        imported_names[fn] = f"{mod}.rs"
                    elif len(segs) == 1:
                        local_names.add(segs[0])
                elif c.type == "use_tree":
                    # use mymod::{a, b};  — recurse into the group
                    for sub in c.children:
                        if sub.type == "use_group" or sub.type == "use_item":
                            for inner in sub.children:
                                if inner.type == "identifier":
                                    local_names.add(node_text(src, inner))
        for child in node.children:
            collect(child)

    collect(tree.root_node)

    def find_calls(node: Any, enclosing: Optional[str] = None) -> None:
        nonlocal src
        if node.type == "function_item":
            name_node = node.child_by_field_name("name")
            if name_node:
                enclosing = node_text(src, name_node)
        if node.type == "call_expression":
            func_node = node.child_by_field_name("function")
            if func_node and func_node.type in ("identifier", "field_expression", "scoped_identifier"):
                if func_node.type == "identifier":
                    callee = node_text(src, func_node)
                elif func_node.type == "field_expression":
                    # obj.method()
                    p_node = func_node.child_by_field_name("field")
                    callee = node_text(src, p_node) if p_node else None
                elif func_node.type == "scoped_identifier":
                    # mod::func() or Type::method()
                    p_node = func_node.child_by_field_name("name")
                    callee = node_text(src, p_node) if p_node else None
                else:
                    callee = None
                if callee and callee in local_names:
                    caller_id = f"{rel_path}::{enclosing}" if enclosing else f"{rel_path}::file"
                    callee_id = (f"{imported_names[callee]}::{callee}"
                                 if callee in imported_names
                                 else f"{rel_path}::{callee}")
                    if callee_id != caller_id:
                        edges.append((caller_id, callee_id, "calls"))
        for child in node.children:
            find_calls(child, enclosing)

    find_calls(tree.root_node)
    symbols.append((f"{rel_path}::file", "file", "file", rel_path, 1, code.count("\n") + 1))
    return symbols, edges


def extract_symbols_and_edges(code: str, file_path: str, rel_path: str, lang: str = "python") -> tuple[list[Symbol], list[Edge]]:
    if lang == "python":
        return extract_python(code, rel_path)
    elif lang in ("javascript", "typescript"):
        return extract_js_ts(code, rel_path, lang)
    elif lang == "go":
        return extract_go(code, rel_path)
    elif lang == "rust":
        return extract_rust(code, rel_path)
    else:
        return ([], [])

# ── Indexing ────────────────────────────────────────────────────────────────────

def resolve_reexport_edges(symbols_set: set, edges: list) -> int:
    """Follow re-export chains one hop for unresolved call/extends targets.

    If an edge points at `file::name` that is not a defined symbol but `file`
    re-exports `name` (imported from another module), redirect the edge to
    the re-export source. Returns the number of edges redirected.
    Single hop only, and only applied when the redirected target exists —
    otherwise the edge is left untouched.
    """
    redirected = 0
    for i, edge in enumerate(edges):
        frm, to, kind = edge
        if kind not in ("calls", "extends"):
            continue
        if "::" not in to:
            continue
        to_file, to_name = to.rsplit("::", 1)
        if to in symbols_set:
            continue  # already resolves directly
        src = _REEXPORTS.get(to_file, {}).get(to_name)
        if not src:
            continue
        new_target = f"{src}::{to_name}"
        if new_target in symbols_set:
            edges[i] = (frm, new_target, kind)
            redirected += 1
    return redirected


def index_project(project_dir: str, db_path: Optional[str] = None, force: bool = False, import_map: Optional[dict] = None) -> dict[str, Any]:
    project_dir = os.path.abspath(project_dir)
    db_path = default_db_path(project_dir) if db_path is None else os.path.expanduser(db_path)
    conn = connect(db_path)
    cur = conn.cursor()

    if force:
        cur.execute("DELETE FROM edges")
        cur.execute("DELETE FROM symbols")
        cur.execute("DELETE FROM files")
        cur.execute("DELETE FROM symbols_fts")
        conn.commit()
        existing: dict[str, tuple] = {}
    else:
        cur.execute("SELECT path, mtime, hash FROM files")
        existing = {r[0]: (r[1], r[2]) for r in cur.fetchall()}

    supported_exts = {".py", ".js", ".ts", ".tsx", ".go", ".rs"}
    py_files: list[str] = []
    for root, dirs, files in os.walk(project_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("__pycache__", "node_modules", "venv", ".venv")]
        for f in files:
            if Path(f).suffix.lower() in supported_exts:
                py_files.append(os.path.join(root, f))

    global _REEXPORTS, _IMPORT_MAP
    _REEXPORTS = {}
    _IMPORT_MAP = import_map or {}
    all_symbols: list[Symbol] = []
    all_edges: list[Edge] = []
    all_files: list[tuple[str, str, float, int, str]] = []

    t0 = time.time()
    # Identify files to re-index (changed or new)

    # Prune deleted files
    current_rel_paths = {os.path.relpath(f, project_dir) for f in py_files}
    deleted_paths = set(existing.keys()) - current_rel_paths
    if deleted_paths:
        for dp in deleted_paths:
            cur.execute("DELETE FROM files WHERE path = ?", (dp,))
            cur.execute("DELETE FROM symbols WHERE file = ?", (dp,))
            # Outgoing edges only: incoming edges are source-faithful
            # (callers still import the deleted module) and heal if the
            # file is recreated, keeping incremental == force indexing.
            cur.execute(
                "DELETE FROM edges WHERE substr(from_id, 1, length(?) + 2) = ? || '::'",
                (dp, dp),
            )
    to_reindex = []
    code_cache: dict[str, str] = {}
    for full in py_files:
        rel = os.path.relpath(full, project_dir)
        st = os.stat(full)
        if rel in existing and not force and abs(st.st_mtime - existing[rel][0]) < 0.01:
            # mtime unchanged is not proof of unchanged content (git
            # checkout, touch -r): verify against the stored hash.
            try:
                code = open(full, "r", errors="replace").read()
            except OSError:
                continue
            file_hash = hashlib.md5(code.encode("utf-8", errors="replace")).hexdigest()
            if existing[rel][1] is not None and file_hash == existing[rel][1]:
                continue
            code_cache[rel] = code
        to_reindex.append((full, rel, st))

    # Purge old data for files being re-indexed
    if to_reindex and not force:
        rel_paths = [r[1] for r in to_reindex]
        # Purge symbols
        cur.executemany("DELETE FROM symbols WHERE file = ?", [(p,) for p in rel_paths])
        # Purge edges from these files
        cur.executemany(
            "DELETE FROM edges WHERE substr(from_id, 1, length(?) + 2) = ? || '::'",
            [(p, p) for p in rel_paths],
        )

    for full, rel, st in to_reindex:
        code = code_cache.get(rel)
        if code is None:
            try:
                code = open(full, "r", errors="replace").read()
            except OSError:
                continue
        file_hash = hashlib.md5(code.encode("utf-8", errors="replace")).hexdigest()
        lang = detect_language(full) or "unknown"
        symbols, edges = extract_symbols_and_edges(code, full, rel, lang)
        all_symbols.extend(symbols)
        all_edges.extend(edges)
        all_files.append((rel, lang, st.st_mtime, st.st_size, file_hash))

    # Resolve re-export chains for targets that don't resolve directly
    symbols_set = {s[0] for s in all_symbols}
    reexports_followed = resolve_reexport_edges(symbols_set, all_edges)

    # Batch inserts
    cur.executemany(
        "INSERT OR REPLACE INTO files (path, language, mtime, size, hash) VALUES (?,?,?,?,?)",
        all_files,
    )
    cur.executemany(
        "INSERT OR REPLACE INTO symbols (id, name, kind, file, line_start, line_end) VALUES (?,?,?,?,?,?)",
        all_symbols,
    )
    cur.executemany(
        "INSERT OR REPLACE INTO edges (from_id, to_id, kind) VALUES (?,?,?)",
        all_edges,
    )
    # Update FTS index
    cur.execute("DELETE FROM symbols_fts")
    cur.execute("INSERT INTO symbols_fts(rowid, name, file, kind) SELECT rowid, name, file, kind FROM symbols")
    conn.commit()
    conn.close()

    elapsed = time.time() - t0
    return {
        "indexed": len(all_files),
        "skipped": len(py_files) - len(all_files),
        "symbols": len(all_symbols),
        "edges": len(all_edges),
        "reexports_followed": reexports_followed,
        "elapsed_s": round(elapsed, 2),
        "db": db_path,
    }

# ── Query helpers ──────────────────────────────────────────────────────────────

def _find_db(db_path: Optional[str] = None) -> str:
    if db_path:
        return os.path.expanduser(db_path)
    cg_dir = os.path.expanduser("~/.codegraph")
    dbs = [f for f in os.listdir(cg_dir) if f.endswith(".db")] if os.path.isdir(cg_dir) else []
    if not dbs:
        raise FileNotFoundError("No codegraph databases found. Run `codegraph index <project>` first.")
    dbs.sort(key=lambda f: os.path.getmtime(os.path.join(cg_dir, f)), reverse=True)
    return os.path.join(cg_dir, dbs[0])


def _open(db_path: Optional[str] = None) -> sqlite3.Connection:
    return connect(_find_db(db_path))


def _fmt_caller(src_id: str) -> str:
    parts = src_id.rsplit("::", 1)
    if len(parts) > 1 and parts[1] != "file":
        return f"{parts[1]} in {parts[0]}"
    return f"(module level) in {parts[0] if len(parts) > 1 else src_id}"


def _read_source(db_conn: sqlite3.Connection, sym_id: str, project_root: str = None) -> str:
    """Read source lines for a symbol from the file."""
    cur = db_conn.cursor()
    cur.execute("SELECT file, line_start, line_end FROM symbols WHERE id=?", (sym_id,))
    row = cur.fetchone()
    if not row:
        return ""
    file_path, ls, le = row
    # Resolve file path relative to project root
    if project_root and not os.path.isabs(file_path):
        full_path = os.path.join(project_root, file_path)
    else:
        full_path = file_path
    try:
        with open(full_path, "r") as f:
            lines = f.readlines()
        return "".join(lines[ls-1:le])
    except (FileNotFoundError, IndexError) as e:
        return ""

# ── Query functions ────────────────────────────────────────────────────────────

def query_search(conn: sqlite3.Connection, query: str, as_json: bool = False) -> str:
    cur = conn.cursor()
    # Use FTS5 when the index is populated; fall back to LIKE for short/odd queries
    results = []
    try:
        cur.execute("""
            SELECT s.kind, s.name, s.file, s.line_start, s.line_end
            FROM symbols_fts f
            JOIN symbols s ON s.rowid = f.rowid
            WHERE f.name MATCH ? AND s.kind != 'file'
            ORDER BY s.kind, s.name LIMIT 30
        """, (query,))
        results = cur.fetchall()
    except sqlite3.OperationalError:
        results = []
    if not results:
        cur.execute("""
            SELECT kind, name, file, line_start, line_end FROM symbols
            WHERE name LIKE ? AND kind != 'file'
            ORDER BY kind, name LIMIT 30
        """, (f"%{query}%",))
        results = cur.fetchall()
    if as_json:
        return json.dumps([{"kind":r[0],"name":r[1],"file":r[2],"line_start":r[3],"line_end":r[4]} for r in results])
    if not results:
        return f"No symbols matching '{query}'."
    lines = [f"Symbols matching '{query}':"]
    for r in results:
        lines.append(f"  {r[0]:8s}  {r[1]:25s}  {r[2]}:{r[3]}")
    return "\n".join(lines)


def query_callers(conn: sqlite3.Connection, symbol: str, as_json: bool = False) -> str:
    cur = conn.cursor()
    cur.execute("SELECT id, file, line_start FROM symbols WHERE name=? AND kind != 'file'", (symbol,))
    matches = cur.fetchall()
    if not matches:
        return json.dumps({"error": f"No symbol '{symbol}' found."}) if as_json else f"No symbol '{symbol}' found."
    out: dict[str, Any] = {"symbol": symbol, "callers": []}
    text_lines = []
    for sym in matches:
        sym_id, file, ls = sym
        cur.execute("""
            SELECT e.from_id FROM edges e
            WHERE e.to_id = ? AND e.kind = 'calls'
        """, (sym_id,))
        callers = [_fmt_caller(r[0]) for r in cur.fetchall()]
        out["callers"].append({"id": sym_id, "file": file, "line_start": ls, "callers": callers})
        text_lines.append(f"{sym_id} ({file}:{ls})")
        if callers:
            text_lines.append("  Called by:")
            for c in callers:
                text_lines.append(f"    - {c}")
        else:
            text_lines.append("  No callers found.")
        text_lines.append("")
    if as_json:
        return json.dumps(out, indent=2)
    return "\n".join(text_lines).strip()


def query_blast(conn: sqlite3.Connection, target: str, hops: int = 2, as_json: bool = False) -> str:
    cur = conn.cursor()
    cur.execute("SELECT id FROM symbols WHERE name=? LIMIT 1", (target,))
    row = cur.fetchone()
    target_id = row[0] if row else f"{target}::file"

    out: dict[str, Any] = {"target": target_id, "hops": {}}
    text_lines = [f"Blast radius for: {target_id}"]
    current_ids = {target_id}
    for hop in range(1, hops + 1):
        placeholders = ",".join(["?"] * len(current_ids))
        cur.execute(f"""
            SELECT DISTINCT e.from_id FROM edges e
            WHERE e.to_id IN ({placeholders}) AND e.kind = 'calls'
        """, list(current_ids))
        callers = [r[0] for r in cur.fetchall()]
        out["hops"][str(hop)] = [c.rsplit("::",1)[-1] if "::" in c else c for c in callers]
        text_lines.append(f"  {hop}-hop ({len(callers)}):")
        for cid in callers:
            text_lines.append(f"    - {_fmt_caller(cid)}")
        if not callers:
            text_lines.append(f"  {hop}-hop: (none)")
            break
        current_ids = set(callers)
    if as_json:
        return json.dumps(out, indent=2)
    return "\n".join(text_lines)


def query_show(conn: sqlite3.Connection, symbol: str, as_json: bool = False) -> str:
    cur = conn.cursor()
    cur.execute("SELECT id, name, kind, file, line_start, line_end FROM symbols WHERE name=? AND kind != 'file' LIMIT 1", (symbol,))
    row = cur.fetchone()
    if not row:
        return json.dumps({"error": f"No symbol '{symbol}' found."}) if as_json else f"No symbol '{symbol}' found."
    sym_id, name, kind, file, ls, le = row

    # Callers
    cur.execute("SELECT e.from_id FROM edges e WHERE e.to_id=? AND e.kind='calls'", (sym_id,))
    callers = [_fmt_caller(r[0]) for r in cur.fetchall()]

    # Callees
    cur.execute("SELECT e.to_id FROM edges e WHERE e.from_id=? AND e.kind='calls'", (sym_id,))
    callees = [_fmt_caller(r[0]) for r in cur.fetchall()]

    # Inheritance
    cur.execute("SELECT e.to_id FROM edges e WHERE e.from_id=? AND e.kind='extends'", (sym_id,))
    extends = [r[0].rsplit("::",1)[-1] for r in cur.fetchall()]

    # Get project root from DB files - use the first file's actual location
    cur.execute("SELECT path FROM files LIMIT 1")
    first_file = cur.fetchone()
    project_root = os.getcwd()
    if first_file:
        first_path = first_file[0]
        # Check if the file exists at relative path from cwd
        if os.path.exists(first_path):
            project_root = os.getcwd()
        else:
            # Search common locations for the file
            for base in [os.getcwd(), os.path.expanduser("~")]:
                test_path = os.path.join(base, first_path)
                if os.path.exists(test_path):
                    project_root = base
                    break
            # If still not found, try to match by first directory component
            if project_root == os.getcwd() and first_path:
                first_part = first_path.split('/')[0]
                for base in [os.getcwd(), os.path.expanduser("~")]:
                    test_base = os.path.join(base, first_part)
                    if os.path.isdir(test_base):
                        project_root = base
                        break
    
    source = _read_source(conn, sym_id, project_root)

    out = {
        "symbol": sym_id,
        "kind": kind,
        "file": file,
        "lines": [ls, le],
        "extends": extends,
        "callers": callers,
        "callees": callees,
        "source": source,
    }
    if as_json:
        return json.dumps(out, indent=2)
    lines = [f"=== {name} ({file}:{ls}-{le}) ==="]
    if extends:
        lines.append(f"Extends: {', '.join(extends)}")
    if callers:
        lines.append(f"Called by ({len(callers)}):")
        for c in callers[:10]:
            lines.append(f"  - {c}")
        if len(callers) > 10:
            lines.append(f"  ... and {len(callers)-10} more")
    if callees:
        lines.append(f"Calls ({len(callees)}):")
        for c in callees[:10]:
            lines.append(f"  - {c}")
        if len(callees) > 10:
            lines.append(f"  ... and {len(callees)-10} more")
    if source:
        lines.append("\n--- Source ---")
        lines.append(source.strip())
    return "\n".join(lines)


def query_stats(conn: sqlite3.Connection, as_json: bool = False) -> str:
    cur = conn.cursor()
    n_files = cur.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    n_syms  = cur.execute("SELECT COUNT(*) FROM symbols WHERE kind != 'file'").fetchone()[0]
    n_edges = cur.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    edge_kinds = dict(cur.execute("SELECT kind, COUNT(*) FROM edges GROUP BY kind").fetchall())
    out = {"files": n_files, "symbols": n_syms, "edges": n_edges, "edge_kinds": edge_kinds}
    if as_json:
        return json.dumps(out, indent=2)
    return f"Files: {n_files}  Symbols: {n_syms}  Edges: {n_edges}  Kinds: {edge_kinds}"

# ── CLI ────────────────────────────────────────────────────────────────────────

def export_graph(db_path: Optional[str] = None, fmt: str = "json") -> str:
    """Export the symbol/edge graph to JSON or GraphML. Returns the output.

    JSON:  {"files": [...], "symbols": [...], "edges": [...]}
    GraphML: XML with a node per symbol and an edge per call/extends/import.
    """
    db_file = _find_db(db_path)
    conn = connect(db_file)
    cur = conn.cursor()

    files = [{"path": r[0], "language": r[1], "size": r[2], "hash": r[3]}
             for r in cur.execute("SELECT path, language, size, hash FROM files")]
    symbols = [{"id": r[0], "name": r[1], "kind": r[2], "file": r[3],
                "line_start": r[4], "line_end": r[5]}
               for r in cur.execute(
                   "SELECT id, name, kind, file, line_start, line_end FROM symbols")]
    edges = [{"from": r[0], "to": r[1], "kind": r[2]}
             for r in cur.execute("SELECT from_id, to_id, kind FROM edges")]
    conn.close()

    if fmt == "json":
        return json.dumps({"files": files, "symbols": symbols, "edges": edges}, indent=2)

    if fmt == "graphml":
        # Minimal GraphML (no external deps). Nodes = symbols, edges = graph edges.
        lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<graphml xmlns="http://graphml.graphdrawing.org/xmlns">',
            '  <key id="kind" for="node" attr.name="kind" attr.type="string"/>',
            '  <key id="file" for="node" attr.name="file" attr.type="string"/>',
            '  <key id="ekind" for="edge" attr.name="kind" attr.type="string"/>',
            '  <graph id="litecodegraph" edgedefault="directed">',
        ]
        id_index = {s['id']: i for i, s in enumerate(symbols)}
        for i, s in enumerate(symbols):
            lines.append(
                f'    <node id="n{i}">'
                f'<data key="kind">{_xml_escape(s["kind"])}</data>'
                f'<data key="file">{_xml_escape(s["file"])}</data></node>'
            )
        id_index = {s["id"]: i for i, s in enumerate(symbols)}
        for e in edges:
            src = id_index.get(e["from"])
            dst = id_index.get(e["to"])
            if src is None or dst is None:
                continue
            lines.append(
                f'    <edge source="n{src}" target="n{dst}">'
                f'<data key="ekind">{_xml_escape(e["kind"])}</data></edge>'
            )
        lines.append('  </graph>')
        lines.append('</graphml>')
        return "\n".join(lines)

    return f"ERROR: unknown format '{fmt}' (use json or graphml)"


def _xml_escape(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def watch_project(project_dir: str, db_path: Optional[str] = None,
                 interval: float = 2.0, once: bool = False,
                 quiet: bool = False) -> int:
    """Polling file watcher: reindex incrementally when files change.

    No external dependencies (no watchdog) — keeps the zero-infra promise.
    Polls the project tree every `interval` seconds and re-runs an
    incremental index when mtimes change. Returns the number of reindexes.
    """
    import time as _time
    project_dir = os.path.abspath(project_dir)
    db_path = default_db_path(project_dir) if db_path is None else os.path.expanduser(db_path)

    supported = {".py", ".js", ".ts", ".tsx", ".go", ".rs"}

    def snapshot() -> dict:
        snap = {}
        for root, dirs, files in os.walk(project_dir):
            dirs[:] = [d for d in dirs if not d.startswith(".")
                      and d not in ("__pycache__", "node_modules", "venv", ".venv")]
            for f in files:
                if Path(f).suffix.lower() in supported:
                    full = os.path.join(root, f)
                    snap[os.path.relpath(full, project_dir)] = os.stat(full).st_mtime
        return snap

    # Initial index + baseline
    index_project(project_dir, db_path, force=False)
    baseline = snapshot()
    if not quiet:
        print(f"Watching {project_dir} → {db_path} (poll {interval}s, Ctrl-C to stop)")

    reindexes = 0
    try:
        while True:
            _time.sleep(interval)
            current = snapshot()
            changed = (
                [p for p, m in current.items() if baseline.get(p) != m]
                + [p for p in baseline if p not in current]
            )
            if changed:
                result = index_project(project_dir, db_path, force=False)
                reindexes += 1
                if not quiet:
                    note = f"reindexed after {len(changed)} file change(s)"
                    if result.get("indexed"):
                        note += f" ({result['indexed']} updated)"
                    print(note)
                baseline = current
            if once:
                break
    except KeyboardInterrupt:
        if not quiet:
            print("\nStopped.")
    return reindexes


def diff_indexes(before_db: Optional[str] = None, after_db: Optional[str] = None,
                 as_json: bool = False) -> str:
    """Compare two index DBs and report what changed in the call graph.

    Returns new/removed symbols, new/removed edges, and a per-file impact
    summary (which files gained or lost call/extends edges).  Use case:
    PR review — "what did this change do to the call graph?"
    """
    before_path = _find_db(before_db)
    after_path = _find_db(after_db)
    bc, ac = connect(before_path), connect(after_path)

    def symbol_ids(conn):
        return {r[0] for r in conn.execute("SELECT id FROM symbols")}

    def edges_set(conn):
        return {(r[0], r[1], r[2]) for r in
                conn.execute("SELECT from_id, to_id, kind FROM edges")}

    b_syms, a_syms = symbol_ids(bc), symbol_ids(ac)
    b_edges, a_edges = edges_set(bc), edges_set(ac)

    new_syms = a_syms - b_syms
    removed_syms = b_syms - a_syms
    new_edges = a_edges - b_edges
    removed_edges = b_edges - a_edges

    # Per-file impact: bucket new/removed edges by the *caller* file (from_id).
    def caller_file(edge):
        src = edge[0]
        return src.rsplit("::", 1)[0] if "::" in src else "(external)"

    per_file: dict[str, dict[str, int]] = {}
    for e in new_edges:
        f = caller_file(e)
        per_file.setdefault(f, {"added": 0, "removed": 0})
        per_file[f]["added"] += 1
    for e in removed_edges:
        f = caller_file(e)
        per_file.setdefault(f, {"added": 0, "removed": 0})
        per_file[f]["removed"] += 1

    result = {
        "before": before_path,
        "after": after_path,
        "symbols": {
            "added": len(new_syms),
            "removed": len(removed_syms),
            "unchanged": len(b_syms & a_syms),
        },
        "edges": {
            "added": len(new_edges),
            "removed": len(removed_edges),
            "unchanged": len(b_edges & a_edges),
        },
        "sample_new_symbols": sorted(new_syms)[:10],
        "sample_removed_symbols": sorted(removed_syms)[:10],
        "per_file_impact": per_file,
    }
    bc.close(); ac.close()
    if as_json:
        return json.dumps(result, indent=2)

    lines = [f"Diff: {before_path}  →  {after_path}", ""]
    s, e = result["symbols"], result["edges"]
    lines.append(f"Symbols: +{s['added']} / -{s['removed']} / {s['unchanged']} unchanged")
    lines.append(f"Edges:   +{e['added']} / -{e['removed']} / {e['unchanged']} unchanged")
    if result["sample_new_symbols"]:
        lines.append(f"\nNew symbols (first {len(result['sample_new_symbols'])}):")
        lines += [f"  + {x}" for x in result["sample_new_symbols"]]
    if result["sample_removed_symbols"]:
        lines.append(f"\nRemoved symbols (first {len(result['sample_removed_symbols'])}):")
        lines += [f"  - {x}" for x in result["sample_removed_symbols"]]
    if per_file:
        lines.append("\nPer-file call-graph impact (top 15 by churn):")
        top = sorted(per_file.items(), key=lambda kv: -(kv[1]["added"] + kv[1]["removed"]))[:15]
        for f, d in top:
            lines.append(f"  {f}: +{d['added']} -{d['removed']}")
    return "\n".join(lines)
