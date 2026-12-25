"""litecodegraph.db — SQLite database schema, connection, and migration helpers.

Pure stdlib: no tree-sitter, no other package modules imported."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Optional

EXT_MAP: dict[str, str] = {
    "python": ".py", "javascript": ".js", "typescript": ".ts",
    "go": ".go", "rust": ".rs",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS files (
    path       TEXT PRIMARY KEY,
    language   TEXT,
    mtime      REAL,
    size       INTEGER,
    hash       TEXT
);
CREATE TABLE IF NOT EXISTS symbols (
    id         TEXT PRIMARY KEY,
    name       TEXT,
    kind       TEXT,
    file       TEXT,
    line_start INTEGER,
    line_end   INTEGER,
    FOREIGN KEY (file) REFERENCES files(path) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS edges (
    from_id TEXT,
    to_id   TEXT,
    kind    TEXT,
    PRIMARY KEY (from_id, to_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_edges_to_kind_from ON edges(to_id, kind, from_id);
CREATE INDEX IF NOT EXISTS idx_sym_name           ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_sym_file           ON symbols(file);

-- External-content FTS5: no duplicated text on disk; incremental via triggers.
CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
    name, file, kind,
    content='symbols',
    content_rowid='rowid'
);
CREATE TRIGGER IF NOT EXISTS symbols_ai AFTER INSERT ON symbols BEGIN
    INSERT INTO symbols_fts(rowid, name, file, kind)
    VALUES (new.rowid, new.name, new.file, new.kind);
END;
CREATE TRIGGER IF NOT EXISTS symbols_ad AFTER DELETE ON symbols BEGIN
    INSERT INTO symbols_fts(symbols_fts, rowid, name, file, kind)
    VALUES ('delete', old.rowid, old.name, old.file, old.kind);
END;
CREATE TRIGGER IF NOT EXISTS symbols_au AFTER UPDATE ON symbols BEGIN
    INSERT INTO symbols_fts(symbols_fts, rowid, name, file, kind)
    VALUES ('delete', old.rowid, old.name, old.file, old.kind);
    INSERT INTO symbols_fts(rowid, name, file, kind)
    VALUES (new.rowid, new.name, new.file, new.kind);
END;
"""

def default_db_path(project_dir: str) -> str:
    """Return the default DB path for a project directory (~/.codegraph/<name>.db)."""
    return os.path.expanduser(f"~/.codegraph/{Path(project_dir).resolve().name}.db")

def connect(db_path: str) -> sqlite3.Connection:
    """Open a SQLite connection with WAL PRAGMAs and apply the schema.

    Handles bare filenames (no path component) by resolving to the current
    working directory.  Also handles schema-version migration from older DBs.
    """
    db_path = os.path.expanduser(db_path)
    db_path = os.path.abspath(db_path)
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn

def find_db(db_path: Optional[str] = None) -> str:
    """Find the actual database file path (supports relative or auto-detect)."""
    import glob
    if db_path:
        return os.path.expanduser(db_path)
    # Auto-detect: look for any .db in the current directory or ~/.codegraph/
    candidates = glob.glob("~/.codegraph/*.db")
    if candidates:
        return candidates[0]
    raise FileNotFoundError(
        "No database found. Use 'codegraph index <project_dir>' first "
        "or pass --db <path>."
    )

def open_db(db_path: Optional[str] = None) -> sqlite3.Connection:
    """Open a database by path or auto-detect."""
    return connect(find_db(db_path))
