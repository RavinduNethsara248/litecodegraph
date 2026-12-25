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

import ast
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
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

# Symbol-ID scheme version.  1 = file::name (methods merged across
# classes); 2 = file::Container.name.  A populated DB without this
# marker predates qualification and is force-reindexed once on the
# next index/watch run so old and new IDs never mix incrementally.
ID_VERSION = "2"


def _codegraph_dir() -> str:
    return os.path.expanduser("~/.codegraph")


def default_db_path(project_dir: str) -> str:
    """Default DB for a project, bound to its absolute root path.

    The filename carries a hash of the resolved project root
    (`<basename>-<hash>.db`), so two same-named projects in different
    directories get distinct DBs instead of sharing (and pruning) one
    `~/.codegraph/<basename>.db`.  The root is also stored in the DB's
    `meta` table (`project_root`) and verified on lookup.
    """
    root = str(Path(project_dir).resolve())
    digest = hashlib.sha256(root.encode("utf-8")).hexdigest()[:10]
    name = Path(root).name or "root"
    return os.path.join(_codegraph_dir(), f"{name}-{digest}.db")


def _db_meta(db_path: str) -> dict:
    """Read the `meta` table of an existing DB without modifying it.

    Returns {} for a missing/unreadable/non-litecodegraph file, so
    callers can treat it as unbound rather than trusting it.
    """
    try:
        uri = Path(os.path.abspath(db_path)).as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            return dict(conn.execute("SELECT key, value FROM meta").fetchall())
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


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
# re-export resolution pass.
# Shape: {rel_path: {local_name: (source_module_path, original_name)}}
_REEXPORTS: dict[str, dict[str, tuple]] = {}
# Per-file wildcard-import targets, in source order, populated during
# extraction and consulted by resolve_wildcard_edges().  A bare name in
# a `from mod import *` file cannot be resolved from that file alone
# (the exported names live in mod), so extraction emits a
# `__wildcard__::name` placeholder edge and the resolution pass maps
# it to a real symbol or drops it — placeholders are never stored.
# Shape: {rel_path: [target_module_path, ...]}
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


