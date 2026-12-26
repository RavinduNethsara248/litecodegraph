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
import tempfile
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
# Graph integrity (v0.6 surgical staging): `edges` holds only
# resolved references whose endpoints both exist as symbols;
# every other candidate reference lands in `unresolved_edges`
# with a machine-readable reason instead of dangling in `edges`.
# Each edge/unresolved row carries `owner_file` — the file whose
# declaration site generated it — and purge is driven by owner,
# never by the from_id prefix (a Rust `implements` edge is owned
# by the impl file, not by the type's file).
#
# Foreign keys: symbols.file and edges/unresolved.owner_file
# cascade on file deletion (deleting a file removes its own
# symbols and the facts it owns).  edges.from_id/to_id are
# DEFERRABLE INITIALLY DEFERRED NO ACTION — deliberately not
# CASCADE: deleting/reindexing one file must not destroy
# incoming edges owned by other files.  Within the indexing
# transaction those edges may dangle temporarily; before commit
# the indexer revalidates stored edges and demotes any whose
# endpoint is gone to `unresolved_edges` (and promotes
# unresolved rows whose concrete target now exists), so the
# deferred FK check at commit is a backstop, not the mechanism.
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
    file      TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
    line_start INTEGER,
    line_end   INTEGER
);
CREATE TABLE IF NOT EXISTS edges (
    from_id    TEXT NOT NULL REFERENCES symbols(id)
               ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED,
    to_id      TEXT NOT NULL REFERENCES symbols(id)
               ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED,
    kind       TEXT NOT NULL,
    owner_file TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
    PRIMARY KEY (from_id, to_id, kind, owner_file)
);
CREATE TABLE IF NOT EXISTS unresolved_edges (
    from_id    TEXT NOT NULL,
    raw_target TEXT NOT NULL,
    kind       TEXT NOT NULL,
    reason     TEXT NOT NULL,
    owner_file TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
    PRIMARY KEY (from_id, raw_target, kind, reason, owner_file)
);
CREATE INDEX IF NOT EXISTS idx_edges_to   ON edges(to_id);
CREATE INDEX IF NOT EXISTS idx_edges_from ON edges(from_id);
CREATE INDEX IF NOT EXISTS idx_edges_owner ON edges(owner_file);
CREATE INDEX IF NOT EXISTS idx_unresolved_owner
    ON unresolved_edges(owner_file);
CREATE INDEX IF NOT EXISTS idx_sym_name   ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_sym_file   ON symbols(file);
CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(name, file, kind);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

# Symbol-ID scheme version.  1 = file::name (methods merged across
# classes); 2 = file::Container.name; 3 = @module sentinel (was
# file::file, colliding with a real `def file()`) plus
# trait-qualified Rust impl methods (file::<Type as Trait>::method).
# A populated DB with an older marker is force-reindexed once on
# the next index/watch run so old and new IDs never mix
# incrementally.  Schema migration (connect()) preserves rows
# where valid, but merged trait methods / a lost `def file()`
# cannot be reconstructed from an old DB — only reindexing can.
ID_VERSION = "3"

# Synthetic module-level node per file.  `@` cannot appear in an
# identifier in any supported language, so file::@module can
# never collide with a real declaration (file::file could).
MODULE_SENTINEL = "@module"

# Internal placeholder for a reference the extractor/resolver
# already knows is unresolved (unknown receiver, ambiguous bare
# name, external/missing placeholder target): the to_id carries
# JSON {"raw": spelling-or-candidate, "reason": ...} and the
# validate-then-split step at insert turns it into an
# unresolved_edges row.  Placeholders are never stored in edges.
UNRESOLVED_PREFIX = "__unresolved__::"

# unresolved_edges.reason taxonomy (stable, machine-readable):
#   external          target is known to be outside the project
#                     (JS bare specifier, Go non-module import,
#                     Rust std/core/alloc or std-imported name)
#   missing_module    target file/module is not in the index
#                     (Python/Rust imports of an absent module land
#                     here: a stdlib/third-party module and a
#                     missing local module look alike in one file)
#   missing_symbol    target file is indexed, symbol is not
#   ambiguous_symbol  several eligible symbols; none chosen
#   unknown_receiver  receiver type not established; not guessed
#   incomplete_index  resolution config unreadable (e.g. go.mod)


def _merge_scoped_types(outer: dict, inner: dict,
                        declared: set) -> None:
    """Merge a block scope's local_types back into its parent.

    Changes to names declared in the inner scope are discarded
    (the outer binding, and its evidence, resumes after the
    block); assignments/invalidations of outer names persist.
    """
    for key in list(outer):
        if key not in declared and key not in inner:
            del outer[key]
    for key, value in inner.items():
        if key not in declared:
            outer[key] = value


def _merge_scoped_bound(outer: set, inner: set,
                        declared: set) -> None:
    """Merge a block scope's locally-bound names into its parent.

    Bound names declared in the inner scope are discarded (the
    outer binding resumes after the block); bindings of outer
    names (plain assignment to a variable declared outside)
    persist.  A name already bound outside stays bound.
    """
    outer |= inner - declared


def _unresolved_target(raw: str, reason: str) -> str:
    return UNRESOLVED_PREFIX + json.dumps(
        {"raw": raw, "reason": reason}, separators=(",", ":"))


def _parse_unresolved_target(to_id: str) -> Optional[tuple]:
    if not to_id.startswith(UNRESOLVED_PREFIX):
        return None
    try:
        spec = json.loads(to_id[len(UNRESOLVED_PREFIX):])
    except ValueError:
        return (to_id, "missing_symbol")
    if isinstance(spec, dict) and isinstance(spec.get("raw"), str):
        return (spec["raw"], str(spec.get("reason") or "missing_symbol"))
    return (to_id, "missing_symbol")


def _classify_missing(raw_target: str, files_set: set) -> str:
    """Reason for a concrete candidate ID whose endpoint is absent.

    One classifier shared by insert-time split, the stored-edge
    sweep, and legacy migration, so the same reference gets the
    same reason whether it was just extracted (force) or demoted
    after its target was deleted/renamed (incremental).  A Go
    target whose package directory still has indexed files is a
    missing symbol, not a missing module, matching the Go
    resolver's package-level view.
    """
    target_file, sep, _qualified = raw_target.partition("::")
    if not sep:
        return "missing_symbol"
    if target_file in files_set:
        return "missing_symbol"
    if target_file.endswith(".go"):
        pkg_dir = posixpath.dirname(target_file.replace("\\", "/"))
        prefix = (pkg_dir + "/") if pkg_dir else ""
        if any(f.startswith(prefix) and f.endswith(".go")
               and "/" not in f[len(prefix):] for f in files_set):
            return "missing_symbol"
    return "missing_module"


def _split_candidate(frm: str, to: str, kind: str, owner: str,
                     symbols_set: set, files_set: set) -> tuple:
    """Validate one candidate reference.

    Returns ("edge", (from, to, kind, owner)) when both endpoints
    exist, else ("unresolved", (from, raw, kind, reason, owner)).
    This is the single gate every stored edge passes through.
    """
    parsed = _parse_unresolved_target(to)
    if parsed is not None:
        raw, reason = parsed
        return ("unresolved", (frm, raw, kind, reason, owner))
    if frm in symbols_set and to in symbols_set:
        return ("edge", (frm, to, kind, owner))
    missing = to if frm in symbols_set else frm
    return ("unresolved",
            (frm, to, kind, _classify_missing(missing, files_set),
             owner))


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


def _is_current_schema(conn: sqlite3.Connection, tables: set) -> bool:
    if not {"files", "symbols", "edges", "unresolved_edges"} <= tables:
        return False
    edge_cols = {r[1] for r in conn.execute("PRAGMA table_info(edges)")}
    if "owner_file" not in edge_cols:
        return False
    return bool(conn.execute("PRAGMA foreign_key_list(edges)").fetchall())


def _migrate_legacy_schema(conn: sqlite3.Connection, tables: set) -> None:
    """Rebuild a pre-integrity DB into the current schema, atomically.

    Detection happens before any executescript (the old connect()
    created tables first, which would mask the legacy shape).
    The rebuild is one transaction: new tables are populated,
    `foreign_key_check` must pass, and only then are the old
    tables dropped and the new ones renamed — a failure rolls
    back to the untouched legacy DB.  Valid rows are preserved;
    the file::file sentinel becomes file::@module; dangling
    legacy edges move to unresolved_edges with a classified
    reason (owner derived from the from_id file, the best a
    legacy DB records); edges whose owner file cannot be
    determined at all are dropped and counted in
    meta.migration_dropped_edges.  meta is preserved as-is.
    """
    def rows(table, columns):
        if table not in tables:
            return []
        present = {r[1] for r in conn.execute(
            f"PRAGMA table_info({table})")}
        exprs = [c if c in present else "NULL" for c in columns]
        return conn.execute(
            f"SELECT {', '.join(exprs)} FROM {table}").fetchall()

    for table, required in (("symbols", {"id", "file"}),
                            ("edges", {"from_id", "to_id", "kind"}),
                            ("files", {"path"})):
        if table in tables:
            present = {r[1] for r in conn.execute(
                f"PRAGMA table_info({table})")}
            if not required <= present:
                raise sqlite3.DatabaseError(
                    f"Cannot migrate database: '{table}' is missing "
                    f"columns {sorted(required - present)}; it is not "
                    "a litecodegraph index this version can upgrade.")
    file_rows = [r for r in rows(
        "files", ["path", "language", "mtime", "size", "hash"])
        if r[0]]
    symbol_rows = [r for r in rows(
        "symbols", ["id", "name", "kind", "file",
                    "line_start", "line_end"]) if r[0] and r[3]]
    edge_rows = [r for r in rows(
        "edges", ["from_id", "to_id", "kind"]) if r[0] and r[1] and r[2]]
    old_unresolved = [r for r in rows(
        "unresolved_edges",
        ["from_id", "raw_target", "kind", "reason", "owner_file"])
        if all(r)]

    files = {r[0]: r for r in file_rows}
    # Preserve symbols whose file row is missing (crafted/partial
    # legacy DBs) by synthesizing the file row rather than
    # dropping the symbol to satisfy the new FK.
    for _id, _name, _kind, file, _ls, _le in symbol_rows:
        if file not in files:
            files[file] = (file, detect_language(file), None, None, None)
    files_set = set(files)

    symbols: dict = {}
    sentinel_ids = set()
    for sym_id, name, kind, file, ls, le in symbol_rows:
        if kind == "file" and sym_id == f"{file}::file":
            sentinel_ids.add(sym_id)
            sym_id = f"{file}::{MODULE_SENTINEL}"
            name = MODULE_SENTINEL
        symbols[sym_id] = (sym_id, name, kind, file, ls, le)
    symbols_set = set(symbols)

    def remap(endpoint: str) -> str:
        if endpoint in sentinel_ids:
            return endpoint[:-len("file")] + MODULE_SENTINEL
        return endpoint

    new_edges: dict = {}
    new_unresolved: dict = {}
    for frm, raw, kind, reason, owner in old_unresolved:
        if owner in files_set:
            row = (remap(frm), remap(raw), kind, reason, owner)
            new_unresolved[row] = row
    dropped = 0
    for frm, to, kind in edge_rows:
        frm, to = remap(frm), remap(to)
        owner = frm.partition("::")[0]
        if owner not in files_set:
            dropped += 1
            continue
        outcome, row = _split_candidate(
            frm, to, kind, owner, symbols_set, files_set)
        (new_edges if outcome == "edge" else new_unresolved)[row] = row

    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        if "symbols_fts" in tables:
            conn.execute("DROP TABLE symbols_fts")
        for _ddl in ("""
CREATE TABLE files_new (
    path TEXT PRIMARY KEY, language TEXT, mtime REAL,
    size INTEGER, hash TEXT);
CREATE TABLE symbols_new (
    id TEXT PRIMARY KEY, name TEXT, kind TEXT,
    file TEXT NOT NULL REFERENCES files_new(path) ON DELETE CASCADE,
    line_start INTEGER, line_end INTEGER);
CREATE TABLE edges_new (
    from_id TEXT NOT NULL REFERENCES symbols_new(id)
        ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED,
    to_id TEXT NOT NULL REFERENCES symbols_new(id)
        ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED,
    kind TEXT NOT NULL,
    owner_file TEXT NOT NULL REFERENCES files_new(path)
        ON DELETE CASCADE,
    PRIMARY KEY (from_id, to_id, kind, owner_file));
CREATE TABLE unresolved_edges_new (
    from_id TEXT NOT NULL, raw_target TEXT NOT NULL,
    kind TEXT NOT NULL, reason TEXT NOT NULL,
    owner_file TEXT NOT NULL REFERENCES files_new(path)
        ON DELETE CASCADE,
    PRIMARY KEY (from_id, raw_target, kind, reason, owner_file));
""").split(";"):
            if _ddl.strip():
                conn.execute(_ddl)
        conn.executemany("INSERT INTO files_new VALUES (?,?,?,?,?)",
                         sorted(files.values()))
        conn.executemany("INSERT INTO symbols_new VALUES (?,?,?,?,?,?)",
                         sorted(symbols.values()))
        conn.executemany("INSERT INTO edges_new VALUES (?,?,?,?)",
                         sorted(new_edges.values()))
        conn.executemany(
            "INSERT INTO unresolved_edges_new VALUES (?,?,?,?,?)",
            sorted(new_unresolved.values()))
        for table in ("edges", "unresolved_edges", "symbols", "files"):
            if table in tables:
                conn.execute(f"DROP TABLE {table}")
        # RENAME rewrites FK references to the *_new tables.
        for table in ("files", "symbols", "edges", "unresolved_edges"):
            conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS meta "
            "(key TEXT PRIMARY KEY, value TEXT)")
        if dropped:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES "
                "('migration_dropped_edges', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(dropped),))
        conn.execute(
            "CREATE VIRTUAL TABLE symbols_fts "
            "USING fts5(name, file, kind)")
        conn.execute(
            "INSERT INTO symbols_fts(rowid, name, file, kind) "
            "SELECT rowid, name, file, kind FROM symbols")
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise sqlite3.DatabaseError(
                f"Migration would violate foreign keys: {violations}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def connect(db_path: str) -> sqlite3.Connection:
    """Write-path connection: creates/migrates the schema.

    Only indexing may use this.  Query paths use connect_readonly()
    so answering a question never mutates (or creates) a database.
    A legacy (pre-integrity) DB is detected from its existing
    schema — before any CREATE TABLE runs — and rebuilt into the
    current FK schema in one transaction (see
    _migrate_legacy_schema).  Foreign-key enforcement is enabled
    on the returned connection.
    """
    db_path = os.path.expanduser(db_path)
    db_path = os.path.abspath(db_path)
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        if tables & {"files", "symbols", "edges"} and \
                not _is_current_schema(conn, tables):
            _migrate_legacy_schema(conn, tables)
        conn.executescript(SCHEMA)
        conn.execute("PRAGMA foreign_keys = ON")
    except BaseException:
        conn.close()
        raise
    return conn


# Tables/columns a queryable index must have.  `meta` and the FTS
# table are deliberately not required: pre-0.4 legacy DBs lack them
# and must still answer queries (read-only) instead of being
# silently migrated by a read.
_REQUIRED_COLUMNS = {
    "files": {"path"},
    "symbols": {"id", "name", "kind", "file", "line_start", "line_end"},
    "edges": {"from_id", "to_id", "kind"},
}


def _validate_index_schema(conn: sqlite3.Connection, db_path: str) -> None:
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    for table, columns in _REQUIRED_COLUMNS.items():
        if table not in tables:
            raise sqlite3.DatabaseError(
                f"Not a litecodegraph database: {db_path} "
                f"(missing '{table}' table). Re-run "
                "`codegraph index <project>` to build an index, or "
                "pass an existing index DB with --db.")
        present = {r[1] for r in conn.execute(
            f"PRAGMA table_info({table})")}
        if not columns <= present:
            raise sqlite3.DatabaseError(
                f"Not a litecodegraph database: {db_path} "
                f"('{table}' is missing columns "
                f"{sorted(columns - present)}). Re-run "
                "`codegraph index <project>` to build an index, or "
                "pass an existing index DB with --db.")


def connect_readonly(db_path: str) -> sqlite3.Connection:
    """Read-only connection for every query path.

    Opens the DB with SQLite URI `mode=ro` plus `query_only`, runs
    no schema creation or migration, and validates that the file
    actually is a litecodegraph index.  A missing explicit DB is an
    error (never silently created); a plain-text or foreign SQLite
    file is an error and is left byte-for-byte untouched.
    """
    expanded = os.path.expanduser(db_path)
    if not os.path.isfile(expanded):
        raise FileNotFoundError(
            f"Database does not exist: {expanded}. Run "
            "`codegraph index <project>` first (indexing creates "
            "the DB), or pass an existing DB with --db.")
    uri = Path(os.path.abspath(expanded)).as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        _validate_index_schema(conn, expanded)
    except sqlite3.Error as e:
        conn.close()
        if isinstance(e, sqlite3.DatabaseError) and \
                str(e).startswith("Not a litecodegraph database"):
            raise
        raise sqlite3.DatabaseError(
            f"Not a litecodegraph database: {expanded} ({e}). "
            "Re-run `codegraph index <project>` to build an index, "
            "or pass an existing index DB with --db.") from e
    return conn


def _is_litecodegraph_db(db_path: str) -> bool:
    """True when `db_path` is an existing, queryable index DB."""
    try:
        conn = connect_readonly(db_path)
    except (FileNotFoundError, sqlite3.Error):
        return False
    conn.close()
    return True


def _within_root(root_resolved: Path, candidate: Path) -> bool:
    """True when `candidate` (symlinks resolved) stays in the root."""
    try:
        candidate.resolve().relative_to(root_resolved)
    except (ValueError, RuntimeError):
        return False
    return True


def _index_completeness(conn: sqlite3.Connection) -> tuple:
    """Persisted (complete, failed) from meta.

    complete is True/False for DBs indexed since completeness was
    persisted, None for older DBs that never recorded it — unknown
    is reported as unknown, never as complete.
    """
    try:
        meta = dict(conn.execute(
            "SELECT key, value FROM meta WHERE key IN "
            "('index_complete', 'index_failed')").fetchall())
    except sqlite3.Error:
        return None, []
    if "index_complete" not in meta:
        return None, []
    failed = []
    try:
        parsed = json.loads(meta.get("index_failed") or "[]")
        if isinstance(parsed, list):
            failed = [str(p) for p in parsed]
    except ValueError:
        failed = []
    return meta["index_complete"] == "1", failed


def _completeness_fields(conn: sqlite3.Connection) -> dict:
    """Additive index_complete/index_failed payload fields.

    index_complete is True/False, or None for a DB that predates
    completeness tracking (unknown, never assumed complete) —
    the same naming `show` JSON already uses.
    """
    complete, failed = _index_completeness(conn)
    return {"index_complete": complete, "index_failed": failed}


def _completeness_warning(conn: sqlite3.Connection) -> Optional[str]:
    """Text warning for a partial/unknown index, else None.

    Query text renderings (CLI text and the MCP tools, which
    return the same text) prepend this so callers/blast/search
    never silently answer from a partial graph.
    """
    complete, failed = _index_completeness(conn)
    if complete is False:
        detail = (" (could not read " + ", ".join(failed)
                  + " at last index)") if failed else ""
        return ("Warning: index is incomplete" + detail
                + "; results may be partial — re-run "
                  "`codegraph index`.")
    if complete is None:
        return ("Warning: index completeness is unknown (DB "
                "predates completeness tracking); results may be "
                "partial — re-run `codegraph index` to record it.")
    return None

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
# it to a real symbol or an unresolved row — placeholders are
# never stored as edges.
# Shape: {rel_path: [target_module_path, ...]}
_WILDCARD_IMPORTS: dict[str, list[str]] = {}
# Per-file JS/TS class member kinds, populated during extraction
# and consulted by resolve_js_member_edges(): a call through an
# imported/namespace class (`Widget.send()`, `x.stat()` where x
# is a Widget) cannot be kind-checked from the importing file
# alone, so extraction emits a `__js_member__::` placeholder
# carrying the required kind and the resolution pass demotes a
# wrong-kind member to unresolved missing_symbol — placeholders
# are never stored as edges.  Kinds are per final addressable
# (exported/top-level or namespace-top-level) class generation,
# never file-global by name, so a block-scoped or
# differently-namespaced same-named class cannot pollute them.
# Shape: {rel_path: {qualified class: (static member names,
# instance member names, generation's own qualified name) or
# None for a final top-level binding that is not a known
# class generation}}
_JS_MEMBER_KINDS: dict[str, dict] = {}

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
        if not os.path.lexists(cand):
            return {}
        # Auto-detected config is repo-controlled input: a symlink
        # escaping the project root is not followed, and a broken
        # symlink is an error, not silently "no config".  An
        # explicitly passed --import-map path is the caller's own
        # choice and is not restricted this way.
        if not _within_root(Path(base).expanduser().resolve(),
                            Path(cand)):
            raise ValueError(
                f"Refusing to read {cand}: it resolves outside the "
                "project root. Replace the symlink with a real "
                "file, or pass --import-map explicitly.")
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
    # qualified class -> [(base expression, byte pos, deferred)].
    # Subscript bases keep only the head ("Generic[T]" -> "Generic").
    # `deferred` is True for a class defined inside a function body:
    # its bases are evaluated when the function runs, against the
    # final module namespace, not the bindings seen so far.
    class_parents: dict[str, list[tuple]] = {}
    # Wildcard-import target files in source order (`from mod import *`).
    wildcard_imports: list[str] = []
    # Module-level binding events in source order:
    # (byte_pos, kind, name, data, conditional) with kind in
    # wildcard/symbol/module/local/bound.  Python executes module
    # statements in order and the last binding of a name wins, so a
    # local def or explicit import *before* `from mod import *` is
    # shadowed by the wildcard when mod exports the name (and stands
    # when it does not), while one after it shadows the wildcard.
    # byte_pos is when the binding takes effect (end of the defining
    # statement; start of the body for for/with/except targets), so
    # immediate (module/class-body) references only see earlier
    # bindings and deferred (function-body) references see them all.
    # A binding inside a conditional construct (if/try/for/while/
    # with/match at module level) may or may not execute: it is
    # flagged conditional and references it could decide are
    # unresolved conservatively, unless a later unconditional
    # binding supersedes it.  A "local" event's data is the
    # definition info of that specific def/class generation, so a
    # redefinition's members are checked against that generation,
    # not against every same-named definition in the file.
    binding_events: list[tuple] = []
    # node id -> definition info {qualified, kind, members} for
    # every def/class; members maps a direct member name to
    # (member info, conditional-in-class-body).
    def_info_by_node: dict[int, dict] = {}
    # bare name -> [qualified names defined in this file], e.g.
    # "run" -> ["A.run", "B.run"].  IDs are file::Container.name so
    # same-named methods in different classes stay distinct symbols.
    defined: dict[str, list[str]] = {}
    defined_classes: set[str] = set()

    def type_alias_name(node: Any) -> Optional[str]:
        # `type x = int` / `type x[T] = list[T]`: the grammar
        # exposes the alias under the "left" field as a `type`
        # node wrapping an identifier or generic_type — there is
        # no "name" field, so looking one up silently matched
        # nothing and the alias never invalidated evidence.
        # The first identifier in document order is the alias
        # name (before any type parameters).
        left = node.child_by_field_name("left")
        stack = [left] if left is not None else []
        while stack:
            cur = stack.pop(0)
            if cur.type == "identifier":
                return node_text(src, cur)
            stack = list(cur.children) + stack
        return None

    def collect(node: Any, container: tuple = (),
                deferred: bool = False, in_lambda: bool = False,
                conditional: bool = False,
                parent_info: Optional[dict] = None) -> None:
        nonlocal src
        child_container = container
        child_info = parent_info
        if node.type in ("function_definition", "class_definition"):
            m = re.search(r"(?:def|class)\s+(\w+)", node_text(src, node))
            if m:
                name = m.group(1)
                qualified = ".".join(container + (name,))
                child_container = container + (name,)
                local_names.add(name)
                defined.setdefault(name, []).append(qualified)
                kind = "function" if node.type == "function_definition" else "class"
                info = {"qualified": qualified, "kind": kind,
                        "members": {}}
                def_info_by_node[node.id] = info
                child_info = info
                if parent_info is not None and \
                        parent_info["kind"] == "class":
                    # Direct member of the enclosing class
                    # generation; a later member of the same
                    # name in the same body overwrites it, as
                    # class-body execution does.
                    parent_info["members"][name] = (info,
                                                    conditional)
                if not container and not in_lambda:
                    binding_events.append(
                        (node.end_byte, "local", name, info,
                         conditional))
                if kind == "class":
                    defined_classes.add(qualified)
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
                                        (node_text(src, base_node),
                                         node.start_byte, deferred,
                                         container))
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
                        if not container and not in_lambda:
                            binding_events.append(
                                (node.end_byte, "symbol", nm,
                                 (target_file, nm), conditional))

                    elif child.type == "aliased_import":
                        orig_n = child.child_by_field_name("name")
                        alias_n = child.child_by_field_name("alias")
                        if orig_n and alias_n:
                            orig = node_text(src, orig_n)
                            alias = node_text(src, alias_n)
                            local_names.add(alias)
                            imported_symbols[alias] = (target_file, orig)
                            reexports[alias] = (target_file, orig)
                            if not container and not in_lambda:
                                binding_events.append(
                                    (node.end_byte, "symbol", alias,
                                     (target_file, orig),
                                     conditional))

                    elif child.type == "wildcard_import":
                        wildcard_imports_list.append(target_file)
                        wildcard_imports.append(target_file)
                        if not container and not in_lambda:
                            binding_events.append(
                                (node.end_byte, "wildcard", None,
                                 target_file, conditional))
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
                    if not container and not in_lambda:
                        binding_events.append(
                            (node.end_byte, "module", parts[0],
                             dotted_to_file(parts[0]),
                             conditional))
                elif child.type == "aliased_import":
                    # import pkg.mod as m binds m to pkg/mod.py
                    name_n = child.child_by_field_name("name")
                    alias_n = child.child_by_field_name("alias")
                    if name_n and alias_n:
                        alias = node_text(src, alias_n)
                        local_names.add(alias)
                        imported_modules[alias] = dotted_to_file(
                            node_text(src, name_n))
                        if not container and not in_lambda:
                            binding_events.append(
                                (node.end_byte, "module", alias,
                                 imported_modules[alias],
                                 conditional))
        elif node.type == "type_alias_statement":
            # A module-level `type x = int` rebinds x like an
            # assignment: it shadows an earlier class/import of
            # the same name (and is shadowed by a later one).
            if not container and not in_lambda:
                alias = type_alias_name(node)
                if alias is not None:
                    binding_events.append(
                        (node.end_byte, "bound", alias, None,
                         conditional))
        elif node.type == "case_clause":
            # A module-level match capture binds before the case
            # body runs, shadowing an earlier class/import.
            if not container and not in_lambda:
                body = next((c for c in node.children
                             if c.type == "block"), None)
                # Just before the body: a reference as the
                # body's first statement is already bound.
                pos = max(node.start_byte, body.start_byte - 1) \
                    if body is not None else node.start_byte
                stack = [c for c in node.children
                         if c.type == "case_pattern"]
                while stack:
                    cur = stack.pop()
                    if cur.type == "identifier":
                        binding_events.append(
                            (pos, "bound",
                             node_text(src, cur), None, True))
                    stack.extend(cur.children)
        elif not container and not in_lambda and node.type in (
                "assignment", "augmented_assignment", "for_statement",
                "named_expression", "delete_statement",
                "as_pattern_target"):
            # A module-level assignment/for/with/except/walrus/del
            # rebinds the name to something with no symbol ID: it
            # shadows an earlier wildcard/import/def, and is itself
            # shadowed by a later wildcard that exports the name.
            def target_names(n: Any) -> list:
                if n.type == "identifier":
                    return [node_text(src, n)]
                if n.type in ("pattern_list", "tuple_pattern",
                              "list_pattern", "as_pattern_target"):
                    names = []
                    for c in n.children:
                        names.extend(target_names(c))
                    return names
                return []
            if node.type in ("assignment", "augmented_assignment"):
                # Annotated assignment without a value (`x: int`)
                # does not bind; tree-sitter gives it no right side.
                left = node.child_by_field_name("left")
                if left is not None and \
                        node.child_by_field_name("right") is not None:
                    for nm in target_names(left):
                        binding_events.append(
                            (node.end_byte, "bound", nm, None,
                             conditional))
            elif node.type == "for_statement":
                left = node.child_by_field_name("left")
                body = node.child_by_field_name("body")
                pos = max(node.start_byte, body.start_byte - 1) \
                    if body is not None else node.start_byte
                if left is not None:
                    for nm in target_names(left):
                        binding_events.append(
                            (pos, "bound", nm, None, True))
            elif node.type == "named_expression":
                name_n = node.child_by_field_name("name")
                if name_n is not None:
                    binding_events.append(
                        (node.end_byte, "bound",
                         node_text(src, name_n), None,
                         conditional))
            elif node.type == "delete_statement":
                for child in node.children:
                    for nm in target_names(child):
                        binding_events.append(
                            (node.end_byte, "bound", nm, None,
                             conditional))
            elif node.type == "as_pattern_target":
                # with/except target: binds before the body runs.
                for nm in target_names(node):
                    binding_events.append(
                        (node.end_byte, "bound", nm, None,
                         conditional))
        for child in node.children:
            child_deferred = deferred
            child_lambda = in_lambda
            child_conditional = conditional
            # Only a class body's direct members attach to the
            # class generation; a def inside a method, or inside
            # a conditional block in the class body, is not a
            # direct member (the conditional block's members are
            # recorded with their conditional flag via the
            # block's parent_info below).
            child_parent = None
            if node.type == "function_definition":
                # Decorators/defaults/annotations evaluate in the
                # enclosing context; only the body is deferred.
                child_deferred = True if child.type == "block" \
                    else deferred
                # Members of a nested scope are unconditional
                # relative to that scope once it executes.
                child_conditional = False
            elif node.type == "class_definition":
                child_conditional = False
                if child.type == "block":
                    child_parent = child_info
            elif node.type == "lambda":
                child_lambda = True
                if child.type not in ("lambda_parameters",):
                    child_deferred = True
            elif node.type in ("if_statement", "try_statement",
                               "for_statement", "while_statement",
                               "with_statement",
                               "match_statement"):
                # Bodies may not execute (or may execute
                # repeatedly); conditions/iterables/subjects
                # evaluate unconditionally in this scope.
                if child.type in ("block", "case_clause",
                                  "elif_clause", "else_clause",
                                  "except_clause",
                                  "finally_clause"):
                    child_conditional = True
                child_parent = parent_info
            elif node.type in ("elif_clause", "else_clause",
                               "except_clause", "finally_clause",
                               "case_clause"):
                child_conditional = True
                child_parent = parent_info
            elif node.type == "block":
                # A block inside a class body (conditional or
                # not) still defines class members; a block
                # elsewhere passes no parent info.
                child_parent = parent_info
            elif node.type == "decorated_definition":
                child_parent = parent_info
            collect(child, child_container, child_deferred,
                    child_lambda, child_conditional, child_parent)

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
        candidates = list(dict.fromkeys(defined.get(callee, [])))
        if container:
            own = ".".join(container + (callee,))
            if own in candidates:
                return f"{rel_path}::{own}"
        # Only top-level definitions are bare-callable; a unique
        # same-named method is not evidence a bare call invokes it.
        top_level = [c for c in candidates if "." not in c]
        if len(top_level) == 1:
            return f"{rel_path}::{top_level[0]}"
        if len(top_level) > 1 or len(candidates) > 1:
            return _unresolved_target(callee, "ambiguous_symbol")
        if candidates:
            return _unresolved_target(callee, "missing_symbol")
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
        if segments[0] in defined:
            # Explicit local container: candidate ID either way.
            # When the container has no such method the candidate
            # fails endpoint validation and lands in
            # unresolved_edges (missing_symbol) instead of falling
            # back to a unique unrelated definition.
            return True, f"{rel_path}::{chain}.{callee}"
        return False, None

    # Sentinel: no module-level binding decides this reference, so
    # the caller applies its existing heuristic (nested/method
    # definitions, unknown-receiver fallback, plain placeholder).
    _USE_EXISTING = object()
    # Sentinel: a conditional module-level binding could decide
    # this reference, so it is unresolved conservatively; the
    # caller formats the unresolved row for its context.
    _CONDITIONAL = object()

    def resolve_reference(segments: list, pos: int, deferred: bool,
                          require_head_binding: bool = False):
        """Resolve a dotted reference by module binding order.

        Returns a concrete symbol ID, a `__wildcard__::` placeholder
        carrying the fallback binding chain as JSON, None (bound to
        something with no symbol, or not yet bound at an immediate
        reference), _CONDITIONAL (a conditional binding could
        decide it), or _USE_EXISTING.  The last module-level
        binding wins: a wildcard that exports the head name shadows
        every earlier local/explicit binding, one that does not
        export it leaves the earlier binding standing, and an
        undeterminable wildcard (`__all__` dynamic/conditional)
        makes the reference unresolved rather than falling back.
        That decision needs the target file's exports, so it is
        deferred to resolve_wildcard_edges() via the placeholder
        spec.  Immediate (module/class-body/default/decorator)
        references only see bindings that have already executed:
        a def/class later in the file does not bind an earlier
        reference.  A conditional binding (def/class/import/
        assignment inside if/try/for/while/with/match) may or may
        not have executed, so a reference it could decide is
        _CONDITIONAL unless a later unconditional binding
        supersedes it.
        """
        head = segments[0]
        qualified = ".".join(segments)
        events = [e for e in binding_events
                  if (deferred or e[0] < pos)
                  and (e[1] == "wildcard" or e[2] == head)]
        head_events = [e for e in events if e[1] != "wildcard"]
        has_wildcard = any(e[1] == "wildcard" for e in events)
        if not events and not deferred and any(
                e[0] >= pos
                and (e[1] == "wildcard" or e[2] == head)
                for e in binding_events):
            # Immediate reference before any binding of the head
            # (or a wildcard that could bind it) executes: the
            # later def/class/import cannot bind this reference.
            # Only a nested/method/function-local definition,
            # which is not a module binding at all, keeps the
            # existing heuristic below.
            if not (head in local_names and not any(
                    e[1] != "wildcard" and e[2] == head
                    for e in binding_events)):
                return None
        if not head_events:
            if require_head_binding or not has_wildcard:
                return _USE_EXISTING
            if head in local_names and not any(
                    e[1] != "wildcard" and e[2] == head
                    for e in binding_events):
                # Nested/method/function-local definition or import:
                # not a module binding, keep the existing heuristic.
                # (A top-level binding that only takes effect after
                # this immediate reference does not count: the
                # wildcard is what binds the name here.)
                return _USE_EXISTING
        remainder = ("." + ".".join(segments[1:])
                     if len(segments) > 1 else "")

        def concrete(event):
            _, kind, _name, data, _cond = event
            if kind == "symbol":
                target_file, original = data
                return f"{target_file}::{original}{remainder}"
            if kind == "local":
                if len(segments) == 1:
                    return f"{rel_path}::{qualified}"
                # Check the member against this definition
                # generation: a method defined only in an
                # earlier redefinition of the class, or a
                # function shadowing the class, does not
                # provide it.  A member defined conditionally
                # in the class body is _CONDITIONAL.
                info = data
                for seg in segments[1:]:
                    if info["kind"] != "class" or \
                            seg not in info["members"]:
                        # Explicit local container without the
                        # member (it may be inherited): recorded
                        # missing_symbol, never a fabricated
                        # edge and never silently dropped.
                        return _unresolved_target(
                            qualified, "missing_symbol")
                    info, member_conditional = \
                        info["members"][seg]
                    if member_conditional:
                        return _CONDITIONAL
                return f"{rel_path}::{qualified}"
            if kind == "module":
                if len(segments) == 1:
                    return None  # calling/subclassing a module
                for i in range(len(segments) - 1, 0, -1):
                    prefix = ".".join(segments[:i])
                    if prefix in imported_modules:
                        rest = ".".join(segments[i:])
                        return f"{imported_modules[prefix]}::{rest}"
                return f"{data}::{'.'.join(segments[1:])}"
            return None  # "bound": assigned/for/with/del target

        spec: dict = {"id": None}
        for event in events:
            if event[4]:
                # Conditional binding: it may or may not have
                # executed, so the outcome is undecidable from
                # this file alone.  A later unconditional
                # binding resets the spec below.
                spec = {"unresolved": "ambiguous_symbol"
                        if len(segments) == 1
                        else "unknown_receiver",
                        "qualified": qualified}
            elif event[1] == "wildcard":
                spec = {"wildcard": event[3], "qualified": qualified,
                        "fallback": spec}
            else:
                outcome = concrete(event)
                if outcome is _CONDITIONAL:
                    spec = {"unresolved": "unknown_receiver",
                            "qualified": qualified}
                else:
                    spec = {"id": outcome}
        if "wildcard" in spec:
            return "__wildcard__::" + json.dumps(
                spec, separators=(",", ":"))
        if "unresolved" in spec:
            return _CONDITIONAL
        return spec["id"]

    def resolve_ctor(ctor_text: str, callee: str, pos: int,
                     deferred: bool) -> Optional[str]:
        """ClassName().method() / x = ClassName(); x.method()."""
        ref = resolve_reference(
            ctor_text.split(".") + [callee], pos, deferred)
        if ref is not _USE_EXISTING:
            if ref is None or ref is _CONDITIONAL:
                # The constructor head is bound to something with
                # no symbol (assignment/type alias shadowing a
                # class or module), not yet bound at an immediate
                # reference, or only conditionally bound: unknown
                # receiver, recorded rather than silently dropped.
                return _unresolved_target(
                    f"{ctor_text}().{callee}", "unknown_receiver")
            return ref
        head = ctor_text.split(".")[0]
        if head in defined and ctor_text not in defined_classes \
                and head not in defined_classes:
            # Factory function call, not a constructor: the
            # returned object's type is unestablished.
            if callee in local_names:
                return _unresolved_target(
                    f"{ctor_text}().{callee}", "unknown_receiver")
            return None
        handled, callee_id = resolve_explicit_chain(ctor_text, callee)
        if handled:
            return callee_id
        if wildcard_imports:
            return f"__wildcard__::{ctor_text}.{callee}"
        if callee in local_names:
            return _unresolved_target(
                f"{ctor_text}().{callee}", "unknown_receiver")
        return None

    def target_names(n: Any) -> list:
        # Names bound by an assignment/for/with/except target.
        # Attribute/subscript targets bind no plain name.
        if n is None:
            return []
        if n.type == "identifier":
            return [node_text(src, n)]
        if n.type in ("pattern_list", "tuple_pattern",
                      "list_pattern", "as_pattern_target",
                      "list_splat_pattern"):
            names = []
            for c in n.children:
                names.extend(target_names(c))
            return names
        return []

    def param_names(params: Any) -> list:
        # Every name bound by a parameter list: plain, typed,
        # defaulted, typed+defaulted, *args and **kwargs alike.
        # Annotations/defaults are references, not bindings.
        names = []
        if params is None:
            return names
        for sub in params.children:
            if sub.type == "identifier":
                names.append(node_text(src, sub))
            elif sub.type in ("typed_parameter",
                              "list_splat_pattern",
                              "dictionary_splat_pattern"):
                for c in sub.children:
                    if c.type == "identifier":
                        names.append(node_text(src, c))
                        break
            elif sub.type in ("default_parameter",
                              "typed_default_parameter"):
                names.extend(target_names(
                    sub.child_by_field_name("name")))
        return names

    def import_bound_names(node: Any) -> Optional[list]:
        # Names an import binds; None for `import *` (unknown set).
        names = []
        mod_node = node.child_by_field_name("module_name")
        for c in node.children:
            if c.type == "wildcard_import":
                return None
            if c.type == "aliased_import":
                alias = c.child_by_field_name("alias")
                if alias is not None:
                    names.append(node_text(src, alias))
            elif c.type == "dotted_name" and not (
                    mod_node is not None
                    and c.start_byte == mod_node.start_byte
                    and c.end_byte == mod_node.end_byte):
                # `import a.b` binds a; `from m import a` binds a.
                names.append(node_text(src, c).split(".")[0]
                             if node.type == "import_statement"
                             else node_text(src, c))
        return names

    def function_bound_names(func_node: Any,
                             after_pos: Optional[int] = None,
                             nested_nonlocal: bool = False,
                             exempt_declared: bool = True) -> set:
        """Names bound in a function/lambda's own scope.

        Python determines a function's local names statically:
        a name bound anywhere in the body is local throughout
        it, and a closure captures the enclosing function's
        cell, so a rebinding after the closure is created is
        what the closure sees when called.  Both facts need a
        whole-body scan, not just sequential traversal.

        With `after_pos`, only bindings that take effect after
        that byte position count (a binding node containing the
        position, e.g. a `for` target or an assignment whose
        RHS creates the closure, counts: it rebinds on later
        iterations / after the RHS evaluates).  Nested
        function/class bodies are not descended into — their
        bindings are their own scope — except that a nested
        function's `nonlocal` assignments and a nested lambda's
        walrus bindings rebind this function's cell whenever
        they are called, so with `nested_nonlocal` they count
        regardless of position.  Class-body bindings are the
        class namespace, never this function's cell.
        """
        names: set = set()
        exempt: set = set()

        def wanted(node: Any) -> bool:
            return after_pos is None or node.end_byte > after_pos

        def record(node: Any, bound: list) -> None:
            if wanted(node):
                names.update(bound)

        def check_nonlocal(fn: Any) -> None:
            nonlocal_names = set()
            body = fn.child_by_field_name("body")
            stack = [body] if body is not None else []
            while stack:
                cur = stack.pop()
                if cur is not body and cur.type in (
                        "function_definition", "lambda",
                        "class_definition"):
                    continue
                if cur.type == "nonlocal_statement":
                    nonlocal_names.update(
                        node_text(src, c) for c in cur.children
                        if c.type == "identifier")
                stack.extend(cur.children)
            if nonlocal_names:
                names.update(nonlocal_names & function_bound_names(
                    fn, exempt_declared=False))

        def scan(node: Any, in_lambda: bool = False) -> None:
            if node.type in ("function_definition", "lambda",
                             "class_definition"):
                if node.type in ("function_definition",
                                 "class_definition"):
                    name_node = node.child_by_field_name("name")
                    if name_node is not None:
                        record(node, [node_text(src, name_node)])
                if nested_nonlocal:
                    if node.type == "function_definition":
                        check_nonlocal(node)
                    elif node.type == "class_definition":
                        stack = list(node.children)
                        while stack:
                            cur = stack.pop()
                            if cur.type == "function_definition":
                                check_nonlocal(cur)
                            stack.extend(cur.children)
                # Decorators/defaults/bases evaluate in this
                # scope; the body is a nested scope.
                for child in node.children:
                    if child.type != "block":
                        scan(child, in_lambda
                             or node.type == "lambda")
                return
            if node.type == "assignment":
                if node.child_by_field_name("right") is not None:
                    record(node, target_names(
                        node.child_by_field_name("left")))
            elif node.type == "augmented_assignment":
                record(node, target_names(
                    node.child_by_field_name("left")))
            elif node.type == "named_expression":
                name_node = node.child_by_field_name("name")
                if name_node is not None and (
                        in_lambda or wanted(node)):
                    names.add(node_text(src, name_node))
            elif node.type == "delete_statement":
                for child in node.children:
                    record(node, target_names(child))
            elif node.type == "for_statement":
                record(node, target_names(
                    node.child_by_field_name("left")))
            elif node.type == "as_pattern_target":
                record(node, target_names(node))
            elif node.type in ("import_statement",
                               "import_from_statement"):
                bound = import_bound_names(node)
                if bound:
                    record(node, bound)
            elif node.type == "type_alias_statement":
                alias = type_alias_name(node)
                if alias is not None:
                    record(node, [alias])
            elif node.type == "case_clause":
                stack = [c for c in node.children
                         if c.type == "case_pattern"]
                while stack:
                    cur = stack.pop()
                    if cur.type == "identifier":
                        record(node, [node_text(src, cur)])
                    stack.extend(cur.children)
            elif node.type in ("global_statement",
                               "nonlocal_statement"):
                exempt.update(node_text(src, c)
                              for c in node.children
                              if c.type == "identifier")
            for child in node.children:
                scan(child, in_lambda)

        body = func_node.child_by_field_name("body")
        if body is None:
            body = next((c for c in func_node.children
                         if c.type == "block"), None)
        if body is not None:
            if body.type == "block":
                for child in body.children:
                    scan(child)
            else:  # lambda body expression
                scan(body, in_lambda=True)
        if exempt_declared and after_pos is None:
            names -= exempt
        return names

    def header_walrus_names(node: Any) -> set:
        """Walrus names bound when a def/lambda/class header runs.

        Defaults, annotations (parameter and return), class
        bases, and metaclass/other class keyword arguments are
        evaluated in the enclosing scope at definition time, so
        a walrus there rebinds the enclosing receiver name
        (`def g(a=(x := make()))` invalidates `x = Client()`
        evidence for a later `x.send()`), exactly like a plain
        walrus statement.  A nested lambda's defaults are
        evaluated when the lambda is created (also immediate),
        but its body is not; a generator expression's element
        is lazy (only its outermost iterable evaluates now),
        while list/set/dict comprehensions evaluate fully and
        their walrus binds the enclosing scope (PEP 572).
        """
        names: set = set()

        def scan(n: Any) -> None:
            if n.type == "named_expression":
                name_node = n.child_by_field_name("name")
                if name_node is not None:
                    names.add(node_text(src, name_node))
                value = n.child_by_field_name("value")
                if value is not None:
                    scan(value)
                return
            if n.type == "lambda":
                params = next((c for c in n.children if c.type ==
                               "lambda_parameters"), None)
                if params is not None:
                    scan(params)
                return
            if n.type == "generator_expression":
                clause = next((c for c in n.children if c.type ==
                               "for_in_clause"), None)
                if clause is not None:
                    right = clause.child_by_field_name("right")
                    if right is not None:
                        scan(right)
                return
            if n.type in ("function_definition",
                          "class_definition"):
                for child in n.children:
                    if child.type != "block":
                        scan(child)
                return
            for child in n.children:
                scan(child)

        if node.type == "lambda":
            params = next((c for c in node.children if c.type ==
                           "lambda_parameters"), None)
            if params is not None:
                scan(params)
        else:
            for child in node.children:
                if child.type != "block":
                    scan(child)
        return names

    def find_calls(node: Any, container: tuple = (),
                   enclosing: Optional[str] = None,
                   deferred: bool = False,
                   local_types: Optional[dict] = None,
                   in_function: bool = False,
                   class_base: Optional[dict] = None,
                   local_bound: Optional[set] = None,
                   class_base_bound: Optional[set] = None,
                   enclosing_function: Any = None,
                   class_member_info: Optional[dict] = None,
                   decorators: tuple = ()) -> None:
        nonlocal src
        if local_types is None:
            local_types = {}
        if local_bound is None:
            local_bound = set()
        # Names bound in the enclosing function/class scope.
        # collect() registers imports and nested def/class names
        # in scope-blind registries, so without this an
        # `import os as x` / `def x` / `class x` rebinding would
        # still resolve x.send() through the explicit-chain
        # heuristic (os.py::send, mod.py::x.send) instead of
        # recording an unknown receiver.  Module-level bindings
        # are not recorded: they are what the explicit chain and
        # binding-order resolution legitimately resolve through.
        scoped = in_function or class_base is not None
        # Snapshot of the enclosing scope for parts evaluated
        # there (decorators, defaults, annotations, class bases):
        # they do not see the new scope's parameters or receiver.
        outer_types = dict(local_types)
        outer_bound = set(local_bound)
        # The enclosing scope's own dicts: header walrus
        # bindings (see header_walrus_names) rebind there, not
        # in the snapshot copy header children are visited
        # with, so they are merged back after traversal.
        enclosing_types_ref = local_types
        enclosing_bound_ref = local_bound
        if node.type in ("function_definition", "lambda"):
            # Straightforward local assignment to a known
            # constructor is receiver evidence (x = Client();
            # x.run()) and closures inherit it, but parameters
            # shadow outer bindings in every parameter form, and
            # a def binds its own name in the enclosing scope.
            # A method/lambda defined in a class body does not
            # see class-body bindings, so it starts from the
            # pre-class snapshot instead.
            if node.type == "function_definition":
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    local_types.pop(node_text(src, name_node), None)
                    if scoped:
                        local_bound.add(
                            node_text(src, name_node))
            base = class_base if class_base is not None \
                else local_types
            local_types = dict(base)
            base_bound = class_base_bound \
                if class_base_bound is not None else local_bound
            local_bound = set(base_bound)
            params = node.child_by_field_name("parameters")
            if params is None:
                params = next((c for c in node.children
                               if c.type in ("parameters",
                                             "lambda_parameters")),
                              None)
            for nm in param_names(params):
                local_types.pop(nm, None)
                local_bound.add(nm)
            if node.type == "function_definition":
                # A name bound anywhere in this function is
                # local throughout it, so inherited evidence
                # for it is invalid even before the binding
                # statement (`x.send(); x = make()` reads the
                # local, not the enclosing cell).
                for nm in function_bound_names(node):
                    local_types.pop(nm, None)
                    local_bound.add(nm)
            if enclosing_function is not None and local_types:
                # Closure late rebinding: the closure captures
                # the enclosing cell, so a rebinding of the
                # name after the closure is created — anywhere
                # in the enclosing function — is what it sees
                # when called.  Invalidate inherited evidence
                # conservatively rather than attributing the
                # call to the type bound at creation time.
                late = function_bound_names(
                    enclosing_function,
                    after_pos=node.start_byte,
                    nested_nonlocal=True)
                for nm in late & set(local_types):
                    local_types.pop(nm, None)
                    local_bound.add(nm)
            if node.type == "function_definition":
                # A `global x` declaration applies to the whole
                # function: x is the module binding, not the
                # captured cell, even before the statement.
                body = node.child_by_field_name("body")
                stack = [body] if body is not None else []
                while stack:
                    cur = stack.pop()
                    if cur is not body and cur.type in (
                            "function_definition", "lambda",
                            "class_definition"):
                        continue
                    if cur.type == "global_statement":
                        for c in cur.children:
                            if c.type == "identifier":
                                local_types.pop(
                                    node_text(src, c), None)
                                local_bound.add(
                                    node_text(src, c))
                    stack.extend(cur.children)
                if class_member_info is not None and \
                        "staticmethod" not in decorators:
                    # The receiver parameter of a direct method
                    # is ordinary known-receiver evidence for
                    # this class generation, seeded like
                    # `x = Client()` so every rebinding form
                    # (assignment, for, match, walrus,
                    # comprehension target, nested parameter,
                    # closure late rebinding, ...) invalidates
                    # it through the same paths.  A
                    # @staticmethod receiver is just an argument.
                    recv = None
                    if params is not None:
                        for sub in params.children:
                            if sub.type == "identifier":
                                recv = node_text(src, sub)
                                break
                            if sub.type == "typed_parameter":
                                for c in sub.children:
                                    if c.type == "identifier":
                                        recv = node_text(src, c)
                                        break
                                break
                            if sub.type in (
                                    "default_parameter",
                                    "typed_default_parameter"):
                                recv_names = target_names(
                                    sub.child_by_field_name(
                                        "name"))
                                recv = recv_names[0] \
                                    if recv_names else None
                                break
                            if sub.type in (
                                    "list_splat_pattern",
                                    "dictionary_splat_pattern",
                                    "keyword_separator"):
                                break
                    if recv is not None:
                        local_types[recv] = (
                            "__self__", class_member_info)
                        local_bound.add(recv)
            class_base = None
            class_base_bound = None
            if node.type == "function_definition":
                in_function = True
                enclosing_function = node
        elif node.type == "class_definition":
            # The class name binds in the enclosing scope; the
            # class body gets a copy so its assignments neither
            # leak out nor become method-visible evidence.
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                local_types.pop(node_text(src, name_node), None)
                if scoped:
                    local_bound.add(node_text(src, name_node))
            if class_base is None:
                # Methods do not see class-body bindings: they
                # start from this pre-class snapshot of the
                # enclosing function scope.
                class_base = dict(outer_types)
                class_base_bound = set(outer_bound)
            # The class body itself executes in the enclosing
            # scope (including an outer class body, and an
            # enclosing method's receiver).
            local_types = dict(outer_types)
            local_bound = set(outer_bound)
        # Rebinding forms that bind before their body runs:
        # for/comprehension targets are handled at the
        # comprehension (scoped) or here, with/except targets,
        # match captures, global/nonlocal, imports, type alias.
        if node.type == "for_statement":
            for nm in target_names(
                    node.child_by_field_name("left")):
                local_types.pop(nm, None)
                if scoped:
                    local_bound.add(nm)
        elif node.type == "as_pattern_target":
            for nm in target_names(node):
                local_types.pop(nm, None)
                if scoped:
                    local_bound.add(nm)
        elif node.type in ("global_statement",
                           "nonlocal_statement"):
            for c in node.children:
                if c.type == "identifier":
                    # global/nonlocal refer to an outer binding,
                    # they do not bind locally: invalidate the
                    # evidence, but do not mark the name bound.
                    local_types.pop(node_text(src, c), None)
        elif node.type in ("import_statement",
                           "import_from_statement"):
            bound = import_bound_names(node)
            if bound is None:
                local_types.clear()
            else:
                for nm in bound:
                    local_types.pop(nm, None)
                    if scoped:
                        local_bound.add(nm)
        elif node.type == "case_clause":
            # tree-sitter-python exposes the pattern as a
            # case_pattern child, not a "pattern" field; the
            # field lookup silently matched nothing, so match
            # captures never invalidated receiver evidence.
            stack = [c for c in node.children
                     if c.type == "case_pattern"]
            while stack:
                cur = stack.pop()
                if cur.type == "identifier":
                    local_types.pop(node_text(src, cur), None)
                    if scoped:
                        local_bound.add(node_text(src, cur))
                stack.extend(cur.children)
        elif node.type == "type_alias_statement":
            alias = type_alias_name(node)
            if alias is not None:
                local_types.pop(alias, None)
                if scoped:
                    local_bound.add(alias)
        if node.type in ("function_definition", "class_definition"):
            m = re.search(r"(?:def|class)\s+(\w+)", node_text(src, node))
            if m:
                enclosing = ".".join(container + (m.group(1),))
                container = container + (m.group(1),)
        if node.type == "call":
            func_node = node.child_by_field_name("function")
            callee_id = None
            if func_node and func_node.type == "identifier":
                callee = node_text(src, func_node)
                nested = f"{enclosing}.{callee}" if enclosing else None
                if nested and nested in defined.get(callee, []):
                    # Function-local def shadows the module namespace.
                    callee_id = f"{rel_path}::{nested}"
                else:
                    ref = resolve_reference(
                        [callee], node.start_byte, deferred)
                    if ref is _CONDITIONAL:
                        callee_id = _unresolved_target(
                            callee, "ambiguous_symbol")
                    elif ref is not _USE_EXISTING:
                        if ref is None and callee in local_names:
                            # Bound to something with no symbol,
                            # or not yet bound at an immediate
                            # reference (a later def does not
                            # bind an earlier module-level call).
                            callee_id = _unresolved_target(
                                callee, "missing_symbol")
                        else:
                            callee_id = ref
                    elif callee in local_names:
                        # Bare call: prefer a sibling in the caller's
                        # container (minus the enclosing function).
                        callee_id = resolve_bare(callee, container[:-1])
                    elif wildcard_imports:
                        # Possibly bound by `from mod import *`: emit
                        # a placeholder for resolve_wildcard_edges(),
                        # which maps it to a symbol or an unresolved row.
                        callee_id = f"__wildcard__::{callee}"
            elif func_node and func_node.type == "attribute":
                obj_node = func_node.child_by_field_name("object")
                attr_node = func_node.child_by_field_name("attribute")
                callee = node_text(src, attr_node) if attr_node else None
                obj = node_text(src, obj_node) if obj_node else ""
                if callee and obj in local_types:
                    evidence = local_types[obj]
                    if isinstance(evidence, tuple):
                        # Method receiver evidence for this
                        # class generation (see seeding above):
                        # the member must exist in that
                        # generation, not merely somewhere in
                        # the file under the same qualified name.
                        info = evidence[1]
                        member = info["members"].get(callee)
                        if member is not None and member[1]:
                            callee_id = _unresolved_target(
                                f"{obj}.{callee}",
                                "unknown_receiver")
                        elif member is not None:
                            callee_id = (
                                f"{rel_path}::"
                                f"{info['qualified']}.{callee}")
                        else:
                            # Explicit container without the
                            # method (possibly inherited):
                            # recorded missing_symbol, never a
                            # guess at an unrelated unique
                            # definition and never dropped.
                            callee_id = _unresolved_target(
                                f"{obj}.{callee}",
                                "missing_symbol")
                    else:
                        callee_id = resolve_ctor(
                            evidence, callee,
                            node.start_byte, deferred)
                elif callee and obj_node is not None and obj_node.type == "call":
                    # ClassName().method() / mod.A().method() /
                    # B().method(): constructor chain names the container.
                    ctor = obj_node.child_by_field_name("function")
                    if ctor and ctor.type in ("identifier", "attribute") \
                            and node_text(src, ctor).split(".")[0] \
                            in local_bound:
                        # Constructor head is locally bound
                        # (parameter/assignment shadowing the
                        # class/module): unknown receiver.
                        ctor_text = node_text(src, ctor)
                        head = ctor_text.split(".")[0]
                        if callee in local_names \
                                or head in imported_modules \
                                or head in imported_symbols \
                                or head in defined \
                                or head in local_names:
                            callee_id = _unresolved_target(
                                f"{ctor_text}().{callee}",
                                "unknown_receiver")
                    elif ctor and ctor.type in ("identifier", "attribute"):
                        callee_id = resolve_ctor(
                            node_text(src, ctor), callee,
                            node.start_byte, deferred)
                    elif callee in local_names:
                        callee_id = _unresolved_target(
                            callee, "unknown_receiver")
                elif callee and obj_node is not None \
                        and obj_node.type in ("identifier",
                                              "attribute") \
                        and obj.split(".")[0] in local_bound:
                    # The head name is bound in this scope
                    # (parameter, assignment, import, nested
                    # def/class, ...), so it does not name the
                    # module/container the scope-blind registries
                    # would resolve it through, and its type is
                    # not established: unknown receiver.  Record
                    # it when the callee is known in this file or
                    # the head shadows an explicit module /
                    # container / import (`os = make();
                    # os.getcwd()`), rather than dropping the
                    # shadowed reference silently.
                    head = obj.split(".")[0]
                    if callee in local_names \
                            or head in ("self", "cls") \
                            or head in imported_modules \
                            or head in imported_symbols \
                            or head in defined \
                            or head in local_names:
                        callee_id = _unresolved_target(
                            f"{obj}.{callee}", "unknown_receiver")
                elif callee:
                    # mod.run() / mod.A.run() / B.run() / ClassName.run():
                    # the object chain names module/container explicitly.
                    ref = _USE_EXISTING
                    if obj_node is not None and obj_node.type in (
                            "identifier", "attribute"):
                        ref = resolve_reference(
                            obj.split(".") + [callee],
                            node.start_byte, deferred,
                            require_head_binding=True)
                    if ref is not _USE_EXISTING:
                        if ref is None or ref is _CONDITIONAL:
                            # Module-level binding order binds
                            # the head to something with no
                            # symbol (assignment/type alias/
                            # match capture shadowing a module
                            # or class): unknown receiver,
                            # recorded rather than dropped.
                            callee_id = _unresolved_target(
                                f"{obj}.{callee}",
                                "unknown_receiver")
                        else:
                            callee_id = ref
                    else:
                        handled, callee_id = resolve_explicit_chain(
                            obj, callee)
                        if not handled and callee in local_names:
                            # obj.method() with unknown receiver
                            # type: a unique same-named definition
                            # is not evidence — recorded
                            # unknown_receiver, never guessed.
                            raw = (f"{obj}.{callee}" if obj_node is not None
                                   and obj_node.type in (
                                       "identifier", "attribute")
                                   else callee)
                            callee_id = _unresolved_target(
                                raw, "unknown_receiver")
                        elif not handled and wildcard_imports and \
                                obj_node is not None and \
                                obj_node.type in ("identifier",
                                                  "attribute"):
                            # Widget.run() with Widget from `import *`;
                            # unresolved unless Widget is actually
                            # exported by a wildcard target.
                            callee_id = f"__wildcard__::{obj}.{callee}"
            if callee_id:
                caller_id = f"{rel_path}::{enclosing}" if enclosing else f"{rel_path}::{MODULE_SENTINEL}"
                edges.append((caller_id, callee_id, "calls"))
        # Comprehension targets are scoped to the comprehension:
        # pop them inside, restore outer evidence afterwards
        # (walrus bindings to other names still merge out).
        scoped_inner = None
        scoped_declared: set = set()
        child_types = local_types
        child_bound = local_bound
        scoped_bound = None
        if node.type in ("list_comprehension", "set_comprehension",
                         "dictionary_comprehension",
                         "generator_expression"):
            for c in node.children:
                if c.type == "for_in_clause":
                    scoped_declared.update(target_names(
                        c.child_by_field_name("left")))
            scoped_inner = dict(local_types)
            for nm in scoped_declared:
                scoped_inner.pop(nm, None)
            child_types = scoped_inner
            scoped_bound = set(local_bound) | scoped_declared
            child_bound = scoped_bound
        for child in node.children:
            child_deferred = deferred
            if node.type == "function_definition":
                child_deferred = True if child.type == "block" \
                    else deferred
            elif node.type == "lambda" and \
                    child.type != "lambda_parameters":
                child_deferred = True
            # Direct class-body members carry the class
            # generation (for receiver seeding); conditional
            # blocks in the class body pass it through, as does
            # a decorated definition.  Everything else clears it.
            child_member_info = None
            child_decorators: tuple = ()
            if node.type == "class_definition" and \
                    child.type == "block":
                child_member_info = def_info_by_node.get(node.id)
            elif class_member_info is not None and node.type in (
                    "block", "if_statement", "try_statement",
                    "for_statement", "while_statement",
                    "with_statement", "match_statement",
                    "elif_clause", "else_clause", "except_clause",
                    "finally_clause", "case_clause"):
                child_member_info = class_member_info
            elif node.type == "decorated_definition":
                child_member_info = class_member_info
                names = []
                for c in node.children:
                    if c.type == "decorator":
                        for sub in c.children:
                            if sub.type in ("identifier",
                                            "attribute"):
                                names.append(node_text(
                                    src, sub).split(".")[-1])
                child_decorators = tuple(names)
            # Decorators/defaults/annotations and class
            # bases/keywords evaluate in the enclosing scope,
            # not the new scope: a default referencing `self`
            # or `x` sees the outer binding.
            use_outer = (
                (node.type in ("function_definition", "lambda")
                 and child.type != "block"
                 and not (node.type == "lambda"
                          and child.type != "lambda_parameters"))
                or (node.type == "class_definition"
                    and child.type != "block"))
            find_calls(child, container, enclosing,
                       child_deferred,
                       outer_types if use_outer else child_types,
                       in_function,
                       class_base,
                       outer_bound if use_outer else child_bound,
                       class_base_bound,
                       enclosing_function,
                       child_member_info, child_decorators)
        if scoped_inner is not None:
            _merge_scoped_types(local_types, scoped_inner,
                                scoped_declared)
            if scoped and scoped_bound is not None:
                # Walrus bindings merge out of a comprehension;
                # its targets do not.
                local_bound |= scoped_bound - scoped_declared
        if node.type in ("function_definition", "lambda",
                         "class_definition"):
            # Immediately-evaluated header walrus (defaults,
            # annotations, bases, metaclass kwargs) rebinds in
            # the enclosing scope: invalidate its receiver
            # evidence there.  Header children were visited
            # with a snapshot copy, so without this merge the
            # invalidation was discarded and a later x.send()
            # kept the stale known-receiver edge.
            for nm in header_walrus_names(node):
                enclosing_types_ref.pop(nm, None)
                if scoped:
                    enclosing_bound_ref.add(nm)
        # Rebinding forms that take effect after their RHS:
        # assignment (incl. tuple/list/starred unpacking),
        # augmented assignment, walrus, del.
        if node.type == "assignment" and \
                (in_function or class_base is not None):
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is not None and left.type == "identifier" \
                    and right is not None:
                # `x: int` without a value does not bind, so it
                # neither establishes nor invalidates evidence.
                var = node_text(src, left)
                ctor_text = None
                if right is not None and right.type == "call":
                    ctor = right.child_by_field_name("function")
                    if ctor is not None and ctor.type in (
                            "identifier", "attribute"):
                        ctor_text = node_text(src, ctor)
                head = ctor_text.split(".")[0] if ctor_text else None
                if ctor_text and head not in local_bound and (
                        head in imported_symbols
                        or head in imported_modules
                        or ctor_text in defined_classes
                        or head in defined_classes
                        or wildcard_imports):
                    local_types[var] = ctor_text
                else:
                    # Reassignment to anything else invalidates
                    # the known-constructor evidence.
                    local_types.pop(var, None)
                if right is not None:
                    # `x: int` without a value does not bind.
                    local_bound.add(var)
            elif left is not None:
                for nm in target_names(left):
                    local_types.pop(nm, None)
                    local_bound.add(nm)
        elif node.type == "augmented_assignment":
            for nm in target_names(
                    node.child_by_field_name("left")):
                local_types.pop(nm, None)
                if scoped:
                    local_bound.add(nm)
        elif node.type == "named_expression":
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                local_types.pop(node_text(src, name_node), None)
                if scoped:
                    local_bound.add(node_text(src, name_node))
        elif node.type == "delete_statement":
            for c in node.children:
                for nm in target_names(c):
                    local_types.pop(nm, None)
                    if scoped:
                        # Deleted names must not fall back to
                        # the module/container registries.
                        local_bound.add(nm)

    find_calls(tree.root_node)

    # Class hierarchy edges.  Base expressions come from the AST
    # superclass list (see collect): bare names, attribute chains
    # (mod.Base), and subscript heads (Generic[T] -> Generic).
    _builtin_bases = ("object", "str", "int", "float", "list", "dict",
                      "set", "tuple", "bool", "type", "Exception",
                      "BaseException")
    for child_name, base_exprs in class_parents.items():
        for expr, pos, base_deferred, base_container in base_exprs:
            parent_id = None
            nested = ".".join(base_container + (expr,)) \
                if base_container and "." not in expr else None
            if nested and nested in defined.get(expr, []):
                parent_id = f"{rel_path}::{nested}"
            else:
                ref = resolve_reference(
                    expr.split("."), pos, base_deferred)
                if ref is _CONDITIONAL:
                    parent_id = _unresolved_target(
                        expr, "ambiguous_symbol")
                elif ref is not _USE_EXISTING:
                    if ref is None:
                        # Bound to something with no symbol, or
                        # not yet bound when the class statement
                        # executes (a later definition does not
                        # bind an earlier base).
                        parent_id = _unresolved_target(
                            expr, "missing_symbol")
                    else:
                        parent_id = ref
                elif "." in expr:
                    chain, _, last = expr.rpartition(".")
                    handled, parent_id = resolve_explicit_chain(
                        chain, last)
                    if not handled and wildcard_imports:
                        parent_id = f"__wildcard__::{expr}"
                    # An explicit chain naming no known
                    # module/container (external.Base) is
                    # unresolved: no fabricated edge.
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

    symbols.append((f"{rel_path}::{MODULE_SENTINEL}", MODULE_SENTINEL, "file", rel_path, 1, code.count("\n") + 1))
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
    # Namespace imports from relative/import-mapped specifiers:
    # local name -> target file, so `import * as utils from
    # "./utils.js"; utils.compute()` resolves into that file and
    # the namespace name shadows any same-named local container.
    namespace_imports: dict[str, str] = {}
    # bare name -> [qualified names], e.g. "run" -> ["A.run", "B.run"].
    # IDs are file::Container.name so same-named methods stay distinct.
    defined: dict[str, list[str]] = {}
    defined_classes: set[str] = set()
    # class node id -> {qualified or None, static, instance,
    # inner_name}: one class generation, so a class expression's
    # inner name and its methods' `this` resolve against that
    # generation, not a same-named outer class.
    class_info_by_node: dict[int, dict] = {}
    # Addressable (program-top-level or namespace-top-level)
    # class generations by qualified name, in execution order:
    # qualified -> [{info or None, effective, seq, id}].  Member
    # kinds are per generation, never file-global by name: a
    # block-scoped, function-local, or differently-namespaced
    # same-named class must not pollute the exported/top-level
    # class's static/instance sets, and a later top-level
    # generation (`var Widget = class {...}` again, or a
    # reassignment to a non-class, recorded as info=None)
    # replaces the earlier one for cross-file and deferred
    # same-file resolution, while an immediate same-file use
    # sees the generation effective at its position.
    top_generations: dict[str, list[dict]] = {}
    generation_list: list[dict] = []

    def register_generation(qualified: str,
                            info: Optional[dict],
                            effective: int) -> dict:
        gen = {"qualified": qualified, "info": info,
               "effective": effective,
               "seq": len(generation_list),
               "id": len(generation_list)}
        generation_list.append(gen)
        top_generations.setdefault(qualified, []).append(gen)
        return gen

    def pattern_names(n: Any) -> list:
        # Every name bound by a parameter/declaration/assignment
        # pattern: plain, defaulted, rest, object/array
        # destructuring (incl. renamed and nested), and TS
        # required/optional parameters.
        if n is None:
            return []
        if n.type in ("identifier",
                      "shorthand_property_identifier_pattern"):
            return [node_text(src, n)]
        if n.type == "pair_pattern":
            return pattern_names(n.child_by_field_name("value"))
        if n.type in ("assignment_pattern",
                      "object_assignment_pattern"):
            return pattern_names(n.child_by_field_name("left"))
        if n.type in ("required_parameter", "optional_parameter"):
            pat = n.child_by_field_name("pattern")
            if pat is None:
                pat = next((c for c in n.children if c.type in (
                    "identifier", "object_pattern", "array_pattern",
                    "rest_pattern")), None)
            return pattern_names(pat)
        if n.type in ("object_pattern", "array_pattern",
                      "rest_pattern", "formal_parameters"):
            names = []
            for c in n.children:
                names.extend(pattern_names(c))
            return names
        return []

    def namespace_parts(node: Any) -> Optional[tuple]:
        # `namespace N` / `namespace A.B` / `module M`: the
        # addressable container path.  `declare module 'x'`
        # (string name) is not an addressable container in
        # this file, so its classes are not top generations.
        name_node = node.child_by_field_name("name")
        if name_node is None:
            name_node = next((c for c in node.children if c.type
                              in ("identifier",
                                  "nested_identifier")), None)
        if name_node is None or name_node.type not in (
                "identifier", "nested_identifier"):
            return None
        return tuple(node_text(src, name_node).split("."))

    # Constant string keys: `const k = 'f'; {[k]: arrow}`,
    # {[`f`]: arrow}, o[k]() and const {[k]: g} = o all name
    # the member `f`.  Only a `const` binding with a literal
    # (or concatenation/template of literals and other such
    # consts) folds, and only when every const declaration
    # of the name in the file agrees; anything else is a
    # dynamic computed key, tracked conservatively below.
    _const_string_values: dict[str, set] = {}

    def _literal_string(node: Any) -> Optional[str]:
        if node is None:
            return None
        if node.type == "string":
            text = node_text(src, node)
            if len(text) >= 2 and text[0] in "\"'":
                body = text[1:-1]
                for esc, ch in (("\\'", "'"), ('\\"', '"'),
                                ("\\\\", "\\"), ("\\n", "\n"),
                                ("\\t", "\t"), ("\\r", "\r")):
                    body = body.replace(esc, ch)
                return body
            return None
        if node.type == "template_string" and not any(
                c.type == "template_substitution"
                for c in node.children):
            text = node_text(src, node)
            return text[1:-1] if len(text) >= 2 else None
        return None

    def _const_string_expr(node: Any,
                           seen: tuple = ()) -> Optional[str]:
        if node is None:
            return None
        literal = _literal_string(node)
        if literal is not None:
            return literal
        if node.type == "identifier":
            name = node_text(src, node)
            values = _const_string_values.get(name, set())
            return next(iter(values)) \
                if len(values) == 1 else None
        if node.type in ("parenthesized_expression",
                         "as_expression",
                         "satisfies_expression",
                         "non_null_expression"):
            inner = [c for c in node.children
                     if c.type not in ("(", ")", "as",
                                       "satisfies", "!")]
            return _const_string_expr(
                inner[0], seen) if inner else None
        if node.type == "binary_expression" and any(
                c.type == "+" for c in node.children):
            parts = [c for c in node.children if c.type != "+"]
            if len(parts) == 2:
                left = _const_string_expr(parts[0], seen)
                right = _const_string_expr(parts[1], seen)
                if left is not None and right is not None:
                    return left + right
            return None
        if node.type == "template_string":
            out = []
            for child in node.children:
                if child.type == "string_fragment":
                    out.append(node_text(src, child))
                elif child.type == "template_substitution":
                    inner = [c for c in child.children
                             if c.type not in ("${", "}")]
                    value = _const_string_expr(
                        inner[0], seen) if inner else None
                    if value is None:
                        return None
                    out.append(value)
            return "".join(out)
        return None

    _stack = [tree.root_node]
    while _stack:
        _node = _stack.pop()
        _stack.extend(_node.children)
        if _node.type == "lexical_declaration" and any(
                c.type == "const" for c in _node.children):
            for _decl in _node.children:
                if _decl.type != "variable_declarator":
                    continue
                _name = _decl.child_by_field_name("name")
                _value = _decl.child_by_field_name("value")
                if _name is not None \
                        and _name.type == "identifier" \
                        and _value is not None:
                    _folded = _const_string_expr(_value)
                    if _folded is not None:
                        _const_string_values.setdefault(
                            node_text(src, _name),
                            set()).add(_folded)
    # Second pass: const k = otherConst folds once the
    # literal const is known (order-independent).
    _stack = [tree.root_node]
    while _stack:
        _node = _stack.pop()
        _stack.extend(_node.children)
        if _node.type == "lexical_declaration" and any(
                c.type == "const" for c in _node.children):
            for _decl in _node.children:
                if _decl.type != "variable_declarator":
                    continue
                _name = _decl.child_by_field_name("name")
                _value = _decl.child_by_field_name("value")
                if _name is not None \
                        and _name.type == "identifier" \
                        and _value is not None:
                    _folded = _const_string_expr(_value)
                    if _folded is not None:
                        _const_string_values.setdefault(
                            node_text(src, _name),
                            set()).add(_folded)

    def _key_name(node: Any) -> Optional[str]:
        """Static member key, or None for a dynamic computed
        key.  Plain, quoted, numeric, and constant-folded
        computed keys (`f`, 'f', ['f'], [`f`], [k] with
        const k = 'f', [Symbol.iterator]) fold; a truly
        dynamic computed key returns None so callers bind
        the member under a wildcard / record the member
        call unresolved instead of inventing a name."""
        if node is None:
            return None
        if node.type == "computed_property_name":
            inner = [c for c in node.children
                     if c.type not in ("[", "]")]
            if not inner:
                return None
            folded = _const_string_expr(inner[0])
            if folded is not None:
                return folded
            if inner[0].type == "member_expression":
                # [Symbol.iterator] and friends keep their
                # dotted spelling as the key.
                return node_text(src, inner[0])
            if inner[0].type == "number":
                return node_text(src, inner[0])
            return None
        if node.type in ("string", "template_string"):
            return _literal_string(node)
        if node.type in ("property_identifier", "identifier",
                         "private_property_identifier",
                         "number"):
            return node_text(src, node)
        return None

    def _prop_name(node: Any) -> Optional[str]:
        """Member/subscript property key, or None when the
        subscript key is dynamic (`o[dyn]`)."""
        if node is None:
            return None
        if node.type == "member_expression":
            prop = node.child_by_field_name("property")
            return node_text(src, prop) \
                if prop is not None else None
        if node.type == "subscript_expression":
            index = node.child_by_field_name("index")
            if index is None:
                return None
            folded = _const_string_expr(index)
            if folded is not None:
                return folded
            if index.type == "number":
                return node_text(src, index)
            return None
        return None

    def _member_path_text(node: Any) -> Optional[str]:
        if node is None:
            return None
        if node.type in ("identifier",
                         "shorthand_property_identifier"):
            return node_text(src, node)
        if node.type in ("member_expression",
                         "subscript_expression"):
            base = _member_path_text(
                node.child_by_field_name("object"))
            prop = _prop_name(node)
            if base is not None and prop is not None:
                return f"{base}.{prop}"
            return None
        if node.type == "parenthesized_expression":
            inner = [c for c in node.children
                     if c.type not in ("(", ")")]
            return _member_path_text(inner[0]) \
                if inner else None
        return None

    def _has_dynamic_key(node: Any) -> bool:
        # Object/class literal with a computed key that does
        # not constant-fold: a member call on it may name
        # any of its members.
        if node is None:
            return False
        children = node.children
        if node.type == "class":
            body = next((c for c in children
                         if c.type == "class_body"), None)
            children = body.children if body is not None \
                else []
        for child in children:
            if child.type == "pair":
                if _key_name(child.child_by_field_name(
                        "key")) is None:
                    return True
            elif child.type in ("method_definition",
                                "field_definition",
                                "public_field_definition"):
                name_node = child.child_by_field_name("name")
                if name_node is not None and _key_name(
                        name_node) is None:
                    return True
        return False

    # Paths of stored containers with a dynamic computed
    # key member: `o.f()` on one is recorded unresolved
    # (unknown_receiver), never dropped or guessed.
    dynamic_key_containers: set[str] = set()

    # Deepest member/pattern path spelled in the file.
    # Copy/alias propagation is capped a margin beyond it:
    # no textual access can name a deeper copied member, so
    # the cap cannot silently drop a binding a call site
    # could reach (cyclic containers still terminate).
    _max_path_depth = 4
    _stack = [(tree.root_node, 0)]
    while _stack:
        _node, _depth = _stack.pop()
        if _node.type in ("member_expression",
                          "subscript_expression"):
            _depth += 1
            _max_path_depth = max(_max_path_depth, _depth)
        elif _node.type in ("object_pattern",
                            "array_pattern", "object",
                            "array"):
            _depth += 1
            _max_path_depth = max(_max_path_depth, _depth)
        for _child in _node.children:
            _stack.append((_child, _depth))
    _copy_depth_cap = _max_path_depth + 8

    def destructured_values(name_node: Any,
                            val_node: Any) -> dict:
        # name -> value node for simple array/object
        # destructuring of a literal: const [f] = [arrow],
        # const {f: g} = {f: arrow}.
        out: dict[str, Any] = {}
        if name_node is None or val_node is None:
            return out
        if name_node.type == "array_pattern" \
                and val_node.type == "array":
            pats = [c for c in name_node.children
                    if c.type not in ("[", "]", ",")]
            elems = [c for c in val_node.children
                     if c.type not in ("[", "]", ",")]
            for pat, elem in zip(pats, elems):
                for nm in pattern_names(pat):
                    out[nm] = elem
        elif name_node.type == "object_pattern" \
                and val_node.type == "object":
            pairs = {}
            for pair in val_node.children:
                if pair.type == "pair":
                    key = _key_name(
                        pair.child_by_field_name("key"))
                    if key is not None:
                        pairs[key] = pair.child_by_field_name(
                            "value")
            for pat in name_node.children:
                if pat.type == "pair_pattern":
                    key = _key_name(
                        pat.child_by_field_name("key"))
                    if key is not None:
                        for nm in pattern_names(
                                pat.child_by_field_name(
                                    "value")):
                            out[nm] = pairs.get(key)
                elif pat.type == \
                        "shorthand_property_identifier_pattern":
                    nm = node_text(src, pat)
                    out[nm] = pairs.get(nm)
        return out

    def collect(node: Any, container: tuple = (),
                parent_class_info: Optional[dict] = None,
                qualified_hint: Optional[str] = None,
                is_top_decl: bool = False,
                namespace_body: bool = False,
                hint_top: bool = False,
                hint_effective: Optional[int] = None,
                hint_info: Optional[dict] = None,
                decl_kind: Optional[str] = None) -> None:
        nonlocal src
        child_container = container
        if node.type in ("internal_module", "module"):
            parts = namespace_parts(node)
            if parts:
                child_container = container + parts
                local_names.add(parts[0])
                defined.setdefault(parts[0], []).append(
                    ".".join(child_container))
        elif node.type in ("function_declaration",
                           "generator_function_declaration",
                           "class_declaration",
                           "abstract_class_declaration"):
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                qualified = ".".join(container + (name,))
                child_container = container + (name,)
                local_names.add(name)
                defined.setdefault(name, []).append(qualified)
                kind = "class" if node.type in (
                    "class_declaration",
                    "abstract_class_declaration") else "function"
                if kind == "class":
                    defined_classes.add(qualified)
                    info = {
                        "qualified": qualified, "static": set(),
                        "instance": set(), "inner_name": name}
                    class_info_by_node[node.id] = info
                    if is_top_decl:
                        register_generation(
                            qualified, info, node.end_byte)
                elif is_top_decl:
                    # A top-level function declaration is
                    # hoisted initialized (effective 0), so a
                    # later `var Widget = class {...}`
                    # assignment generation replaces it, and
                    # it alone is not a class generation.
                    register_generation(qualified, None, 0)
                symbols.append((f"{rel_path}::{qualified}", name, kind, rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "class":
            # Class expression: the inner name binds only inside
            # the class body and shadows any outer same-named
            # binding there.  The qualified name is known only
            # when bound by a variable declarator.
            name_node = node.child_by_field_name("name")
            inner_name = node_text(src, name_node) \
                if name_node else None
            if inner_name:
                local_names.add(inner_name)
            if qualified_hint is not None:
                defined_classes.add(qualified_hint)
            info = hint_info if hint_info is not None else {
                "qualified": qualified_hint, "static": set(),
                "instance": set(), "inner_name": inner_name}
            info["inner_name"] = inner_name
            class_info_by_node[node.id] = info
            if hint_top and qualified_hint is not None \
                    and hint_info is None:
                register_generation(
                    qualified_hint, info,
                    hint_effective if hint_effective is not None
                    else node.end_byte)
        elif node.type in ("method_definition",
                           "method_signature",
                           "abstract_method_signature",
                           "field_definition",
                           "public_field_definition"):
            # Callable class members: methods, TS signatures,
            # and arrow/function fields (`static stat =
            # () => ...` is a static member, `send = () =>
            # ...` an instance member).  A non-callable field
            # is not a callable member.  Members are recorded
            # only on their own class generation's info; the
            # generation registry decides whether that
            # generation is the addressable top-level one.
            name_node = node.child_by_field_name("name")
            if name_node is None:
                name_node = next((c for c in node.children
                                  if c.type in (
                                      "property_identifier",
                                      "private_property_identifier",
                                      "identifier")), None)
            val_node = node.child_by_field_name("value")
            callable_field = node.type not in (
                "field_definition",
                "public_field_definition") or (
                    val_node is not None and val_node.type in (
                        "arrow_function", "function_expression",
                        "generator_function"))
            member_name = _key_name(name_node) \
                if name_node is not None else None
            if name_node and member_name is not None \
                    and parent_class_info is not None \
                    and callable_field:
                name = member_name
                qualified = ".".join(container + (name,))
                child_container = container + (name,)
                local_names.add(name)
                defined.setdefault(name, []).append(qualified)
                kind = "static" if any(
                    c.type == "static"
                    for c in node.children) else "instance"
                parent_class_info[kind].add(name)
                symbols.append((f"{rel_path}::{qualified}", name, "method", rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
            elif name_node and member_name is not None \
                    and node.type == "method_definition":
                # Object-literal method: no class generation.
                name = member_name
                qualified = ".".join(container + (name,))
                child_container = container + (name,)
                local_names.add(name)
                defined.setdefault(name, []).append(qualified)
                symbols.append((f"{rel_path}::{qualified}", name, "method", rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if name_node and val_node and val_node.type in ("arrow_function", "function_expression", "generator_function", "class") \
                    and name_node.type == "identifier":
                name = node_text(src, name_node)
                qualified = ".".join(container + (name,))
                child_container = container + (name,)
                local_names.add(name)
                defined.setdefault(name, []).append(qualified)
                kind = "class" if val_node.type == "class" else "function"
                symbols.append((f"{rel_path}::{qualified}", name, kind, rel_path,
                                node.start_point[0] + 1, node.end_point[0] + 1))
                if is_top_decl and kind != "class":
                    register_generation(
                        qualified, None, node.end_byte)
            elif is_top_decl and name_node is not None:
                # A top-level (re)binding to a non-class (or a
                # lexical binding with no initializer yet, or
                # a destructured name) replaces any earlier
                # class generation of that name with an
                # unknown one.  `var Widget;` alone does not
                # overwrite an existing binding.  An alias to
                # an already-seen top-level class generation
                # (`const Gadget = Widget`) keeps its kinds.
                if val_node is not None or decl_kind == "lexical":
                    alias_info = None
                    if val_node is not None and val_node.type in (
                            "identifier", "member_expression"):
                        gens = top_generations.get(
                            node_text(src, val_node))
                        if gens and gens[-1]["info"] is not None:
                            alias_info = gens[-1]["info"]
                    for nm in pattern_names(name_node):
                        qualified = ".".join(container + (nm,))
                        local_names.add(nm)
                        if alias_info is not None and \
                                name_node.type == "identifier":
                            defined.setdefault(nm, []).append(
                                qualified)
                            defined_classes.add(qualified)
                            symbols.append((
                                f"{rel_path}::{qualified}", nm,
                                "class", rel_path,
                                node.start_point[0] + 1,
                                node.end_point[0] + 1))
                            register_generation(
                                qualified, alias_info,
                                node.end_byte)
                        else:
                            register_generation(
                                qualified, None, node.end_byte)
                    for nm, elem in destructured_values(
                            name_node, val_node).items():
                        if elem is not None and elem.type in (
                                "arrow_function",
                                "function_expression",
                                "generator_function", "class"):
                            qualified = ".".join(
                                container + (nm,))
                            local_names.add(nm)
                            defined.setdefault(nm, []).append(
                                qualified)
                            if elem.type == "class":
                                defined_classes.add(qualified)
                            symbols.append((
                                f"{rel_path}::{qualified}", nm,
                                "class" if elem.type == "class"
                                else "function", rel_path,
                                node.start_point[0] + 1,
                                node.end_point[0] + 1))
            elif name_node is not None:
                for nm, elem in destructured_values(
                        name_node, val_node).items():
                    if elem is not None and elem.type in (
                            "arrow_function",
                            "function_expression",
                            "generator_function", "class"):
                        qualified = ".".join(container + (nm,))
                        local_names.add(nm)
                        defined.setdefault(nm, []).append(
                            qualified)
                        if elem.type == "class":
                            defined_classes.add(qualified)
                        symbols.append((
                            f"{rel_path}::{qualified}", nm,
                            "class" if elem.type == "class"
                            else "function", rel_path,
                            node.start_point[0] + 1,
                            node.end_point[0] + 1))
        elif node.type in ("assignment_expression",
                           "augmented_assignment_expression") \
                and is_top_decl:
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is not None and left.type in (
                    "identifier", "member_expression",
                    "subscript_expression") \
                    and _member_path_text(left) is not None:
                qualified = _member_path_text(left) \
                    if left.type != "identifier" else \
                    ".".join(container + (node_text(src, left),))
                logical = node.type == \
                    "augmented_assignment_expression" and any(
                        c.type in ("||=", "??=", "&&=")
                        for c in node.children)
                if right is not None and right.type == "class" \
                        and (node.type == "assignment_expression"
                             or logical):
                    pass  # registered via the class hint below
                elif right is not None and right.type in (
                        "arrow_function", "function_expression",
                        "generator_function") \
                        and (node.type == "assignment_expression"
                             or logical):
                    name = qualified.split(".")[-1]
                    local_names.add(name)
                    defined.setdefault(name, []).append(
                        qualified)
                    symbols.append((
                        f"{rel_path}::{qualified}", name,
                        "function", rel_path,
                        node.start_point[0] + 1,
                        node.end_point[0] + 1))
                    register_generation(
                        qualified, None, node.end_byte)
                elif right is not None and right.type in (
                        "identifier", "member_expression",
                        "subscript_expression") \
                        and node.type == "assignment_expression":
                    gens = top_generations.get(
                        _member_path_text(right) or "")
                    if gens and gens[-1]["info"] is not None:
                        defined_classes.add(qualified)
                        register_generation(
                            qualified, gens[-1]["info"],
                            node.end_byte)
                    else:
                        register_generation(
                            qualified, None, node.end_byte)
                else:
                    register_generation(
                        qualified, None, node.end_byte)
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
                    elif n.type == "namespace_import":
                        for sub in n.children:
                            if sub.type == "identifier":
                                name = node_text(src, sub)
                                local_names.add(name)
                                if target_file is None:
                                    # import * as React from
                                    # 'react': external namespace.
                                    external_names.add(name)
                                else:
                                    namespace_imports[name] = \
                                        target_file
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
            child_parent = None
            child_hint = None
            child_hint_top = False
            child_hint_effective = None
            child_hint_info = None
            child_is_top = False
            child_namespace_body = False
            child_decl_kind = None
            child_cont = child_container
            # Addressable-declaration scope propagates only
            # through program statements, export/ambient
            # wrappers, declaration wrappers, a namespace
            # body, and a top-level expression statement
            # (assignment generations).  A plain block, a
            # function/method body, a class body, or a
            # `declare module 'x'` body breaks it, so classes
            # there are not top-level generations.
            if node.type == "program":
                child_is_top = True
            elif node.type in ("export_statement",
                               "ambient_declaration",
                               "expression_statement",
                               "sequence_expression",
                               "assignment_expression"):
                child_is_top = is_top_decl
            elif node.type in ("lexical_declaration",
                               "variable_declaration"):
                child_is_top = is_top_decl
                child_decl_kind = "lexical" if node.type == \
                    "lexical_declaration" else "var"
            elif node.type == "statement_block" \
                    and namespace_body:
                child_is_top = True
            elif node.type in ("internal_module", "module") \
                    and is_top_decl \
                    and namespace_parts(node) \
                    and child.type == "statement_block":
                child_namespace_body = True
            if node.type in ("class_declaration",
                             "abstract_class_declaration",
                             "class") and \
                    child.type == "class_body":
                child_parent = class_info_by_node.get(node.id)
            elif node.type == "class_body":
                child_parent = parent_class_info
            if node.type == "variable_declarator":
                name_node = node.child_by_field_name("name")
                val_node = node.child_by_field_name("value")
                if val_node is not None \
                        and child.id == val_node.id \
                        and val_node.type == "class" \
                        and name_node is not None \
                        and name_node.type == "identifier":
                    child_hint = ".".join(
                        container
                        + (node_text(src, name_node),))
                    if is_top_decl:
                        child_hint_top = True
                        child_hint_effective = node.end_byte
                        child_hint_info = {
                            "qualified": child_hint,
                            "static": set(), "instance": set(),
                            "inner_name": None}
                        register_generation(
                            child_hint, child_hint_info,
                            node.end_byte)
            elif node.type in ("assignment_expression",
                               "augmented_assignment_expression") \
                    and is_top_decl:
                left = node.child_by_field_name("left")
                right = node.child_by_field_name("right")
                if right is not None \
                        and child.id == right.id \
                        and right.type == "class" \
                        and (node.type == "assignment_expression"
                             or any(c.type in (
                                 "||=", "??=", "&&=")
                                 for c in node.children)) \
                        and left is not None and left.type in (
                            "identifier", "member_expression",
                            "subscript_expression") \
                        and _member_path_text(left) is not None:
                    child_hint = _member_path_text(left) \
                        if left.type != "identifier" \
                        else ".".join(
                            container
                            + (node_text(src, left),))
                    child_cont = tuple(child_hint.split("."))
                    child_hint_top = True
                    child_hint_effective = node.end_byte
                    child_hint_info = {
                        "qualified": child_hint,
                        "static": set(), "instance": set(),
                        "inner_name": None}
                    register_generation(
                        child_hint, child_hint_info,
                        node.end_byte)
                    defined_classes.add(child_hint)
                    local_names.add(
                        child_hint.split(".")[-1])
                    defined.setdefault(
                        child_hint.split(".")[-1], []).append(
                            child_hint)
                    symbols.append((
                        f"{rel_path}::{child_hint}",
                        child_hint.split(".")[-1], "class",
                        rel_path, node.start_point[0] + 1,
                        node.end_point[0] + 1))
            elif node.type == "export_statement" \
                    and is_top_decl \
                    and child.type == "class" \
                    and any(c.type == "default"
                            for c in node.children):
                # Anonymous default-export class generation.
                child_hint = ".".join(container + ("default",))
                child_cont = container + ("default",)
                child_hint_top = True
                child_hint_effective = node.end_byte
                local_names.add("default")
                defined.setdefault("default", []).append(
                    child_hint)
                symbols.append((
                    f"{rel_path}::{child_hint}", "default",
                    "class", rel_path,
                    node.start_point[0] + 1,
                    node.end_point[0] + 1))
            collect(child, child_cont, child_parent,
                    child_hint, child_is_top,
                    child_namespace_body, child_hint_top,
                    child_hint_effective, child_hint_info,
                    child_decl_kind)

    collect(tree.root_node)
    for gens in top_generations.values():
        gens.sort(key=lambda g: (g["effective"], g["seq"]))
    # Final addressable generation per qualified class name,
    # for cross-file kind checks: qualified -> (static member
    # names, instance member names), or None when the final
    # top-level binding is not a known class generation.
    _JS_MEMBER_KINDS[rel_path] = {
        qualified: (
            (set(gens[-1]["info"]["static"]),
             set(gens[-1]["info"]["instance"]),
             gens[-1]["info"].get("qualified") or qualified)
            if gens[-1]["info"] is not None else None)
        for qualified, gens in top_generations.items()}

    def generation_at(qualified: str,
                      pos: Optional[int]) -> Optional[dict]:
        # Generation effective at byte pos (None = final,
        # i.e. after module evaluation, for deferred uses).
        gens = top_generations.get(qualified)
        if not gens:
            return None
        if pos is None:
            return gens[-1]
        chosen = None
        for gen in gens:
            if gen["effective"] <= pos and (
                    chosen is None or (
                        gen["effective"], gen["seq"]) >= (
                            chosen["effective"],
                            chosen["seq"])):
                chosen = gen
        return chosen

    def has_member(qualified: str, member: str, kind: str,
                   pos: Optional[int]) -> bool:
        gen = generation_at(qualified, pos)
        return bool(gen and gen["info"] is not None
                    and member in gen["info"][kind])

    def member_target(qualified: str, member: str,
                      pos: Optional[int]) -> str:
        # Symbol qualified name for a member of the
        # generation effective here; an alias generation
        # (`const B = A`) shares A's info, so the target is
        # A.member, not the non-existent B.member.
        gen = generation_at(qualified, pos)
        if gen is not None and gen["info"] is not None \
                and gen["info"].get("qualified"):
            return f"{gen['info']['qualified']}.{member}"
        return f"{qualified}.{member}"

    def member_candidate(target_file: str, qualified: str,
                         required: str, raw: str) -> str:
        # Cross-file member call: the static/instance kind of
        # the target member lives in the target file, so emit a
        # placeholder for resolve_js_member_edges() instead of a
        # plain candidate ID that existence validation would
        # promote to an edge even for a wrong-kind member
        # (`Widget.send()` naming an instance method).
        return "__js_member__::" + json.dumps(
            {"target": f"{target_file}::{qualified}",
             "kind": required, "raw": raw},
            separators=(",", ":"))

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
            return _unresolved_target(callee, "external")
        candidates = list(dict.fromkeys(defined.get(callee, [])))
        if container:
            own = ".".join(container + (callee,))
            if own in candidates:
                return f"{rel_path}::{own}"
        top_level = [c for c in candidates if "." not in c]
        if len(top_level) == 1:
            return f"{rel_path}::{top_level[0]}"
        if len(top_level) > 1 or len(candidates) > 1:
            return _unresolved_target(callee, "ambiguous_symbol")
        if candidates or callee in local_names:
            # Locally bound but no definite callable symbol
            # (extracted from an unknown source, conditional-
            # only, logical-uncertain, non-callable): recorded
            # missing_symbol, never silently dropped or
            # fabricated.
            return _unresolved_target(callee, "missing_symbol")
        return None

    # Module-level bindings that are not yet usable at an
    # immediate use: lexical bindings (let/const/class/enum,
    # incl. exported forms) are in the temporal dead zone
    # until their declaration finishes evaluating, and a
    # `var` (or initializer-less `let`) binding hoists as
    # undefined until its first assignment executes.  An
    # immediate module-level use before that point
    # (`Widget.stat(); class Widget {...}`,
    # `Widget.stat(); var Widget = class {...}`,
    # `f(); var f = () => ...`, `const x = new Widget()`
    # before the class, a static block or static field
    # referencing a later class) throws at runtime and must
    # not resolve through the later binding.  Function
    # declarations hoist initialized and imports are
    # initialized before module evaluation, so neither is
    # not-yet-bound (a hoisted function sharing a `var` name
    # still does not make the later class/arrow generation
    # usable for a member/constructor use before the `var`
    # assignment).  Deferred references (function/method/
    # arrow bodies that are not immediately invoked, instance
    # field initializers) see the final binding and resolve.
    # Shape: name -> byte offset where the binding first
    # becomes usable (past the end of the file when it is
    # never assigned at module level).
    module_not_yet_bound: dict[str, int] = {}
    module_hoisted_functions: set[str] = set()
    pending_assignment: set[str] = set()
    never_bound = len(src) + 1

    def note_bound(name: str, pos: int) -> None:
        if name not in module_not_yet_bound or \
                pos < module_not_yet_bound[name]:
            module_not_yet_bound[name] = pos

    for stmt in tree.root_node.children:
        decl = stmt
        if decl.type in ("export_statement",
                         "ambient_declaration"):
            decl = next((c for c in decl.children if c.type in (
                "lexical_declaration", "variable_declaration",
                "class_declaration",
                "abstract_class_declaration", "enum_declaration",
                "function_declaration",
                "generator_function_declaration",
                "internal_module", "module")), None)
            if decl is None:
                continue
        if decl.type in ("lexical_declaration",
                         "variable_declaration"):
            for d in decl.children:
                if d.type != "variable_declarator":
                    continue
                has_value = d.child_by_field_name(
                    "value") is not None
                for nm in pattern_names(
                        d.child_by_field_name("name")):
                    if has_value:
                        note_bound(nm, d.end_byte)
                    elif decl.type == "lexical_declaration":
                        pending_assignment.add(nm)
                    # `var x;` is handled by the module scan
                    # below (it may be assigned anywhere at
                    # module level, incl. in a block/for head).
        elif decl.type in ("class_declaration",
                           "abstract_class_declaration",
                           "enum_declaration"):
            name_node = decl.child_by_field_name("name")
            if name_node is not None:
                note_bound(node_text(src, name_node),
                           decl.end_byte)
        elif decl.type in ("function_declaration",
                           "generator_function_declaration"):
            name_node = decl.child_by_field_name("name")
            if name_node is not None:
                module_hoisted_functions.add(
                    node_text(src, name_node))
        elif decl.type in ("internal_module", "module"):
            parts = namespace_parts(decl)
            if parts:
                note_bound(parts[0], decl.end_byte)

    # Module-level `var` declarations (hoisted to the module
    # from blocks/for heads too) and assignment-form first
    # bindings, excluding function/class/namespace bodies
    # (a `var` or assignment there does not bind the module
    # name when the module evaluates).
    module_var_names: set[str] = set()
    first_assignment: dict[str, int] = {}
    conditional_assignment: set[str] = set()
    # Definite-assignment positions and the last definite
    # value kind per module name, in scan (textual) order,
    # plus logical-assignment events: `g ||= arrow` only
    # definitely stores the arrow when g was definitely
    # nullish/falsy/unassigned (or already callable);
    # `g &&= arrow` only when g was definitely truthy.
    # Otherwise the stored callable is not definite and a
    # call through g is unresolved, never fabricated.
    definite_positions: dict[str, list] = {}
    value_state: dict[str, str] = {}
    logical_events: list[tuple] = []

    def value_kind(node: Any) -> str:
        if node is None:
            return "unknown"
        if node.type in ("arrow_function",
                         "function_expression",
                         "generator_function", "class"):
            return "callable"
        if node.type == "null":
            return "nullish"
        if node.type == "identifier" and \
                node_text(src, node) == "undefined":
            return "nullish"
        if node.type == "unary_expression" and any(
                c.type == "void" for c in node.children):
            return "nullish"
        if node.type in ("true", "object", "array",
                         "new_expression", "regex"):
            return "truthy"
        if node.type == "false":
            return "falsy"
        if node.type == "number":
            try:
                return "falsy" if float(
                    node_text(src, node).rstrip("n")) == 0 \
                    else "truthy"
            except ValueError:
                return "unknown"
        if node.type == "string":
            return "falsy" if node_text(
                src, node) in ("''", '""') else "truthy"
        if node.type in ("parenthesized_expression",
                         "as_expression",
                         "satisfies_expression",
                         "non_null_expression"):
            inner = [c for c in node.children
                     if c.type not in ("(", ")", "as",
                                       "satisfies", "!")]
            return value_kind(inner[0]) if inner else "unknown"
        if node.type == "assignment_expression":
            # A chain `g = h = arrow` evaluates to the
            # right-hand value.
            return value_kind(
                node.child_by_field_name("right"))
        if node.type == "sequence_expression":
            operands = [c for c in node.children
                        if c.type != ","]
            return value_kind(operands[-1]) \
                if operands else "unknown"
        if node.type == "ternary_expression":
            kinds = {value_kind(node.child_by_field_name(f))
                     for f in ("consequence", "alternative")}
            return kinds.pop() if len(kinds) == 1 \
                else "unknown"
        if node.type == "await_expression":
            inner = [c for c in node.children
                     if c.type != "await"]
            if inner and inner[0].type == "call_expression":
                func = inner[0].child_by_field_name(
                    "function")
                args_node = inner[0].child_by_field_name(
                    "arguments")
                args = [c for c in args_node.children
                        if c.type not in ("(", ")", ",")] \
                    if args_node is not None else []
                if func is not None and func.type in (
                        "member_expression",
                        "subscript_expression") \
                        and node_text(
                            src, func.child_by_field_name(
                                "object")) == "Promise" \
                        and _prop_name(func) == "resolve" \
                        and args:
                    return value_kind(args[0])
            return value_kind(inner[0]) if inner \
                else "unknown"
        return "unknown"

    def definite_callable_expr(node: Any) -> bool:
        """Expression that definitely evaluates to a callable
        (or class): a literal callable, a chain/sequence/
        await of one, a ternary whose branches both are, or
        a logical form whose deciding side is.  Used only
        to create a definite symbol; invocation tracking
        binds the may-callable set more broadly."""
        if node is None:
            return False
        if value_kind(node) == "callable":
            return True
        if node.type == "binary_expression":
            operator = next((c.type for c in node.children
                             if c.type in ("&&", "||", "??")),
                            None)
            operands = [c for c in node.children
                        if c.type not in ("&&", "||", "??")]
            if operator is None or len(operands) != 2:
                return False
            left, right = operands
            left_kind = value_kind(left)
            if operator == "||":
                if left_kind in ("truthy", "callable"):
                    return definite_callable_expr(left)
                if left_kind in ("falsy", "nullish"):
                    return definite_callable_expr(right)
            elif operator == "??":
                if left_kind in ("truthy", "falsy",
                                 "callable"):
                    return definite_callable_expr(left)
                if left_kind == "nullish":
                    return definite_callable_expr(right)
            elif operator == "&&":
                if left_kind in ("falsy", "nullish"):
                    return False
                if left_kind in ("truthy", "callable"):
                    return definite_callable_expr(right)
            return definite_callable_expr(left) and \
                definite_callable_expr(right)
        return False

    def definite_kind(node: Any) -> Optional[str]:
        """'function'/'class' when definite_callable_expr
        holds with a single kind, else None."""
        if node is None or not definite_callable_expr(node):
            return None
        if node.type == "class":
            return "class"
        if node.type in ("arrow_function",
                         "function_expression",
                         "generator_function"):
            return "function"
        if node.type == "assignment_expression":
            return definite_kind(
                node.child_by_field_name("right"))
        if node.type == "sequence_expression":
            operands = [c for c in node.children
                        if c.type != ","]
            return definite_kind(operands[-1]) \
                if operands else None
        if node.type in ("parenthesized_expression",
                         "as_expression",
                         "satisfies_expression",
                         "non_null_expression",
                         "await_expression"):
            inner = [c for c in node.children
                     if c.type not in ("(", ")", "as",
                                       "satisfies", "!",
                                       "await")]
            if inner and inner[0].type == "call_expression" \
                    and node.type == "await_expression":
                args_node = inner[0].child_by_field_name(
                    "arguments")
                args = [c for c in args_node.children
                        if c.type not in ("(", ")", ",")] \
                    if args_node is not None else []
                return definite_kind(args[0]) if args \
                    else None
            return definite_kind(inner[0]) if inner else None
        if node.type == "ternary_expression":
            kinds = {definite_kind(
                node.child_by_field_name(f))
                for f in ("consequence", "alternative")}
            return kinds.pop() if len(kinds) == 1 else None
        if node.type == "binary_expression":
            operands = [c for c in node.children
                        if c.type not in ("&&", "||", "??")]
            kinds = {definite_kind(c) for c in operands}
            kinds.discard(None)
            return kinds.pop() if len(kinds) == 1 else None
        return None

    def scan_module_bindings(node: Any,
                             conditional: bool = False,
                             top: bool = False) -> None:
        # `conditional` = this code may not execute during
        # module evaluation (an if/loop/switch/try branch, a
        # ternary/logical right-hand side, a for-of/in head):
        # an assignment there does not definitely bind the
        # name, so `if (x) { var f = () => 1; } f();` is
        # unresolved like the conditional class form
        # (`if (x) { var W = class {...}; } W.stat();`)
        # unless an unconditional assignment also binds it.
        if node.type in ("function_declaration",
                         "generator_function_declaration",
                         "function_expression",
                         "generator_function", "arrow_function",
                         "method_definition", "class_declaration",
                         "abstract_class_declaration", "class",
                         "internal_module", "module"):
            return

        def record(names: list, pos: int,
                   is_conditional: bool,
                   kind: str = "unknown") -> None:
            for nm in names:
                if is_conditional:
                    conditional_assignment.add(nm)
                    value_state[nm] = "unknown"
                else:
                    definite_positions.setdefault(
                        nm, []).append(pos)
                    value_state[nm] = kind
                    if nm not in first_assignment or \
                            pos < first_assignment[nm]:
                        first_assignment[nm] = pos

        if node.type == "variable_declaration":
            for d in node.children:
                if d.type != "variable_declarator":
                    continue
                names = pattern_names(
                    d.child_by_field_name("name"))
                module_var_names.update(names)
                val = d.child_by_field_name("value")
                if val is not None:
                    record(names, d.end_byte, conditional,
                           value_kind(val)
                           if d.child_by_field_name(
                               "name") is not None
                           and d.child_by_field_name(
                               "name").type == "identifier"
                           else "unknown")
        elif node.type == "lexical_declaration" and top:
            # Top-level let/const initializer: the definite
            # prior value for a later logical assignment.
            # (Block-scoped lexicals do not bind the module
            # name and are not recorded.)
            for d in node.children:
                if d.type != "variable_declarator":
                    continue
                name_node = d.child_by_field_name("name")
                val = d.child_by_field_name("value")
                if name_node is not None and \
                        name_node.type == "identifier" and \
                        val is not None and not conditional:
                    nm = node_text(src, name_node)
                    definite_positions.setdefault(
                        nm, []).append(d.end_byte)
                    value_state[nm] = value_kind(val)
        elif node.type == "assignment_expression":
            left = node.child_by_field_name("left")
            record(pattern_names(left),
                   node.end_byte, conditional,
                   value_kind(
                       node.child_by_field_name("right"))
                   if left is not None
                   and left.type == "identifier"
                   else "unknown")
        elif node.type == "augmented_assignment_expression":
            operator = next((c.type for c in node.children
                             if c.type.endswith("=")), "")
            left = node.child_by_field_name("left")
            names = pattern_names(left)
            if operator in ("||=", "??=", "&&="):
                # `g ||= v` / `g ??= v` assign when g is
                # still the initial undefined/nullish
                # value, so they bind a pending name;
                # `g &&= v` may leave it undefined and is
                # only a conditional binding.  Whether the
                # right-hand callable is definitely stored
                # is decided from the prior value state
                # after the scan (logical_events).
                if left is not None and \
                        left.type == "identifier":
                    logical_events.append((
                        names[0], operator, node.start_byte,
                        conditional,
                        value_state.get(names[0]),
                        value_kind(node.child_by_field_name(
                            "right"))))
                record(names, node.end_byte,
                       conditional or operator == "&&=",
                       "callable" if value_kind(
                           node.child_by_field_name(
                               "right")) == "callable"
                       else "unknown")
            else:
                # `g += v` rebinds to a non-callable result;
                # it does not make a pending name usable.
                for nm in names:
                    value_state[nm] = "unknown"
        elif node.type == "update_expression":
            for nm in pattern_names(
                    node.child_by_field_name("argument")):
                value_state[nm] = "unknown"
        elif node.type == "for_in_statement":
            left = node.child_by_field_name("left")
            if left is not None:
                if left.type in ("lexical_declaration",
                                 "variable_declaration"):
                    for d in left.children:
                        if d.type == "variable_declarator":
                            record(pattern_names(
                                d.child_by_field_name("name")),
                                node.start_byte, True)
                else:
                    record(pattern_names(left),
                           node.start_byte, True)
        for child in node.children:
            child_conditional = conditional
            if node.type == "if_statement":
                cond = node.child_by_field_name("condition")
                if cond is None or child.id != cond.id:
                    child_conditional = True
            elif node.type == "while_statement":
                cond = node.child_by_field_name("condition")
                if cond is None or child.id != cond.id:
                    child_conditional = True
            elif node.type == "for_statement":
                body = node.child_by_field_name("body")
                update = node.child_by_field_name("update")
                if child.id in (body.id if body else -1,
                                update.id if update else -1):
                    child_conditional = True
            elif node.type == "for_in_statement":
                right = node.child_by_field_name("right")
                if right is None or child.id != right.id:
                    child_conditional = True
            elif node.type == "switch_statement":
                value = node.child_by_field_name("value")
                if value is None or child.id != value.id:
                    child_conditional = True
            elif node.type == "try_statement":
                finalizer = node.child_by_field_name(
                    "finalizer")
                if finalizer is None or \
                        child.id != finalizer.id:
                    child_conditional = True
            elif node.type == "ternary_expression":
                cond = node.child_by_field_name("condition")
                if cond is None or child.id != cond.id:
                    child_conditional = True
            elif node.type == "binary_expression" and any(
                    c.type in ("&&", "||", "??")
                    for c in node.children):
                operands = [c for c in node.children
                            if c.type not in ("&&", "||", "??")]
                if operands and child.id != operands[0].id:
                    child_conditional = True
            elif node.type == \
                    "augmented_assignment_expression" and any(
                        c.type in ("||=", "??=", "&&=")
                        for c in node.children):
                right = node.child_by_field_name("right")
                if right is not None and child.id == right.id:
                    child_conditional = True
            elif node.type in ("assignment_pattern",
                               "object_assignment_pattern"):
                # A destructuring default only evaluates
                # when the extracted value is undefined.
                right = node.child_by_field_name("right")
                if right is not None and child.id == right.id:
                    child_conditional = True
            child_top = top and node.type in (
                "program", "export_statement",
                "ambient_declaration")
            scan_module_bindings(child, child_conditional,
                                 child_top)

    scan_module_bindings(tree.root_node, top=True)
    for nm in module_var_names | pending_assignment:
        if nm in first_assignment:
            note_bound(nm, first_assignment[nm])
        elif nm not in module_not_yet_bound:
            module_not_yet_bound[nm] = never_bound
    # Names bound only by conditional assignments: an
    # immediate use is not-yet-bound (never_bound above, for
    # var/pending names) and a deferred bare call is
    # likewise unresolved, matching a conditional class
    # generation, whose members never resolve.  A hoisted
    # function or an unconditional top-level binding of the
    # same name makes the name usable regardless.
    conditional_only_names = {
        nm for nm in conditional_assignment
        if nm not in first_assignment
        and nm not in module_hoisted_functions
        and module_not_yet_bound.get(nm, never_bound)
        >= never_bound}
    # Logical-assignment storage that is not definite (see
    # logical_events above): the right-hand callable may
    # never be stored, so the name is not a definite
    # callable/class symbol.
    logical_uncertain_names: set[str] = set()
    for nm, operator, pos, was_conditional, prior, rhs \
            in logical_events:
        if was_conditional or rhs != "callable" or \
                nm in module_hoisted_functions:
            continue
        if prior is None:
            prior = "unassigned" if (
                nm in module_var_names
                or nm in pending_assignment) and not any(
                    p < pos for p in
                    definite_positions.get(nm, [])) \
                else "unknown"
        if operator == "||=":
            definite = prior in ("nullish", "falsy",
                                 "unassigned", "callable")
        elif operator == "??=":
            definite = prior in ("nullish", "unassigned",
                                 "callable")
        else:  # &&=
            definite = prior in ("truthy", "callable")
        if not definite:
            logical_uncertain_names.add(nm)
    # A conditional-only or logical-uncertain name is not a
    # definite symbol: drop its symbol/defined entries so
    # same-file and cross-file uses land unresolved instead
    # of edging to a binding that may never exist.  The
    # name stays in local_names so the use is recorded.
    indefinite_names = conditional_only_names | \
        logical_uncertain_names
    if indefinite_names:
        local_names.update(indefinite_names)
        symbols[:] = [
            s for s in symbols
            if not any(
                s[0] == f"{rel_path}::{nm}"
                or s[0].startswith(f"{rel_path}::{nm}.")
                for nm in indefinite_names)]
        for nm in indefinite_names:
            if nm in defined:
                defined[nm] = [q for q in defined[nm]
                               if q != nm
                               and not q.startswith(nm + ".")]
                if not defined[nm]:
                    del defined[nm]
            defined_classes.discard(nm)
            if nm in _JS_MEMBER_KINDS.get(rel_path, {}):
                _JS_MEMBER_KINDS[rel_path][nm] = None

    def declared_names(stmts: list) -> set:
        # Block-scoped names declared directly in a statement
        # list: let/const (incl. destructuring), class and
        # function declarations.  `var` is function-scoped and
        # deliberately not block-scoped here.
        names: set = set()
        for stmt in stmts:
            if stmt.type == "lexical_declaration":
                for d in stmt.children:
                    if d.type == "variable_declarator":
                        names.update(pattern_names(
                            d.child_by_field_name("name")))
            elif stmt.type in ("class_declaration",
                               "abstract_class_declaration",
                               "function_declaration",
                               "generator_function_declaration",
                               "enum_declaration"):
                name_node = stmt.child_by_field_name("name")
                if name_node is not None:
                    names.add(node_text(src, name_node))
        return names

    def var_names_in_function(node: Any) -> set:
        # `var` declarations hoist to the enclosing function:
        # a `var x` anywhere in the body (outside nested
        # functions/classes) shadows an outer x throughout the
        # function, even before the declaration point.
        names: set = set()
        body = node.child_by_field_name("body")
        stack = [body] if body is not None else []
        while stack:
            cur = stack.pop()
            if cur is not body and cur.type in (
                    "function_declaration", "method_definition",
                    "arrow_function", "function_expression",
                    "generator_function_declaration",
                    "generator_function", "class_declaration",
                    "abstract_class_declaration", "class"):
                continue
            if cur.type == "variable_declaration":
                for d in cur.children:
                    if d.type == "variable_declarator":
                        names.update(pattern_names(
                            d.child_by_field_name("name")))
            stack.extend(cur.children)
        return names

    def late_rebound_names(after_pos: int, evidence: set,
                           ancestor_ids: set) -> set:
        """Evidence names rebound after a closure is created.

        A closure captures the variable, not its value at
        creation: `let x = new Client(); const f = () =>
        x.send(); x = make();` sees the later binding when
        called.  Scan the whole file for assignment-form
        rebindings (plain/augmented/update, destructuring and
        for-of assignment, `var` declarators) after the
        closure's start, excluding assignments to a name
        shadowed by a parameter, block-scoped declaration,
        catch/for binding, or hoisted `var` in an intervening
        scope.  Lexical declarations do not rebind an outer
        variable (a same-scope one shadows it for the whole
        block, which block entry already handles).
        """
        found: set = set()

        def record(names: list, shadowed: set) -> None:
            found.update(nm for nm in names
                         if nm in evidence
                         and nm not in shadowed)

        def scan(node: Any, shadowed: set) -> None:
            if node.end_byte <= after_pos or found >= evidence:
                return
            # A declaration in an ancestor scope of the closure
            # is the captured variable itself, so assignments
            # to it rebind the capture; a declaration in any
            # other scope shadows it and assignments there do
            # not count.
            inner_shadow = shadowed
            if node.id in ancestor_ids:
                if node.type == "for_in_statement":
                    head = node.child_by_field_name("left")
                    if head is not None and head.type not in (
                            "lexical_declaration",
                            "variable_declaration"):
                        record(pattern_names(head), shadowed)
            elif node.type in ("function_declaration",
                             "method_definition",
                             "arrow_function",
                             "function_expression",
                             "generator_function_declaration",
                             "generator_function"):
                inner_shadow = shadowed | set(pattern_names(
                    node.child_by_field_name("parameters")))
                inner_shadow |= set(pattern_names(
                    node.child_by_field_name("parameter")))
                inner_shadow |= var_names_in_function(node)
                body = node.child_by_field_name("body")
                if body is not None and \
                        body.type == "statement_block":
                    inner_shadow |= declared_names(body.children)
                if node.type in ("function_expression",
                                 "generator_function"):
                    name_node = node.child_by_field_name("name")
                    if name_node is not None:
                        inner_shadow.add(
                            node_text(src, name_node))
            elif node.type in ("class_declaration",
                               "abstract_class_declaration",
                               "class"):
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    inner_shadow = shadowed | {
                        node_text(src, name_node)}
            elif node.type == "statement_block":
                inner_shadow = shadowed | declared_names(
                    node.children)
            elif node.type == "switch_body":
                stmts = [c for case in node.children
                         if case.type in ("switch_case",
                                          "switch_default")
                         for c in case.children]
                inner_shadow = shadowed | declared_names(stmts)
            elif node.type in ("for_statement",
                               "for_in_statement"):
                head = node.child_by_field_name(
                    "initializer"
                    if node.type == "for_statement" else "left")
                inner_shadow = shadowed | declared_names(
                    [head] if head is not None else [])
                if node.type == "for_in_statement" and \
                        head is not None and head.type not in (
                            "lexical_declaration",
                            "variable_declaration"):
                    record(pattern_names(head), shadowed)
            elif node.type == "catch_clause":
                param = node.child_by_field_name("parameter")
                if param is None:
                    param = next((c for c in node.children
                                  if c.type in (
                                      "identifier",
                                      "object_pattern",
                                      "array_pattern")), None)
                inner_shadow = shadowed | set(
                    pattern_names(param))
            if node.type == "assignment_expression":
                record(pattern_names(
                    node.child_by_field_name("left")), shadowed)
            elif node.type == "augmented_assignment_expression":
                record(pattern_names(
                    node.child_by_field_name("left")), shadowed)
            elif node.type == "update_expression":
                record(pattern_names(
                    node.child_by_field_name("argument")),
                    shadowed)
            elif node.type == "variable_declaration":
                for d in node.children:
                    if d.type == "variable_declarator":
                        record(pattern_names(
                            d.child_by_field_name("name")),
                            shadowed)
            for child in node.children:
                scan(child, inner_shadow)

        scan(tree.root_node, set())
        return found

    # Known-API classification for invocation timing.  A
    # callback passed to a known-async API (`Promise.then`
    # and friends, timers, microtasks) runs after module
    # evaluation, so a TDZ use inside it resolves; a
    # callback passed to a known synchronous array method
    # runs during the call; a container passed to a known
    # copy/collection API (`Object.assign`, `Array.from`,
    # `new Map(...)`) is copied/stored, not invoked member
    # by member.  Everything else is an unknown callee,
    # which may invoke a callable argument or any member
    # of a container argument synchronously (the escape
    # rule).  A locally bound name (`const Object = ...`,
    # a local `setTimeout`) is never the global API.
    _ASYNC_CALLBACK_PROPS = {"then", "catch", "finally"}
    _ASYNC_TIMER_NAMES = {
        "setTimeout", "setInterval", "queueMicrotask",
        "requestAnimationFrame", "requestIdleCallback"}
    _SYNC_CALLBACK_PROPS = {
        "forEach", "map", "filter", "find", "findIndex",
        "findLast", "findLastIndex", "some", "every",
        "reduce", "reduceRight", "flatMap", "sort",
        "toSorted"}
    _STORE_METHOD_PROPS = {
        "push", "pop", "shift", "unshift", "splice",
        "slice", "concat", "indexOf", "lastIndexOf",
        "includes", "fill", "copyWithin", "reverse",
        "toReversed", "toSpliced", "with", "at", "flat"}
    _COLLECTION_CTORS = {"Map", "Set", "WeakMap", "WeakSet"}
    # Byte position past the end of the module: an async
    # callback executes after module evaluation, so every
    # module binding is initialized by then.
    _after_module = len(src) + 1

    # Scope stack active while resolving a binding source
    # or scanning call sites: (names, start, end) per inner
    # scope.  A bound entry for a shadowed head name is
    # visible only when the binding itself belongs to that
    # scope (its effective position or its callable node
    # lies inside it), so an inner `const g = () => 1`
    # call never marks an outer `g` invoked, and an outer
    # container extraction never binds through an inner
    # same-named container.
    active_scopes: list = []

    def _entry_visible(path: str, effective: int,
                       node: Any, pos: Optional[int]) -> bool:
        if pos is None or not active_scopes:
            return True
        head = path.split(".")[0]
        for names, start, end in reversed(active_scopes):
            if head in names and start <= pos <= end:
                return start <= effective <= end or (
                    node is not None
                    and start <= node.start_byte
                    and node.end_byte <= end)
        return True

    def _scope_for_node(node: Any,
                        parent: Any = None) -> Optional[tuple]:
        names: set = set()
        start, end = node.start_byte, node.end_byte
        if node.type in ("function_declaration",
                         "generator_function_declaration",
                         "function_expression",
                         "generator_function",
                         "arrow_function",
                         "method_definition"):
            names.update(pattern_names(
                node.child_by_field_name("parameters")))
            names.update(pattern_names(
                node.child_by_field_name("parameter")))
            names.update(var_names_in_function(node))
            if node.type in ("function_expression",
                             "generator_function"):
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    names.add(node_text(src, name_node))
            body = node.child_by_field_name("body")
            if body is not None and \
                    body.type == "statement_block":
                names.update(declared_names(body.children))
        elif node.type == "statement_block":
            if parent is not None and parent.type in (
                    "internal_module", "module"):
                return None
            names.update(declared_names(node.children))
        elif node.type == "switch_body":
            stmts = [c for case in node.children
                     if case.type in ("switch_case",
                                      "switch_default")
                     for c in case.children]
            names.update(declared_names(stmts))
        elif node.type in ("for_statement",
                           "for_in_statement"):
            head = node.child_by_field_name(
                "initializer"
                if node.type == "for_statement" else "left")
            names.update(declared_names(
                [head] if head is not None else []))
        elif node.type == "catch_clause":
            param = node.child_by_field_name("parameter")
            if param is None:
                param = next((c for c in node.children
                              if c.type in (
                                  "identifier",
                                  "object_pattern",
                                  "array_pattern")), None)
            names.update(pattern_names(param))
        elif node.type in ("class_declaration",
                           "abstract_class_declaration",
                           "class"):
            name_node = node.child_by_field_name("name")
            if name_node is None:
                return None
            names.add(node_text(src, name_node))
            body = next((c for c in node.children
                         if c.type == "class_body"), None)
            if body is not None:
                start, end = body.start_byte, body.end_byte
        else:
            return None
        return (frozenset(names), start, end) if names \
            else None

    def _is_global_name(name: str, pos: int) -> bool:
        if name in local_names or name in imported_names \
                or name in external_names \
                or name in namespace_imports:
            return False
        for names, start, end in active_scopes:
            if name in names and start <= pos <= end:
                return False
        return True

    def _call_parts(node: Any) -> tuple:
        func = node.child_by_field_name(
            "function" if node.type == "call_expression"
            else "constructor")
        args_node = node.child_by_field_name("arguments")
        args = [c for c in args_node.children
                if c.type not in ("(", ")", ",")] \
            if args_node is not None else []
        prop = _prop_name(func) if func is not None and \
            func.type in ("member_expression",
                          "subscript_expression") else None
        obj = func.child_by_field_name("object") \
            if func is not None and func.type in (
                "member_expression",
                "subscript_expression") else None
        return func, prop, obj, args

    def _known_api(node: Any) -> Optional[tuple]:
        """(kind, prop) for a call/new whose timing is known,
        else None for an unknown callee/constructor."""
        if node.type not in ("call_expression",
                             "new_expression"):
            return None
        func, prop, obj, _args = _call_parts(node)
        if func is None:
            return None
        pos = node.start_byte
        if node.type == "new_expression":
            if func.type == "identifier":
                name = node_text(src, func)
                if _is_global_name(name, pos):
                    if name in _COLLECTION_CTORS:
                        return ("collection_ctor", name)
                    if name == "Promise":
                        return ("promise_ctor", name)
                    if name in ("Array", "Object", "Date",
                                "RegExp", "Error", "TypeError",
                                "RangeError", "SyntaxError",
                                "ReferenceError", "EvalError",
                                "URIError", "AggregateError",
                                "Number", "String", "Boolean",
                                "Symbol", "BigInt"):
                        return ("known_ctor", name)
            return None
        if func.type == "identifier":
            name = node_text(src, func)
            if _is_global_name(name, pos):
                if name in _ASYNC_TIMER_NAMES:
                    return ("async_callback", name)
                if name in ("String", "Number", "Boolean",
                            "Symbol", "BigInt"):
                    return ("conversion", name)
                if name in ("Array", "Object"):
                    return ("conversion", name)
            return None
        if prop is None:
            return None
        obj_text = node_text(src, obj) if obj is not None \
            else ""
        if prop in _ASYNC_CALLBACK_PROPS:
            # Promise-style thenable: the callback is queued,
            # never run synchronously by a conforming
            # promise.  (A synchronous custom thenable is
            # out of scope; see docs/languages.md.)
            return ("async_callback", prop)
        if prop in _ASYNC_TIMER_NAMES and obj_text in (
                "window", "globalThis", "self") and \
                _is_global_name(obj_text, pos):
            return ("async_callback", prop)
        if prop == "nextTick" and obj_text == "process" \
                and _is_global_name("process", pos):
            return ("async_callback", prop)
        if prop in ("call", "apply", "bind"):
            return ("bind_call", prop)
        if obj_text in ("Object", "Array", "Reflect",
                        "Promise", "JSON") and \
                _is_global_name(obj_text, pos):
            return (obj_text.lower() + "_api", prop)
        if prop in _SYNC_CALLBACK_PROPS:
            return ("sync_callback", prop)
        if prop in _STORE_METHOD_PROPS:
            return ("store_method", prop)
        if prop == "join":
            return ("join", prop)
        return None

    def _is_generator_node(node: Any) -> bool:
        if node is None:
            return False
        if node.type in ("generator_function",
                         "generator_function_declaration"):
            return True
        return node.type == "method_definition" and any(
            c.type == "*" for c in node.children)

    def _is_async_node(node: Any) -> bool:
        return node is not None and any(
            c.type == "async" for c in node.children)

    def immediately_invoked(node: Any,
                            ancestors: tuple,
                            stage: Optional[str] = None,
                            getter: bool = False,
                            setter: bool = False,
                            generator: bool = False
                            ) -> Optional[int]:
        """Invocation byte pos if a function/arrow/generator
        expression is invoked during evaluation of the
        enclosing immediate context, else None.  A known
        async callback (`Promise.then`, timers) returns a
        position past the end of the module instead: it
        runs after module evaluation.

        Broad and conservative within the documented scope:
        direct calls, `.call`/`.apply`, `.bind(...)()`,
        `Reflect.apply`, a synchronous array-method
        callback, any other unknown-callee argument (an
        unknown callee may invoke a callback or a container
        member synchronously), array/object extraction then
        call, comma/conditional/logical/assignment-chain
        result then call, tagged templates, decorators,
        return/yield/throw of the function or its container
        to an immediate caller, and a generator whose
        iterator is `.next()`/`.return()`/`.throw()`n all
        count.  Clearly stored forms (variable/field/export
        assignment whose result is discarded, a parameter
        default, a JSX attribute handler), a container
        copied/stored by a known API (`Object.assign`,
        `Array.from`, `new Map(...)`) whose result is not
        then extracted and called, a callback handed to a
        known local function (its body is analysed through
        the parameter binding), and discarded forms
        (condition, comparison, `typeof`) do not: their
        bodies are deferred.
        """
        if stage is None:
            stage = "gen" if _is_generator_node(node) \
                else "fn"
        if generator and stage == "fn":
            stage = "gen"
        cur = node
        i = len(ancestors) - 1
        while i >= 0:
            parent = ancestors[i]
            i -= 1
            pt = parent.type
            if pt in ("parenthesized_expression",
                      "as_expression", "satisfies_expression",
                      "non_null_expression",
                      "instantiation_expression"):
                cur = parent
                continue
            if pt == "sequence_expression":
                operands = [c for c in parent.children
                            if c.type != ","]
                if not operands or \
                        cur.id != operands[-1].id:
                    return None
                cur = parent
                continue
            if pt == "ternary_expression":
                cond = parent.child_by_field_name("condition")
                if cond is not None and cur.id == cond.id:
                    return None
                cur = parent
                continue
            if pt == "binary_expression":
                if not any(c.type in ("&&", "||", "??")
                           for c in parent.children):
                    return None
                cur = parent
                continue
            if pt in ("assignment_expression",
                      "augmented_assignment_expression"):
                # Plain and logical assignment alike: the
                # expression evaluates to the stored value,
                # so `(g = h = arrow)()` and
                # `(g ||= arrow)()` invoke it, while a
                # discarded `g = arrow;` / `g ||= arrow;`
                # stores it (the statement above returns
                # None).
                right = parent.child_by_field_name("right")
                left = parent.child_by_field_name("left")
                if setter and stage == "fn" \
                        and left is not None \
                        and cur.id == left.id:
                    return parent.start_byte
                if right is None or cur.id != right.id:
                    return None
                if left is not None and left.type in (
                        "object_pattern", "array_pattern") \
                        and ((getter and stage in (
                            "method_container",
                            "container_method_container"))
                             or stage in (
                                 "iterator",
                                 "container_iterator")):
                    # Destructuring extraction consumes the
                    # source: getters fire, iterators advance.
                    return parent.start_byte
                cur = parent
                continue
            if pt == "await_expression":
                # `await arrow` / `await Promise.resolve(
                # arrow)` evaluates to the callable itself;
                # a following call invokes it (at top level
                # the module is still evaluating, so a later
                # class is still in TDZ).
                if stage.startswith("promise_"):
                    stage = stage[len("promise_"):]
                cur = parent
                continue
            if pt == "variable_declarator":
                value = parent.child_by_field_name("value")
                name_node = parent.child_by_field_name("name")
                if value is not None and cur.id == value.id \
                        and name_node is not None \
                        and name_node.type in (
                            "object_pattern", "array_pattern") \
                        and ((getter and stage in (
                            "method_container",
                            "container_method_container"))
                             or stage in (
                                 "iterator",
                                 "container_iterator")):
                    return parent.start_byte
                return None
            if pt == "for_in_statement":
                right = parent.child_by_field_name("right")
                if right is not None and cur.id == right.id \
                        and stage in ("iterator",
                                      "container_iterator") \
                        and any(c.type == "of"
                                for c in parent.children):
                    # for-of consumes the iterator.
                    return parent.start_byte
                return None
            if pt in ("array", "object"):
                if stage in ("fn", "gen", "iterator",
                             "method_container"):
                    stage = "container_" + stage
                    cur = parent
                    continue
                return cur.start_byte
            if pt == "pair":
                value = parent.child_by_field_name("value")
                if value is None or cur.id != value.id:
                    return None
                cur = parent
                continue
            if pt == "spread_element":
                if (getter and stage in (
                        "method_container",
                        "container_method_container")) \
                        or stage in ("iterator",
                                     "container_iterator"):
                    # Spread copies properties (getters fire)
                    # or consumes an iterator.
                    return parent.start_byte
                cur = parent
                continue
            if pt in ("member_expression",
                      "subscript_expression"):
                obj = parent.child_by_field_name("object")
                if obj is None or cur.id != obj.id:
                    return None
                prop = _prop_name(parent)
                if stage == "method_container":
                    if getter:
                        return parent.start_byte
                    stage = "gen" if generator else "fn"
                elif stage.startswith("container2_"):
                    stage = "container_" + \
                        stage[len("container2_"):]
                elif stage.startswith("container_"):
                    stage = stage[len("container_"):]
                    if stage == "fn" and getter:
                        return parent.start_byte
                elif stage.startswith("promise_"):
                    if prop in _ASYNC_CALLBACK_PROPS:
                        stage = "then_member"
                    else:
                        return None
                elif stage.startswith("collection_"):
                    if prop == "get":
                        stage = "get_member_" + \
                            stage[len("collection_"):]
                    elif prop in ("forEach", "values",
                                  "entries", "keys"):
                        stage = "collection_member_" + \
                            stage[len("collection_"):]
                    else:
                        return None
                elif stage == "fn":
                    if prop in ("call", "apply"):
                        stage = "call_member_fn"
                    elif prop == "bind":
                        stage = "bind_member_fn"
                    else:
                        return None
                elif stage == "gen":
                    if prop in ("call", "apply"):
                        stage = "call_member_gen"
                    elif prop == "bind":
                        stage = "bind_member_gen"
                    else:
                        return None
                elif stage == "iterator":
                    if prop in ("next", "return", "throw"):
                        stage = "next_member"
                    else:
                        return None
                else:
                    return cur.start_byte
                cur = parent
                continue
            if pt == "arguments":
                call = ancestors[i] if i >= 0 else None
                if call is None or call.type not in (
                        "call_expression", "new_expression"):
                    return cur.start_byte
                func, prop, _obj, args = _call_parts(call)
                arg_index = next(
                    (idx for idx, arg in enumerate(args)
                     if arg.id == cur.id), None)
                if arg_index is None:
                    # Spread argument: the container's
                    # elements become arguments.
                    return call.start_byte
                known = _known_api(call)
                if known is not None:
                    kind, api_prop = known
                    if kind == "async_callback":
                        # Queued after module evaluation.
                        return _after_module \
                            if arg_index == 0 else None
                    if kind == "sync_callback":
                        return call.start_byte \
                            if arg_index == 0 else None
                    if kind == "promise_ctor":
                        # The executor runs synchronously.
                        return call.start_byte \
                            if arg_index == 0 else None
                    if kind == "collection_ctor":
                        # Stored as entries/elements, not
                        # invoked: `new Map([['f', arrow]])`
                        # defers until `.get('f')()`.
                        stage = "collection_" + stage
                        cur = call
                        i -= 1
                        continue
                    if kind == "known_ctor":
                        return None
                    if kind == "object_api":
                        if api_prop == "assign":
                            # Copied into the target; the
                            # result is the merged container.
                            cur = call
                            i -= 1
                            continue
                        if api_prop == "values" \
                                and arg_index == 0:
                            cur = call
                            i -= 1
                            continue
                        if api_prop == "entries" \
                                and arg_index == 0:
                            if stage.startswith(
                                    "container_"):
                                stage = "container2_" + \
                                    stage[len("container_"):]
                            cur = call
                            i -= 1
                            continue
                        if api_prop == "create" \
                                and arg_index == 0:
                            cur = call
                            i -= 1
                            continue
                        if api_prop in (
                                "freeze", "seal",
                                "preventExtensions",
                                "defineProperty",
                                "defineProperties") \
                                and arg_index == 0:
                            cur = call
                            i -= 1
                            continue
                        return None
                    if kind == "array_api":
                        if api_prop == "from":
                            if arg_index == 0:
                                cur = call
                                i -= 1
                                continue
                            # The map function runs
                            # synchronously per element.
                            return call.start_byte
                        if api_prop == "of":
                            stage = "container_" + stage \
                                if not stage.startswith(
                                    "container") else stage
                            cur = call
                            i -= 1
                            continue
                        return None
                    if kind == "reflect_api":
                        if api_prop in ("apply", "construct") \
                                and arg_index == 0:
                            if stage == "gen":
                                # Only creates the iterator.
                                stage = "iterator"
                                cur = call
                                i -= 1
                                continue
                            return call.start_byte
                        if api_prop == "get" \
                                and arg_index == 0:
                            # Result is a member of the
                            # container argument.
                            cur = call
                            i -= 1
                            continue
                        return None
                    if kind == "promise_api":
                        if api_prop == "resolve" \
                                and arg_index == 0:
                            stage = "promise_" + stage
                            cur = call
                            i -= 1
                            continue
                        return None
                    if kind in ("store_method", "join",
                                "conversion", "json_api"):
                        # Stored / converted, not invoked
                        # as a callable.  (A `toJSON` /
                        # `toString` member is recorded in
                        # scan_call_sites.)
                        return None
                    if kind == "bind_call":
                        return None
                # Known local callee/constructor: the body
                # is analysed through its parameter binding,
                # so handing it a callable/container does not
                # by itself invoke anything.
                if func is not None and resolve_callable(
                        func, call.start_byte):
                    return None
                # Unknown callee: it may invoke the callable
                # or any member of the container now.
                return call.start_byte
            if pt in ("call_expression", "new_expression"):
                func = parent.child_by_field_name(
                    "function" if pt == "call_expression"
                    else "constructor")
                if func is not None and cur.id == func.id:
                    if stage == "method_container":
                        if pt == "new_expression":
                            # Instance container: extraction
                            # then call may invoke the method.
                            cur = parent
                            continue
                        return None
                    if stage in ("fn", "call_member_fn",
                                 "next_member"):
                        return parent.start_byte
                    if stage in ("gen", "call_member_gen"):
                        # Calling a generator (incl. a
                        # generator method) only creates
                        # the iterator.
                        stage = "iterator"
                        cur = parent
                        continue
                    if stage == "bind_member_fn":
                        stage = "fn"
                        cur = parent
                        continue
                    if stage == "bind_member_gen":
                        stage = "gen"
                        cur = parent
                        continue
                    if stage.startswith("get_member_"):
                        # `new Map(...).get('f')` returns
                        # the stored callable.
                        stage = stage[len("get_member_"):]
                        cur = parent
                        continue
                    if stage.startswith("collection_member_"):
                        stage = "collection_" + stage[
                            len("collection_member_"):]
                        cur = parent
                        continue
                    if stage == "then_member":
                        # The callback argument is handled
                        # at the arguments step; the promise
                        # value itself is not invoked.
                        return None
                    return parent.start_byte
                return parent.start_byte
            if pt == "decorator":
                return parent.start_byte
            if pt in ("return_statement", "yield_expression",
                      "throw_statement", "arrow_function"):
                return cur.start_byte
            if pt == "jsx_expression":
                grand = ancestors[i] if i >= 0 else None
                if grand is not None and \
                        grand.type == "jsx_attribute":
                    return None
                return cur.start_byte
            if pt in ("variable_declarator",
                      "field_definition",
                      "public_field_definition",
                      "export_statement",
                      "expression_statement",
                      "lexical_declaration",
                      "variable_declaration",
                      "statement_block", "class_body",
                      "method_definition", "formal_parameters",
                      "assignment_pattern", "required_parameter",
                      "optional_parameter", "unary_expression",
                      "update_expression",
                      "template_string", "template_substitution",
                      "computed_property_name", "extends_clause",
                      "class_declaration",
                      "abstract_class_declaration", "class",
                      "if_statement", "while_statement",
                      "do_statement", "for_statement",
                      "for_in_statement", "switch_statement",
                      "switch_case", "switch_default",
                      "object_pattern", "array_pattern",
                      "catch_clause", "labeled_statement"):
                return None
            return cur.start_byte
        return None

    def method_immediately_invoked(
            node: Any, ancestors: tuple) -> Optional[int]:
        # Inline object/class method extracted and called (or
        # getter accessed / setter assigned) in an immediate
        # context: ({f() {...}}).f(),
        # (class { static f() {...} }).f(),
        # [{f() {...}}][0].f(), new (class { f() {...} })().f()
        for idx in range(len(ancestors) - 1, -1, -1):
            container = ancestors[idx]
            if container.type in ("object", "class"):
                return immediately_invoked(
                    container, ancestors[:idx],
                    stage="method_container",
                    getter=any(c.type == "get"
                               for c in node.children),
                    setter=any(c.type == "set"
                               for c in node.children),
                    generator=_is_generator_node(node))
            if container.type in ("function_declaration",
                                  "arrow_function",
                                  "function_expression",
                                  "method_definition"):
                return None
        return None

    # Immediate invocation of stored callables: a function/
    # arrow/method/static-field/array/object member that is
    # called from an immediate context (directly, through
    # extraction/copy/alias chains, a synchronous callback,
    # or container escape to unknown code), or from another
    # callable that is itself immediately invoked, executes
    # then — its body is not deferred past a module-level
    # TDZ/var assignment.  Call sites are collected with
    # their enclosing callable as context and propagated to
    # a fixpoint.  Unknown-callee argument (callable or
    # container), return/yield/throw, and decorator forms
    # are treated conservatively as invocation, matching
    # immediately_invoked() for inline expressions; known
    # async callbacks execute after module evaluation and
    # known copy/collection APIs do not invoke members.
    bound_callables: dict[str, list[tuple]] = {}
    bound_iterators: dict[str, list[tuple]] = {}
    bound_instances: dict[str, list[tuple]] = {}
    # path -> [(effective, value roots)] for a stored
    # Map/Set (`m.get('f')()`, `s.forEach(x => x())`) and
    # a stored promise (`p.then(({f}) => f())`, `await p`).
    bound_collections: dict[str, list[tuple]] = {}
    bound_promises: dict[str, list[tuple]] = {}
    class_bases: dict[str, str] = {}
    alias_bindings: list[tuple] = []
    # Deferred binding jobs (destructuring extraction from a
    # stored container, rest/spread copies, for-of element
    # extraction): processed to a fixpoint after direct
    # bindings and aliases are known, so extraction through
    # an alias/rest/spread chain still denotes the stored
    # callable.  Symbol candidates are module-level names
    # bound to a callable by such a job (or a logical
    # assignment) that collect() could not see directly.
    binding_jobs: list[tuple] = []
    symbol_candidates: list[tuple] = []
    # Scope stack while collect_bindings walks the tree;
    # each alias/job captures a snapshot so its source
    # resolution is shadow-filtered at its own site.
    collect_scopes: list = []
    # Set when the binding fixpoint exhausts its round cap:
    # every bound callable is then treated as invoked at
    # module start (unresolved, never fabricated).
    binding_overflow = False

    def add_alias(path: str, effective: int,
                  value: Any) -> None:
        alias_bindings.append(
            (path, effective, value, tuple(collect_scopes)))

    def add_job(job: tuple) -> None:
        binding_jobs.append(job + (tuple(collect_scopes),))

    def bind_callable(path: str, effective: int, node: Any,
                      kind: str = "function") -> None:
        if not path:
            return
        entries = bound_callables.setdefault(path, [])
        if not any(eff == effective and n.id == node.id
                   and k == kind for eff, n, k in entries):
            entries.append((effective, node, kind))

    def _method_kind(node: Any) -> str:
        if any(c.type == "get" for c in node.children):
            return "getter"
        if any(c.type == "set" for c in node.children):
            return "setter"
        return "function"

    def expr_path(node: Any) -> Optional[str]:
        if node is None:
            return None
        if node.type in ("identifier",
                         "shorthand_property_identifier"):
            return node_text(src, node)
        if node.type in ("member_expression",
                         "subscript_expression"):
            obj = expr_path(node.child_by_field_name("object"))
            prop = _prop_name(node)
            if obj is not None and prop is not None:
                return f"{obj}.{prop}"
        if node.type == "parenthesized_expression":
            inner = [c for c in node.children
                     if c.type not in ("(", ")")]
            return expr_path(inner[0]) if inner else None
        return None

    def class_callable_nodes(class_node: Any) -> list:
        # Constructor + instance field initializers execute
        # on `new Class()`; other methods do not.
        nodes = []
        body = next((c for c in class_node.children
                     if c.type == "class_body"), None)
        if body is None:
            return nodes
        for member in body.children:
            if member.type == "method_definition":
                name_node = member.child_by_field_name("name")
                if name_node is not None and node_text(
                        src, name_node) == "constructor":
                    nodes.append((member, "function"))
            elif member.type in ("field_definition",
                                 "public_field_definition") \
                    and not any(c.type == "static"
                                for c in member.children):
                nodes.append((member, "function"))
        return nodes

    def bind_class_members(path: str, class_node: Any,
                           effective: int) -> None:
        # A class stored in a container (`const arr =
        # [class { static f() {...} }]; arr[0].f()`,
        # `const o = {A: class {...}}; o.A.f()`) binds its
        # constructor/fields at the container path and its
        # methods/fields under it, like a named class.
        for node, kind in class_callable_nodes(class_node):
            bind_callable(path, effective, node, kind)
        body = next((c for c in class_node.children
                     if c.type == "class_body"), None)
        if body is None:
            return
        for member in body.children:
            name_node = member.child_by_field_name("name")
            if name_node is None:
                continue
            key = _key_name(name_node)
            if key is None:
                dynamic_key_containers.add(path)
                key = "*"
            if member.type == "method_definition":
                if key != "constructor":
                    bind_callable(
                        f"{path}.{key}", effective, member,
                        _method_kind(member))
            elif member.type in ("field_definition",
                                 "public_field_definition"):
                register_value(
                    f"{path}.{key}", effective,
                    member.child_by_field_name("value"))

    def register_value(path: str, effective: int,
                       value: Any) -> None:
        if value is None or not path:
            return
        if value.type in ("arrow_function",
                          "function_expression",
                          "generator_function"):
            bind_callable(path, effective, value)
        elif value.type == "class":
            bind_class_members(path, value, effective)
        elif value.type in ("identifier", "member_expression",
                            "subscript_expression",
                            "parenthesized_expression",
                            "sequence_expression",
                            "ternary_expression",
                            "binary_expression",
                            "assignment_expression",
                            "augmented_assignment_expression",
                            "await_expression",
                            "call_expression",
                            "new_expression"):
            # Includes assignment/logical chains
            # (`g = h = arrow`, `g ||= h ||= arrow`) and
            # await aliases (`const h = await g`): the
            # alias resolution binds the may-callable set.
            add_alias(path, effective, value)
        elif value.type == "method_definition":
            bind_callable(path, effective, value,
                          _method_kind(value))
        elif value.type == "object":
            for pair in value.children:
                if pair.type == "pair":
                    key = _key_name(
                        pair.child_by_field_name("key"))
                    val = pair.child_by_field_name("value")
                    if key is None:
                        dynamic_key_containers.add(path)
                        key = "*"
                    register_value(
                        f"{path}.{key}", effective, val)
                elif pair.type == "method_definition":
                    name_node = pair.child_by_field_name("name")
                    key = _key_name(name_node)
                    if key is None:
                        dynamic_key_containers.add(path)
                        key = "*"
                    bind_callable(
                        f"{path}.{key}", effective, pair,
                        _method_kind(pair))
                elif pair.type == \
                        "shorthand_property_identifier":
                    nm = node_text(src, pair)
                    add_alias(f"{path}.{nm}", effective, pair)
                elif pair.type == "spread_element":
                    inner = [c for c in pair.children
                             if c.type != "..."]
                    if inner:
                        add_job((
                            "spread_obj", path, inner[0],
                            effective))
        elif value.type == "array":
            idx = 0
            for elem in value.children:
                if elem.type in ("[", "]"):
                    continue
                if elem.type == ",":
                    idx += 1
                    continue
                if elem.type == "spread_element":
                    inner = [c for c in elem.children
                             if c.type != "..."]
                    if inner:
                        add_job((
                            "spread_arr", path, inner[0],
                            idx, effective))
                else:
                    register_value(f"{path}.{idx}",
                                   effective, elem)

    def collect_bindings(node: Any,
                         container: tuple = (),
                         class_start: Optional[int] = None,
                         is_top: bool = False,
                         namespace_body: bool = False,
                         parent: Any = None) -> None:
        child_container = container
        child_class_start = class_start
        scope = _scope_for_node(node, parent)
        pushed_scope = False
        if scope is not None and node.type not in (
                "class_declaration",
                "abstract_class_declaration", "class"):
            collect_scopes.append(scope)
            pushed_scope = True
        if node.type in ("function_declaration",
                         "generator_function_declaration",
                         "function_expression",
                         "generator_function",
                         "arrow_function",
                         "method_definition"):
            # Parameters bind from the argument at each
            # call site: plain (`function g(x) { x.f(); }
            # g(o)`), destructuring (`function g({f}) {
            # f(); } g(o)`), defaulted (`function run({f} =
            # {f: arrow}) { f(); } run()`), and rest.
            params = node.child_by_field_name("parameters")
            slots = [c for c in params.children
                     if c.type not in ("(", ")", ",")] \
                if params is not None else []
            single = node.child_by_field_name("parameter")
            if single is not None and not slots:
                slots = [single]
            for idx, slot in enumerate(slots):
                pattern = slot
                if slot.type in ("required_parameter",
                                 "optional_parameter"):
                    pattern = slot.child_by_field_name(
                        "pattern") or slot
                default = None
                if pattern is not None and pattern.type in (
                        "assignment_pattern",
                        "object_assignment_pattern"):
                    default = pattern.child_by_field_name(
                        "right")
                    pattern = pattern.child_by_field_name(
                        "left")
                is_rest = pattern is not None and \
                    pattern.type == "rest_pattern"
                if is_rest:
                    pattern = next(
                        (c for c in pattern.children
                         if c.type != "..."), None)
                if pattern is not None:
                    add_job((
                        "param", pattern, idx, node,
                        container, default, is_rest))
        if node.type in ("internal_module", "module"):
            parts = namespace_parts(node)
            if parts:
                child_container = container + parts
        elif node.type in ("function_declaration",
                           "generator_function_declaration"):
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                name = node_text(src, name_node)
                bind_callable(name, 0, node)
                if container:
                    bind_callable(
                        ".".join(container + (name,)), 0, node)
                child_container = container + (name,)
        elif node.type in ("class_declaration",
                           "abstract_class_declaration",
                           "class"):
            child_class_start = node.start_byte
            name_node = node.child_by_field_name("name")
            qualified = None
            if node.type == "class":
                # The container path is the class's path:
                # `arr = [class {...}]` -> arr.0,
                # `o = {A: class {...}}` -> o.A, so methods
                # bind under it.
                qualified = ".".join(container) or None
                child_container = container
            elif name_node is not None:
                name = node_text(src, name_node)
                qualified = ".".join(container + (name,))
                for sub, kind in class_callable_nodes(node):
                    bind_callable(qualified, node.end_byte,
                                  sub, kind)
                child_container = container + (name,)
            if qualified:
                for child in node.children:
                    if child.type == "class_heritage":
                        for sub in child.children:
                            values = sub.children \
                                if sub.type == "extends_clause" \
                                else [sub]
                            for val in values:
                                base = expr_path(val)
                                if base is not None:
                                    class_bases[qualified] = base
        elif node.type in ("method_definition",
                           "field_definition",
                           "public_field_definition") \
                and container:
            name_node = node.child_by_field_name("name")
            if name_node is None:
                name_node = next((c for c in node.children
                                  if c.type in (
                                      "property_identifier",
                                      "private_property_identifier",
                                      "computed_property_name",
                                      "identifier")), None)
            if name_node is not None:
                name = _key_name(name_node)
                if name is None:
                    dynamic_key_containers.add(
                        ".".join(container))
                    name = "*"
                if node.type == "method_definition":
                    kind = _method_kind(node)
                    # Static methods/getters are installed
                    # before static blocks/fields evaluate,
                    # regardless of textual order in the body.
                    effective = class_start \
                        if class_start is not None and any(
                            c.type == "static"
                            for c in node.children) \
                        else node.end_byte
                    bind_callable(
                        ".".join(container + (name,)),
                        effective, node, kind)
                else:
                    register_value(
                        ".".join(container + (name,)),
                        node.end_byte,
                        node.child_by_field_name("value"))
                child_container = container + (name,)
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if name_node is not None \
                    and name_node.type == "identifier":
                name = node_text(src, name_node)
                register_value(name, node.end_byte, val_node)
                if is_top and not container:
                    kind = definite_kind(val_node)
                    if kind is not None:
                        # Ternary/chain/await-definite
                        # callable collect() could not see
                        # directly: `const g = c ? arrow :
                        # arrow2`, `const h = await arrow`.
                        symbol_candidates.append(
                            (name, val_node, kind))
                if val_node is not None and val_node.type in (
                        "arrow_function", "function_expression",
                        "generator_function", "class", "object",
                        "array", "ternary_expression",
                        "binary_expression",
                        "sequence_expression",
                        "assignment_expression",
                        "augmented_assignment_expression",
                        "await_expression",
                        "parenthesized_expression"):
                    child_container = container + (name,)
            elif name_node is not None and val_node is not None:
                # Destructuring extraction, from a literal or
                # a stored container alike: const [f] =
                # [arrow], const {f: g} = o, const {...rest}
                # = o.  Deferred as a job so the stored
                # container's members are known.
                local_names.update(pattern_names(name_node))
                add_job((
                    "pattern", name_node, val_node,
                    node.end_byte, container, is_top))
        elif node.type == "assignment_expression":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            path = expr_path(left)
            if path is not None:
                register_value(path, node.end_byte, right)
                child_container = tuple(path.split("."))
                if is_top and "." not in path:
                    kind = definite_kind(right)
                    if kind is not None:
                        symbol_candidates.append(
                            (path, right, kind))
            elif left is not None and right is not None:
                if left.type in ("member_expression",
                                 "subscript_expression"):
                    # Dynamic-key store: `o[dyn] = arrow`
                    # binds the wildcard member.
                    obj_path = expr_path(
                        left.child_by_field_name("object"))
                    if obj_path is not None:
                        dynamic_key_containers.add(obj_path)
                        register_value(
                            obj_path + ".*", node.end_byte,
                            right)
                        child_container = tuple(
                            obj_path.split("."))
                else:
                    local_names.update(pattern_names(left))
                    add_job((
                        "pattern", left, right, node.end_byte,
                        container, is_top))
        elif node.type == "augmented_assignment_expression" \
                and any(c.type in ("||=", "??=", "&&=")
                        for c in node.children):
            # Logical-assignment stored callable, incl. the
            # member form: g ||= arrow, o.f ??= arrow.  The
            # right-hand side is treated as stored even
            # though short-circuiting might skip it
            # (conservative for invocation tracking).
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            path = expr_path(left)
            if path is None and left is not None \
                    and left.type in ("member_expression",
                                      "subscript_expression"):
                obj_path = expr_path(
                    left.child_by_field_name("object"))
                if obj_path is not None:
                    dynamic_key_containers.add(obj_path)
                    path = obj_path + ".*"
            if path is not None and right is not None:
                register_value(path, node.end_byte, right)
                child_container = tuple(path.split("."))
                if is_top and "." not in path and \
                        right.type in (
                            "arrow_function",
                            "function_expression",
                            "generator_function", "class"):
                    symbol_candidates.append((
                        path, right,
                        "class" if right.type == "class"
                        else "function"))
        elif node.type == "call_expression":
            # Known-callback parameter binding:
            # `xs.forEach(({f}) => f())`,
            # `arr.forEach(x => x())`,
            # `Promise.resolve(xs[0]).then(({f}) => f())`,
            # `Array.from(xs, x => x())`.  The callback's
            # parameters bind from the receiver element /
            # promise value at the call site.
            known = _known_api(node)
            if known is not None:
                kind, api_prop = known
                _func, _prop, obj, args = _call_parts(node)
                callback = None
                receiver = None
                if kind in ("sync_callback",
                            "async_callback") and args:
                    callback = args[0]
                    receiver = obj
                elif kind == "array_api" \
                        and api_prop == "from" \
                        and len(args) >= 2:
                    callback = args[1]
                    receiver = args[0]
                elif kind == "bind_call" \
                        and api_prop in ("call", "apply"):
                    callback = obj
                elif kind == "reflect_api" \
                        and api_prop == "apply" and args:
                    callback = args[0]
                if callback is not None:
                    add_job((
                        "callback", callback, receiver, kind,
                        api_prop, node, container))
        elif node.type == "for_in_statement":
            # for (const g of arr) g(); for (const {f} of
            # xs) f(); — the loop binding denotes an element
            # of the iterated value.
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is not None and right is not None and \
                    any(c.type == "of" for c in node.children):
                if left.type in ("lexical_declaration",
                                 "variable_declaration"):
                    for d in left.children:
                        if d.type == "variable_declarator":
                            local_names.update(pattern_names(
                                d.child_by_field_name("name")))
                            add_job((
                                "element",
                                d.child_by_field_name("name"),
                                right, right.end_byte,
                                container, False))
                else:
                    local_names.update(pattern_names(left))
                    add_job((
                        "element", left, right,
                        right.end_byte, container, False))
        for child in node.children:
            # Addressable top-level scope, mirroring
            # collect(): program statements, export/ambient
            # wrappers, declaration wrappers, a namespace
            # body, and a top-level expression statement.
            child_is_top = False
            child_namespace_body = False
            if node.type == "program":
                child_is_top = True
            elif node.type in ("export_statement",
                               "ambient_declaration",
                               "expression_statement",
                               "sequence_expression",
                               "assignment_expression",
                               "lexical_declaration",
                               "variable_declaration"):
                child_is_top = is_top
            elif node.type == "statement_block" \
                    and namespace_body:
                child_is_top = True
            elif node.type in ("internal_module", "module") \
                    and is_top \
                    and namespace_parts(node) \
                    and child.type == "statement_block":
                child_namespace_body = True
            # Container path segments for nested literals:
            # object pair key / array index, so a class or
            # method inside binds under its full path
            # (`o.A.f`, `arr.0.f`).
            grandchild_container = child_container
            if node.type == "object" \
                    and child.type == "pair":
                key = _key_name(
                    child.child_by_field_name("key"))
                grandchild_container = child_container + (
                    key if key is not None else "*",)
            elif node.type == "array":
                idx = 0
                for elem in node.children:
                    if elem.id == child.id:
                        break
                    if elem.type == ",":
                        idx += 1
                if child.type not in ("[", "]", ","):
                    grandchild_container = \
                        child_container + (str(idx),)
            if node.type in ("class_declaration",
                             "abstract_class_declaration",
                             "class") \
                    and child.type == "class_body" \
                    and scope is not None:
                collect_scopes.append(scope)
                collect_bindings(
                    child, grandchild_container,
                    child_class_start, child_is_top,
                    child_namespace_body, node)
                collect_scopes.pop()
            else:
                collect_bindings(
                    child, grandchild_container,
                    child_class_start, child_is_top,
                    child_namespace_body, node)
        if pushed_scope:
            collect_scopes.pop()

    collect_bindings(tree.root_node)

    def class_chain(path: str) -> list:
        # A class and its known bases, nearest first, so an
        # inherited static/instance member or getter denotes
        # the base generation's callable.
        chain = []
        seen = set()
        cur: Optional[str] = path
        while cur and cur not in seen:
            seen.add(cur)
            chain.append(cur)
            cur = class_bases.get(cur)
        return chain

    def _dedup_entries(entries: list) -> list:
        seen_ids = set()
        deduped = []
        for node, kind in entries:
            if (node.id, kind) not in seen_ids:
                seen_ids.add((node.id, kind))
                deduped.append((node, kind))
        return deduped

    def resolve_callable(expr: Any,
                         call_pos: Optional[int],
                         _seen: tuple = ()) -> list:
        """Callable nodes an expression may denote: a literal
        callable/class/method, a stored path, an extraction
        or copy-API result (`Object.assign({}, o).f`,
        `Array.from(arr)[0]`, `Object.values(o)[0]`,
        `Reflect.get(o, 'f')`, `m.get('f')`), a known local
        call's return value (`(() => o)().f`), an await /
        assignment-chain / logical result, or a dynamic-key
        member (any member of the container)."""
        if expr is None:
            return []
        pos = call_pos if call_pos is not None \
            else _after_module
        if expr.type in ("arrow_function",
                         "function_expression",
                         "generator_function"):
            return [(expr, "function")]
        if expr.type == "method_definition":
            return [(expr, _method_kind(expr))]
        if expr.type == "class":
            return class_callable_nodes(expr)
        if expr.type in ("parenthesized_expression",
                         "as_expression",
                         "satisfies_expression",
                         "non_null_expression",
                         "instantiation_expression"):
            inner = [c for c in expr.children
                     if c.type not in ("(", ")", "as",
                                       "satisfies", "!")]
            return resolve_callable(
                inner[0], call_pos) if inner else []
        if expr.type == "sequence_expression":
            operands = [c for c in expr.children
                        if c.type != ","]
            return resolve_callable(
                operands[-1], call_pos) if operands else []
        if expr.type == "ternary_expression":
            out = []
            for field in ("consequence", "alternative"):
                out.extend(resolve_callable(
                    expr.child_by_field_name(field), call_pos))
            return out
        if expr.type == "binary_expression" and any(
                c.type in ("&&", "||", "??")
                for c in expr.children):
            out = []
            for child in expr.children:
                if child.type not in ("&&", "||", "??"):
                    out.extend(resolve_callable(
                        child, call_pos))
            return out
        if expr.type == "assignment_expression":
            return resolve_callable(
                expr.child_by_field_name("right"), call_pos,
                _seen)
        if expr.type == "augmented_assignment_expression":
            # Logical assignment evaluates to the old or the
            # new value: both may denote the callable.
            out = resolve_callable(
                expr.child_by_field_name("right"), call_pos,
                _seen)
            left_path = expr_path(
                expr.child_by_field_name("left"))
            if left_path is not None:
                out.extend(entries_of_path(left_path, pos))
            return _dedup_entries(out)
        if expr.type == "await_expression":
            inner = [c for c in expr.children
                     if c.type != "await"]
            if not inner:
                return []
            out = []
            for root in roots_of_expr(inner[0], pos, _seen):
                if root[0] == "promise":
                    for sub in root[1]:
                        out.extend(entries_of_root(sub, pos))
                else:
                    out.extend(entries_of_root(root, pos))
            return _dedup_entries(out)
        if expr.type in ("call_expression",
                         "new_expression"):
            func, prop, obj, args = _call_parts(expr)
            if func is None:
                return []
            known = _known_api(expr)
            if known is not None:
                kind, api_prop = known
                if kind == "bind_call":
                    if api_prop == "bind":
                        return resolve_callable(
                            obj, call_pos, _seen)
                    # .call/.apply result is the target's
                    # return value.
                    out = []
                    for node, _k in resolve_callable(
                            obj, call_pos, _seen):
                        for root in return_roots(
                                node, pos, _seen):
                            out.extend(
                                entries_of_root(root, pos))
                    return _dedup_entries(out)
                if kind == "reflect_api":
                    if api_prop == "get" and len(args) >= 2:
                        key = _const_string_expr(args[1])
                        out = []
                        for root in roots_of_expr(
                                args[0], pos, _seen):
                            mroots = member_roots(
                                root, key, pos) \
                                if key is not None else \
                                list(all_member_roots(
                                    root, pos).values())
                            for mroot in mroots:
                                if isinstance(mroot, list):
                                    for sub in mroot:
                                        out.extend(
                                            entries_of_root(
                                                sub, pos))
                                else:
                                    out.extend(
                                        entries_of_root(
                                            mroot, pos))
                        return _dedup_entries(out)
                    if api_prop in ("apply", "construct") \
                            and args:
                        if api_prop == "construct":
                            return resolve_callable(
                                args[0], call_pos, _seen)
                        out = []
                        for node, _k in resolve_callable(
                                args[0], call_pos, _seen):
                            for root in return_roots(
                                    node, pos, _seen):
                                out.extend(entries_of_root(
                                    root, pos))
                        return _dedup_entries(out)
                    return []
                if kind in ("object_api", "array_api",
                            "promise_api", "async_callback",
                            "sync_callback", "store_method",
                            "collection_ctor", "promise_ctor",
                            "known_ctor", "conversion",
                            "json_api", "join"):
                    # The result is a container/promise/
                    # primitive, not the callable itself;
                    # member extraction from it resolves
                    # through roots_of_expr.
                    out = []
                    for root in roots_of_expr(
                            expr, pos, _seen):
                        out.extend(
                            entries_of_root(root, pos))
                    return _dedup_entries(out)
            if prop == "get" and obj is not None:
                # Stored Map/Set value: `m.get('f')()`.
                out = []
                for root in roots_of_expr(obj, pos, _seen):
                    if root[0] == "collection":
                        for sub in root[1]:
                            out.extend(
                                entries_of_root(sub, pos))
                    elif root[0] == "path":
                        for eff, vroots in \
                                bound_collections.get(
                                    root[1], []):
                            if eff <= pos and \
                                    _entry_visible(
                                        root[1], eff, None,
                                        pos):
                                for sub in vroots:
                                    out.extend(
                                        entries_of_root(
                                            sub, pos))
                if out:
                    return _dedup_entries(out)
            # Known local call/constructor: the return value
            # (or the constructed instance's callable
            # nodes) may denote the callable.
            out = []
            for node, _k in resolve_callable(
                    func, call_pos, _seen):
                if expr.type == "new_expression":
                    out.append((node, _k))
                elif not _is_generator_node(node) \
                        and not _is_async_node(node):
                    for root in return_roots(
                            node, pos, _seen):
                        out.extend(
                            entries_of_root(root, pos))
            return _dedup_entries(out)
        if expr.type in ("member_expression",
                         "subscript_expression"):
            obj = expr.child_by_field_name("object")
            prop = _prop_name(expr)
            out = []
            path = expr_path(expr)
            if path is not None:
                out.extend(entries_of_path(path, pos))
            if obj is not None:
                for root in roots_of_expr(obj, pos, _seen):
                    if prop is not None:
                        mroots = member_roots(
                            root, prop, pos)
                    else:
                        mroots = []
                        for values in all_member_roots(
                                root, pos).values():
                            mroots.extend(values)
                    for mroot in mroots:
                        out.extend(
                            entries_of_root(mroot, pos))
            return _dedup_entries(out)
        path = expr_path(expr)
        if path is None:
            return []
        return entries_of_path(path, pos)

    # Stored-container roots: a value that destructuring,
    # spread/rest, for-of, or consumption may extract from.
    # A root is ("path", "o.f"), ("expr", literal node),
    # ("instance", "A"), ("iterator", generator node),
    # ("values"/"entries", roots) for Object.values/
    # entries, ("entry", roots) for one entries pair,
    # ("array_from"/"array_of", roots), ("merged", roots)
    # for Object.assign/create, ("collection", value
    # roots) for Map/Set, ("promise", value roots), or
    # ("any_member", roots) for a dynamic-key member.
    # Extraction binds the target to the source member's
    # callable nodes (never a getter/setter: reading a
    # property invokes the getter and yields its return
    # value, recorded as consumption in scan_call_sites,
    # not as the extracted callable).
    def entries_of_path(path: str, pos: int) -> list:
        def visible(candidate: str) -> list:
            return [(n, k) for eff, n, k in
                    bound_callables.get(candidate, [])
                    if eff <= pos and _entry_visible(
                        candidate, eff, n, pos)]

        out = visible(path)
        obj_path, sep, prop = path.rpartition(".")
        if sep:
            # Dynamic-key wildcard member: `o[dyn] = arrow`
            # / `{[dyn]: arrow}` may be any member name.
            out.extend(visible(obj_path + ".*"))
            # Inherited static member: class B extends A;
            # B.f() denotes A.f.
            for base in class_chain(obj_path)[1:]:
                out.extend(visible(f"{base}.{prop}"))
                out.extend(visible(f"{base}.*"))
            # Instance member: a = new A(); a.f(), including
            # inherited and A.prototype.f forms.
            for eff, class_path in bound_instances.get(
                    obj_path, []):
                if eff <= pos and _entry_visible(
                        obj_path, eff, None, pos):
                    for base in class_chain(class_path):
                        for cand in (
                                f"{base}.{prop}",
                                f"{base}.prototype.{prop}",
                                f"{base}.*"):
                            out.extend(visible(cand))
        return _dedup_entries(out)

    _return_seen_stack: list = []

    def return_roots(node: Any, pos: int,
                     _seen: tuple = ()) -> list:
        """Roots of a known local callable's return value:
        an arrow expression body, or `return` expressions
        in its body (not nested callables).  A recursive
        return (`function f() { return f(); }`) terminates
        via the seen stack."""
        if node is None or node.id in _return_seen_stack:
            return []
        body = node.child_by_field_name("body")
        if body is None:
            return []
        _return_seen_stack.append(node.id)
        try:
            if body.type != "statement_block":
                return roots_of_expr(body, pos)
            out = []
            stack = list(body.children)
            while stack:
                cur = stack.pop()
                if cur.type in ("function_declaration",
                                "generator_function_declaration",
                                "function_expression",
                                "generator_function",
                                "arrow_function",
                                "method_definition",
                                "class_declaration",
                                "abstract_class_declaration",
                                "class"):
                    continue
                if cur.type == "return_statement":
                    for child in cur.children:
                        if child.type not in ("return", ";"):
                            out.extend(roots_of_expr(
                                child, pos))
                    continue
                stack.extend(cur.children)
            return out
        finally:
            _return_seen_stack.pop()

    def _slots(node: Any) -> list:
        # Array/array-pattern slots, holes as None.
        slots: list = []
        cur = None
        for c in node.children:
            if c.type in ("[", "]"):
                continue
            if c.type == ",":
                slots.append(cur)
                cur = None
            else:
                cur = c
        if cur is not None:
            slots.append(cur)
        return slots

    def roots_of_expr(expr: Any, pos: int,
                      _seen: tuple = ()) -> list:
        if expr is None:
            return []
        if expr.type in ("parenthesized_expression",
                         "as_expression",
                         "satisfies_expression",
                         "non_null_expression",
                         "instantiation_expression"):
            inner = [c for c in expr.children
                     if c.type not in ("(", ")", "as",
                                       "satisfies", "!")]
            return roots_of_expr(inner[0], pos) if inner \
                else []
        if expr.type == "sequence_expression":
            operands = [c for c in expr.children
                        if c.type != ","]
            return roots_of_expr(operands[-1], pos) \
                if operands else []
        if expr.type == "ternary_expression":
            out = []
            for field in ("consequence", "alternative"):
                out.extend(roots_of_expr(
                    expr.child_by_field_name(field), pos))
            return out
        if expr.type == "binary_expression" and any(
                c.type in ("&&", "||", "??")
                for c in expr.children):
            out = []
            for c in expr.children:
                if c.type not in ("&&", "||", "??"):
                    out.extend(roots_of_expr(c, pos))
            return out
        if expr.type in ("assignment_expression",
                         "augmented_assignment_expression"):
            out = roots_of_expr(
                expr.child_by_field_name("right"), pos)
            left_path = expr_path(
                expr.child_by_field_name("left"))
            if left_path is not None:
                out.append(("path", left_path))
            return out
        if expr.type == "await_expression":
            inner = [c for c in expr.children
                     if c.type != "await"]
            if not inner:
                return []
            roots = roots_of_expr(inner[0], pos)
            promise_roots = [r for r in roots
                             if r[0] == "promise"]
            if promise_roots:
                # `await p` / `await Promise.resolve(x)`
                # evaluates to the resolved value.
                out = []
                for _kind, vroots in promise_roots:
                    out.extend(vroots)
                return out
            return roots
        if expr.type == "call_expression":
            func, prop, obj, args = _call_parts(expr)
            if func is None:
                return []
            known = _known_api(expr)
            if known is not None:
                kind, api_prop = known
                if kind == "object_api":
                    if api_prop == "assign":
                        roots = []
                        for arg in args:
                            roots.extend(
                                roots_of_expr(arg, pos))
                        return [("merged", roots)]
                    if api_prop == "values" and args:
                        return [("values", roots_of_expr(
                            args[0], pos))]
                    if api_prop == "entries" and args:
                        return [("entries", roots_of_expr(
                            args[0], pos))]
                    if api_prop == "create" and args:
                        return [("merged", roots_of_expr(
                            args[0], pos))]
                    if api_prop in ("freeze", "seal",
                                    "preventExtensions",
                                    "defineProperty",
                                    "defineProperties") \
                            and args:
                        return roots_of_expr(args[0], pos)
                    if api_prop == "keys":
                        return [("array_of", [])]
                    return []
                if kind == "array_api":
                    if api_prop == "from" and args:
                        return [("array_from",
                                 roots_of_expr(args[0], pos))]
                    if api_prop == "of":
                        roots = []
                        for arg in args:
                            roots.append(
                                roots_of_expr(arg, pos))
                        return [("array_of", roots)]
                    return []
                if kind == "reflect_api":
                    if api_prop == "get" and len(args) >= 2:
                        key = _const_string_expr(args[1])
                        out = []
                        for root in roots_of_expr(
                                args[0], pos):
                            if key is not None:
                                out.extend(member_roots(
                                    root, key, pos))
                            else:
                                for values in \
                                        all_member_roots(
                                            root,
                                            pos).values():
                                    out.extend(values)
                        return out
                    if api_prop in ("apply", "construct") \
                            and args:
                        out = []
                        for node, _k in resolve_callable(
                                args[0], pos):
                            if _is_generator_node(node):
                                out.append(("iterator", node))
                            elif api_prop == "apply":
                                out.extend(return_roots(
                                    node, pos))
                        return out
                    return []
                if kind == "promise_api":
                    if api_prop == "resolve" and args:
                        return [("promise", roots_of_expr(
                            args[0], pos))]
                    if api_prop in ("all", "allSettled",
                                    "race", "any") and args:
                        elements = []
                        for root in roots_of_expr(
                                args[0], pos):
                            for eroot in element_roots(
                                    root, pos):
                                elements.append([eroot])
                        return [("promise", [(
                            "array_of", elements)])]
                    return [("promise", [])]
                if kind == "bind_call":
                    if api_prop == "bind":
                        return roots_of_expr(obj, pos)
                    out = []
                    for node, _k in resolve_callable(obj, pos):
                        out.extend(return_roots(node, pos))
                    return out
                if kind == "async_callback":
                    return [("promise", [])]
                if kind in ("sync_callback", "store_method"):
                    # Array methods return the receiver or a
                    # derived array of its elements.
                    return roots_of_expr(obj, pos) \
                        if obj is not None else []
                return []
            if prop == "get" and obj is not None:
                out = []
                for root in roots_of_expr(obj, pos):
                    if root[0] == "collection":
                        out.extend(root[1])
                    elif root[0] == "path":
                        for eff, vroots in \
                                bound_collections.get(
                                    root[1], []):
                            if eff <= pos:
                                out.extend(vroots)
                if out:
                    return out
            # Known local call: generator iterator, async
            # promise of the return value, or the return
            # value itself (`(() => o)()`).
            out = []
            for node, _k in resolve_callable(func, pos):
                if _is_generator_node(node):
                    out.append(("iterator", node))
                elif _is_async_node(node):
                    out.append(("promise",
                                return_roots(node, pos)))
                else:
                    out.extend(return_roots(node, pos))
            return out
        if expr.type == "new_expression":
            func, _prop, _obj, args = _call_parts(expr)
            known = _known_api(expr)
            if known is not None:
                kind, api_prop = known
                if kind == "collection_ctor":
                    # Map entries are [key, value] pairs;
                    # Set elements are the values.  The
                    # members are stored, not invoked.
                    values = []
                    if args:
                        for root in roots_of_expr(
                                args[0], pos):
                            for eroot in element_roots(
                                    root, pos):
                                if api_prop in (
                                        "Map", "WeakMap"):
                                    values.extend(
                                        member_roots(
                                            eroot, "1", pos))
                                else:
                                    values.append(eroot)
                    return [("collection", values)]
                if kind == "promise_ctor":
                    return [("promise", [])]
                if api_prop == "Array":
                    roots = [roots_of_expr(arg, pos)
                             for arg in args]
                    return [("array_of", roots)]
                if api_prop == "Object" and args:
                    return roots_of_expr(args[0], pos)
                return []
            ctor_path = expr_path(func)
            if ctor_path is not None:
                return [("instance", ctor_path)]
            if func is not None and func.type == "class":
                return [("expr", func)]
            return []
        if expr.type in ("object", "array", "class",
                         "arrow_function",
                         "function_expression",
                         "generator_function",
                         "method_definition"):
            return [("expr", expr)]
        path = expr_path(expr)
        if path is not None:
            roots = [("path", path)]
            for eff, vroots in bound_collections.get(
                    path, []):
                if eff <= pos and _entry_visible(
                        path, eff, None, pos):
                    roots.append(("collection", vroots))
            for eff, vroots in bound_promises.get(path, []):
                if eff <= pos and _entry_visible(
                        path, eff, None, pos):
                    roots.append(("promise", vroots))
            return roots
        if expr.type in ("member_expression",
                         "subscript_expression"):
            prop = _prop_name(expr)
            out = []
            for root in roots_of_expr(
                    expr.child_by_field_name("object"), pos):
                if prop is not None:
                    out.extend(member_roots(root, prop, pos))
                else:
                    # Dynamic key: any member may be read.
                    for values in all_member_roots(
                            root, pos).values():
                        out.extend(values)
            return out
        return []

    def entries_of_root(root: tuple, pos: int) -> list:
        kind, val = root
        if kind == "path":
            return entries_of_path(val, pos)
        if kind == "instance":
            return entries_of_path(val, pos)
        if kind == "iterator":
            return [(val, "iterator")]
        if kind == "expr":
            if val.type in ("arrow_function",
                            "function_expression",
                            "generator_function"):
                return [(val, "function")]
            if val.type == "method_definition":
                return [(val, _method_kind(val))]
            if val.type == "class":
                return class_callable_nodes(val)
            return resolve_callable(val, pos)
        if kind == "merged":
            out = []
            for sub in val:
                out.extend(entries_of_root(sub, pos))
            return _dedup_entries(out)
        if kind == "any_member":
            out = []
            for sub in val:
                for mroots in all_member_roots(
                        sub, pos).values():
                    for mroot in mroots:
                        out.extend(
                            entries_of_root(mroot, pos))
            return _dedup_entries(out)
        return []

    def member_roots(root: tuple, key: str, pos: int) -> list:
        kind, val = root
        if kind == "path":
            return [("path", f"{val}.{key}")]
        if kind == "instance":
            return [("path", f"{val}.{key}")]
        if kind == "values":
            out = []
            for sub in val:
                for mroots in all_member_roots(
                        sub, pos).values():
                    out.extend(mroots)
            return out
        if kind == "array_from":
            out = []
            for sub in val:
                out.extend(element_roots(sub, pos))
            return out
        if kind == "entries":
            # One [key, value] pair per member; a numeric
            # key selects a pair (conservatively, any).
            return [("entry", mroots)
                    for sub in val
                    for mroots in all_member_roots(
                        sub, pos).values()]
        if kind == "entry":
            return list(val) if key == "1" else []
        if kind == "array_of":
            if key.isdigit() and int(key) < len(val):
                return list(val[int(key)])
            out = []
            for roots in val:
                out.extend(roots)
            return out
        if kind == "merged":
            out = []
            for sub in val:
                out.extend(member_roots(sub, key, pos))
            return out
        if kind == "any_member":
            out = []
            for sub in val:
                for mroots in all_member_roots(
                        sub, pos).values():
                    for mroot in mroots:
                        out.extend(member_roots(
                            mroot, key, pos))
            return out
        if kind != "expr":
            return []
        if val.type == "object":
            out = []
            for pair in val.children:
                if pair.type == "pair":
                    k = pair.child_by_field_name("key")
                    if k is not None and _key_name(k) in (
                            key, None):
                        out.extend(roots_of_expr(
                            pair.child_by_field_name("value"),
                            pos))
                elif pair.type == "method_definition":
                    name_node = pair.child_by_field_name(
                        "name")
                    if name_node is not None and \
                            _key_name(name_node) in (
                                key, None):
                        out.append(("expr", pair))
                elif pair.type == \
                        "shorthand_property_identifier" \
                        and node_text(src, pair) == key:
                    out.append(("path", key))
                elif pair.type == "spread_element":
                    inner = [c for c in pair.children
                             if c.type != "..."]
                    if inner:
                        for sub in roots_of_expr(
                                inner[0], pos):
                            out.extend(member_roots(
                                sub, key, pos))
            return out
        if val.type == "array":
            if not key.isdigit():
                return []
            idx = int(key)
            slots = _slots(val)
            out = []
            for i, slot in enumerate(slots):
                if slot is None:
                    continue
                if slot.type == "spread_element":
                    if i <= idx:
                        inner = [c for c in slot.children
                                 if c.type != "..."]
                        if inner:
                            for sub in roots_of_expr(
                                    inner[0], pos):
                                out.extend(element_roots(
                                    sub, pos))
                elif i == idx:
                    out.extend(roots_of_expr(slot, pos))
            return out
        if val.type == "class":
            out = []
            body = next((c for c in val.children
                         if c.type == "class_body"), None)
            if body is not None:
                for member in body.children:
                    name_node = member.child_by_field_name(
                        "name")
                    if name_node is None or \
                            _key_name(name_node) not in (
                                key, None):
                        continue
                    if member.type == "method_definition":
                        out.append(("expr", member))
                    elif member.type in (
                            "field_definition",
                            "public_field_definition"):
                        out.extend(roots_of_expr(
                            member.child_by_field_name(
                                "value"), pos))
            return out
        out = []
        for sub in roots_of_expr(val, pos):
            if sub != root:
                out.extend(member_roots(sub, key, pos))
        return out

    def all_member_roots(root: tuple, pos: int) -> dict:
        kind, val = root
        out: dict = {}

        def add(key: str, roots: list) -> None:
            if roots:
                out.setdefault(key, []).extend(roots)

        if kind in ("path", "instance"):
            prefixes = [val]
            if kind == "path":
                prefixes.extend(class_chain(val)[1:])
                for eff, class_path in bound_instances.get(
                        val, []):
                    if eff <= pos:
                        prefixes.extend(
                            class_chain(class_path))
            keys = set()
            for prefix in prefixes:
                for registry in (bound_callables,
                                 bound_instances,
                                 bound_iterators,
                                 bound_collections,
                                 bound_promises):
                    for other in registry:
                        if other.startswith(prefix + "."):
                            keys.add(other[
                                len(prefix) + 1:].split(
                                    ".")[0])
            for key in keys:
                add(key, member_roots(root, key, pos))
            return out
        if kind == "values":
            idx = 0
            for sub in val:
                for mroots in all_member_roots(
                        sub, pos).values():
                    add(str(idx), mroots)
                    idx += 1
            return out
        if kind == "array_from":
            idx = 0
            for sub in val:
                for eroot in element_roots(sub, pos):
                    add(str(idx), [eroot])
                    idx += 1
            return out
        if kind == "entries":
            idx = 0
            for sub in val:
                for mroots in all_member_roots(
                        sub, pos).values():
                    add(str(idx), [("entry", mroots)])
                    idx += 1
            return out
        if kind == "entry":
            add("1", list(val))
            return out
        if kind == "array_of":
            for idx, roots in enumerate(val):
                add(str(idx), list(roots))
            return out
        if kind == "merged":
            for sub in val:
                for key, mroots in all_member_roots(
                        sub, pos).items():
                    add(key, mroots)
            return out
        if kind == "any_member":
            for sub in val:
                for mroots in all_member_roots(
                        sub, pos).values():
                    for mroot in mroots:
                        for key, subroots in \
                                all_member_roots(
                                    mroot, pos).items():
                            add(key, subroots)
            return out
        if kind != "expr":
            return out
        if val.type == "object":
            for pair in val.children:
                if pair.type == "pair":
                    k = pair.child_by_field_name("key")
                    if k is not None:
                        add(_key_name(k) or "*",
                            roots_of_expr(
                                pair.child_by_field_name(
                                    "value"), pos))
                elif pair.type == "method_definition":
                    name_node = pair.child_by_field_name(
                        "name")
                    if name_node is not None:
                        add(_key_name(name_node) or "*",
                            [("expr", pair)])
                elif pair.type == \
                        "shorthand_property_identifier":
                    nm = node_text(src, pair)
                    add(nm, [("path", nm)])
                elif pair.type == "spread_element":
                    inner = [c for c in pair.children
                             if c.type != "..."]
                    if inner:
                        for sub in roots_of_expr(
                                inner[0], pos):
                            for key, mroots in \
                                    all_member_roots(
                                        sub, pos).items():
                                add(key, mroots)
            return out
        if val.type == "array":
            idx = 0
            for slot in _slots(val):
                if slot is None:
                    idx += 1
                elif slot.type == "spread_element":
                    inner = [c for c in slot.children
                             if c.type != "..."]
                    if inner:
                        for sub in roots_of_expr(
                                inner[0], pos):
                            for eroot in element_roots(
                                    sub, pos):
                                add(str(idx), [eroot])
                                idx += 1
                else:
                    add(str(idx), roots_of_expr(slot, pos))
                    idx += 1
            return out
        if val.type == "class":
            body = next((c for c in val.children
                         if c.type == "class_body"), None)
            if body is not None:
                for member in body.children:
                    name_node = member.child_by_field_name(
                        "name")
                    if name_node is not None:
                        key = _key_name(name_node) or "*"
                        add(key, member_roots(
                            root, key, pos))
            return out
        return out

    def element_roots(root: tuple, pos: int) -> list:
        kind, val = root
        if kind == "values":
            out = []
            for sub in val:
                for mroots in all_member_roots(
                        sub, pos).values():
                    out.extend(mroots)
            return out
        if kind == "entries":
            return [("entry", mroots)
                    for sub in val
                    for mroots in all_member_roots(
                        sub, pos).values()]
        if kind == "entry":
            return list(val)
        if kind == "collection":
            return list(val)
        if kind == "array_of":
            out = []
            for roots in val:
                out.extend(roots)
            return out
        if kind == "merged":
            out = []
            for sub in val:
                out.extend(element_roots(sub, pos))
            return out
        if kind == "array_from":
            out = []
            for sub in val:
                out.extend(element_roots(sub, pos))
            return out
        if kind == "expr" and val.type == "array":
            out = []
            for slot in _slots(val):
                if slot is None:
                    continue
                if slot.type == "spread_element":
                    inner = [c for c in slot.children
                             if c.type != "..."]
                    if inner:
                        for sub in roots_of_expr(
                                inner[0], pos):
                            out.extend(element_roots(
                                sub, pos))
                else:
                    out.extend(roots_of_expr(slot, pos))
            return out
        members = all_member_roots(root, pos)
        out = []
        for key in sorted(
                (k for k in members if k.isdigit()),
                key=int):
            out.extend(members[key])
        return out

    def iterator_nodes_of_root(root: tuple, pos: int) -> list:
        kind, val = root
        if kind == "iterator":
            return [val]
        if kind == "path":
            return [n for eff, n in
                    bound_iterators.get(val, [])
                    if eff <= pos and _entry_visible(
                        val, eff, n, pos)]
        if kind == "expr":
            out = []
            for sub in roots_of_expr(val, pos):
                out.extend(iterator_nodes_of_root(sub, pos))
            return out
        return []

    def iterator_nodes_of_expr(expr: Any, pos: int) -> list:
        out = []
        for root in roots_of_expr(expr, pos):
            out.extend(iterator_nodes_of_root(root, pos))
        return out

    def copy_root_to_target(target: str, root: tuple,
                            effective: int, depth: int = 0,
                            visited: Optional[set] = None,
                            source_pos: Optional[int] = None
                            ) -> None:
        # effective = when the target binding is usable;
        # source_pos = when the source value is read (they
        # differ for destructuring parameters: read at the
        # call site, usable inside the body).
        src_pos = effective if source_pos is None \
            else source_pos
        if visited is None:
            visited = set()
        marker = (target, root[0],
                  root[1] if isinstance(root[1], str)
                  else getattr(root[1], "id", id(root[1])))
        if marker in visited:
            return
        visited.add(marker)
        for node, kind in entries_of_root(root, src_pos):
            if kind not in ("getter", "setter", "iterator"):
                bind_callable(target, effective, node, kind)
        def _register(registry: dict, value: Any) -> None:
            entries = registry.setdefault(target, [])
            if not any(eff == effective and (
                    existing is value
                    or existing == value)
                    for eff, existing in entries):
                entries.append((effective, value))

        if root[0] == "path":
            for registry in (bound_iterators,
                             bound_instances,
                             bound_collections,
                             bound_promises):
                for eff, value in registry.get(root[1], []):
                    if eff <= src_pos and \
                            _entry_visible(
                                root[1], eff,
                                value if hasattr(
                                    value, "start_byte")
                                else None, src_pos):
                        _register(registry, value)
        elif root[0] == "instance":
            _register(bound_instances, root[1])
        elif root[0] == "iterator":
            _register(bound_iterators, root[1])
        elif root[0] == "collection":
            _register(bound_collections, list(root[1]))
        elif root[0] == "promise":
            _register(bound_promises, list(root[1]))
        elif root[0] == "merged":
            for sub in root[1]:
                copy_root_to_target(
                    target, sub, effective, depth, visited,
                    src_pos)
        # Depth cap is a margin beyond the deepest path
        # spelled in the file (see _copy_depth_cap), so a
        # copy a call site could name is never truncated;
        # cyclic containers still terminate.
        if depth >= _copy_depth_cap or \
                target.count(".") >= _copy_depth_cap:
            return
        for key, mroots in all_member_roots(
                root, src_pos).items():
            for mroot in mroots:
                copy_root_to_target(
                    f"{target}.{key}", mroot, effective,
                    depth + 1, visited, src_pos)

    def _target_path(pattern: Any) -> Optional[str]:
        if pattern is None:
            return None
        if pattern.type in (
                "identifier",
                "shorthand_property_identifier_pattern"):
            return node_text(src, pattern)
        return expr_path(pattern)

    def bind_pattern(pattern: Any, roots: list,
                     effective: int, container: tuple,
                     is_top: bool,
                     source_pos: Optional[int] = None,
                     definite: bool = True) -> None:
        src_pos = effective if source_pos is None \
            else source_pos
        if pattern is None:
            return
        if pattern.type in (
                "identifier",
                "shorthand_property_identifier_pattern",
                "member_expression",
                "subscript_expression"):
            target = _target_path(pattern)
            if target is None:
                if pattern.type in ("member_expression",
                                    "subscript_expression"):
                    obj_path = expr_path(
                        pattern.child_by_field_name(
                            "object"))
                    if obj_path is not None:
                        dynamic_key_containers.add(obj_path)
                        target = obj_path + ".*"
                if target is None:
                    return
            for root in roots:
                copy_root_to_target(
                    target, root, effective,
                    source_pos=src_pos)
            if definite and is_top and not container \
                    and "." not in target \
                    and any(kind == "function"
                            for root in roots
                            for _n, kind in entries_of_root(
                                root, src_pos)):
                symbol_candidates.append(
                    (target, pattern, "function"))
            return
        if pattern.type == "object_pattern":
            extracted = set()
            for child in pattern.children:
                if child.type == "pair_pattern":
                    k = child.child_by_field_name("key")
                    if k is not None:
                        extracted.add(_key_name(k))
                elif child.type == \
                        "shorthand_property_identifier_pattern":
                    extracted.add(node_text(src, child))
                elif child.type in (
                        "assignment_pattern",
                        "object_assignment_pattern"):
                    left = child.child_by_field_name("left")
                    if left is not None and left.type in (
                            "identifier",
                            "shorthand_property_identifier_pattern"):
                        extracted.add(node_text(src, left))
            for child in pattern.children:
                if child.type == "pair_pattern":
                    k = child.child_by_field_name("key")
                    if k is None:
                        continue
                    key = _key_name(k)
                    mroots = []
                    for root in roots:
                        if key is not None:
                            mroots.extend(member_roots(
                                root, key, src_pos))
                        else:
                            # Dynamic computed key: the
                            # target may denote any member;
                            # bind for invocation tracking
                            # but never as a definite symbol.
                            for values in all_member_roots(
                                    root, src_pos).values():
                                mroots.extend(values)
                    bind_pattern(
                        child.child_by_field_name("value"),
                        mroots, effective, container, is_top,
                        src_pos, definite and key is not None)
                elif child.type == \
                        "shorthand_property_identifier_pattern":
                    nm = node_text(src, child)
                    mroots = []
                    for root in roots:
                        mroots.extend(member_roots(
                            root, nm, src_pos))
                    bind_pattern(child, mroots, effective,
                                 container, is_top, src_pos,
                                 definite)
                elif child.type == "rest_pattern":
                    inner = next(
                        (c for c in child.children
                         if c.type != "..."), None)
                    target = _target_path(inner)
                    if target is None:
                        continue
                    for root in roots:
                        for key, mroots in \
                                all_member_roots(
                                    root, effective).items():
                            if key in extracted:
                                continue
                            for mroot in mroots:
                                copy_root_to_target(
                                    f"{target}.{key}", mroot,
                                    effective,
                                    source_pos=src_pos)
                elif child.type in (
                        "assignment_pattern",
                        "object_assignment_pattern"):
                    left = child.child_by_field_name("left")
                    default = child.child_by_field_name(
                        "right")
                    mroots = []
                    if left is not None and left.type in (
                            "identifier",
                            "shorthand_property_identifier_pattern"):
                        nm = node_text(src, left)
                        for root in roots:
                            mroots.extend(member_roots(
                                root, nm, effective))
                    else:
                        mroots = list(roots)
                    mroots.extend(roots_of_expr(
                        default, src_pos))
                    bind_pattern(left, mroots, effective,
                                 container, is_top, src_pos,
                                 definite)
            return
        if pattern.type == "array_pattern":
            for idx, slot in enumerate(_slots(pattern)):
                if slot is None:
                    continue
                if slot.type == "rest_pattern":
                    inner = next(
                        (c for c in slot.children
                         if c.type != "..."), None)
                    target = _target_path(inner)
                    if target is None:
                        continue
                    eroot_list = []
                    for root in roots:
                        eroot_list.extend(element_roots(
                            root, src_pos))
                    for i, eroot in enumerate(eroot_list):
                        copy_root_to_target(
                            f"{target}.{i}", eroot, effective,
                            source_pos=src_pos)
                elif slot.type in (
                        "assignment_pattern",
                        "object_assignment_pattern"):
                    mroots = []
                    for root in roots:
                        mroots.extend(member_roots(
                            root, str(idx), effective))
                    mroots.extend(roots_of_expr(
                        slot.child_by_field_name("right"),
                        effective))
                    bind_pattern(
                        slot.child_by_field_name("left"),
                        mroots, effective, container, is_top,
                        src_pos, definite)
                else:
                    mroots = []
                    for root in roots:
                        mroots.extend(member_roots(
                            root, str(idx), src_pos))
                    bind_pattern(slot, mroots, effective,
                                 container, is_top, src_pos,
                                 definite)
            return
        if pattern.type in ("assignment_pattern",
                            "object_assignment_pattern"):
            bind_pattern(
                pattern.child_by_field_name("left"),
                list(roots) + roots_of_expr(
                    pattern.child_by_field_name("right"),
                    src_pos),
                effective, container, is_top, src_pos,
                definite)
            return
        if pattern.type == "rest_pattern":
            inner = next((c for c in pattern.children
                          if c.type != "..."), None)
            target = _target_path(inner)
            if target is not None:
                eroot_list = []
                for root in roots:
                    eroot_list.extend(element_roots(
                        root, src_pos))
                for i, eroot in enumerate(eroot_list):
                    copy_root_to_target(
                        f"{target}.{i}", eroot, effective,
                        source_pos=src_pos)
            return
        if pattern.type == "pair_pattern":
            k = pattern.child_by_field_name("key")
            if k is not None:
                key = _key_name(k)
                mroots = []
                for root in roots:
                    if key is not None:
                        mroots.extend(member_roots(
                            root, key, src_pos))
                    else:
                        for values in all_member_roots(
                                root, src_pos).values():
                            mroots.extend(values)
                bind_pattern(
                    pattern.child_by_field_name("value"),
                    mroots, effective, container, is_top,
                    src_pos, definite and key is not None)

    # Aliases, iterator bindings, and deferred binding jobs,
    # resolved to a fixpoint after all direct bindings are
    # known, so extraction through an alias/rest/spread
    # chain still denotes the stored callable.
    # Every call/new site with its scope snapshot, for
    # parameter binding at call sites.
    _all_call_sites: list = []
    _walk_stack = [(tree.root_node, None, ())]
    while _walk_stack:
        _node, _parent, _scopes = _walk_stack.pop()
        _scope = _scope_for_node(_node, _parent)
        _child_scopes = _scopes
        if _scope is not None and _node.type not in (
                "class_declaration",
                "abstract_class_declaration", "class"):
            _child_scopes = _scopes + (_scope,)
        if _node.type in ("call_expression",
                          "new_expression"):
            _all_call_sites.append((_node, _scopes))
        for _child in _node.children:
            _child_scope_tuple = _child_scopes
            if _node.type in ("class_declaration",
                              "abstract_class_declaration",
                              "class") \
                    and _child.type == "class_body" \
                    and _scope is not None:
                _child_scope_tuple = _scopes + (_scope,)
            _walk_stack.append(
                (_child, _node, _child_scope_tuple))

    def resolve_aliases() -> None:
        for path, effective, value, scopes in alias_bindings:
            active_scopes[:] = list(scopes)
            for node, kind in resolve_callable(
                    value, effective):
                if kind not in ("getter", "setter"):
                    bind_callable(path, effective, node, kind)
            # Copy-API / extraction / return-value roots:
            # `const p = Object.assign({}, o)`,
            # `const b = Array.from(arr)`,
            # `const h = Reflect.get(o, 'f')`,
            # `const p = (() => o)()` bind the target's
            # members/collection/promise like the source.
            for root in roots_of_expr(value, effective):
                copy_root_to_target(
                    path, root, effective)
            if value.type == "new_expression":
                ctor_path = expr_path(
                    value.child_by_field_name("constructor"))
                if ctor_path is not None and (
                        effective, ctor_path) not in \
                        bound_instances.get(path, []):
                    bound_instances.setdefault(
                        path, []).append(
                            (effective, ctor_path))
            source_path = expr_path(value)
            if source_path is not None:
                # Class/object alias: const B = A; B.f()
                # denotes A.f.  Instance alias likewise.
                for other, entries in list(
                        bound_callables.items()):
                    if other.startswith(source_path + "."):
                        target = path + other[
                            len(source_path):]
                        if target.count(".") >= \
                                _copy_depth_cap:
                            continue
                        for eff, node, kind in entries:
                            if eff <= effective and \
                                    _entry_visible(
                                        other, eff, node,
                                        effective):
                                bind_callable(
                                    target, effective, node,
                                    kind)
                for registry in (bound_instances,
                                 bound_iterators,
                                 bound_collections,
                                 bound_promises):
                    for eff, value in registry.get(
                            source_path, []):
                        if eff <= effective and not any(
                                e == effective
                                and existing == value
                                for e, existing in
                                registry.get(path, [])):
                            registry.setdefault(
                                path, []).append(
                                    (effective, value))
            # Iterator alias: const it = gen() /
            # Reflect.apply(gen) / A.gen() for a generator
            # method.  Creating the iterator does not run
            # the body; `.next()` records it in scan.
            gen_nodes = []
            if value.type == "call_expression":
                func, _prop, _obj, args = _call_parts(value)
                known = _known_api(value)
                if known == ("reflect_api", "apply") \
                        and args:
                    gen_nodes = resolve_callable(
                        args[0], effective)
                elif func is not None:
                    gen_nodes = resolve_callable(
                        func, effective)
            for node, _kind in gen_nodes:
                if _is_generator_node(node) and not any(
                        eff == effective
                        and existing.id == node.id
                        for eff, existing in
                        bound_iterators.get(path, [])):
                    bound_iterators.setdefault(
                        path, []).append((effective, node))
            active_scopes[:] = []

    def _param_patterns(func_node: Any) -> list:
        params = func_node.child_by_field_name("parameters")
        slots = [c for c in params.children
                 if c.type not in ("(", ")", ",")] \
            if params is not None else []
        single = func_node.child_by_field_name("parameter")
        if single is not None and not slots:
            slots = [single]
        out = []
        for slot in slots:
            pattern = slot
            if slot.type in ("required_parameter",
                             "optional_parameter"):
                pattern = slot.child_by_field_name(
                    "pattern") or slot
            default = None
            if pattern is not None and pattern.type in (
                    "assignment_pattern",
                    "object_assignment_pattern"):
                default = pattern.child_by_field_name("right")
                pattern = pattern.child_by_field_name("left")
            is_rest = pattern is not None and \
                pattern.type == "rest_pattern"
            if is_rest:
                pattern = next(
                    (c for c in pattern.children
                     if c.type != "..."), None)
            out.append((pattern, default, is_rest))
        return out

    def _bind_params(func_node: Any, arg_roots: list,
                     container: tuple, source_pos: int,
                     scopes: tuple) -> None:
        # arg_roots[i] = roots for parameter i, or None
        # when the argument is absent/undefined (the
        # parameter default then applies).
        for idx, (pattern, default, is_rest) in enumerate(
                _param_patterns(func_node)):
            if pattern is None:
                continue
            active_scopes[:] = list(scopes)
            if is_rest:
                roots = []
                for arg_root_list in arg_roots[idx:]:
                    if arg_root_list:
                        roots.append(
                            ("array_of",
                             [arg_root_list]))
                bind_pattern(
                    pattern, roots, func_node.start_byte,
                    container, False, source_pos)
                continue
            roots = arg_roots[idx] \
                if idx < len(arg_roots) else None
            if roots is None:
                roots = roots_of_expr(
                    default, source_pos) \
                    if default is not None else []
            bind_pattern(
                pattern, roots, func_node.start_byte,
                container, False, source_pos)
        active_scopes[:] = []

    def process_binding_jobs() -> None:
        param_jobs = []
        for job in list(binding_jobs):
            scopes = job[-1]
            active_scopes[:] = list(scopes)
            if job[0] in ("pattern", "element"):
                _kind, pattern, value, effective, \
                    container, is_top, _scopes = job
                roots = roots_of_expr(value, effective)
                if job[0] == "element":
                    eroot_list = []
                    for root in roots:
                        eroot_list.extend(element_roots(
                            root, effective))
                    roots = eroot_list
                bind_pattern(pattern, roots, effective,
                             container, is_top)
            elif job[0] == "spread_obj":
                _kind, path, inner, effective, _scopes = job
                for root in roots_of_expr(inner, effective):
                    for key, mroots in all_member_roots(
                            root, effective).items():
                        for mroot in mroots:
                            copy_root_to_target(
                                f"{path}.{key}", mroot,
                                effective)
            elif job[0] == "spread_arr":
                _kind, path, inner, idx, effective, \
                    _scopes = job
                eroot_list = []
                for root in roots_of_expr(inner, effective):
                    eroot_list.extend(element_roots(
                        root, effective))
                for i, eroot in enumerate(eroot_list):
                    copy_root_to_target(
                        f"{path}.{idx + i}", eroot, effective)
            elif job[0] == "param":
                param_jobs.append(job)
            elif job[0] == "callback":
                _kind, callback, receiver, api_kind, \
                    api_prop, call_node, container, \
                    _scopes = job
                pos = call_node.start_byte
                _func, _prop, _obj, args = _call_parts(
                    call_node)
                receiver_roots = roots_of_expr(
                    receiver, pos) \
                    if receiver is not None else []
                element = []
                for root in receiver_roots:
                    element.extend(element_roots(root, pos))
                if api_kind == "sync_callback":
                    if api_prop in ("reduce",
                                    "reduceRight"):
                        initial = roots_of_expr(
                            args[1], pos) \
                            if len(args) >= 2 else element
                        arg_roots = [initial, element,
                                     [], receiver_roots]
                    elif api_prop in ("sort", "toSorted"):
                        arg_roots = [element, element]
                    else:
                        arg_roots = [element, [],
                                     receiver_roots]
                elif api_kind == "async_callback":
                    if api_prop in ("then", "catch"):
                        value_roots = []
                        for root in receiver_roots:
                            if root[0] == "promise":
                                value_roots.extend(root[1])
                        arg_roots = [value_roots]
                    elif api_prop in ("setTimeout",
                                      "setInterval"):
                        arg_roots = [
                            roots_of_expr(arg, pos)
                            for arg in args[2:]]
                    else:
                        arg_roots = [[]]
                elif api_kind == "bind_call":
                    if api_prop == "call":
                        arg_roots = [
                            roots_of_expr(arg, pos)
                            for arg in args[1:]]
                    else:  # apply: argument array elements
                        arg_roots = []
                        if len(args) >= 2:
                            for root in roots_of_expr(
                                    args[1], pos):
                                for eroot in element_roots(
                                        root, pos):
                                    arg_roots.append([eroot])
                elif api_kind == "reflect_api":
                    arg_roots = []
                    if len(args) >= 3:
                        for root in roots_of_expr(
                                args[2], pos):
                            for eroot in element_roots(
                                    root, pos):
                                arg_roots.append([eroot])
                else:  # Array.from(xs, cb)
                    arg_roots = [element, []]
                for node, _k in resolve_callable(
                        callback, pos):
                    _bind_params(
                        node, arg_roots, container, pos,
                        scopes)
            active_scopes[:] = []
        # Parameter jobs grouped by call site: resolve each
        # callee once per round.
        jobs_by_func: dict = {}
        for job in param_jobs:
            jobs_by_func.setdefault(job[3].id, []).append(job)
        if jobs_by_func:
            for call_node, call_scopes in _all_call_sites:
                func, _prop, _obj, args = _call_parts(
                    call_node)
                if func is None:
                    continue
                active_scopes[:] = list(call_scopes)
                targets = resolve_callable(
                    func, call_node.start_byte)
                active_scopes[:] = []
                for node, _k in targets:
                    for job in jobs_by_func.get(node.id, []):
                        _kind, pattern, idx, func_node, \
                            container, default, is_rest, \
                            scopes = job
                        if is_rest:
                            arg_roots = [
                                roots_of_expr(
                                    arg,
                                    call_node.start_byte)
                                for arg in args]
                            _bind_params(
                                func_node, arg_roots,
                                container,
                                call_node.start_byte,
                                call_scopes)
                            break
                        arg = args[idx] \
                            if idx < len(args) else None
                        if arg is not None and (
                                arg.type == "identifier"
                                and node_text(src, arg)
                                == "undefined"):
                            arg = None
                        active_scopes[:] = list(call_scopes)
                        roots = roots_of_expr(
                            arg, call_node.start_byte) \
                            if arg is not None else None
                        if roots is None and \
                                default is not None:
                            active_scopes[:] = list(scopes)
                            roots = roots_of_expr(
                                default,
                                call_node.start_byte)
                        bind_pattern(
                            pattern, roots or [],
                            func_node.start_byte, container,
                            False, call_node.start_byte)
                        active_scopes[:] = []

    # Fixpoint: aliases/jobs propagate through chains of
    # any realistic length.  Target paths are depth-capped
    # beyond the deepest textual path, so entries are
    # finite and the loop converges; if the generous round
    # cap were ever exhausted, binding_overflow makes every
    # bound callable count as invoked at module start
    # (unresolved, never fabricated).
    for _round in range(256):
        before = (
            sum(len(v) for v in bound_callables.values()),
            sum(len(v) for v in bound_instances.values()),
            sum(len(v) for v in bound_iterators.values()),
            sum(len(v) for v in bound_collections.values()),
            sum(len(v) for v in bound_promises.values()))
        resolve_aliases()
        process_binding_jobs()
        after = (
            sum(len(v) for v in bound_callables.values()),
            sum(len(v) for v in bound_instances.values()),
            sum(len(v) for v in bound_iterators.values()),
            sum(len(v) for v in bound_collections.values()),
            sum(len(v) for v in bound_promises.values()))
        if after == before:
            break
    else:
        binding_overflow = True

    # Definite top-level extracted/logical callables that
    # collect() could not see directly become symbols, so a
    # definite call resolves; indefinite names never do.
    _candidate_seen: set = set()
    for target, node, kind in symbol_candidates:
        if target in indefinite_names or "." in target \
                or (target, kind) in _candidate_seen:
            continue
        _candidate_seen.add((target, kind))
        if target in defined.get(target, []):
            continue
        symbols.append((
            f"{rel_path}::{target}", target, kind, rel_path,
            node.start_point[0] + 1, node.end_point[0] + 1))
        defined.setdefault(target, []).append(target)
        local_names.add(target)
        if kind == "class":
            defined_classes.add(target)

    call_sites: list[tuple] = []

    def scan_call_sites(node: Any, ancestors: tuple = (),
                        context_id: Optional[int] = None,
                        exec_pos: Optional[int] = None,
                        container: tuple = (),
                        parent: Any = None,
                        scopes: tuple = ()) -> None:
        active_scopes[:] = list(scopes)

        def record(entries: list, pos: int,
                   mode: str = "call",
                   override: Optional[int] = None) -> None:
            for target, _kind in entries:
                if mode == "call" and \
                        _is_generator_node(target):
                    # Calling a generator (incl. a
                    # generator/async-generator method) only
                    # creates the iterator; the body runs
                    # on .next().
                    continue
                call_sites.append(
                    (context_id, exec_pos, target.id, pos,
                     override))

        def record_accessors(roots: list, pos: int,
                             kind: str,
                             keys: Optional[set] = None,
                             override: Optional[int] = None
                             ) -> None:
            # Reading/writing properties (destructuring,
            # spread, Object.assign/values, Reflect.get/
            # set) executes getters/setters.  A dynamic-key
            # accessor (`*`) may be any named key.
            for root in roots:
                members = all_member_roots(root, pos)
                for key, mroots in members.items():
                    if keys is not None and key not in keys \
                            and key != "*" \
                            and "*" not in keys:
                        continue
                    for mroot in mroots:
                        record([(n, k) for n, k in
                                entries_of_root(mroot, pos)
                                if k == kind],
                               pos, mode="unknown",
                               override=override)

        def record_getters(roots: list, pos: int,
                           keys: Optional[set] = None,
                           override: Optional[int] = None
                           ) -> None:
            record_accessors(roots, pos, "getter", keys,
                             override)

        def record_setters(roots: list, pos: int,
                           keys: Optional[set] = None,
                           override: Optional[int] = None
                           ) -> None:
            record_accessors(roots, pos, "setter", keys,
                             override)

        def record_iterator_roots(
                roots: list, pos: int,
                override: Optional[int] = None) -> None:
            # Consuming an iterable advances a generator
            # iterator and calls Symbol.iterator.
            for root in roots:
                record([(n, "function") for n in
                        iterator_nodes_of_root(root, pos)],
                       pos, mode="next", override=override)
                for mroot in member_roots(
                        root, "Symbol.iterator", pos):
                    record(entries_of_root(mroot, pos),
                           pos, mode="unknown",
                           override=override)

        def record_iterator_expr(
                expr: Any, pos: int,
                override: Optional[int] = None) -> None:
            record_iterator_roots(
                roots_of_expr(expr, pos), pos, override)

        def consume_pattern(pattern: Any, roots: list,
                            pos: int,
                            override: Optional[int] = None
                            ) -> None:
            if pattern is None:
                return
            if pattern.type in ("member_expression",
                                "subscript_expression"):
                target = expr_path(pattern)
                if target is not None:
                    record([(n, k) for n, k in
                            entries_of_path(target, pos)
                            if k == "setter"],
                           pos, mode="unknown",
                           override=override)
                else:
                    # Dynamic-key member target: any setter
                    # of the container may fire.
                    record_setters(
                        roots_of_expr(
                            pattern.child_by_field_name(
                                "object"), pos),
                        pos, None, override)
                return
            if pattern.type == "object_pattern":
                keys = set()
                has_rest = False
                for child in pattern.children:
                    if child.type == "pair_pattern":
                        k = child.child_by_field_name("key")
                        if k is not None:
                            keys.add(_key_name(k) or "*")
                    elif child.type == \
                            "shorthand_property_identifier_pattern":
                        keys.add(node_text(src, child))
                    elif child.type == "rest_pattern":
                        has_rest = True
                    elif child.type in (
                            "assignment_pattern",
                            "object_assignment_pattern"):
                        left = child.child_by_field_name(
                            "left")
                        if left is not None and left.type in (
                                "identifier",
                                "shorthand_property_identifier_pattern"):
                            keys.add(node_text(src, left))
                record_getters(
                    roots, pos,
                    None if has_rest else keys, override)
                for child in pattern.children:
                    if child.type == "pair_pattern":
                        k = child.child_by_field_name("key")
                        if k is None:
                            continue
                        key = _key_name(k)
                        mroots = []
                        for root in roots:
                            if key is not None:
                                mroots.extend(member_roots(
                                    root, key, pos))
                            else:
                                for values in \
                                        all_member_roots(
                                            root,
                                            pos).values():
                                    mroots.extend(values)
                        consume_pattern(
                            child.child_by_field_name(
                                "value"), mroots, pos,
                            override)
                    elif child.type in (
                            "assignment_pattern",
                            "object_assignment_pattern"):
                        left = child.child_by_field_name(
                            "left")
                        if left is not None and left.type \
                                not in (
                                    "identifier",
                                    "shorthand_property_identifier_pattern"):
                            consume_pattern(
                                left, roots, pos, override)
                return
            if pattern.type == "array_pattern":
                record_iterator_roots(roots, pos, override)
                for idx, slot in enumerate(_slots(pattern)):
                    if slot is None or slot.type == \
                            "rest_pattern":
                        continue
                    mroots = []
                    for root in roots:
                        mroots.extend(member_roots(
                            root, str(idx), pos))
                    if slot.type in (
                            "assignment_pattern",
                            "object_assignment_pattern"):
                        consume_pattern(
                            slot.child_by_field_name("left"),
                            mroots, pos, override)
                    else:
                        consume_pattern(
                            slot, mroots, pos, override)
                return
            if pattern.type in ("assignment_pattern",
                                "object_assignment_pattern"):
                consume_pattern(
                    pattern.child_by_field_name("left"),
                    roots, pos, override)

        def record_root_escape(root: tuple, pos: int,
                               override: Optional[int],
                               depth: int = 0,
                               visited: Optional[set] = None
                               ) -> None:
            # Every member callable of an escaping
            # container, recursively: unknown code may
            # invoke `o.f`, `o.a.f`, `o.A.f` (a class in a
            # container), read a getter, or write a setter.
            if visited is None:
                visited = set()
            marker = (root[0],
                      root[1] if isinstance(root[1], str)
                      else getattr(root[1], "id",
                                   id(root[1])),
                      depth)
            if marker in visited or \
                    depth > _copy_depth_cap:
                return
            visited.add(marker)
            for mroots in all_member_roots(
                    root, pos).values():
                for mroot in mroots:
                    record(entries_of_root(mroot, pos), pos,
                           mode="unknown",
                           override=override)
                    record_root_escape(
                        mroot, pos, override, depth + 1,
                        visited)

        def record_expr_callables(
                expr: Any, pos: int,
                override: Optional[int] = None) -> None:
            # Container escape: a callable or container
            # passed to an unknown callee, or returned/
            # yielded/thrown to an immediate caller, may be
            # invoked (member by member) then: conservative.
            # An iterator passed likewise may be consumed
            # then (foo(it)).
            if expr is None:
                return
            if expr.type in ("array", "object"):
                for child in expr.children:
                    record_expr_callables(
                        child, pos, override)
                return
            if expr.type == "pair":
                record_expr_callables(
                    expr.child_by_field_name("value"), pos,
                    override)
                return
            if expr.type == "spread_element":
                inner = [c for c in expr.children
                         if c.type != "..."]
                if inner:
                    record_iterator_expr(
                        inner[0], pos, override)
                    record_expr_callables(
                        inner[0], pos, override)
                return
            if expr.type == "method_definition":
                record([(expr, _method_kind(expr))], pos,
                       mode="unknown", override=override)
                return
            record(resolve_callable(expr, pos), pos,
                   mode="unknown", override=override)
            record_iterator_expr(expr, pos, override)
            for root in roots_of_expr(expr, pos):
                record_root_escape(root, pos, override)

        child_container = container
        if node.type in ("internal_module", "module"):
            parts = namespace_parts(node)
            if parts:
                child_container = container + parts
        elif node.type in ("class_declaration",
                           "abstract_class_declaration"):
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                child_container = container + (
                    node_text(src, name_node),)
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if name_node is not None \
                    and name_node.type == "identifier" \
                    and val_node is not None and \
                    val_node.type in (
                        "arrow_function", "function_expression",
                        "generator_function", "class",
                        "object", "array",
                        "ternary_expression",
                        "binary_expression",
                        "sequence_expression",
                        "assignment_expression",
                        "augmented_assignment_expression",
                        "await_expression",
                        "parenthesized_expression"):
                child_container = container + (
                    node_text(src, name_node),)
        elif node.type in ("assignment_expression",
                           "augmented_assignment_expression"):
            path = expr_path(
                node.child_by_field_name("left"))
            if path is not None:
                child_container = tuple(path.split("."))
        if node.type in ("call_expression", "new_expression"):
            func, prop, obj, args = _call_parts(node)
            pos = node.start_byte
            known = _known_api(node)
            handled = False
            escape_args = True
            if known is not None:
                kind, api_prop = known
                handled = True
                escape_args = False
                if kind == "async_callback":
                    # Queued after module evaluation: the
                    # callback (and any container handed to
                    # it) executes then, not now.  A custom
                    # `then` method itself runs now to
                    # register the callback.
                    if prop in _ASYNC_CALLBACK_PROPS \
                            and obj is not None:
                        record(resolve_callable(func, pos),
                               pos)
                    for arg in args[:2]:
                        record(resolve_callable(arg, pos),
                               pos, override=_after_module)
                    for arg in args[2:]:
                        record_expr_callables(
                            arg, pos, _after_module)
                    if args and prop in ("then", "catch") \
                            and obj is not None:
                        value_roots = []
                        for root in roots_of_expr(obj, pos):
                            if root[0] == "promise":
                                value_roots.extend(root[1])
                        for target, _k in resolve_callable(
                                args[0], pos):
                            patterns = _param_patterns(target)
                            if patterns and patterns[0][0] \
                                    is not None and \
                                    patterns[0][0].type in (
                                        "object_pattern",
                                        "array_pattern"):
                                consume_pattern(
                                    patterns[0][0],
                                    value_roots, pos,
                                    _after_module)
                elif kind == "sync_callback":
                    if args:
                        record(resolve_callable(args[0], pos),
                               pos)
                        if obj is not None:
                            element = []
                            for root in roots_of_expr(
                                    obj, pos):
                                element.extend(
                                    element_roots(root, pos))
                            for target, _k in \
                                    resolve_callable(
                                        args[0], pos):
                                patterns = _param_patterns(
                                    target)
                                if patterns and \
                                        patterns[0][0] \
                                        is not None and \
                                        patterns[0][0].type in (
                                            "object_pattern",
                                            "array_pattern"):
                                    consume_pattern(
                                        patterns[0][0],
                                        element, pos)
                    if obj is not None:
                        record_getters(
                            roots_of_expr(obj, pos), pos)
                elif kind == "bind_call":
                    if api_prop in ("call", "apply"):
                        record(resolve_callable(obj, pos),
                               pos)
                        # Arguments bind to the target's
                        # parameters (callback job); an
                        # unknown target may invoke them.
                        if not resolve_callable(obj, pos):
                            for arg in args[1:]:
                                record_expr_callables(
                                    arg, pos)
                elif kind == "object_api":
                    if api_prop == "assign" and args:
                        # Source getters fire, target
                        # setters fire for copied keys;
                        # member callables are copied, not
                        # invoked.
                        target_roots = roots_of_expr(
                            args[0], pos)
                        for arg in args[1:]:
                            source_roots = roots_of_expr(
                                arg, pos)
                            record_getters(
                                source_roots, pos)
                            keys = set()
                            unknown_keys = False
                            for root in source_roots:
                                members = all_member_roots(
                                    root, pos)
                                if members:
                                    keys.update(members)
                                elif root[0] in (
                                        "path", "instance"):
                                    unknown_keys = True
                            record_setters(
                                target_roots, pos,
                                None if unknown_keys
                                else keys)
                    elif api_prop in ("values", "entries") \
                            and args:
                        record_getters(
                            roots_of_expr(args[0], pos), pos)
                elif kind == "array_api":
                    if api_prop == "from" and args:
                        record_iterator_expr(args[0], pos)
                        record_getters(
                            roots_of_expr(args[0], pos), pos)
                        if len(args) >= 2:
                            record(resolve_callable(
                                args[1], pos), pos)
                elif kind == "reflect_api":
                    if api_prop in ("apply", "construct") \
                            and args:
                        record(resolve_callable(
                            args[0], pos), pos)
                        if not resolve_callable(args[0], pos):
                            for arg in args[1:]:
                                record_expr_callables(
                                    arg, pos)
                    elif api_prop == "get" \
                            and len(args) >= 2:
                        key = _const_string_expr(args[1])
                        record_getters(
                            roots_of_expr(args[0], pos), pos,
                            {key} if key is not None
                            else None)
                    elif api_prop == "set" \
                            and len(args) >= 2:
                        key = _const_string_expr(args[1])
                        record_setters(
                            roots_of_expr(args[0], pos), pos,
                            {key} if key is not None
                            else None)
                        if len(args) >= 3:
                            # The stored value itself is
                            # not invoked by Reflect.set.
                            pass
                elif kind == "promise_api":
                    if api_prop == "resolve" and args:
                        # Thenable assimilation queues the
                        # `then` call after module eval.
                        record_accessors(
                            roots_of_expr(args[0], pos), pos,
                            "function", {"then"},
                            _after_module)
                        for root in roots_of_expr(
                                args[0], pos):
                            for mroot in member_roots(
                                    root, "then", pos):
                                record(
                                    entries_of_root(
                                        mroot, pos),
                                    pos, mode="unknown",
                                    override=_after_module)
                    elif api_prop in ("all", "allSettled",
                                      "race", "any") \
                            and args:
                        for root in roots_of_expr(
                                args[0], pos):
                            for eroot in element_roots(
                                    root, pos):
                                for mroot in member_roots(
                                        eroot, "then", pos):
                                    record(
                                        entries_of_root(
                                            mroot, pos),
                                        pos, mode="unknown",
                                        override=_after_module)
                elif kind == "promise_ctor":
                    if args:
                        record(resolve_callable(args[0], pos),
                               pos)
                elif kind == "collection_ctor":
                    # Entries/elements are stored, not
                    # invoked (`new Map([['f', arrow]])`);
                    # the iterable is consumed and entry
                    # getters fire.
                    if args:
                        record_iterator_expr(args[0], pos)
                        for root in roots_of_expr(
                                args[0], pos):
                            for eroot in element_roots(
                                    root, pos):
                                record_getters(
                                    [eroot], pos)
                elif kind in ("conversion", "known_ctor"):
                    if args and api_prop in (
                            "String", "Number", "Symbol",
                            "BigInt"):
                        for root in roots_of_expr(
                                args[0], pos):
                            for key in ("toString",
                                        "valueOf"):
                                for mroot in member_roots(
                                        root, key, pos):
                                    record(
                                        entries_of_root(
                                            mroot, pos),
                                        pos, mode="unknown")
                elif kind == "json_api":
                    if api_prop == "stringify" and args:
                        for root in roots_of_expr(
                                args[0], pos):
                            for mroot in member_roots(
                                    root, "toJSON", pos):
                                record(
                                    entries_of_root(
                                        mroot, pos),
                                    pos, mode="unknown")
                        if len(args) >= 2:
                            record(resolve_callable(
                                args[1], pos), pos)
                    elif api_prop == "parse" \
                            and len(args) >= 2:
                        record(resolve_callable(
                            args[1], pos), pos)
                elif kind == "join":
                    if obj is not None:
                        for root in roots_of_expr(obj, pos):
                            for eroot in element_roots(
                                    root, pos):
                                for mroot in member_roots(
                                        eroot, "toString",
                                        pos):
                                    record(
                                        entries_of_root(
                                            mroot, pos),
                                        pos, mode="unknown")
                # store_method: stored/removed, not invoked.
            elif prop in ("next", "return", "throw") \
                    and obj is not None:
                # Generator iterator advancement, when the
                # receiver is a known iterator/generator;
                # otherwise an ordinary method call below.
                targets = []
                path = expr_path(obj)
                if path is not None:
                    targets = [
                        (n, "function")
                        for eff, n in bound_iterators.get(
                            path, [])
                        if eff <= pos and _entry_visible(
                            path, eff, n, pos)]
                if obj.type == "call_expression":
                    inner_func = _call_parts(obj)[0]
                    targets.extend(
                        (n, k) for n, k in resolve_callable(
                            inner_func, pos)
                        if _is_generator_node(n))
                else:
                    targets.extend(
                        (n, k) for n, k in resolve_callable(
                            obj, pos)
                        if _is_generator_node(n))
                if targets:
                    record(targets, pos, mode="next")
                    handled = True
                    escape_args = True
            func_entries = []
            if not handled and func is not None:
                obj_text = node_text(src, obj) \
                    if obj is not None else None
                if obj_text in ("this", "super") and container:
                    base_path = ".".join(container) \
                        if obj_text == "this" else \
                        class_bases.get(".".join(container))
                    if base_path:
                        func_entries = [
                            (n, k) for eff, n, k in
                            bound_callables.get(
                                base_path + "."
                                + (prop or ""), [])
                            if eff <= pos]
                        record(func_entries, pos)
                else:
                    func_entries = resolve_callable(func, pos)
                    record(func_entries, pos)
                # A known local callee's body is analysed
                # through its parameter bindings, so its
                # arguments do not escape by themselves.
                # An unknown callee (or a getter result)
                # may invoke a callable/container argument
                # member by member, synchronously.
                escape_args = not any(
                    k == "function"
                    for _n, k in func_entries)
            if escape_args:
                for arg in args:
                    record_expr_callables(arg, pos)
            if func is not None and not handled:
                # Destructuring parameters extract from the
                # argument at the call: source getters fire
                # / iterators advance there.
                for target, _k in func_entries:
                    params = target.child_by_field_name(
                        "parameters")
                    if params is None:
                        continue
                    slots = [c for c in params.children
                             if c.type not in ("(", ")", ",")]
                    for slot, arg in zip(slots, args):
                        pattern = slot
                        if slot.type in (
                                "required_parameter",
                                "optional_parameter"):
                            pattern = slot.child_by_field_name(
                                "pattern") or slot
                        if pattern.type in (
                                "assignment_pattern",
                                "object_assignment_pattern"):
                            pattern = pattern.child_by_field_name(
                                "left")
                        if pattern is not None and \
                                pattern.type in (
                                    "object_pattern",
                                    "array_pattern"):
                            consume_pattern(
                                pattern,
                                roots_of_expr(arg, pos),
                                pos)
        elif node.type == "decorator":
            for child in node.children:
                if child.type != "@":
                    record(resolve_callable(
                        child, node.start_byte),
                        node.start_byte, mode="unknown")
        elif node.type in ("return_statement",
                           "yield_expression",
                           "throw_statement"):
            for child in node.children:
                if child.type not in ("return", "yield",
                                      "throw", ";", "*"):
                    if node.type == "yield_expression" \
                            and any(c.type == "*"
                                    for c in node.children):
                        # yield* delegates: the operand
                        # iterator is consumed here.
                        record_iterator_expr(
                            child, node.start_byte)
                    else:
                        record_expr_callables(
                            child, node.start_byte)
        elif node.type in ("member_expression",
                           "subscript_expression"):
            # Getter access executes the getter.
            record([(n, k) for n, k in resolve_callable(
                        node, node.start_byte)
                    if k == "getter"],
                   node.start_byte, mode="unknown")
            obj = node.child_by_field_name("object")
            if obj is not None and node_text(src, obj) in (
                    "this", "super") and container:
                base_path = ".".join(container) \
                    if node_text(src, obj) == "this" else \
                    class_bases.get(".".join(container))
                if base_path:
                    record([(n, k) for eff, n, k in
                            bound_callables.get(
                                base_path + "."
                                + (_prop_name(node) or ""), [])
                            if k == "getter"
                            and eff <= node.start_byte],
                           node.start_byte, mode="unknown")
        elif node.type == "await_expression":
            # Thenable assimilation queues `then` after
            # module evaluation.
            inner = [c for c in node.children
                     if c.type != "await"]
            if inner:
                for root in roots_of_expr(
                        inner[0], node.start_byte):
                    if root[0] == "promise":
                        continue
                    for mroot in member_roots(
                            root, "then", node.start_byte):
                        record(entries_of_root(
                            mroot, node.start_byte),
                            node.start_byte, mode="unknown",
                            override=_after_module)
        elif node.type == "assignment_expression":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            record([(n, k) for n, k in resolve_callable(
                        left, node.start_byte)
                    if k == "setter"],
                   node.start_byte, mode="unknown")
            if left is not None and left.type in (
                    "object_pattern", "array_pattern") \
                    and right is not None:
                # Destructuring assignment extraction:
                # source getters fire / iterator advances,
                # member targets invoke setters.
                consume_pattern(
                    left,
                    roots_of_expr(right, node.start_byte),
                    node.start_byte)
            elif left is not None and left.type in (
                    "member_expression",
                    "subscript_expression") \
                    and right is not None:
                # Storing into an unknown object's member
                # escapes the value to unknown code (a
                # setter may invoke its members); storing
                # into a known local container, `this`, or
                # exports does not.
                obj = left.child_by_field_name("object")
                head = expr_path(obj)
                head = head.split(".")[0] \
                    if head is not None else None
                if head is not None and head not in (
                        "this", "super", "exports",
                        "module") and head not in local_names \
                        and head not in defined \
                        and head not in imported_names \
                        and head not in namespace_imports:
                    record_expr_callables(
                        right, node.start_byte)
        elif node.type == \
                "augmented_assignment_expression":
            # Logical assignment reads then may write:
            # getter (also recorded by the member node
            # itself) and setter may both fire.
            left = node.child_by_field_name("left")
            if any(c.type in ("||=", "??=", "&&=")
                   for c in node.children):
                record([(n, k) for n, k in resolve_callable(
                            left, node.start_byte)
                        if k in ("getter", "setter")],
                       node.start_byte, mode="unknown")
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if name_node is not None and name_node.type in (
                    "object_pattern", "array_pattern") \
                    and val_node is not None:
                consume_pattern(
                    name_node,
                    roots_of_expr(val_node, node.start_byte),
                    node.start_byte)
        elif node.type == "spread_element":
            inner = [c for c in node.children
                     if c.type != "..."]
            parent = ancestors[-1] if ancestors else None
            if inner:
                if parent is not None and parent.type in (
                        "object", "jsx_opening_element",
                        "jsx_self_closing_element"):
                    # Object/JSX spread copies properties:
                    # getters fire.
                    record_getters(
                        roots_of_expr(
                            inner[0], node.start_byte),
                        node.start_byte)
                else:
                    # Array/call spread consumes an
                    # iterator.
                    record_iterator_expr(
                        inner[0], node.start_byte)
        elif node.type == "for_in_statement" and any(
                c.type == "of" for c in node.children):
            # for-of consumes the iterable; a destructuring
            # head then extracts from each element (getters
            # fire).
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if right is not None:
                record_iterator_expr(
                    right, node.start_byte)
                pattern = None
                if left is not None and left.type in (
                        "lexical_declaration",
                        "variable_declaration"):
                    for d in left.children:
                        if d.type == "variable_declarator":
                            pattern = d.child_by_field_name(
                                "name")
                elif left is not None:
                    pattern = left
                if pattern is not None and pattern.type in (
                        "object_pattern", "array_pattern"):
                    eroot_list = []
                    for root in roots_of_expr(
                            right, node.start_byte):
                        eroot_list.extend(element_roots(
                            root, node.start_byte))
                    consume_pattern(
                        pattern, eroot_list,
                        node.start_byte)
        for child in node.children:
            child_context = context_id
            child_exec = exec_pos
            if node.type in ("function_declaration",
                             "generator_function_declaration",
                             "function_expression",
                             "generator_function",
                             "arrow_function",
                             "method_definition"):
                if context_id is None and node.type in (
                        "arrow_function",
                        "function_expression",
                        "generator_function"):
                    inv = immediately_invoked(node, ancestors)
                    if inv is not None:
                        child_context = None
                        child_exec = exec_pos \
                            if exec_pos is not None else inv
                    else:
                        child_context = node.id
                        child_exec = None
                else:
                    child_context = node.id
                    child_exec = None
            elif node.type in ("field_definition",
                               "public_field_definition"):
                if child.type in ("computed_property_name",
                                  "decorator"):
                    pass
                elif any(c.type == "static"
                         for c in node.children):
                    pass
                else:
                    child_context = node.id
                    child_exec = None
            grandchild_container = child_container
            if node.type == "object" \
                    and child.type == "pair":
                key = _key_name(
                    child.child_by_field_name("key"))
                grandchild_container = child_container + (
                    key if key is not None else "*",)
            elif node.type == "array":
                idx = 0
                for elem in node.children:
                    if elem.id == child.id:
                        break
                    if elem.type == ",":
                        idx += 1
                if child.type not in ("[", "]", ","):
                    grandchild_container = \
                        child_container + (str(idx),)
            scope = _scope_for_node(node, parent)
            child_scopes = scopes
            if scope is not None and node.type not in (
                    "class_declaration",
                    "abstract_class_declaration", "class"):
                child_scopes = scopes + (scope,)
            elif scope is not None \
                    and child.type == "class_body":
                child_scopes = scopes + (scope,)
            scan_call_sites(child, ancestors + (node,),
                            child_context, child_exec,
                            grandchild_container, node,
                            child_scopes)

    scan_call_sites(tree.root_node)
    active_scopes[:] = []
    invoked_immediately: dict[int, int] = {}
    if binding_overflow:
        for entries in bound_callables.values():
            for _eff, _node, _kind in entries:
                invoked_immediately[_node.id] = 0
    changed = True
    while changed:
        changed = False
        for context_id, site_exec, target_id, pos, \
                override in call_sites:
            if override is not None:
                # Known-async execution: after module
                # evaluation regardless of the registering
                # context's timing.
                when = override
            elif context_id is None:
                when = site_exec if site_exec is not None \
                    else pos
            elif context_id in invoked_immediately:
                when = invoked_immediately[context_id]
            else:
                continue
            if target_id not in invoked_immediately or \
                    when < invoked_immediately[target_id]:
                invoked_immediately[target_id] = when
                changed = True

    def find_calls(node: Any, container: tuple = (),
                   enclosing: Optional[str] = None,
                   local_types: Optional[dict] = None,
                   local_bound: Optional[set] = None,
                   ancestors: tuple = (),
                   this_binding: Optional[tuple] = None,
                   class_info: Optional[dict] = None,
                   inner_names: Optional[dict] = None,
                   deferred: bool = False,
                   exec_pos: Optional[int] = None,
                   shadow_bound: Optional[set] = None
                   ) -> None:
        nonlocal src
        if local_types is None:
            local_types = {}
        if local_bound is None:
            local_bound = set()
        if inner_names is None:
            inner_names = {}
        if shadow_bound is None:
            shadow_bound = set()

        def effective_pos(pos: int) -> Optional[int]:
            # Byte position at which this code executes, for
            # not-yet-bound and generation checks: the
            # immediate invocation position for a stored
            # callable invoked before a binding initializes,
            # the textual position for other immediate code,
            # and None (final binding/generation) for
            # deferred code.
            if deferred:
                return None
            return exec_pos if exec_pos is not None else pos

        def in_tdz(name: str, pos: int,
                   allow_hoisted: bool = False) -> bool:
            # Immediate use of a module-level binding before
            # it becomes usable (see module_not_yet_bound):
            # lexical TDZ, or `var`/initializer-less `let`
            # before its first assignment.  A class's inner
            # name is exempt: it is initialized before static
            # blocks/fields run, so `class Widget { static {
            # Widget.stat(); } }` is legitimate even though
            # the outer binding's declaration has not
            # finished.  Heritage and computed names do not
            # get the inner name, so they stay checked.  A
            # hoisted function declaration sharing the name
            # makes a bare call usable, but not a member or
            # constructor use of the later class generation.
            if deferred or name in inner_names:
                return False
            if allow_hoisted and \
                    name in module_hoisted_functions:
                return False
            when = effective_pos(pos)
            return (name in module_not_yet_bound
                    and when is not None
                    and when < module_not_yet_bound[name])
        # Enclosing `this` for parts evaluated there (class
        # heritage, computed property names).
        outer_this = this_binding
        if node.type in ("function_declaration",
                         "function_expression",
                         "generator_function_declaration",
                         "generator_function"):
            # A non-arrow function gets its own `this` from its
            # call site: unknown here, never the enclosing
            # class instance/static binding.
            this_binding = None
        elif node.type == "method_definition":
            if class_info is not None:
                # Class method: `this` is the class in a static
                # method, the instance otherwise.
                this_binding = (class_info, "static" if any(
                    c.type == "static" for c in node.children)
                    else "instance")
            else:
                # Object-literal method: `this` is the object,
                # whose type is not established.
                this_binding = None
        elif node.type in ("field_definition",
                           "public_field_definition"):
            if class_info is not None:
                this_binding = (class_info, "static" if any(
                    c.type == "static" for c in node.children)
                    else "instance")
        elif node.type == "class_static_block":
            if class_info is not None:
                this_binding = (class_info, "static")
        if node.type in ("function_declaration", "method_definition",
                         "arrow_function", "function_expression",
                         "generator_function_declaration",
                         "generator_function"):
            if node.type in ("function_declaration",
                             "generator_function_declaration"):
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    # A function declaration binds its name in
                    # the enclosing scope (hoisted within its
                    # block, which block entry also records):
                    # later `x.send()` sees the function, not a
                    # same-named class/container.  A top-level
                    # declaration sharing a `var` class
                    # generation's name is the same hoisted
                    # binding the assignment overwrote, so it
                    # does not shadow that generation.
                    fname = node_text(src, name_node)
                    local_types.pop(fname, None)
                    gen = generation_at(
                        fname,
                        effective_pos(node.start_byte)) \
                        if not container else None
                    if gen is None or gen["info"] is None:
                        local_bound.add(fname)
            local_types = dict(local_types)
            local_bound = set(local_bound)
            shadow_bound = set(shadow_bound)
            if node.type in ("function_expression",
                             "generator_function"):
                # A named function expression's own name
                # binds only inside itself and shadows any
                # outer same-named symbol there.
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    local_types.pop(node_text(src, name_node), None)
                    local_bound.add(node_text(src, name_node))
                    shadow_bound.add(node_text(src, name_node))
            elif node.type in ("function_declaration",
                               "generator_function_declaration"):
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    local_types.pop(node_text(src, name_node), None)
                    local_bound.add(node_text(src, name_node))
            inner_names = dict(inner_names)
            for nm in pattern_names(
                    node.child_by_field_name("parameters")):
                local_types.pop(nm, None)
                local_bound.add(nm)
                shadow_bound.add(nm)
                inner_names.pop(nm, None)
            # Single unparenthesised arrow parameter: x => ...
            for nm in pattern_names(
                    node.child_by_field_name("parameter")):
                local_types.pop(nm, None)
                local_bound.add(nm)
                shadow_bound.add(nm)
                inner_names.pop(nm, None)
            for nm in var_names_in_function(node):
                local_types.pop(nm, None)
                local_bound.add(nm)
                shadow_bound.add(nm)
                inner_names.pop(nm, None)
            if local_types:
                # Closure late rebinding (see
                # late_rebound_names): inherited evidence for
                # a name rebound after this callable is
                # created does not describe what it sees.
                late = late_rebound_names(
                    node.start_byte, set(local_types),
                    {a.id for a in ancestors})
                for nm in late:
                    local_types.pop(nm, None)
                    local_bound.add(nm)
        elif node.type in ("class_declaration",
                           "abstract_class_declaration", "class"):
            name_node = node.child_by_field_name("name")
            if name_node is not None and node.type != "class":
                # Declaration binds in the enclosing scope; a
                # class expression's name binds only inside it.
                # Nested class declarations are recorded bound
                # by their enclosing block (TDZ scope); a
                # top-level class name remains an explicit
                # container for `Client.send()`.
                local_types.pop(node_text(src, name_node), None)
            local_types = dict(local_types)
            local_bound = set(local_bound)
            if name_node is not None:
                local_types.pop(node_text(src, name_node), None)
                # The class name (declaration or expression
                # inner name) shadows an outer binding of the
                # same name inside the class body; the
                # inner_names entry applied to the body below
                # carries that binding.
                local_bound.discard(node_text(src, name_node))
        if node.type == "for_in_statement":
            # for (x of ...) / for ({x} of ...) rebinds before the
            # body; declaration forms are scoped below instead.
            left = node.child_by_field_name("left")
            if left is not None and left.type not in (
                    "lexical_declaration", "variable_declaration"):
                shadow_bound = set(shadow_bound)
                for nm in pattern_names(left):
                    local_types.pop(nm, None)
                    local_bound.add(nm)
                    shadow_bound.add(nm)
        if node.type in ("variable_declarator",
                         "assignment_expression"):
            # const x = () => x.send() / x = () => x.send(): the
            # body sees the function itself, not outer evidence.
            name_node = node.child_by_field_name(
                "name" if node.type == "variable_declarator"
                else "left")
            val_node = node.child_by_field_name(
                "value" if node.type == "variable_declarator"
                else "right")
            if name_node is not None \
                    and name_node.type == "identifier" \
                    and val_node is not None and val_node.type in (
                        "arrow_function", "function_expression",
                        "generator_function", "class"):
                local_types.pop(node_text(src, name_node), None)
                local_bound.add(node_text(src, name_node))
        if node.type in ("function_declaration", "method_definition",
                         "generator_function_declaration",
                         "class_declaration", "abstract_class_declaration"):
            name_node = node.child_by_field_name("name")
            if name_node:
                member = _key_name(name_node) or "*"
                enclosing = ".".join(container + (member,))
                container = container + (member,)
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if name_node and name_node.type == "identifier" \
                    and val_node and val_node.type in (
                        "arrow_function", "function_expression",
                        "generator_function", "class",
                        "ternary_expression",
                        "binary_expression",
                        "sequence_expression",
                        "assignment_expression",
                        "augmented_assignment_expression",
                        "await_expression",
                        "parenthesized_expression"):
                enclosing = ".".join(
                    container + (node_text(src, name_node),))
                container = container + (
                    node_text(src, name_node),)
        elif node.type in ("assignment_expression",
                           "augmented_assignment_expression"):
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            path = expr_path(left)
            if path is not None and right is not None \
                    and right.type in (
                        "arrow_function", "function_expression",
                        "generator_function", "class"):
                if left.type == "identifier":
                    container = container + (path,)
                else:
                    container = tuple(path.split("."))
                enclosing = ".".join(container)
        elif node.type in ("field_definition",
                           "public_field_definition"):
            name_node = node.child_by_field_name("name") \
                or node.child_by_field_name("property")
            val_node = node.child_by_field_name("value")
            if name_node and val_node and val_node.type in (
                    "arrow_function", "function_expression",
                    "generator_function"):
                member = _key_name(name_node) or "*"
                enclosing = ".".join(container + (member,))
                container = container + (member,)
        elif node.type in ("internal_module", "module"):
            parts = namespace_parts(node)
            if parts:
                container = container + parts
        if node.type == "call_expression":
            func_node = node.child_by_field_name("function")
            callee_id = None
            if func_node and func_node.type == "identifier":
                callee = node_text(src, func_node)
                if in_tdz(callee, node.start_byte,
                          allow_hoisted=True):
                    # Immediate call of a class/const/var
                    # binding before it becomes usable: TDZ or
                    # use before assignment, recorded
                    # missing_symbol like a not-yet-bound name,
                    # never an edge to the later definition.
                    callee_id = _unresolved_target(
                        callee, "missing_symbol")
                elif callee in inner_names:
                    # Class-expression inner name (or class
                    # declaration name inside its body): the
                    # constructor of that class generation,
                    # never a same-named outer binding.
                    info = inner_names[callee]
                    if info["qualified"] is not None:
                        callee_id = (
                            f"{rel_path}::{info['qualified']}")
                    else:
                        callee_id = _unresolved_target(
                            callee, "missing_symbol")
                elif callee in indefinite_names:
                    # Conditional-only / logical-uncertain
                    # binding: may never hold the callable,
                    # immediate or deferred.
                    callee_id = _unresolved_target(
                        callee, "missing_symbol")
                elif callee in shadow_bound:
                    # A parameter/local/block binding shadows
                    # any outer symbol of the same name: the
                    # call is recorded unresolved, never an
                    # edge to the outer definition and never
                    # silently dropped.
                    callee_id = _unresolved_target(
                        callee, "missing_symbol")
                elif callee in local_names:
                    callee_id = resolve_bare(callee, container[:-1])
            elif func_node and func_node.type in (
                    "member_expression",
                    "member_expression_chain",
                    "subscript_expression"):
                obj_node = func_node.child_by_field_name("object")
                callee = _prop_name(func_node)
                obj = node_text(src, obj_node) if obj_node else ""
                if callee is None:
                    # Truly dynamic member call on a known
                    # local container: conservative
                    # unresolved, never dropped or guessed.
                    head = obj.split(".")[0].split("[")[0]
                    if head in local_names \
                            or head in dynamic_key_containers \
                            or resolve_callable(
                                func_node, node.start_byte):
                        callee_id = _unresolved_target(
                            node_text(src, func_node),
                            "unknown_receiver")
                if callee and obj == "this":
                    if this_binding is not None:
                        info, this_kind = this_binding
                        if callee in info[this_kind]:
                            if info["qualified"] is not None:
                                callee_id = (
                                    f"{rel_path}::"
                                    f"{info['qualified']}.{callee}")
                            else:
                                # Anonymous class generation: the
                                # method exists but has no
                                # qualified symbol to edge to.
                                callee_id = _unresolved_target(
                                    f"this.{callee}",
                                    "unknown_receiver")
                        else:
                            # Explicit container without the
                            # method of this kind (a static
                            # method is not an instance method
                            # and vice versa): recorded
                            # missing_symbol, no unique-name
                            # fallback, never silently dropped.
                            callee_id = _unresolved_target(
                                f"this.{callee}", "missing_symbol")
                    elif callee in local_names:
                        # `this` reset by a nested non-arrow
                        # function or object method, or at
                        # module level: unknown receiver.
                        callee_id = _unresolved_target(
                            f"this.{callee}", "unknown_receiver")
                elif callee and obj_node is not None \
                        and obj_node.type in ("identifier",
                                              "member_expression") \
                        and obj.split(".")[0] \
                        not in inner_names \
                        and (in_tdz(obj.split(".")[0],
                                    node.start_byte)
                             or obj.split(".")[0]
                             in indefinite_names):
                    # Immediate member call through a binding
                    # still in its TDZ (`Widget.stat()` before
                    # `class Widget`, `x.send()` before
                    # `const x = new Widget()`, a static block
                    # referencing a later class): the receiver
                    # is not established, recorded
                    # unknown_receiver, never an edge.
                    callee_id = _unresolved_target(
                        f"{obj}.{callee}", "unknown_receiver")
                elif callee and obj_node is not None \
                        and obj_node.type == "new_expression" \
                        and (in_tdz(
                            node_text(
                                src,
                                obj_node.child_by_field_name(
                                    "constructor") or obj_node
                            ).split(".")[0],
                            node.start_byte)
                             or node_text(
                                 src,
                                 obj_node.child_by_field_name(
                                     "constructor")
                                 or obj_node
                             ).split(".")[0]
                             in indefinite_names):
                    # new Widget().send() before the class
                    # declaration initializes: TDZ.
                    ctor = obj_node.child_by_field_name(
                        "constructor")
                    ctor_name = node_text(src, ctor) if ctor else ""
                    callee_id = _unresolved_target(
                        f"new {ctor_name}().{callee}",
                        "unknown_receiver")
                elif callee and obj in local_types:
                    # const x = new A(); x.run() — known receiver.
                    # Evidence may carry the exact top-level
                    # class generation constructed from, so a
                    # later same-named generation does not
                    # change this instance's member kinds.
                    ctor_name, _sep, _gen_id = \
                        local_types[obj].partition("\x00")
                    ctor_head = ctor_name.split(".")[0]
                    if ctor_head in inner_names and \
                            "." not in ctor_name:
                        info = inner_names[ctor_head]
                        if callee in info["instance"] and \
                                info["qualified"] is not None:
                            callee_id = (
                                f"{rel_path}::"
                                f"{info['qualified']}.{callee}")
                        elif callee in info["instance"]:
                            callee_id = _unresolved_target(
                                f"{obj}.{callee}",
                                "unknown_receiver")
                        else:
                            callee_id = _unresolved_target(
                                f"{obj}.{callee}",
                                "missing_symbol")
                    elif _sep and generation_list[
                            int(_gen_id)]["info"] is not None:
                        info = generation_list[
                            int(_gen_id)]["info"]
                        if callee in info["instance"]:
                            callee_id = (
                                f"{rel_path}::"
                                f"{info.get('qualified') or ctor_name}"
                                f".{callee}")
                        else:
                            callee_id = _unresolved_target(
                                f"{obj}.{callee}",
                                "missing_symbol")
                    elif ctor_head in namespace_imports:
                        rest = ctor_name.split(".")[1:]
                        callee_id = member_candidate(
                            namespace_imports[ctor_head],
                            ".".join(rest + [callee]), "instance",
                            f"{obj}.{callee}")
                    elif has_member(
                            ctor_name, callee, "instance",
                            effective_pos(node.start_byte)):
                        callee_id = f"{rel_path}::" + member_target(
                            ctor_name, callee,
                            effective_pos(node.start_byte))
                    elif ctor_name in imported_names:
                        target_file, original = imported_names[ctor_name]
                        callee_id = member_candidate(
                            target_file, f"{original}.{callee}",
                            "instance", f"{obj}.{callee}")
                    elif ctor_head in external_names:
                        callee_id = _unresolved_target(
                            f"{obj}.{callee}", "external")
                    elif ctor_name in defined_classes:
                        # Known local class without the instance
                        # method (a static method of the name is
                        # not evidence): missing_symbol.  The
                        # raw form is the candidate ID only when
                        # that symbol does not exist; a raw ID
                        # naming the static method would promote
                        # back to an edge at index time.
                        raw = f"{obj}.{callee}" if \
                            f"{ctor_name}.{callee}" in \
                            defined.get(callee, []) else \
                            f"{rel_path}::{ctor_name}.{callee}"
                        callee_id = _unresolved_target(
                            raw, "missing_symbol")
                    elif ctor_head in defined:
                        callee_id = f"{rel_path}::" + member_target(
                            ctor_name, callee,
                            effective_pos(node.start_byte))
                    elif callee in local_names:
                        callee_id = _unresolved_target(
                            f"{obj}.{callee}", "unknown_receiver")
                elif callee and obj_node is not None and obj_node.type == "new_expression":
                    # new ClassName().method(): constructor names container.
                    ctor = obj_node.child_by_field_name("constructor")
                    ctor_name = node_text(src, ctor) if ctor else ""
                    ctor_head = ctor_name.split(".")[0]
                    if ctor_head in inner_names and \
                            "." not in ctor_name:
                        info = inner_names[ctor_head]
                        if callee in info["instance"] and \
                                info["qualified"] is not None:
                            callee_id = (
                                f"{rel_path}::"
                                f"{info['qualified']}.{callee}")
                        elif callee in info["instance"]:
                            callee_id = _unresolved_target(
                                f"new {ctor_name}().{callee}",
                                "unknown_receiver")
                        else:
                            callee_id = _unresolved_target(
                                f"new {ctor_name}().{callee}",
                                "missing_symbol")
                    elif ctor_head in namespace_imports and \
                            ctor_head not in local_bound:
                        rest = ctor_name.split(".")[1:]
                        callee_id = member_candidate(
                            namespace_imports[ctor_head],
                            ".".join(rest + [callee]), "instance",
                            f"new {ctor_name}().{callee}")
                    elif ctor_name.split(".")[0] in local_bound:
                        # Constructor head is locally bound
                        # (parameter/declaration shadowing the
                        # class/import): unknown receiver.
                        head = ctor_name.split(".")[0]
                        if callee in local_names \
                                or head in defined \
                                or head in imported_names \
                                or head in namespace_imports \
                                or head in external_names:
                            callee_id = _unresolved_target(
                                f"new {ctor_name}().{callee}",
                                "unknown_receiver")
                    elif has_member(
                            ctor_name, callee, "instance",
                            effective_pos(node.start_byte)):
                        callee_id = f"{rel_path}::" + member_target(
                            ctor_name, callee,
                            effective_pos(node.start_byte))
                    elif ctor_name in imported_names:
                        target_file, original = imported_names[ctor_name]
                        callee_id = member_candidate(
                            target_file, f"{original}.{callee}",
                            "instance",
                            f"new {ctor_name}().{callee}")
                    elif ctor_name.split(".")[0] in external_names:
                        callee_id = _unresolved_target(
                            f"new {ctor_name}().{callee}",
                            "external")
                    elif ctor_name in defined_classes:
                        raw = f"new {ctor_name}().{callee}" if \
                            f"{ctor_name}.{callee}" in \
                            defined.get(callee, []) else \
                            f"{rel_path}::{ctor_name}.{callee}"
                        callee_id = _unresolved_target(
                            raw, "missing_symbol")
                    elif ctor_name.split(".")[0] in defined:
                        # Explicit local container lacks the method:
                        # candidate fails validation -> unresolved.
                        callee_id = f"{rel_path}::" + member_target(
                            ctor_name, callee,
                            effective_pos(node.start_byte))
                    elif callee in local_names:
                        # new Unknown().run(): unknown receiver.
                        callee_id = _unresolved_target(
                            f"new {ctor_name}().{callee}",
                            "unknown_receiver")
                elif callee and obj_node is not None \
                        and obj_node.type in ("identifier",
                                              "member_expression") \
                        and obj.split(".")[0] in local_bound:
                    # Receiver head is locally bound (parameter,
                    # declaration, nested function/class name,
                    # assignment, ...), so it does not name the
                    # class/import/container the scope-blind
                    # registries would resolve it through, and
                    # its type is not established: unknown
                    # receiver, recorded when the callee is
                    # known here or the head shadows an explicit
                    # container/import/external name.
                    head = obj.split(".")[0]
                    if callee in local_names \
                            or head in defined \
                            or head in imported_names \
                            or head in namespace_imports \
                            or head in external_names \
                            or head in local_names:
                        callee_id = _unresolved_target(
                            f"{obj}.{callee}", "unknown_receiver")
                elif callee and obj.split(".")[0] in inner_names:
                    # Class-expression inner name shadows any
                    # outer same-named class/container inside
                    # the class body: `Inner.send()` is the
                    # static member of this generation.
                    info = inner_names[obj.split(".")[0]]
                    if obj == obj.split(".")[0] and \
                            callee in info["static"]:
                        if info["qualified"] is not None:
                            callee_id = (
                                f"{rel_path}::"
                                f"{info['qualified']}.{callee}")
                        else:
                            callee_id = _unresolved_target(
                                f"{obj}.{callee}",
                                "unknown_receiver")
                    else:
                        callee_id = _unresolved_target(
                            f"{obj}.{callee}", "missing_symbol")
                elif callee and obj.split(".")[0] in \
                        namespace_imports:
                    # Namespace import object: utils.compute()
                    # and utils.Client.stat() resolve into the
                    # imported file; the namespace name shadows
                    # any same-named local container.  With a
                    # class segment (utils.Widget.send()) the
                    # member must be static, kind-checked in
                    # the target file like a named import.
                    head = obj.split(".")[0]
                    rest = obj.split(".")[1:]
                    if rest:
                        callee_id = member_candidate(
                            namespace_imports[head],
                            ".".join(rest + [callee]), "static",
                            f"{obj}.{callee}")
                    else:
                        callee_id = (
                            f"{namespace_imports[head]}::{callee}")
                elif callee and has_member(
                        obj, callee, "static",
                        effective_pos(node.start_byte)):
                    # ClassName.method() names a static member
                    # of the generation effective here (final
                    # generation for a deferred use) explicitly.
                    callee_id = f"{rel_path}::" + member_target(
                        obj, callee,
                        effective_pos(node.start_byte))
                elif callee and obj in imported_names:
                    # Imported class name: Widget.stat() names
                    # a static member; Widget.send() naming an
                    # instance method is missing_symbol, checked
                    # against the target file's member kinds.
                    target_file, original = imported_names[obj]
                    callee_id = member_candidate(
                        target_file, f"{original}.{callee}",
                        "static", f"{obj}.{callee}")
                elif callee and obj.split(".")[0] in external_names:
                    # External object (e.g. React.createElement):
                    # recorded unresolved, never a phantom edge.
                    callee_id = _unresolved_target(
                        f"{obj}.{callee}", "external")
                elif callee and obj in defined_classes:
                    # Explicit local class without the static
                    # method (an instance method of the name is
                    # not evidence): missing_symbol, raw form
                    # as in the known-receiver branch above.
                    raw = f"{obj}.{callee}" if \
                        f"{obj}.{callee}" in \
                        defined.get(callee, []) else \
                        f"{rel_path}::{obj}.{callee}"
                    callee_id = _unresolved_target(
                        raw, "missing_symbol")
                elif callee and obj.split(".")[0] in defined:
                    # Explicit local container lacks the method:
                    # candidate fails validation -> unresolved.
                    callee_id = f"{rel_path}::{obj}.{callee}"
                elif callee and callee in local_names:
                    # Unknown receiver: a unique same-named method
                    # is not evidence — recorded, never guessed.
                    callee_id = _unresolved_target(
                        f"{obj}.{callee}", "unknown_receiver")
                elif callee and (
                        obj in dynamic_key_containers
                        or (obj_node is not None
                            and _has_dynamic_key(obj_node))
                        or resolve_callable(
                            func_node, node.start_byte)):
                    # Dynamic-key container, or a member
                    # extracted through a known copy/extraction
                    # API with no symbol of its own: recorded
                    # unresolved, never dropped or guessed.
                    callee_id = _unresolved_target(
                        f"{obj}.{callee}", "unknown_receiver")
            if callee_id:
                caller_id = f"{rel_path}::{enclosing}" if enclosing else f"{rel_path}::{MODULE_SENTINEL}"
                edges.append((caller_id, callee_id, "calls"))
        # Block-scoped declarations (let/const/class/function in
        # a block, switch body, for head, or catch parameter)
        # shadow outer evidence inside the scope and restore it
        # afterwards; assignments to outer names merge back.
        scoped_declared = None
        if node.type == "statement_block":
            scoped_declared = declared_names(node.children)
        elif node.type == "switch_body":
            stmts = [c for case in node.children
                     if case.type in ("switch_case", "switch_default")
                     for c in case.children]
            scoped_declared = declared_names(stmts)
        elif node.type in ("for_statement", "for_in_statement"):
            head = node.child_by_field_name(
                "initializer" if node.type == "for_statement"
                else "left")
            scoped_declared = declared_names(
                [head] if head is not None else [])
        elif node.type == "catch_clause":
            param = node.child_by_field_name("parameter")
            if param is None:
                param = next((c for c in node.children if c.type in (
                    "identifier", "object_pattern",
                    "array_pattern")), None)
            scoped_declared = set(pattern_names(param))
        elif node.type == "class_static_block":
            scoped_declared = declared_names(node.children)
        def child_state(child):
            # (this_binding, class_info, inner_names) for a
            # child: the class generation and its inner name
            # apply only inside the class body (heritage and
            # computed names evaluate in the enclosing scope,
            # with the enclosing `this` and inner names).
            if node.type in ("class_declaration",
                             "abstract_class_declaration",
                             "class"):
                if child.type == "class_body":
                    info = class_info_by_node.get(node.id)
                    names = dict(inner_names)
                    if info is not None and \
                            info["inner_name"] is not None:
                        names[info["inner_name"]] = info
                    return outer_this, info, names
                return outer_this, None, inner_names
            if node.type == "class_body":
                return outer_this, class_info, inner_names
            if child.type == "computed_property_name":
                return outer_this, None, inner_names
            return this_binding, None, inner_names

        def child_context(child):
            # (deferred, exec_pos) for a child.  Deferred =
            # evaluates after module evaluation, so module
            # not-yet-bound checks no longer apply: callable
            # bodies/defaults and method bodies, and instance
            # field initializers (construction time), unless
            # that callable/field is itself invoked from an
            # immediate context (inline in any form, or stored
            # and called via .call/.apply/.bind/Reflect/
            # array/object/comma/conditional/generator
            # .next()/static-field forms) before the binding
            # initializes.  Static blocks/fields, heritage,
            # computed names, and decorators evaluate with
            # the class definition and inherit immediacy.
            if node.type in ("function_declaration",
                             "function_expression",
                             "arrow_function",
                             "generator_function_declaration",
                             "generator_function",
                             "method_definition"):
                if child.type in ("computed_property_name",
                                  "decorator"):
                    return deferred, exec_pos
                inv = invoked_immediately.get(node.id)
                if not deferred and node.type in (
                        "arrow_function", "function_expression",
                        "generator_function"):
                    inline = immediately_invoked(
                        node, ancestors)
                    if inline is not None:
                        inv = inline if inv is None else \
                            min(inv, inline)
                    # A callable parameter default of an
                    # immediately invoked outer callable may
                    # be invoked by its body: conservative.
                    for idx in range(len(ancestors) - 1,
                                     -1, -1):
                        outer = ancestors[idx]
                        if outer.type in (
                                "function_declaration",
                                "generator_function_declaration",
                                "function_expression",
                                "generator_function",
                                "arrow_function",
                                "method_definition"):
                            body = outer.child_by_field_name(
                                "body")
                            if body is not None and \
                                    node.start_byte \
                                    < body.start_byte:
                                outer_inv = \
                                    invoked_immediately.get(
                                        outer.id)
                                if outer_inv is None and \
                                        outer.type in (
                                            "arrow_function",
                                            "function_expression",
                                            "generator_function"):
                                    outer_inv = \
                                        immediately_invoked(
                                            outer,
                                            ancestors[:idx])
                                if outer_inv is not None:
                                    inv = outer_inv \
                                        if inv is None else \
                                        min(inv, outer_inv)
                            break
                if not deferred and \
                        node.type == "method_definition":
                    inline = method_immediately_invoked(
                        node, ancestors)
                    if inline is not None:
                        inv = inline if inv is None else \
                            min(inv, inline)
                if inv is not None and inv <= len(src):
                    return False, exec_pos \
                        if exec_pos is not None else inv
                # Invoked only after module evaluation
                # (known-async callback): deferred, so
                # module bindings have initialized.
                return True, None
            if node.type in ("field_definition",
                             "public_field_definition"):
                if child.type in ("computed_property_name",
                                  "decorator"):
                    return deferred, exec_pos
                if any(c.type == "static"
                       for c in node.children):
                    return deferred, exec_pos
                inv = invoked_immediately.get(node.id)
                if inv is not None and inv <= len(src):
                    return False, exec_pos \
                        if exec_pos is not None else inv
                return True, None
            return deferred, exec_pos

        if scoped_declared is None:
            for child in node.children:
                c_this, c_info, c_names = child_state(child)
                c_deferred, c_exec = child_context(child)
                find_calls(child, container, enclosing,
                           local_types, local_bound,
                           ancestors + (node,),
                           c_this, c_info, c_names,
                           c_deferred, c_exec,
                           shadow_bound)
        else:
            # Block-scoped declarations shadow for the whole
            # scope: function declarations hoist and
            # let/const/class bindings are in TDZ before their
            # declaration point, so outer evidence is invalid
            # even for calls textually before the declaration.
            inner = dict(local_types)
            inner_bound = set(local_bound) | scoped_declared
            # A namespace/module body declares its members,
            # which siblings may call by bare name; any other
            # block's declarations shadow outer symbols.
            inner_shadow = set(shadow_bound)
            if not any(a.type in ("internal_module",
                                  "module")
                       for a in ancestors) \
                    and node.type not in (
                        "internal_module", "module"):
                # The statement_block directly under a
                # namespace is its body.
                if not (ancestors and ancestors[-1].type in (
                        "internal_module", "module")):
                    inner_shadow |= scoped_declared
            inner_scoped_names = {
                k: v for k, v in inner_names.items()
                if k not in scoped_declared}
            for nm in scoped_declared:
                inner.pop(nm, None)
            for child in node.children:
                c_this, c_info, c_names = child_state(child)
                if c_names is inner_names:
                    c_names = inner_scoped_names
                c_deferred, c_exec = child_context(child)
                find_calls(child, container, enclosing,
                           inner, inner_bound,
                           ancestors + (node,),
                           c_this, c_info, c_names,
                           c_deferred, c_exec,
                           inner_shadow)
            _merge_scoped_types(local_types, inner,
                                scoped_declared)
            _merge_scoped_bound(local_bound, inner_bound,
                                scoped_declared)
        if node.type in ("variable_declarator", "assignment_expression"):
            name_node = node.child_by_field_name(
                "name" if node.type == "variable_declarator" else "left")
            val_node = node.child_by_field_name(
                "value" if node.type == "variable_declarator" else "right")
            if name_node is not None and name_node.type == "identifier":
                var = node_text(src, name_node)
                ctor_name = None
                if val_node is not None and \
                        val_node.type == "new_expression":
                    ctor = val_node.child_by_field_name("constructor")
                    if ctor is not None:
                        ctor_name = node_text(src, ctor)
                if ctor_name and ctor_name.split(".")[0] \
                        not in local_bound and not in_tdz(
                            ctor_name.split(".")[0],
                            node.start_byte) \
                        and ctor_name.split(".")[0] \
                        not in indefinite_names:
                    gen = generation_at(
                        ctor_name,
                        effective_pos(node.start_byte)) \
                        if ctor_name.split(".")[0] \
                        not in inner_names else None
                    local_types[var] = ctor_name + (
                        f"\x00{gen['id']}" if gen is not None
                        and gen["info"] is not None else "")
                else:
                    # Any other (re)binding — plain, augmented,
                    # or a bare declaration — invalidates it,
                    # as does `new Client()` where Client is
                    # locally bound and does not name the
                    # class, or is not yet bound at module
                    # level (`const x = new Widget()` before
                    # `class Widget` / `var Widget = class`
                    # establishes no evidence, so a later
                    # `x.send()` stays unknown).
                    local_types.pop(var, None)
                if val_node is not None and \
                        val_node.type == "class" and \
                        container == (var,):
                    # A top-level class-expression binding is
                    # the class container itself once the
                    # declarator/assignment finishes (`const
                    # Gadget = class {...}; Gadget.stat()`),
                    # like a class declaration: not a
                    # shadowing local binding.  Reassignment
                    # to a non-class re-binds it below.
                    local_bound.discard(var)
                elif container in ((), (var,)) and \
                        (generation_at(
                            var,
                            effective_pos(node.end_byte))
                         or {}).get("info") is not None:
                    # Top-level alias to a class generation
                    # (`const Gadget = Widget`): likewise the
                    # class container itself.
                    local_bound.discard(var)
                else:
                    local_bound.add(var)
                inner_names.pop(var, None)
            elif name_node is not None:
                # Destructuring declaration/assignment rebinds
                # every name in the pattern.
                for nm in pattern_names(name_node):
                    local_types.pop(nm, None)
                    local_bound.add(nm)
                    inner_names.pop(nm, None)
        elif node.type == "augmented_assignment_expression":
            # x += 1 rebinds x to the operation's result, never
            # to a constructor instance: evidence is invalidated
            # (this node type was previously unhandled, so the
            # stale known-receiver evidence survived).
            for nm in pattern_names(
                    node.child_by_field_name("left")):
                local_types.pop(nm, None)
                local_bound.add(nm)
        elif node.type == "update_expression":
            # x++ / ++x likewise rebinds x to a number.
            for nm in pattern_names(
                    node.child_by_field_name("argument")):
                local_types.pop(nm, None)
                local_bound.add(nm)

    find_calls(tree.root_node)
    symbols.append((f"{rel_path}::{MODULE_SENTINEL}", MODULE_SENTINEL, "file", rel_path, 1, code.count("\n") + 1))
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
    function_names: set[str] = set()
    type_names: set[str] = set()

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
                    function_names.add(name)
                    symbols.append((f"{rel_path}::{name}", name, "function", rel_path,
                                    node.start_point[0] + 1, node.end_point[0] + 1))
        elif node.type == "type_declaration":
            for child in node.children:
                if child.type == "type_spec":
                    name_node = child.child_by_field_name("name")
                    if name_node:
                        name = node_text(src, name_node)
                        local_names.add(name)
                        type_names.add(name)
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
                        # the real symbol ID, or records it
                        # unresolved when external/unresolved.  The
                        # placeholder itself is never stored.
                        imported_names[alias] = import_path
                    elif c.type in ("import_spec_list", "import_declaration"):
                        _import_specs(c)
            _import_specs(node)
        for child in node.children:
            collect(child)

    collect(tree.root_node)

    def receiver_info(node: Any) -> tuple:
        """(receiver variable name, receiver type) for a method decl."""
        recv_node = node.child_by_field_name("receiver")
        recv_var, recv_type = None, "recv"
        if recv_node:
            for c in recv_node.children:
                if c.type != "parameter_declaration":
                    continue
                for cc in c.children:
                    if cc.type == "identifier" and recv_var is None:
                        recv_var = node_text(src, cc)
                    elif cc.type == "pointer_type":
                        for ccc in cc.children:
                            if ccc.type == "type_identifier":
                                recv_type = node_text(src, ccc)
                    elif cc.type == "type_identifier":
                        recv_type = node_text(src, cc)
        return recv_var, recv_type

    def left_names(n: Any) -> list:
        if n is None:
            return []
        if n.type == "identifier":
            return [node_text(src, n)]
        if n.type == "expression_list":
            return [node_text(src, c) for c in n.children
                    if c.type == "identifier"]
        return []

    def apply_params(params: Any, types: dict,
                     bound: Optional[set] = None) -> None:
        # Typed parameters are receiver evidence; every other
        # parameter form shadows any outer evidence.  Every
        # parameter name is locally bound, so a parameter named
        # like an imported package or a type shadows it.
        if params is None:
            return
        for sub in params.children:
            if sub.type != "parameter_declaration":
                continue
            names = [node_text(src, c) for c in sub.children
                     if c.type == "identifier"]
            known = None
            for c in sub.children:
                if c.type == "type_identifier":
                    known = node_text(src, c)
                elif c.type == "pointer_type":
                    for cc in c.children:
                        if cc.type == "type_identifier":
                            known = node_text(src, cc)
            for var in names:
                if known:
                    types[var] = known
                else:
                    types.pop(var, None)
                if bound is not None:
                    bound.add(var)

    def scoped_names(node: Any) -> Optional[tuple]:
        # (declared-in-scope, pop-on-entry) for block-scoped
        # constructs, or None when the node opens no scope.
        # Declared names shadow inside and restore outer
        # evidence after; popped names are rebindings whose
        # invalidation persists (plain assignment forms).
        if node.type == "block":
            declared: set = set()
            # Go wraps block statements in a statement_list.
            stmts = [c for child in node.children
                     for c in (child.children
                               if child.type == "statement_list"
                               else [child])]
            for stmt in stmts:
                if stmt.type == "short_var_declaration":
                    declared.update(left_names(
                        stmt.child_by_field_name("left")))
                elif stmt.type in ("var_declaration",
                                   "const_declaration",
                                   "type_declaration"):
                    for spec in stmt.children:
                        if spec.type == "type_spec":
                            name_node = spec.child_by_field_name(
                                "name")
                            if name_node is not None:
                                declared.add(
                                    node_text(src, name_node))
                        elif spec.type in ("var_spec",
                                           "const_spec"):
                            value = spec.child_by_field_name(
                                "value")
                            for c in spec.children:
                                if c.type == "identifier" and (
                                        value is None
                                        or c.start_byte
                                        < value.start_byte):
                                    declared.add(
                                        node_text(src, c))
            return declared, set()
        if node.type in ("if_statement",
                         "expression_switch_statement",
                         "type_switch_statement"):
            declared, popped = set(), set()
            init = node.child_by_field_name("init")
            if init is None:
                init = next((c for c in node.children if c.type in (
                    "short_var_declaration",
                    "assignment_statement")), None)
            if init is not None:
                if init.type == "short_var_declaration":
                    declared.update(left_names(
                        init.child_by_field_name("left")))
                elif init.type == "assignment_statement":
                    popped.update(left_names(
                        init.child_by_field_name("left")))
            if node.type == "type_switch_statement":
                alias = node.child_by_field_name("alias")
                if alias is None:
                    alias = next((c for c in node.children
                                  if c.type == "identifier"), None)
                if alias is not None:
                    nm = node_text(src, alias)
                    popped.add(nm)
                    if any(c.type == ":=" for c in node.children):
                        declared.add(nm)
            return declared, popped
        if node.type == "for_statement":
            declared, popped = set(), set()
            for c in node.children:
                if c.type == "for_clause":
                    init = c.child_by_field_name("init")
                    if init is not None and init.type == \
                            "short_var_declaration":
                        declared.update(left_names(
                            init.child_by_field_name("left")))
                    elif init is not None and init.type == \
                            "assignment_statement":
                        popped.update(left_names(
                            init.child_by_field_name("left")))
                elif c.type == "range_clause":
                    left = c.child_by_field_name("left")
                    if left is None:
                        left = next((cc for cc in c.children
                                     if cc.type in (
                                         "expression_list",
                                         "identifier")), None)
                    names = left_names(left)
                    popped.update(names)
                    if any(cc.type == ":=" for cc in c.children):
                        declared.update(names)
            return declared, popped
        if node.type == "communication_case":
            declared, popped = set(), set()
            for c in node.children:
                if c.type == "receive_statement":
                    left = c.child_by_field_name("left")
                    if left is None:
                        left = next((cc for cc in c.children
                                     if cc.type in (
                                         "expression_list",
                                         "identifier")), None)
                    names = left_names(left)
                    popped.update(names)
                    if any(cc.type == ":=" for cc in c.children):
                        declared.update(names)
            return declared, popped
        return None

    def late_rebound_names(enclosing_node: Any, after_pos: int,
                           evidence: set,
                           ancestor_ids: set) -> set:
        """Evidence names rebound after a func literal is created.

        A func literal captures the variable, not its value:
        `h := Handler{}; f := func() { h.Serve() }; h = make()`
        sees the later binding when called.  Scan the enclosing
        function for assignment-form rebindings after the
        literal's start (plain/augmented assignment, inc/dec,
        range/receive/type-switch assignment, and short-var
        redeclaration as a direct statement of a block
        enclosing the literal), excluding assignments to a
        name shadowed by a declaration in an intervening
        non-ancestor scope.  A declaration in a nested block
        or construct init creates a new variable and does not
        rebind the captured one.
        """
        found: set = set()

        def record(names: list, shadowed: set) -> None:
            found.update(nm for nm in names
                         if nm in evidence
                         and nm not in shadowed)

        def param_names_of(node: Any) -> set:
            names: set = set()
            stack = [node]
            while stack:
                cur = stack.pop()
                if cur.type == "parameter_declaration":
                    names.update(
                        node_text(src, c) for c in cur.children
                        if c.type == "identifier")
                    continue
                if cur is not node and cur.type in (
                        "func_literal", "function_declaration",
                        "method_declaration", "block"):
                    continue
                stack.extend(cur.children)
            return names

        def scan(node: Any, shadowed: set, block_stack: list,
                 parent_type: Optional[str] = None,
                 root: bool = False) -> None:
            if node.end_byte <= after_pos or found >= evidence:
                return
            inner = shadowed
            stack = block_stack
            if not root and node.id not in ancestor_ids:
                if node.type in ("func_literal",
                                 "function_declaration",
                                 "method_declaration"):
                    inner = shadowed | param_names_of(node)
                elif node.type == "block":
                    scoped = scoped_names(node)
                    if scoped is not None:
                        inner = shadowed | scoped[0]
                else:
                    scoped = scoped_names(node)
                    if scoped is not None:
                        inner = shadowed | scoped[0]
            if node.type == "block":
                stack = block_stack + [node.id]
            if node.type == "assignment_statement":
                record(left_names(
                    node.child_by_field_name("left")), shadowed)
            elif node.type == "inc_statement":
                record([node_text(src, c) for c in node.children
                        if c.type == "identifier"], shadowed)
            elif node.type == "short_var_declaration" \
                    and parent_type == "statement_list" \
                    and block_stack \
                    and block_stack[-1] in ancestor_ids:
                record(left_names(
                    node.child_by_field_name("left")), shadowed)
            elif node.type == "range_clause" and not any(
                    c.type == ":=" for c in node.children):
                left = node.child_by_field_name("left")
                if left is None:
                    left = next((cc for cc in node.children
                                 if cc.type in (
                                     "expression_list",
                                     "identifier")), None)
                record(left_names(left), shadowed)
            elif node.type == "receive_statement" and not any(
                    c.type == ":=" for c in node.children):
                left = node.child_by_field_name("left")
                if left is None:
                    left = next((cc for cc in node.children
                                 if cc.type in (
                                     "expression_list",
                                     "identifier")), None)
                record(left_names(left), shadowed)
            elif node.type == "type_switch_statement" and not any(
                    c.type == ":=" for c in node.children):
                alias = node.child_by_field_name("alias")
                if alias is None:
                    alias = next((c for c in node.children
                                  if c.type == "identifier"), None)
                if alias is not None:
                    record([node_text(src, alias)], shadowed)
            for child in node.children:
                scan(child, inner, stack, node.type)

        scan(enclosing_node, set(), [], root=True)
        return found

    def find_calls(node: Any, enclosing: Optional[str] = None,
                   recv_var: Optional[str] = None,
                   recv_type: Optional[str] = None,
                   local_types: Optional[dict] = None,
                   local_bound: Optional[set] = None,
                   enclosing_function: Any = None,
                   ancestors: tuple = ()) -> None:
        nonlocal src
        if local_types is None:
            local_types = {}
        if local_bound is None:
            local_bound = set()
        if node.type in ("function_declaration",
                         "method_declaration", "func_literal"):
            local_types = dict(local_types)
            local_bound = set(local_bound)
            params = node.child_by_field_name("parameters")
            if params is None:
                for c in node.children:
                    if c.type == "parameter_list":
                        params = c
                    elif c.type == "function_type":
                        params = c.child_by_field_name(
                            "parameters") or next(
                                (cc for cc in c.children
                                 if cc.type == "parameter_list"),
                                None)
            if node.type == "func_literal" \
                    and enclosing_function is not None \
                    and local_types:
                # Closure late rebinding (see
                # late_rebound_names): inherited evidence for
                # a name rebound after this literal is created
                # does not describe what it sees when called.
                late = late_rebound_names(
                    enclosing_function, node.start_byte,
                    set(local_types),
                    {a.id for a in ancestors})
                for nm in late:
                    local_types.pop(nm, None)
                    local_bound.add(nm)
            apply_params(params, local_types, local_bound)
            # Named results are typed bindings in the body just
            # like parameters: `func f() (h Handler)` establishes
            # h's receiver type (and shadows a package/type of
            # the same name), `func f() (utils int)` shadows the
            # package with no established type.  Unnamed results
            # (`(Handler, error)`) bind nothing — apply_params
            # only records declarations that carry a name.
            apply_params(node.child_by_field_name("result"),
                         local_types, local_bound)
            type_params = node.child_by_field_name(
                "type_parameters")
            if type_params is not None:
                stack = [type_params]
                while stack:
                    cur = stack.pop()
                    if cur.type == "type_identifier":
                        local_types.pop(node_text(src, cur), None)
                        local_bound.add(node_text(src, cur))
                    stack.extend(cur.children)
            if node.type != "func_literal":
                name_node = node.child_by_field_name("name")
                if name_node:
                    m_name = node_text(src, name_node)
                    if node.type == "method_declaration":
                        recv_var, recv_type = receiver_info(node)
                        enclosing = f"{recv_type}::{m_name}"
                        if recv_var:
                            # Receiver evidence lives in
                            # local_types so rebinding the
                            # receiver invalidates it like any
                            # other known receiver.
                            local_types[recv_var] = recv_type
                            local_bound.add(recv_var)
                    else:
                        recv_var, recv_type = None, None
                        enclosing = m_name
            enclosing_function = node
        if node.type == "type_spec":
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                local_types.pop(node_text(src, name_node), None)
                if enclosing is not None:
                    # A local type declaration shadows a
                    # package/type of the same name inside the
                    # function; a package-level type remains an
                    # explicit container.
                    local_bound.add(node_text(src, name_node))
        if node.type == "call_expression":
            func_node = node.child_by_field_name("function")
            if not func_node:
                for child in node.children:
                    if child.type in ("identifier", "selector_expression"):
                        func_node = child
                        break
            if func_node:
                caller_id = f"{rel_path}::{enclosing}" if enclosing else f"{rel_path}::{MODULE_SENTINEL}"
                if func_node.type == "identifier":
                    callee = node_text(src, func_node)
                    if callee in function_names or callee in type_names:
                        callee_id = f"{rel_path}::{callee}"
                        if callee_id != caller_id:
                            edges.append((caller_id, callee_id, "calls"))
                    elif callee in method_owners:
                        # A bare call cannot invoke a method; the
                        # same-named method(s) are not evidence.
                        owners = method_owners[callee]
                        reason = ("ambiguous_symbol" if len(owners) > 1
                                  else "missing_symbol")
                        edges.append((caller_id, _unresolved_target(
                            callee, reason), "calls"))
                elif func_node.type == "selector_expression":
                    idents = [node_text(src, c) for c in func_node.children
                              if c.type in ("identifier", "package_identifier",
                                            "type_identifier", "field_identifier")]
                    if len(idents) >= 2:
                        pkg_alias, fn = idents[0], idents[-1]
                        if pkg_alias in local_types:
                            # h := Handler{}; h.Serve() — known
                            # type.  This precedes the package/
                            # type registries: a local variable
                            # or parameter named like an imported
                            # package (`utils Handler`) or a type
                            # shadows it, and only its established
                            # type may resolve the call.
                            known = local_types[pkg_alias]
                            if known in method_owners.get(fn, []):
                                edges.append((caller_id, f"{rel_path}::{known}::{fn}", "calls"))
                            elif known in type_names:
                                # A known local type without the
                                # method is missing_symbol, never
                                # silently dropped.
                                edges.append((caller_id, _unresolved_target(
                                    f"{pkg_alias}.{fn}",
                                    "missing_symbol"), "calls"))
                            elif fn in local_names \
                                    or pkg_alias in imported_names \
                                    or pkg_alias in type_names:
                                # A builtin/non-local type (e.g.
                                # an `int` parameter shadowing a
                                # package/type) establishes no
                                # receiver type in this file:
                                # unknown_receiver.
                                edges.append((caller_id, _unresolved_target(
                                    f"{pkg_alias}.{fn}",
                                    "unknown_receiver"), "calls"))
                        elif pkg_alias in local_bound:
                            # Locally bound name (variable,
                            # parameter, local type/const, ...)
                            # shadowing an imported package or a
                            # type, with no established receiver
                            # type: unknown_receiver, never an
                            # edge to the package/type.
                            if fn in local_names \
                                    or pkg_alias in imported_names \
                                    or pkg_alias in type_names \
                                    or pkg_alias in local_names:
                                edges.append((caller_id, _unresolved_target(
                                    f"{pkg_alias}.{fn}",
                                    "unknown_receiver"), "calls"))
                        elif pkg_alias in imported_names:
                            edges.append((caller_id, f"{imported_names[pkg_alias]}::{fn}", "calls"))
                        elif pkg_alias in type_names:
                            # Type.Method(...) names the container;
                            # a missing method is a candidate that
                            # fails validation (missing_symbol),
                            # never silently dropped.
                            edges.append((caller_id, f"{rel_path}::{pkg_alias}::{fn}", "calls"))
                        elif fn in local_names:
                            # x.Method() with unknown receiver type:
                            # a unique owner in this file is not
                            # evidence — recorded, never guessed.
                            edges.append((caller_id, _unresolved_target(
                                f"{pkg_alias}.{fn}",
                                "unknown_receiver"), "calls"))
        scoped = scoped_names(node)
        if scoped is None:
            for child in node.children:
                find_calls(child, enclosing, recv_var, recv_type,
                           local_types, local_bound,
                           enclosing_function,
                           ancestors + (node,))
        else:
            declared, popped = scoped
            inner = dict(local_types)
            inner_bound = set(local_bound) | popped
            for nm in popped:
                inner.pop(nm, None)
            for child in node.children:
                find_calls(child, enclosing, recv_var, recv_type,
                           inner, inner_bound,
                           enclosing_function,
                           ancestors + (node,))
            _merge_scoped_types(local_types, inner, declared)
            _merge_scoped_bound(local_bound, inner_bound,
                                declared)
        if node.type in ("short_var_declaration",
                         "assignment_statement", "var_spec",
                         "const_spec"):
            def expr_list(n):
                if n is None:
                    return []
                if n.type == "expression_list":
                    return [c for c in n.children
                            if c.type not in (",",)]
                return [n]
            left = expr_list(node.child_by_field_name("left"))
            right = expr_list(node.child_by_field_name("right"))
            if node.type in ("var_spec", "const_spec"):
                type_node = node.child_by_field_name("type")
                value_node = node.child_by_field_name("value")
                left = [c for c in node.children
                        if c.type == "identifier" and (
                            value_node is None
                            or c.start_byte < value_node.start_byte)]
                right = expr_list(value_node)
                if not right and type_node is not None and \
                        type_node.type == "type_identifier":
                    right = [type_node]
            if len(left) == 1 and len(right) == 1 and \
                    left[0].type == "identifier":
                var = node_text(src, left[0])
                value = right[0]
                known = None
                if value.type == "type_identifier":
                    known = node_text(src, value)
                elif value.type == "composite_literal":
                    type_node = value.child_by_field_name("type")
                    if type_node is not None and \
                            type_node.type == "type_identifier":
                        known = node_text(src, type_node)
                elif value.type == "unary_expression":
                    for sub in value.children:
                        if sub.type == "composite_literal":
                            type_node = sub.child_by_field_name("type")
                            if type_node is not None and \
                                    type_node.type == "type_identifier":
                                known = node_text(src, type_node)
                elif value.type == "call_expression":
                    fn_node = value.child_by_field_name("function")
                    args = value.child_by_field_name("arguments")
                    if fn_node is not None and \
                            node_text(src, fn_node) == "new" and \
                            args is not None:
                        for sub in args.children:
                            if sub.type == "type_identifier":
                                known = node_text(src, sub)
                if known and known not in local_bound:
                    local_types[var] = known
                else:
                    # Plain/augmented reassignment, or a
                    # composite literal of a locally bound
                    # (shadowed) type name: no evidence.
                    local_types.pop(var, None)
                if enclosing is not None:
                    local_bound.add(var)
            elif left:
                # Multi-assign / multi-declare (h, err := ...):
                # every bound name loses prior evidence.
                for target in left:
                    if target.type == "identifier":
                        local_types.pop(node_text(src, target),
                                        None)
                        if enclosing is not None:
                            local_bound.add(
                                node_text(src, target))
        elif node.type == "inc_statement":
            # h++ / h-- rebinds h to a number: evidence is
            # invalidated like an augmented assignment.
            for c in node.children:
                if c.type == "identifier":
                    local_types.pop(node_text(src, c), None)
                    if enclosing is not None:
                        local_bound.add(node_text(src, c))

    find_calls(tree.root_node)
    symbols.append((f"{rel_path}::{MODULE_SENTINEL}", MODULE_SENTINEL, "file", rel_path, 1, code.count("\n") + 1))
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
    # Names imported from std/core/alloc: explicitly external, so
    # HashMap::new() / Display impls get no fabricated edge.
    external_names: set[str] = set()
    # local name -> [(target file, original name), ...], so
    # `use helper::cube as cb` resolves cb() to helper.rs::cube.
    # Several candidate files are kept (helper.rs vs
    # helper/mod.rs, lib.rs vs main.rs for the crate root, a symbol
    # in the parent module vs a submodule file): one file cannot
    # tell which interpretation is real, so extraction emits the
    # candidates of one call site as a single prioritised
    # `__rust__::` placeholder and resolve_rust_edges() keeps the
    # first candidate whose target symbol exists at index time,
    # like Go.  That is what keeps external crates
    # (`use external_crate::foo`, `serde_json::json!`,
    # `crate::nonexistent::bar`) from fabricating phantom
    # `external_crate.rs::foo` edges: the guessed file/symbol is
    # not in the index, so it lands unresolved.  Keeping only the first
    # existing candidate also dedupes layouts where several
    # candidates exist (a submodule and a crate-root module of the
    # same name, `root_fn` in both lib.rs and main.rs).
    imported_names: dict[str, list[tuple[str, str]]] = {}
    # Module imports: local name -> [candidate target files], so
    # `use helper;` resolves helper::square() into helper.rs.
    imported_modules: dict[str, list[str]] = {}
    # bare name -> [qualified names], e.g. "run" -> ["A::run", "B::run"].
    defined: dict[str, list[str]] = {}
    # (type path segments, trait path segments) from impl blocks,
    # resolved after collect() so use declarations anywhere in the
    # file are known.
    pending_impls: list[tuple[list, list]] = []
    # Module names declared in this file: inline (`mod inner {}`),
    # whose members are defined in this file, vs file modules
    # (`mod inner;`), whose members live in the submodule file.
    # A scoped path whose head is neither (nor imported, nor a
    # local type) is an unknown/external head: it must never fall
    # back to a bare local/imported callee of the same name.
    inline_mods: set[str] = set()
    declared_mods: set[str] = set()
    inline_mod_members: dict[str, set] = {}
    # Top-level type aliases: name -> target path segments, so
    # `type W = Worker; W::run()` resolves through the alias
    # instead of treating W as an explicit container without
    # the method.  Block-local aliases are scope-tracked in
    # find_calls and shadow this registry.
    type_aliases: dict[str, list] = {}

    # File-as-module semantics: src/main.rs and src/lib.rs are the
    # crate root, src/foo/mod.rs is module `foo`, and src/helper.rs
    # is module `helper` whose submodules live in src/helper/.
    # module_parts is this file's module path from the crate root
    # ([] for the root itself); root_dir is where crate-root
    # submodule files live.
    rel_posix = rel_path.replace("\\", "/")
    dir_parts = [p for p in posixpath.dirname(rel_posix).split("/")
                 if p and p != "."]
    stem = posixpath.basename(rel_posix)
    stem = stem[:-3] if stem.endswith(".rs") else stem
    if "src" in dir_parts:
        crate_dir = dir_parts[:dir_parts.index("src") + 1]
        from_root = dir_parts[len(crate_dir):]
    else:
        crate_dir = []
        from_root = dir_parts
    if stem in ("main", "lib") and not from_root:
        module_parts: list = []
        root_dir = crate_dir
    elif len(from_root) == 1 and from_root[0] in (
            "bin", "tests", "examples", "benches") and stem != "mod":
        # src/bin/foo.rs / tests/foo.rs: its own crate root, with
        # submodules under foo/.
        module_parts = []
        root_dir = dir_parts if stem == "main" else dir_parts + [stem]
    elif stem == "main" and len(from_root) == 2 and \
            from_root[0] == "bin":
        module_parts = []
        root_dir = dir_parts
    elif stem == "mod":
        module_parts = from_root
        root_dir = crate_dir
    else:
        module_parts = from_root + [stem]
        root_dir = crate_dir

    def files_for_parts(parts: list) -> list:
        """Candidate files defining the module at `parts`."""
        if not parts:
            if not module_parts:
                return [rel_posix]  # this file is the crate root
            # lib.rs first: a module file usually belongs to the
            # library crate when both roots exist.
            # resolve_rust_edges() reorders by actual crate
            # membership (which root's `mod` tree includes the
            # caller) when that is determinable.
            cands = [posixpath.join(*(root_dir + ["lib.rs"])),
                     posixpath.join(*(root_dir + ["main.rs"]))]
        else:
            base = root_dir + parts
            cands = [posixpath.join(*base) + ".rs",
                     posixpath.join(*(base + ["mod.rs"]))]
        return list(dict.fromkeys(cands))

    def module_candidates(segments: list) -> list:
        """Module path segments -> candidate .rs files (maybe []).

        `crate::helper` / plain `helper` resolve from the crate
        root; `self::inner` from this module (so in src/helper.rs
        it is src/helper/inner.rs, in src/foo/mod.rs src/foo/bar.rs
        for self::bar, in src/main.rs src/helper.rs for
        self::helper); `super::helper` from the parent module (so
        in src/sub.rs it is src/helper.rs, not helper.rs at the
        project root).  Bare `crate`/`self`/`super` name the root /
        this / parent module file itself, so `use super::root_fn`
        and `crate::root_fn()` resolve to a symbol in the parent /
        root file.  std/core/alloc and super above the root are
        external: no candidates.
        """
        if not segments or segments[0] in ("std", "core", "alloc"):
            return []
        if segments[0] == "crate":
            return files_for_parts(segments[1:])
        if segments[0] == "self":
            if len(segments) == 1:
                return [rel_posix]
            rest = segments[1:]
            while rest and rest[0] == "self":
                rest = rest[1:]
            return files_for_parts(module_parts + rest)
        if segments[0] == "super":
            ups = 0
            while ups < len(segments) and segments[ups] == "super":
                ups += 1
            if ups > len(module_parts):
                return []
            base = module_parts[:-ups] if ups else module_parts
            rest = segments[ups:]
            while rest and rest[0] == "self":
                rest = rest[1:]
            return files_for_parts(base + rest)
        return files_for_parts(segments)

    def submodule_files(base_file: str, parts: list) -> list:
        """Candidate files for submodule `parts` of `base_file`."""
        base_dir = [p for p in posixpath.dirname(base_file).split("/")
                    if p and p != "."]
        base_stem = posixpath.basename(base_file)
        base_stem = base_stem[:-3] if base_stem.endswith(".rs") \
            else base_stem
        sub_dir = base_dir if base_stem in ("main", "lib", "mod") \
            else base_dir + [base_stem]
        base = sub_dir + parts
        return [posixpath.join(*base) + ".rs",
                posixpath.join(*(base + ["mod.rs"]))]

    def flatten_scoped(node: Any) -> list:
        """crate::helper::square -> ['crate', 'helper', 'square']."""
        if node.type in ("identifier", "crate", "self", "super",
                         "type_identifier"):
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

        The leaf may be a symbol in a::b's file or itself a module
        (a/b/c.rs or a/b/c/mod.rs) — both interpretations are
        recorded as candidates and the index-time existence check
        keeps the real one: c() uses the symbol, c::f() the module.
        std/core/alloc paths record an external name instead.
        """
        recorded = False
        if len(full) >= 2:
            symbol_files = module_candidates(full[:-1])
            if symbol_files:
                imported_names[local] = [
                    (f, full[-1]) for f in symbol_files]
                recorded = True
        module_files = module_candidates(full)
        if module_files:
            imported_modules[local] = module_files
            recorded = True
        if recorded:
            local_names.add(local)
            external_names.discard(local)
        else:
            external_names.add(local)

    def record_module(local: Optional[str], files: list) -> None:
        if local and files:
            imported_modules[local] = files
            local_names.add(local)
            external_names.discard(local)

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
            # use helper::sub::{self}; -> module import of sub;
            # use self::{self} / super::{self} bind this / the
            # parent module under its own name.
            local = None
            if prefix and prefix[-1] not in ("crate", "self", "super"):
                local = prefix[-1]
            elif prefix == ["self"] and module_parts:
                local = module_parts[-1]
            elif prefix and all(p == "super" for p in prefix) and \
                    len(prefix) < len(module_parts):
                local = module_parts[-len(prefix) - 1]
            record_module(local, module_candidates(prefix))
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
                record_module(local, module_candidates(prefix))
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

    def path_segments(text: str) -> list:
        """'foo::Bar<T>' -> ['foo', 'Bar']; 'Bar' -> ['Bar']."""
        text = text.split("<")[0].strip()
        text = text.removeprefix("&").strip()
        for kw in ("dyn ", "impl "):
            if text.startswith(kw):
                text = text[len(kw):].strip()
        return [p.strip() for p in text.split("::") if p.strip()]

    def collect(node: Any, container: Optional[str] = None,
                nested_scope: bool = False) -> None:
        nonlocal src
        child_container = container
        if node.type in ("function_item", "function_signature_item"):
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                # Methods are qualified once, as Type::method; the
                # generic recursion below must not also add an
                # unqualified copy.
                qualified = f"{container}::{name}" if container else name
                child_container = qualified
                local_names.add(name)
                defined.setdefault(name, []).append(qualified)
                kind = "method" if container else "function"
                symbols.append((f"{rel_path}::{qualified}", name, kind,
                                rel_path, node.start_point[0] + 1,
                                node.end_point[0] + 1))
        elif node.type == "impl_item":
            # impl Trait for Type { ... } — trait-qualified method
            # IDs (<Type as Trait>::method) so two traits defining
            # the same method for one type stay distinct symbols
            # instead of merging into Type::method.  Inherent impls
            # keep Type::method.
            type_node = node.child_by_field_name("type")
            trait_node = node.child_by_field_name("trait")
            if type_node:
                type_segs = path_segments(node_text(src, type_node))
                if type_segs:
                    child_container = type_segs[-1]
                    if trait_node:
                        trait_segs = path_segments(
                            node_text(src, trait_node))
                        if trait_segs:
                            child_container = (
                                f"<{type_segs[-1]} as "
                                f"{'::'.join(trait_segs)}>")
                            pending_impls.append(
                                (type_segs, trait_segs))
        elif node.type in ("trait_item", "enum_item", "type_item",
                           "struct_item", "union_item"):
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                local_names.add(name)
                defined.setdefault(name, []).append(name)
                if node.type == "trait_item":
                    child_container = name
                kind = node.type.replace("_item", "")
                symbols.append((f"{rel_path}::{name}", name, kind,
                                rel_path, node.start_point[0] + 1,
                                node.end_point[0] + 1))
        elif node.type == "macro_definition":
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                local_names.add(name)
                defined.setdefault(name, []).append(name)
                symbols.append((f"{rel_path}::{name}", name, "macro",
                                rel_path, node.start_point[0] + 1,
                                node.end_point[0] + 1))
        elif node.type == "mod_item":
            name_node = node.child_by_field_name("name")
            if name_node:
                mod_name = node_text(src, name_node)
                body = node.child_by_field_name("body")
                if body is not None:
                    inline_mods.add(mod_name)
                    members = inline_mod_members.setdefault(
                        mod_name, set())
                    for item in body.children:
                        item_name = item.child_by_field_name(
                            "name")
                        if item_name is not None:
                            members.add(
                                node_text(src, item_name))
                        elif item.type == "use_declaration":
                            stack = list(item.children)
                            while stack:
                                cur = stack.pop()
                                if cur.type == "use_as_clause":
                                    alias = cur.child_by_field_name(
                                        "alias")
                                    if alias is not None:
                                        members.add(node_text(
                                            src, alias))
                                    continue
                                if cur.type == \
                                        "scoped_identifier":
                                    segs = flatten_scoped(cur)
                                    if segs:
                                        members.add(segs[-1])
                                    continue
                                if cur.type == "identifier":
                                    members.add(
                                        node_text(src, cur))
                                    continue
                                stack.extend(cur.children)
                else:
                    declared_mods.add(mod_name)
        if node.type == "type_item" and not nested_scope:
            name_node = node.child_by_field_name("name")
            type_node = node.child_by_field_name("type")
            if name_node is not None and type_node is not None:
                type_aliases[node_text(src, name_node)] = \
                    path_segments(node_text(src, type_node))
        if node.type == "use_declaration" and not nested_scope:
            # Simple, aliased, and nested use trees alike go through
            # record_use; macro invocations are handled in find_calls
            # (collect has no enclosing caller to edge from).  A
            # block/module-local use is scope-tracked in
            # find_calls instead: recording it here would let it
            # resolve (and shadow) outside its scope.
            for c in node.children:
                if c.type not in ("use", "visibility_modifier", ";"):
                    record_use(c, [])
        for child in node.children:
            collect(child, child_container,
                    nested_scope or node.type in (
                        "function_item", "impl_item", "trait_item",
                        "mod_item", "block", "closure_expression"))

    collect(tree.root_node)

    def resolve_bare(callee: str) -> list:
        """Bare callee -> candidate IDs.

        Only top-level definitions (functions, macros, types) are
        bare-callable; a same-named method is not evidence a bare
        call invokes it.  Several eligible definitions, or only
        method definitions, yield one unresolved placeholder
        (ambiguous/missing) instead of a guess or silence.
        """
        if callee in imported_names:
            return [f"{f}::{original}"
                    for f, original in imported_names[callee]]
        candidates = list(dict.fromkeys(defined.get(callee, [])))
        top_level = [c for c in candidates if "::" not in c]
        if len(top_level) == 1:
            return [f"{rel_path}::{top_level[0]}"]
        if len(top_level) > 1:
            return [_unresolved_target(callee, "ambiguous_symbol")]
        if candidates:
            reason = ("ambiguous_symbol" if len(candidates) > 1
                      else "missing_symbol")
            return [_unresolved_target(callee, reason)]
        return []

    def self_candidates(callee: str, raw: str,
                        self_type: Optional[str] = None,
                        self_trait: Optional[str] = None,
                        trait_item: Optional[str] = None) -> list:
        """self.method()/Self::method() candidate IDs.

        Inside `impl Trait for Type`, the eligible definitions are
        the inherent Type::method and this trait's
        <Type as Trait>::method — another trait's same-named
        method is not eligible evidence.  Exactly one resolves;
        both present is ambiguous (method-resolution precedence
        is not modelled); neither, with the name defined
        elsewhere in the file, is missing.  Inside a trait
        definition, the trait's own default method is eligible.
        """
        defined_callee = defined.get(callee, [])
        eligible = []
        if trait_item:
            qualified = f"{trait_item}::{callee}"
            if qualified in defined_callee:
                eligible.append(qualified)
        if self_type:
            inherent = f"{self_type}::{callee}"
            if inherent in defined_callee:
                eligible.append(inherent)
            if self_trait:
                own = f"<{self_type} as {self_trait}>::{callee}"
                if own in defined_callee:
                    eligible.append(own)
        if len(eligible) == 1:
            return [f"{rel_path}::{eligible[0]}"]
        if len(eligible) > 1:
            return [_unresolved_target(raw, "ambiguous_symbol")]
        # Explicit container without the method: recorded
        # missing_symbol, never silently dropped.  (With no
        # self type at all there is no explicit container.)
        if self_type or trait_item:
            return [_unresolved_target(raw, "missing_symbol")]
        return []

    def resolve_scoped(segments: list, callee: str,
                       self_type: Optional[str] = None,
                       self_trait: Optional[str] = None,
                       trait_item: Optional[str] = None,
                       self_generic: bool = False) -> list:
        """path::callee -> candidate IDs ([] when unresolved).

        Self::/Type:: resolve against local definitions; an imported
        module/symbol root, explicit crate::/self::/super:: paths,
        and plain module paths (relative to this module for
        `mod inner; inner::deep()`, with the crate-root module as
        a lower-priority fallback) each contribute candidate
        files in priority order, as does the interpretation where
        the last path segment is a type in its parent module
        (crate::Widget::new).  Only the first candidate whose
        symbol exists is kept at index time, so an external crate
        path (external_crate::foo, serde_json::json!) yields no
        stored edge unless a local module really defines it, and
        an unknown head never falls back to a bare local/imported
        callee that merely shares the name
        (`external_crate::square()` is not the local `square`,
        `serde_json::local_mac!()` is not the local macro).
        The one bare-name case is an inline module declared in
        this file (`mod inner { fn deep() {} } inner::deep()`),
        whose members are local definitions.  std/core/alloc
        paths and explicit local containers without the method
        are unresolved outright.
        """
        if not segments:
            return []
        if segments[0] in ("std", "core", "alloc"):
            return [_unresolved_target(
                "::".join(segments + [callee]), "external")]
        path = "::".join(segments)
        if path == "Self" and self_generic:
            # impl<Worker> Worker: Self is the generic
            # parameter, not the outer struct.
            return [_unresolved_target(
                f"Self::{callee}", "unknown_receiver")]
        if path == "Self":
            # Trait-aware Self::: inherent + own-trait candidates
            # only; another trait's method is never guessed.
            return self_candidates(callee, f"Self::{callee}",
                                   self_type, self_trait, trait_item)
        if f"{path}::{callee}" in defined.get(callee, []):
            return [f"{rel_path}::{path}::{callee}"]
        if len(segments) == 1 and segments[0] in defined:
            # Type::method where the method comes from a trait
            # impl: exactly one trait candidate resolves, several
            # are ambiguous, none is missing — never merged.
            trait_cands = [c for c in dict.fromkeys(
                defined.get(callee, []))
                if c.startswith(f"<{path} as ")
                and c.endswith(f">::{callee}")]
            if len(trait_cands) == 1:
                return [f"{rel_path}::{trait_cands[0]}"]
            if len(trait_cands) > 1:
                return [_unresolved_target(
                    f"{path}::{callee}", "ambiguous_symbol")]
            # Explicit local container without the method:
            # recorded missing_symbol, never silently dropped.
            return [_unresolved_target(
                f"{path}::{callee}", "missing_symbol")]
        if segments[0] in defined:
            # Explicit local container lacks the method.
            return [_unresolved_target(
                f"{path}::{callee}", "missing_symbol")]
        if len(segments) == 1 and segments[0] in external_names:
            # e.g. HashMap::new from std: recorded external.
            return [_unresolved_target(
                f"{path}::{callee}", "external")]
        candidates: list = []

        def add(file: str, qualified: str) -> None:
            cand = f"{file}::{qualified}"
            if cand not in candidates:
                candidates.append(cand)

        head = segments[0]
        rest = segments[1:]
        if head in imported_modules:
            for base_file in imported_modules[head]:
                add(base_file, "::".join(rest + [callee]))
                # rest may itself be a submodule path:
                # helper::sub::func -> helper/sub.rs::func.
                for i in range(1, len(rest) + 1):
                    for sub_file in submodule_files(
                            base_file, rest[:i]):
                        add(sub_file,
                            "::".join(rest[i:] + [callee]))
        if head in imported_names:
            # Widget::new with Widget imported by name, or
            # sub::func with sub imported as a symbol of its parent.
            for base_file, original in imported_names[head]:
                add(base_file,
                    "::".join([original] + rest + [callee]))
        if head in ("crate", "self", "super"):
            for base_file in module_candidates(segments):
                add(base_file, callee)
            if len(segments) >= 2:
                # Last segment is a type in its parent module:
                # crate::Widget::new -> root file::Widget::new.
                for base_file in module_candidates(segments[:-1]):
                    add(base_file, f"{segments[-1]}::{callee}")
        elif head not in imported_modules and \
                head not in imported_names:
            if head in inline_mods:
                # Inline module in this file: its members are the
                # local definitions (symbols are not qualified by
                # the inline module name).  Imported names of the
                # same spelling do not count here.
                members = inline_mod_members.get(head, set())
                if len(segments) > 1:
                    # inner::Inner::run(): Inner must be a
                    # member of the inline module, and the
                    # method a definition of that type.
                    qualified = "::".join(
                        segments[1:] + [callee])
                    if segments[1] in members and \
                            qualified in defined.get(callee, []):
                        add(rel_posix, qualified)
                        return candidates
                    return [_unresolved_target(
                        f"{path}::{callee}", "missing_symbol")]
                local = [c for c in dict.fromkeys(
                    defined.get(callee, [])) if "::" not in c]
                if callee in members and len(local) == 1:
                    add(rel_posix, local[0])
                    return candidates
                # Explicit inline-module container without a
                # unique member: recorded, never dropped.
                reason = ("ambiguous_symbol" if len(local) > 1
                          and callee in members
                          else "missing_symbol")
                return [_unresolved_target(
                    f"{path}::{callee}", reason)]
            # Plain path: this module's submodule first
            # (`mod inner; inner::deep()` in helper.rs is
            # helper/inner.rs even when a crate-root inner.rs
            # also defines deep), then the crate-root module as
            # a fallback, then a type in the parent module.
            # A module declared with `mod inner;` in this file
            # is only the submodule: the root namesake is a
            # different module and gets no candidate.  An
            # unknown head (external crate) gets module-file
            # candidates only, which the existence check leaves unresolved;
            # never a bare local/imported callee fallback.
            submodule_files = files_for_parts(
                module_parts + segments)
            root_files = [] if head in declared_mods else \
                module_candidates(segments)
            for base_file in submodule_files + root_files:
                add(base_file, callee)
            if len(segments) >= 2:
                parent_sub = files_for_parts(
                    module_parts + segments[:-1])
                parent_root = [] if head in declared_mods else \
                    module_candidates(segments[:-1])
                for base_file in parent_sub + parent_root:
                    add(base_file, f"{segments[-1]}::{callee}")
        return candidates

    def name_candidates(segments: list) -> list:
        """Type/trait path -> candidate symbol IDs for impl edges."""
        if not segments or segments[0] in ("std", "core", "alloc"):
            return []
        if len(segments) >= 2:
            cands = []
            for base_file in module_candidates(segments[:-1]):
                cand = f"{base_file}::{segments[-1]}"
                if cand not in cands:
                    cands.append(cand)
            if segments[0] not in ("crate", "self", "super"):
                for base_file in files_for_parts(
                        module_parts + segments[:-1]):
                    cand = f"{base_file}::{segments[-1]}"
                    if cand not in cands:
                        cands.append(cand)
            return cands
        name = segments[0]
        if name in defined:
            return [f"{rel_path}::{name}"]
        if name in imported_names:
            return [f"{f}::{original}"
                    for f, original in imported_names[name]]
        if name in external_names:
            return []
        # Unknown (prelude/external type or trait): a candidate in
        # this file that the existence check leaves unresolved unless a local
        # definition was missed above.
        return [f"{rel_path}::{name}"]

    for type_segs, trait_segs in pending_impls:
        type_ids = list(dict.fromkeys(name_candidates(type_segs)))
        trait_ids = list(dict.fromkeys(name_candidates(trait_segs)))
        if len(type_ids) == 1 and len(trait_ids) == 1:
            edges.append((type_ids[0], trait_ids[0], "implements"))
        elif type_ids and trait_ids:
            # Same candidate dedupe as call sites: one prioritised
            # placeholder instead of the cross product of every
            # existing type/trait interpretation.
            edges.append((
                "__rust__::" + json.dumps(
                    {"from": type_ids, "file": rel_posix},
                    separators=(",", ":")),
                "__rust__::" + json.dumps(
                    trait_ids, separators=(",", ":")),
                "implements"))

    def pattern_names(n: Any) -> list:
        # Names bound by a Rust pattern (let/for/match/if-let/
        # parameter/closure): identifiers anywhere in the
        # pattern, plus shorthand struct-field bindings
        # (`let Point { x } = p` binds x as a
        # shorthand_field_identifier, not an identifier — it
        # was previously missed, so the outer evidence for x
        # survived the destructuring).  Popping a non-binding
        # identifier is safe (lost edge, never a fabricated
        # one).
        names = []
        stack = [n] if n is not None else []
        while stack:
            cur = stack.pop()
            if cur.type in ("identifier", "field_identifier",
                            "shorthand_field_identifier", "self"):
                names.append(node_text(src, cur))
            stack.extend(cur.children)
        return names

    def use_bound_names(node: Any, prefix: tuple = ()) -> list:
        # Names a `use` declaration binds in its scope:
        # `use foo::bar as x` binds x, `use foo::x` binds x,
        # nested lists bind each leaf/alias.  A wildcard binds
        # names this file cannot enumerate.
        if node is None:
            return []
        if node.type == "use_declaration":
            names = []
            for c in node.children:
                if c.type not in ("use", "visibility_modifier",
                                  ";"):
                    names.extend(use_bound_names(c, prefix))
            return names
        if node.type == "identifier":
            return [node_text(src, node)]
        if node.type == "self":
            if prefix and prefix[-1] not in ("crate", "self",
                                              "super"):
                return [prefix[-1]]
            return []
        if node.type == "scoped_identifier":
            segs = flatten_scoped(node)
            return [segs[-1]] if segs else []
        if node.type == "use_as_clause":
            alias = node.child_by_field_name("alias")
            return [node_text(src, alias)] \
                if alias is not None else []
        if node.type == "scoped_use_list":
            path = node.child_by_field_name("path")
            segs = prefix + tuple(
                flatten_scoped(path) if path is not None else [])
            names = []
            for c in node.children:
                if c.type == "use_list":
                    names.extend(use_bound_names(c, segs))
            return names
        if node.type == "use_list":
            names = []
            for c in node.children:
                if c.type not in ("{", "}", ","):
                    names.extend(use_bound_names(c, prefix))
            return names
        return []

    def scoped_names(node: Any) -> Optional[tuple]:
        # (declared-in-scope, pop-on-entry) or None; see the Go
        # extractor for the merge contract.
        if node.type == "block":
            declared: set = set()
            popped: set = set()
            for stmt in node.children:
                if stmt.type == "let_declaration":
                    # A let binding shadows from its statement
                    # onward, not for the whole block.
                    declared.update(pattern_names(
                        stmt.child_by_field_name("pattern")))
                elif stmt.type in ("function_item", "const_item",
                                   "static_item", "type_item",
                                   "struct_item", "enum_item",
                                   "trait_item", "union_item",
                                   "macro_definition",
                                   "mod_item"):
                    # Items are in scope for the whole block,
                    # so they shadow an outer known receiver
                    # even before their declaration point.
                    name_node = stmt.child_by_field_name("name")
                    if name_node is not None:
                        declared.add(node_text(src, name_node))
                        popped.add(node_text(src, name_node))
                elif stmt.type == "use_declaration":
                    # A use binding is likewise block-scoped.
                    bound = use_bound_names(stmt)
                    declared.update(bound)
                    popped.update(bound)
            return declared, popped
        if node.type == "match_arm":
            names = set(pattern_names(
                node.child_by_field_name("pattern")))
            return names, names
        if node.type == "for_expression":
            names = set(pattern_names(
                node.child_by_field_name("pattern")))
            return names, names
        if node.type in ("if_expression", "while_expression"):
            condition = node.child_by_field_name("condition")
            stack = [condition] if condition is not None else []
            while stack:
                cur = stack.pop()
                if cur.type in ("let_condition", "let_expression"):
                    pat = cur.child_by_field_name("pattern")
                    if pat is None and cur.children:
                        pat = cur.children[1] \
                            if len(cur.children) > 1 else None
                    names = set(pattern_names(pat))
                    return names, names
                # Only descend through boolean combinations, not
                # into the then/else blocks (not under condition).
                if cur.type in ("binary_expression",
                                "parenthesized_expression"):
                    stack.extend(cur.children)
            return None
        return None

    def late_rebound_names(enclosing_node: Any, after_pos: int,
                           evidence: set,
                           ancestor_ids: set) -> set:
        """Evidence names rebound after a closure is created.

        A closure captures the variable, not its value:
        `let mut x = Worker; let f = || x.run(); x = make();`
        does not see the Worker binding when called (and a
        shadowing `let` after the closure does not affect the
        capture, so it does not count).  Scan the enclosing
        function for plain/compound assignment to an evidence
        name after the closure's start, excluding assignments
        shadowed by an intervening let/parameter/pattern/item
        binding and anything inside a nested `fn` item, which
        cannot capture.
        """
        found: set = set()

        def record(names: list, shadowed: set) -> None:
            found.update(nm for nm in names
                         if nm in evidence
                         and nm not in shadowed)

        def scan(node: Any, shadowed: set,
                 root: bool = False) -> None:
            if node.end_byte <= after_pos or found >= evidence:
                return
            if not root and node.type == "function_item":
                return
            if node.type == "block":
                scoped = scoped_names(node)
                inner = shadowed | (scoped[1] if scoped else set())
                for child in node.children:
                    scan(child, inner)
                    if child.type == "let_declaration" \
                            and child.start_byte > after_pos:
                        # A shadowing let after the closure:
                        # later assignments in this block refer
                        # to the new binding, not the capture.
                        inner = inner | set(pattern_names(
                            child.child_by_field_name("pattern")))
                return
            inner = shadowed
            if node.type == "closure_expression":
                params = node.child_by_field_name("parameters")
                if params is None:
                    params = next(
                        (c for c in node.children
                         if c.type == "closure_parameters"), None)
                inner = shadowed | set(pattern_names(params))
            elif node.id not in ancestor_ids:
                scoped = scoped_names(node)
                if scoped is not None:
                    inner = shadowed | scoped[0]
            if node.type in ("assignment_expression",
                             "compound_assignment_expr"):
                record(pattern_names(
                    node.child_by_field_name("left")), shadowed)
            for child in node.children:
                scan(child, inner)

        scan(enclosing_node, set(), root=True)
        return found

    def parse_use_bindings(node: Any, prefix: tuple = ()) -> list:
        """[(local name, full path segments, is_wildcard)] for a use.

        Unlike use_bound_names this keeps the full path, so a
        block-local `use other::Worker; Worker::run()` resolves
        through other, not through a same-named outer type.
        """
        if node is None:
            return []
        if node.type == "use_declaration":
            out = []
            for c in node.children:
                if c.type not in ("use", "visibility_modifier",
                                  ";"):
                    out.extend(parse_use_bindings(c, prefix))
            return out
        if node.type == "identifier":
            name = node_text(src, node)
            return [(name, list(prefix) + [name], False)]
        if node.type == "self":
            if prefix and prefix[-1] not in ("crate", "self",
                                              "super"):
                return [(prefix[-1], list(prefix), False)]
            return []
        if node.type == "scoped_identifier":
            full = list(prefix) + flatten_scoped(node)
            return [(full[-1], full, False)] if full else []
        if node.type == "use_as_clause":
            path = node.child_by_field_name("path")
            alias = node.child_by_field_name("alias")
            if alias is None:
                return []
            if path is not None and path.type == "self":
                full = list(prefix)
            else:
                full = list(prefix) + (
                    flatten_scoped(path) if path is not None
                    else [])
            return [(node_text(src, alias), full, False)]
        if node.type == "scoped_use_list":
            path = node.child_by_field_name("path")
            segs = prefix + tuple(
                flatten_scoped(path) if path is not None else [])
            out = []
            for c in node.children:
                if c.type == "use_list":
                    out.extend(parse_use_bindings(c, segs))
            return out
        if node.type == "use_list":
            out = []
            for c in node.children:
                if c.type not in ("{", "}", ","):
                    out.extend(parse_use_bindings(c, prefix))
            return out
        if node.type == "use_wildcard":
            return [(None, list(prefix), True)]
        return []

    def scan_block_bindings(stmts: list, outer_types: dict,
                            outer_values: dict,
                            outer_wildcard: bool) -> tuple:
        """Type-namespace bindings declared directly in a block.

        Rust has separate type, value, and macro namespaces: a
        scoped path head (`Worker::run()`) resolves in the type
        namespace, so a local struct/enum/union/trait/type
        alias/mod/use shadows an outer type/module of the same
        name, while a `let Worker`, parameter, fn, const, or
        static of that name (value namespace) does not.  Items
        and use declarations are in scope for the whole block.
        Returns (type_bindings, value_use_bindings, wildcard).
        """
        types = dict(outer_types)
        values = dict(outer_values)
        wildcard = outer_wildcard
        impl_members: list = []
        for stmt in stmts:
            if stmt.type in ("struct_item", "enum_item",
                             "union_item", "trait_item"):
                name_node = stmt.child_by_field_name("name")
                if name_node is not None:
                    types[node_text(src, name_node)] = (
                        "local_type", {})
            elif stmt.type == "type_item":
                name_node = stmt.child_by_field_name("name")
                type_node = stmt.child_by_field_name("type")
                if name_node is not None and type_node is not None:
                    types[node_text(src, name_node)] = (
                        "alias",
                        path_segments(node_text(src, type_node)),
                        None)
            elif stmt.type == "mod_item":
                name_node = stmt.child_by_field_name("name")
                if name_node is None:
                    continue
                body = stmt.child_by_field_name("body")
                if body is None:
                    types[node_text(src, name_node)] = (
                        "mod_declared",)
                else:
                    members = set()
                    for item in body.children:
                        item_name = item.child_by_field_name(
                            "name")
                        if item_name is not None:
                            members.add(
                                node_text(src, item_name))
                        elif item.type == "use_declaration":
                            members.update(
                                use_bound_names(item))
                    types[node_text(src, name_node)] = (
                        "mod_inline", members)
            elif stmt.type == "use_declaration":
                for local, full, is_wild in parse_use_bindings(
                        stmt):
                    if is_wild:
                        wildcard = True
                    elif local is not None:
                        types[local] = ("use", full, None)
                        values[local] = (full, None)
            elif stmt.type == "impl_item":
                type_node = stmt.child_by_field_name("type")
                trait_node = stmt.child_by_field_name("trait")
                if type_node is None:
                    continue
                type_segs = path_segments(
                    node_text(src, type_node))
                if not type_segs:
                    continue
                trait_segs = path_segments(
                    node_text(src, trait_node)) \
                    if trait_node is not None else []
                methods = []
                body = stmt.child_by_field_name("body")
                if body is not None:
                    for item in body.children:
                        if item.type == "function_item":
                            m_name = item.child_by_field_name(
                                "name")
                            if m_name is not None:
                                methods.append(
                                    node_text(src, m_name))
                impl_members.append(
                    (type_segs[-1], trait_segs, methods))
            elif stmt.type in ("function_item", "const_item",
                               "static_item"):
                # Value-namespace item: shadows a value use
                # binding for bare calls, never the type
                # namespace.
                name_node = stmt.child_by_field_name("name")
                if name_node is not None:
                    values.pop(node_text(src, name_node), None)
        for type_name, trait_segs, methods in impl_members:
            binding = types.get(type_name)
            if binding is not None and \
                    binding[0] == "local_type":
                for method in methods:
                    if trait_segs:
                        qualified = (
                            f"<{type_name} as "
                            f"{'::'.join(trait_segs)}>"
                            f"::{method}")
                    else:
                        qualified = f"{type_name}::{method}"
                    binding[1].setdefault(method, []).append(
                        qualified)
        # Alias/use targets resolve in this block's scope
        # (items are whole-block), not the call site's inner
        # scope where a later shadow may intervene.
        for name, binding in list(types.items()):
            if binding[0] in ("alias", "use") and \
                    binding[2] is None and \
                    outer_types.get(name) is not binding:
                types[name] = (binding[0], binding[1], types)
        for name, value in list(values.items()):
            if value[1] is None and \
                    outer_values.get(name) is not value:
                values[name] = (value[0], types)
        return types, values, wildcard

    def use_candidates(full: list) -> tuple:
        """(symbol candidates, module files, external) for a use path."""
        if not full or full[0] in ("std", "core", "alloc"):
            return [], [], True
        symbols = []
        if len(full) >= 2:
            for f in module_candidates(full[:-1]):
                symbols.append((f, full[-1]))
        modules = module_candidates(full)
        return symbols, modules, not symbols and not modules

    def resolve_scoped_bound(segments: list, callee: str,
                             bindings: dict,
                             self_type: Optional[str] = None,
                             self_trait: Optional[str] = None,
                             trait_item: Optional[str] = None,
                             seen: frozenset = frozenset()):
        """Scoped path whose head is bound in the type namespace.

        Returns candidate IDs, or None when the head is not
        locally bound and the caller should apply the global
        resolve_scoped() registries.  A locally bound head never
        falls back to a same-named outer type/module/import.
        """
        if not segments:
            return None
        head = segments[0]
        binding = bindings.get(head)
        if binding is None:
            return None
        raw = "::".join(segments + [callee])
        if id(binding) in seen:
            return [_unresolved_target(raw, "ambiguous_symbol")]
        seen = seen | {id(binding)}
        kind = binding[0]
        if kind == "generic":
            # A generic type parameter shadows any outer
            # type/module of the same name in the type
            # namespace (`fn f<Worker>() { Worker::run() }`,
            # `fn g<utils>() { utils::compute() }`): the
            # receiver type is the parameter, whose methods
            # are not established here, so unknown_receiver —
            # never an edge to the shadowed type/module and
            # never a guessed module file for `T::run()`.
            return [_unresolved_target(raw, "unknown_receiver")]
        if kind == "local_type":
            if len(segments) > 1:
                return [_unresolved_target(
                    raw, "missing_symbol")]
            qualified = list(dict.fromkeys(
                binding[1].get(callee, [])))
            if len(qualified) == 1:
                return [f"{rel_path}::{qualified[0]}"]
            if len(qualified) > 1:
                return [_unresolved_target(
                    raw, "ambiguous_symbol")]
            return [_unresolved_target(raw, "missing_symbol")]
        if kind == "alias":
            target, env = binding[1], binding[2] or bindings
            if not target:
                return [_unresolved_target(
                    raw, "missing_symbol")]
            if len(target) == 1 and target[0] in (
                    "i8", "i16", "i32", "i64", "i128", "isize",
                    "u8", "u16", "u32", "u64", "u128", "usize",
                    "f32", "f64", "bool", "char", "str"):
                return [_unresolved_target(
                    raw, "missing_symbol")]
            new_segments = target + segments[1:]
            bound = resolve_scoped_bound(
                new_segments, callee, env, self_type, self_trait,
                trait_item, seen)
            if bound is not None:
                return bound
            return resolve_scoped(
                new_segments, callee, self_type, self_trait,
                trait_item)
        if kind == "use":
            full, env = binding[1], binding[2] or bindings
            if not full:
                return [_unresolved_target(
                    raw, "missing_symbol")]
            # `use helper::Worker` where helper is itself a
            # locally bound module/type/alias: substitute and
            # resolve in the use's scope.
            if full[0] in env and full[0] not in (
                    "crate", "self", "super"):
                bound = resolve_scoped_bound(
                    full + segments[1:], callee, env, self_type,
                    self_trait, trait_item, seen)
                if bound is not None:
                    return bound
            symbols, modules, external = use_candidates(full)
            if external:
                reason = "external" if full[0] in (
                    "std", "core", "alloc") else "missing_module"
                return [_unresolved_target(raw, reason)]
            candidates: list = []

            def add(file: str, qualified: str) -> None:
                cand = f"{file}::{qualified}"
                if cand not in candidates:
                    candidates.append(cand)

            rest = segments[1:]
            for base_file in modules:
                add(base_file, "::".join(rest + [callee]))
                for i in range(1, len(rest) + 1):
                    for sub_file in submodule_files(
                            base_file, rest[:i]):
                        add(sub_file,
                            "::".join(rest[i:] + [callee]))
            for base_file, original in symbols:
                add(base_file,
                    "::".join([original] + rest + [callee]))
            return candidates
        if kind == "mod_inline":
            members = binding[1]
            rest = segments[1:]
            if not rest:
                local = [c for c in dict.fromkeys(
                    defined.get(callee, [])) if "::" not in c]
                if callee in members and len(local) == 1:
                    return [f"{rel_path}::{local[0]}"]
                reason = ("ambiguous_symbol" if len(local) > 1
                          and callee in members
                          else "missing_symbol")
                return [_unresolved_target(raw, reason)]
            if rest[0] not in members:
                return [_unresolved_target(
                    raw, "missing_symbol")]
            qualified = "::".join(rest + [callee])
            if qualified in defined.get(callee, []):
                return [f"{rel_path}::{qualified}"]
            return [_unresolved_target(raw, "missing_symbol")]
        if kind == "mod_declared":
            candidates = []
            for base_file in files_for_parts(
                    module_parts + segments):
                cand = f"{base_file}::{callee}"
                if cand not in candidates:
                    candidates.append(cand)
            if len(segments) >= 2:
                for base_file in files_for_parts(
                        module_parts + segments[:-1]):
                    cand = (f"{base_file}::"
                            f"{segments[-1]}::{callee}")
                    if cand not in candidates:
                        candidates.append(cand)
            return candidates
        return None

    def generic_param_names(node: Any) -> list:
        # Type parameter names declared by an item: lifetimes
        # and const parameters bind in other namespaces (a
        # `const Worker: usize` parameter does not shadow the
        # type `Worker`, like a const item), so only
        # type_parameter names shadow scoped-path heads.
        names = []
        for child in node.children:
            if child.type != "type_parameters":
                continue
            for param in child.children:
                if param.type == "type_parameter":
                    for sub in param.children:
                        if sub.type == "type_identifier":
                            names.append(node_text(src, sub))
                            break
        return names

    def find_calls(node: Any, enclosing: Optional[str] = None,
                   container: Optional[str] = None,
                   self_type: Optional[str] = None,
                   self_trait: Optional[str] = None,
                   trait_item: Optional[str] = None,
                   local_types: Optional[dict] = None,
                   local_bound: Optional[set] = None,
                   enclosing_function: Any = None,
                   ancestors: tuple = (),
                   type_bindings: Optional[dict] = None,
                   value_use_bindings: Optional[dict] = None,
                   wildcard_use: bool = False,
                   self_state: Optional[dict] = None) -> None:
        nonlocal src
        if local_types is None:
            local_types = {}
        if local_bound is None:
            local_bound = set()
        if type_bindings is None:
            # Alias targets resolve against the top-level
            # alias registry itself (chained aliases).
            type_bindings = {}
            for name, target in type_aliases.items():
                type_bindings[name] = (
                    "alias", target, type_bindings)
        if value_use_bindings is None:
            value_use_bindings = {}
        if self_state is None:
            self_state = {"valid": False, "explicit": False}
        if node.type in ("function_item",
                         "function_signature_item", "impl_item",
                         "trait_item", "struct_item", "enum_item",
                         "union_item", "type_item",
                         "associated_type", "const_item",
                         "static_item", "mod_item",
                         "macro_definition"):
            # Generic type parameters shadow scoped-path heads
            # in the type namespace for the item's scope:
            # fn/impl/trait generics (and struct/enum/alias
            # generics in const-generic defaults/discriminants)
            # bind as ("generic", origin).  They do not cross
            # into a nested item — a nested fn/const/impl/trait
            # cannot use an enclosing function's or impl's
            # parameters — except that a direct impl/trait
            # member (method, associated const/type) keeps the
            # impl/trait parameters.  Closures and blocks are
            # not items and inherit them.
            direct_member = len(ancestors) >= 2 and \
                ancestors[-1].type == "declaration_list" and \
                ancestors[-2].type in ("impl_item", "trait_item")
            if direct_member and node.type in (
                    "function_item", "function_signature_item",
                    "const_item", "type_item",
                    "associated_type"):
                type_bindings = {
                    k: v for k, v in type_bindings.items()
                    if v[0] != "generic" or v[1] in (
                        "impl", "trait")}
            else:
                type_bindings = {
                    k: v for k, v in type_bindings.items()
                    if v[0] != "generic"}
            origin = {"impl_item": "impl",
                      "trait_item": "trait"}.get(
                          node.type, "fn" if node.type in (
                              "function_item",
                              "function_signature_item")
                          else "item")
            for nm in generic_param_names(node):
                type_bindings[nm] = ("generic", origin)
        if node.type in ("function_item", "const_item",
                         "static_item", "type_item",
                         "struct_item", "enum_item",
                         "trait_item", "union_item",
                         "macro_definition", "mod_item"):
            # An item declaration rebinds its name in the
            # enclosing scope for receiver purposes: `let x =
            # Worker; const x: i32 = 1; x.run()` must not keep
            # attributing the call to Worker.  (Scoped-path
            # heads are namespace-aware separately: a value
            # item does not shadow the type namespace.)  Block
            # entry
            # already pops item names for the whole block;
            # this sequential pop covers evidence established
            # by a let before the item in the same block.
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                local_types.pop(node_text(src, name_node), None)
                local_bound.add(node_text(src, name_node))
        elif node.type == "use_declaration":
            # Likewise `use foo::bar as x` / `use foo::x`
            # rebinds x in the enclosing scope.
            for nm in use_bound_names(node):
                local_types.pop(nm, None)
                local_bound.add(nm)
        if node.type == "function_item":
            # A fn item cannot capture enclosing variables, so
            # it inherits no receiver evidence (a nested fn
            # referencing the outer `x` does not see it).  Type-
            # namespace bindings are lexical and do carry in.
            local_types = {}
            local_bound = set()
            value_use_bindings = dict(value_use_bindings)
            # `self` is evidence only in a direct impl/trait
            # method with a self parameter; a nested fn item
            # has no self, and an associated function without
            # a self parameter cannot use it either (Self::
            # remains valid in both).
            direct_method = len(ancestors) >= 2 and \
                ancestors[-1].type == "declaration_list" and \
                ancestors[-2].type in ("impl_item",
                                       "trait_item")
            if not direct_method:
                self_type = None
                self_trait = None
                trait_item = None
            params_node = node.child_by_field_name("parameters")
            has_self = False
            if params_node is not None:
                for sub in params_node.children:
                    if sub.type == "self_parameter":
                        has_self = True
                    elif sub.type == "parameter" and any(
                            c.type == "self"
                            for c in sub.children):
                        has_self = True
            # `impl<Worker> Worker`: Self is the generic
            # parameter, not the outer Worker struct, so
            # self.run()/Self::run() establish nothing.
            self_generic = bool(
                direct_method and self_type and
                type_bindings.get(self_type) ==
                ("generic", "impl"))
            self_state = {
                "valid": bool(direct_method and has_self),
                "explicit": bool(direct_method),
                "generic": self_generic}
            params = node.child_by_field_name("parameters")
            if params is not None:
                for sub in params.children:
                    if sub.type != "parameter":
                        continue
                    pat = sub.child_by_field_name("pattern")
                    if pat is not None and pat.type == "identifier":
                        var = node_text(src, pat)
                        type_node = sub.child_by_field_name("type")
                        known = None
                        if type_node is not None:
                            if type_node.type == "type_identifier":
                                known = node_text(src, type_node)
                            elif type_node.type == "reference_type":
                                for cc in type_node.children:
                                    if cc.type == "type_identifier":
                                        known = node_text(src, cc)
                        if known and type_bindings.get(
                                known, (None,))[0] == "generic":
                            # `fn f<Worker>(x: Worker)`: x's
                            # type is the parameter, not the
                            # outer Worker struct.
                            known = None
                        if known:
                            local_types[var] = known
                        else:
                            local_types.pop(var, None)
                        local_bound.add(var)
                        value_use_bindings.pop(var, None)
                    else:
                        # Destructured parameter binds every
                        # name in the pattern.
                        for nm in pattern_names(pat):
                            local_types.pop(nm, None)
                            local_bound.add(nm)
                            value_use_bindings.pop(nm, None)
            enclosing_function = node
        elif node.type == "closure_expression":
            local_types = dict(local_types)
            local_bound = set(local_bound)
            value_use_bindings = dict(value_use_bindings)
            self_state = dict(self_state)
            if enclosing_function is not None and (
                    local_types or self_state["valid"]):
                # Closure late rebinding (see
                # late_rebound_names): a `mut self` reassigned
                # after the closure is created is not the
                # receiver the closure sees.
                evidence = set(local_types)
                if self_state["valid"]:
                    evidence.add("self")
                late = late_rebound_names(
                    enclosing_function, node.start_byte,
                    evidence,
                    {a.id for a in ancestors})
                for nm in late:
                    local_types.pop(nm, None)
                    local_bound.add(nm)
                if "self" in late:
                    self_state["valid"] = False
            params = node.child_by_field_name("parameters")
            if params is None:
                params = next((c for c in node.children
                               if c.type == "closure_parameters"),
                              None)
            for nm in pattern_names(params):
                local_types.pop(nm, None)
                local_bound.add(nm)
                value_use_bindings.pop(nm, None)
        if node.type == "impl_item":
            type_node = node.child_by_field_name("type")
            trait_node = node.child_by_field_name("trait")
            if type_node:
                segs = path_segments(node_text(src, type_node))
                if segs:
                    self_type = segs[-1]
                    self_trait = None
                    trait_item = None
                    container = self_type
                    if trait_node:
                        trait_segs = path_segments(
                            node_text(src, trait_node))
                        if trait_segs:
                            self_trait = "::".join(trait_segs)
                            container = (f"<{self_type} as "
                                         f"{self_trait}>")
        elif node.type == "trait_item":
            name_node = node.child_by_field_name("name")
            if name_node:
                container = node_text(src, name_node)
                trait_item = container
                self_type = None
                self_trait = None
        elif node.type == "function_item":
            name_node = node.child_by_field_name("name")
            if name_node:
                name = node_text(src, name_node)
                enclosing = f"{container}::{name}" if container else name
                container = enclosing
        callee_ids: list = []
        if node.type == "call_expression":
            func_node = node.child_by_field_name("function")
            if func_node and func_node.type == "identifier":
                callee = node_text(src, func_node)
                if callee in value_use_bindings:
                    # Block-local use: resolve through its path,
                    # never through a same-named outer symbol.
                    full, env = value_use_bindings[callee]
                    if full and full[0] in (env or {}) and \
                            full[0] not in ("crate", "self",
                                            "super"):
                        bound = resolve_scoped_bound(
                            full[:-1], full[-1], env,
                            self_type, self_trait, trait_item)
                        callee_ids = bound if bound is not None \
                            else []
                    else:
                        symbols, _modules, external = \
                            use_candidates(full)
                        if external:
                            reason = "external" if full and \
                                full[0] in ("std", "core",
                                            "alloc") \
                                else "missing_module"
                            callee_ids = [_unresolved_target(
                                callee, reason)]
                        else:
                            callee_ids = [
                                f"{f}::{original}"
                                for f, original in symbols]
                elif callee in local_names:
                    callee_ids = resolve_bare(callee)
                elif callee in external_names:
                    callee_ids = [_unresolved_target(
                        callee, "external")]
            elif func_node and func_node.type == "field_expression":
                # obj.method() / self.method()
                p_node = func_node.child_by_field_name("field")
                callee = node_text(src, p_node) if p_node else None
                obj_node = func_node.child_by_field_name("value")
                obj = node_text(src, obj_node) if obj_node else ""
                if callee and obj in local_types:
                    # let x = Worker; x.run() — known receiver
                    # type; inherent/trait candidates as with
                    # Type::method (exactly one resolves).
                    known = local_types[obj]
                    eligible = [c for c in dict.fromkeys(
                        defined.get(callee, []))
                        if c == f"{known}::{callee}"
                        or (c.startswith(f"<{known} as ")
                            and c.endswith(f">::{callee}"))]
                    if len(eligible) == 1:
                        callee_ids = [f"{rel_path}::{eligible[0]}"]
                    elif len(eligible) > 1:
                        callee_ids = [_unresolved_target(
                            f"{obj}.{callee}", "ambiguous_symbol")]
                    elif known in defined:
                        # Known local type without the method:
                        # recorded missing_symbol, never
                        # silently dropped.
                        callee_ids = [_unresolved_target(
                            f"{obj}.{callee}", "missing_symbol")]
                    elif callee in local_names \
                            or obj in defined \
                            or obj in imported_names \
                            or obj in imported_modules \
                            or obj in external_names:
                        # Known non-local type (e.g. an `i32`
                        # parameter shadowing a type/module)
                        # establishes no receiver type here:
                        # unknown_receiver.
                        callee_ids = [_unresolved_target(
                            f"{obj}.{callee}", "unknown_receiver")]
                elif callee and obj == "self" and \
                        self_state["valid"] and not \
                        self_state.get("generic") and (
                            self_type or trait_item):
                    callee_ids = self_candidates(
                        callee, f"self.{callee}",
                        self_type, self_trait, trait_item)
                elif callee and obj == "self" and (
                        self_state["explicit"]
                        or callee in local_names):
                    # No self parameter, a nested fn item, or a
                    # `mut self` reassigned before this call:
                    # unknown receiver, never the impl type.
                    # (Self:: is unaffected.)
                    callee_ids = [_unresolved_target(
                        f"self.{callee}", "unknown_receiver")]
                elif callee and obj_node is not None \
                        and obj_node.type == "identifier" \
                        and obj in local_bound:
                    # Locally bound name (let/pattern/parameter,
                    # use/item declaration, assignment, ...)
                    # with no established receiver type: it
                    # does not name the type/module/container
                    # the scope-blind registries would resolve
                    # it through.  Unknown receiver, recorded
                    # when the callee is known here or the head
                    # shadows an explicit type/module/import.
                    if callee in local_names \
                            or obj in defined \
                            or obj in imported_names \
                            or obj in imported_modules \
                            or obj in external_names \
                            or obj in local_names:
                        callee_ids = [_unresolved_target(
                            f"{obj}.{callee}", "unknown_receiver")]
                elif callee and callee in local_names:
                    # obj.method() with unknown receiver type: a
                    # unique same-named definition is not
                    # evidence — recorded, never guessed.
                    raw = (f"{obj}.{callee}" if obj_node is not None
                           and obj_node.type == "identifier"
                           else callee)
                    callee_ids = [_unresolved_target(
                        raw, "unknown_receiver")]
            elif func_node and func_node.type == "scoped_identifier":
                # mod::func() or Type::method() or Self::method()
                p_node = func_node.child_by_field_name("name")
                path_node = func_node.child_by_field_name("path")
                callee = node_text(src, p_node) if p_node else None
                if callee and path_node is not None:
                    segments = flatten_scoped(path_node)
                    bound = resolve_scoped_bound(
                        segments, callee, type_bindings,
                        self_type, self_trait, trait_item)
                    if bound is not None:
                        callee_ids = bound
                    elif wildcard_use and segments and \
                            segments[0] not in (
                                "crate", "self", "super", "std",
                                "core", "alloc", "Self") and \
                            segments[0] not in defined and \
                            segments[0] not in imported_names \
                            and segments[0] not in \
                            imported_modules and \
                            segments[0] not in inline_mods and \
                            segments[0] not in declared_mods and \
                            segments[0] not in external_names:
                        # A glob import could bind this head:
                        # unresolved rather than guessing a
                        # module path.  Explicit local/imported
                        # heads take precedence over the glob.
                        callee_ids = [_unresolved_target(
                            "::".join(segments + [callee]),
                            "ambiguous_symbol")]
                    else:
                        callee_ids = resolve_scoped(
                            segments, callee,
                            self_type, self_trait, trait_item,
                            bool(self_state.get("generic")))
        elif node.type == "macro_invocation":
            # name!(...) / path::name!(...): candidate edges to the
            # macro when it is defined locally, imported, or in a
            # local module path; external macros (println!,
            # serde_json::json!) are left unresolved by the index-time
            # existence check — no phantom edge to a guessed file.
            name_node = node.child_by_field_name("macro")
            if name_node is not None and \
                    name_node.type == "identifier":
                macro_name = node_text(src, name_node)
                if macro_name in local_names:
                    callee_ids = resolve_bare(macro_name)
                elif macro_name in external_names:
                    callee_ids = [_unresolved_target(
                        macro_name, "external")]
            elif name_node is not None and \
                    name_node.type == "scoped_identifier":
                p_node = name_node.child_by_field_name("name")
                path_node = name_node.child_by_field_name("path")
                callee = node_text(src, p_node) if p_node else None
                if callee and path_node is not None:
                    segments = flatten_scoped(path_node)
                    bound = resolve_scoped_bound(
                        segments, callee, type_bindings,
                        self_type, self_trait, trait_item)
                    if bound is not None:
                        callee_ids = bound
                    elif wildcard_use and segments and \
                            segments[0] not in (
                                "crate", "self", "super", "std",
                                "core", "alloc", "Self") and \
                            segments[0] not in defined and \
                            segments[0] not in imported_names \
                            and segments[0] not in \
                            imported_modules and \
                            segments[0] not in inline_mods and \
                            segments[0] not in declared_mods and \
                            segments[0] not in external_names:
                        # A glob import could bind this head:
                        # unresolved rather than guessing a
                        # module path.  Explicit local/imported
                        # heads take precedence over the glob.
                        callee_ids = [_unresolved_target(
                            "::".join(segments + [callee]),
                            "ambiguous_symbol")]
                    else:
                        callee_ids = resolve_scoped(
                            segments, callee,
                            self_type, self_trait, trait_item,
                            bool(self_state.get("generic")))
        if callee_ids:
            caller_id = f"{rel_path}::{enclosing}" if enclosing \
                else f"{rel_path}::{MODULE_SENTINEL}"
            # Dedupe identical candidates, keep priority order.
            callee_ids = [c for c in dict.fromkeys(callee_ids)
                          if c != caller_id]
            if len(callee_ids) == 1:
                edges.append((caller_id, callee_ids[0], "calls"))
            elif callee_ids:
                # One call site, several interpretations: emit a
                # single prioritised placeholder so index time
                # keeps the first existing candidate instead of
                # storing every existing duplicate.
                edges.append((caller_id, "__rust__::" + json.dumps(
                    callee_ids, separators=(",", ":")), "calls"))
        # Type-namespace bindings declared in this block (or
        # inline module body) shadow outer bindings for the
        # whole scope and restore afterwards.
        child_types_bindings = type_bindings
        child_values = value_use_bindings
        child_wildcard = wildcard_use
        if node.type == "block" or (
                node.type == "declaration_list" and ancestors
                and ancestors[-1].type == "mod_item"):
            (child_types_bindings, child_values,
             child_wildcard) = scan_block_bindings(
                node.children, type_bindings,
                value_use_bindings, wildcard_use)
        scoped = scoped_names(node)
        if scoped is None:
            for child in node.children:
                find_calls(child, enclosing, container, self_type,
                           self_trait, trait_item, local_types,
                           local_bound, enclosing_function,
                           ancestors + (node,),
                           child_types_bindings, child_values,
                           child_wildcard, self_state)
        else:
            declared, popped = scoped
            inner = dict(local_types)
            inner_bound = set(local_bound) | popped
            for nm in popped:
                inner.pop(nm, None)
            for child in node.children:
                find_calls(child, enclosing, container, self_type,
                           self_trait, trait_item, inner,
                           inner_bound, enclosing_function,
                           ancestors + (node,),
                           child_types_bindings, child_values,
                           child_wildcard, self_state)
            _merge_scoped_types(local_types, inner, declared)
            _merge_scoped_bound(local_bound, inner_bound,
                                declared)
        if node.type in ("let_declaration", "assignment_expression"):
            pat = node.child_by_field_name(
                "pattern" if node.type == "let_declaration" else "left")
            value = node.child_by_field_name(
                "value" if node.type == "let_declaration" else "right")
            if pat is not None and pat.type != "identifier":
                # Destructuring let/assignment rebinds every
                # name in the pattern (shorthand field
                # bindings included).
                for nm in pattern_names(pat):
                    local_types.pop(nm, None)
                    local_bound.add(nm)
                    value_use_bindings.pop(nm, None)
                    if nm == "self":
                        self_state["valid"] = False
            elif pat is not None and value is None:
                local_types.pop(node_text(src, pat), None)
                local_bound.add(node_text(src, pat))
                value_use_bindings.pop(
                    node_text(src, pat), None)
            elif pat is not None and pat.type == "identifier" and \
                    value is not None:
                var = node_text(src, pat)
                known = None
                if value.type == "struct_expression":
                    name_node = value.child_by_field_name("name")
                    if name_node is not None:
                        known = node_text(
                            src, name_node).split("::")[-1]
                elif value.type == "identifier" and \
                        node_text(src, value) in defined:
                    known = node_text(src, value)  # unit struct
                elif value.type == "call_expression":
                    fn_node = value.child_by_field_name("function")
                    if fn_node is not None and \
                            fn_node.type == "scoped_identifier":
                        segs = flatten_scoped(fn_node)
                        if len(segs) >= 2 and segs[-1] == "new":
                            known = segs[-2]
                if known and known not in local_bound:
                    local_types[var] = known
                else:
                    # Plain reassignment, or a constructor of
                    # a locally bound (shadowed) type name:
                    # no receiver evidence.
                    local_types.pop(var, None)
                local_bound.add(var)
                value_use_bindings.pop(var, None)
                if var == "self":
                    # `mut self` reassignment invalidates the
                    # receiver evidence like any known receiver.
                    self_state["valid"] = False
        elif node.type == "compound_assignment_expr":
            # x += 1 rebinds x to the operation's result:
            # evidence is invalidated like a plain assignment
            # (this node type was previously unhandled, so
            # stale known-receiver evidence survived).
            for nm in pattern_names(
                    node.child_by_field_name("left")):
                local_types.pop(nm, None)
                local_bound.add(nm)
                value_use_bindings.pop(nm, None)
                if nm == "self":
                    self_state["valid"] = False

    # A top-level glob import could bind an otherwise unknown
    # scoped head (explicit heads take precedence).
    _root_wildcard = any(
        is_wild
        for child in tree.root_node.children
        if child.type == "use_declaration"
        for _local, _full, is_wild in parse_use_bindings(child))
    find_calls(tree.root_node, wildcard_use=_root_wildcard)
    symbols.append((f"{rel_path}::{MODULE_SENTINEL}", MODULE_SENTINEL, "file", rel_path, 1, code.count("\n") + 1))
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
        frm, to, kind = edge[0], edge[1], edge[2]
        if kind not in ("calls", "extends"):
            continue
        if to.startswith(UNRESOLVED_PREFIX):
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
            edges[i] = (frm, new_target, kind) + tuple(edge[3:])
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


def _ast_target_names(node: Any) -> list:
    """Names bound by an assignment/for/with target node."""
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, (ast.Tuple, ast.List)):
        names = []
        for elt in node.elts:
            names.extend(_ast_target_names(elt))
        return names
    if isinstance(node, ast.Starred):
        return _ast_target_names(node.value)
    return []


def _python_wildcard_exports(project_dir: str, target_file: str,
                             symbols_set: set) -> tuple:
    """What `from <target> import *` binds, read from the target file.

    Returns (exports, reexports, actual_file): exports is the set of
    names the wildcard binds, or None when that cannot be determined
    statically (target file missing/external, unparseable, or a
    non-literal, conditional, or otherwise nested `__all__`) —
    callers treat None as explicitly unresolved rather than guessing
    from public names.  Only a plain top-level literal `__all__`
    (optionally extended by a literal `+=`) is determinable; an
    `__all__` assigned inside if/try/for/with, imported, deleted,
    mutated (append/extend/...), or assigned through a `global`
    declaration may or may not be the module's `__all__` at import
    time.  With a literal `__all__` exports is exactly that list;
    without one it is the public (non-underscore) module-level
    names: defined, assigned, or re-exported.  reexports maps a
    bound name to (source_file, original_name) for names the target
    itself imported; original_name is None for a bound submodule.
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
    # Same containment policy as indexing/show: a wildcard target
    # that resolves outside the project root (symlink escape or a
    # crafted import path) is unresolved, never read.
    if not _within_root(Path(project_dir).expanduser().resolve(),
                        Path(full)):
        return None, {}, actual
    try:
        with open(full, errors="replace") as f:
            tree = ast.parse(f.read())
    except (OSError, SyntaxError, ValueError):
        return None, {}, actual

    all_names: Optional[set] = None
    dynamic_all = False
    reexports: dict[str, tuple] = {}
    bound_names: set = set()
    direct = {id(stmt) for stmt in tree.body}

    def record_import(stmt) -> None:
        if isinstance(stmt, ast.ImportFrom):
            if stmt.level:
                src_file = _resolve_relative_module(
                    actual, stmt.level, stmt.module)
            elif stmt.module:
                src_file = dotted_to_file(stmt.module)
            else:
                return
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

    def visit_module(node) -> None:
        """Walk module-level code (not function/class bodies).

        Collects bound/re-exported names from conditional blocks as
        well as plain top-level statements, and flags any `__all__`
        binding that is not a plain top-level literal assignment.
        """
        nonlocal dynamic_all
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                  ast.ClassDef, ast.Lambda)):
                # Decorators/defaults/bases still evaluate at module
                # level: a walrus `__all__` there is a module binding.
                # A walrus in the body is function/class local.
                header: list = []
                if isinstance(child, (ast.FunctionDef,
                                      ast.AsyncFunctionDef,
                                      ast.ClassDef)):
                    header.extend(child.decorator_list)
                if isinstance(child, (ast.FunctionDef,
                                      ast.AsyncFunctionDef,
                                      ast.Lambda)):
                    header.extend(child.args.defaults)
                    header.extend(d for d in child.args.kw_defaults
                                  if d is not None)
                if isinstance(child, ast.ClassDef):
                    header.extend(child.bases)
                    header.extend(k.value for k in child.keywords)
                for part in header:
                    for sub in ast.walk(part):
                        if isinstance(sub, ast.NamedExpr) and \
                                isinstance(sub.target, ast.Name) and \
                                sub.target.id == "__all__":
                            dynamic_all = True
                if isinstance(child, (ast.FunctionDef,
                                      ast.AsyncFunctionDef)):
                    # `global __all__` + assignment in the body can
                    # replace the module __all__ when called.
                    stack = list(child.body)
                    has_global = False
                    assigns_all = False
                    while stack:
                        n = stack.pop()
                        if isinstance(n, (ast.FunctionDef,
                                          ast.AsyncFunctionDef,
                                          ast.ClassDef, ast.Lambda)):
                            continue
                        if isinstance(n, ast.Global) and \
                                "__all__" in n.names:
                            has_global = True
                        if isinstance(n, (ast.Assign, ast.AnnAssign,
                                          ast.AugAssign)):
                            tgts = n.targets if isinstance(
                                n, ast.Assign) else [n.target]
                            if any("__all__" in _ast_target_names(t)
                                   for t in tgts):
                                assigns_all = True
                        stack.extend(ast.iter_child_nodes(n))
                    if has_global and assigns_all:
                        dynamic_all = True
                continue
            # Only a plain `__all__ = ...` / `__all__: T = ...` /
            # `__all__ += ...` target is determinable.  An unpacked
            # target (`__all__, _x = [...], 1`, `[*__all__] = ...`)
            # binds __all__ through a tuple/list/starred pattern:
            # dynamic, never a public-names fallback.  Chained
            # plain targets (`__all__ = _x = [...]`) stay plain.
            plain_all_stmt = id(child) in direct and isinstance(
                child, (ast.Assign, ast.AnnAssign, ast.AugAssign)) \
                and all(isinstance(t, ast.Name) for t in (
                    child.targets if isinstance(child, ast.Assign)
                    else [child.target]))
            if isinstance(child, (ast.Assign, ast.AnnAssign,
                                  ast.AugAssign)):
                tgts = child.targets if isinstance(
                    child, ast.Assign) else [child.target]
                names = [nm for t in tgts
                         for nm in _ast_target_names(t)]
                if isinstance(child, ast.AnnAssign) and \
                        child.value is None:
                    # Annotation alone does not bind the name.
                    names = []
                bound_names.update(names)
                if "__all__" in names and not plain_all_stmt:
                    dynamic_all = True
                if isinstance(child, ast.AugAssign) and \
                        "__all__" in names and \
                        not isinstance(child.op, ast.Add):
                    dynamic_all = True
            elif isinstance(child, (ast.For, ast.AsyncFor)):
                names = _ast_target_names(child.target)
                bound_names.update(names)
                if "__all__" in names:
                    dynamic_all = True
            elif isinstance(child, (ast.With, ast.AsyncWith)):
                for item in child.items:
                    if item.optional_vars is not None:
                        names = _ast_target_names(item.optional_vars)
                        bound_names.update(names)
                        if "__all__" in names:
                            dynamic_all = True
            elif isinstance(child, ast.ExceptHandler):
                if child.name:
                    bound_names.add(child.name)
                    if child.name == "__all__":
                        dynamic_all = True
            elif isinstance(child, ast.NamedExpr):
                names = _ast_target_names(child.target)
                bound_names.update(names)
                if "__all__" in names:
                    dynamic_all = True
            elif isinstance(child, ast.Delete):
                for t in child.targets:
                    if "__all__" in _ast_target_names(t):
                        dynamic_all = True
                    if isinstance(t, ast.Subscript) and \
                            isinstance(t.value, ast.Name) and \
                            t.value.id == "__all__":
                        dynamic_all = True
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                record_import(child)
                for alias in child.names:
                    bound = alias.asname or (
                        alias.name.split(".")[0]
                        if isinstance(child, ast.Import)
                        else alias.name)
                    if bound == "__all__":
                        dynamic_all = True
            elif isinstance(child, (ast.MatchAs, ast.MatchStar)):
                if child.name:
                    bound_names.add(child.name)
                    if child.name == "__all__":
                        dynamic_all = True
            elif isinstance(child, ast.MatchMapping):
                if child.rest:
                    bound_names.add(child.rest)
                    if child.rest == "__all__":
                        dynamic_all = True
            # Mutating __all__ in place (append/extend/insert/...)
            # or by subscript makes its contents undeterminable here.
            if isinstance(child, ast.Call) and \
                    isinstance(child.func, ast.Attribute) and \
                    isinstance(child.func.value, ast.Name) and \
                    child.func.value.id == "__all__":
                dynamic_all = True
            if isinstance(child, (ast.Assign, ast.AugAssign,
                                  ast.AnnAssign)):
                tgts = child.targets if isinstance(
                    child, ast.Assign) else [child.target]
                if any(isinstance(t, ast.Subscript) and
                       isinstance(t.value, ast.Name) and
                       t.value.id == "__all__" for t in tgts):
                    dynamic_all = True
            visit_module(child)

    visit_module(tree)
    # Plain top-level literal __all__ handling, in statement order.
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
        if any("__all__" in _ast_target_names(t) for t in targets) \
                and not any(isinstance(t, ast.Name)
                            and t.id == "__all__" for t in targets):
            dynamic_all = True  # unpacked target, see visit_module
        if any(isinstance(t, ast.Name) and t.id == "__all__"
               for t in targets):
            literal = _literal_str_list(value)
            if literal is None or (aug and all_names is None):
                dynamic_all = True
            elif aug:
                all_names.update(literal)
            else:
                all_names = set(literal)

    if dynamic_all:
        return None, reexports, actual
    if all_names is not None:
        return all_names, reexports, actual
    exports = {name for name in reexports
               if not name.startswith("_")}
    exports.update(name for name in bound_names
                   if not name.startswith("_"))
    prefix = actual + "::"
    for sym_id in symbols_set:
        if sym_id.startswith(prefix):
            qualified = sym_id[len(prefix):]
            if "." not in qualified and qualified != MODULE_SENTINEL \
                    and not qualified.startswith("_"):
                exports.add(qualified)
    return exports, reexports, actual


def resolve_wildcard_edges(edges: list, symbols_set: set,
                           project_dir: str) -> tuple[list, int]:
    """Resolve `__wildcard__::` placeholder edges to real symbols.

    extract_python emits a placeholder when a bare/attribute call or
    class base in a `from mod import *` file may be bound by the
    wildcard.  The placeholder payload is either a plain qualified
    name (legacy: resolve against the caller's wildcard targets,
    last exporting target wins) or a JSON binding-chain spec from
    resolve_reference(): each wildcard layer either binds the name
    (it exports it: edge to that symbol, or unresolved when the
    exported name has no symbol, e.g. a constant), leaves the
    earlier binding standing (it does not export the name: fall
    through to the fallback spec), or makes the reference
    unresolved (exports undeterminable: dynamic/conditional
    `__all__`, missing/external target — no fallback guessing).
    Unresolved placeholders become __unresolved__ candidates
    (ambiguous_symbol when exports are undeterminable,
    missing_symbol when the name is exported/bound without a
    symbol) for the insert-time split — never stored as edges,
    never silently dropped.  Returns (kept_edges, resolved_count).
    """
    cache: dict[str, tuple] = {}

    def exports_of(target: str) -> tuple:
        if target not in cache:
            cache[target] = _python_wildcard_exports(
                project_dir, target, symbols_set)
        return cache[target]

    def eval_spec(spec: dict) -> tuple:
        """(resolved_id_or_None, unresolved_reason_or_None)."""
        if "id" in spec:
            if spec["id"] is None:
                return None, "missing_symbol"
            return spec["id"], None
        if "unresolved" in spec:
            # A conditional module-level binding could decide
            # this reference (see extract_python): unresolved
            # conservatively, with the reason recorded there.
            return None, spec["unresolved"]
        target = spec["wildcard"]
        qualified = spec["qualified"]
        first, sep, rest = qualified.partition(".")
        remainder = "." + rest if sep else ""
        exports, reexports, actual = exports_of(target)
        if exports is None:
            # Undeterminable: unresolved, no guessing.
            return None, "ambiguous_symbol"
        if first not in exports:
            return eval_spec(spec.get("fallback") or {"id": None})
        candidate = f"{actual}::{first}{remainder}"
        if candidate in symbols_set:
            return candidate, None
        if first in reexports:
            src_file, original = reexports[first]
            if original is not None:
                cand = f"{src_file}::{original}{remainder}"
                if cand in symbols_set:
                    return cand, None
                if src_file.endswith(".py"):
                    pkg_cand = (src_file[:-3] + "/__init__.py::"
                                + original + remainder)
                    if pkg_cand in symbols_set:
                        return pkg_cand, None
            elif remainder:
                # Bound submodule: sub.func() -> sub.py::func.
                cand = f"{src_file}::{remainder[1:]}"
                if cand in symbols_set:
                    return cand, None
        # Exported but no matching symbol (a constant, an assigned
        # alias, a chained wildcard): it shadows the fallback
        # binding, so the reference is unresolved, not the fallback.
        return None, "missing_symbol"

    kept: list = []
    resolved = 0
    for edge in edges:
        frm, to, kind = edge[0], edge[1], edge[2]
        rest = tuple(edge[3:])
        if not to.startswith("__wildcard__::"):
            kept.append((frm, to, kind) + rest)
            continue
        payload = to[len("__wildcard__::"):]
        if payload.startswith("{"):
            try:
                spec = json.loads(payload)
            except ValueError:
                continue
            raw = spec.get("qualified") or payload
        else:
            caller_file = frm.partition("::")[0]
            spec = {"id": None}
            for target in _WILDCARD_IMPORTS.get(caller_file, []):
                spec = {"wildcard": target, "qualified": payload,
                        "fallback": spec}
            raw = payload
        resolved_id, reason = eval_spec(spec)
        if resolved_id is not None:
            kept.append((frm, resolved_id, kind) + rest)
            resolved += 1
        else:
            kept.append((frm, _unresolved_target(
                raw, reason or "missing_symbol"), kind) + rest)
    return kept, resolved


# Sentinels distinguishing "read go.mod from disk" (direct callers)
# and "go.mod exists but could not be read" from "go.mod is absent"
# (None) and from its text.  Absent and unreadable are not the
# same: absent permits the directory-suffix fallback, unreadable
# must drop cross-package placeholders and report incomplete.
_UNSET = object()
_GO_MOD_UNREADABLE = object()


def _go_module(go_mod_text: Optional[str]) -> Optional[str]:
    if not go_mod_text:
        return None
    for line in go_mod_text.splitlines():
        m = re.match(r"module\s+(\S+)", line.strip())
        if m:
            return m.group(1)
    return None


def _read_go_mod(project_dir: str) -> tuple:
    """(text, failed): text is None when go.mod is absent.

    A go.mod that exists but cannot be read — permission error, a
    directory in its place, a broken symlink, or a symlink
    resolving outside the project root — returns failed=True so
    indexing reports incomplete instead of treating the module
    configuration as absent and guessing package mapping.
    """
    path = os.path.join(project_dir, "go.mod")
    if not os.path.lexists(path):
        return None, False
    if not _within_root(Path(project_dir).expanduser().resolve(),
                        Path(path)):
        return None, True
    try:
        with open(path, errors="replace") as f:
            return f.read(), False
    except FileNotFoundError:
        # Vanished between lexists and open: absent, not unreadable.
        return (None, True) if os.path.lexists(path) else (None, False)
    except OSError:
        return None, True


def resolve_go_edges(edges: list, symbols_set: set,
                     project_dir: str,
                     go_mod_text=_UNSET) -> tuple[list, int]:
    """Resolve Go cross-package placeholder edges to real symbol IDs.

    extract_go emits `import/path::Fn` because one file cannot know
    which file defines Fn.  Here the package index maps
    (package directory, name) -> symbol IDs from every indexed Go
    file.  With a go.mod, an import under the module path maps to
    that directory exactly and anything else is external.  Without
    one, the longest directory suffix of the import path is used.
    External, ambiguous, or missing targets become
    __unresolved__ candidates (external / ambiguous_symbol /
    missing_module / missing_symbol) for the insert-time split:
    a phantom `demo/utils::Compute` ID that no symbol has is
    never stored as an edge.  An unreadable go.mod (passed in by
    the indexer, which reports the index incomplete) likewise
    leaves every cross-package placeholder unresolved
    (incomplete_index): configuration failure is not
    configuration absence, so the suffix fallback must not guess.
    Returns (kept_edges, resolved_count).
    """
    unreadable = go_mod_text is _GO_MOD_UNREADABLE
    if go_mod_text is _UNSET:
        text, failed = _read_go_mod(project_dir)
        if failed:
            raise OSError(
                f"Could not read {os.path.join(project_dir, 'go.mod')}; "
                "refusing to resolve Go packages without it.")
        module = _go_module(text)
    elif unreadable:
        module = None
    else:
        module = _go_module(go_mod_text)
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
    for edge in edges:
        frm, to, kind = edge[0], edge[1], edge[2]
        rest = tuple(edge[3:])
        to_file, sep, fn = to.partition("::")
        if kind != "calls" or not sep or to_file.endswith(".go") \
                or "::" in fn or not frm.partition("::")[0].endswith(".go") \
                or to.startswith(UNRESOLVED_PREFIX):
            kept.append((frm, to, kind) + rest)
            continue
        import_path = to_file
        pkg_dir: Optional[str] = None
        reason: Optional[str] = None
        if module is not None:
            if import_path == module:
                pkg_dir = "."
            elif import_path.startswith(module + "/"):
                pkg_dir = import_path[len(module) + 1:]
            else:
                reason = "external"  # stdlib/third-party
        elif unreadable:
            # go.mod exists but could not be read: no suffix
            # fallback guessing; the indexer reports incomplete.
            reason = "incomplete_index"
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
                else:
                    reason = "ambiguous_symbol"
            else:
                reason = "external"
        candidates = package_index.get((pkg_dir, fn), []) if pkg_dir else []
        if len(candidates) == 1:
            kept.append((frm, candidates[0], kind) + rest)
            resolved += 1
        else:
            if reason is None:
                if len(candidates) > 1:
                    reason = "ambiguous_symbol"
                elif pkg_dir in {d for d, _ in package_index}:
                    reason = "missing_symbol"
                else:
                    reason = "missing_module"
            kept.append((frm, _unresolved_target(to, reason),
                         kind) + rest)
    return kept, resolved


def resolve_rust_edges(edges: list, symbols_set: set,
                       project_dir: Optional[str] = None) -> tuple[list, int]:
    """Resolve Rust candidate edges against the whole project.

    extract_rust emits the plausible candidates for a scoped or
    imported path (helper.rs vs helper/mod.rs, lib.rs vs main.rs,
    symbol-in-parent vs submodule file, local module vs external
    crate) as one prioritised `__rust__::` placeholder per call
    site, because one file cannot tell which is real.  Here, with
    the whole project's symbol set, the first candidate whose
    target symbol actually exists is kept and the rest are
    dropped — the same existence check Go placeholders get, plus
    dedupe when several candidates exist.  External crates/macros
    (`use external_crate::foo; foo()`, `serde_json::json!`,
    `crate::nonexistent::bar()`) therefore produce no stored
    phantom edge, while a local module that really defines the
    name keeps its edge.  For a lib.rs/main.rs candidate pair
    (`crate::root_fn` defined in both roots), the root whose
    `mod` tree actually includes the caller file wins when
    exactly one does; otherwise lib.rs (extraction order) wins.
    `implements` edges also require the implementing type to
    exist, so `impl Display for String` fabricates neither end.
    Candidates with no existing target become __unresolved__
    rows (missing_module/missing_symbol) for the insert-time
    split instead of being silently dropped.
    Returns (kept_edges, dropped_count).
    """
    indexed_rs = {sym.partition("::")[0] for sym in symbols_set
                  if sym.partition("::")[0].endswith(".rs")}
    members_cache: dict[str, set] = {}

    def crate_members(root_file: str) -> set:
        """Files reachable from a crate root through `mod x;`."""
        if root_file in members_cache:
            return members_cache[root_file]
        members: set = set()
        stack = [root_file]
        while stack:
            current = stack.pop()
            if current in members or current not in indexed_rs:
                continue
            members.add(current)
            if project_dir is None:
                continue
            member_path = Path(os.path.join(
                project_dir, current.replace("/", os.sep)))
            if not _within_root(
                    Path(project_dir).expanduser().resolve(),
                    member_path):
                continue
            try:
                with open(member_path, errors="replace") as f:
                    code = f.read()
            except OSError:
                continue
            cur_dir = posixpath.dirname(current)
            stem = posixpath.basename(current)[:-3]
            sub_dir = cur_dir if stem in ("main", "lib", "mod") \
                else posixpath.join(cur_dir, stem) if cur_dir \
                else stem
            for mod_name in re.findall(
                    r"(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?"
                    r"mod\s+([A-Za-z_]\w*)\s*;", code):
                for cand in (posixpath.join(sub_dir, mod_name)
                             + ".rs",
                             posixpath.join(sub_dir, mod_name,
                                            "mod.rs")):
                    if cand in indexed_rs:
                        stack.append(cand)
                        break
        members_cache[root_file] = members
        return members

    def prefer_caller_root(candidates: list, caller_file: str) -> list:
        """Reorder a lib.rs/main.rs pair by crate membership."""
        if project_dir is None:
            return candidates
        result = list(candidates)
        for i, cand in enumerate(result):
            cand_file, _, qualified = cand.partition("::")
            if posixpath.basename(cand_file) not in ("lib.rs",
                                                     "main.rs"):
                continue
            cand_dir = posixpath.dirname(cand_file)
            pair = {}
            for j, other in enumerate(result):
                other_file, _, other_q = other.partition("::")
                if other_q == qualified and \
                        posixpath.dirname(other_file) == cand_dir and \
                        posixpath.basename(other_file) in (
                            "lib.rs", "main.rs"):
                    pair[posixpath.basename(other_file)] = j
            if len(pair) != 2:
                continue
            lib_file = posixpath.join(cand_dir, "lib.rs") \
                if cand_dir else "lib.rs"
            main_file = posixpath.join(cand_dir, "main.rs") \
                if cand_dir else "main.rs"
            in_lib = caller_file in crate_members(lib_file)
            in_main = caller_file in crate_members(main_file)
            if in_lib == in_main:
                continue  # both/neither: extraction order stands
            want = "lib.rs" if in_lib else "main.rs"
            other_name = "main.rs" if in_lib else "lib.rs"
            if pair[want] > pair[other_name]:
                result[pair[want]], result[pair[other_name]] = \
                    result[pair[other_name]], result[pair[want]]
            break
        return result

    files_set = {sym.partition("::")[0] for sym in symbols_set}
    kept: list = []
    dropped = 0
    for edge in edges:
        frm, to, kind = edge[0], edge[1], edge[2]
        rest = tuple(edge[3:])
        if to.startswith(UNRESOLVED_PREFIX):
            kept.append((frm, to, kind) + rest)
            continue
        caller_file = frm.partition("::")[0]
        if frm.startswith("__rust__::"):
            # Implements placeholder: candidate type IDs in frm,
            # candidate trait IDs in to (see extract_rust).
            try:
                spec = json.loads(frm[len("__rust__::"):])
            except ValueError:
                spec = {}
            if not isinstance(spec, dict):
                spec = {}
            caller_file = spec.get("file") or caller_file
            from_candidates = [c for c in spec.get("from", [])
                               if isinstance(c, str)]
            from_candidates = prefer_caller_root(
                from_candidates, caller_file)
            chosen_from = next((c for c in from_candidates
                                if c in symbols_set), None)
            dropped += len(from_candidates) - \
                (1 if chosen_from else 0)
            if chosen_from is None:
                # Type endpoint unresolved: record it (owned by
                # the impl file) instead of dropping silently.
                try:
                    trait_candidates = json.loads(
                        to[len("__rust__::"):]) \
                        if to.startswith("__rust__::") else [to]
                except ValueError:
                    trait_candidates = []
                if not isinstance(trait_candidates, list):
                    trait_candidates = []
                trait_candidates = [c for c in trait_candidates
                                    if isinstance(c, str)]
                dropped += len(trait_candidates)
                raw_from = (from_candidates[0] if from_candidates
                            else f"{caller_file}::{MODULE_SENTINEL}")
                raw_to = trait_candidates[0] if trait_candidates else to
                kept.append((raw_from, _unresolved_target(
                    raw_to,
                    _classify_missing(raw_from, files_set)),
                    kind) + rest)
                continue
            frm = chosen_from
        if to.startswith("__rust__::"):
            try:
                candidates = json.loads(to[len("__rust__::"):])
            except ValueError:
                candidates = []
            if not isinstance(candidates, list):
                candidates = []
            candidates = [c for c in candidates
                          if isinstance(c, str)]
            candidates = prefer_caller_root(candidates, caller_file)
            chosen = next((c for c in candidates
                           if c in symbols_set), None)
            dropped += len(candidates) - (1 if chosen else 0)
            if chosen is not None:
                kept.append((frm, chosen, kind) + rest)
            elif candidates:
                # No candidate exists (external crate/macro or
                # missing module/symbol): unresolved, not stored
                # as a phantom edge and not silently dropped.
                kept.append((frm, _unresolved_target(
                    candidates[0],
                    _classify_missing(candidates[0], files_set)),
                    kind) + rest)
            continue
        if caller_file.endswith(".rs") and (
                to not in symbols_set
                or (kind == "implements" and frm not in symbols_set)):
            dropped += 1
            missing = to if frm in symbols_set else frm
            kept.append((frm, _unresolved_target(
                to, _classify_missing(missing, files_set)),
                kind) + rest)
            continue
        kept.append((frm, to, kind) + rest)
    return kept, dropped

def resolve_js_member_edges(edges: list, symbols_set: set,
                            project_dir: str) -> tuple:
    """Resolve `__js_member__::` placeholder edges by member kind.

    extract_js_ts emits a placeholder for a member call through
    an imported or namespace class, carrying the candidate
    target ID, the required kind (static for `Widget.stat()` /
    `utils.Widget.stat()`, instance for `x.send()` /
    `new Widget().send()`), and the raw spelling.  The target
    file's per-generation static/instance member sets are read
    from disk (like Python wildcard exports, so an unchanged
    target on an incremental run is still kind-checked against
    its current contents): a member that is not in the required
    kind of the final addressable generation of that exact
    qualified class — wrong kind, only in a block-scoped or
    differently-namespaced same-named class, or the final
    top-level binding is not a known class generation — is
    demoted to unresolved missing_symbol with the raw spelling
    (never the candidate ID, which stored-edge promotion would
    turn back into an edge), and every other candidate passes
    through for ordinary existence validation — an absent
    member/module keeps its missing_symbol/missing_module
    classification there.  Returns (edges, demoted).
    """
    cache: dict[str, Optional[dict]] = {}

    def member_kinds(target_file: str) -> Optional[dict]:
        if target_file in cache:
            return cache[target_file]
        kinds: Optional[dict] = None
        full = os.path.join(project_dir,
                            target_file.replace("/", os.sep))
        if _within_root(Path(project_dir).expanduser().resolve(),
                        Path(full)) and os.path.isfile(full):
            try:
                with open(full, encoding="utf-8",
                          errors="replace") as fh:
                    code = fh.read()
            except OSError:
                code = None
            if code is not None:
                lang = detect_language(target_file) or \
                    "javascript"
                extract_js_ts(code, target_file, lang)
                kinds = _JS_MEMBER_KINDS.get(target_file, {})
        cache[target_file] = kinds
        return kinds

    out: list = []
    demoted = 0
    for edge in edges:
        frm, to, kind = edge[0], edge[1], edge[2]
        if not to.startswith("__js_member__::"):
            out.append(edge)
            continue
        try:
            spec = json.loads(to[len("__js_member__::"):])
        except ValueError:
            spec = {}
        target = spec.get("target") if isinstance(
            spec, dict) else None
        if not isinstance(target, str):
            out.append((frm, _unresolved_target(
                str(to), "missing_symbol"), kind)
                + tuple(edge[3:]))
            demoted += 1
            continue
        required = spec.get("kind")
        raw = spec.get("raw") or target
        target_file, _, qualified = target.partition("::")
        if required in ("static", "instance"):
            kinds = member_kinds(target_file)
            if kinds is not None:
                class_qualified, _, member = \
                    qualified.rpartition(".")
                generation = kinds.get(class_qualified)
                required_set = generation[
                    0 if required == "static" else 1] \
                    if generation is not None else set()
                if generation is not None and \
                        member in required_set:
                    # An alias generation (`export const
                    # Gadget = Widget`) shares Widget's info:
                    # target the real member symbol.
                    out.append((frm, f"{target_file}::"
                                f"{generation[2]}.{member}",
                                kind) + tuple(edge[3:]))
                    continue
                other_set = generation[
                    1 if required == "static" else 0] \
                    if generation is not None else set()
                if target in symbols_set or (
                        class_qualified in kinds and (
                            generation is None
                            or member in other_set)):
                    out.append((frm, _unresolved_target(
                        raw, "missing_symbol"), kind)
                        + tuple(edge[3:]))
                    demoted += 1
                    continue
        out.append((frm, target, kind) + tuple(edge[3:]))
    return out, demoted


def _dependency_targets(code: str, rel_path: str, lang: str) -> set:
    """Files whose change can change this file's stored edges.

    Returns dependency tokens: exact project-relative paths, or a
    directory prefix ending in "/" for Go packages (any file in the
    package directory).  Incremental indexing reindexes the
    transitive importers of a changed/new/deleted file, because
    several resolutions are decided at index time from other files:
    Python wildcard exports (and re-export chains), Rust candidate
    existence, Go package membership.  Without this, changing a
    wildcard target while the caller is unchanged left the caller's
    old edge in place (or missing a new one) where a force index
    would drop/add it.

    For Python this also refreshes _REEXPORTS[rel_path] from the
    file's imports, so re-export resolution works when the
    re-exporting file itself is unchanged.
    """
    deps: set = set()
    rel_posix = rel_path.replace("\\", "/")

    def add_py_module(target_file: str) -> None:
        deps.add(target_file)
        if target_file.endswith(".py"):
            deps.add(target_file[:-3] + "/__init__.py")

    if lang == "python":
        reexports: dict[str, tuple] = {}
        try:
            tree = ast.parse(code)
        except (SyntaxError, ValueError):
            _REEXPORTS[rel_path] = reexports
            return deps
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    target_file = _resolve_relative_module(
                        rel_posix, node.level, node.module)
                elif node.module:
                    target_file = dotted_to_file(node.module)
                else:
                    continue
                add_py_module(target_file)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    reexports[alias.asname or alias.name] = (
                        target_file, alias.name)
                    # `from pkg import sub` may bind pkg/sub.py.
                    if target_file.endswith(".py"):
                        base = target_file[:-3]
                        deps.add(f"{base}/{alias.name}.py")
                        deps.add(f"{base}/{alias.name}/__init__.py")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    for i in range(1, len(parts) + 1):
                        add_py_module(
                            dotted_to_file(".".join(parts[:i])))
        _REEXPORTS[rel_path] = reexports
        return deps
    if lang == "rust":
        _symbols, edges = extract_rust(code, rel_path)
        needs_membership = False
        for frm, to, _kind in edges:
            targets = [to]
            if to.startswith("__rust__::"):
                try:
                    parsed = json.loads(to[len("__rust__::"):])
                except ValueError:
                    parsed = []
                targets = parsed if isinstance(parsed, list) else []
            if frm.startswith("__rust__::"):
                try:
                    spec = json.loads(frm[len("__rust__::"):])
                except ValueError:
                    spec = {}
                if isinstance(spec, dict) and \
                        isinstance(spec.get("from"), list):
                    targets = targets + spec["from"]
            for target in targets:
                if not isinstance(target, str) or \
                        target.startswith(UNRESOLVED_PREFIX):
                    continue
                target_file = target.partition("::")[0]
                if target_file.endswith(".rs") and \
                        target_file != rel_posix:
                    deps.add(target_file)
            target_files = {t.partition("::")[0] for t in targets
                            if isinstance(t, str)}
            if any(posixpath.basename(f) == "lib.rs"
                   and posixpath.join(posixpath.dirname(f),
                                      "main.rs") in target_files
                   for f in target_files):
                needs_membership = True
        if not needs_membership:
            return deps
        # Crate membership (which of lib.rs/main.rs includes this
        # file) is decided by `mod` declarations in the roots and
        # ancestor module files, so a change there can re-resolve
        # this file's crate:: candidates even when neither the
        # caller nor the target changed.
        dir_parts = [p for p in posixpath.dirname(rel_posix).split("/")
                     if p and p != "."]
        if "src" in dir_parts:
            root_dir = dir_parts[:dir_parts.index("src") + 1]
        else:
            root_dir = []
        for root_name in ("lib.rs", "main.rs"):
            root_file = posixpath.join(*(root_dir + [root_name]))
            if root_file != rel_posix:
                deps.add(root_file)
        for i in range(len(root_dir), len(dir_parts) + 1):
            prefix = dir_parts[:i]
            for cand in (posixpath.join(*(prefix + ["mod.rs"])),
                         posixpath.join(*prefix) + ".rs"
                         if prefix else None):
                if cand and cand != rel_posix:
                    deps.add(cand)
        return deps
    if lang == "go":
        _symbols, edges = extract_go(code, rel_path)
        for _frm, to, _kind in edges:
            if to.startswith(UNRESOLVED_PREFIX):
                continue
            import_path = to.partition("::")[0]
            if import_path.endswith(".go"):
                continue
            # Package directory is a suffix of the import path
            # (exact with go.mod, longest suffix without): depend
            # on every suffix directory; false positives only cost
            # a reindex of this file.
            parts = import_path.split("/")
            for i in range(len(parts)):
                deps.add("/".join(parts[i:]) + "/")
            # The import may be the module root itself
            # (import "example.com/demo" -> package in "."):
            # depend on root-level files too.
            deps.add(".")
        return deps
    if lang in ("javascript", "typescript"):
        _symbols, edges = extract_js_ts(code, rel_path, lang)
        for _frm, to, _kind in edges:
            if to.startswith(UNRESOLVED_PREFIX):
                continue
            if to.startswith("__js_member__::"):
                # Member-kind resolution reads the target file,
                # so a kind change there re-resolves this file
                # even for an import_map (non-relative) import
                # the specifier scan below cannot see.
                try:
                    spec = json.loads(
                        to[len("__js_member__::"):])
                except ValueError:
                    spec = {}
                target = spec.get("target") if isinstance(
                    spec, dict) else None
                if isinstance(target, str):
                    target_file = target.partition("::")[0]
                    if target_file != rel_posix:
                        deps.add(target_file)
                continue
            target_file = to.partition("::")[0]
            if target_file != rel_posix:
                deps.add(target_file)
        # Import/re-export specifiers with no call edge still make
        # this file's resolution depend on the target file.
        file_dir = posixpath.dirname(rel_posix)
        for m in re.finditer(
                r"""(?:from\s+|import\s*\(?\s*|require\s*\(\s*)"""
                r"""['"](\.[^'"]+)['"]""", code):
            spec = m.group(1)
            joined = posixpath.normpath(
                posixpath.join(file_dir, spec)) if file_dir else \
                posixpath.normpath(spec)
            if joined.startswith("../"):
                continue
            deps.add(joined)
            for ext in (".js", ".ts", ".tsx"):
                deps.add(joined + ext)
                deps.add(joined + "/index" + ext)
        return deps
    return deps


def _revalidate_stored_edges(cur) -> tuple:
    """Demote dangling stored edges; promote newly-resolved ones.

    Runs inside the indexing transaction after new rows are
    inserted, before commit (the deferred endpoint FKs are the
    backstop).  An edge whose endpoint was deleted/renamed in
    another file is demoted to unresolved_edges with its owner
    preserved — deleting/reindexing one file never silently
    destroys another file's facts.  An unresolved row whose
    concrete raw_target (and from_id) now exists is promoted
    back to an edge, so a target appearing later resolves even
    when dependency invalidation did not re-extract the owner.
    unknown_receiver/ambiguous rows never promote: their raw
    spelling is not a symbol ID and uniqueness is not evidence.
    Returns (demoted, promoted).
    """
    symbols_set = {r[0] for r in cur.execute("SELECT id FROM symbols")}
    files_set = {r[0] for r in cur.execute("SELECT path FROM files")}
    demoted = 0
    for frm, to, kind, owner in cur.execute(
            "SELECT from_id, to_id, kind, owner_file FROM edges"
            ).fetchall():
        if frm in symbols_set and to in symbols_set:
            continue
        outcome, row = _split_candidate(
            frm, to, kind, owner, symbols_set, files_set)
        assert outcome == "unresolved"
        cur.execute(
            "INSERT OR IGNORE INTO unresolved_edges "
            "(from_id, raw_target, kind, reason, owner_file) "
            "VALUES (?,?,?,?,?)", row)
        cur.execute(
            "DELETE FROM edges WHERE from_id = ? AND to_id = ? "
            "AND kind = ? AND owner_file = ?", (frm, to, kind, owner))
        demoted += 1
    promoted = 0
    for frm, raw, kind, reason, owner in cur.execute(
            "SELECT from_id, raw_target, kind, reason, owner_file "
            "FROM unresolved_edges").fetchall():
        if reason not in ("missing_module", "missing_symbol",
                          "external"):
            continue
        if frm in symbols_set and raw in symbols_set:
            cur.execute(
                "INSERT OR IGNORE INTO edges "
                "(from_id, to_id, kind, owner_file) VALUES (?,?,?,?)",
                (frm, raw, kind, owner))
            cur.execute(
                "DELETE FROM unresolved_edges WHERE from_id = ? "
                "AND raw_target = ? AND kind = ? AND reason = ? "
                "AND owner_file = ?", (frm, raw, kind, reason, owner))
            promoted += 1
    return demoted, promoted


class _ForceRebuildNeeded(Exception):
    """Internal: an incremental run found the existing DB incompatible
    (ID version, project root, or config fingerprint) and the rebuild
    must go through the atomic temp-DB path in index_project()."""


def _index_project_in_place(project_dir: str, db_path: Optional[str] = None, force: bool = False, import_map: Optional[dict] = None) -> dict[str, Any]:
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

    global _REEXPORTS, _WILDCARD_IMPORTS, _IMPORT_MAP
    # import_map=None means auto-detect `.litecodegraph.json` at the
    # project root (not cwd); pass {} to explicitly disable it.
    _IMPORT_MAP = load_import_map(None, project_dir) \
        if import_map is None else import_map
    # Resolution also depends on go.mod (Go package mapping) and the
    # import map; if either changes, stored edges may be stale in
    # ways per-file invalidation cannot see, so force one reindex.
    # An unreadable go.mod is not an absent go.mod: it gets its
    # own fingerprint (so a later readable go.mod forces a clean
    # re-resolve) and is reported in result["failed"] with
    # complete=False, with Go cross-package references unresolved rather
    # than suffix-guessed (see resolve_go_edges).
    _go_mod_text, _go_mod_failed = _read_go_mod(project_dir)
    config_fingerprint = hashlib.sha256(json.dumps(
        [_IMPORT_MAP,
         "\0go.mod-unreadable" if _go_mod_failed
         else (_go_mod_text or "")],
        sort_keys=True).encode()).hexdigest()

    if not force:
        # Compatibility guards: a populated DB that is incompatible
        # with an incremental run must be rebuilt from scratch — but
        # never by clearing it in place (a failed rebuild would
        # destroy the last good graph).  Raise and let index_project
        # rebuild into a temp DB and atomically replace this one.
        #   * ID version: pre-qualification IDs must not mix with
        #     current qualified IDs.
        #   * Project root: a DB bound to another project must never
        #     be incrementally merged into (its files would be pruned
        #     as "deleted" and its symbols mixed with this project's).
        #     Also covers an explicit --db reused for a new project.
        #   * Config fingerprint: go.mod / import-map changes can
        #     stale stored edges invisibly to per-file invalidation.
        meta = dict(cur.execute(
            "SELECT key, value FROM meta WHERE key IN "
            "('id_version', 'project_root', 'config_fingerprint')"
        ).fetchall())
        has_symbols = cur.execute(
            "SELECT COUNT(*) FROM symbols").fetchone()[0] > 0
        if has_symbols and (
                meta.get("id_version") != ID_VERSION
                or (meta.get("project_root") is not None
                    and meta["project_root"] != project_dir)
                or (meta.get("config_fingerprint") is not None
                    and meta["config_fingerprint"] != config_fingerprint)):
            conn.close()
            raise _ForceRebuildNeeded(project_dir)

    if force:
        # Only reached on a fresh temp DB via _atomic_force_rebuild
        # (or a brand-new DB): clearing here cannot destroy a prior
        # graph, because the prior graph lives in a different file
        # until the atomic replace.
        cur.execute("DELETE FROM edges")
        cur.execute("DELETE FROM unresolved_edges")
        cur.execute("DELETE FROM symbols")
        cur.execute("DELETE FROM files")
        cur.execute("DELETE FROM symbols_fts")
        cur.execute(
            "DELETE FROM meta WHERE key LIKE 'deps:%' "
            "OR key LIKE 'reexports:%'")
        conn.commit()
        existing: dict[str, tuple] = {}
    else:
        cur.execute("SELECT path, mtime, hash FROM files")
        existing = {r[0]: (r[1], r[2]) for r in cur.fetchall()}

    supported_exts = {".py", ".js", ".ts", ".tsx", ".go", ".rs"}
    # Files that could not be read/stat'd this run.  Their previously
    # indexed rows are preserved (never purged on a failed read) and
    # they are surfaced in result["failed"] / result["complete"].
    failed_reads: list[str] = ["go.mod"] if _go_mod_failed else []
    walk_errors: list[str] = []
    py_files: list[str] = []
    # Symlink policy (documented in docs/how-it-works.md):
    # directory symlinks are never followed; a file symlink whose
    # target resolves inside the project root is indexed under the
    # link's path; a file symlink resolving outside the root is
    # neither indexed nor read, and is reported in
    # result["skipped_outside_root"] (not as a read failure — the
    # graph is complete for the project as defined by its root).
    skipped_outside_root: list[str] = []
    root_resolved = Path(project_dir).resolve()
    for root, dirs, files in os.walk(
            project_dir,
            onerror=lambda e: walk_errors.append(e.filename or str(e))):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("__pycache__", "node_modules", "venv", ".venv") and not os.path.islink(os.path.join(root, d))]
        for f in files:
            if Path(f).suffix.lower() in supported_exts:
                full = os.path.join(root, f)
                if not _within_root(root_resolved, Path(full)):
                    skipped_outside_root.append(
                        os.path.relpath(full, project_dir))
                    continue
                py_files.append(full)

    _REEXPORTS = {}
    _WILDCARD_IMPORTS = {}
    all_symbols: list[Symbol] = []
    all_edges: list[Edge] = []
    all_files: list[tuple[str, str, float, int, str]] = []
    # Per-file dependency tokens / re-export tables persisted in
    # meta (`deps:<rel>`, `reexports:<rel>`), so an incremental run
    # knows which unchanged importers a changed file invalidates
    # without re-parsing the whole project.  DBs predating this
    # have no entries: those files are scanned once below and the
    # entries stored for next time.
    stored_deps: dict[str, set] = {}
    meta_updates: dict[str, str] = {}
    meta_deletes: set = set()
    current_rel_paths = {os.path.relpath(f, project_dir)
                         for f in py_files}
    deleted_paths = set(existing.keys()) - current_rel_paths
    if walk_errors:
        # Incomplete traversal is not deletion: files under a
        # directory we could not walk only *look* deleted.  Keep
        # their rows and report the traversal failure instead.
        failed_reads.extend(
            os.path.relpath(p, project_dir) for p in walk_errors)
        deleted_paths = set()
    if not force:
        for key, value in cur.execute(
                "SELECT key, value FROM meta WHERE key LIKE 'deps:%' "
                "OR key LIKE 'reexports:%'"):
            rel = key.partition(":")[2]
            if rel not in current_rel_paths:
                continue
            try:
                parsed = json.loads(value)
            except ValueError:
                continue
            if key.startswith("deps:"):
                stored_deps[rel] = set(parsed)
            elif isinstance(parsed, dict):
                _REEXPORTS[rel] = {
                    name: tuple(entry)
                    for name, entry in parsed.items()}

    t0 = time.time()
    # Prune deleted files.  Deleting the files row cascades to
    # that file's symbols and to the edges/unresolved rows it
    # owns (owner_file) — and nothing else: incoming edges owned
    # by other files survive here and are re-resolved by
    # invalidating their importers below, or demoted to
    # unresolved_edges by _revalidate_stored_edges() when the
    # owner is not re-extracted.  No from_id-prefix purge.
    if deleted_paths:
        for dp in deleted_paths:
            cur.execute("DELETE FROM files WHERE path = ?", (dp,))
            meta_deletes.add(f"deps:{dp}")
            meta_deletes.add(f"reexports:{dp}")
    to_reindex = []
    unchanged = []
    unchanged_deps: dict[str, set] = {}
    code_cache: dict[str, str] = {}
    for full in py_files:
        rel = os.path.relpath(full, project_dir)
        try:
            st = os.stat(full)
        except OSError:
            # Vanished/unreadable between walk and stat: preserve any
            # previously indexed rows, report, move on.
            failed_reads.append(rel)
            continue
        if rel in existing and not force and abs(st.st_mtime - existing[rel][0]) < 0.01:
            # mtime unchanged is not proof of unchanged content (git
            # checkout, touch -r): verify against the stored hash.
            try:
                code = open(full, "r", errors="replace").read()
            except OSError:
                failed_reads.append(rel)
                continue
            file_hash = hashlib.md5(code.encode("utf-8", errors="replace")).hexdigest()
            if existing[rel][1] is not None and file_hash == existing[rel][1]:
                unchanged.append((full, rel, st))
                if rel in stored_deps:
                    unchanged_deps[rel] = stored_deps[rel]
                else:
                    # No persisted dependencies (older DB): scan
                    # once so invalidation below is still correct.
                    lang = detect_language(full) or "unknown"
                    deps = _dependency_targets(code, rel, lang)
                    unchanged_deps[rel] = deps
                    meta_updates[f"deps:{rel}"] = json.dumps(
                        sorted(deps))
                    reexports = _REEXPORTS.get(rel, {})
                    if reexports:
                        meta_updates[f"reexports:{rel}"] = json.dumps(
                            {k: list(v)
                             for k, v in reexports.items()})
                continue
            code_cache[rel] = code
        to_reindex.append((full, rel, st))

    # Invalidate unchanged importers of changed/new/deleted files,
    # transitively: their stored edges were resolved against the
    # old state of those files (wildcard exports, Rust candidate
    # existence, Go package membership, re-export chains), so
    # leaving them would make incremental != force.  E.g. lib.py
    # renames the helper app.py wildcard-imports: app.py is
    # unchanged but must be re-resolved or its stale edge remains.
    affected = {rel for _full, rel, _st in to_reindex} | deleted_paths
    invalidated = []
    remaining = {rel: (full, st) for full, rel, st in unchanged}
    progress = True
    while progress:
        progress = False
        for rel in list(remaining):
            deps = unchanged_deps.get(rel, set())
            if any(token == path or (token.endswith("/")
                                     and path.startswith(token))
                   or (token == "." and "/" not in path)
                   for token in deps for path in affected):
                full, st = remaining.pop(rel)
                invalidated.append((full, rel, st))
                affected.add(rel)
                progress = True
    to_reindex.extend(invalidated)

    # Stage every read BEFORE purging anything: a file that cannot
    # be read keeps its previously indexed symbols/edges and is
    # reported in result["failed"], instead of being purged first
    # and then silently dropped on the failed read.
    staged = []
    for full, rel, st in to_reindex:
        code = code_cache.get(rel)
        if code is None:
            try:
                code = open(full, "r", errors="replace").read()
            except OSError:
                failed_reads.append(rel)
                continue
        staged.append((full, rel, st, code))

    # Purge old data only for files successfully staged above.
    # Edges/unresolved rows are purged by owner_file (the file
    # whose declaration site generated them), never by from_id
    # prefix: reindexing a type's file must not delete an
    # `implements` edge owned by the impl file, and reindexing a
    # target file must not delete incoming edges owned by its
    # callers.  Those survive and are revalidated before commit.
    if staged and not force:
        rel_paths = [r[1] for r in staged]
        cur.executemany(
            "DELETE FROM edges WHERE owner_file = ?",
            [(p,) for p in rel_paths])
        cur.executemany(
            "DELETE FROM unresolved_edges WHERE owner_file = ?",
            [(p,) for p in rel_paths])
        cur.executemany("DELETE FROM symbols WHERE file = ?",
                        [(p,) for p in rel_paths])

    for full, rel, st, code in staged:
        file_hash = hashlib.md5(code.encode("utf-8", errors="replace")).hexdigest()
        lang = detect_language(full) or "unknown"
        # Drop any persisted re-export/wildcard state for this file
        # before re-extracting, so stale entries from its previous
        # contents cannot leak into resolution.
        _REEXPORTS.pop(rel, None)
        _WILDCARD_IMPORTS.pop(rel, None)
        symbols, edges = extract_symbols_and_edges(code, full, rel, lang)
        all_symbols.extend(symbols)
        # Tag every candidate with its owner file: purge and
        # unresolved storage are owner-driven from here on.
        all_edges.extend((frm, to, kind, rel)
                         for frm, to, kind in edges)
        all_files.append((rel, lang, st.st_mtime, st.st_size, file_hash))
        deps = _dependency_targets(code, rel, lang)
        meta_updates[f"deps:{rel}"] = json.dumps(sorted(deps))
        reexports = _REEXPORTS.get(rel, {}) if lang == "python" else {}
        if reexports:
            meta_updates[f"reexports:{rel}"] = json.dumps(
                {k: list(v) for k, v in reexports.items()})
            meta_deletes.discard(f"reexports:{rel}")
        else:
            meta_deletes.add(f"reexports:{rel}")

    # Resolve re-export chains for targets that don't resolve directly.
    # The symbol set includes unchanged files still in the DB (after
    # the purge above, only their rows remain), so incremental runs
    # resolve against the whole project, not just re-parsed files.
    symbols_set = {s[0] for s in all_symbols}
    symbols_set.update(r[0] for r in cur.execute("SELECT id FROM symbols"))
    # Wildcard placeholders -> exported symbols or unresolved rows.
    all_edges, wildcard_edges_resolved = resolve_wildcard_edges(
        all_edges, symbols_set, project_dir)
    reexports_followed = resolve_reexport_edges(symbols_set, all_edges)
    # Go cross-package placeholders -> real IDs or unresolved rows.
    all_edges, go_edges_resolved = resolve_go_edges(
        all_edges, symbols_set, project_dir,
        go_mod_text=(_GO_MOD_UNREADABLE if _go_mod_failed
                     else _go_mod_text))
    # Rust candidate placeholders -> first existing candidate
    # (external crates/macros unresolved, never phantom; several
    # existing candidates dedupe to the prioritised one).
    all_edges, rust_edges_dropped = resolve_rust_edges(
        all_edges, symbols_set, project_dir)
    # JS cross-file member placeholders -> candidate IDs, with
    # wrong-kind members (instance via class, static via
    # instance) demoted to unresolved missing_symbol.
    all_edges, js_members_demoted = resolve_js_member_edges(
        all_edges, symbols_set, project_dir)

    # Batch inserts.  Upserts, never INSERT OR REPLACE: REPLACE
    # deletes the conflicting parent row first, which with FK
    # cascades would destroy dependent symbols/edges.
    cur.executemany(
        "INSERT INTO files (path, language, mtime, size, hash) "
        "VALUES (?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
        "language = excluded.language, mtime = excluded.mtime, "
        "size = excluded.size, hash = excluded.hash",
        all_files,
    )
    cur.executemany(
        "INSERT INTO symbols (id, name, kind, file, line_start, line_end) "
        "VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
        "name = excluded.name, kind = excluded.kind, "
        "file = excluded.file, line_start = excluded.line_start, "
        "line_end = excluded.line_end",
        all_symbols,
    )
    # Validate-then-split: only candidates whose endpoints both
    # exist become edges; everything else is stored unresolved
    # with a reason.  No dangling edge can be inserted.
    symbols_set = {r[0] for r in cur.execute("SELECT id FROM symbols")}
    files_set = {r[0] for r in cur.execute("SELECT path FROM files")}
    resolved_edges: dict = {}
    unresolved_rows: dict = {}
    for frm, to, kind, owner in all_edges:
        outcome, row = _split_candidate(
            frm, to, kind, owner, symbols_set, files_set)
        (resolved_edges if outcome == "edge"
         else unresolved_rows)[row] = row
    cur.executemany(
        "INSERT OR IGNORE INTO edges "
        "(from_id, to_id, kind, owner_file) VALUES (?,?,?,?)",
        sorted(resolved_edges.values()),
    )
    cur.executemany(
        "INSERT OR IGNORE INTO unresolved_edges "
        "(from_id, raw_target, kind, reason, owner_file) "
        "VALUES (?,?,?,?,?)",
        sorted(unresolved_rows.values()),
    )
    # Stored rows from unchanged owners: demote edges whose
    # endpoint vanished, promote unresolved rows whose target
    # appeared.  After this, every edge endpoint exists and the
    # deferred FK check at commit passes.
    edges_demoted, unresolved_promoted = _revalidate_stored_edges(cur)
    unresolved_total = cur.execute(
        "SELECT COUNT(*) FROM unresolved_edges").fetchone()[0]
    # Update FTS index
    cur.execute("DELETE FROM symbols_fts")
    cur.execute("INSERT INTO symbols_fts(rowid, name, file, kind) SELECT rowid, name, file, kind FROM symbols")
    indexed_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    failed_sorted = sorted(set(failed_reads))
    cur.executemany(
        "DELETE FROM meta WHERE key = ?",
        [(k,) for k in sorted(meta_deletes - set(meta_updates))],
    )
    cur.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        [("id_version", ID_VERSION),
         ("project_root", project_dir),
         ("indexed_at", indexed_at),
         ("config_fingerprint", config_fingerprint),
         # Completeness is persisted with the graph itself, so a
         # later queries (CLI or MCP) can tell "complete
         # graph, no callers" from "incomplete graph, no indexed
         # callers" instead of only the indexing caller knowing.
         ("index_complete", "0" if failed_sorted else "1"),
         ("index_failed", json.dumps(failed_sorted))]
        + sorted(meta_updates.items()),
    )
    conn.commit()
    conn.close()

    elapsed = time.time() - t0
    return {
        "indexed": len(all_files),
        "skipped": len(py_files) - len(all_files)
                   + len(skipped_outside_root),
        "skipped_outside_root": sorted(skipped_outside_root),
        "symbols": len(all_symbols),
        "edges": len(resolved_edges),
        "unresolved": unresolved_total,
        "edges_demoted": edges_demoted,
        "unresolved_promoted": unresolved_promoted,
        "reexports_followed": reexports_followed,
        "wildcard_edges_resolved": wildcard_edges_resolved,
        "go_edges_resolved": go_edges_resolved,
        "rust_edges_dropped": rust_edges_dropped,
        "js_members_demoted": js_members_demoted,
        "invalidated": len(invalidated),
        "failed": failed_sorted,
        "complete": not failed_sorted,
        "elapsed_s": round(elapsed, 2),
        "db": db_path,
        "project_root": project_dir,
        "indexed_at": indexed_at,
    }

def _atomic_force_rebuild(project_dir: str, db_path: str,
                          import_map: Optional[dict]) -> dict[str, Any]:
    """Force-rebuild into a temp DB beside the target, then replace.

    The previous graph stays intact and queryable until the new one
    is complete: any failure during the rebuild (extraction error,
    unreadable file, interruption) leaves the old DB untouched and
    removes the temp file.  An incomplete rebuild (some files
    unreadable) refuses to replace a prior index; with no prior
    index it is kept and reported via result["failed"].
    """
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=parent, prefix=".codegraph-rebuild-", suffix=".db")
    os.close(fd)
    had_prior = os.path.isfile(db_path)
    try:
        result = _index_project_in_place(
            project_dir, tmp_path, force=True, import_map=import_map)
        if had_prior and result.get("failed"):
            raise OSError(
                "force rebuild incomplete: could not read "
                + ", ".join(result["failed"])
                + "; previous index left untouched")
        os.replace(tmp_path, db_path)
    except BaseException:
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                os.unlink(tmp_path + suffix)
            except OSError:
                pass
        raise
    result["db"] = db_path
    return result


def index_project(project_dir: str, db_path: Optional[str] = None, force: bool = False, import_map: Optional[dict] = None) -> dict[str, Any]:
    """Index a project, incrementally by default.

    A force rebuild — explicit, or triggered by an incompatible
    existing DB (ID version / project root / config fingerprint) —
    is atomic: it builds a replacement DB beside the target and
    swaps it in only on success, so a failed rebuild preserves the
    prior graph.  Files that cannot be read keep their previously
    indexed rows and are reported in result["failed"] with
    result["complete"] False, never silently dropped.
    """
    resolved = str(Path(project_dir).expanduser().resolve())
    db = (default_db_path(resolved) if db_path is None
          else os.path.expanduser(db_path))
    # Destination ownership: an existing destination that is not
    # a litecodegraph database (a plain-text file, a foreign
    # SQLite file, a directory) is never overwritten — not by
    # --force's atomic replace and not incrementally.  A typo'd
    # --db must not destroy an unrelated file.  A nonexistent
    # destination is created; an existing index DB (including a
    # legacy one, or one bound to another project) may be rebuilt.
    if os.path.lexists(db) and not _is_litecodegraph_db(db):
        raise OSError(
            f"Refusing to overwrite {db}: it exists but is not a "
            "litecodegraph database. Move it aside or choose "
            "another --db path; the file was left untouched.")
    if force:
        return _atomic_force_rebuild(resolved, db, import_map)
    try:
        return _index_project_in_place(
            resolved, db, force=False, import_map=import_map)
    except _ForceRebuildNeeded:
        return _atomic_force_rebuild(resolved, db, import_map)


# ── Query helpers ──────────────────────────────────────────────────────────────

def _find_db_bound(db_path: Optional[str] = None,
                   cwd: Optional[str] = None) -> tuple:
    """(db_path, expected_root) for a query.

    expected_root is the independently established project root
    when the DB was auto-bound to the cwd or an ancestor, and
    None for an explicitly passed DB.  That distinction is the
    trust boundary for source reads (see _read_source): an
    auto-bound DB's stored root must match expected_root (and a
    default-named DB in the default location must match its
    filename binding), so a crafted DB in those flows cannot
    redirect reads to a root of its own choosing.  An explicitly
    passed DB is the caller's own choice, so its stored root is
    trusted as the project root, subject only to existence,
    containment, and the indexed-hash gate — and that hash is
    itself DB-controlled, so only pass --db for a DB you trust.
    """
    if db_path:
        explicit = os.path.expanduser(db_path)
        if not os.path.isfile(explicit):
            raise FileNotFoundError(
                f"Database does not exist: {explicit}. Run "
                "`codegraph index <project>` first (indexing creates "
                "the DB), or pass an existing DB with --db.")
        return explicit, None
    start = Path(cwd).resolve() if cwd else Path.cwd().resolve()
    for ancestor in [start, *start.parents]:
        candidate = default_db_path(str(ancestor))
        if os.path.isfile(candidate) and \
                _db_meta(candidate).get("project_root") == str(ancestor):
            return candidate, str(ancestor)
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
    return _find_db_bound(db_path, cwd)[0]


def _open(db_path: Optional[str] = None) -> sqlite3.Connection:
    return connect_readonly(_find_db(db_path))


def _fmt_caller(src_id: str) -> str:
    # IDs are file::Qualified.name (Python/JS) or file::Type::method
    # (Go/Rust): the file is everything before the first "::".
    file, sep, qualified = src_id.partition("::")
    if sep and qualified != MODULE_SENTINEL:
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


def _ambiguous(symbol: str, matches: list, as_json: bool = False,
               conn: Optional[sqlite3.Connection] = None) -> str:
    """Report every candidate for an ambiguous lookup; never pick one.

    With `conn`, the payload also carries index completeness
    (JSON fields / text warning) like every other query answer.
    """
    candidates = [{"id": r[0], "kind": r[2], "file": r[3], "line_start": r[4]}
                  for r in matches]
    if as_json:
        out = {
            "error": f"Ambiguous symbol '{symbol}': {len(matches)} matches. "
                     "Use a qualified name or full ID.",
            "candidates": candidates,
        }
        if conn is not None:
            out.update(_completeness_fields(conn))
        return json.dumps(out, indent=2)
    lines = []
    if conn is not None:
        warning = _completeness_warning(conn)
        if warning:
            lines.append(warning)
    lines.append(f"Ambiguous symbol '{symbol}': {len(matches)} matches. "
                 "Use a qualified name or full ID:")
    for c in candidates:
        lines.append(f"  - {c['id']} ({c['file']}:{c['line_start']})")
    return "\n".join(lines)


def _read_source(db_conn: sqlite3.Connection, sym_id: str, project_root: str = None,
                 stale_out: Optional[dict] = None,
                 expected_root: Optional[str] = None) -> str:
    """Read source lines for a symbol from the file.

    Trust boundary: both the stored file path and the stored
    `meta.project_root` are DB-controlled, so neither is trusted
    blindly.  The root must be a non-empty string naming an
    existing directory; when the caller independently established
    the binding (`expected_root`, from auto-binding to the cwd or
    an ancestor) the stored root must match it; and a DB file
    using the default `<name>-<root-hash>.db` naming in the
    default location must have a hash/name consistent with its
    stored root.  With neither binding — an explicitly passed
    --db at a custom path — the caller chose that DB file, so
    its stored root is trusted as the project root, subject to
    the existence, containment, and hash gates below; the hash
    is DB-controlled too, so a crafted explicit DB that sets
    root and hash consistently can direct `show` at source under
    that root.  Only then is the file read, and only when its
    fully resolved location
    (symlinks included) stays inside that root — `../` escapes,
    absolute paths outside the root, and in-project symlinks
    pointing outside are all refused, never followed.  Legacy
    DBs without a stored root fall back to the caller's
    `project_root` (the cwd), validated the same way.

    Freshness: source is returned only when the file's current
    content hash matches the hash stored at index time.  Every
    other outcome withholds the source and reports an explicit
    status in stale_out (when a dict is passed):
    stale_out["source_status"] is one of "fresh", "modified",
    "missing", "unreadable", "outside_project", or "unverified"
    (no stored hash / invalid root or line range), with
    stale_out["stale"] True for everything except "fresh" — a
    deleted or unverifiable source is never reported fresh.
    """
    def fail(status: str) -> str:
        if stale_out is not None:
            stale_out["stale"] = True
            stale_out["source_status"] = status
        return ""

    cur = db_conn.cursor()
    cur.execute("SELECT file, line_start, line_end FROM symbols WHERE id=?", (sym_id,))
    row = cur.fetchone()
    if not row:
        return fail("missing")
    file_path, ls, le = row
    try:
        root_row = cur.execute(
            "SELECT value FROM meta WHERE key = 'project_root'").fetchone()
    except sqlite3.Error:
        root_row = None
    stored_root = root_row[0] if root_row else None
    # A stored root that is present but invalid is a refusal, not
    # a reason to fall back to a caller-supplied root.  With no
    # stored root (legacy DB), the independently established
    # expected_root wins over the caller's guess.
    root = stored_root if stored_root is not None else (
        expected_root if expected_root is not None else project_root)
    if not isinstance(root, str) or not root \
            or not isinstance(file_path, str) or not file_path:
        return fail("unverified")
    try:
        ls, le = int(ls), int(le)
    except (TypeError, ValueError):
        return fail("unverified")
    if ls < 1 or le < ls:
        return fail("unverified")
    root_path = Path(root).expanduser()
    if not root_path.is_dir():
        return fail("unverified")
    root_resolved = root_path.resolve()
    if expected_root is not None and \
            root_resolved != Path(expected_root).expanduser().resolve():
        return fail("outside_project")
    if stored_root is not None:
        # A default-named DB file binds its root in its filename:
        # `<basename>-<sha256(root)[:10]>.db`.  A mismatch means
        # the stored root was not the root this DB was bound to.
        try:
            db_rows = cur.execute("PRAGMA database_list").fetchall()
        except sqlite3.Error:
            db_rows = []
        db_file = next((r[2] for r in db_rows if r[1] == "main"), "")
        m = re.search(r"-([0-9a-f]{10})\.db$", db_file or "")
        # Only default-location DBs carry that binding promise; a
        # custom --db filename that happens to match the pattern
        # is the caller's own choice, gated by the hash check.
        if m and Path(db_file).parent.resolve() == \
                Path(_codegraph_dir()).expanduser().resolve():
            digest = hashlib.sha256(
                str(root_resolved).encode("utf-8")).hexdigest()[:10]
            name = os.path.basename(db_file)[:-(len(m.group(0)))]
            if m.group(1) != digest or \
                    name != (root_resolved.name or "root"):
                return fail("outside_project")
    candidate = Path(file_path)
    if not candidate.is_absolute():
        candidate = root_resolved / candidate
    # resolve() collapses `..` and follows symlinks in every
    # existing component, so all three escape shapes land here.
    candidate = candidate.resolve()
    try:
        rel_candidate = candidate.relative_to(root_resolved)
    except ValueError:
        return fail("outside_project")
    if not candidate.exists():
        return fail("missing")
    try:
        with open(candidate, "r", errors="replace") as f:
            text = f.read()
    except FileNotFoundError:
        return fail("missing")
    except OSError:
        return fail("unreadable")
    # The stored hash is the proof this is the indexed content.
    # No hash row (crafted/legacy DB) means unverified: withhold
    # rather than return whatever the DB points at.  The lookup
    # accepts the stored path as-is, root-relative, or absolute,
    # and a match against any of those rows verifies — picking
    # one row by set-iteration order made the verdict depend on
    # hash randomisation when absolute and relative rows for the
    # same file disagreed.
    stored_hashes = []
    for key in dict.fromkeys(
            (file_path, str(rel_candidate), str(candidate))):
        try:
            hash_row = cur.execute(
                "SELECT hash FROM files WHERE path = ?",
                (key,)).fetchone()
        except sqlite3.Error:
            hash_row = None
        if hash_row and hash_row[0]:
            stored_hashes.append(hash_row[0])
    if not stored_hashes:
        return fail("unverified")
    current_hash = hashlib.md5(
        text.encode("utf-8", errors="replace")).hexdigest()
    if current_hash not in stored_hashes:
        return fail("modified")
    if stale_out is not None:
        stale_out["stale"] = False
        stale_out["source_status"] = "fresh"
    lines = text.splitlines(keepends=True)
    return "".join(lines[max(ls - 1, 0):le])


# ── Query functions ────────────────────────────────────────────────────────────

def query_search(conn: sqlite3.Connection, query: str, as_json: bool = False) -> str:
    # Completeness: the text rendering (CLI text and MCP) carries
    # a warning line for a partial/unknown index.  The JSON
    # rendering stays a bare list of symbol rows for compatibility
    # — it has nowhere additive to put the fields without
    # breaking list consumers — so the CLI prints the same
    # warning to stderr for `search --json` instead.
    warning = None if as_json else _completeness_warning(conn)
    cur = conn.cursor()
    # Qualified name / full ID search resolves exactly (all candidates
    # when a partial qualified name is ambiguous), like show/callers.
    if "." in query or "::" in query:
        matches = _resolve_symbol(conn, query)
        if matches:
            results = [(r[2], r[1], r[3], r[4], r[5], r[0]) for r in matches]
            if as_json:
                return json.dumps([{"kind":r[0],"name":r[1],"file":r[2],"line_start":r[3],"line_end":r[4],"id":r[5]} for r in results])
            lines = ([warning] if warning else []) + \
                [f"Symbols matching '{query}':"]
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
        text = f"No symbols matching '{query}'."
        return f"{warning}\n{text}" if warning else text
    lines = ([warning] if warning else []) + \
        [f"Symbols matching '{query}':"]
    for r in results:
        qualified = r[5].partition("::")[2] or r[1]
        lines.append(f"  {r[0]:8s}  {qualified:25s}  {r[2]}:{r[3]}")
    return "\n".join(lines)


def query_callers(conn: sqlite3.Connection, symbol: str, as_json: bool = False) -> str:
    cur = conn.cursor()
    matches = _resolve_symbol(conn, symbol)
    if not matches:
        if as_json:
            return json.dumps({"error": f"No symbol '{symbol}' found.",
                               **_completeness_fields(conn)})
        warning = _completeness_warning(conn)
        text = f"No symbol '{symbol}' found."
        return f"{warning}\n{text}" if warning else text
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
            SELECT DISTINCT e.from_id FROM edges e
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
        out.update(_completeness_fields(conn))
        return json.dumps(out, indent=2)
    warning = _completeness_warning(conn)
    if warning:
        text_lines.insert(0, warning)
    return "\n".join(text_lines).strip()


def query_blast(conn: sqlite3.Connection, target: str, hops: int = 2, as_json: bool = False) -> str:
    cur = conn.cursor()
    matches = _resolve_symbol(conn, target)
    if len(matches) > 1:
        return _ambiguous(target, matches, as_json, conn=conn)
    # No symbol match: treat the target as a file path (existing behavior).
    target_id = matches[0][0] if matches else f"{target}::{MODULE_SENTINEL}"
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
        out.update(_completeness_fields(conn))
        return json.dumps(out, indent=2)
    warning = _completeness_warning(conn)
    if warning:
        text_lines.insert(1, warning)
    return "\n".join(text_lines)


def query_show(conn: sqlite3.Connection, symbol: str, as_json: bool = False,
               expected_root: Optional[str] = None) -> str:
    cur = conn.cursor()
    matches = _resolve_symbol(conn, symbol)
    if not matches:
        if as_json:
            return json.dumps({"error": f"No symbol '{symbol}' found.",
                               **_completeness_fields(conn)})
        warning = _completeness_warning(conn)
        text = f"No symbol '{symbol}' found."
        return f"{warning}\n{text}" if warning else text
    if len(matches) > 1:
        return _ambiguous(symbol, matches, as_json, conn=conn)
    sym_id, name, kind, file, ls, le = matches[0]

    # Callers
    cur.execute("SELECT DISTINCT e.from_id FROM edges e WHERE e.to_id=? AND e.kind='calls'", (sym_id,))
    callers = [_fmt_caller(r[0]) for r in cur.fetchall()]

    # Callees
    cur.execute("SELECT DISTINCT e.to_id FROM edges e WHERE e.from_id=? AND e.kind='calls'", (sym_id,))
    callees = [_fmt_caller(r[0]) for r in cur.fetchall()]

    # Inheritance
    cur.execute("SELECT DISTINCT e.to_id FROM edges e WHERE e.from_id=? AND e.kind='extends'", (sym_id,))
    extends = [r[0].partition("::")[2] or r[0] for r in cur.fetchall()]

    # Source is read from the indexed project, not from wherever
    # the query runs — but the stored root is DB-controlled, so
    # _read_source validates it (exists, is a directory, matches
    # expected_root when the DB was auto-bound) instead of
    # trusting it blindly.  Legacy DBs without a stored root fall
    # back to the cwd only; the old home-directory probing guess
    # is gone.
    stale_out: dict = {}
    source = _read_source(conn, sym_id, os.getcwd(),
                          stale_out=stale_out,
                          expected_root=expected_root)
    stale = bool(stale_out.get("stale"))
    source_status = stale_out.get("source_status", "unverified")
    index_complete, index_failed = _index_completeness(conn)

    out = {
        "symbol": sym_id,
        "kind": kind,
        "file": file,
        "lines": [ls, le],
        "extends": extends,
        "callers": callers,
        "callees": callees,
        "source": source,
        "stale": stale,
        "source_status": source_status,
        "index_complete": index_complete,
        "index_failed": index_failed,
    }
    if as_json:
        return json.dumps(out, indent=2)
    qualified = sym_id.partition("::")[2] or name
    lines = [f"=== {qualified} ({file}:{ls}-{le}) ==="]
    if source_status == "modified":
        lines.append("Warning: source changed since indexing; "
                     "re-run `codegraph index` (source withheld).")
    elif source_status == "missing":
        lines.append("Warning: source file is missing since "
                     "indexing; re-run `codegraph index` "
                     "(source withheld).")
    elif source_status != "fresh":
        lines.append(f"Warning: source could not be verified "
                     f"({source_status}); re-run `codegraph index` "
                     "(source withheld).")
    if index_complete is False:
        lines.append("Warning: index is incomplete (could not "
                     "read " + ", ".join(index_failed) + "); "
                     "callers/callees may be missing.")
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
    # Unresolved references are stored separately from edges;
    # report their count/reasons additively.  A legacy DB without
    # the table reports None (unknown), never zero.
    try:
        unresolved_reasons = dict(cur.execute(
            "SELECT reason, COUNT(*) FROM unresolved_edges "
            "GROUP BY reason").fetchall())
        n_unresolved = sum(unresolved_reasons.values())
    except sqlite3.Error:
        unresolved_reasons = None
        n_unresolved = None
    # Freshness/binding signal: which project this DB answers for and
    # when it was last indexed (None for legacy unbound DBs).
    try:
        meta = dict(cur.execute(
            "SELECT key, value FROM meta WHERE key IN ('project_root', 'indexed_at')"
        ).fetchall())
    except sqlite3.Error:
        meta = {}  # pre-meta legacy DB: unknown, not an error
    # Persisted completeness: complete is True/False, or None for
    # DBs indexed before it was recorded (unknown, never assumed).
    complete, failed = _index_completeness(conn)
    out = {"files": n_files, "symbols": n_syms, "edges": n_edges,
           "edge_kinds": edge_kinds,
           "unresolved": n_unresolved,
           "unresolved_reasons": unresolved_reasons,
           "project_root": meta.get("project_root"),
           "indexed_at": meta.get("indexed_at"),
           "complete": complete,
           "failed": failed}
    if as_json:
        return json.dumps(out, indent=2)
    text = (f"Files: {n_files}  Symbols: {n_syms}  Edges: {n_edges}  "
            f"Unresolved: "
            f"{n_unresolved if n_unresolved is not None else 'unknown'}  "
            f"Kinds: {edge_kinds}\n"
            f"Project: {out['project_root'] or '(unbound legacy DB)'}  "
            f"Indexed at: {out['indexed_at'] or 'unknown'}")
    if complete is False:
        text += ("\nIndex incomplete: could not read "
                 + ", ".join(failed)
                 + " at last index; re-run `codegraph index`.")
    elif complete is None:
        text += ("\nIndex completeness: unknown (DB predates "
                 "completeness tracking; re-run `codegraph index` "
                 "to record it).")
    return text

# ── CLI ────────────────────────────────────────────────────────────────────────

def export_graph(db_path: Optional[str] = None, fmt: str = "json") -> str:
    """Export the symbol/edge graph to JSON or GraphML. Returns the output.

    JSON:  {"files": [...], "symbols": [...], "edges": [...],
            "unresolved_edges": [...]} — edges carry owner_file;
            unresolved references are exported separately, never
            as edges.  GraphML contains resolved edges only.
    """
    db_file = _find_db(db_path)
    conn = connect_readonly(db_file)
    cur = conn.cursor()

    # Legacy DBs may lack files.hash/language/size columns; export
    # what exists instead of migrating the DB on a read path.
    file_cols = {r[1] for r in cur.execute("PRAGMA table_info(files)")}
    hash_expr = "hash" if "hash" in file_cols else "NULL"
    lang_expr = "language" if "language" in file_cols else "NULL"
    size_expr = "size" if "size" in file_cols else "NULL"
    files = [{"path": r[0], "language": r[1], "size": r[2], "hash": r[3]}
             for r in cur.execute(
                 f"SELECT path, {lang_expr}, {size_expr}, {hash_expr} "
                 "FROM files")]
    symbols = [{"id": r[0], "name": r[1], "kind": r[2], "file": r[3],
                "line_start": r[4], "line_end": r[5]}
               for r in cur.execute(
                   "SELECT id, name, kind, file, line_start, line_end FROM symbols")]
    edge_cols = {r[1] for r in cur.execute("PRAGMA table_info(edges)")}
    owner_expr = "owner_file" if "owner_file" in edge_cols else "NULL"
    edges = [{"from": r[0], "to": r[1], "kind": r[2],
              "owner_file": r[3]}
             for r in cur.execute(
                 f"SELECT from_id, to_id, kind, {owner_expr} FROM edges")]
    try:
        unresolved = [
            {"from": r[0], "raw_target": r[1], "kind": r[2],
             "reason": r[3], "owner_file": r[4]}
            for r in cur.execute(
                "SELECT from_id, raw_target, kind, reason, owner_file "
                "FROM unresolved_edges")]
    except sqlite3.Error:
        unresolved = []  # legacy DB: no unresolved table
    conn.close()

    if fmt == "json":
        return json.dumps({"files": files, "symbols": symbols,
                           "edges": edges,
                           "unresolved_edges": unresolved}, indent=2)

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
    incremental index when contents change.  Snapshots hash file
    contents (plus mtime_ns/size), so watch has the same freshness
    guarantee as `index`: a same-size edit with a preserved mtime is
    still detected.  Root `go.mod` / `.litecodegraph.json` are
    watched too, since they steer resolution.  Returns the number
    of reindexes.
    """
    import time as _time
    project_dir = os.path.abspath(project_dir)
    db_path = default_db_path(project_dir) if db_path is None else os.path.expanduser(db_path)

    supported = {".py", ".js", ".ts", ".tsx", ".go", ".rs"}
    config_files = {"go.mod", ".litecodegraph.json"}

    root_resolved = Path(project_dir).resolve()

    def snapshot() -> dict:
        snap = {}
        for root, dirs, files in os.walk(project_dir):
            # Same symlink policy as indexing: directory symlinks
            # are never followed, and files resolving outside the
            # project root are neither hashed nor read.
            dirs[:] = [d for d in dirs if not d.startswith(".")
                      and d not in ("__pycache__", "node_modules", "venv", ".venv")
                      and not os.path.islink(os.path.join(root, d))]
            for f in files:
                full = os.path.join(root, f)
                rel = os.path.relpath(full, project_dir)
                if Path(f).suffix.lower() not in supported \
                        and rel not in config_files:
                    continue
                if not _within_root(root_resolved, Path(full)):
                    continue
                try:
                    st = os.stat(full)
                    with open(full, "rb") as fh:
                        digest = hashlib.md5(fh.read()).hexdigest()
                except OSError:
                    # Vanished/unreadable mid-walk: omit it, so a
                    # previously present file registers as changed
                    # and the reindex reports it via result["failed"].
                    continue
                snap[rel] = (st.st_mtime_ns, st.st_size, digest)
        return snap

    # Baseline BEFORE the initial index, then re-check: a change
    # landing during that index is detected and reindexed, not
    # silently absorbed into the baseline.
    baseline = snapshot()
    index_project(project_dir, db_path, force=False)
    current = snapshot()
    if current != baseline:
        index_project(project_dir, db_path, force=False)
        baseline = current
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
                    if result.get("failed"):
                        print("warning: could not read "
                              + ", ".join(result["failed"])
                              + " (previous index rows kept)")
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
    bc, ac = connect_readonly(before_path), connect_readonly(after_path)

    def symbol_ids(conn):
        return {r[0] for r in conn.execute("SELECT id FROM symbols")}

    def edges_set(conn):
        return {(r[0], r[1], r[2]) for r in
                conn.execute("SELECT from_id, to_id, kind FROM edges")}

    def unresolved_set(conn):
        try:
            return {(r[0], r[1], r[2], r[3]) for r in conn.execute(
                "SELECT from_id, raw_target, kind, reason "
                "FROM unresolved_edges")}
        except sqlite3.Error:
            return set()  # legacy DB: no unresolved table

    b_syms, a_syms = symbol_ids(bc), symbol_ids(ac)
    b_edges, a_edges = edges_set(bc), edges_set(ac)
    b_unres, a_unres = unresolved_set(bc), unresolved_set(ac)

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
        "unresolved_edges": {
            "added": len(a_unres - b_unres),
            "removed": len(b_unres - a_unres),
            "unchanged": len(b_unres & a_unres),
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
    u = result["unresolved_edges"]
    lines.append(f"Unresolved: +{u['added']} / -{u['removed']} / {u['unchanged']} unchanged")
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
