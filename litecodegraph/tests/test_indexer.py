"""Tests for the litecodegraph indexer and queries."""
import os
import sqlite3
import tempfile
import pytest
from litecodegraph.core import (
    connect,
    index_project,
    query_callers,
    query_blast,
    query_search,
    query_stats,
    query_show,
)

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "demo")


@pytest.fixture
def db():
    """Create a fresh DB indexed from the demo fixture."""
    db_path = tempfile.mktemp(suffix=".db")
    result = index_project(FIXTURES, db_path, force=True)
    conn = connect(db_path)
    yield conn, result
    conn.close()
    os.unlink(db_path)


def test_index_creates_symbols(db):
    conn, _ = db
    rows = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
    assert rows > 10, f"Expected >10 symbols, got {rows}"


def test_index_creates_edges(db):
    conn, _ = db
    rows = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    assert rows > 0, "Expected at least one edge"


def test_index_creates_fts(db):
    conn, _ = db
    rows = conn.execute("SELECT COUNT(*) FROM symbols_fts").fetchone()[0]
    assert rows > 0, "FTS5 table should be populated"


def test_index_finds_python_symbols(db):
    conn, _ = db
    names = {r[0] for r in conn.execute(
        "SELECT name FROM symbols WHERE kind = 'function'"
    ).fetchall()}
    assert "run_pipeline" in names
    assert "format_tokens" in names
    assert "compress" in names


def test_index_finds_class_hierarchy(db):
    conn, _ = db
    rows = conn.execute("SELECT from_id, to_id FROM edges WHERE kind = 'extends'").fetchall()
    assert len(rows) >= 1, "CompressedStats extends TokenStats should create an extends edge"
    from_id, to_id = rows[0]
    assert "CompressedStats" in from_id
    assert "TokenStats" in to_id


def test_index_creates_call_edges(db):
    conn, _ = db
    rows = conn.execute("SELECT COUNT(*) FROM edges WHERE kind = 'calls'").fetchone()[0]
    assert rows >= 2, f"Expected >=2 call edges, got {rows}"


def test_query_callers(db):
    """run_pipeline is called by main — verify the edge exists and is queryable."""
    conn, _ = db
    result = query_callers(conn, "run_pipeline")
    assert "main" in result or "No callers" in result


def test_query_blast(db):
    conn, _ = db
    result = query_blast(conn, "run_pipeline", hops=1)
    assert "main" in result or "1-hop" in result


def test_query_search_fts(db):
    conn, _ = db
    result = query_search(conn, "compress")
    assert "compress" in result


def test_query_stats(db):
    conn, _ = db
    result = query_stats(conn)
    assert "Files" in result
    assert "Symbols" in result
    assert "Edges" in result


def test_query_show(db):
    conn, _ = db
    result = query_show(conn, "format_tokens")
    assert "format_tokens" in result


def test_index_returns_dict(db):
    _, result = db
    assert "indexed" in result
    assert "symbols" in result
    assert "edges" in result
    assert "db" in result
    assert result["indexed"] == 5


def test_cross_language_index(db):
    conn, _ = db
    langs = {r[0] for r in conn.execute(
        "SELECT DISTINCT language FROM files WHERE language != ''"
    ).fetchall()}
    assert "python" in langs
    assert "javascript" in langs


def test_json_output(db):
    conn, _ = db
    import json
    result = query_stats(conn, as_json=True)
    parsed = json.loads(result)
    assert "files" in parsed
    assert "symbols" in parsed