def load_import_map(path: Optional[str],
                    project_dir: Optional[str] = None) -> dict:
    """Load an import_map config.  Auto-detects `.litecodegraph.json` too.

    Auto-detection looks at the project root (`project_dir`), never the
    caller's cwd: indexing /path/to/project from elsewhere must use
    that project's config, not whatever `.litecodegraph.json` happens
    to sit in the current directory.  Without `project_dir` it falls
    back to cwd for backward compatibility with direct callers.

    Accepts either {"import_map": {...}} or a bare {...}.
    """
    if path is None:
        base = project_dir if project_dir is not None else os.getcwd()
        cand = os.path.join(base, ".litecodegraph.json")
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
    # Symbol imports: local name -> (target file, original name), so
    # `from mod import A as B` resolves B/B.run/B().run to mod's A.
    imported_symbols: dict[str, tuple] = {}
    # Module imports: dotted chain -> target file, so `import mod` /
    # `import pkg.mod as m` resolve mod.run/mod.A.run into that file
    # without embedding the module name in the qualified symbol name.
    imported_modules: dict[str, str] = {}
    # qualified class -> [base expressions] ("Base", "mod.Base");
    # subscript bases keep only the head ("Generic[T]" -> "Generic").
    class_parents: dict[str, list[str]] = {}
    # Wildcard-import target files in source order (`from mod import *`).
    wildcard_imports: list[str] = []
    # bare name -> [qualified names defined in this file], e.g.
    # "run" -> ["A.run", "B.run"].  IDs are file::Container.name so
    # same-named methods in different classes stay distinct symbols.
    defined: dict[str, list[str]] = {}

    def collect(node: Any, container: tuple = ()) -> None:
        nonlocal src
        child_container = container
        if node.type in ("function_definition", "class_definition"):
            m = re.search(r"(?:def|class)\s+(\w+)", node_text(src, node))
            if m:
                name = m.group(1)
                qualified = ".".join(container + (name,))
                child_container = container + (name,)
                local_names.add(name)
                defined.setdefault(name, []).append(qualified)
                kind = "function" if node.type == "function_definition" else "class"
                symbols.append((f"{rel_path}::{qualified}", name, kind, rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
                # Track class inheritance from the AST superclass list.
                # Only positional identifier/attribute arguments are
                # bases; a subscript base contributes its head only
                # (Generic[T] -> Generic, never T), and keyword
                # arguments (metaclass=Meta) are not bases at all.
                # Regex-scraping the argument list fabricated
                # `extends metaclass` / `extends Meta` / `extends T`.
                if node.type == "class_definition":
                    for child in node.children:
                        if child.type != "argument_list":
                            continue
                        for arg in child.children:
                            base_node = None
                            if arg.type in ("identifier", "attribute"):
                                base_node = arg
                            elif arg.type == "subscript":
                                value = arg.child_by_field_name("value")
                                if value is not None and value.type in (
                                        "identifier", "attribute"):
                                    base_node = value
                            if base_node is not None:
                                class_parents.setdefault(
                                    qualified, []).append(
                                        node_text(src, base_node))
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
                        imported_symbols[nm] = (target_file, nm)
                        reexports[nm] = (target_file, nm)

                    elif child.type == "aliased_import":
                        orig_n = child.child_by_field_name("name")
                        alias_n = child.child_by_field_name("alias")
                        if orig_n and alias_n:
                            orig = node_text(src, orig_n)
                            alias = node_text(src, alias_n)
                            local_names.add(alias)
                            imported_symbols[alias] = (target_file, orig)
                            reexports[alias] = (target_file, orig)

                    elif child.type == "wildcard_import":
                        wildcard_imports_list.append(target_file)
                        wildcard_imports.append(target_file)
        elif node.type == "import_statement":
            for child in node.children:
                if child.type in ("dotted_name", "identifier"):
                    # import pkg.mod binds pkg; record every chain prefix
                    # so pkg.mod.run() resolves into pkg/mod.py while
                    # pkg.run() resolves into pkg.py (best effort).
                    parts = node_text(src, child).split(".")
                    local_names.add(parts[0])
                    for i in range(1, len(parts) + 1):
                        chain = ".".join(parts[:i])
                        imported_modules[chain] = dotted_to_file(chain)
                elif child.type == "aliased_import":
                    # import pkg.mod as m binds m to pkg/mod.py
                    name_n = child.child_by_field_name("name")
                    alias_n = child.child_by_field_name("alias")
                    if name_n and alias_n:
                        alias = node_text(src, alias_n)
                        local_names.add(alias)
                        imported_modules[alias] = dotted_to_file(
                            node_text(src, name_n))
        for child in node.children:
            collect(child, child_container)

    collect(tree.root_node)

    def resolve_bare(callee: str, container: tuple) -> Optional[str]:
        """Resolve a bare callee name to a qualified ID, or None.

        Imported names keep the existing file::name target.  A locally
        defined name resolves when it is unique in the file, or when one
        candidate lives in the caller's own container.  When several
        same-named symbols exist and the call site cannot determine the
        container, no edge is fabricated (returns None) rather than
        guessing which class was meant.
        """
        if callee in imported_symbols:
            target_file, original = imported_symbols[callee]
            return f"{target_file}::{original}"
        candidates = defined.get(callee, [])
        if len(candidates) == 1:
            return f"{rel_path}::{candidates[0]}"
        if container:
            own = ".".join(container + (callee,))
            if own in candidates:
                return f"{rel_path}::{own}"
        return None

    def resolve_explicit_chain(chain: str, callee: str) -> tuple:
        """Resolve `chain.callee()` where chain names the container.

        Returns (handled, callee_id).  handled=True with callee_id=None
        means the container was explicit but has no such method locally:
        no edge, and no fallback to a unique unrelated definition.
        handled=False means the receiver is unknown and the caller may
        apply the unambiguous-name fallback.
        """
        segments = chain.split(".")
        # Module imports: longest chain prefix wins; the remainder is
        # the qualified container inside that file (mod.A.run ->
        # mod.py::A.run, mod.run -> mod.py::run).
        for i in range(len(segments), 0, -1):
            prefix = ".".join(segments[:i])
            if prefix in imported_modules:
                qualified = ".".join(segments[i:] + [callee])
                return True, f"{imported_modules[prefix]}::{qualified}"
        # Symbol imports: alias maps back to the original name
        # (from mod import A as B; B.run -> mod.py::A.run).
        if segments[0] in imported_symbols:
            target_file, original = imported_symbols[segments[0]]
            qualified = ".".join([original] + segments[1:] + [callee])
            return True, f"{target_file}::{qualified}"
        if f"{chain}.{callee}" in defined.get(callee, []):
            return True, f"{rel_path}::{chain}.{callee}"
        if segments[0] in defined:
            return True, None
        return False, None

    def find_calls(node: Any, container: tuple = (),
                   enclosing: Optional[str] = None,
                   enclosing_class: Optional[str] = None) -> None:
        nonlocal src
        if node.type in ("function_definition", "class_definition"):
            m = re.search(r"(?:def|class)\s+(\w+)", node_text(src, node))
            if m:
                enclosing = ".".join(container + (m.group(1),))
                if node.type == "class_definition":
                    enclosing_class = enclosing
                container = container + (m.group(1),)
        if node.type == "call":
            func_node = node.child_by_field_name("function")
            callee_id = None
            if func_node and func_node.type == "identifier":
                callee = node_text(src, func_node)
                if callee in local_names:
                    # Bare call: prefer a sibling in the caller's container
                    # (container minus the enclosing function itself).
                    callee_id = resolve_bare(callee, container[:-1])
                elif wildcard_imports:
                    # Possibly bound by `from mod import *`: emit a
                    # placeholder for resolve_wildcard_edges(), which
                    # maps it to an exported symbol or drops it.
                    callee_id = f"__wildcard__::{callee}"
            elif func_node and func_node.type == "attribute":
                obj_node = func_node.child_by_field_name("object")
                attr_node = func_node.child_by_field_name("attribute")
                callee = node_text(src, attr_node) if attr_node else None
                obj = node_text(src, obj_node) if obj_node else ""
                if callee and obj in ("self", "cls") and enclosing_class:
                    qualified = f"{enclosing_class}.{callee}"
                    if qualified in defined.get(callee, []):
                        callee_id = f"{rel_path}::{qualified}"
                    # Explicit container without the method (possibly
                    # inherited): no edge rather than guessing an
                    # unrelated unique definition.
                elif callee and obj_node is not None and obj_node.type == "call":
                    # ClassName().method() / mod.A().method() /
                    # B().method(): constructor chain names the container.
                    ctor = obj_node.child_by_field_name("function")
                    if ctor and ctor.type in ("identifier", "attribute"):
                        handled, callee_id = resolve_explicit_chain(
                            node_text(src, ctor), callee)
                        if not handled and wildcard_imports:
                            # Widget().run() with Widget from `import *`.
                            callee_id = (f"__wildcard__::"
                                         f"{node_text(src, ctor)}.{callee}")
                        elif not handled:
                            callee_id = resolve_bare(callee, ())
                    else:
                        callee_id = resolve_bare(callee, ())
                elif callee:
                    # mod.run() / mod.A.run() / B.run() / ClassName.run():
                    # the object chain names module/container explicitly.
                    handled, callee_id = resolve_explicit_chain(obj, callee)
                    if not handled and callee in local_names:
                        # obj.method() with unknown receiver type: resolve
                        # only when unambiguous in this file.
                        callee_id = resolve_bare(callee, ())
                    elif not handled and wildcard_imports and \
                            obj_node is not None and obj_node.type in (
                                "identifier", "attribute"):
                        # Widget.run() with Widget from `import *`; the
                        # placeholder is dropped unless Widget is
                        # actually exported by a wildcard target.
                        callee_id = f"__wildcard__::{obj}.{callee}"
            if callee_id:
                caller_id = f"{rel_path}::{enclosing}" if enclosing else f"{rel_path}::file"
                edges.append((caller_id, callee_id, "calls"))
        for child in node.children:
            find_calls(child, container, enclosing, enclosing_class)

    find_calls(tree.root_node)

    # Class hierarchy edges.  Base expressions come from the AST
    # superclass list (see collect): bare names, attribute chains
    # (mod.Base), and subscript heads (Generic[T] -> Generic).
    _builtin_bases = ("object", "str", "int", "float", "list", "dict",
                      "set", "tuple", "bool", "type", "Exception",
                      "BaseException")
    for child_name, base_exprs in class_parents.items():
        for expr in base_exprs:
            parent_id = None
            if "." in expr:
                chain, _, last = expr.rpartition(".")
                handled, parent_id = resolve_explicit_chain(chain, last)
                if not handled and wildcard_imports:
                    parent_id = f"__wildcard__::{expr}"
                # An explicit chain naming no known module/container
                # (external.Base) is unresolved: no fabricated edge.
            elif expr in imported_symbols:
                target_file, original = imported_symbols[expr]
                parent_id = f"{target_file}::{original}"
            elif len(defined.get(expr, [])) == 1:
                parent_id = f"{rel_path}::{defined[expr][0]}"
            elif expr in _builtin_bases:
                continue
            elif wildcard_imports:
                # Possibly bound by `from mod import *`.
                parent_id = f"__wildcard__::{expr}"
            else:
                parent_id = f"{rel_path}::{expr}"
            if parent_id:
                edges.append((f"{rel_path}::{child_name}", parent_id,
                              "extends"))

    symbols.append((f"{rel_path}::file", "file", "file", rel_path, 1, code.count("\n") + 1))
    return symbols, edges


def extract_js_ts(code: str, rel_path: str, lang: str) -> tuple[list[Symbol], list[Edge]]:
    # Grammar by file extension: .tsx needs the TSX grammar or JSX
    # silently eats symbols; lang alone cannot distinguish .ts/.tsx.
    ext = Path(rel_path).suffix.lower()
    if ext not in (".js", ".ts", ".tsx"):
        ext = ".ts" if lang == "typescript" else ".js"
    parser = get_parser(ext)
    if not parser:
        return [], []
    src = code.encode("utf-8")
    tree = parser.parse(src)
    symbols: list[Symbol] = []
    edges: list[Edge] = []
    local_names: set[str] = set()
    # local name -> (target file, original exported name).  The two
    # differ for `import {original as alias}`: calls through the alias
    # must target the original symbol, not a phantom `file::alias`.
    imported_names: dict[str, tuple[str, str]] = {}
    # Names imported from bare/external specifiers: unresolved, and
    # never turned into fabricated `package.js::Name` edges.
    external_names: set[str] = set()
    # bare name -> [qualified names], e.g. "run" -> ["A.run", "B.run"].
    # IDs are file::Container.name so same-named methods stay distinct.
    defined: dict[str, list[str]] = {}

    def collect(node: Any, container: tuple = ()) -> None:
        nonlocal src
        child_container = container
        if node.type in ("function_declaration", "class_declaration",
                         "abstract_class_declaration"):
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                qualified = ".".join(container + (name,))
                child_container = container + (name,)
                local_names.add(name)
                defined.setdefault(name, []).append(qualified)
                kind = "function" if node.type == "function_declaration" else "class"
                symbols.append((f"{rel_path}::{qualified}", name, kind, rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "method_definition":
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                qualified = ".".join(container + (name,))
                child_container = container + (name,)
                local_names.add(name)
                defined.setdefault(name, []).append(qualified)
                symbols.append((f"{rel_path}::{qualified}", name, "method", rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if name_node and val_node and val_node.type in ("arrow_function", "function_expression", "class"):
                name = node_text(src, name_node)
                qualified = ".".join(container + (name,))
                child_container = container + (name,)
                local_names.add(name)
                defined.setdefault(name, []).append(qualified)
                kind = "class" if val_node.type == "class" else "function"
                symbols.append((f"{rel_path}::{qualified}", name, kind, rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "import_statement":
            src_node = node.child_by_field_name("source")
            if src_node:
                import_src = node_text(src, src_node).strip("\"'")
                file_dir = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
                target_file: Optional[str] = None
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
                    # Bare specifier (react, lodash, @org/pkg): external
                    # unless import_map explicitly remaps the prefix
                    # (e.g. {"@": "src"} for "@/utils").  External names
                    # stay unresolved — no phantom `react.js::React`
                    # edge is fabricated for a third-party module.
                    for prefix, mapped in sorted(
                            _IMPORT_MAP.items(), key=lambda kv: -len(kv[0])):
                        if import_src == prefix:
                            target_file = mapped.rstrip("/")
                            break
                        if import_src.startswith(prefix + "/"):
                            target_file = (mapped.rstrip("/") + "/"
                                           + import_src[len(prefix) + 1:])
                            break
                if target_file is not None and not any(
                        target_file.endswith(e) for e in (".js", ".ts", ".tsx")):
                    # Extensionless relative import: assume the
                    # importing file's extension (a .tsx importing
                    # "./util" most likely means util.tsx/.ts; .js
                    # importers keep the old .js assumption).
                    target_file += ext if ext != ".tsx" else ".ts"

                def record(local: str, original: str) -> None:
                    local_names.add(local)
                    if target_file is None:
                        external_names.add(local)
                    else:
                        imported_names[local] = (target_file, original)

                def find_names(n: Any) -> None:
                    if n.type == "named_imports":
                        for sub in n.children:
                            if sub.type == "import_specifier":
                                idents = [node_text(src, c) for c in sub.children
                                          if c.type == "identifier"]
                                if idents:
                                    # {original} or {original as alias}
                                    record(idents[-1], idents[0])
                    elif n.type == "import_clause":
                        for sub in n.children:
                            find_names(sub)
                        for sub in n.children:
                            if sub.type == "identifier":
                                # Default import: the exported symbol's
                                # own name is unknown, keep the local
                                # name as before.
                                name = node_text(src, sub)
                                record(name, name)
                for child in node.children:
                    find_names(child)
        for child in node.children:
            collect(child, child_container)

    collect(tree.root_node)

    def resolve_bare(callee: str, container: tuple = ()) -> Optional[str]:
        """Bare callee -> qualified ID, or None when ambiguous.

        Imported names keep file::name; a locally defined name resolves
        when unique in the file or present in the caller's container.
        Ambiguous same-named methods with an unknown receiver get no
        fabricated edge.
        """
        if callee in imported_names:
            target_file, original = imported_names[callee]
            return f"{target_file}::{original}"
        if callee in external_names:
            return None
        candidates = defined.get(callee, [])
        if len(candidates) == 1:
            return f"{rel_path}::{candidates[0]}"
        if container:
            own = ".".join(container + (callee,))
            if own in candidates:
                return f"{rel_path}::{own}"
        return None

    def find_calls(node: Any, container: tuple = (),
                   enclosing: Optional[str] = None,
                   enclosing_class: Optional[str] = None) -> None:
        nonlocal src
        if node.type in ("function_declaration", "method_definition",
                         "class_declaration", "abstract_class_declaration"):
            name_node = node.child_by_field_name("name")
            if name_node:
                enclosing = ".".join(container + (node_text(src, name_node),))
                if node.type in ("class_declaration", "abstract_class_declaration"):
                    enclosing_class = enclosing
                container = container + (node_text(src, name_node),)
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if name_node and val_node and val_node.type in ("arrow_function", "function_expression", "class"):
                enclosing = ".".join(container + (node_text(src, name_node),))
                if val_node.type == "class":
                    enclosing_class = enclosing
                container = container + (node_text(src, name_node),)
        if node.type == "call_expression":
            func_node = node.child_by_field_name("function")
            callee_id = None
            if func_node and func_node.type == "identifier":
                callee = node_text(src, func_node)
                if callee in local_names:
                    callee_id = resolve_bare(callee, container[:-1])
            elif func_node and func_node.type in ("member_expression", "member_expression_chain"):
                obj_node = func_node.child_by_field_name("object")
                prop_node = func_node.child_by_field_name("property")
                callee = node_text(src, prop_node) if prop_node else None
                obj = node_text(src, obj_node) if obj_node else ""
                if callee and obj == "this" and enclosing_class:
                    qualified = f"{enclosing_class}.{callee}"
                    if qualified in defined.get(callee, []):
                        callee_id = f"{rel_path}::{qualified}"
                    # Explicit container without the method: no fallback
                    # to a unique unrelated definition.
                elif callee and obj_node is not None and obj_node.type == "new_expression":
                    # new ClassName().method(): constructor names container.
                    ctor = obj_node.child_by_field_name("constructor")
                    ctor_name = node_text(src, ctor) if ctor else ""
                    if f"{ctor_name}.{callee}" in defined.get(callee, []):
                        callee_id = f"{rel_path}::{ctor_name}.{callee}"
                    elif ctor_name in imported_names:
                        target_file, original = imported_names[ctor_name]
                        callee_id = f"{target_file}::{original}.{callee}"
                    elif ctor_name in external_names:
                        pass  # external constructor: unresolved, no edge
                    elif ctor_name.split(".")[0] in defined:
                        pass  # explicit local container lacks the method
                    else:
                        callee_id = resolve_bare(callee)
                elif callee and f"{obj}.{callee}" in defined.get(callee, []):
                    # ClassName.method() names the container explicitly.
                    callee_id = f"{rel_path}::{obj}.{callee}"
                elif callee and obj in imported_names:
                    target_file, original = imported_names[obj]
                    callee_id = f"{target_file}::{original}.{callee}"
                elif callee and obj in external_names:
                    pass  # external object (e.g. React.createElement)
                elif callee and obj.split(".")[0] in defined:
                    pass  # explicit local container lacks the method
                elif callee and callee in local_names:
                    # Unknown receiver: only an unambiguous method resolves.
                    callee_id = resolve_bare(callee)
            if callee_id:
                caller_id = f"{rel_path}::{enclosing}" if enclosing else f"{rel_path}::file"
                edges.append((caller_id, callee_id, "calls"))
        for child in node.children:
            find_calls(child, container, enclosing, enclosing_class)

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
                        # Placeholder target `import/path::Fn`: the
                        # index-level Go package index rewrites it to
                        # the real symbol ID, or drops the edge when
                        # the package is external/unresolved.  The
                        # placeholder itself is never stored.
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
                            elif not owners:
                                edges.append((caller_id, f"{rel_path}::{fn}", "calls"))
                            # Several receiver types define fn and the call
                            # site's receiver type is unknown: no fabricated
                            # edge to a guessed owner.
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
    # local name -> (target file, original name), so
    # `use helper::cube as cb` resolves cb() to helper.rs::cube.
    imported_names: dict[str, tuple[str, str]] = {}
    # Module imports: local name -> target file, so `use helper;`
    # resolves helper::square() into helper.rs.
    imported_modules: dict[str, str] = {}
    # bare name -> [qualified names], e.g. "run" -> ["A::run", "B::run"].
    defined: dict[str, list[str]] = {}

    def module_file(segments: list) -> Optional[str]:
        """Module path segments -> project-relative .rs file, or None.

        `crate::helper` / plain `helper` resolve from the crate root
        (the `src/` directory when the path has one, else this file's
        directory); `self::` from this file's directory, `super::`
        from its parent.  std/core/alloc are external: None, so their
        imports produce no fabricated edge.  The file convention is
        `<path>.rs`; a `mod.rs` layout is not resolved (README).
        """
        if not segments or segments[0] in ("std", "core", "alloc"):
            return None
        rel_dir = posixpath.dirname(rel_path.replace("\\", "/"))
        dir_parts = [p for p in rel_dir.split("/") if p and p != "."]
        if segments[0] == "crate":
            base = (dir_parts[:dir_parts.index("src") + 1]
                    if "src" in dir_parts else dir_parts)
            rest = segments[1:]
        elif segments[0] == "self":
            if len(segments) == 1:
                return rel_path.replace("\\", "/")
            base, rest = dir_parts, segments[1:]
        elif segments[0] == "super":
            ups = 0
            while ups < len(segments) and segments[ups] == "super":
                ups += 1
            base, rest = dir_parts[:-ups], segments[ups:]
            if rest and rest[0] == "self":
                rest = rest[1:]
        else:
            base = (dir_parts[:dir_parts.index("src") + 1]
                    if "src" in dir_parts else dir_parts)
            rest = segments
        if not rest:
            return None
        return posixpath.join(*(base + rest)) + ".rs"

    def flatten_scoped(node: Any) -> list:
        """crate::helper::square -> ['crate', 'helper', 'square']."""
        if node.type in ("identifier", "crate", "self", "super"):
            return [node_text(src, node)]
        if node.type == "scoped_identifier":
            path = node.child_by_field_name("path")
            name = node.child_by_field_name("name")
            segs = flatten_scoped(path) if path is not None else []
            if name is not None:
                segs.append(node_text(src, name))
            return segs
        return []

    def record_leaf(full: list, local: str) -> None:
        """Record one imported leaf: `use a::b::c [as local]`.

        The leaf may be a symbol in a::b.rs or itself a module
        (a/b/c.rs) — one file cannot tell, so both interpretations
        are recorded and the call site decides: c() uses the symbol,
        c::f() uses the module.  External paths record nothing.
        """
        recorded = False
        if len(full) >= 2:
            target = module_file(full[:-1])
            if target:
                imported_names[local] = (target, full[-1])
                recorded = True
        mod_target = module_file(full)
        if mod_target:
            imported_modules[local] = mod_target
            recorded = True
        if recorded:
            local_names.add(local)

    def record_use(node: Any, prefix: list) -> None:
        """Walk a use tree: nested lists, aliases, self, wildcards.

        `use crate::helper::{square, cube as cb}` records square and
        cb (original cube) against helper.rs.  A wildcard
        (`use helper::*`) binds names this file cannot enumerate, so
        it is explicitly unresolved: nothing is recorded and calls
        through it get no fabricated edge.
        """
        if node.type == "identifier":
            name = node_text(src, node)
            if prefix:
                record_leaf(prefix + [name], name)
            else:
                record_leaf([name], name)  # use helper; -> module
        elif node.type == "self":
            # use helper::sub::{self};  ->  module import of sub
            if prefix and prefix[-1] not in ("crate", "self", "super"):
                target = module_file(prefix)
                if target:
                    imported_modules[prefix[-1]] = target
                    local_names.add(prefix[-1])
        elif node.type == "scoped_identifier":
            full = prefix + flatten_scoped(node)
            if full:
                record_leaf(full, full[-1])
        elif node.type == "use_as_clause":
            path = node.child_by_field_name("path")
            alias = node.child_by_field_name("alias")
            if path is None or alias is None:
                return
            local = node_text(src, alias)
            if path.type == "self":
                target = module_file(prefix)
                if target:
                    imported_modules[local] = target
                    local_names.add(local)
            else:
                record_leaf(prefix + flatten_scoped(path), local)
        elif node.type == "scoped_use_list":
            path = node.child_by_field_name("path")
            segs = prefix + (flatten_scoped(path)
                             if path is not None else [])
            for child in node.children:
                if child.type == "use_list":
                    record_use(child, segs)
        elif node.type == "use_list":
            for child in node.children:
                if child.type not in ("{", "}", ","):
                    record_use(child, prefix)
        elif node.type == "use_wildcard":
            pass  # explicitly unresolved (see docstring)

    def collect(node: Any, container: Optional[str] = None) -> None:
        nonlocal src
        child_container = container
        if node.type == "function_item":
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                # Methods are qualified once, as Type::method; the generic
                # recursion below must not also add an unqualified copy.
                qualified = f"{container}::{name}" if container else name
                child_container = qualified
                local_names.add(name)
                defined.setdefault(name, []).append(qualified)
                kind = "method" if container else "function"
                symbols.append((f"{rel_path}::{qualified}", name, kind, rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "impl_item":
            # impl Trait for Type { ... }
            type_node = node.child_by_field_name("type")
            trait_node = node.child_by_field_name("trait")
            if type_node:
                type_name = node_text(src, type_node).split("<")[0].strip()
                # Strip module paths: impl foo::Bar -> Bar
                type_name = type_name.rsplit("::", 1)[-1]
                child_container = type_name
                if trait_node:
                    trait_name = node_text(src, trait_node).split("<")[0].strip()
                    trait_name = trait_name.rsplit("::", 1)[-1]
                    # Edge: type implements trait
                    edges.append((f"{rel_path}::{type_name}", f"{rel_path}::{trait_name}", "implements"))
        elif node.type in ("trait_item", "enum_item", "type_item", "struct_item"):
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                local_names.add(name)
                defined.setdefault(name, []).append(name)
                if node.type == "trait_item":
                    child_container = name
                kind = node.type.replace("_item", "")
                symbols.append((f"{rel_path}::{name}", name, kind, rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "macro_definition":
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                local_names.add(name)
                defined.setdefault(name, []).append(name)
                symbols.append((f"{rel_path}::{name}", name, "macro", rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "use_declaration":
            # Simple, aliased, and nested use trees alike go through
            # record_use; macro invocations are handled in find_calls
            # (collect has no enclosing caller to edge from).
            for c in node.children:
                if c.type not in ("use", "visibility_modifier", ";"):
                    record_use(c, [])
        for child in node.children:
            collect(child, child_container)

    collect(tree.root_node)

    def resolve_bare(callee: str) -> Optional[str]:
        """Bare callee -> qualified ID, or None when ambiguous (several
        impl blocks define it and the receiver type is unknown)."""
        if callee in imported_names:
            target_file, original = imported_names[callee]
            return f"{target_file}::{original}"
        candidates = defined.get(callee, [])
        if len(candidates) == 1:
            return f"{rel_path}::{candidates[0]}"
        return None

    def resolve_scoped(segments: list, callee: str,
                       self_container: Optional[str]) -> Optional[str]:
        """path::callee -> qualified ID, or None when unresolved.

        Self::/Type:: resolve against local definitions; an imported
        module root (use helper; helper::square()) and explicit
        crate::/self::/super:: module paths resolve into that
        module's file.  Anything else (an external crate path, a
        std:: path) is unresolved rather than a fabricated edge,
        unless the callee itself was imported by name.
        """
        path = "::".join(segments)
        if path == "Self" and self_container:
            qualified = f"{self_container}::{callee}"
            if qualified in defined.get(callee, []):
                return f"{rel_path}::{qualified}"
            return None
        if f"{path}::{callee}" in defined.get(callee, []):
            return f"{rel_path}::{path}::{callee}"
        if segments and segments[0] in defined:
            return None  # explicit local container lacks the method
        if segments and segments[0] in imported_modules:
            rest = segments[1:] + [callee]
            return f"{imported_modules[segments[0]]}::{'::'.join(rest)}"
        if segments and segments[0] in ("crate", "self", "super"):
            target = module_file(segments)
            if target:
                return f"{target}::{callee}"
            return None
        if callee in local_names:
            return resolve_bare(callee)
        return None

    def find_calls(node: Any, enclosing: Optional[str] = None,
                   container: Optional[str] = None,
                   self_container: Optional[str] = None) -> None:
        nonlocal src
        if node.type == "impl_item":
            type_node = node.child_by_field_name("type")
            if type_node:
                container = node_text(src, type_node).split("<")[0].strip()
                container = container.rsplit("::", 1)[-1]
                self_container = container
        elif node.type == "trait_item":
            name_node = node.child_by_field_name("name")
            if name_node:
                container = node_text(src, name_node)
                self_container = container
        elif node.type == "function_item":
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                enclosing = f"{container}::{name}" if container else name
                container = enclosing
        if node.type == "call_expression":
            func_node = node.child_by_field_name("function")
            callee_id = None
            if func_node and func_node.type == "identifier":
                callee = node_text(src, func_node)
                if callee in local_names:
                    callee_id = resolve_bare(callee)
            elif func_node and func_node.type == "field_expression":
                # obj.method() / self.method()
                p_node = func_node.child_by_field_name("field")
                callee = node_text(src, p_node) if p_node else None
                obj_node = func_node.child_by_field_name("value")
                obj = node_text(src, obj_node) if obj_node else ""
                if callee and obj == "self" and self_container:
                    qualified = f"{self_container}::{callee}"
                    if qualified in defined.get(callee, []):
                        callee_id = f"{rel_path}::{qualified}"
                    # Explicit container without the method: no fallback
                    # to a unique unrelated definition.
                elif callee and callee in local_names:
                    callee_id = resolve_bare(callee)
            elif func_node and func_node.type == "scoped_identifier":
                # mod::func() or Type::method() or Self::method()
                p_node = func_node.child_by_field_name("name")
                path_node = func_node.child_by_field_name("path")
                callee = node_text(src, p_node) if p_node else None
                if callee and path_node is not None:
                    callee_id = resolve_scoped(
                        flatten_scoped(path_node), callee, self_container)
            if callee_id:
                caller_id = f"{rel_path}::{enclosing}" if enclosing else f"{rel_path}::file"
                if callee_id != caller_id:
                    edges.append((caller_id, callee_id, "calls"))
        elif node.type == "macro_invocation":
            # name!(...) / path::name!(...): edge to the macro only
            # when it is defined locally or imported by name/module.
            # External macros (println!, format!) are explicitly
            # unresolved — no phantom edge to a guessed file.
            name_node = node.child_by_field_name("macro")
            callee_id = None
            if name_node is not None and name_node.type == "identifier":
                macro_name = node_text(src, name_node)
                if macro_name in local_names:
                    callee_id = resolve_bare(macro_name)
            elif name_node is not None and \
                    name_node.type == "scoped_identifier":
                p_node = name_node.child_by_field_name("name")
                path_node = name_node.child_by_field_name("path")
                callee = node_text(src, p_node) if p_node else None
                if callee and path_node is not None:
                    callee_id = resolve_scoped(
                        flatten_scoped(path_node), callee, self_container)
            if callee_id:
                caller_id = f"{rel_path}::{enclosing}" if enclosing else f"{rel_path}::file"
                if callee_id != caller_id:
                    edges.append((caller_id, callee_id, "calls"))
        for child in node.children:
            find_calls(child, enclosing, container, self_container)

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

    If an edge points at `file::Qualified.name` that is not a defined
    symbol but `file` re-exports the first segment `Qualified` (imported
    from another module, possibly under an alias), redirect the edge to
    the re-export source, preserving the remainder:
    exports.py::Widget.run -> core.py::Widget.run.  Returns the number
    of edges redirected.  Single hop only, and only applied when the
    redirected target exists — otherwise the edge is left untouched.
    """
    redirected = 0
    for i, edge in enumerate(edges):
        frm, to, kind = edge
        if kind not in ("calls", "extends"):
            continue
        if "::" not in to or to in symbols_set:
            continue
        to_file, _, qualified = to.partition("::")
        m = re.match(r"([^.:]+)(.*)", qualified, re.DOTALL)
        if not m:
            continue
        first, remainder = m.group(1), m.group(2)
        entry = _REEXPORTS.get(to_file, {}).get(first)
        if not entry:
            continue
        src_file, original = entry
        new_target = f"{src_file}::{original}{remainder}"
        if new_target in symbols_set:
            edges[i] = (frm, new_target, kind)
            redirected += 1
    return redirected


def _literal_str_list(node: Any) -> Optional[list]:
    """['a', 'b'] / ('a',) / ['a'] + ['b'] -> ['a', 'b'], else None."""
    if isinstance(node, (ast.List, ast.Tuple)):
        names = []
        for elt in node.elts:
            if not (isinstance(elt, ast.Constant)
                    and isinstance(elt.value, str)):
                return None
            names.append(elt.value)
        return names
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _literal_str_list(node.left)
        right = _literal_str_list(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _python_wildcard_exports(project_dir: str, target_file: str,
                             symbols_set: set) -> tuple:
    """What `from <target> import *` binds, read from the target file.

    Returns (exports, reexports, actual_file): exports is the set of
    names the wildcard binds, or None when that cannot be determined
    statically (target file missing/external, unparseable, or a
    non-literal `__all__`) — callers treat None as explicitly
    unresolved rather than guessing.  With a literal `__all__` it is
    exactly that list; without one it is the public (non-underscore)
    top-level names, defined or re-exported.  reexports maps a bound
    name to (source_file, original_name) for names the target itself
    imported; original_name is None for a bound submodule.
    Reading the file (not just newly parsed symbols) keeps this
    correct on incremental runs where the target is unchanged.
    """
    actual = target_file
    full = os.path.join(project_dir, actual.replace("/", os.sep))
    if not os.path.isfile(full) and actual.endswith(".py"):
        # `from pkg import *` maps to pkg.py, but a package's exports
        # live in pkg/__init__.py when that is what exists.
        pkg_init = actual[:-3] + "/__init__.py"
        pkg_full = os.path.join(project_dir,
                                pkg_init.replace("/", os.sep))
        if os.path.isfile(pkg_full):
            actual, full = pkg_init, pkg_full
    try:
        with open(full, errors="replace") as f:
            tree = ast.parse(f.read())
    except (OSError, SyntaxError, ValueError):
        return None, {}, actual

    all_names: Optional[set] = None
    dynamic_all = False
    reexports: dict[str, tuple] = {}
    for stmt in tree.body:
        targets: list = []
        value = None
        aug = False
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        elif isinstance(stmt, ast.AugAssign) and \
                isinstance(stmt.op, ast.Add):
            targets, value, aug = [stmt.target], stmt.value, True
        if any(isinstance(t, ast.Name) and t.id == "__all__"
               for t in targets):
            literal = _literal_str_list(value)
            if literal is None or (aug and all_names is None):
                dynamic_all = True
            elif aug:
                all_names.update(literal)
            else:
                all_names = set(literal)
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.level:
                src_file = _resolve_relative_module(
                    actual, stmt.level, stmt.module)
            elif stmt.module:
                src_file = dotted_to_file(stmt.module)
            else:
                continue
            for alias in stmt.names:
                if alias.name == "*":
                    continue  # chained wildcard: not followed
                reexports[alias.asname or alias.name] = (
                    src_file, alias.name)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.asname:
                    reexports[alias.asname] = (
                        dotted_to_file(alias.name), None)
                else:
                    first = alias.name.split(".")[0]
                    reexports[first] = (dotted_to_file(first), None)

    if dynamic_all:
        return None, reexports, actual
    if all_names is not None:
        return all_names, reexports, actual
    exports = {name for name in reexports if not name.startswith("_")}
    prefix = actual + "::"
    for sym_id in symbols_set:
        if sym_id.startswith(prefix):
            qualified = sym_id[len(prefix):]
            if "." not in qualified and qualified != "file" \
                    and not qualified.startswith("_"):
                exports.add(qualified)
    return exports, reexports, actual


def resolve_wildcard_edges(edges: list, symbols_set: set,
                           project_dir: str) -> tuple[list, int]:
    """Resolve `__wildcard__::name` placeholder edges to real symbols.

    extract_python emits a placeholder when a bare/attribute call or
    class base in a `from mod import *` file names something not
    defined or explicitly imported there.  The last wildcard target
    that exports the name wins (later imports shadow earlier ones,
    as in Python); a target whose exports cannot be determined
    statically, or that exports the name without a matching symbol
    (a constant, a chained wildcard), makes the edge explicitly
    unresolved.  Unresolved placeholders are dropped, never stored.
    Returns (kept_edges, resolved_count).
    """
    cache: dict[str, tuple] = {}
    kept: list = []
    resolved = 0
    for frm, to, kind in edges:
        if not to.startswith("__wildcard__::"):
            kept.append((frm, to, kind))
            continue
        qualified = to[len("__wildcard__::"):]
        first, sep, rest = qualified.partition(".")
        remainder = "." + rest if sep else ""
        caller_file = frm.partition("::")[0]
        resolved_id = None
        for target in reversed(_WILDCARD_IMPORTS.get(caller_file, [])):
            if target not in cache:
                cache[target] = _python_wildcard_exports(
                    project_dir, target, symbols_set)
            exports, reexports, actual = cache[target]
            if exports is None:
                break  # undeterminable: unresolved, no guessing
            if first not in exports:
                continue
            candidate = f"{actual}::{first}{remainder}"
            if candidate in symbols_set:
                resolved_id = candidate
            elif first in reexports:
                src_file, original = reexports[first]
                if original is not None:
                    cand = f"{src_file}::{original}{remainder}"
                    if cand in symbols_set:
                        resolved_id = cand
                    elif src_file.endswith(".py"):
                        pkg_cand = (src_file[:-3] + "/__init__.py::"
                                    + original + remainder)
                        if pkg_cand in symbols_set:
                            resolved_id = pkg_cand
                elif remainder:
                    # Bound submodule: sub.func() -> sub.py::func.
                    cand = f"{src_file}::{remainder[1:]}"
                    if cand in symbols_set:
                        resolved_id = cand
            break  # the exporting target shadows earlier wildcards
        if resolved_id is not None:
            kept.append((frm, resolved_id, kind))
            resolved += 1
    return kept, resolved


def resolve_go_edges(edges: list, symbols_set: set,
                     project_dir: str) -> tuple[list, int]:
    """Resolve Go cross-package placeholder edges to real symbol IDs.

    extract_go emits `import/path::Fn` because one file cannot know
    which file defines Fn.  Here the package index maps
    (package directory, name) -> symbol IDs from every indexed Go
    file.  With a go.mod, an import under the module path maps to
    that directory exactly and anything else is external.  Without
    one, the longest directory suffix of the import path is used.
    External, ambiguous, or missing targets drop the edge entirely:
    unresolved is honest, a phantom `demo/utils::Compute` ID that no
    symbol has is not.  Returns (kept_edges, resolved_count).
    """
    module = None
    try:
        with open(os.path.join(project_dir, "go.mod"),
                  errors="replace") as f:
            for line in f:
                m = re.match(r"module\s+(\S+)", line.strip())
                if m:
                    module = m.group(1)
                    break
    except OSError:
        pass
    # (dir, top-level name) -> [symbol IDs]; methods (Type::name)
    # are not cross-package call targets.
    package_index: dict[tuple[str, str], list[str]] = {}
    for sym_id in symbols_set:
        file, sep, qualified = sym_id.partition("::")
        if not sep or not file.endswith(".go") or "::" in qualified:
            continue
        pkg_dir = posixpath.dirname(file.replace("\\", "/")) or "."
        package_index.setdefault((pkg_dir, qualified), []).append(sym_id)
    kept: list = []
    resolved = 0
    for frm, to, kind in edges:
        to_file, sep, fn = to.partition("::")
        if kind != "calls" or not sep or to_file.endswith(".go") \
                or "::" in fn or not frm.partition("::")[0].endswith(".go"):
            kept.append((frm, to, kind))
            continue
        import_path = to_file
        pkg_dir: Optional[str] = None
        if module is not None:
            if import_path == module:
                pkg_dir = "."
            elif import_path.startswith(module + "/"):
                pkg_dir = import_path[len(module) + 1:]
            # else: external (stdlib/third-party) -> drop below
        else:
            dirs = {d for d, _ in package_index}
            matches = [d for d in dirs
                       if d != "." and (import_path == d
                                        or import_path.endswith("/" + d))]
            if matches:
                longest = max(len(d) for d in matches)
                best = [d for d in matches if len(d) == longest]
                if len(best) == 1:
                    pkg_dir = best[0]
        candidates = package_index.get((pkg_dir, fn), []) if pkg_dir else []
        if len(candidates) == 1:
            kept.append((frm, candidates[0], kind))
            resolved += 1
        # else unresolved/external/ambiguous: no fabricated edge
    return kept, resolved


def index_project(project_dir: str, db_path: Optional[str] = None, force: bool = False, import_map: Optional[dict] = None) -> dict[str, Any]:
    # Validate before opening (let alone pruning) any DB: a typo'd
    # project path walks zero files, and without this check the
    # prune pass would delete every row of an existing index and
    # rebind its meta to the nonexistent root, silently.
    if not os.path.exists(os.path.expanduser(project_dir)):
        raise FileNotFoundError(
            f"Project directory does not exist: {project_dir}. "
            "Refusing to index (an existing index is left untouched).")
    if not os.path.isdir(os.path.expanduser(project_dir)):
        raise NotADirectoryError(
            f"Project path is not a directory: {project_dir}. "
            "Refusing to index (an existing index is left untouched).")
    # Resolve (not just abspath) so the stored root, the default-DB
    # hash, and _find_db's ancestry check all agree even when the
    # project is reached through a symlinked path.
    project_dir = str(Path(project_dir).expanduser().resolve())
    db_path = default_db_path(project_dir) if db_path is None else os.path.expanduser(db_path)
    conn = connect(db_path)
    cur = conn.cursor()

    if not force:
        # ID-version guard: a populated DB without the current
        # id_version marker holds pre-qualification IDs (file::name).
        # Force one full reindex so incremental/watch runs never mix
        # old and new ID schemes.
        row = cur.execute(
            "SELECT value FROM meta WHERE key = 'id_version'").fetchone()
        has_symbols = cur.execute(
            "SELECT COUNT(*) FROM symbols").fetchone()[0] > 0
        if has_symbols and (row is None or row[0] != ID_VERSION):
            force = True
        # Project-root guard: a populated DB bound to a different
        # project root must never be incrementally merged into (the
        # other project's files would be pruned as "deleted" and its
        # symbols mixed with this project's).  Rebind with one full
        # reindex instead.  This also covers an explicit --db reused
        # for a different project.
        root_row = cur.execute(
            "SELECT value FROM meta WHERE key = 'project_root'").fetchone()
        if has_symbols and root_row is not None and root_row[0] != project_dir:
            force = True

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

    global _REEXPORTS, _WILDCARD_IMPORTS, _IMPORT_MAP
    _REEXPORTS = {}
    _WILDCARD_IMPORTS = {}
    # import_map=None means auto-detect `.litecodegraph.json` at the
    # project root (not cwd); pass {} to explicitly disable it.
    _IMPORT_MAP = load_import_map(None, project_dir) if import_map is None else import_map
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

    # Resolve re-export chains for targets that don't resolve directly.
    # The symbol set includes unchanged files still in the DB (after
    # the purge above, only their rows remain), so incremental runs
    # resolve against the whole project, not just re-parsed files.
    symbols_set = {s[0] for s in all_symbols}
    symbols_set.update(r[0] for r in cur.execute("SELECT id FROM symbols"))
    # Wildcard placeholders -> exported symbols or dropped (never stored).
    all_edges, wildcard_edges_resolved = resolve_wildcard_edges(
        all_edges, symbols_set, project_dir)
    reexports_followed = resolve_reexport_edges(symbols_set, all_edges)
    # Go cross-package placeholders -> real IDs or dropped (never stored).
    all_edges, go_edges_resolved = resolve_go_edges(
        all_edges, symbols_set, project_dir)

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
    indexed_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    cur.executemany(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        [("id_version", ID_VERSION),
         ("project_root", project_dir),
         ("indexed_at", indexed_at)],
    )
    conn.commit()
    conn.close()

    elapsed = time.time() - t0
    return {
        "indexed": len(all_files),
        "skipped": len(py_files) - len(all_files),
        "symbols": len(all_symbols),
        "edges": len(all_edges),
        "reexports_followed": reexports_followed,
        "wildcard_edges_resolved": wildcard_edges_resolved,
        "go_edges_resolved": go_edges_resolved,
        "elapsed_s": round(elapsed, 2),
        "db": db_path,
        "project_root": project_dir,
        "indexed_at": indexed_at,
    }

# ── Query helpers ──────────────────────────────────────────────────────────────

def _find_db(db_path: Optional[str] = None,
             cwd: Optional[str] = None) -> str:
    """Resolve which DB a query should answer from.

    An explicit `db_path` must already exist: this is the read-path
    resolver (queries, export, diff, MCP query tools), and silently
    creating an empty DB for a typo'd `--db` would answer "no
    symbols" instead of erroring.  Indexing is the write path and
    does not come through here, so `index --db <new>` still creates.
    Otherwise the DB must be bound to the current directory or one
    of its ancestors: each ancestor's path-hashed default DB is
    checked and its stored `project_root` must match that ancestor.
    The most recently modified DB is never picked — answering from
    an unrelated project silently is worse than erroring.
    """
    if db_path:
        explicit = os.path.expanduser(db_path)
        if not os.path.isfile(explicit):
            raise FileNotFoundError(
                f"Database does not exist: {explicit}. Run "
                "`codegraph index <project>` first (indexing creates "
                "the DB), or pass an existing DB with --db.")
        return explicit
    start = Path(cwd).resolve() if cwd else Path.cwd().resolve()
    for ancestor in [start, *start.parents]:
        candidate = default_db_path(str(ancestor))
        if os.path.isfile(candidate) and \
                _db_meta(candidate).get("project_root") == str(ancestor):
            return candidate
    cg_dir = _codegraph_dir()
    legacy = []
    if os.path.isdir(cg_dir):
        # Pre-binding DBs are named plain `<basename>.db` (no root
        # hash, no stored root): they may belong to any same-named
        # project, so they are reported, never silently used.
        legacy = sorted(
            f for f in os.listdir(cg_dir)
            if f.endswith(".db") and not re.search(r"-[0-9a-f]{10}\.db$", f))
    msg = (
        f"No codegraph database bound to {start} or any parent "
        "directory. Run `codegraph index <project>` first, run the "
        "query from inside the indexed project, or pass --db <path>."
    )
    if legacy:
        msg += (
            " Found legacy unbound database(s) in ~/.codegraph "
            f"({', '.join(legacy)}); they predate project-root "
            "binding and are not used automatically — re-run "
            "`codegraph index <project>` to create a bound DB, or "
            "pass the legacy file explicitly with --db."
        )
    raise FileNotFoundError(msg)


def _open(db_path: Optional[str] = None) -> sqlite3.Connection:
    return connect(_find_db(db_path))


def _fmt_caller(src_id: str) -> str:
    # IDs are file::Qualified.name (Python/JS) or file::Type::method
    # (Go/Rust): the file is everything before the first "::".
    file, sep, qualified = src_id.partition("::")
    if sep and qualified != "file":
        return f"{qualified} in {file}"
    return f"(module level) in {file}"


def _resolve_symbol(conn: sqlite3.Connection, symbol: str) -> list:
    """All symbols a lookup string could mean, deterministically ordered.

    Accepts a bare name ("run"), a qualified name ("A.run" for Python/JS,
    "Handler::Serve" or "Handler.Serve" for Go/Rust), a partial qualified
    name ("Inner.deep" for Outer.Inner.deep), or a full ID
    ("mod.py::A.run").  Callers must handle len > 1 as ambiguity instead
    of silently picking one.
    """
    suffix = "::" + symbol
    dotted_suffix = "::" + symbol.replace(".", "::")
    partial_suffix = "." + symbol
    cur = conn.cursor()
    cur.execute("""
        SELECT id, name, kind, file, line_start, line_end FROM symbols
        WHERE kind != 'file' AND (
            id = ? OR name = ?
            OR substr(id, -length(?)) = ?
            OR substr(id, -length(?)) = ?
            OR substr(id, -length(?)) = ?
        )
        ORDER BY file, line_start, id
    """, (symbol, symbol, suffix, suffix, dotted_suffix, dotted_suffix,
          partial_suffix, partial_suffix))
    rows = cur.fetchall()
    exact = [r for r in rows if r[0] == symbol]
    if exact:
        return exact
    if "." in symbol or "::" in symbol:
        qualified = [r for r in rows
                     if r[0].endswith(suffix) or r[0].endswith(dotted_suffix)
                     or r[0].endswith(partial_suffix)]
        if qualified:
            return qualified
    return rows


def _ambiguous(symbol: str, matches: list, as_json: bool = False) -> str:
    """Report every candidate for an ambiguous lookup; never pick one."""
    candidates = [{"id": r[0], "kind": r[2], "file": r[3], "line_start": r[4]}
                  for r in matches]
    if as_json:
        return json.dumps({
            "error": f"Ambiguous symbol '{symbol}': {len(matches)} matches. "
                     "Use a qualified name or full ID.",
            "candidates": candidates,
        }, indent=2)
    lines = [f"Ambiguous symbol '{symbol}': {len(matches)} matches. "
             "Use a qualified name or full ID:"]
    for c in candidates:
        lines.append(f"  - {c['id']} ({c['file']}:{c['line_start']})")
    return "\n".join(lines)


def _read_source(db_conn: sqlite3.Connection, sym_id: str, project_root: str = None) -> str:
    """Read source lines for a symbol from the file.

    Containment: the stored file path is DB-controlled, so it is
    only read when its fully resolved location (symlinks included)
    stays inside the project root — the root stored in `meta` at
    index time when present, else the caller's `project_root`
    (legacy unbound DBs).  `../` escapes, absolute paths outside
    the root, and in-project symlinks pointing outside are all
    refused (empty source), never followed.
    """
    cur = db_conn.cursor()
    cur.execute("SELECT file, line_start, line_end FROM symbols WHERE id=?", (sym_id,))
    row = cur.fetchone()
    if not row:
        return ""
    file_path, ls, le = row
    try:
        root_row = cur.execute(
            "SELECT value FROM meta WHERE key = 'project_root'").fetchone()
    except sqlite3.Error:
        root_row = None
    root = (root_row[0] if root_row and root_row[0] else project_root)
    if not isinstance(root, str) or not root \
            or not isinstance(file_path, str) or not file_path:
        return ""
    try:
        ls, le = int(ls), int(le)
    except (TypeError, ValueError):
        return ""
    root_resolved = Path(root).expanduser().resolve()
    candidate = Path(file_path)
    if not candidate.is_absolute():
        candidate = root_resolved / candidate
    # resolve() collapses `..` and follows symlinks in every
    # existing component, so all three escape shapes land here.
    candidate = candidate.resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return ""
    try:
        with open(candidate, "r") as f:
            lines = f.readlines()
        return "".join(lines[max(ls - 1, 0):le])
    except (OSError, IndexError):
        return ""

# ── Query functions ────────────────────────────────────────────────────────────

def query_search(conn: sqlite3.Connection, query: str, as_json: bool = False) -> str:
    cur = conn.cursor()
    # Qualified name / full ID search resolves exactly (all candidates
    # when a partial qualified name is ambiguous), like show/callers.
    if "." in query or "::" in query:
        matches = _resolve_symbol(conn, query)
        if matches:
            results = [(r[2], r[1], r[3], r[4], r[5], r[0]) for r in matches]
            if as_json:
                return json.dumps([{"kind":r[0],"name":r[1],"file":r[2],"line_start":r[3],"line_end":r[4],"id":r[5]} for r in results])
            lines = [f"Symbols matching '{query}':"]
            for r in results:
                qualified = r[5].partition("::")[2] or r[1]
                lines.append(f"  {r[0]:8s}  {qualified:25s}  {r[2]}:{r[3]}")
            return "\n".join(lines)
    # Use FTS5 when the index is populated; fall back to LIKE for short/odd queries
    results = []
    try:
        cur.execute("""
            SELECT s.kind, s.name, s.file, s.line_start, s.line_end, s.id
            FROM symbols_fts f
            JOIN symbols s ON s.rowid = f.rowid
            WHERE f.name MATCH ? AND s.kind != 'file'
            ORDER BY s.kind, s.name, s.id LIMIT 30
        """, (query,))
        results = cur.fetchall()
    except sqlite3.OperationalError:
        results = []
    if not results:
        cur.execute("""
            SELECT kind, name, file, line_start, line_end, id FROM symbols
            WHERE name LIKE ? AND kind != 'file'
            ORDER BY kind, name, id LIMIT 30
        """, (f"%{query}%",))
        results = cur.fetchall()
    if as_json:
        return json.dumps([{"kind":r[0],"name":r[1],"file":r[2],"line_start":r[3],"line_end":r[4],"id":r[5]} for r in results])
    if not results:
        return f"No symbols matching '{query}'."
    lines = [f"Symbols matching '{query}':"]
    for r in results:
        qualified = r[5].partition("::")[2] or r[1]
        lines.append(f"  {r[0]:8s}  {qualified:25s}  {r[2]}:{r[3]}")
    return "\n".join(lines)


def query_callers(conn: sqlite3.Connection, symbol: str, as_json: bool = False) -> str:
    cur = conn.cursor()
    matches = _resolve_symbol(conn, symbol)
    if not matches:
        return json.dumps({"error": f"No symbol '{symbol}' found."}) if as_json else f"No symbol '{symbol}' found."
    out: dict[str, Any] = {"symbol": symbol, "callers": []}
    text_lines = []
    if len(matches) > 1:
        # Ambiguity is reported, with callers kept separate per candidate
        # rather than merged or silently narrowed to one symbol.
        out["ambiguous"] = True
        out["candidates"] = [{"id": r[0], "file": r[3], "line_start": r[4]}
                             for r in matches]
        text_lines.append(_ambiguous(symbol, matches))
        text_lines.append("")
    for sym in matches:
        sym_id, file, ls = sym[0], sym[3], sym[4]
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
    matches = _resolve_symbol(conn, target)
    if len(matches) > 1:
        return _ambiguous(target, matches, as_json)
    # No symbol match: treat the target as a file path (existing behavior).
    target_id = matches[0][0] if matches else f"{target}::file"
    target_file = matches[0][3] if matches else target

    out: dict[str, Any] = {"target": target_id, "file": target_file, "hops": {}}
    text_lines = [f"Blast radius for: {target_id}"]
    current_ids = {target_id}
    # Visited set: a node is reported at its first (shortest) hop
    # only.  Without it a cycle a<->b repeats a,b,a,b across hops
    # and a self-recursive target lists itself as its own caller.
    visited = {target_id}
    for hop in range(1, hops + 1):
        # Chunk the IN list: a wide fan-in must not build an
        # unbounded placeholder list (SQLite caps bound variables).
        found: set = set()
        ordered = sorted(current_ids)
        for i in range(0, len(ordered), 500):
            chunk = ordered[i:i + 500]
            placeholders = ",".join(["?"] * len(chunk))
            cur.execute(f"""
                SELECT DISTINCT e.from_id FROM edges e
                WHERE e.to_id IN ({placeholders}) AND e.kind = 'calls'
            """, chunk)
            found.update(r[0] for r in cur.fetchall())
        callers = sorted(found - visited)
        visited.update(callers)
        out["hops"][str(hop)] = [c.partition("::")[2] or c for c in callers]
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
    matches = _resolve_symbol(conn, symbol)
    if not matches:
        return json.dumps({"error": f"No symbol '{symbol}' found."}) if as_json else f"No symbol '{symbol}' found."
    if len(matches) > 1:
        return _ambiguous(symbol, matches, as_json)
    sym_id, name, kind, file, ls, le = matches[0]

    # Callers
    cur.execute("SELECT e.from_id FROM edges e WHERE e.to_id=? AND e.kind='calls'", (sym_id,))
    callers = [_fmt_caller(r[0]) for r in cur.fetchall()]

    # Callees
    cur.execute("SELECT e.to_id FROM edges e WHERE e.from_id=? AND e.kind='calls'", (sym_id,))
    callees = [_fmt_caller(r[0]) for r in cur.fetchall()]

    # Inheritance
    cur.execute("SELECT e.to_id FROM edges e WHERE e.from_id=? AND e.kind='extends'", (sym_id,))
    extends = [r[0].partition("::")[2] or r[0] for r in cur.fetchall()]

    # Project root stored at index time wins: source must be read
    # from the indexed project, not from wherever the query runs.
    # Only legacy DBs without the marker fall back to guessing.
    root_row = cur.execute(
        "SELECT value FROM meta WHERE key = 'project_root'").fetchone()
    cur.execute("SELECT path FROM files LIMIT 1")
    first_file = cur.fetchone()
    project_root = root_row[0] if root_row else os.getcwd()
    if first_file and not root_row:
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
    qualified = sym_id.partition("::")[2] or name
    lines = [f"=== {qualified} ({file}:{ls}-{le}) ==="]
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
    # Freshness/binding signal: which project this DB answers for and
    # when it was last indexed (None for legacy unbound DBs).
    meta = dict(cur.execute(
        "SELECT key, value FROM meta WHERE key IN ('project_root', 'indexed_at')"
    ).fetchall())
    out = {"files": n_files, "symbols": n_syms, "edges": n_edges,
           "edge_kinds": edge_kinds,
           "project_root": meta.get("project_root"),
           "indexed_at": meta.get("indexed_at")}
    if as_json:
        return json.dumps(out, indent=2)
    return (f"Files: {n_files}  Symbols: {n_syms}  Edges: {n_edges}  "
            f"Kinds: {edge_kinds}\n"
            f"Project: {out['project_root'] or '(unbound legacy DB)'}  "
            f"Indexed at: {out['indexed_at'] or 'unknown'}")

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
        return src.partition("::")[0] if "::" in src else "(external)"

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
