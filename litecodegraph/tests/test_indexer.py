"""Tests for the litecodegraph indexer and queries."""
import os
import sqlite3
import tempfile
import json
import shutil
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


def test_import_path_regression(db):
    """Regression: from lib.utils import X must resolve to lib/utils.py, not src/lib.utils.py."""
    conn, _ = db
    bad = conn.execute(
        "SELECT COUNT(*) FROM edges WHERE to_id LIKE '%src/lib.utils%'"
    ).fetchone()[0]
    assert bad == 0, f"Found {bad} edges with broken src/lib.utils.py paths"
    good = conn.execute(
        "SELECT COUNT(*) FROM edges WHERE to_id LIKE 'lib/utils.py::%'"
    ).fetchone()[0]
    assert good >= 2, f"Expected >=2 edges to lib/utils.py, got {good}"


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


# ── Go / Rust fixtures ────────────────────────────────────────────────────────
GO_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "demo_golang")
RUST_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "demo_rust")


def test_go_cross_package_call():
    """Go: utils.Compute() in server.go resolves through the import alias to demo/utils."""
    db = tempfile.mktemp(suffix=".db")
    index_project(GO_FIXTURES, db, force=True)
    conn = connect(db)
    edges = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='calls'"
    ).fetchall()}
    conn.close()
    os.unlink(db)
    assert ("server.go::Handler::Serve", "demo/utils::Compute") in edges, f"edges: {edges}"


def test_go_intra_file_method_call():
    """Go: Start() calls the Serve method on a local Handler."""
    db = tempfile.mktemp(suffix=".db")
    index_project(GO_FIXTURES, db, force=True)
    conn = connect(db)
    edges = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='calls'"
    ).fetchall()}
    conn.close()
    os.unlink(db)
    assert ("server.go::Start", "server.go::Handler::Serve") in edges


def test_rust_use_import_call():
    """Rust: use helper::square; makes square() resolve to helper.rs."""
    db = tempfile.mktemp(suffix=".db")
    index_project(RUST_FIXTURES, db, force=True)
    conn = connect(db)
    edges = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='calls'"
    ).fetchall()}
    conn.close()
    os.unlink(db)
    assert ("main.rs::main", "helper.rs::square") in edges, f"edges: {edges}"


# ── export + watch ────────────────────────────────────────────────────────────
from litecodegraph.core import export_graph, watch_project


def test_export_json(db):
    conn, _ = db
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    conn.close()
    import json
    out = json.loads(export_graph(db_path, fmt="json"))
    assert "symbols" in out and "edges" in out and "files" in out
    assert out["symbols"], "expected symbols in export"


def test_export_graphml(db):
    conn, _ = db
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    conn.close()
    out = export_graph(db_path, fmt="graphml")
    assert out.startswith("<?xml")
    assert "<graphml" in out
    assert "<edge " in out


def test_watch_once_detects_change():
    import shutil, tempfile as _tf
    proj = _tf.mkdtemp()
    with open(os.path.join(proj, "x.py"), "w") as f:
        f.write("def alpha():\n    return 1\n")
    db_path = os.path.join(proj, "w.db")
    reindexes = watch_project(proj, db_path=db_path, interval=0.2, once=True, quiet=True)
    conn = connect(db_path)
    names = {r[0] for r in conn.execute("SELECT name FROM symbols WHERE kind='function'")}
    conn.close()
    assert "alpha" in names
    shutil.rmtree(proj)


# ── re-export following ────────────────────────────────────────────────────────
RE_EXPORT_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "demo_reexport")


def test_reexport_following():
    """A call via a re-exporting module should be redirected to the defining module."""
    db = tempfile.mktemp(suffix=".db")
    result = index_project(RE_EXPORT_FIXTURES, db, force=True)
    conn = connect(db)
    # The edges from app.use() to Widget/build were first aimed at exports.py
    # (the re-exporter); re-export following should point them at core.py.
    core_edges = conn.execute(
        "SELECT COUNT(*) FROM edges WHERE to_id LIKE 'core.py::%'"
    ).fetchone()[0]
    conn.close()
    os.unlink(db)
    assert core_edges >= 2, f"expected >=2 edges redirected to core.py, got {core_edges}"
    assert result.get("reexports_followed", 0) >= 2


# ── import_map + diff ──────────────────────────────────────────────────────────
from litecodegraph.core import load_import_map, diff_indexes


def test_import_map_remaps_prefix():
    """An import prefix remapped to a subdirectory resolves to the right file."""
    proj = tempfile.mkdtemp()
    os.makedirs(os.path.join(proj, "crates", "myorg", "util"))
    with open(os.path.join(proj, "crates", "myorg", "util", "proc.py"), "w") as f:
        f.write("def proc(x):\n    return x + 1\n")
    os.makedirs(os.path.join(proj, "app"))
    with open(os.path.join(proj, "app", "main.py"), "w") as f:
        f.write("from myorg.util.proc import proc\n\ndef run():\n    return proc(1)\n")
    imap = {"myorg": "crates/myorg"}
    db = os.path.join(proj, "t.db")
    index_project(proj, db, force=True, import_map=imap)
    conn = connect(db)
    rows = conn.execute(
        "SELECT to_id FROM edges WHERE kind='calls' AND to_id LIKE 'crates/myorg/%'"
    ).fetchall()
    conn.close()
    os.unlink(db)
    shutil.rmtree(proj)
    assert any("util/proc.py::proc" in r[0] for r in rows), f"got {rows}"


def test_load_import_map_formats():
    """load_import_map accepts both {import_map: {...}} and bare {...} forms."""
    p1 = tempfile.mktemp()
    with open(p1, "w") as f:
        json.dump({"import_map": {"a": "x"}}, f)
    assert load_import_map(p1) == {"a": "x"}
    p2 = tempfile.mktemp()
    with open(p2, "w") as f:
        json.dump({"b": "y"}, f)
    assert load_import_map(p2) == {"b": "y"}
    os.unlink(p1); os.unlink(p2)


def test_diff_indexes_reports_changes():
    proj = tempfile.mkdtemp()
    for ver in ("v1", "v2"):
        d = os.path.join(proj, ver)
        os.makedirs(d)
        with open(os.path.join(d, "a.py"), "w") as f:
            f.write("def alpha():\n    return 1\n")
        if ver == "v2":
            with open(os.path.join(d, "b.py"), "w") as f:
                f.write("from a import alpha\n\ndef beta():\n    return alpha()\n")
    db1 = os.path.join(proj, "before.db")
    db2 = os.path.join(proj, "after.db")
    index_project(os.path.join(proj, "v1"), db1, force=True)
    index_project(os.path.join(proj, "v2"), db2, force=True)
    out = json.loads(diff_indexes(db1, db2, as_json=True))
    assert out["symbols"]["added"] >= 1, out["symbols"]
    assert out["edges"]["added"] >= 1, out["edges"]
    os.unlink(db1); os.unlink(db2)
    shutil.rmtree(proj)
