"""Tests for the litecodegraph indexer and queries."""
import os
import sqlite3
import tempfile
import json
import shutil
import sys
import pytest
import litecodegraph.core as core
from litecodegraph.core import (
    ID_VERSION,
    connect,
    connect_readonly,
    index_project,
    query_callers,
    query_blast,
    query_search,
    query_stats,
    query_show,
    query_explore,
)

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "demo")


def _show_source(env):
    """Source-window text of a show envelope ("" when withheld)."""
    source = (env.get("root") or {}).get("source")
    if not source:
        return ""
    return "\n".join(line["text"] for line in source["lines"])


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
    """run_pipeline is called by main — exact identity, parsed JSON.
    (The old assertion accepted "No callers" as a pass.)"""
    conn, _ = db
    result = json.loads(query_callers(conn, "run_pipeline", as_json=True))
    assert result["callers"] == [{
        "id": "src/main.py::run_pipeline",
        "file": "src/main.py",
        "line_start": 4,
        "callers": ["src/main.py::main"],
        "total": 1,
        "truncated": False,
    }], result
    assert result["total"] == 1 and result["truncated"] is False


def test_query_blast(db):
    conn, _ = db
    result = json.loads(query_blast(conn, "run_pipeline", hops=1,
                                     as_json=True))
    assert result["target"] == "src/main.py::run_pipeline", result
    assert result["hops"] == {"1": ["src/main.py::main"]}, result


@pytest.mark.parametrize("hops", [0, -1])
def test_blast_rejects_nonpositive_hops(db, monkeypatch, capsys, hops):
    from litecodegraph import cli, mcp

    conn, indexed = db
    with pytest.raises(ValueError, match="hops must be .*at least 1"):
        query_blast(conn, "run_pipeline", hops=hops)

    message, is_error = mcp._handle_tool("codegraph_blast", {
        "db": indexed["db"], "target": "run_pipeline", "hops": hops,
    })
    assert is_error and "at least 1" in message

    for flags in ([], ["--json"]):
        monkeypatch.setattr(sys, "argv", [
            "codegraph", "blast", "run_pipeline", "--db", indexed["db"],
            "--hops", str(hops), *flags,
        ])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 1
        output = capsys.readouterr()
        assert output.out == ""
        assert "at least 1" in output.err


@pytest.mark.parametrize("hops", [1, 2])
def test_blast_cli_accepts_positive_hops(db, monkeypatch, capsys, hops):
    from litecodegraph import cli

    _, indexed = db
    monkeypatch.setattr(sys, "argv", [
        "codegraph", "blast", "run_pipeline", "--db", indexed["db"],
        "--hops", str(hops), "--json",
    ])
    cli.main()
    result = json.loads(capsys.readouterr().out)["hops"]
    assert list(result) == [str(hop) for hop in range(1, hops + 1)]
    assert result["1"] == ["src/main.py::main"]


def test_blast_accepts_max_hops_10(db, monkeypatch, capsys):
    from litecodegraph import cli, mcp

    conn, indexed = db
    result = json.loads(query_blast(conn, "run_pipeline", hops=10,
                                     as_json=True))
    assert result["hops"]["1"] == ["src/main.py::main"]

    message, is_error = mcp._handle_tool("codegraph_blast", {
        "db": indexed["db"], "target": "run_pipeline", "hops": 10,
    })
    assert not is_error
    assert "1-hop (1):" in message

    monkeypatch.setattr(sys, "argv", [
        "codegraph", "blast", "run_pipeline", "--db", indexed["db"],
        "--hops", "10", "--json",
    ])
    cli.main()
    cli_result = json.loads(capsys.readouterr().out)
    assert cli_result["hops"]["1"] == ["src/main.py::main"]


def test_blast_rejects_hops_above_max(db, monkeypatch, capsys):
    from litecodegraph import cli, mcp

    conn, indexed = db
    with pytest.raises(ValueError, match="hops must be at most 10"):
        query_blast(conn, "run_pipeline", hops=11)

    message, is_error = mcp._handle_tool("codegraph_blast", {
        "db": indexed["db"], "target": "run_pipeline", "hops": 11,
    })
    assert is_error and "hops must be at most 10" in message

    for flags in ([], ["--json"]):
        monkeypatch.setattr(sys, "argv", [
            "codegraph", "blast", "run_pipeline", "--db", indexed["db"],
            "--hops", "11", *flags,
        ])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 1
        output = capsys.readouterr()
        assert output.out == ""
        assert "hops must be at most 10" in output.err


def test_mcp_blast_schema_hops_maximum():
    from litecodegraph import mcp

    tool = next(t for t in mcp.TOOLS if t["name"] == "codegraph_blast")
    hops_schema = tool["inputSchema"]["properties"]["hops"]
    assert hops_schema["minimum"] == 1
    assert hops_schema["maximum"] == 10


def test_query_search_fts(db):
    conn, _ = db
    result = json.loads(query_search(conn, "compress", as_json=True))
    assert any(row["id"] == "lib/utils.py::compress"
               and row["name"] == "compress"
               for row in result["results"]), result


def test_query_stats(db):
    conn, _ = db
    result = json.loads(query_stats(conn, as_json=True))
    assert result["files"] == 5, result
    assert result["symbols"] > 10, result
    assert result["edges"] >= 2, result
    assert result["project_root"], result


def test_query_show(db):
    conn, _ = db
    result = json.loads(query_show(conn, "format_tokens", as_json=True))
    assert result["symbol"] == "lib/utils.py::format_tokens", result
    assert "def format_tokens" in _show_source(result), result
    assert "src/main.py::run_pipeline" in [
        c["id"] for c in result["callers"]], result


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
    """Go: utils.Compute() resolves via the package index to the real
    symbol in utils/utils.go (valid layout: go.mod module demo,
    package utils in its own directory) — never a phantom
    demo/utils::Compute ID, and fmt.Println gets no edge."""
    db = tempfile.mktemp(suffix=".db")
    index_project(GO_FIXTURES, db, force=True)
    conn = connect(db)
    edges = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='calls'"
    ).fetchall()}
    conn.close()
    os.unlink(db)
    assert ("server.go::Handler::Serve", "utils/utils.go::Compute") in edges, f"edges: {edges}"
    assert not any(t.startswith("demo/utils::") or t.startswith("fmt::")
                   for _, t in edges), f"phantom edge in: {edges}"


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
    """Rust: mod helper; + use helper::square; (valid two-file module,
    pub fn in helper.rs) makes square() resolve to helper.rs."""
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
    """GraphML must parse as XML, with one node per symbol and one
    edge per stored edge whose endpoints both exist."""
    import xml.etree.ElementTree as ET
    conn, _ = db
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    symbol_ids = {r[0] for r in conn.execute("SELECT id FROM symbols")}
    stored_edges = conn.execute(
        "SELECT from_id, to_id FROM edges").fetchall()
    conn.close()
    out = export_graph(db_path, fmt="graphml")
    root = ET.fromstring(out)
    ns = {"g": "http://graphml.graphdrawing.org/xmlns"}
    nodes = root.findall(".//g:node", ns)
    edges = root.findall(".//g:edge", ns)
    assert len(nodes) == len(symbol_ids), (len(nodes), len(symbol_ids))
    node_ids = {n.get("id") for n in nodes}
    assert len(node_ids) == len(nodes), "duplicate node ids"
    for node in nodes:
        keys = {d.get("key") for d in node}
        assert {"kind", "file"} <= keys, keys
    expected_edges = [(f, t) for f, t in stored_edges
                      if f in symbol_ids and t in symbol_ids]
    assert len(edges) == len(expected_edges), (
        len(edges), len(expected_edges))
    for edge in edges:
        assert edge.get("source") in node_ids, edge.attrib
        assert edge.get("target") in node_ids, edge.attrib


@pytest.mark.parametrize("interval", ["0", "-1", "nan", "inf"])
def test_watch_rejects_invalid_intervals(tmp_path, monkeypatch, capsys, interval):
    from litecodegraph import cli

    db_path = tmp_path / "watch.db"
    monkeypatch.setattr(sys, "argv", [
        "codegraph", "watch", str(tmp_path), "--db", str(db_path),
        "--interval", interval, "--once",
    ])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    output = capsys.readouterr()
    assert "interval must be" in output.err
    assert "Traceback" not in output.err
    assert not db_path.exists()
    with pytest.raises(ValueError, match="interval must be"):
        watch_project(str(tmp_path), db_path=str(db_path),
                      interval=float(interval), once=True)


def test_watch_cli_accepts_positive_interval(tmp_path, monkeypatch):
    from litecodegraph import cli

    db_path = tmp_path / "watch.db"
    (tmp_path / "example.py").write_text("def example(): pass\n")
    monkeypatch.setattr(sys, "argv", [
        "codegraph", "watch", str(tmp_path), "--db", str(db_path),
        "--interval", "0.2", "--once", "--quiet",
    ])
    cli.main()
    assert db_path.is_file()


def test_watch_once_detects_change(tmp_path, monkeypatch):
    """Watch must react to a change made during the poll interval:
    exactly one reindex, old symbol gone, new symbol present.
    (The old test never changed a file, so the initial index alone
    satisfied it.)"""
    import time as _time
    proj = tmp_path / "proj"
    proj.mkdir()
    target = proj / "x.py"
    target.write_text("def alpha():\n    return 1\n")
    db_path = str(tmp_path / "w.db")

    interval = 0.2

    def edit_during_poll(seconds):
        if seconds == interval:
            target.write_text("def beta():\n    return 2\n")
            later = _time.time() + 10
            os.utime(target, (later, later))

    monkeypatch.setattr(_time, "sleep", edit_during_poll)
    reindexes = watch_project(str(proj), db_path=db_path, interval=interval,
                              once=True, quiet=True)
    assert reindexes == 1
    conn = connect(db_path)
    names = {r[0] for r in conn.execute(
        "SELECT name FROM symbols WHERE kind='function'")}
    conn.close()
    assert names == {"beta"}, names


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


# ── incremental indexing correctness ───────────────────────────────────────────

def _write(proj, name, text):
    with open(os.path.join(proj, name), "w") as f:
        f.write(text)


def test_incremental_purge_does_not_match_like_wildcards():
    """Touching a_b.py must not purge aXb.py's edges ('_' is a LIKE wildcard)."""
    proj = tempfile.mkdtemp()
    _write(proj, "a_b.py", "def one():\n    return 1\n\ndef caller_one():\n    return one()\n")
    _write(proj, "aXb.py", "def two():\n    return 2\n\ndef caller_two():\n    return two()\n")
    db = os.path.join(proj, "t.db")
    index_project(proj, db, force=True)
    # Change only a_b.py, then reindex incrementally.
    _write(proj, "a_b.py", "def one():\n    return 10\n\ndef caller_one():\n    return one()\n")
    index_project(proj, db)
    conn = connect(db)
    edges = {(r[0], r[1]) for r in conn.execute("SELECT from_id, to_id FROM edges")}
    conn.close()
    shutil.rmtree(proj)
    assert ("aXb.py::caller_two", "aXb.py::two") in edges, f"edges: {edges}"
    assert ("a_b.py::caller_one", "a_b.py::one") in edges, f"edges: {edges}"


def test_deleted_file_purges_outgoing_and_heals_on_recreate():
    """Deleting a file removes its symbols/outgoing edges; incoming edges are
    source-faithful (callers still import it) and heal if it is recreated,
    so incremental indexing converges with a force index."""
    proj = tempfile.mkdtemp()
    _write(proj, "lib.py", "def helper():\n    return 1\n\ndef uses():\n    return helper()\n")
    _write(proj, "app.py", "from lib import helper\n\ndef run():\n    return helper()\n")
    db = os.path.join(proj, "t.db")
    index_project(proj, db, force=True)
    os.unlink(os.path.join(proj, "lib.py"))
    index_project(proj, db)
    conn = connect(db)
    outgoing = conn.execute(
        "SELECT COUNT(*) FROM edges WHERE from_id LIKE 'lib.py::%'"
    ).fetchone()[0]
    symbols_left = conn.execute(
        "SELECT COUNT(*) FROM symbols WHERE file = 'lib.py'"
    ).fetchone()[0]
    conn.close()
    assert outgoing == 0 and symbols_left == 0
    # Recreate identically: the incoming edge must be present again without
    # touching app.py or force-indexing.
    _write(proj, "lib.py", "def helper():\n    return 1\n\ndef uses():\n    return helper()\n")
    index_project(proj, db)
    conn = connect(db)
    edges = {(r[0], r[1]) for r in conn.execute("SELECT from_id, to_id FROM edges")}
    conn.close()
    shutil.rmtree(proj)
    assert ("app.py::run", "lib.py::helper") in edges, f"edges: {edges}"


def test_same_mtime_edit_is_reindexed():
    """Content change with mtime restored (git checkout / touch -r) must reindex."""
    proj = tempfile.mkdtemp()
    path = os.path.join(proj, "mod.py")
    _write(proj, "mod.py", "def before():\n    return 1\n")
    db = os.path.join(proj, "t.db")
    index_project(proj, db, force=True)
    st = os.stat(path)
    _write(proj, "mod.py", "def after():\n    return 2\n")
    os.utime(path, (st.st_atime, st.st_mtime))
    index_project(proj, db)
    conn = connect(db)
    names = {r[0] for r in conn.execute("SELECT name FROM symbols WHERE kind='function'")}
    conn.close()
    shutil.rmtree(proj)
    assert "after" in names and "before" not in names, f"names: {names}"


# ── qualified symbol identity (audit finding 3) ───────────────────────────────

def _index_tmp(files):
    proj = tempfile.mkdtemp()
    for name, text in files.items():
        _write(proj, name, text)
    db = os.path.join(proj, "t.db")
    index_project(proj, db, force=True)
    return proj, connect(db)


PY_AMBIGUOUS = (
    "class A:\n"
    "    def run(self):\n        return 1\n"
    "    def go(self):\n        return self.run()\n\n"
    "class B:\n"
    "    def run(self):\n        return 2\n"
    "    def go(self):\n        return self.run()\n\n"
    "class Outer:\n"
    "    class Inner:\n"
    "        def deep(self):\n            return 3\n\n"
    "def use_a():\n    return A().run()\n\n"
    "def mystery(obj):\n    return obj.run()\n\n"
    "def unique_helper():\n    return 4\n\n"
    "def caller_unique():\n    return unique_helper()\n"
)


def test_python_same_named_methods_are_distinct_symbols():
    proj, conn = _index_tmp({"mod.py": PY_AMBIGUOUS})
    ids = {r[0] for r in conn.execute("SELECT id FROM symbols")}
    edges = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='calls'")}
    conn.close(); shutil.rmtree(proj)
    assert "mod.py::A.run" in ids and "mod.py::B.run" in ids, ids
    assert "mod.py::run" not in ids, "methods must not merge into file::run"
    assert "mod.py::Outer.Inner.deep" in ids, ids
    # self.run() and A().run() resolve to the right class, distinctly.
    assert ("mod.py::A.go", "mod.py::A.run") in edges, edges
    assert ("mod.py::B.go", "mod.py::B.run") in edges, edges
    assert ("mod.py::use_a", "mod.py::A.run") in edges, edges
    # Unknown receiver + ambiguous method name: no edge.
    assert not any(f == "mod.py::mystery" for f, _ in edges), edges


def test_python_ambiguous_lookup_reports_candidates():
    proj, conn = _index_tmp({"mod.py": PY_AMBIGUOUS})
    show = query_show(conn, "run")
    blast = query_blast(conn, "run")
    callers = query_callers(conn, "run")
    show_json = json.loads(query_show(conn, "run", as_json=True))
    conn.close(); shutil.rmtree(proj)
    for out in (show, blast, callers):
        assert "Ambiguous" in out, out
        assert "mod.py::A.run" in out and "mod.py::B.run" in out, out
    assert {c["id"] for c in show_json["error"]["candidates"]} == {
        "mod.py::A.run", "mod.py::B.run"}
    assert all(c["file"] == "mod.py" and c["line_start"] > 0
               for c in show_json["error"]["candidates"])


def test_qualified_and_unambiguous_bare_lookup_still_work():
    proj, conn = _index_tmp({"mod.py": PY_AMBIGUOUS})
    qualified = query_show(conn, "A.run")
    full_id = query_show(conn, "mod.py::B.run")
    bare = query_show(conn, "unique_helper")
    bare_callers = query_callers(conn, "unique_helper")
    b_callers = query_callers(conn, "B.run")
    conn.close(); shutil.rmtree(proj)
    assert "A.run" in qualified and "Ambiguous" not in qualified
    assert "B.run" in full_id and "Ambiguous" not in full_id
    assert "unique_helper" in bare and "Ambiguous" not in bare
    assert "caller_unique" in bare_callers
    # Callers of B.run are B.go only — not merged with A.run's callers.
    assert "B.go" in b_callers and "A.go" not in b_callers, b_callers


JS_AMBIGUOUS = (
    "class A {\n"
    "  run() { return 1; }\n"
    "  go() { return this.run(); }\n"
    "}\n"
    "class B {\n"
    "  run() { return 2; }\n"
    "  go() { return this.run(); }\n"
    "}\n"
    "function useA() { return new A().run(); }\n"
    "function uniqueHelper() { return 4; }\n"
    "function callerUnique() { return uniqueHelper(); }\n"
)


def test_js_same_named_methods_are_distinct_symbols():
    proj, conn = _index_tmp({"app.js": JS_AMBIGUOUS})
    ids = {r[0] for r in conn.execute("SELECT id FROM symbols")}
    edges = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='calls'")}
    show = query_show(conn, "run")
    bare = query_show(conn, "uniqueHelper")
    conn.close(); shutil.rmtree(proj)
    assert "app.js::A.run" in ids and "app.js::B.run" in ids, ids
    assert "app.js::run" not in ids, "methods must not merge into file::run"
    assert ("app.js::A.go", "app.js::A.run") in edges, edges
    assert ("app.js::B.go", "app.js::B.run") in edges, edges
    assert ("app.js::useA", "app.js::A.run") in edges, edges
    assert "Ambiguous" in show and "app.js::A.run" in show
    assert "uniqueHelper" in bare and "Ambiguous" not in bare


def test_rust_impl_methods_indexed_once_qualified():
    proj, conn = _index_tmp({"lib.rs": (
        "struct A;\n"
        "impl A {\n"
        "    fn run(&self) -> i32 { 1 }\n"
        "    fn go(&self) -> i32 { self.run() }\n"
        "}\n"
        "struct B;\n"
        "impl B {\n"
        "    fn run(&self) -> i32 { 2 }\n"
        "}\n"
    )})
    ids = {r[0] for r in conn.execute("SELECT id FROM symbols")}
    run_count = conn.execute(
        "SELECT COUNT(*) FROM symbols WHERE name='run'").fetchone()[0]
    edges = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='calls'")}
    show = query_show(conn, "run")
    conn.close(); shutil.rmtree(proj)
    assert "lib.rs::A::run" in ids and "lib.rs::B::run" in ids, ids
    assert "lib.rs::run" not in ids, "impl methods must not double-index"
    assert run_count == 2
    assert ("lib.rs::A::go", "lib.rs::A::run") in edges, edges
    assert "Ambiguous" in show


def test_python_module_and_alias_import_calls():
    """import mod / import mod as m / from mod import A as B must not
    embed the module or alias name in the target qualified name."""
    proj, conn = _index_tmp({
        "mod.py": (
            "def top():\n    return 1\n\n"
            "class A:\n    def run(self):\n        return 2\n"
        ),
        "app.py": (
            "import mod\n"
            "import mod as m\n"
            "from mod import A as B\n\n"
            "def use():\n"
            "    mod.top()\n"
            "    mod.A.run()\n"
            "    m.top()\n"
            "    m.A().run()\n"
            "    B.run()\n"
            "    B().run()\n"
            "    return B()\n"
        ),
    })
    edges = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='calls'")}
    conn.close(); shutil.rmtree(proj)
    assert ("app.py::use", "mod.py::top") in edges, edges
    assert ("app.py::use", "mod.py::A.run") in edges, edges
    assert ("app.py::use", "mod.py::A") in edges, edges
    dangling = [e for e in edges
                if "::mod." in e[1] or "::m." in e[1] or "::B" in e[1]]
    assert not dangling, f"module/alias name leaked into target: {dangling}"


def test_reexported_class_method_resolves():
    """A call to a re-exported class's method follows the re-export,
    preserving the qualified remainder (Widget.run)."""
    proj, conn = _index_tmp({
        "core.py": "class Widget:\n    def run(self):\n        return 1\n",
        "exports.py": "from core import Widget\n",
        "app.py": (
            "from exports import Widget\n\n"
            "def use():\n    return Widget().run()\n"
        ),
    })
    edges = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='calls'")}
    conn.close(); shutil.rmtree(proj)
    assert ("app.py::use", "core.py::Widget.run") in edges, edges
    assert not any("exports.py::Widget" in to for _, to in edges), edges


def test_old_db_auto_force_reindex():
    """A populated DB without the id_version marker (pre-qualification
    IDs) is force-reindexed once instead of mixing ID schemes."""
    proj, conn = _index_tmp({"mod.py": PY_AMBIGUOUS})
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    # Simulate a pre-qualification DB: no marker, plus a stale symbol
    # that incremental indexing would keep (file unchanged).
    conn.execute("DELETE FROM meta WHERE key='id_version'")
    conn.execute(
        "INSERT INTO symbols (id, name, kind, file, line_start, line_end) "
        "VALUES ('mod.py::ghost', 'ghost', 'function', 'mod.py', 1, 1)")
    conn.commit(); conn.close()
    result = index_project(proj, db)  # incremental, no force flag
    conn = connect(db)
    ids = {r[0] for r in conn.execute("SELECT id FROM symbols")}
    version = conn.execute(
        "SELECT value FROM meta WHERE key='id_version'").fetchone()
    conn.close(); shutil.rmtree(proj)
    assert result["indexed"] == 1, result
    assert "mod.py::ghost" not in ids, ids
    assert "mod.py::A.run" in ids and "mod.py::B.run" in ids, ids
    assert version is not None and version[0] == ID_VERSION


def test_old_db_without_resolver_version_rebuilds_once(tmp_path):
    """R01: a populated DB with a missing or mismatched
    resolver_version marker (e.g. built before literal relative
    require() edges existed, when id_version was already "4")
    is force-reindexed once on the next incremental index, so
    it converges to the current resolver's graph; the marker
    is persisted with the rebuild, so a second no-change index
    does not rebuild again."""
    for case in ("missing", "mismatch"):
        proj = tmp_path / case / "proj"; proj.mkdir(parents=True)
        (proj / "lib.js").write_text(
            "export function run() { return 1; }\n")
        (proj / "app.js").write_text(
            'const { run } = require("./lib.js");\n'
            "function main() { return run(); }\n")
        db = str(tmp_path / case / "t.db")
        index_project(str(proj), db, force=True)
        conn = connect(db)
        marker = conn.execute(
            "SELECT value FROM meta "
            "WHERE key = 'resolver_version'").fetchone()
        assert marker is not None and marker[0], marker
        # Simulate the older resolver's DB: the require() edge
        # was never emitted, a stale symbol lingers, and the
        # marker is absent (pre-marker DB) or older.
        conn.execute("DELETE FROM edges")
        conn.execute(
            "INSERT INTO symbols (id, name, kind, file, "
            "line_start, line_end) VALUES ('app.js::ghost', "
            "'ghost', 'function', 'app.js', 1, 1)")
        if case == "missing":
            conn.execute(
                "DELETE FROM meta WHERE key = 'resolver_version'")
        else:
            conn.execute(
                "UPDATE meta SET value = '0' "
                "WHERE key = 'resolver_version'")
        conn.commit(); conn.close()
        # Incremental index (no force flag) rebuilds once and
        # converges: require() edge present, ghost gone.
        result = index_project(str(proj), db)
        assert result["indexed"] == 2, result
        conn = connect(db)
        edges = _all_edges(conn)
        ids = {r[0] for r in conn.execute("SELECT id FROM symbols")}
        marker = conn.execute(
            "SELECT value FROM meta "
            "WHERE key = 'resolver_version'").fetchone()
        conn.close()
        assert ("app.js::main", "lib.js::run", "calls",
                "app.js") in edges, edges
        assert "app.js::ghost" not in ids, ids
        assert marker is not None and marker[0] != "0", marker
        # Second no-change index: no rebuild, stable generation.
        again = index_project(str(proj), db)
        assert again["indexed"] == 0, again
        assert again["generation"] == result["generation"], again


def test_explicit_container_mismatch_no_fallback():
    """self/this/ClassName naming a container without the method must
    not fall back to a unique unrelated definition (Py/JS/Rust)."""
    proj, conn = _index_tmp({
        "mod.py": (
            "class A:\n    def run(self):\n        return 1\n\n"
            "class B:\n    def go(self):\n        return self.run()\n\n"
            "def use():\n    return B().run()\n"
        ),
        "app.js": (
            "class A { run() { return 1; } }\n"
            "class B { go() { return this.run(); } }\n"
            "function use() { return new B().run(); }\n"
        ),
        "lib.rs": (
            "struct A;\n"
            "impl A { fn run(&self) -> i32 { 1 } }\n"
            "struct B;\n"
            "impl B { fn go(&self) -> i32 { self.run() } }\n"
        ),
    })
    edges = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='calls'")}
    conn.close(); shutil.rmtree(proj)
    assert ("mod.py::B.go", "mod.py::A.run") not in edges, edges
    assert ("mod.py::use", "mod.py::A.run") not in edges, edges
    assert ("app.js::B.go", "app.js::A.run") not in edges, edges
    assert ("app.js::use", "app.js::A.run") not in edges, edges
    assert ("lib.rs::B::go", "lib.rs::A::run") not in edges, edges


def test_search_and_partial_qualified_lookup():
    proj, conn = _index_tmp({"mod.py": PY_AMBIGUOUS})
    search = query_search(conn, "A.run")
    partial = query_show(conn, "Inner.deep")
    blast = json.loads(query_blast(conn, "mod.py", as_json=True))
    conn.close(); shutil.rmtree(proj)
    assert "A.run" in search and "B.run" not in search, search
    assert "Outer.Inner.deep" in partial and "Ambiguous" not in partial
    assert blast["file"] == "mod.py" and blast["target"] == "mod.py::@module"


# ── project-root binding + freshness (audit finding 5) ────────────────────────
from litecodegraph.core import default_db_path, _find_db


def _mk_project(base, dirname, symbol):
    proj = os.path.join(str(base), dirname)
    os.makedirs(proj)
    with open(os.path.join(proj, "mod.py"), "w") as f:
        f.write(f"def {symbol}():\n    return 1\n")
    return proj


def test_same_basename_projects_get_distinct_bound_dbs(tmp_path, monkeypatch):
    """Two projects both named `proj` must not share/prune one DB."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    proj_a = _mk_project(tmp_path / "a", "proj", "alpha_only")
    proj_b = _mk_project(tmp_path / "b", "proj", "beta_only")
    assert default_db_path(proj_a) != default_db_path(proj_b)

    result_a = index_project(proj_a, force=True)
    result_b = index_project(proj_b, force=True)
    assert result_a["db"] != result_b["db"]

    for result, proj, own, other in (
            (result_a, proj_a, "alpha_only", "beta_only"),
            (result_b, proj_b, "beta_only", "alpha_only")):
        conn = connect(result["db"])
        names = {r[0] for r in conn.execute("SELECT name FROM symbols")}
        stats = json.loads(query_stats(conn, as_json=True))
        conn.close()
        assert own in names and other not in names, names
        # Freshness/binding signal travels with the DB.
        assert stats["project_root"] == os.path.realpath(proj)
        assert stats["indexed_at"]


def test_find_db_never_picks_unrelated_or_legacy_db(tmp_path, monkeypatch):
    """Bare queries resolve by cwd ancestry only — never the newest DB,
    and never a legacy unbound `<basename>.db`."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    proj = _mk_project(tmp_path / "a", "proj", "alpha_only")
    result = index_project(proj, force=True)
    # A legacy basename DB, newer than the bound one.
    legacy = home / ".codegraph" / "proj.db"
    connect(str(legacy)).close()
    os.utime(legacy, None)

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    with pytest.raises(FileNotFoundError) as excinfo:
        _find_db()
    assert "--db" in str(excinfo.value)
    assert "legacy" in str(excinfo.value)

    # From inside the project (a subdirectory) it resolves to its DB.
    sub = os.path.join(proj, "pkg")
    os.makedirs(sub)
    monkeypatch.chdir(sub)
    assert _find_db() == result["db"]

    # An explicit --db is used as-is, even from an unrelated cwd.
    monkeypatch.chdir(elsewhere)
    assert _find_db(str(legacy)) == str(legacy)


def test_import_map_auto_detected_at_project_root_not_cwd(tmp_path, monkeypatch):
    """`.litecodegraph.json` at the project root is used even when the
    indexer runs from another directory (whose own config is ignored)."""
    proj = tmp_path / "proj"
    (proj / "crates" / "myorg" / "util").mkdir(parents=True)
    (proj / "crates" / "myorg" / "util" / "proc.py").write_text(
        "def proc(x):\n    return x + 1\n")
    (proj / "app").mkdir()
    (proj / "app" / "main.py").write_text(
        "from myorg.util.proc import proc\n\ndef run():\n    return proc(1)\n")
    (proj / ".litecodegraph.json").write_text(
        json.dumps({"import_map": {"myorg": "crates/myorg"}}))
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    (decoy / ".litecodegraph.json").write_text(
        json.dumps({"import_map": {"myorg": "wrong/place"}}))
    monkeypatch.chdir(decoy)

    db = str(tmp_path / "t.db")
    index_project(str(proj), db, force=True)  # import_map=None: auto-detect
    conn = connect(db)
    rows = conn.execute(
        "SELECT to_id FROM edges WHERE kind='calls'").fetchall()
    conn.close()
    assert any("crates/myorg/util/proc.py::proc" in r[0] for r in rows), rows
    assert not any("wrong/place" in r[0] for r in rows), rows


def test_rebinding_db_to_another_project_force_reindexes(tmp_path):
    """Indexing project B into project A's DB replaces, never merges."""
    proj_a = _mk_project(tmp_path / "a", "proj", "alpha_only")
    proj_b = _mk_project(tmp_path / "b", "proj", "beta_only")
    db = str(tmp_path / "shared.db")
    index_project(proj_a, db, force=True)
    index_project(proj_b, db)  # incremental, but bound to A
    conn = connect(db)
    names = {r[0] for r in conn.execute("SELECT name FROM symbols")}
    root = conn.execute(
        "SELECT value FROM meta WHERE key='project_root'").fetchone()[0]
    conn.close()
    assert "beta_only" in names and "alpha_only" not in names, names
    assert root == os.path.realpath(proj_b)


def test_package_entry_points_import():
    """The shipped modules import cleanly on their own.

    Guards the dead-split deletion: core/cli/mcp (and the package itself)
    must not depend on the removed db/parsers/languages modules. Importing
    cli and mcp also exercises their `from litecodegraph.core import ...`
    surface, which the rest of this suite does not cover.
    """
    import litecodegraph
    import litecodegraph.cli
    import litecodegraph.core
    import litecodegraph.mcp

    assert litecodegraph.__version__
    assert callable(litecodegraph.cli.main)
    assert callable(litecodegraph.mcp.main)
    assert callable(litecodegraph.core.index_project)


# ── index/query safety pack (Phase 3 PR A) ───────────────────────────────────

def test_index_nonexistent_project_leaves_existing_index_untouched(tmp_path):
    """A typo'd project path must error before any delete: the
    existing index (rows + stored root) survives, even with force."""
    proj = _mk_project(tmp_path / "a", "proj", "alpha_only")
    db = str(tmp_path / "index.db")
    index_project(proj, db, force=True)

    def snapshot():
        conn = connect(db)
        try:
            return (
                conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM files").fetchone()[0],
                conn.execute(
                    "SELECT value FROM meta WHERE key='project_root'"
                ).fetchone()[0],
            )
        finally:
            conn.close()

    before = snapshot()
    assert before[0] > 0 and before[2] == os.path.realpath(proj)
    missing = str(tmp_path / "no-such-project")
    for force in (False, True):
        with pytest.raises(FileNotFoundError):
            index_project(missing, db, force=force)
        assert snapshot() == before
    # A file is not a project directory either.
    with pytest.raises(NotADirectoryError):
        index_project(os.path.join(proj, "mod.py"), db, force=True)
    assert snapshot() == before
    # And a nonexistent project must not create a fresh DB.
    fresh_db = tmp_path / "fresh.db"
    with pytest.raises(FileNotFoundError):
        index_project(missing, str(fresh_db), force=True)
    assert not fresh_db.exists()


def test_mcp_non_object_message_is_invalid_request_not_crash():
    """JSON-RPC non-objects get -32600; ping answers; the reported
    serverInfo version is the package version, not a stale literal."""
    import litecodegraph
    import litecodegraph.mcp as mcp

    for bad in ([], "hello", 42, None, True):
        resp = mcp._handle_message(bad)
        assert resp["error"]["code"] == -32600, (bad, resp)
        assert resp["id"] is None
    # Non-object params are invalid params, not a crash either.
    resp = mcp._handle_message({"jsonrpc": "2.0", "id": 1,
                                "method": "tools/list", "params": []})
    assert resp["error"]["code"] == -32602 and resp["id"] == 1

    ping = mcp._handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert ping == {"jsonrpc": "2.0", "id": 2, "result": {}}
    init = mcp._handle_message({"jsonrpc": "2.0", "id": 3,
                                "method": "initialize", "params": {}})
    assert init["result"]["serverInfo"]["version"] == litecodegraph.__version__


def test_mcp_stdio_loop_survives_malformed_line():
    """End to end: `[]` on stdin must not kill the server; the next
    (ping) message is still answered."""
    import subprocess
    import sys
    from pathlib import Path

    repo_root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ, PYTHONPATH=repo_root)
    proc = subprocess.run(
        [sys.executable, "-m", "litecodegraph.mcp"],
        input='[]\n{"jsonrpc": "2.0", "id": 7, "method": "ping"}\n',
        capture_output=True, text=True, timeout=30, env=env)
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert lines[0]["error"]["code"] == -32600
    assert lines[1] == {"jsonrpc": "2.0", "id": 7, "result": {}}


def test_read_source_containment_under_project_root(tmp_path):
    """Stored paths escaping meta.project_root — via `../`, an
    absolute path, or an in-project symlink — are never read;
    in-project paths (relative or absolute) still are."""
    from litecodegraph.core import _read_source

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "mod.py").write_text("def legit():\n    return 'inside'\n")
    secret = tmp_path / "secret.py"
    secret.write_text("SECRET = 'outside-the-project'\n")
    link = proj / "link.py"
    try:
        link.symlink_to(secret)
    except OSError:
        link = None

    db = str(tmp_path / "index.db")
    index_project(str(proj), db, force=True)
    conn = connect(db)
    crafted = [
        ("rel_escape.py::rel_escape", "rel_escape", "../secret.py"),
        ("abs_escape.py::abs_escape", "abs_escape", str(secret)),
        ("abs_inside.py::abs_inside", "abs_inside", str(proj / "mod.py")),
    ]
    if link is not None:
        crafted.append(("link.py::link_escape", "link_escape", "link.py"))
    for sym_id, name, file_path in crafted:
        conn.execute(
            "INSERT OR IGNORE INTO files (path) VALUES (?)",
            (file_path,))
        conn.execute(
            "INSERT OR REPLACE INTO symbols"
            " (id, name, kind, file, line_start, line_end)"
            " VALUES (?, ?, 'function', ?, 1, 2)", (sym_id, name, file_path))
    conn.commit()

    for name in ("rel_escape", "abs_escape", "link_escape"):
        if name == "link_escape" and link is None:
            continue
        shown = json.loads(query_show(conn, name, as_json=True))
        assert _show_source(shown) == "", (name, shown)
        assert "outside-the-project" not in json.dumps(shown)
    # meta.project_root wins over a wider caller-supplied root.
    assert _read_source(conn, "rel_escape.py::rel_escape",
                        project_root=str(tmp_path)) == ""
    # Legitimate in-project source still reads, relative or absolute.
    assert "inside" in _show_source(json.loads(
        query_show(conn, "legit", as_json=True)))
    assert "inside" in _show_source(json.loads(
        query_show(conn, "abs_inside", as_json=True)))
    conn.close()


def test_explicit_missing_db_errors_on_read_paths_without_creating(tmp_path):
    """Explicit --db to a nonexistent path errors on every read path
    (resolver, export, diff, MCP query tool, CLI stats) and creates
    nothing; indexing into a new --db (the write path) still works."""
    import subprocess
    import sys
    from pathlib import Path

    import litecodegraph.mcp as mcp

    missing = tmp_path / "missing.db"
    with pytest.raises(FileNotFoundError):
        _find_db(str(missing))
    with pytest.raises(FileNotFoundError):
        export_graph(str(missing), fmt="json")
    proj = _mk_project(tmp_path / "a", "proj", "alpha_only")
    real_db = str(tmp_path / "real.db")
    index_project(proj, real_db, force=True)
    with pytest.raises(FileNotFoundError):
        diff_indexes(str(missing), real_db)
    result, is_error = mcp._handle_tool("codegraph_stats",
                                        {"db": str(missing)})
    assert is_error and "does not exist" in result
    assert not missing.exists()

    repo_root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ, PYTHONPATH=repo_root)
    proc = subprocess.run(
        [sys.executable, "-m", "litecodegraph", "stats",
         "--db", str(missing)],
        capture_output=True, text=True, timeout=30, env=env)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "does not exist" in proc.stderr
    assert not missing.exists()

    # CLI index of a nonexistent project: clean error, no DB created.
    proc = subprocess.run(
        [sys.executable, "-m", "litecodegraph", "index",
         str(tmp_path / "nope"), "--db", str(missing)],
        capture_output=True, text=True, timeout=30, env=env)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "does not exist" in proc.stderr
    assert not missing.exists()

    # Write path unchanged: index creates a new explicit DB.
    new_db = tmp_path / "new.db"
    index_project(proj, str(new_db), force=True)
    assert new_db.is_file()
    assert _find_db(str(new_db)) == str(new_db)


# ── JS/TS + Go resolver honesty (Phase 3 PR B) ───────────────────────────────

def _edges_and_ids(conn):
    edges = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='calls'")}
    ids = {r[0] for r in conn.execute("SELECT id FROM symbols")}
    return edges, ids


def test_tsx_grammar_selected_by_extension(tmp_path):
    """A .tsx file parsed with the plain .ts grammar loses symbols
    around JSX; both helper and the JSX-returning App must survive."""
    proj = tmp_path / "proj"; proj.mkdir()
    (proj / "App.tsx").write_text(
        "export function helper() { return 1; }\n"
        "export function App() { return <div>{helper()}</div>; }\n")
    db = str(tmp_path / "t.db")
    index_project(str(proj), db, force=True)
    conn = connect(db); edges, ids = _edges_and_ids(conn); conn.close()
    assert "App.tsx::helper" in ids and "App.tsx::App" in ids, ids
    assert ("App.tsx::App", "App.tsx::helper") in edges, edges


def test_js_named_import_alias_targets_original(tmp_path):
    """import {originalName as alias}: alias() must edge to
    lib.js::originalName, not a phantom lib.js::alias."""
    proj = tmp_path / "proj"; proj.mkdir()
    (proj / "lib.js").write_text(
        "export function originalName() { return 1; }\n")
    (proj / "app.js").write_text(
        "import { originalName as alias } from './lib';\n"
        "function main() { return alias(); }\n")
    db = str(tmp_path / "t.db")
    index_project(str(proj), db, force=True)
    conn = connect(db); edges, _ = _edges_and_ids(conn); conn.close()
    assert ("app.js::main", "lib.js::originalName") in edges, edges
    assert not any(t == "lib.js::alias" for _, t in edges), edges


def test_js_bare_imports_create_no_phantom_edges(tmp_path):
    """Bare specifiers are external/unresolved: no react.js::React or
    react::useState phantom edges."""
    proj = tmp_path / "proj"; proj.mkdir()
    (proj / "app.js").write_text(
        "import React, { useState } from 'react';\n"
        "function App() { useState(); return React.createElement('div'); }\n")
    db = str(tmp_path / "t.db")
    index_project(str(proj), db, force=True)
    conn = connect(db); edges, _ = _edges_and_ids(conn); conn.close()
    assert not any("react" in t for _, t in edges), edges
    assert not any(f == "app.js::App" for f, _ in edges), edges


def test_go_external_imports_create_no_phantom_edges(tmp_path):
    """With a go.mod, stdlib/third-party imports are external: their
    calls produce no edge rather than fmt::Println-style phantoms,
    while an in-module cross-package call resolves for real."""
    proj = tmp_path / "proj"; (proj / "utils").mkdir(parents=True)
    (proj / "go.mod").write_text("module demo\n\ngo 1.21\n")
    (proj / "utils" / "utils.go").write_text(
        "package utils\n\nfunc Compute(s string) int { return len(s) }\n")
    (proj / "main.go").write_text(
        "package main\n\n"
        "import (\n"
        '    "fmt"\n'
        '    "example.com/other/pkg"\n'
        '    "demo/utils"\n'
        ")\n\n"
        "func main() {\n"
        '    fmt.Println(utils.Compute("x"))\n'
        "    pkg.Do()\n"
        "}\n")
    db = str(tmp_path / "t.db")
    index_project(str(proj), db, force=True)
    conn = connect(db); edges, _ = _edges_and_ids(conn); conn.close()
    assert ("main.go::main", "utils/utils.go::Compute") in edges, edges
    assert not any(t.startswith(("fmt::", "example.com/", "demo/utils::"))
                   for _, t in edges), edges


# ── Python/Rust remainder + blast (Phase 3 PR C) ─────────────────────────────

def _index_files(tmp_path, files):
    proj = tmp_path / "proj"; proj.mkdir()
    for name, text in files.items():
        path = proj / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    db = str(tmp_path / "t.db")
    index_project(str(proj), db, force=True)
    return proj, db, connect(db)


@pytest.mark.parametrize("package", [".", "pkg"])
def test_python_package_member_resolution(tmp_path, package):
    proj, db, conn = _index_files(tmp_path, {
        "pkg/__init__.py": (
            "def start(): pass\n"
            "def both(): pass\n"
            "if enabled:\n    from .other import maybe\n"
            "config = None\n"),
        "pkg/helpers.py": "def run(): pass\n",
        "plain.py": "import pkg\ndef go(): pkg.helpers.run()\n",
        "pkg/both.py": "def run(): pass\n",
        "pkg/maybe.py": "def run(): pass\n",
        "pkg/config.py": "def run(): pass\n",
        "pkg/other.py": "def maybe(): pass\n",
        "pkg/app.py": (
            f"from {package} import helpers as h, start, both, maybe, absent, config\n"
            "def go():\n    h.run()\n    start()\n    both()\n    both.run()\n"
            "    maybe.run()\n    absent.run()\n    config.run()\n"),
    })

    def calls(connection):
        return {to for frm, to, kind, _ in _all_edges(connection)
                if frm == "pkg/app.py::go" and kind == "calls"}

    assert calls(conn) == {"pkg/helpers.py::run", "pkg/__init__.py::start"}
    assert not any(frm == "plain.py::go" and kind == "calls"
                   for frm, _, kind, _ in _all_edges(conn))
    reasons = {raw.split("::")[-1]: reason
               for frm, raw, kind, reason, _ in _unresolved(conn)
               if frm == "pkg/app.py::go" and kind == "calls"}
    assert reasons == {"both": "ambiguous_symbol", "both.run": "ambiguous_symbol",
                       "maybe.run": "ambiguous_symbol", "config.run": "ambiguous_symbol",
                       "absent.run": "missing_symbol"}
    conn.close()

    # A newly added submodule competes with the existing function.
    (proj / "pkg/start.py").write_text("def run(): pass\n")
    index_project(str(proj), db)
    conn = connect(db)
    assert calls(conn) == {"pkg/helpers.py::run"}
    conn.close()


@pytest.mark.parametrize("initializer", [
    "from .other import *\n",
    "def __getattr__(name): return object()\n",
])
def test_python_dynamic_package_attributes_block_submodule(tmp_path, initializer):
    _, _, conn = _index_files(tmp_path, {
        "pkg/__init__.py": initializer,
        "pkg/other.py": "helpers = object()\n",
        "pkg/helpers.py": "def run(): pass\n",
        "app.py": "from pkg import helpers\ndef go(): helpers.run()\n",
    })
    assert not any(frm == "app.py::go" and kind == "calls"
                   for frm, _, kind, _ in _all_edges(conn))
    assert any(frm == "app.py::go" and reason == "ambiguous_symbol"
               for frm, _, _, reason, _ in _unresolved(conn))
    conn.close()


def test_python_initializer_imports_own_submodule(tmp_path):
    _, _, conn = _index_files(tmp_path, {
        "pkg/__init__.py": (
            "def start(): pass\n"
            "from . import helpers, start\n"
            "def go():\n    helpers.run()\n    start.run()\n"),
        "pkg/helpers.py": "def run(): pass\n",
        "pkg/start.py": "def run(): pass\n",
    })
    assert {to for frm, to, kind, _ in _all_edges(conn)
            if frm == "pkg/__init__.py::go" and kind == "calls"} == {
                "pkg/helpers.py::run"}
    conn.close()


def test_python_wildcard_import_honors_all(tmp_path):
    """from lib import * resolves names in __all__ (calls, method
    calls, class bases) and nothing else: a public name excluded
    from __all__, a private name, and a builtin get no edge, and no
    __wildcard__ placeholder is ever stored."""
    _, _, conn = _index_files(tmp_path, {
        "lib.py": (
            "__all__ = ['helper', 'Widget']\n"
            "def helper():\n    return 1\n"
            "def secret():\n    return 2\n"
            "def _priv():\n    return 3\n"
            "class Widget:\n"
            "    def run(self):\n        return 4\n"
            "class Hidden:\n    pass\n"),
        "app.py": (
            "from lib import *\n"
            "def use():\n"
            "    helper(); secret(); _priv(); print(1)\n"
            "    return Widget().run()\n"
            "class Mine(Widget):\n    pass\n"
            "class Other(Hidden):\n    pass\n"),
    })
    edges, _ = _edges_and_ids(conn)
    extends = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='extends'")}
    all_targets = [r[0] for r in conn.execute("SELECT to_id FROM edges")]
    conn.close()
    assert ("app.py::use", "lib.py::helper") in edges, edges
    assert ("app.py::use", "lib.py::Widget.run") in edges, edges
    assert ("app.py::Mine", "lib.py::Widget") in extends, extends
    assert not any(t in ("lib.py::secret", "lib.py::_priv",
                         "lib.py::Hidden") for t in all_targets), \
        all_targets
    assert not any(t.startswith("__wildcard__") for t in all_targets)


def test_python_wildcard_import_public_exports_without_all(tmp_path):
    """Without __all__, wildcard binds public top-level names only;
    underscore names stay unbound.  A package wildcard follows the
    __init__ re-export to the defining module."""
    _, _, conn = _index_files(tmp_path, {
        "lib.py": ("def helper():\n    return 1\n"
                   "def _priv():\n    return 2\n"),
        "pkg/__init__.py": "from .core import exported\n",
        "pkg/core.py": "def exported():\n    return 3\n",
        "app.py": ("from lib import *\n"
                   "from pkg import *\n"
                   "def use():\n    helper(); _priv(); exported()\n"),
    })
    edges, _ = _edges_and_ids(conn)
    conn.close()
    assert ("app.py::use", "lib.py::helper") in edges, edges
    assert ("app.py::use", "pkg/core.py::exported") in edges, edges
    assert not any(t == "lib.py::_priv" for _, t in edges), edges


def test_python_wildcard_dynamic_all_is_unresolved(tmp_path):
    """A non-literal __all__ cannot be determined statically: the
    call is explicitly unresolved, not guessed from public names."""
    _, _, conn = _index_files(tmp_path, {
        "lib.py": "__all__ = make_all()\ndef helper():\n    return 1\n",
        "app.py": "from lib import *\ndef use():\n    helper()\n",
    })
    edges, _ = _edges_and_ids(conn)
    conn.close()
    assert not any(f == "app.py::use" for f, _ in edges), edges


def test_python_class_bases_from_ast_superclasses(tmp_path):
    """Bases come from the AST superclass list: Generic[T] contributes
    Generic only (never T), metaclass=Meta contributes nothing (never
    metaclass/Meta), and an attribute base resolves through its
    module import."""
    _, _, conn = _index_files(tmp_path, {
        "mod.py": "class Base:\n    pass\n",
        "app.py": (
            "from typing import Generic, TypeVar\n"
            "import mod\n"
            "T = TypeVar('T')\n"
            "class Meta(type):\n    pass\n"
            "class Repo(Generic[T], mod.Base, metaclass=Meta):\n"
            "    pass\n"
            "class Plain(Generic[T]):\n    pass\n"
            "class OnlyMeta(metaclass=Meta):\n    pass\n"),
    })
    extends = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='extends'")}
    unresolved = {(r[0], r[1], r[2]) for r in conn.execute(
        "SELECT from_id, raw_target, reason FROM unresolved_edges "
        "WHERE kind='extends'")}
    conn.close()
    # typing.Generic is not indexed: unresolved (missing_module),
    # never a dangling extends edge.
    assert ("app.py::Repo", "typing.py::Generic",
            "missing_module") in unresolved, unresolved
    assert ("app.py::Plain", "typing.py::Generic",
            "missing_module") in unresolved, unresolved
    assert not any(t == "typing.py::Generic" for _, t in extends)
    assert ("app.py::Repo", "mod.py::Base") in extends, extends
    assert not any(t.rpartition("::")[2] in ("T", "Meta", "metaclass",
                                             "type")
                   for _, t in extends), extends
    assert not any(f == "app.py::OnlyMeta" for f, _ in extends), extends


def test_rust_nested_use_tree_produces_edges(tmp_path):
    """use crate::helper::{square, cube as cb} edges square() to
    helper.rs::square and cb() to the original helper.rs::cube;
    external std imports and println! produce no phantom edge, while
    a locally defined macro invocation does edge to the macro."""
    _, _, conn = _index_files(tmp_path, {
        "helper.rs": ("pub fn square(n: i32) -> i32 { n * n }\n"
                      "pub fn cube(n: i32) -> i32 { n * n * n }\n"),
        "main.rs": (
            "use crate::helper::{square, cube as cb};\n"
            "use std::collections::HashMap;\n"
            "macro_rules! local_mac { () => {} }\n"
            "fn main() {\n"
            "    square(1); cb(2); println!(\"x\"); local_mac!();\n"
            "    crate::helper::square(3);\n"
            "    let _m = HashMap::new();\n"
            "}\n"),
    })
    edges, _ = _edges_and_ids(conn)
    conn.close()
    assert ("main.rs::main", "helper.rs::square") in edges, edges
    assert ("main.rs::main", "helper.rs::cube") in edges, edges
    assert ("main.rs::main", "main.rs::local_mac") in edges, edges
    assert not any(t.startswith(("std", "helper.rs::cb"))
                   or "println" in t or "HashMap" in t
                   for _, t in edges), edges


def test_rust_glob_calls_are_scoped_and_require_one_target(tmp_path):
    _, _, conn = _index_files(tmp_path, {
        "helper.rs": "pub fn square() {}\npub fn cube() {}\n",
        "other/mod.rs": "pub fn square() {}\n",
        "main.rs": (
            "mod helper; mod other;\n"
            "use crate::helper::*;\n"
            "fn unique() { square(); }\n"
            "fn conflict() { use crate::{other::*}; square(); cube(); }\n"
            "fn explicit() { use crate::other::square; square(); }\n"
            "fn shadow(square: fn()) { square(); }\n"
            "fn local() { let square = || {}; square(); }\n"),
    })
    edges, _ = _edges_and_ids(conn)
    unresolved = set(conn.execute(
        "SELECT from_id, raw_target, reason FROM unresolved_edges"))
    conn.close()
    assert ("main.rs::unique", "helper.rs::square") in edges
    assert ("main.rs::conflict", "helper.rs::cube") in edges
    assert ("main.rs::explicit", "other/mod.rs::square") in edges
    assert ("main.rs::conflict", "square", "ambiguous_symbol") in unresolved
    assert not any(src in {"main.rs::shadow", "main.rs::local"} or
                   (src == "main.rs::conflict" and dst.endswith("::square"))
                   for src, dst in edges)
    assert ("main.rs::explicit", "helper.rs::square") not in edges


def test_rust_glob_does_not_cross_module_or_guess_past_external(tmp_path):
    _, _, conn = _index_files(tmp_path, {
        "helper.rs": "pub fn run() {}",
        "main.rs": (
            "use crate::helper::*;\n"
            "mod inner { fn nested() { run(); } }\n"
            "fn mixed() { use outside::*; run(); }\n"),
    })
    assert not any(dst == "helper.rs::run" for _, dst in _edges_and_ids(conn)[0])
    assert conn.execute(
        "SELECT reason FROM unresolved_edges WHERE from_id='main.rs::mixed'"
    ).fetchone()[0] == "ambiguous_symbol"
    conn.close()


@pytest.mark.parametrize("path,reason", [
    ("std::io", "external"), ("outside", "missing_module"),
])
def test_rust_external_glob_does_not_guess_from_local_file(tmp_path, path, reason):
    _, _, conn = _index_files(tmp_path, {
        "outside.rs": "pub fn read() {}\n",
        "main.rs": f"use {path}::*;\nfn main() {{ read(); }}\n",
    })
    edges, _ = _edges_and_ids(conn)
    assert not any(src == "main.rs::main" for src, _ in edges)
    assert conn.execute(
        "SELECT reason FROM unresolved_edges WHERE raw_target='read'"
    ).fetchone()[0] == reason
    conn.close()


def test_rust_glob_rechecks_other_modules_when_a_function_appears(tmp_path):
    proj, db, conn = _index_files(tmp_path, {
        "main.rs": "use crate::a::*; use crate::b::*; fn main() { run(); }",
        "a.rs": "pub fn run() {}",
        "b.rs": "pub fn other() {}",
    })
    assert ("main.rs::main", "a.rs::run") in _edges_and_ids(conn)[0]
    conn.close()
    (proj / "b.rs").write_text("pub fn other() {}\npub fn run() {}")
    index_project(str(proj), db)
    conn = connect(db)
    assert not any(src == "main.rs::main" for src, _ in _edges_and_ids(conn)[0])
    assert conn.execute(
        "SELECT reason FROM unresolved_edges WHERE raw_target='run'"
    ).fetchone()[0] == "ambiguous_symbol"
    conn.close()


def test_rust_wildcard_use_is_unresolved(tmp_path):
    """A bare path without a mod declaration could be an external crate."""
    _, _, conn = _index_files(tmp_path, {
        "helper.rs": "pub fn square(n: i32) -> i32 { n * n }\n",
        "main.rs": "use helper::*;\nfn main() { square(1); }\n",
    })
    edges, _ = _edges_and_ids(conn)
    conn.close()
    assert not any(f == "main.rs::main" for f, _ in edges), edges

def test_rust_external_crates_create_no_phantom_edges(tmp_path):
    """External crate paths are dropped by the index-time existence
    check, like Go: `use external_crate::foo; foo()`, a serde_json
    macro (imported or by path), and `crate::nonexistent::bar()`
    produce no external_crate.rs::foo / serde_json.rs::json /
    nonexistent.rs::bar edge, while a real local module call in
    the same file still edges."""
    _, _, conn = _index_files(tmp_path, {
        "src/helper.rs": "pub fn square(n: i32) -> i32 { n * n }\n",
        "src/main.rs": (
            "use external_crate::foo;\n"
            "use serde_json::json;\n"
            "use crate::helper::square;\n"
            "fn main() {\n"
            "    foo(); json!({}); serde_json::json!({});\n"
            "    external_crate::baz();\n"
            "    crate::nonexistent::bar(); crate::nonexistent();\n"
            "    square(1);\n"
            "}\n"),
    })
    edges, _ = _edges_and_ids(conn)
    all_targets = [r[0] for r in conn.execute("SELECT to_id FROM edges")]
    conn.close()
    assert ("src/main.rs::main", "src/helper.rs::square") in edges, edges
    assert not any("external_crate" in t or "serde_json" in t
                   or "nonexistent" in t for t in all_targets), \
        all_targets


def test_rust_unknown_scoped_head_no_bare_fallback(tmp_path):
    """An unknown scoped/macro head must not fall back to a bare
    local/imported callee sharing the name: external_crate::square
    is not the local square, serde_json::local_mac! is not the
    local macro, and external::square is not the imported square.
    Bare calls and an inline-module path still edge."""
    _, _, conn = _index_files(tmp_path, {
        "src/helper.rs": "pub fn square(n: i32) -> i32 { n * n }\n",
        "src/other.rs": (
            "use crate::helper::square;\n"
            "pub fn go() { external::square(1); }\n"
            "pub fn go_bare() { square(1); }\n"),
        "src/main.rs": (
            "mod helper;\nmod other;\n"
            "macro_rules! local_mac { () => {} }\n"
            "mod inner { pub fn deep() {} }\n"
            "fn square(n: i32) -> i32 { n }\n"
            "fn main() {\n"
            "    external_crate::square(1);\n"
            "    serde_json::local_mac!();\n"
            "}\n"
            "fn bare() { square(1); local_mac!(); }\n"
            "fn inline_go() { inner::deep(); }\n"),
    })
    edges, _ = _edges_and_ids(conn)
    all_targets = [r[0] for r in conn.execute("SELECT to_id FROM edges")]
    conn.close()
    assert not any(f == "src/main.rs::main" for f, _ in edges), edges
    assert not any(f == "src/other.rs::go" for f, _ in edges), edges
    assert ("src/main.rs::bare", "src/main.rs::square") in edges, edges
    assert ("src/main.rs::bare", "src/main.rs::local_mac") in edges, \
        edges
    assert ("src/other.rs::go_bare",
            "src/helper.rs::square") in edges, edges
    assert ("src/main.rs::inline_go", "src/main.rs::deep") in edges, \
        edges
    assert not any(t.startswith("__rust__") for t in all_targets)


def test_rust_candidate_duplicates_deduped(tmp_path):
    """When several candidate interpretations exist, only the
    correct one is stored: inner::deep is the submodule file, not
    the crate-root namesake, and crate::root_fn is the root whose
    mod tree includes the caller (lib for a lib module, main for
    a bin-only module), for scoped and imported calls alike."""
    _, _, conn = _index_files(tmp_path, {
        "src/lib.rs": (
            "pub mod helper;\npub mod inner;\npub mod foo;\n"
            "pub fn root_fn() {}\n"),
        "src/main.rs": (
            "mod binmod;\n"
            "pub fn root_fn() {}\n"
            "fn main() { crate::root_fn(); }\n"),
        "src/helper.rs": (
            "pub mod inner;\n"
            "use crate::root_fn;\n"
            "pub fn go() { inner::deep(); crate::root_fn(); }\n"
            "pub fn go_imported() { root_fn(); }\n"),
        "src/helper/inner.rs": "pub fn deep() {}\n",
        "src/inner.rs": "pub fn deep() {}\n",
        "src/foo.rs": "pub fn go() { inner::deep(); }\n",
        "src/foo/inner.rs": "pub fn deep() {}\n",
        "src/binmod.rs":
            "pub fn go() { crate::root_fn(); }\n",
        "src/loose.rs": "pub fn go() { inner::deep(); }\n",
    })
    edges, _ = _edges_and_ids(conn)
    conn.close()
    assert ("src/helper.rs::go",
            "src/helper/inner.rs::deep") in edges, edges
    assert ("src/foo.rs::go", "src/foo/inner.rs::deep") in edges, \
        edges
    assert not any(t == "src/inner.rs::deep"
                   and f in ("src/helper.rs::go", "src/foo.rs::go")
                   for f, t in edges), edges
    # No submodule candidate exists for loose.rs: the crate-root
    # fallback still resolves.
    assert ("src/loose.rs::go", "src/inner.rs::deep") in edges, edges
    assert ("src/helper.rs::go", "src/lib.rs::root_fn") in edges, \
        edges
    assert ("src/helper.rs::go_imported",
            "src/lib.rs::root_fn") in edges, edges
    assert ("src/binmod.rs::go", "src/main.rs::root_fn") in edges, \
        edges
    assert ("src/main.rs::main", "src/main.rs::root_fn") in edges, \
        edges
    assert not any(t == "src/main.rs::root_fn"
                   and f.startswith("src/helper.rs::")
                   for f, t in edges), edges
    assert not any(t == "src/lib.rs::root_fn"
                   and f == "src/binmod.rs::go"
                   for f, t in edges), edges


def test_rust_self_super_file_as_module(tmp_path):
    """self::/super:: follow file-as-module semantics: in
    src/helper.rs, self::inner is src/helper/inner.rs; in
    src/sub.rs, super::helper is src/helper.rs (not helper.rs at
    the root); in src/foo/mod.rs, self::bar is src/foo/bar.rs and
    super::root_fn is the crate-root file; in src/foo/bar.rs,
    super::foo_fn is src/foo/mod.rs and super::super::root_fn the
    root."""
    _, _, conn = _index_files(tmp_path, {
        "src/lib.rs": ("pub mod foo;\npub mod helper;\npub mod sub;\n"
                       "pub fn root_fn() {}\n"),
        "src/helper.rs": (
            "pub mod inner;\n"
            "pub fn top() {}\n"
            "pub fn go() { self::inner::deep(); }\n"),
        "src/helper/inner.rs": "pub fn deep() {}\n",
        "src/sub.rs": "pub fn go() { super::helper::top(); }\n",
        "src/foo/mod.rs": (
            "pub mod bar;\n"
            "pub fn foo_fn() {}\n"
            "pub fn go() { self::bar::deep(); super::root_fn(); }\n"),
        "src/foo/bar.rs": (
            "pub fn deep() {}\n"
            "pub fn go() { super::foo_fn(); "
            "super::super::root_fn(); }\n"),
    })
    edges, _ = _edges_and_ids(conn)
    conn.close()
    assert ("src/helper.rs::go",
            "src/helper/inner.rs::deep") in edges, edges
    assert ("src/sub.rs::go", "src/helper.rs::top") in edges, edges
    assert ("src/foo/mod.rs::go",
            "src/foo/bar.rs::deep") in edges, edges
    assert ("src/foo/mod.rs::go",
            "src/lib.rs::root_fn") in edges, edges
    assert ("src/foo/bar.rs::go",
            "src/foo/mod.rs::foo_fn") in edges, edges
    assert ("src/foo/bar.rs::go",
            "src/lib.rs::root_fn") in edges, edges
    assert not any(t in ("helper.rs::top", "src/inner.rs::deep")
                   for _, t in edges), edges


def test_python_wildcard_shadowing_order(tmp_path):
    """The last module-level binding wins: a local def or explicit
    import before `from lib import *` is shadowed by the wildcard
    when lib exports the name, stands when lib does not export it,
    and shadows the wildcard when it comes after it.  An explicit
    import between two wildcards stands when the later wildcard
    does not export the name."""
    _, _, conn = _index_files(tmp_path, {
        "lib.py": ("def helper():\n    return 1\n"
                   "class Widget:\n"
                   "    def run(self):\n        return 1\n"),
        "other.py": "def helper():\n    return 2\n",
        "local_before.py": (
            "def helper():\n    return 3\n"
            "from lib import *\n"
            "def use():\n    helper()\n"),
        "explicit_before.py": (
            "from other import helper\n"
            "from lib import *\n"
            "def use():\n    helper()\n"),
        "local_after.py": (
            "from lib import *\n"
            "def helper():\n    return 3\n"
            "def use():\n    helper()\n"),
        "not_exported.py": (
            "def secret():\n    return 3\n"
            "from lib import *\n"
            "def use():\n    secret(); helper()\n"),
        "class_before.py": (
            "class Widget:\n"
            "    def run(self):\n        return 3\n"
            "from lib import *\n"
            "class Mine(Widget):\n    pass\n"
            "def use():\n    return Widget().run()\n"),
        "interleaved.py": (
            "from lib import *\n"
            "from other import helper\n"
            "from lib import *\n"
            "def use():\n    helper()\n"),
    })
    edges, _ = _edges_and_ids(conn)
    extends = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='extends'")}
    conn.close()
    assert ("local_before.py::use", "lib.py::helper") in edges, edges
    assert ("explicit_before.py::use", "lib.py::helper") in edges, edges
    assert ("local_after.py::use",
            "local_after.py::helper") in edges, edges
    assert ("not_exported.py::use",
            "not_exported.py::secret") in edges, edges
    assert ("not_exported.py::use", "lib.py::helper") in edges, edges
    assert ("class_before.py::Mine", "lib.py::Widget") in extends, \
        extends
    assert ("class_before.py::use",
            "lib.py::Widget.run") in edges, edges
    # The second wildcard exports helper, so it shadows the
    # explicit import between the two wildcards.
    assert ("interleaved.py::use", "lib.py::helper") in edges, edges
    assert not any(t == "other.py::helper" for _, t in edges), edges


def test_python_conditional_or_nested_all_is_unresolved(tmp_path):
    """A conditional/nested __all__ (inside if/try, mutated by
    append, or assigned after a literal __all__ inside a block)
    cannot be determined statically: wildcard calls are
    unresolved, not resolved from public names as if there were
    no __all__."""
    _, _, conn = _index_files(tmp_path, {
        "cond.py": ("if True:\n    __all__ = ['helper']\n"
                    "def helper():\n    return 1\n"
                    "def secret():\n    return 2\n"),
        "tryall.py": ("try:\n    __all__ = ['helper']\n"
                      "except Exception:\n    __all__ = []\n"
                      "def helper():\n    return 1\n"
                      "def secret():\n    return 2\n"),
        "mutated.py": ("__all__ = ['helper']\n"
                       "__all__.append('secret')\n"
                       "def helper():\n    return 1\n"
                       "def secret():\n    return 2\n"),
        "app.py": ("from cond import *\n"
                   "def use():\n    helper(); secret()\n"),
        "app2.py": ("from tryall import *\n"
                    "def use():\n    helper(); secret()\n"),
        "app3.py": ("from mutated import *\n"
                    "def use():\n    helper(); secret()\n"),
    })
    edges, _ = _edges_and_ids(conn)
    conn.close()
    assert not any(f.startswith(("app.py::", "app2.py::", "app3.py::"))
                   for f, _ in edges), edges


def test_python_immediate_reference_before_wildcard(tmp_path):
    """An immediate module/class-body reference before
    `from lib import *` executes cannot resolve through the
    wildcard (or a later local def): only references after the
    import, and deferred function-body references, bind through
    it."""
    _, _, conn = _index_files(tmp_path, {
        "lib.py": (
            "def helper():\n    return 1\n"
            "class Widget:\n"
            "    def run(self):\n        return 2\n"),
        "app_module.py": "helper()\nfrom lib import *\n",
        "app_local.py": (
            "helper()\n"
            "def helper():\n    return 3\n"
            "from lib import *\n"),
        "app_class.py": (
            "class Early(Widget):\n    pass\n"
            "class Body:\n"
            "    x = helper()\n"
            "    y = Widget().run()\n"
            "    z = Widget.run()\n"
            "from lib import *\n"
            "def use():\n"
            "    helper()\n"
            "    return Widget().run()\n"
            "class Late(Widget):\n    pass\n"),
        "app_after.py": (
            "from lib import *\n"
            "helper()\n"
            "class Late(Widget):\n    pass\n"),
    })
    edges, _ = _edges_and_ids(conn)
    extends = {(r[0], r[1]) for r in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE kind='extends'")}
    conn.close()
    assert not any(f.startswith(("app_module.py::", "app_local.py::"))
                   for f, _ in edges), edges
    assert not any(f == "app_class.py::Body" for f, _ in edges), edges
    assert not any(f == "app_class.py::Early" for f, _ in extends), \
        extends
    assert ("app_class.py::use", "lib.py::helper") in edges, edges
    assert ("app_class.py::use", "lib.py::Widget.run") in edges, edges
    assert ("app_class.py::Late", "lib.py::Widget") in extends, \
        extends
    assert ("app_after.py::@module", "lib.py::helper") in edges, edges
    assert ("app_after.py::Late", "lib.py::Widget") in extends, \
        extends


def test_python_unpacked_all_is_unresolved(tmp_path):
    """An unpacked __all__ target (`__all__, _x = [...], 1`, a
    starred or nested tuple target) is dynamic: wildcard calls
    are unresolved, not resolved from public names.  A chained
    plain target (`__all__ = _x = [...]`) stays determinable."""
    _, _, conn = _index_files(tmp_path, {
        "unpacked.py": (
            "__all__, _x = ['helper'], 1\n"
            "def helper():\n    return 1\n"
            "def secret():\n    return 2\n"),
        "starred.py": (
            "[*__all__] = [['helper']]\n"
            "def helper():\n    return 1\n"
            "def secret():\n    return 2\n"),
        "nested.py": (
            "(__all__, _x), _y = (['helper'], 1), 2\n"
            "def helper():\n    return 1\n"
            "def secret():\n    return 2\n"),
        "chained.py": (
            "__all__ = _x = ['helper']\n"
            "def helper():\n    return 1\n"
            "def secret():\n    return 2\n"),
        "app.py": ("from unpacked import *\n"
                   "def use():\n    helper(); secret()\n"),
        "app2.py": ("from starred import *\n"
                    "def use():\n    helper(); secret()\n"),
        "app3.py": ("from nested import *\n"
                    "def use():\n    helper(); secret()\n"),
        "app4.py": ("from chained import *\n"
                    "def use():\n    helper(); secret()\n"),
    })
    edges, _ = _edges_and_ids(conn)
    conn.close()
    assert not any(f.startswith(("app.py::", "app2.py::",
                                 "app3.py::"))
                   for f, _ in edges), edges
    assert ("app4.py::use", "chained.py::helper") in edges, edges
    assert not any(t == "chained.py::secret" for _, t in edges), edges


def test_incremental_wildcard_target_change_re_resolves_caller(tmp_path):
    """Changing a wildcard target while the caller is unchanged
    re-resolves the caller: incremental == force when the export
    is renamed away, added, and when the target is deleted and
    recreated.  The stale edge must not survive."""
    proj, db, conn = _index_files(tmp_path, {
        "lib.py": "def other():\n    return 0\n",
        "app.py": "from lib import *\ndef use():\n    helper()\n",
        "unrelated.py": "def x():\n    return 1\n"
                        "def y():\n    return x()\n",
    })
    conn.close()

    def edges_and_symbols(db_path):
        c = connect(db_path)
        result = (sorted(c.execute(
            "SELECT from_id, to_id, kind FROM edges")),
            sorted(c.execute("SELECT id FROM symbols")))
        c.close()
        return result

    def check(label):
        result = index_project(str(proj), db)  # incremental
        force_db = str(tmp_path / "force.db")
        index_project(str(proj), force_db, force=True)
        assert edges_and_symbols(db) == edges_and_symbols(force_db), \
            label
        return result

    # Export appears: the previously unresolved call gains an edge
    # without app.py being touched.
    (proj / "lib.py").write_text("def helper():\n    return 1\n")
    result = check("export added")
    assert result["invalidated"] >= 1, result
    edges, _ = edges_and_symbols(db)
    assert ("app.py::use", "lib.py::helper", "calls") in edges, edges

    # Export renamed away: the stale edge drops.
    (proj / "lib.py").write_text("def renamed():\n    return 1\n")
    check("export renamed")
    edges, _ = edges_and_symbols(db)
    assert not any(f == "app.py::use" for f, _, _ in edges), edges

    # Target deleted, then recreated with the export.
    (proj / "lib.py").unlink()
    check("target deleted")
    (proj / "lib.py").write_text("def helper():\n    return 1\n")
    check("target recreated")
    edges, _ = edges_and_symbols(db)
    assert ("app.py::use", "lib.py::helper", "calls") in edges, edges


def test_incremental_rust_target_change_re_resolves_caller(tmp_path):
    """The Rust existence check is index-time, so renaming the
    target symbol while the caller is unchanged must drop the
    caller's edge incrementally, exactly as a force index does."""
    proj, db, conn = _index_files(tmp_path, {
        "src/helper.rs": "pub fn square(n: i32) -> i32 { n * n }\n",
        "src/main.rs": ("use crate::helper::square;\n"
                        "fn main() { square(1); }\n"),
    })
    edges, _ = _edges_and_ids(conn)
    conn.close()
    # The edge must exist first, or "it disappeared" proves nothing.
    assert ("src/main.rs::main", "src/helper.rs::square") in edges, edges
    (proj / "src" / "helper.rs").write_text(
        "pub fn renamed(n: i32) -> i32 { n * n }\n")
    index_project(str(proj), db)  # incremental, caller unchanged
    conn = connect(db)
    edges, _ = _edges_and_ids(conn)
    conn.close()
    assert not any(f == "src/main.rs::main" for f, _ in edges), edges


def test_blast_cycle_reports_each_node_once(tmp_path):
    """a<->b cycle (plus a self-call and a 2-hop caller): each node
    appears at its shortest hop only, never repeated across hops."""
    _, _, conn = _index_files(tmp_path, {
        "m.py": ("def a():\n    a(); b()\n"
                 "def b():\n    a()\n"
                 "def c():\n    b()\n"),
    })
    blast = json.loads(query_blast(conn, "a", hops=5, as_json=True))
    conn.close()
    assert blast["hops"]["1"] == ["m.py::b"], blast
    assert blast["hops"]["2"] == ["m.py::c"], blast
    seen = [n for hop in blast["hops"].values() for n in hop]
    assert len(seen) == len(set(seen)) \
        and "m.py::a" not in seen, blast


def test_blast_wide_fanin_chunks_placeholders(tmp_path):
    """1200 direct callers plus 1200 upstream callers, two hops: at
    hop 2 the IN-list frontier is the full 1200-wide first hop, so
    the placeholder chunking (500 per query) is really exercised —
    a one-hop version only ever queries a frontier of one."""
    db = str(tmp_path / "t.db")
    conn = connect(db)
    conn.execute("INSERT INTO files (path) VALUES ('m.py')")
    conn.execute(
        "INSERT INTO symbols VALUES "
        "('m.py::target', 'target', 'function', 'm.py', 1, 1)")
    conn.executemany(
        "INSERT INTO symbols VALUES (?, ?, 'function', 'm.py', 1, 1)",
        [(f"m.py::c{i}", f"c{i}") for i in range(1200)]
        + [(f"m.py::u{i}", f"u{i}") for i in range(1200)])
    conn.executemany(
        "INSERT INTO edges VALUES (?, 'm.py::target', 'calls', 'm.py')",
        [(f"m.py::c{i}",) for i in range(1200)])
    conn.executemany(
        "INSERT INTO edges VALUES (?, ?, 'calls', 'm.py')",
        [(f"m.py::u{i}", f"m.py::c{i}") for i in range(1200)])
    conn.commit()
    # Default limit caps each hop at 200 shown, totals stay exact.
    capped = json.loads(query_blast(conn, "target", hops=2, as_json=True))
    assert len(capped["hops"]["1"]) == 200
    assert len(capped["hops"]["2"]) == 200
    assert capped["hop_totals"] == {"1": 1200, "2": 1200}
    assert capped["total"] == 2400 and capped["truncated"] is True
    callers = json.loads(query_callers(conn, "target", as_json=True))
    assert len(callers["callers"][0]["callers"]) == 200
    assert callers["total"] == 1200 and callers["truncated"] is True
    blast = json.loads(query_blast(
        conn, "target", hops=2, as_json=True, limit=1200))
    conn.close()
    assert blast["truncated"] is False and blast["total"] == 2400
    assert len(blast["hops"]["1"]) == 1200, blast["hops"].keys()
    hop2 = set(blast["hops"]["2"])
    assert len(hop2) == 1200, len(hop2)
    # Callers beyond the first and second 500-wide chunks survive.
    assert {"m.py::u0", "m.py::u499", "m.py::u500",
            "m.py::u999", "m.py::u1000", "m.py::u1199"} <= hop2


# ── README hero quickstart + example quickstart (CI01/UI01) ──────────────────

def test_readme_hero_quickstart_sequence(tmp_path, monkeypatch, capsys):
    """The README hero sequence, as written: cd into the project,
    `index .`, then stats/blast/show/search with no --db. DB binding
    resolves every query to this project's DB; before the fix the
    example indexed ~/my-project and queried from the caller's cwd,
    which binding (correctly) refuses."""
    import sys
    from litecodegraph.cli import main as cli_main

    proj = tmp_path / "my-project"
    proj.mkdir()
    (proj / "utils.py").write_text(
        "def compress(text):\n    return ' '.join(text.split())\n\n"
        "def format_tokens(text):\n    return f'[{text}]'\n")
    (proj / "main.py").write_text(
        "from utils import compress, format_tokens\n\n"
        "def run_pipeline(text):\n"
        "    return format_tokens(compress(text))\n\n"
        "def main():\n    print(run_pipeline('hello world'))\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(proj)

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["codegraph", *argv])
        cli_main()
        return capsys.readouterr().out

    assert "Indexed 2 files" in run("index", ".")
    assert "Files: 2" in run("stats")
    blast = run("blast", "format_tokens", "--hops", "2")
    assert "run_pipeline" in blast and "main" in blast, blast
    show = run("show", "run_pipeline")
    assert "def run_pipeline" in show, show
    search = json.loads(run("search", "compress", "--json"))
    assert any(row["name"] == "compress"
               for row in search["results"]), search


def test_example_quickstart_runs(capsys):
    """examples/demo/quickstart.py is executed by the suite (the
    0.5.1 changelog claimed CI ran it; it did not)."""
    import runpy
    from pathlib import Path
    quickstart = (Path(__file__).resolve().parents[2]
                  / "examples" / "demo" / "quickstart.py")
    runpy.run_path(str(quickstart), run_name="__main__")
    out = capsys.readouterr().out
    assert "Indexed 2 files" in out, out
    assert "Blast radius of 'format_tokens'" in out, out
    assert "report" in out, out


# ── index integrity: atomic force, unreadable files, watch parity ───────────
# (Astra v2 C02/C03/C04 + show staleness C11)

def _symbol_names(db):
    conn = connect(db)
    names = {r[0] for r in conn.execute(
        "SELECT name FROM symbols WHERE kind='function'")}
    conn.close()
    return names


def _unreadable(monkeypatch, filename):
    """Make open() raise PermissionError for one filename only."""
    import builtins
    real_open = builtins.open

    def fake_open(path, *args, **kwargs):
        if str(path).endswith(filename):
            raise PermissionError(f"denied: {path}")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)


def test_force_rebuild_failure_preserves_prior_graph(tmp_path, monkeypatch):
    """C02: a force rebuild that blows up mid-extraction must leave
    the previous graph intact (it builds into a temp DB and only
    replaces on success)."""
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": "def alpha():\n    return 1\n"})
    conn.close()
    assert _symbol_names(db) == {"alpha"}

    def boom(*args, **kwargs):
        raise RuntimeError("extraction exploded")

    monkeypatch.setattr(
        "litecodegraph.core.extract_symbols_and_edges", boom)
    with pytest.raises(RuntimeError):
        index_project(str(proj), db, force=True)
    assert _symbol_names(db) == {"alpha"}
    leftovers = [p.name for p in tmp_path.iterdir()
                 if p.name.startswith(".codegraph-rebuild-")]
    assert leftovers == [], leftovers


def test_force_rebuild_unreadable_file_preserves_prior_graph(
        tmp_path, monkeypatch):
    """C02+C03: an incomplete force rebuild refuses to replace a
    prior index, and says why."""
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": "def alpha():\n    return 1\n"})
    conn.close()
    _unreadable(monkeypatch, "mod.py")
    with pytest.raises(OSError, match="previous index left untouched"):
        index_project(str(proj), db, force=True)
    monkeypatch.undo()
    assert _symbol_names(db) == {"alpha"}


def test_unreadable_changed_file_keeps_old_symbols_and_reports(
        tmp_path, monkeypatch):
    """C03: stage-before-purge — a changed file that cannot be read
    keeps its old symbols, and the result reports the failure
    instead of claiming success."""
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": "def alpha():\n    return 1\n",
        "other.py": "def other():\n    return 2\n"})
    conn.close()
    target = proj / "mod.py"
    target.write_text("def beta():\n    return 3\n")
    later = target.stat().st_mtime + 10
    os.utime(target, (later, later))
    _unreadable(monkeypatch, "mod.py")
    result = index_project(str(proj), db)  # incremental
    monkeypatch.undo()
    assert result["failed"] == ["mod.py"], result
    assert result["complete"] is False, result
    assert _symbol_names(db) == {"alpha", "other"}


def test_watch_same_mtime_same_size_edit_detected(tmp_path, monkeypatch):
    """C04: watch snapshots hash contents, so an edit that preserves
    both size and mtime is still detected (index parity)."""
    import time as _time
    proj = tmp_path / "proj"
    proj.mkdir()
    target = proj / "x.py"
    target.write_text("def alpha():\n    return 1\n")
    before = target.stat()
    db_path = str(tmp_path / "w.db")

    interval = 0.2

    def edit_during_poll(seconds):
        if seconds == interval:
            target.write_text("def omega():\n    return 1\n")
            os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))

    monkeypatch.setattr(_time, "sleep", edit_during_poll)
    reindexes = watch_project(str(proj), db_path=db_path, interval=interval,
                              once=True, quiet=True)
    assert reindexes == 1
    assert _symbol_names(db_path) == {"omega"}


def test_watch_config_file_change_triggers_reindex(tmp_path, monkeypatch):
    """C04: go.mod steers resolution, so watch must notice it
    changing even when no source file does."""
    import time as _time
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "x.py").write_text("def alpha():\n    return 1\n")
    go_mod = proj / "go.mod"
    go_mod.write_text("module demo\n")
    db_path = str(tmp_path / "w.db")

    interval = 0.2

    def edit_during_poll(seconds):
        if seconds == interval:
            go_mod.write_text("module demo\n\ngo 1.21\n")

    monkeypatch.setattr(_time, "sleep", edit_during_poll)
    reindexes = watch_project(str(proj), db_path=db_path, interval=interval,
                              once=True, quiet=True)
    assert reindexes == 1
    assert _symbol_names(db_path) == {"alpha"}


def test_show_withholds_stale_source(tmp_path):
    """C11: after the source changes without reindexing, show must
    not return lines from the stored range as if they were the
    symbol — it withholds source and flags stale."""
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": "def alpha():\n    return 1\n"})
    fresh = json.loads(query_show(conn, "alpha", as_json=True))
    assert fresh["stale"] is False and "def alpha" in _show_source(fresh)
    (proj / "mod.py").write_text(
        "# shifted\n# shifted\ndef alpha():\n    return 1\n")
    stale = json.loads(query_show(conn, "alpha", as_json=True))
    assert stale["stale"] is True, stale
    assert _show_source(stale) == "", stale
    assert "changed since indexing" in query_show(conn, "alpha")
    conn.close()


# ── PR A: trust boundary + docs honesty (Astra v3 D01-D04, S02-S04,
#    S07, N05, N06, N09) ────────────────────────────────────────────────────

def test_docs_do_not_promise_what_readme_qualified():
    """D01-D04: supporting docs/templates must not make
    an unqualified never-invents-an-edge promise, or promise
    force equivalence or single-pass indexing more strongly
    than the README, and MCP docs must not imply
    indexing binds later queries."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    docs = {name: (root / name).read_text() for name in (
        "README.md", "docs/faq.md", "docs/how-it-works.md",
        "docs/languages.md", "docs/mcp.md", "CONTRIBUTING.md",
        ".github/ISSUE_TEMPLATE/feature_request.yml",
        ".github/PULL_REQUEST_TEMPLATE.md")}
    for name, text in docs.items():
        assert "never fabricates an edge" not in text, name
        assert "single local pass" not in text, name
        assert "matches a `--force` rebuild" not in text, name
        assert "exactly as a force index would" not in text, name
    for name in ("docs/faq.md", "docs/how-it-works.md",
                 "docs/languages.md"):
        # Graph-integrity claim, qualified the same way everywhere:
        # endpoint-validated edges + unresolved stored separately,
        # unknown receivers never guessed, still not a proof.
        flat = " ".join(docs[name].split())
        assert "unresolved_edges" in flat, name
        assert "unique-name heuristic" not in flat, name
        assert "not proof" in flat, name
    assert "does **not** change the server's working" in docs["docs/mcp.md"]
    assert "your\nAI client controls" in docs["docs/faq.md"]
    # S02: the crafted-DB claim is qualified by how the DB was
    # chosen — explicit --db trusts the stored root (hash gate
    # only, and the hash is DB-controlled), so no unqualified
    # "cannot redirect" sentence may remain.
    changelog = " ".join((root / "CHANGELOG.md").read_text().split())
    how = " ".join(docs["docs/how-it-works.md"].split())
    faq = " ".join(docs["docs/faq.md"].split())
    assert "a crafted DB cannot redirect source reads" not in changelog
    assert "explicit `--db`" in how and "trusted as the" in how
    assert "only pass `--db` for a DB you trust" in how
    assert "Only pass `--db` for a DB you trust" in faq
    # N05: search JSON carries completeness like callers/blast.
    assert "`callers`/`blast`/`search` JSON carries `index_complete" in faq


def test_binding_checked_crafted_db_root_cannot_redirect_source_reads(
        tmp_path, monkeypatch):
    """S02: meta.project_root is DB-controlled.  A stored root that
    disagrees with the independently established binding, does not
    exist, or contradicts the default DB filename binding must not
    enable reading source from elsewhere; the legitimate root
    still reads fresh."""
    from litecodegraph.core import connect_readonly
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": "def alpha():\n    return 1\n"})
    secret_dir = tmp_path / "elsewhere"
    secret_dir.mkdir()
    (secret_dir / "secret.py").write_text(
        "def secret_fn():\n    return 'outside-the-project'\n")
    conn.execute(
        "UPDATE meta SET value = ? WHERE key = 'project_root'",
        (str(secret_dir),))
    conn.execute(
        "INSERT OR IGNORE INTO files (path) VALUES ('secret.py')")
    conn.execute(
        "INSERT OR REPLACE INTO symbols"
        " (id, name, kind, file, line_start, line_end)"
        " VALUES ('secret.py::secret_fn', 'secret_fn', 'function',"
        " 'secret.py', 1, 2)")
    conn.commit()
    shown = json.loads(query_show(
        conn, "secret_fn", as_json=True, expected_root=str(proj)))
    assert _show_source(shown) == "", shown
    assert shown["source_status"] == "outside_project", shown
    assert shown["stale"] is True, shown
    assert "outside-the-project" not in json.dumps(shown)

    # Nonexistent stored root: unverified, no caller-root fallback.
    conn.execute(
        "UPDATE meta SET value = ? WHERE key = 'project_root'",
        (str(tmp_path / "no-such-dir"),))
    conn.commit()
    shown = json.loads(query_show(conn, "alpha", as_json=True))
    assert _show_source(shown) == "" and shown["stale"] is True, shown
    assert shown["source_status"] == "unverified", shown

    # Restore the legitimate root: fresh source again.
    conn.execute(
        "UPDATE meta SET value = ? WHERE key = 'project_root'",
        (str(proj.resolve()),))
    conn.commit()
    conn.close()
    shown = json.loads(query_show(
        connect_readonly(db), "alpha", as_json=True,
        expected_root=str(proj)))
    assert shown["source_status"] == "fresh", shown
    assert "def alpha" in _show_source(shown), shown

    # A default-location DB whose filename hash contradicts its
    # stored root is not trusted for source reads.
    home = tmp_path / "home"
    cg_dir = home / ".codegraph"
    cg_dir.mkdir(parents=True)
    crafted = cg_dir / "proj-0000000000.db"
    shutil.copyfile(db, crafted)
    monkeypatch.setenv("HOME", str(home))
    conn = connect_readonly(str(crafted))
    shown = json.loads(query_show(conn, "alpha", as_json=True))
    conn.close()
    assert _show_source(shown) == "", shown
    assert shown["source_status"] == "outside_project", shown


def test_query_paths_are_read_only_and_reject_non_index_files(tmp_path):
    """S03: queries open the DB read-only — no schema creation or
    migration, byte-identical file afterwards — and a plain-text
    explicit DB errors on every read path, untouched.  A legacy
    DB without meta/FTS still answers, unmutated."""
    from litecodegraph.core import connect_readonly
    import litecodegraph.mcp as mcp

    proj, db, conn = _index_files(tmp_path, {
        "mod.py": "def alpha():\n    return 1\n"})
    conn.close()
    before = open(db, "rb").read()
    conn = connect_readonly(db)
    assert json.loads(query_stats(conn, as_json=True))["complete"] is True
    assert "alpha" in query_search(conn, "alpha")
    conn.close()
    assert "alpha" in export_graph(db, fmt="json")
    assert json.loads(diff_indexes(db, db, as_json=True))[
        "symbols"]["added"] == 0
    assert open(db, "rb").read() == before

    plain = tmp_path / "plain.db"
    plain.write_text("not a database\n")
    with pytest.raises(sqlite3.DatabaseError,
                       match="Not a litecodegraph database"):
        connect_readonly(str(plain))
    with pytest.raises(sqlite3.DatabaseError,
                       match="Not a litecodegraph database"):
        export_graph(str(plain), fmt="json")
    result, is_error = mcp._handle_tool(
        "codegraph_stats", {"db": str(plain)})
    assert is_error and "Not a litecodegraph database" in result
    assert plain.read_text() == "not a database\n"

    legacy = tmp_path / "legacy.db"
    raw = sqlite3.connect(str(legacy))
    raw.executescript(
        "CREATE TABLE files (path TEXT PRIMARY KEY);"
        "CREATE TABLE symbols (id TEXT PRIMARY KEY, name TEXT,"
        " kind TEXT, file TEXT, line_start INTEGER,"
        " line_end INTEGER);"
        "CREATE TABLE edges (from_id TEXT, to_id TEXT, kind TEXT);"
        "INSERT INTO files VALUES ('mod.py');"
        "INSERT INTO symbols VALUES ('mod.py::alpha', 'alpha',"
        " 'function', 'mod.py', 1, 2);")
    raw.commit()
    raw.close()
    before = open(legacy, "rb").read()
    conn = connect_readonly(str(legacy))
    stats = json.loads(query_stats(conn, as_json=True))
    assert stats["complete"] is None, stats
    assert stats["project_root"] is None, stats
    assert "alpha" in query_search(conn, "alpha")
    conn.close()
    assert open(legacy, "rb").read() == before


def test_symlinked_file_outside_root_not_indexed_inside_is(tmp_path):
    """S04: a file symlink resolving outside the project root is
    neither indexed nor read (reported in skipped_outside_root);
    a symlink resolving inside the root is indexed under the
    link's path; directory symlinks are never followed."""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "real.py").write_text("def alpha():\n    return 1\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text(
        "def omega():\n    return 'outside'\n")
    try:
        (proj / "link_out.py").symlink_to(outside / "secret.py")
        (proj / "link_in.py").symlink_to(proj / "real.py")
        (proj / "dir_link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not supported here")
    db = str(tmp_path / "t.db")
    result = index_project(str(proj), db, force=True)
    assert result["complete"] is True, result
    assert result["skipped_outside_root"] == ["link_out.py"], result
    conn = connect(db)
    ids = {r[0] for r in conn.execute("SELECT id FROM symbols")}
    conn.close()
    assert "real.py::alpha" in ids, ids
    assert "link_in.py::alpha" in ids, ids
    assert not any("omega" in i or "secret" in i for i in ids), ids


def test_force_refuses_to_overwrite_non_index_destination(tmp_path):
    """S07: --force (and incremental indexing) refuse a destination
    that exists but is not a litecodegraph DB; the file is left
    byte-for-byte untouched.  New and existing-DB destinations
    still work."""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "mod.py").write_text("def alpha():\n    return 1\n")
    dest = tmp_path / "notes.txt"
    dest.write_text("keep me\n")
    for force in (True, False):
        with pytest.raises(OSError,
                           match="not a litecodegraph database"):
            index_project(str(proj), str(dest), force=force)
        assert dest.read_text() == "keep me\n"
    fresh = str(tmp_path / "fresh.db")
    assert index_project(str(proj), fresh, force=True)["complete"]
    assert index_project(str(proj), fresh, force=True)["complete"]


def test_unreadable_go_mod_is_not_treated_as_absent(tmp_path, monkeypatch):
    """N06: an unreadable go.mod must not fall back to directory-
    suffix guessing (which would resolve demo/utils by suffix):
    the cross-package edge drops, indexing reports incomplete,
    completeness is persisted, and a later readable go.mod
    re-resolves cleanly."""
    proj = tmp_path / "proj"
    (proj / "utils").mkdir(parents=True)
    (proj / "go.mod").write_text("module demo\n\ngo 1.21\n")
    (proj / "utils" / "utils.go").write_text(
        "package utils\n\nfunc Compute(s string) int { return len(s) }\n")
    (proj / "main.go").write_text(
        "package main\n\n"
        'import "demo/utils"\n\n'
        'func main() { utils.Compute("x") }\n')
    db = str(tmp_path / "t.db")
    _unreadable(monkeypatch, "go.mod")
    result = index_project(str(proj), db, force=True)
    assert result["complete"] is False, result
    assert result["failed"] == ["go.mod"], result
    conn = connect(db)
    edges, ids = _edges_and_ids(conn)
    stats = json.loads(query_stats(conn, as_json=True))
    conn.close()
    assert "utils/utils.go::Compute" in ids, ids
    assert ("main.go::main", "utils/utils.go::Compute") not in edges, edges
    assert stats["complete"] is False and stats["failed"] == ["go.mod"]

    monkeypatch.undo()
    result = index_project(str(proj), db)
    assert result["complete"] is True, result
    conn = connect(db)
    edges, _ = _edges_and_ids(conn)
    conn.close()
    assert ("main.go::main", "utils/utils.go::Compute") in edges, edges


def test_deleted_source_reports_missing_not_fresh(tmp_path):
    """N09: a deleted source file reports stale=true with
    source_status=missing (never stale=false with empty source);
    a missing stored hash reports unverified."""
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": "def alpha():\n    return 1\n"})
    fresh = json.loads(query_show(conn, "alpha", as_json=True))
    assert fresh["stale"] is False, fresh
    assert fresh["source_status"] == "fresh", fresh
    (proj / "mod.py").unlink()
    shown = json.loads(query_show(conn, "alpha", as_json=True))
    assert shown["stale"] is True, shown
    assert shown["source_status"] == "missing", shown
    assert _show_source(shown) == "", shown
    assert "missing" in query_show(conn, "alpha")
    conn.close()

    (tmp_path / "second").mkdir()
    proj, db, conn = _index_files(tmp_path / "second", {
        "mod.py": "def alpha():\n    return 1\n"})
    conn.execute("UPDATE files SET hash = NULL")
    conn.commit()
    shown = json.loads(query_show(conn, "alpha", as_json=True))
    assert shown["stale"] is True, shown
    assert shown["source_status"] == "unverified", shown
    assert _show_source(shown) == "", shown
    conn.close()


def test_incompleteness_persisted_and_surfaced_in_stats_and_show(
        tmp_path, monkeypatch):
    """N05: incompleteness is persisted in DB meta, so later
    stats/show queries distinguish an incomplete graph from a
    complete one with no callers."""
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": "def alpha():\n    return 1\n",
        "other.py": "def other():\n    return 2\n"})
    conn.close()
    target = proj / "mod.py"
    target.write_text("def beta():\n    return 3\n")
    later = target.stat().st_mtime + 10
    os.utime(target, (later, later))
    _unreadable(monkeypatch, "mod.py")
    result = index_project(str(proj), db)
    monkeypatch.undo()
    assert result["complete"] is False, result

    conn = connect(db)
    stats = json.loads(query_stats(conn, as_json=True))
    assert stats["complete"] is False, stats
    assert stats["failed"] == ["mod.py"], stats
    assert "Index incomplete" in query_stats(conn)
    shown = json.loads(query_show(conn, "alpha", as_json=True))
    assert shown["index_complete"] is False, shown
    assert shown["index_failed"] == ["mod.py"], shown
    conn.close()


def test_cli_incomplete_index_exits_nonzero(tmp_path, monkeypatch, capsys):
    """N05: the CLI prints the incomplete result (JSON included)
    and exits nonzero instead of reporting success."""
    import sys
    from litecodegraph.cli import main as cli_main
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": "def alpha():\n    return 1\n"})
    conn.close()
    target = proj / "mod.py"
    target.write_text("def beta():\n    return 3\n")
    later = target.stat().st_mtime + 10
    os.utime(target, (later, later))
    _unreadable(monkeypatch, "mod.py")
    monkeypatch.setattr(sys, "argv", [
        "codegraph", "index", str(proj), "--db", db, "--json"])
    with pytest.raises(SystemExit) as excinfo:
        cli_main()
    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["complete"] is False
    assert "incomplete" in captured.err


def test_mcp_incomplete_index_is_error(tmp_path, monkeypatch):
    """N05: MCP codegraph_index returns isError for an incomplete
    index (payload still carries failed/complete), and success
    for a complete one."""
    import litecodegraph.mcp as mcp
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": "def alpha():\n    return 1\n"})
    conn.close()
    result, is_error = mcp._handle_tool(
        "codegraph_index", {"path": str(proj), "db": db})
    assert is_error is False, result
    target = proj / "mod.py"
    target.write_text("def beta():\n    return 3\n")
    later = target.stat().st_mtime + 10
    os.utime(target, (later, later))
    _unreadable(monkeypatch, "mod.py")
    result, is_error = mcp._handle_tool(
        "codegraph_index", {"path": str(proj), "db": db})
    assert is_error is True, result
    payload = json.loads(result)
    assert payload["complete"] is False, payload
    assert payload["failed"] == ["mod.py"], payload


def test_explicit_db_crafted_root_is_trusted_subject_to_hash_gate(
        tmp_path, monkeypatch, capsys):
    """S02 chosen policy, documented: an explicit --db at a custom
    path is the caller's own choice, so its stored root is trusted
    subject to containment + the indexed-hash gate.  A crafted DB
    that sets root and hash consistently therefore CAN direct
    `show` at source under that root (the hash is DB-controlled);
    the same DB auto-bound (expected_root set) is refused, and a
    hash mismatch still withholds the source."""
    import hashlib
    import sys
    from litecodegraph.cli import main as cli_main
    from litecodegraph.core import connect_readonly
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": "def alpha():\n    return 1\n"})
    secret_dir = tmp_path / "elsewhere"
    secret_dir.mkdir()
    secret_text = "def secret_fn():\n    return 'outside-the-project'\n"
    (secret_dir / "secret.py").write_text(secret_text)
    conn.execute(
        "UPDATE meta SET value = ? WHERE key = 'project_root'",
        (str(secret_dir),))
    conn.execute(
        "INSERT OR IGNORE INTO files (path) VALUES ('secret.py')")
    conn.execute(
        "INSERT OR REPLACE INTO symbols"
        " (id, name, kind, file, line_start, line_end)"
        " VALUES ('secret.py::secret_fn', 'secret_fn', 'function',"
        " 'secret.py', 1, 2)")
    conn.execute(
        "INSERT INTO files (path, hash) VALUES (?, ?) "
        "ON CONFLICT(path) DO UPDATE SET hash = excluded.hash",
        ("secret.py",
         hashlib.md5(secret_text.encode("utf-8")).hexdigest()))
    conn.commit()
    conn.close()

    # Explicit --db from outside the project: trusted root +
    # containment + matching (DB-supplied) hash => source shown.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [
        "codegraph", "show", "secret_fn", "--db", db, "--json"])
    cli_main()
    shown = json.loads(capsys.readouterr().out)
    assert shown["source_status"] == "fresh", shown
    assert "outside-the-project" in _show_source(shown), shown

    # The same crafted DB under an independently established
    # binding is refused: the stored root disagrees with it.
    shown = json.loads(query_show(
        connect_readonly(db), "secret_fn", as_json=True,
        expected_root=str(proj)))
    assert _show_source(shown) == "", shown
    assert shown["source_status"] == "outside_project", shown

    # The hash gate still applies to the explicit flow: a stored
    # hash that does not match the file withholds the source.
    conn = connect(db)
    conn.execute(
        "UPDATE files SET hash = ? WHERE path = 'secret.py'",
        ("0" * 32,))
    conn.commit()
    conn.close()
    shown = json.loads(query_show(
        connect_readonly(db), "secret_fn", as_json=True))
    assert _show_source(shown) == "", shown
    assert shown["source_status"] == "modified", shown


def test_incompleteness_surfaced_in_callers_blast_and_search(
        tmp_path, monkeypatch, capsys):
    """N05: callers/blast/search must not silently answer from a
    partial graph.  Their JSON carries
    index_complete/index_failed; text renderings (CLI text and
    MCP, which returns the same text) carry a warning line."""
    import sys
    import litecodegraph.mcp as mcp
    from litecodegraph.cli import main as cli_main
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": "def alpha():\n    return 1\n",
        "other.py": "from mod import alpha\n\n"
                    "def beta():\n    return alpha()\n"})
    # Complete index: fields say so, no warning anywhere.
    callers = json.loads(query_callers(conn, "alpha", as_json=True))
    assert callers["index_complete"] is True, callers
    assert callers["index_failed"] == [], callers
    assert "Warning" not in query_callers(conn, "alpha")
    assert "Warning" not in query_search(conn, "alpha")
    conn.close()

    target = proj / "mod.py"
    target.write_text("def alpha():\n    return 2\n")
    later = target.stat().st_mtime + 10
    os.utime(target, (later, later))
    _unreadable(monkeypatch, "mod.py")
    result = index_project(str(proj), db)
    monkeypatch.undo()
    assert result["complete"] is False, result

    conn = connect(db)
    callers = json.loads(query_callers(conn, "alpha", as_json=True))
    assert callers["index_complete"] is False, callers
    assert callers["index_failed"] == ["mod.py"], callers
    assert "index is incomplete" in query_callers(conn, "alpha")
    missing = json.loads(query_callers(conn, "nope", as_json=True))
    assert missing["index_complete"] is False, missing
    blast = json.loads(query_blast(conn, "alpha", as_json=True))
    assert blast["index_complete"] is False, blast
    assert blast["index_failed"] == ["mod.py"], blast
    assert "index is incomplete" in query_blast(conn, "alpha")
    assert "index is incomplete" in query_search(conn, "alpha")
    assert "index is incomplete" in query_search(conn, "mod.alpha")
    assert "index is incomplete" in query_search(conn, "zzzz")
    search_json = json.loads(query_search(conn, "alpha", as_json=True))
    assert search_json["index_complete"] is False, search_json
    assert search_json["index_failed"] == ["mod.py"], search_json
    assert any(row["name"] == "alpha" for row in search_json["results"])
    conn.close()

    # CLI search --json: completeness rides in the payload.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [
        "codegraph", "search", "alpha", "--db", db, "--json"])
    cli_main()
    captured = capsys.readouterr()
    assert json.loads(captured.out)["index_complete"] is False, captured.out
    assert captured.err == "", captured.err

    # MCP search/callers/blast return the text rendering, warning
    # included, and still answer (not isError).
    for tool, args in (
            ("codegraph_search", {"query": "alpha", "db": db}),
            ("codegraph_callers", {"symbol": "alpha", "db": db}),
            ("codegraph_blast", {"target": "alpha", "db": db})):
        text, is_error = mcp._handle_tool(tool, args)
        assert is_error is False, (tool, text)
        assert "index is incomplete" in text, (tool, text)


def test_hash_lookup_accepts_either_absolute_or_relative_row(tmp_path):
    """Hash verification accepts a match from either the absolute
    or the root-relative files row: when both rows exist and
    disagree, the verdict must not depend on set-iteration order.
    Both rows wrong still reports modified."""
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": "def alpha():\n    return 1\n"})
    abs_path = str((proj / "mod.py").resolve())
    correct = conn.execute(
        "SELECT hash FROM files WHERE path = 'mod.py'").fetchone()[0]
    wrong = "0" * 32
    assert correct != wrong
    # Symbol recorded with an absolute in-project path.
    conn.execute("INSERT OR IGNORE INTO files (path) VALUES (?)",
                 (abs_path,))
    conn.execute("UPDATE symbols SET file = ? WHERE id = 'mod.py::alpha'",
                 (abs_path,))
    for rel_hash, abs_hash, status in (
            (correct, wrong, "fresh"),
            (wrong, correct, "fresh"),
            (wrong, wrong, "modified")):
        conn.execute("UPDATE files SET hash = ? WHERE path = 'mod.py'",
                     (rel_hash,))
        conn.execute(
            "INSERT INTO files (path, hash) VALUES (?, ?) "
            "ON CONFLICT(path) DO UPDATE SET hash = excluded.hash",
            (abs_path, abs_hash))
        conn.commit()
        shown = json.loads(query_show(conn, "alpha", as_json=True))
        assert shown["source_status"] == status, shown
        assert ("def alpha" in _show_source(shown)) is (status == "fresh")
    # Symbol recorded relative, only the absolute row correct.
    conn.execute("UPDATE symbols SET file = 'mod.py' "
                 "WHERE id = 'mod.py::alpha'")
    conn.execute("UPDATE files SET hash = ? WHERE path = 'mod.py'",
                 (wrong,))
    conn.execute("UPDATE files SET hash = ? WHERE path = ?",
                 (correct, abs_path))
    conn.commit()
    shown = json.loads(query_show(conn, "alpha", as_json=True))
    assert shown["source_status"] == "fresh", shown
    conn.close()


# ── graph integrity (PR B): owner_file, unresolved, FKs ─────────────────────

def _unresolved(conn):
    return {(r[0], r[1], r[2], r[3], r[4]) for r in conn.execute(
        "SELECT from_id, raw_target, kind, reason, owner_file "
        "FROM unresolved_edges")}


def _all_edges(conn):
    return {(r[0], r[1], r[2], r[3]) for r in conn.execute(
        "SELECT from_id, to_id, kind, owner_file FROM edges")}


def _assert_no_dangling(conn):
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    dangling = conn.execute(
        "SELECT COUNT(*) FROM edges e "
        "LEFT JOIN symbols f ON f.id = e.from_id "
        "LEFT JOIN symbols t ON t.id = e.to_id "
        "WHERE f.id IS NULL OR t.id IS NULL").fetchone()[0]
    assert dangling == 0


def test_dangling_candidates_land_in_unresolved_not_edges(tmp_path):
    """C01/G02: a JS default-import rename resolves through the
    target's export table (never a dangling phantom alias edge),
    and a Python missing-module import is stored unresolved
    with its reason; stats/export surface unresolved rows
    separately."""
    from litecodegraph.core import export_graph
    proj, db, conn = _index_files(tmp_path, {
        "math.js": "export default function calculate(x) "
                   "{ return x * 2; }\n",
        "app.js": ("import transform from \"./math.js\";\n"
                   "export function run() { return transform(5); }\n"),
        "main.py": ("from missing_module import calculate\n\n"
                    "def run():\n    return calculate(5)\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    stats = json.loads(query_stats(conn, as_json=True))
    _assert_no_dangling(conn)
    conn.close()
    assert not any(to in ("math.js::transform",
                          "missing_module.py::calculate")
                   for _f, to, _k, _o in edges), edges
    assert ("app.js::run", "math.js::calculate", "calls",
            "app.js") in edges, edges
    assert ("main.py::run", "missing_module.py::calculate", "calls",
            "missing_module", "main.py") in unresolved, unresolved
    assert stats["unresolved"] == len(unresolved) >= 1, stats
    assert stats["unresolved_reasons"]["missing_module"] >= 1
    exported = json.loads(export_graph(db, fmt="json"))
    assert exported["unresolved_edges"], exported
    assert all("owner_file" in e for e in exported["edges"])
    assert not any(e["to"] == "math.js::transform"
                   for e in exported["edges"])


def test_unknown_receiver_unique_name_is_not_guessed(tmp_path):
    """G08/C09 all paths: a unique same-named method does not
    attribute an unknown-receiver call in Python, JS, Go, or
    Rust; known receivers (constructor assignment, typed
    parameter, Go receiver var) still resolve."""
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": (
            "class LocalClient:\n"
            "    def send(self):\n        return 1\n\n"
            "def dispatch(client):\n"
            "    client.send()\n"
            "    send()\n"
            "    known = LocalClient()\n"
            "    known.send()\n"
            "    known = make_client()\n"
            "    known.send()\n"),
        "app.js": (
            "class LocalClient { send() { return 1; } }\n"
            "function dispatch(client) {\n"
            "  client.send();\n"
            "  send();\n"
            "  const known = new LocalClient();\n"
            "  known.send();\n"
            "}\n"),
        "main.go": (
            "package main\n\n"
            "type Handler struct{}\n\n"
            "func (h Handler) Serve() {}\n\n"
            "func dispatch(x interface{ Serve() }) { x.Serve() }\n\n"
            "func typed(h Handler) { h.Serve() }\n\n"
            "func make() { h := Handler{}; h.Serve() }\n"),
        "lib.rs": (
            "struct Worker;\n"
            "impl Worker { fn run(&self) -> i32 { 1 } }\n"
            "struct Other;\n"
            "fn dispatch(o: &Other) { o.run(); }\n"
            "fn typed(w: &Worker) { w.run(); }\n"
            "fn make() { let w = Worker; w.run(); }\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    # Unknown receivers: unresolved, no guessed edge.
    for frm, raw, owner in (
            ("mod.py::dispatch", "client.send", "mod.py"),
            ("app.js::dispatch", "client.send", "app.js"),
            ("main.go::dispatch", "x.Serve", "main.go")):

        assert (frm, raw, "calls", "unknown_receiver",
                owner) in unresolved, unresolved
    # Bare calls cannot invoke a method, even a unique one.
    assert ("mod.py::dispatch", "send", "calls", "missing_symbol",
            "mod.py") in unresolved, unresolved
    assert ("app.js::dispatch", "send", "calls", "missing_symbol",
            "app.js") in unresolved, unresolved
    # Typed Rust receiver of a type without the method: missing,
    # not unknown and not guessed to Worker's run.
    assert ("lib.rs::dispatch", "o.run", "calls", "missing_symbol",
            "lib.rs") in unresolved, unresolved
    # Known receivers resolve (exactly the constructor/typed ones).
    assert ("mod.py::dispatch", "mod.py::LocalClient.send",
            "calls", "mod.py") in edges, edges
    assert ("app.js::dispatch", "app.js::LocalClient.send",
            "calls", "app.js") in edges, edges
    assert ("main.go::typed", "main.go::Handler::Serve",
            "calls", "main.go") in edges, edges
    assert ("main.go::make", "main.go::Handler::Serve",
            "calls", "main.go") in edges, edges
    assert ("lib.rs::typed", "lib.rs::Worker::run",
            "calls", "lib.rs") in edges, edges
    assert ("lib.rs::make", "lib.rs::Worker::run",
            "calls", "lib.rs") in edges, edges
    # Reassignment to an unknown value invalidates Python evidence:
    # the second known.send() is unresolved, not an extra edge
    # (edge set dedupes, so the unresolved row is the proof).
    assert ("mod.py::dispatch", "known.send", "calls",
            "unknown_receiver", "mod.py") in unresolved, unresolved


def test_module_sentinel_does_not_collide_with_def_file(tmp_path):
    """G07: def file() and the synthetic module node coexist;
    file() calls edge to the real function, blast by file path
    targets @module, and search finds the real function."""
    proj, db, conn = _index_files(tmp_path, {
        "mod.py": ("def file():\n    return 42\n\n"
                   "def run():\n    return file()\n\n"
                   "helper_value = file()\n"),
    })
    ids = {r[0] for r in conn.execute("SELECT id FROM symbols")}
    edges = _all_edges(conn)
    blast = json.loads(query_blast(conn, "mod.py", as_json=True))
    search = query_search(conn, "file")
    show = json.loads(query_show(conn, "file", as_json=True))
    _assert_no_dangling(conn)
    conn.close()
    assert "mod.py::file" in ids and "mod.py::@module" in ids, ids
    assert ("mod.py::run", "mod.py::file", "calls",
            "mod.py") in edges, edges
    assert ("mod.py::@module", "mod.py::file", "calls",
            "mod.py") in edges, edges
    assert blast["target"] == "mod.py::@module", blast
    assert "mod.py::file" in search or "file" in search
    assert show["symbol"] == "mod.py::file", show


def test_rust_generic_trait_impls_keep_distinct_methods(tmp_path):
    proj, db, conn = _index_files(tmp_path, {
        "lib.rs": (
            "struct Widget;\n"
            "trait Convert<T> { fn get(&self) -> T; fn run(&self) -> T; }\n"
            "impl Convert<u8> for Widget {\n"
            "    fn get(&self) -> u8 { 8 }\n"
            "    fn run(&self) -> u8 { self.get() }\n"
            "}\n"
            "impl Convert<u16> for Widget {\n"
            "    fn get(&self) -> u16 { 16 }\n"
            "    fn run(&self) -> u16 { self.get() }\n"
            "}\n"),
    })
    methods = dict(conn.execute("SELECT id, line_start FROM symbols WHERE kind='method'"))
    edges = _all_edges(conn)
    assert ("lib.rs::Widget", "lib.rs::Convert", "implements", "lib.rs") in edges
    for bits, line in [(8, 4), (16, 8)]:
        prefix = f"lib.rs::<Widget as Convert<u{bits}>>::"
        assert methods[prefix + "get"] == line
        assert methods[prefix + "run"] == line + 1
        assert (prefix + "run", prefix + "get", "calls", "lib.rs") in edges
        shown = json.loads(query_show(conn, prefix + "get", as_json=True))
        assert f"-> u{bits}" in _show_source(shown)
        assert prefix + "get" in query_explore(conn, prefix + "run", as_json=True)
        assert prefix + "run" in query_blast(conn, prefix + "get", as_json=True)
    _assert_no_dangling(conn)
    conn.execute("UPDATE meta SET value='4' WHERE key='id_version'")
    conn.commit()
    conn.close()
    assert index_project(str(proj), db)["indexed"] == 1
    assert index_project(str(proj), db)["indexed"] == 0


def test_rust_generic_self_types_keep_stable_method_ids(tmp_path):
    proj, db, conn = _index_files(tmp_path, {
        "lib.rs": (
            "struct Pair<T>(T);\n"
            "trait Convert<T> { fn get(&self) -> T; fn run(&self) -> T; }\n"
            "impl Convert< /* result */ u8 > for Pair< u8 > {\n"
            "    fn get(&self) -> u8 { 8 }\n"
            "    fn run(&self) -> u8 { self.get() }\n"
            "}\n"
            "impl Convert<u8> for Pair</* input */ u16> {\n"
            "    fn get(&self) -> u8 { 16 }\n"
            "    fn run(&self) -> u8 { Self::get(self) }\n"
            "}\n"),
    })
    methods = dict(conn.execute("SELECT id, line_start FROM symbols WHERE kind='method'"))
    edges = _all_edges(conn)
    for bits, line in [(8, 4), (16, 8)]:
        prefix = f"lib.rs::<Pair<u{bits}> as Convert<u8>>::"
        assert methods[prefix + "get"] == line
        assert (prefix + "run", prefix + "get", "calls", "lib.rs") in edges
    _assert_no_dangling(conn)
    conn.close()

    source = proj / "lib.rs"
    source.write_text(source.read_text().replace("< /* result */ u8 >", "<u8>")
                      .replace("< u8 >", "<u8>").replace("/* input */ ", ""))
    assert index_project(str(proj), db)["indexed"] == 1
    conn = connect(db)
    assert dict(conn.execute(
        "SELECT id, line_start FROM symbols WHERE kind='method'")) == methods
    assert _all_edges(conn) == edges
    conn.close()


def test_rust_trait_qualified_ids_and_trait_aware_self(tmp_path):
    """G06: two traits' run() for one type are distinct symbols;
    self.run() inside one trait impl resolves to that trait,
    inherent stays separate, and an unknown receiver with two
    trait candidates is ambiguous, never merged/guessed."""
    proj, db, conn = _index_files(tmp_path, {
        "lib.rs": (
            "struct Worker;\n"
            "trait Start { fn run(&self) -> i32; "
            "fn go(&self) -> i32 { self.run() } }\n"
            "trait Finish { fn run(&self) -> i32; }\n"
            "impl Start for Worker {\n"
            "    fn run(&self) -> i32 { self.helper() }\n"
            "}\n"
            "impl Finish for Worker {\n"
            "    fn run(&self) -> i32 { 2 }\n"
            "}\n"
            "impl Worker {\n"
            "    fn helper(&self) -> i32 { 3 }\n"
            "    fn run(&self) -> i32 { 4 }\n"
            "}\n"
            "fn dispatch(w: &Worker) { w.run(); }\n"),
    })
    ids = {r[0] for r in conn.execute("SELECT id FROM symbols")}
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert "lib.rs::<Worker as Start>::run" in ids, ids
    assert "lib.rs::<Worker as Finish>::run" in ids, ids
    assert "lib.rs::Worker::run" in ids, ids  # inherent, separate
    # Trait default method self.run() -> the trait's own run.
    assert ("lib.rs::Start::go", "lib.rs::Start::run",
            "calls", "lib.rs") in edges, edges
    # self.helper() inside impl Start -> inherent helper.
    assert ("lib.rs::<Worker as Start>::run",
            "lib.rs::Worker::helper", "calls", "lib.rs") in edges, edges
    # Typed receiver, three eligible run() definitions: ambiguous.
    assert ("lib.rs::dispatch", "w.run", "calls",
            "ambiguous_symbol", "lib.rs") in unresolved, unresolved
    assert not any(f == "lib.rs::dispatch" for f, _t, _k, _o in edges)


def test_rust_implements_owner_file_drives_purge(tmp_path):
    """G01: an implements edge declared in a third file is owned
    by that file.  Reindexing the type file does not purge it;
    deleting the impl file removes it; deleting the trait file
    demotes it to unresolved instead of silently dropping it."""
    proj, db, conn = _index_files(tmp_path, {
        "src/lib.rs": "pub mod types;\npub mod traits;\npub mod impls;\n",
        "src/types.rs": ("pub struct Worker;\n"
                         "impl Worker { pub fn helper(&self) "
                         "-> i32 { 3 } }\n"),
        "src/traits.rs": "pub trait Start { fn run(&self) -> i32; }\n",
        "src/impls.rs": ("use crate::traits::Start;\n"
                         "use crate::types::Worker;\n"
                         "impl Start for Worker {\n"
                         "    fn run(&self) -> i32 "
                         "{ self.helper() }\n}\n"),
    })
    edges = _all_edges(conn)
    conn.close()
    assert ("src/types.rs::Worker", "src/traits.rs::Start",
            "implements", "src/impls.rs") in edges, edges

    # Reindex only the type file (impls not invalidated: clear its
    # stored deps) — the impl-owned edge must survive the purge
    # of types.rs symbols.
    conn = connect(db)
    conn.execute("UPDATE meta SET value = '[]' "
                 "WHERE key = 'deps:src/impls.rs'")
    conn.commit(); conn.close()
    (proj / "src/types.rs").write_text(
        "pub struct Worker;\n"
        "impl Worker { pub fn helper(&self) -> i32 { 4 } }\n")
    index_project(str(proj), db)
    conn = connect(db)
    edges = _all_edges(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert ("src/types.rs::Worker", "src/traits.rs::Start",
            "implements", "src/impls.rs") in edges, edges

    # Deleting the trait file demotes, owned by the impl file.
    os.unlink(proj / "src/traits.rs")
    index_project(str(proj), db)
    conn = connect(db)
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert not any(k == "implements" for _f, _t, k, _o in edges)
    assert ("src/types.rs::Worker", "src/traits.rs::Start",
            "implements", "missing_module",
            "src/impls.rs") in unresolved, unresolved

    # Recreating the trait promotes/resolves it again.
    (proj / "src/traits.rs").write_text(
        "pub trait Start { fn run(&self) -> i32; }\n")
    index_project(str(proj), db)
    conn = connect(db)
    assert ("src/types.rs::Worker", "src/traits.rs::Start",
            "implements", "src/impls.rs") in _all_edges(conn)
    conn.close()

    # Deleting the impl file removes its owned edge; the type and
    # trait symbols (other files' facts) remain.
    os.unlink(proj / "src/impls.rs")
    index_project(str(proj), db)
    conn = connect(db)
    edges = _all_edges(conn)
    ids = {r[0] for r in conn.execute("SELECT id FROM symbols")}
    _assert_no_dangling(conn)
    conn.close()
    assert not any(k == "implements" for _f, _t, k, _o in edges)
    assert "src/types.rs::Worker" in ids
    assert "src/traits.rs::Start" in ids


def test_incoming_edge_survives_target_reindex_as_unresolved(tmp_path):
    """Deleting/renaming a target symbol demotes other owners'
    incoming edges to unresolved (owner preserved) instead of
    cascade-deleting them; recreating the target promotes."""
    proj, db, conn = _index_files(tmp_path, {
        "lib.py": "def helper():\n    return 1\n",
        "app.py": ("from lib import helper\n\n"
                   "def run():\n    return helper()\n"),
    })
    assert ("app.py::run", "lib.py::helper", "calls",
            "app.py") in _all_edges(conn)
    # Prevent app.py invalidation so the sweep, not re-extraction,
    # is what handles the vanished target.
    conn.execute("UPDATE meta SET value = '[]' "
                 "WHERE key = 'deps:app.py'")
    conn.commit(); conn.close()
    (proj / "lib.py").write_text("def renamed():\n    return 1\n")
    index_project(str(proj), db)
    conn = connect(db)
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert not any(t == "lib.py::helper" for _f, t, _k, _o in edges)
    assert ("app.py::run", "lib.py::helper", "calls",
            "missing_symbol", "app.py") in unresolved, unresolved
    (proj / "lib.py").write_text("def helper():\n    return 2\n")
    index_project(str(proj), db)
    conn = connect(db)
    assert ("app.py::run", "lib.py::helper", "calls",
            "app.py") in _all_edges(conn)
    assert not any(raw == "lib.py::helper"
                   for _f, raw, _k, _r, _o in _unresolved(conn))
    conn.close()


def _legacy_v052_db(path, project_root):
    """A v0.5.2-schema DB: no owner_file/unresolved/FKs, ::file
    sentinel, dangling edges, id_version 2."""
    raw = sqlite3.connect(path)
    raw.executescript("""
CREATE TABLE files (path TEXT PRIMARY KEY, language TEXT,
    mtime REAL, size INTEGER, hash TEXT);
CREATE TABLE symbols (id TEXT PRIMARY KEY, name TEXT, kind TEXT,
    file TEXT, line_start INTEGER, line_end INTEGER);
CREATE TABLE edges (from_id TEXT, to_id TEXT, kind TEXT,
    PRIMARY KEY (from_id, to_id, kind));
CREATE INDEX idx_edges_to ON edges(to_id);
CREATE INDEX idx_edges_from ON edges(from_id);
CREATE INDEX idx_sym_name ON symbols(name);
CREATE INDEX idx_sym_file ON symbols(file);
CREATE VIRTUAL TABLE symbols_fts USING fts5(name, file, kind);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
""")
    raw.executemany("INSERT INTO files VALUES (?,?,?,?,?)", [
        ("mod.py", "python", 1.0, 10, "h1"),
        ("app.py", "python", 1.0, 10, "h2"),
        ("lib.rs", "rust", 1.0, 10, "h3"),
    ])
    raw.executemany("INSERT INTO symbols VALUES (?,?,?,?,?,?)", [
        ("mod.py::file", "file", "file", "mod.py", 1, 3),
        ("mod.py::run", "run", "function", "mod.py", 1, 2),
        ("app.py::main", "main", "function", "app.py", 1, 2),
        ("lib.rs::Worker", "Worker", "struct", "lib.rs", 1, 1),
        ("lib.rs::Start", "Start", "trait", "lib.rs", 1, 1),
    ])
    raw.executemany("INSERT INTO edges VALUES (?,?,?)", [
        ("app.py::main", "mod.py::run", "calls"),
        ("app.py::main", "mod.py::file", "calls"),
        ("app.py::main", "missing.py::gone", "calls"),
        ("app.py::main", "app.py::missing", "calls"),
        ("lib.rs::Worker", "lib.rs::Start", "implements"),
        ("ghost.py::x", "mod.py::run", "calls"),
    ])
    raw.executemany("INSERT INTO meta VALUES (?,?)", [
        ("id_version", "2"), ("project_root", project_root),
        ("index_complete", "1"), ("index_failed", "[]"),
    ])
    raw.execute("INSERT INTO symbols_fts(rowid, name, file, kind) "
                "SELECT rowid, name, file, kind FROM symbols")
    raw.commit(); raw.close()


def test_v052_db_migrates_atomically_preserving_valid_rows(tmp_path):
    """FK rebuild migration: valid data preserved, sentinel
    renamed, dangling legacy edges moved to unresolved with
    reasons, ownerless edge dropped+counted, FK check passes,
    migration idempotent; a forced failure rolls back."""
    db = str(tmp_path / "legacy.db")
    _legacy_v052_db(db, str(tmp_path))
    conn = connect(db)
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    ids = {r[0] for r in conn.execute("SELECT id FROM symbols")}
    meta = dict(conn.execute("SELECT key, value FROM meta"))
    _assert_no_dangling(conn)
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn.close()
    assert "mod.py::@module" in ids and "mod.py::file" not in ids
    assert ("app.py::main", "mod.py::run", "calls",
            "app.py") in edges, edges
    assert ("app.py::main", "mod.py::@module", "calls",
            "app.py") in edges, edges
    assert ("lib.rs::Worker", "lib.rs::Start", "implements",
            "lib.rs") in edges, edges
    assert ("app.py::main", "missing.py::gone", "calls",
            "missing_module", "app.py") in unresolved, unresolved
    assert ("app.py::main", "app.py::missing", "calls",
            "missing_symbol", "app.py") in unresolved, unresolved
    assert meta["migration_dropped_edges"] == "1", meta
    assert meta["project_root"] == str(tmp_path)
    # Idempotent: second connect does not re-migrate or lose rows.
    conn = connect(db)
    assert _all_edges(conn) == edges
    assert _unresolved(conn) == unresolved
    _assert_no_dangling(conn)
    conn.close()

    # Atomicity: a trigger aborting the migration's meta insert
    # leaves the legacy DB untouched.
    db2 = str(tmp_path / "legacy2.db")
    _legacy_v052_db(db2, str(tmp_path))
    raw = sqlite3.connect(db2)
    raw.execute(
        "CREATE TRIGGER boom BEFORE INSERT ON meta "
        "WHEN NEW.key = 'migration_dropped_edges' "
        "BEGIN SELECT RAISE(ABORT, 'boom'); END")
    raw.commit(); raw.close()
    with pytest.raises(sqlite3.Error):
        connect(db2)
    raw = sqlite3.connect(db2)
    cols = {r[1] for r in raw.execute("PRAGMA table_info(edges)")}
    assert "owner_file" not in cols
    assert raw.execute("SELECT COUNT(*) FROM edges").fetchone()[0] == 6
    assert raw.execute(
        "SELECT COUNT(*) FROM symbols WHERE id = 'mod.py::file'"
    ).fetchone()[0] == 1
    raw.close()


def test_v052_db_index_upgrade_rebuilds_to_current_ids(tmp_path):
    """Indexing a v0.5.2 DB upgrades it (ID scheme 3 force
    rebuild): FK-clean, @module sentinel, dangling source
    references unresolved rather than edges."""
    proj = tmp_path / "proj"; proj.mkdir()
    (proj / "mod.py").write_text("def run():\n    return 1\n")
    (proj / "app.py").write_text(
        "from mod import run\nfrom missing import gone\n\n"
        "def main():\n    run()\n    return gone()\n")
    db = str(tmp_path / "legacy.db")
    _legacy_v052_db(db, str(proj.resolve()))
    result = index_project(str(proj), db)
    conn = connect(db)
    ids = {r[0] for r in conn.execute("SELECT id FROM symbols")}
    unresolved = _unresolved(conn)
    version = conn.execute(
        "SELECT value FROM meta WHERE key = 'id_version'"
    ).fetchone()[0]
    _assert_no_dangling(conn)
    conn.close()
    assert version == ID_VERSION
    assert "mod.py::@module" in ids and "mod.py::file" not in ids
    assert ("app.py::main", "missing.py::gone", "calls",
            "missing_module", "app.py") in unresolved, unresolved
    assert result["unresolved"] >= 1


def test_foreign_keys_enforced_without_cascade_destroying_incoming(
        tmp_path):
    """Endpoint FKs are deferred NO ACTION: a dangling insert
    fails at commit; deleting a target file does not cascade
    away another owner's incoming edge (commit fails instead);
    deleting the owner file cascades only its own facts."""
    proj, db, conn = _index_files(tmp_path, {
        "lib.py": "def helper():\n    return 1\n",
        "app.py": ("from lib import helper\n\n"
                   "def run():\n    return helper()\n"),
    })
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO edges VALUES "
            "('app.py::run', 'lib.py::nope', 'calls', 'app.py')")
        conn.commit()
    conn.rollback()
    # Deleting the target file: its symbols cascade, but the
    # app-owned incoming edge is not cascade-deleted — the
    # deferred FK makes the commit fail, edge still present.
    conn.execute("DELETE FROM files WHERE path = 'lib.py'")
    assert conn.execute(
        "SELECT COUNT(*) FROM edges WHERE owner_file = 'app.py'"
    ).fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        conn.commit()
    conn.rollback()
    # Deleting the owner file cascades its own edge; lib facts stay.
    conn.execute("DELETE FROM files WHERE path = 'app.py'")
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM symbols WHERE file = 'lib.py'"
    ).fetchone()[0] > 0
    _assert_no_dangling(conn)
    conn.close()


def test_go_external_and_ambiguous_package_unresolved(tmp_path):
    """Go placeholder failures carry reasons: stdlib external,
    duplicate package definitions ambiguous, missing package
    member missing_symbol — none stored as edges."""
    proj, db, conn = _index_files(tmp_path, {
        "go.mod": "module example.com/demo\n",
        "main.go": (
            "package main\n\n"
            "import (\n    \"fmt\"\n"
            "    utils \"example.com/demo/utils\"\n)\n\n"
            "func main() {\n"
            "    fmt.Println(utils.Compute())\n"
            "    utils.Missing()\n"
            "}\n"),
        "utils/a.go": "package utils\n\nfunc Compute() int { return 1 }\n",
        "utils/b.go": "package utils\n\nfunc Compute() int { return 2 }\n",
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert ("main.go::main", "fmt::Println", "calls", "external",
            "main.go") in unresolved, unresolved
    assert ("main.go::main", "example.com/demo/utils::Compute",
            "calls", "ambiguous_symbol", "main.go") in unresolved, \
        unresolved
    assert ("main.go::main", "example.com/demo/utils::Missing",
            "calls", "missing_symbol", "main.go") in unresolved, \
        unresolved
    assert not any(f == "main.go::main" for f, _t, _k, _o in edges)


def test_go_external_spelling_collision_never_promotes(tmp_path):
    """G01: a Go external import path that spells a local symbol
    ID (`import ext "utils.go"` beside a local utils.go::Compute)
    is unresolved external and must never promote into a
    fabricated edge, same-run or later.  The same holds for
    stored ambiguous/unknown_receiver/incomplete_index rows and
    for missing_* rows without candidate provenance, whatever
    their raw spelling coincides with; a missing_* row with
    candidate provenance for the same raw does promote."""
    proj, db, conn = _index_files(tmp_path, {
        "go.mod": "module example.com/demo\n",
        "utils.go": "package utils\n\n"
                    "func Compute() int { return 1 }\n",
        "main.go": (
            "package main\n\n"
            'import ext "utils.go"\n\n'
            "func main() { ext.Compute() }\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    promotable = conn.execute(
        "SELECT promotable FROM unresolved_edges").fetchall()
    _assert_no_dangling(conn)
    assert not any(t == "utils.go::Compute"
                   for _f, t, _k, _o in edges), edges
    assert ("main.go::main", "utils.go::Compute", "calls",
            "external", "main.go") in unresolved, unresolved
    assert promotable == [(0,)], promotable
    # Stored rows for every never-promote reason, plus missing_*
    # without candidate provenance, all spelling the existing
    # symbol ID: a reindex must leave every one unresolved.
    for reason in ("ambiguous_symbol", "unknown_receiver",
                   "incomplete_index", "missing_module",
                   "missing_symbol"):
        conn.execute(
            "INSERT INTO unresolved_edges (from_id, raw_target, "
            "kind, reason, owner_file, promotable) "
            "VALUES ('main.go::main', 'utils.go::Compute', "
            "'calls', ?, 'main.go', 0)", (reason,))
    # Positive control: same raw, eligible reason, candidate
    # provenance (a different kind, so it is a distinct row).
    conn.execute(
        "INSERT INTO unresolved_edges (from_id, raw_target, "
        "kind, reason, owner_file, promotable) "
        "VALUES ('main.go::main', 'utils.go::Compute', "
        "'extends', 'missing_symbol', 'main.go', 1)")
    conn.commit(); conn.close()
    result = index_project(str(proj), db)
    conn = connect(db)
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert result["unresolved_promoted"] == 1, result
    assert ("main.go::main", "utils.go::Compute", "extends",
            "main.go") in edges, edges
    assert not any(k == "calls" for _f, _t, k, _o in edges), edges
    for reason in ("external", "ambiguous_symbol",
                   "unknown_receiver", "incomplete_index",
                   "missing_module", "missing_symbol"):
        assert ("main.go::main", "utils.go::Compute", "calls",
                reason, "main.go") in unresolved, unresolved


def test_missing_candidate_promotes_when_target_appears(tmp_path):
    """Legitimate restoration still promotes: an explicit JS
    import of a missing file stores a missing_module row with
    candidate provenance (core.js::calc); when core.js appears
    and dependency invalidation is prevented, promotion — not
    re-extraction of the importer — restores the edge."""
    proj, db, conn = _index_files(tmp_path, {
        "app.js": ('import { calc } from "./core.js";\n'
                   "export function run() { return calc(); }\n"),
    })
    rows = conn.execute(
        "SELECT raw_target, reason, promotable "
        "FROM unresolved_edges").fetchall()
    assert rows == [("core.js::calc", "missing_module", 1)], rows
    conn.execute("UPDATE meta SET value = '[]' "
                 "WHERE key = 'deps:app.js'")
    conn.commit(); conn.close()
    (proj / "core.js").write_text(
        "export function calc() { return 1; }\n")
    result = index_project(str(proj), db)
    conn = connect(db)
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert result["indexed"] == 1, result  # core.js only
    assert result["unresolved_promoted"] == 1, result
    assert ("app.js::run", "core.js::calc", "calls",
            "app.js") in edges, edges
    assert unresolved == set(), unresolved


def _graph_tables(db_path):
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return {
            "files": sorted(conn.execute(
                "SELECT path, language, size, hash FROM files")),
            "symbols": sorted(conn.execute(
                "SELECT id, name, kind, file, line_start, line_end "
                "FROM symbols")),
            "edges": sorted(conn.execute(
                "SELECT from_id, to_id, kind, owner_file FROM edges")),
            "unresolved": sorted(conn.execute(
                "SELECT from_id, raw_target, kind, reason, owner_file "
                "FROM unresolved_edges")),
            "fk": conn.execute(
                "PRAGMA foreign_key_check").fetchall(),
        }
    finally:
        conn.close()


def test_comment_separated_reexport_invalidates_facade(tmp_path):
    """R02: re-export dependency discovery comes from the syntax
    tree, not a regex requiring `from\\s+`.  A comment between
    `from` and the specifier (`export {calc} from /*c*/
    "./core.js"`, named and star forms) still records the
    facade's dependency on core.js, so retargeting core.js
    invalidates the facades and their importers transitively
    and incremental tables equal a force index.  (With the old
    regex the facades had no deps and kept stale edges to the
    previous implementation.)"""
    proj, db, conn = _index_files(tmp_path, {
        "impl1.js": "export function calc() { return 1; }\n",
        "impl2.js": "export function calc() { return 2; }\n",
        "core.js": 'export { calc } from "./impl1.js";\n',
        "facade.js": ('export { calc } from /* comment */ '
                      '"./core.js";\n'),
        "barrel.js": 'export * from /*c*/ "./core.js";\n',
        "app.js": ('import { calc } from "./facade.js";\n'
                   "export function run() { return calc(); }\n"),
        "app2.js": ('import { calc } from "./barrel.js";\n'
                    "export function run2() { return calc(); }\n"),
    })
    deps = dict(conn.execute(
        "SELECT key, value FROM meta WHERE key IN "
        "('deps:facade.js', 'deps:barrel.js')").fetchall())
    edges = _all_edges(conn)
    conn.close()
    assert json.loads(deps["deps:facade.js"]) == ["core.js"], deps
    assert json.loads(deps["deps:barrel.js"]) == ["core.js"], deps
    assert ("app.js::run", "impl1.js::calc", "calls",
            "app.js") in edges, edges
    assert ("app2.js::run2", "impl1.js::calc", "calls",
            "app2.js") in edges, edges
    # Retarget the re-export chain; neither facade nor importer
    # changes, so only dependency invalidation can move them.
    (proj / "core.js").write_text(
        'export { calc } from "./impl2.js";\n')
    result = index_project(str(proj), db)
    assert result["invalidated"] >= 4, result
    conn = connect(db)
    edges = _all_edges(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert ("app.js::run", "impl2.js::calc", "calls",
            "app.js") in edges, edges
    assert ("app2.js::run2", "impl2.js::calc", "calls",
            "app2.js") in edges, edges
    assert not any(t == "impl1.js::calc"
                   for _f, t, _k, _o in edges), edges
    force_db = str(tmp_path / "force.db")
    index_project(str(proj), force_db, force=True)
    assert _graph_tables(db) == _graph_tables(force_db)


def test_incremental_equals_force_across_edit_sequence(tmp_path):
    """Differential: after every edit/delete/rename/recreate in a
    multi-language fixture, incremental tables (symbols, edges,
    unresolved, files) equal a from-scratch force index."""
    proj = tmp_path / "proj"; proj.mkdir()
    files = {
        "lib.py": "def helper():\n    return 1\n",
        "app.py": ("from lib import helper\n"
                   "from missing import gone\n\n"
                   "class Client:\n"
                   "    def send(self):\n        return 1\n\n"
                   "def run(client):\n"
                   "    client.send()\n"
                   "    helper()\n"
                   "    return gone()\n"),
        "math.js": "export default function calculate(x) "
                   "{ return x * 2; }\n",
        "app.js": ("import transform from \"./math.js\";\n"
                   "export function run() { return transform(5); }\n"),
        "src/lib.rs": "pub mod types;\npub mod traits;\npub mod impls;\n",
        "src/types.rs": ("pub struct Worker;\n"
                         "impl Worker { pub fn helper(&self) "
                         "-> i32 { 3 } }\n"),
        "src/traits.rs": "pub trait Start { fn run(&self) -> i32; }\n",
        "src/impls.rs": ("use crate::traits::Start;\n"
                         "use crate::types::Worker;\n"
                         "impl Start for Worker {\n"
                         "    fn run(&self) -> i32 "
                         "{ self.helper() }\n}\n"),
        "go.mod": "module example.com/demo\n",
        "main.go": ("package main\n\n"
                    "import (\n    \"fmt\"\n"
                    "    utils \"example.com/demo/utils\"\n)\n\n"
                    "func main() { fmt.Println(utils.Compute()) }\n"),
        "utils/utils.go": ("package utils\n\n"
                           "func Compute() int { return 1 }\n"),
        "compute.go": ("package demo\n\n"
                       "func RootCompute() int { return 1 }\n"),
        "cmd/app/main.go": ("package main\n\n"
                            "import demo \"example.com/demo\"\n\n"
                            "func main() { demo.RootCompute() }\n"),
        # PR C constructs: extensionless JS import, JS
        # re-export facade, Go sibling package, Python
        # nested-import facade.
        "widget.ts": "export function render() { return 1; }\n",
        "screen.tsx": ("import { render } from \"./widget\";\n"
                       "export function run() "
                       "{ return render(); }\n"),
        "core.js": "export function calc(x) { return x; }\n",
        "facade.js": 'export { calc } from "./core.js";\n',
        "usefacade.js": ("import { calc } from \"./facade.js\";\n"
                         "export function run() "
                         "{ return calc(1); }\n"),
        "server/handler.go": ("package server\n\n"
                              "func Handle() { Validate() }\n"),
        "server/validate.go": ("package server\n\n"
                               "func Validate() {}\n"),
        "impl.py": "def calculate():\n    return 1\n",
        "pyfacade.py": ("def initialize():\n"
                        "    from impl import calculate\n"
                        "    return calculate()\n"),
        "pyapp.py": ("from pyfacade import calculate\n\n"
                     "def run():\n    return calculate()\n"),
    }
    for name, text in files.items():
        path = proj / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    inc_db = str(tmp_path / "inc.db")
    force_db = str(tmp_path / "force.db")

    def check(step):
        index_project(str(proj), inc_db)
        index_project(str(proj), force_db, force=True)
        inc, force = _graph_tables(inc_db), _graph_tables(force_db)
        assert inc["fk"] == [] and force["fk"] == [], step
        for table in ("files", "symbols", "edges", "unresolved"):
            assert inc[table] == force[table], (
                step, table,
                sorted(set(inc[table]) ^ set(force[table])))

    check("initial")
    (proj / "lib.py").write_text("def renamed():\n    return 1\n")
    check("rename python helper")
    (proj / "missing.py").write_text("def gone():\n    return 9\n")
    check("create missing module")
    os.unlink(proj / "math.js")
    check("delete js module")
    (proj / "math.js").write_text(
        "export function transform(x) { return x * 3; }\n")
    check("recreate js module with named export")
    os.rename(proj / "app.py", proj / "app2.py")
    check("rename caller file")
    os.unlink(proj / "src/impls.rs")
    check("delete rust impl file")
    (proj / "src/impls.rs").write_text(files["src/impls.rs"])
    check("recreate rust impl file")
    os.unlink(proj / "src/traits.rs")
    check("delete rust trait file")
    (proj / "src/traits.rs").write_text(files["src/traits.rs"])
    check("recreate rust trait file")
    os.unlink(proj / "utils/utils.go")
    check("delete go package file")
    (proj / "utils/utils.go").write_text(
        "package utils\n\nfunc Compute2() int { return 2 }\n")
    check("recreate go package renamed symbol")
    (proj / "app2.py").write_text(
        "from lib import renamed\n\n"
        "def run():\n    return renamed()\n")
    check("edit caller to resolved reference")
    os.unlink(proj / "lib.py")
    check("delete python lib")
    (proj / "compute.go").write_text(
        "package demo\n\nfunc RootRenamed() int { return 1 }\n")
    check("rename go module-root package symbol")
    (proj / "server/validate.go").write_text(
        "package server\n\nfunc Validate2() {}\n")
    check("rename go sibling symbol")
    os.unlink(proj / "server/validate.go")
    check("delete go sibling file")
    (proj / "server/validate.go").write_text(
        files["server/validate.go"])
    check("recreate go sibling file")
    (proj / "widget.js").write_text(
        "export function render() { return 2; }\n")
    check("extensionless import becomes ambiguous")
    os.unlink(proj / "widget.js")
    check("extensionless ambiguity removed")
    os.rename(proj / "widget.ts", proj / "widget.tsx")
    check("extensionless target changes extension")
    (proj / "core.js").write_text(
        "export function calc2(x) { return x; }\n")
    check("rename js re-export source symbol")
    (proj / "pyfacade.py").write_text(
        "from impl import calculate\n")
    check("python facade nested import becomes module-level")
    (proj / "impl.py").write_text(
        "def calculate2():\n    return 1\n")
    check("rename python re-export source symbol")


def test_queries_and_diff_report_unresolved_additively(tmp_path):
    """callers/blast/show/search keep working on the new schema;
    diff reports unresolved movement; a legacy DB (no unresolved
    table) still answers stats/export with unresolved unknown."""
    from litecodegraph.core import diff_indexes, export_graph
    proj, db, conn = _index_files(tmp_path, {
        "lib.py": "def helper():\n    return 1\n",
        "app.py": ("from lib import helper\n"
                   "from missing import gone\n\n"
                   "def run():\n    helper()\n    return gone()\n"),
    })
    assert "run in app.py" in query_callers(conn, "helper")
    blast = json.loads(query_blast(conn, "helper", as_json=True))
    assert blast["hops"]["1"], blast
    show = json.loads(query_show(conn, "run", as_json=True))
    assert show["symbol"] == "app.py::run", show
    assert "helper" in query_search(conn, "helper")
    stats = json.loads(query_stats(conn, as_json=True))
    assert stats["unresolved"] == 1, stats
    conn.close()

    db2 = str(tmp_path / "after.db")
    (proj / "missing.py").write_text("def gone():\n    return 9\n")
    index_project(str(proj), db2, force=True)
    diff = json.loads(diff_indexes(db, db2, as_json=True))
    assert diff["unresolved_edges"]["removed"] == 1, diff
    assert diff["edges"]["added"] == 1, diff
    assert "Unresolved:" in diff_indexes(db, db2)

    legacy = str(tmp_path / "legacy.db")
    _legacy_v052_db(legacy, str(tmp_path))
    from litecodegraph.core import connect_readonly
    conn = connect_readonly(legacy)
    stats = json.loads(query_stats(conn, as_json=True))
    conn.close()
    assert stats["unresolved"] is None, stats
    exported = json.loads(export_graph(legacy, fmt="json"))
    assert exported["unresolved_edges"] == []
    assert exported["edges"][0]["owner_file"] is None


# ── known-receiver evidence invalidation on rebinding ───────────────────────
# Every form below rebinds a name that previously held a known
# constructor value; the following method call must be recorded
# unknown_receiver, never attributed to the stale type.

_PY_HEAD = ("class Client:\n    def send(self):\n        return 1\n\n"
            "def dispatch():\n    x = Client()\n")
_JS_HEAD = ("class Client { send() { return 1; } }\n"
            "function dispatch() {\n  let x = new Client();\n")
_GO_HEAD = ("package main\n\ntype Handler struct{}\n\n"
            "func (h Handler) Serve() {}\n\n"
            "func dispatch() {\n    h := Handler{}\n")
_RS_HEAD = ("struct Worker;\nimpl Worker { fn run(&self) {} }\n"
            "fn dispatch() {\n    let x = Worker;\n")

_REBIND_CASES = [
    # Python: parameter forms shadowing an outer known receiver.
    ("py-param", "mod.py", _PY_HEAD +
     "    def inner(x):\n        x.send()\n",
     "mod.py::dispatch.inner", "x.send", "mod.py::Client.send"),
    ("py-param-typed", "mod.py", _PY_HEAD +
     "    def inner(x: object):\n        x.send()\n",
     "mod.py::dispatch.inner", "x.send", "mod.py::Client.send"),
    ("py-param-default", "mod.py", _PY_HEAD +
     "    def inner(x=None):\n        x.send()\n",
     "mod.py::dispatch.inner", "x.send", "mod.py::Client.send"),
    ("py-param-typed-default", "mod.py", _PY_HEAD +
     "    def inner(x: object = None):\n        x.send()\n",
     "mod.py::dispatch.inner", "x.send", "mod.py::Client.send"),
    ("py-param-args", "mod.py", _PY_HEAD +
     "    def inner(*x):\n        x.send()\n",
     "mod.py::dispatch.inner", "x.send", "mod.py::Client.send"),
    ("py-param-kwargs", "mod.py", _PY_HEAD +
     "    def inner(**x):\n        x.send()\n",
     "mod.py::dispatch.inner", "x.send", "mod.py::Client.send"),
    ("py-lambda-param", "mod.py", _PY_HEAD +
     "    f = lambda x: x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-lambda-default", "mod.py", _PY_HEAD +
     "    f = lambda x=None: x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    # Python: rebinding statements.
    ("py-for", "mod.py", _PY_HEAD +
     "    for x in items:\n        x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-for-tuple", "mod.py", _PY_HEAD +
     "    for x, y in pairs:\n        x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-unpack", "mod.py", _PY_HEAD +
     "    x, y = pair\n    x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-unpack-starred", "mod.py", _PY_HEAD +
     "    x, *y = pair\n    x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-walrus", "mod.py", _PY_HEAD +
     "    (x := make())\n    x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-with", "mod.py", _PY_HEAD +
     "    with open_it() as x:\n        x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-except", "mod.py", _PY_HEAD +
     "    try:\n        pass\n    except Exception as x:\n"
     "        x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-augmented", "mod.py", _PY_HEAD +
     "    x += 1\n    x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-del", "mod.py", _PY_HEAD +
     "    del x\n    x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-comprehension", "mod.py", _PY_HEAD +
     "    [x.send() for x in items]\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-match", "mod.py", _PY_HEAD +
     "    match y:\n        case x:\n            x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-import", "mod.py", _PY_HEAD +
     "    import os as x\n    x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-from-import", "mod.py", _PY_HEAD +
     "    from mod import thing as x\n    x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-def-name", "mod.py", _PY_HEAD +
     "    def x():\n        pass\n    x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-class-name", "mod.py", _PY_HEAD +
     "    class x:\n        pass\n    x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-global", "mod.py", _PY_HEAD +
     "    def inner():\n        global x\n        x.send()\n",
     "mod.py::dispatch.inner", "x.send", "mod.py::Client.send"),
    # JS/TS: parameter forms.
    ("js-param-default", "app.js", _JS_HEAD +
     "  function inner(x = null) { x.send(); }\n}\n",
     "app.js::dispatch.inner", "x.send", "app.js::Client.send"),
    ("js-param-destructured-object", "app.js", _JS_HEAD +
     "  function inner({x}) { x.send(); }\n}\n",
     "app.js::dispatch.inner", "x.send", "app.js::Client.send"),
    ("js-param-destructured-array", "app.js", _JS_HEAD +
     "  function inner([x]) { x.send(); }\n}\n",
     "app.js::dispatch.inner", "x.send", "app.js::Client.send"),
    ("js-param-rest", "app.js", _JS_HEAD +
     "  function inner(...x) { x.send(); }\n}\n",
     "app.js::dispatch.inner", "x.send", "app.js::Client.send"),
    ("js-arrow-default", "app.js", _JS_HEAD +
     "  const inner = (x = null) => x.send();\n}\n",
     "app.js::dispatch.inner", "x.send", "app.js::Client.send"),
    ("js-arrow-destructured", "app.js", _JS_HEAD +
     "  const inner = ({x}) => x.send();\n}\n",
     "app.js::dispatch.inner", "x.send", "app.js::Client.send"),
    ("ts-param-required", "app.ts", _JS_HEAD +
     "  function inner(x: object) { x.send(); }\n}\n",
     "app.ts::dispatch.inner", "x.send", "app.ts::Client.send"),
    ("ts-param-optional", "app.ts", _JS_HEAD +
     "  function inner(x?: object) { x.send(); }\n}\n",
     "app.ts::dispatch.inner", "x.send", "app.ts::Client.send"),
    ("ts-param-destructured", "app.ts", _JS_HEAD +
     "  function inner({x}: any) { x.send(); }\n}\n",
     "app.ts::dispatch.inner", "x.send", "app.ts::Client.send"),
    # JS/TS: rebinding statements.
    ("js-destructure-assign-object", "app.js", _JS_HEAD +
     "  ({x} = obj);\n  x.send();\n}\n",
     "app.js::dispatch", "x.send", "app.js::Client.send"),
    ("js-destructure-assign-array", "app.js", _JS_HEAD +
     "  [x] = arr;\n  x.send();\n}\n",
     "app.js::dispatch", "x.send", "app.js::Client.send"),
    ("js-destructure-declare", "app.js", _JS_HEAD +
     "  { const {x} = obj; x.send(); }\n}\n",
     "app.js::dispatch", "x.send", "app.js::Client.send"),
    ("js-catch", "app.js", _JS_HEAD +
     "  try {} catch (x) { x.send(); }\n}\n",
     "app.js::dispatch", "x.send", "app.js::Client.send"),
    ("js-catch-destructured", "app.js", _JS_HEAD +
     "  try {} catch ({x}) { x.send(); }\n}\n",
     "app.js::dispatch", "x.send", "app.js::Client.send"),
    ("js-for-of-assign", "app.js", _JS_HEAD +
     "  for (x of items) { x.send(); }\n}\n",
     "app.js::dispatch", "x.send", "app.js::Client.send"),
    ("js-for-of-declare", "app.js", _JS_HEAD +
     "  for (const x of items) { x.send(); }\n}\n",
     "app.js::dispatch", "x.send", "app.js::Client.send"),
    ("js-augmented", "app.js", _JS_HEAD +
     "  x += 1;\n  x.send();\n}\n",
     "app.js::dispatch", "x.send", "app.js::Client.send"),
    ("js-bare-declaration", "app.js", _JS_HEAD +
     "  { let x; x.send(); }\n}\n",
     "app.js::dispatch", "x.send", "app.js::Client.send"),
    # Go: multi-assign, range, type switch, and friends.
    ("go-multi-short", "main.go", _GO_HEAD +
     "    h, err := make2()\n    _ = err\n    h.Serve()\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("go-multi-assign", "main.go", _GO_HEAD +
     "    var err error\n    h, err = make2()\n    _ = err\n"
     "    h.Serve()\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("go-multi-var", "main.go", _GO_HEAD +
     "    var h, err = make2()\n    _ = err\n    h.Serve()\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("go-range-assign", "main.go", _GO_HEAD +
     "    for h = range items { h.Serve() }\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("go-range-shadow", "main.go", _GO_HEAD +
     "    for h := range items { h.Serve() }\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("go-type-switch-shadow", "main.go", _GO_HEAD +
     "    switch h := i.(type) {\n"
     "    case int:\n        h.Serve()\n    }\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("go-switch-init-assign", "main.go", _GO_HEAD +
     "    switch h = make(); true {\n"
     "    case true:\n        h.Serve()\n    }\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("go-func-literal-param", "main.go", _GO_HEAD +
     "    f := func(h int) { h.Serve() }\n    _ = f\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("go-if-init-shadow", "main.go", _GO_HEAD +
     "    if h := make(); true { h.Serve() }\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("go-select-recv-shadow", "main.go", _GO_HEAD +
     "    select {\n    case h := <-ch:\n        h.Serve()\n"
     "    }\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("go-block-shadow", "main.go", _GO_HEAD +
     "    { h := make(); h.Serve() }\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    # Rust: pattern bindings and closures.
    ("rs-let-destructure", "lib.rs", _RS_HEAD +
     "    let (x, y) = pair;\n    x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-closure-param", "lib.rs", _RS_HEAD +
     "    let f = |x| x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-closure-destructured", "lib.rs", _RS_HEAD +
     "    let f = |(x, y)| x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-for-pattern", "lib.rs", _RS_HEAD +
     "    for x in items { x.run(); }\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-match-arm", "lib.rs", _RS_HEAD +
     "    match y { Some(x) => x.run(), _ => {} }\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-if-let", "lib.rs", _RS_HEAD +
     "    if let Some(x) = y { x.run(); }\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-while-let", "lib.rs", _RS_HEAD +
     "    while let Some(x) = y { x.run(); }\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-assign-destructure", "lib.rs", _RS_HEAD +
     "    (x, y) = pair;\n    x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-param-destructured", "lib.rs", _RS_HEAD +
     "    fn inner((x, y): (i32, i32)) { x.run(); }\n}\n",
     "lib.rs::dispatch::inner", "x.run", "lib.rs::Worker::run"),
    # Plain/augmented/update/compound reassignment, every
    # language (the exhaustive docs lists name these forms).
    ("py-plain-reassign", "mod.py", _PY_HEAD +
     "    x = make()\n    x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("js-plain-reassign", "app.js", _JS_HEAD +
     "  x = make();\n  x.send();\n}\n",
     "app.js::dispatch", "x.send", "app.js::Client.send"),
    ("js-update", "app.js", _JS_HEAD +
     "  x++;\n  x.send();\n}\n",
     "app.js::dispatch", "x.send", "app.js::Client.send"),
    ("go-plain-reassign", "main.go", _GO_HEAD +
     "    h = make()\n    h.Serve()\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("go-augmented", "main.go", _GO_HEAD +
     "    h += 1\n    h.Serve()\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("go-inc", "main.go", _GO_HEAD +
     "    h++\n    h.Serve()\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("rs-plain-reassign", "lib.rs", _RS_HEAD +
     "    x = make();\n    x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-compound-assign", "lib.rs", _RS_HEAD +
     "    x += 1;\n    x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    # Python type alias (plain and generic) rebinds the name.
    ("py-type-alias", "mod.py", _PY_HEAD +
     "    type x = int\n    x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-type-alias-generic", "mod.py", _PY_HEAD +
     "    type x[T] = list[T]\n    x.send()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    # Rust shorthand field destructuring binds the field name.
    ("rs-shorthand-struct", "lib.rs",
     "struct Worker;\nimpl Worker { fn run(&self) {} }\n"
     "struct Point { x: i32 }\n"
     "fn dispatch() {\n    let x = Worker;\n"
     "    let Point { x } = p;\n    x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-shorthand-enum", "lib.rs",
     "struct Worker;\nimpl Worker { fn run(&self) {} }\n"
     "enum E { V { x: i32 } }\n"
     "fn dispatch() {\n    let x = Worker;\n"
     "    let E::V { x } = e;\n    x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-shorthand-match", "lib.rs",
     "struct Worker;\nimpl Worker { fn run(&self) {} }\n"
     "struct Point { x: i32 }\n"
     "fn dispatch() {\n    let x = Worker;\n"
     "    match p { Point { x } => x.run(), _ => {} }\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    # Rust use/item declarations rebind the name in the block.
    ("rs-use-as", "lib.rs", _RS_HEAD +
     "    use foo::bar as x;\n    x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-use-plain", "lib.rs", _RS_HEAD +
     "    use foo::x;\n    x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-const-item", "lib.rs", _RS_HEAD +
     "    const x: i32 = 1;\n    x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-static-item", "lib.rs", _RS_HEAD +
     "    static x: i32 = 1;\n    x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-type-item", "lib.rs", _RS_HEAD +
     "    type x = i32;\n    x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-mod-item", "lib.rs", _RS_HEAD +
     "    mod x {}\n    x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-fn-item", "lib.rs", _RS_HEAD +
     "    fn x() {}\n    x.run();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
    ("rs-nested-fn-no-capture", "lib.rs", _RS_HEAD +
     "    fn inner() { x.run(); }\n}\n",
     "lib.rs::dispatch::inner", "x.run", "lib.rs::Worker::run"),
    # Go local variable/parameter named like a type shadows it.
    ("go-local-shadow-type", "main.go", _GO_HEAD +
     "    Handler := makeThing()\n    Handler.Serve()\n}\n",
     "main.go::dispatch", "Handler.Serve",
     "main.go::Handler::Serve"),
    # Closure late rebinding: the closure captures the
    # variable, so a rebinding after its creation in the
    # enclosing scope invalidates the inherited evidence.
    ("py-closure-late-rebind", "mod.py", _PY_HEAD +
     "    def inner():\n        x.send()\n    x = make()\n",
     "mod.py::dispatch.inner", "x.send", "mod.py::Client.send"),
    ("py-lambda-late-rebind", "mod.py", _PY_HEAD +
     "    f = lambda: x.send()\n    x = make()\n",
     "mod.py::dispatch", "x.send", "mod.py::Client.send"),
    ("py-inner-late-local", "mod.py", _PY_HEAD +
     "    def inner():\n        x.send()\n        x = make()\n",
     "mod.py::dispatch.inner", "x.send", "mod.py::Client.send"),
    ("js-closure-late-rebind", "app.js", _JS_HEAD +
     "  const inner = () => x.send();\n  x = make();\n}\n",
     "app.js::dispatch.inner", "x.send", "app.js::Client.send"),
    ("go-closure-late-rebind", "main.go", _GO_HEAD +
     "    f := func() { h.Serve() }\n    _ = f\n"
     "    h = make()\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("go-closure-late-short-redecl", "main.go", _GO_HEAD +
     "    f := func() { h.Serve() }\n    _ = f\n"
     "    h, err := make2()\n    _ = err\n}\n",
     "main.go::dispatch", "h.Serve", "main.go::Handler::Serve"),
    ("rs-closure-late-rebind", "lib.rs",
     "struct Worker;\nimpl Worker { fn run(&self) {} }\n"
     "fn dispatch() {\n    let mut x = Worker;\n"
     "    let f = || x.run();\n    x = make();\n}\n",
     "lib.rs::dispatch", "x.run", "lib.rs::Worker::run"),
]


@pytest.mark.parametrize(
    "label,filename,code,frm,raw,target",
    _REBIND_CASES, ids=[c[0] for c in _REBIND_CASES])
def test_known_receiver_evidence_invalidated_on_rebinding(
        tmp_path, label, filename, code, frm, raw, target):
    _, _, conn = _index_files(tmp_path, {filename: code})
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert (frm, target, "calls", filename) not in edges, edges
    assert (frm, raw, "calls", "unknown_receiver",
            filename) in unresolved, unresolved


def test_known_receiver_closure_and_scope_restoration(tmp_path):
    """Invalidation must not overreach: closures still inherit
    known-receiver evidence, block-scoped shadows restore the
    outer evidence afterwards, and a Python class body neither
    leaks its bindings nor hides the enclosing function's."""
    _, _, conn = _index_files(tmp_path, {
        "mod.py": (
            "class Client:\n    def send(self):\n        return 1\n\n"
            "def dispatch():\n    x = Client()\n"
            "    def inner():\n        x.send()\n"
            "    [x.send() for x in items]\n"
            "    x.send()\n"
            "    class C:\n        x = make()\n"
            "        def m(self):\n            x.send()\n"
            "    x.send()\n"),
        "app.js": (
            "class Client { send() { return 1; } }\n"
            "class Other { send() { return 2; } }\n"
            "function dispatch() {\n"
            "  let x = new Client();\n"
            "  const inner = () => x.send();\n"
            "  { const x = new Other(); x.send(); }\n"
            "  try {} catch (x) { x.send(); }\n"
            "  x.send();\n}\n"),
        "main.go": (
            "package main\n\ntype Handler struct{}\n\n"
            "func (h Handler) Serve() {}\n\n"
            "type Other struct{}\n\n"
            "func (o Other) Serve() {}\n\n"
            "func dispatch() {\n    h := Handler{}\n"
            "    f := func() { h.Serve() }\n    _ = f\n"
            "    { h := Other{}; h.Serve() }\n"
            "    for h := range items { h.Serve() }\n"
            "    h.Serve()\n}\n"),
        "lib.rs": (
            "struct Worker;\nimpl Worker { fn run(&self) {} }\n"
            "struct Other;\nimpl Other { fn run(&self) {} }\n"
            "fn dispatch() {\n    let x = Worker;\n"
            "    let f = || x.run();\n"
            "    { let x = Other; x.run(); }\n"
            "    x.run();\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    # Closure inheritance still resolves in every language.
    assert ("mod.py::dispatch.inner", "mod.py::Client.send",
            "calls", "mod.py") in edges, edges
    assert ("app.js::dispatch.inner", "app.js::Client.send",
            "calls", "app.js") in edges, edges
    assert ("main.go::dispatch", "main.go::Handler::Serve",
            "calls", "main.go") in edges, edges
    assert ("lib.rs::dispatch", "lib.rs::Worker::run",
            "calls", "lib.rs") in edges, edges
    # Block shadows resolve to the inner type inside the block
    # and the outer evidence resumes afterwards.
    assert ("app.js::dispatch", "app.js::Other.send",
            "calls", "app.js") in edges, edges
    assert ("main.go::dispatch", "main.go::Other::Serve",
            "calls", "main.go") in edges, edges
    assert ("lib.rs::dispatch", "lib.rs::Other::run",
            "calls", "lib.rs") in edges, edges
    # Python method sees the enclosing function's x, not the
    # class body's; the comprehension target does not leak.
    assert ("mod.py::dispatch.C.m", "mod.py::Client.send",
            "calls", "mod.py") in edges, edges
    assert ("mod.py::dispatch", "mod.py::Client.send",
            "calls", "mod.py") in edges, edges
    # The shadowed calls themselves are recorded unresolved.
    assert ("mod.py::dispatch", "x.send", "calls",
            "unknown_receiver", "mod.py") in unresolved, unresolved
    assert ("app.js::dispatch", "x.send", "calls",
            "unknown_receiver", "app.js") in unresolved, unresolved
    assert ("main.go::dispatch", "h.Serve", "calls",
            "unknown_receiver", "main.go") in unresolved, unresolved


def test_go_receiver_rebinding_invalidates_evidence(tmp_path):
    """The method receiver is known-receiver evidence too:
    rebinding it must not keep attributing calls to its type."""
    _, _, conn = _index_files(tmp_path, {
        "main.go": (
            "package main\n\ntype Handler struct{}\n\n"
            "func (h Handler) Serve() {}\n\n"
            "func (h Handler) Run() {\n"
            "    h, err := make2()\n    _ = err\n"
            "    h.Serve()\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    conn.close()
    assert ("main.go::Handler::Run", "main.go::Handler::Serve",
            "calls", "main.go") not in edges, edges
    assert ("main.go::Handler::Run", "h.Serve", "calls",
            "unknown_receiver", "main.go") in unresolved, unresolved


def test_external_imports_recorded_unresolved_external(tmp_path):
    """JS bare-specifier and Rust std references are stored in
    unresolved_edges with reason external (as the docs claim),
    never as phantom edges and never silently dropped.  A
    Python import of an absent module is missing_module: in one
    file a stdlib module and a missing local module look alike."""
    _, _, conn = _index_files(tmp_path, {
        "app.js": (
            "import React, { useState, Component } from 'react';\n"
            "import * as _ from 'lodash';\n"
            "function App() {\n"
            "  useState();\n"
            "  React.createElement('div');\n"
            "  _.map([]);\n"
            "  const c = new Component();\n"
            "  c.render();\n"
            "  new Component().render();\n}\n"),
        "lib.rs": (
            "use std::collections::HashMap;\n"
            "use std::process::exit;\n"
            "fn main() {\n"
            "    HashMap::new();\n"
            "    std::mem::drop(1);\n"
            "    exit(0);\n}\n"),
        "mod.py": (
            "import os\n\n"
            "def run():\n    return os.getcwd()\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    for raw in ("useState", "React.createElement", "_.map",
                "c.render", "new Component().render"):
        assert ("app.js::App", raw, "calls", "external",
                "app.js") in unresolved, unresolved
    for raw in ("HashMap::new", "std::mem::drop", "exit"):
        assert ("lib.rs::main", raw, "calls", "external",
                "lib.rs") in unresolved, unresolved
    assert not any(f in ("app.js::App", "lib.rs::main")
                   for f, _t, _k, _o in edges), edges
    assert ("mod.py::run", "os.py::getcwd", "calls",
            "missing_module", "mod.py") in unresolved, unresolved


def test_go_package_and_type_name_shadowing(tmp_path):
    """A local variable or parameter named like an imported
    package or a type shadows it: the selector call is
    unknown_receiver, never an edge to the package/type.  A
    typed parameter of that name still resolves through its
    established type, and unshadowed package/type selectors
    keep resolving."""
    _, _, conn = _index_files(tmp_path, {
        "go.mod": "module demo\n\ngo 1.21\n",
        "utils/utils.go": (
            "package utils\n\n"
            "func Compute(s string) int { return len(s) }\n"),
        "main.go": (
            "package main\n\n"
            'import "demo/utils"\n\n'
            "type Handler struct{}\n\n"
            "func (h Handler) Serve() {}\n\n"
            "func localShadow() {\n"
            "    utils := makeThing()\n"
            '    utils.Compute("x")\n'
            "    Handler := makeThing()\n"
            "    Handler.Serve()\n}\n\n"
            "func paramShadow(utils int, Handler int) {\n"
            '    utils.Compute("x")\n'
            "    Handler.Serve()\n}\n\n"
            "func typedParam(utils Handler) {\n"
            "    utils.Serve()\n}\n\n"
            "func legit() {\n"
            '    utils.Compute("x")\n'
            "    Handler.Serve(Handler{})\n"
            "    h := Handler{}\n"
            "    h.Serve()\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    for frm in ("main.go::localShadow", "main.go::paramShadow"):
        assert (frm, "utils.Compute", "calls",
                "unknown_receiver", "main.go") in unresolved, \
            unresolved
        assert (frm, "Handler.Serve", "calls",
                "unknown_receiver", "main.go") in unresolved, \
            unresolved
        assert not any(f == frm for f, _t, _k, _o in edges), edges
    # Typed parameter named like the package resolves by type.
    assert ("main.go::typedParam", "main.go::Handler::Serve",
            "calls", "main.go") in edges, edges
    # Unshadowed controls keep resolving.
    assert ("main.go::legit", "utils/utils.go::Compute",
            "calls", "main.go") in edges, edges
    assert ("main.go::legit", "main.go::Handler::Serve",
            "calls", "main.go") in edges, edges


def test_js_hoisted_and_tdz_shadowing(tmp_path):
    """A nested function declaration shadows outer evidence
    for the whole scope (hoisting), as do let/class bindings
    in TDZ and hoisted var declarations.  After the
    declaration, a function/class name receiver is
    unknown_receiver, not a missing_symbol candidate naming
    a top-level container that does not exist."""
    _, _, conn = _index_files(tmp_path, {
        "app.js": (
            "class Client { send() { return 1; } }\n"
            "let x = new Client();\n"
            "function hoistBefore() {\n"
            "  x.send();\n"
            "  function x() {}\n}\n"
            "function hoistAfter() {\n"
            "  function x() {}\n"
            "  x.send();\n}\n"
            "function classAfter() {\n"
            "  class x {}\n"
            "  x.send();\n}\n"
            "function classBefore() {\n"
            "  x.send();\n"
            "  class x {}\n}\n"
            "function varBefore() {\n"
            "  x.send();\n"
            "  var x = make();\n}\n"
            "function letBefore() {\n"
            "  x.send();\n"
            "  let x = make();\n}\n"
            "function paramShadow(Client) {\n"
            "  Client.send();\n}\n"
            "function localShadow() {\n"
            "  let Client = make();\n"
            "  Client.send();\n}\n"
            "function legit() {\n"
            "  Client.send();\n"
            "  x.send();\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    for name in ("hoistBefore", "hoistAfter", "classAfter",
                 "classBefore", "varBefore", "letBefore"):
        assert (f"app.js::{name}", "x.send", "calls",
                "unknown_receiver", "app.js") in unresolved, \
            unresolved
        assert not any(f == f"app.js::{name}"
                       for f, _t, _k, _o in edges), edges
    for name in ("paramShadow", "localShadow"):
        assert (f"app.js::{name}", "Client.send", "calls",
                "unknown_receiver", "app.js") in unresolved, \
            unresolved
    assert not any(t == "app.js::x.send"
                   for _f, t, _k, _o in edges), edges
    assert not any(raw == "app.js::x.send"
                   for _f, raw, _k, _r, _o in unresolved), \
        unresolved
    # Unshadowed controls keep resolving.
    assert ("app.js::legit", "app.js::Client.send",
            "calls", "app.js") in edges, edges


def test_python_type_alias_and_shadowed_module(tmp_path):
    """A module-level type alias shadows an earlier class
    (and is shadowed by a later one); a shadowed module name
    is recorded unknown_receiver, not silently dropped."""
    _, _, conn = _index_files(tmp_path, {
        "os.py": "def getcwd():\n    return '/'\n",
        "mod.py": (
            "import os\n\n"
            "class Client:\n"
            "    def send(self):\n        return 1\n\n"
            "type Client = int\n\n"
            "def aliasShadow():\n"
            "    Client.send()\n\n"
            "def moduleShadow():\n"
            "    os = make()\n"
            "    os.getcwd()\n\n"
            "def moduleParamShadow(os):\n"
            "    os.getcwd()\n"),
        "later.py": (
            "type x = int\n\n"
            "class x:\n"
            "    def send(self):\n        return 1\n\n"
            "def legit():\n"
            "    x.send()\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert ("mod.py::aliasShadow", "Client.send", "calls",
            "unknown_receiver", "mod.py") in unresolved, unresolved
    for frm in ("mod.py::moduleShadow",
                "mod.py::moduleParamShadow"):
        assert (frm, "os.getcwd", "calls", "unknown_receiver",
                "mod.py") in unresolved, unresolved
    assert not any(t in ("mod.py::Client.send", "os.py::getcwd")
                   for _f, t, _k, _o in edges), edges
    # A class defined after the alias shadows it and resolves.
    assert ("later.py::legit", "later.py::x.send",
            "calls", "later.py") in edges, edges


def test_explicit_container_missing_method_recorded(tmp_path):
    """An explicit container / known local type / self-this
    receiver without the method is recorded missing_symbol
    in every language, even when the method name is defined
    nowhere in the file — never silently dropped (the JS
    behaviour the docs claimed for all languages)."""
    _, _, conn = _index_files(tmp_path, {
        "mod.py": (
            "class Client:\n"
            "    def send(self):\n        return 1\n"
            "    def go(self):\n        self.missing()\n\n"
            "def dispatch():\n"
            "    Client.missing()\n"
            "    x = Client()\n"
            "    x.missing()\n"),
        "app.js": (
            "class Client {\n"
            "  send() { return 1; }\n"
            "  go() { this.missing(); }\n}\n"
            "function dispatch() {\n"
            "  Client.missing();\n"
            "  const x = new Client();\n"
            "  x.missing();\n}\n"),
        "main.go": (
            "package main\n\n"
            "type Handler struct{}\n\n"
            "func (h Handler) Serve() {}\n\n"
            "func dispatch() {\n"
            "    Handler.Missing()\n"
            "    h := Handler{}\n"
            "    h.Missing()\n}\n"),
        "lib.rs": (
            "struct Worker;\n"
            "impl Worker {\n"
            "    fn run(&self) {}\n"
            "    fn go(&self) { self.missing(); }\n}\n"
            "fn dispatch() {\n"
            "    Worker::missing();\n"
            "    let x = Worker;\n"
            "    x.missing();\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    expected = [
        ("mod.py::Client.go", "self.missing", "mod.py"),
        ("mod.py::dispatch", "Client.missing", "mod.py"),
        ("app.js::Client.go", "this.missing", "app.js"),
        ("app.js::dispatch", "app.js::Client.missing", "app.js"),
        ("main.go::dispatch", "main.go::Handler::Missing",
         "main.go"),
        ("main.go::dispatch", "h.Missing", "main.go"),
        ("lib.rs::Worker::go", "self.missing", "lib.rs"),
        ("lib.rs::dispatch", "Worker::missing", "lib.rs"),
        ("lib.rs::dispatch", "x.missing", "lib.rs"),
    ]
    for frm, raw, owner in expected:
        assert (frm, raw, "calls", "missing_symbol",
                owner) in unresolved, unresolved
    assert not any("missing" in t.lower()
                   for _f, t, _k, _o in edges), edges


_PY_SELF_HEAD = (
    "class Client:\n    def send(self):\n        return 1\n"
    "    def go(self):\n")
_PY_CLS_HEAD = (
    "class Client:\n    def send(self):\n        return 1\n"
    "    @classmethod\n    def go(cls):\n")

_SELF_REBIND_CASES = [
    ("py-self-rebind", _PY_SELF_HEAD +
     "        self = make()\n        self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-augmented", _PY_SELF_HEAD +
     "        self += 1\n        self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-unpack", _PY_SELF_HEAD +
     "        self, y = pair\n        self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-for", _PY_SELF_HEAD +
     "        for self in items:\n            self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-match", _PY_SELF_HEAD +
     "        match y:\n            case self:\n"
     "                self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-walrus", _PY_SELF_HEAD +
     "        (self := make())\n        self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-with", _PY_SELF_HEAD +
     "        with open_it() as self:\n            self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-except", _PY_SELF_HEAD +
     "        try:\n            pass\n"
     "        except Exception as self:\n            self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-del", _PY_SELF_HEAD +
     "        del self\n        self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-import", _PY_SELF_HEAD +
     "        import os as self\n        self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-def-name", _PY_SELF_HEAD +
     "        def self():\n            pass\n        self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-class-name", _PY_SELF_HEAD +
     "        class self:\n            pass\n        self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-nested-param", _PY_SELF_HEAD +
     "        def inner(self):\n            self.send()\n",
     "mod.py::Client.go.inner", "self.send"),
    ("py-self-lambda-param", _PY_SELF_HEAD +
     "        f = lambda self: self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-global", _PY_SELF_HEAD +
     "        def inner():\n            self.send()\n"
     "            global self\n",
     "mod.py::Client.go.inner", "self.send"),
    ("py-self-closure-late-assign", _PY_SELF_HEAD +
     "        def inner():\n            self.send()\n"
     "        self = make()\n",
     "mod.py::Client.go.inner", "self.send"),
    ("py-self-closure-late-for", _PY_SELF_HEAD +
     "        def inner():\n            self.send()\n"
     "        for self in items:\n            pass\n",
     "mod.py::Client.go.inner", "self.send"),
    ("py-self-closure-late-match", _PY_SELF_HEAD +
     "        f = lambda: self.send()\n"
     "        match y:\n            case self:\n                pass\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-closure-late-walrus", _PY_SELF_HEAD +
     "        f = lambda: self.send()\n"
     "        (self := make())\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-closure-late-nonlocal", _PY_SELF_HEAD +
     "        def inner():\n            self.send()\n"
     "        def setter():\n            nonlocal self\n"
     "            self = make()\n",
     "mod.py::Client.go.inner", "self.send"),
    ("py-cls-rebind", _PY_CLS_HEAD +
     "        cls = make()\n        cls.send()\n",
     "mod.py::Client.go", "cls.send"),
    ("py-cls-for", _PY_CLS_HEAD +
     "        for cls in items:\n            cls.send()\n",
     "mod.py::Client.go", "cls.send"),
    ("py-self-staticmethod",
     "class Client:\n    def send(self):\n        return 1\n"
     "    @staticmethod\n    def go(self):\n        self.send()\n",
     "mod.py::Client.go", "self.send"),
    ("py-self-no-receiver-param",
     "class Client:\n    def send(self):\n        return 1\n"
     "    def go(x):\n        self.send()\n",
     "mod.py::Client.go", "self.send"),
]


@pytest.mark.parametrize(
    "label,code,frm,raw",
    _SELF_REBIND_CASES, ids=[c[0] for c in _SELF_REBIND_CASES])
def test_python_self_cls_receiver_invalidated_on_rebinding(
        tmp_path, label, code, frm, raw):
    """self/cls is ordinary known-receiver evidence: every
    rebinding form invalidates it, exactly like
    `x = Client(); x.send()` evidence."""
    _, _, conn = _index_files(tmp_path, {"mod.py": code})
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert (frm, "mod.py::Client.send", "calls",
            "mod.py") not in edges, edges
    assert (frm, raw, "calls", "unknown_receiver",
            "mod.py") in unresolved, unresolved


def test_python_self_receiver_legitimate_uses_resolve(tmp_path):
    """Invalidation must not overreach: direct self/cls, closure
    capture, comprehension-target restore, reassignment to a
    known constructor, annotation-only, a renamed receiver,
    and the first class generation's self all still resolve."""
    _, _, conn = _index_files(tmp_path, {
        "mod.py": (
            "class Client:\n"
            "    def send(self):\n        return 1\n"
            "    def go(self):\n"
            "        self.send()\n"
            "        [self.send() for self in items]\n"
            "        self.send()\n"
            "        def inner():\n            self.send()\n"
            "        f = lambda: self.send()\n"
            "        self: object\n        self.send()\n"
            "    @classmethod\n"
            "    def cm(cls):\n        cls.send()\n"
            "    def renamed(this):\n        this.send()\n"
            "    def reassign(self):\n"
            "        self = Client()\n        self.send()\n"
            "    def outer_capture(self):\n"
            "        class Inner:\n"
            "            def m(x):\n                self.send()\n"),
        "redef.py": (
            "class Client:\n"
            "    def send(self):\n        return 1\n"
            "    def go(self):\n        self.send()\n"
            "class Client:\n"
            "    def other(self):\n        return 2\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    for frm in ("mod.py::Client.go", "mod.py::Client.go.inner",
                "mod.py::Client.cm", "mod.py::Client.renamed",
                "mod.py::Client.reassign",
                "mod.py::Client.outer_capture.Inner.m"):
        assert (frm, "mod.py::Client.send", "calls",
                "mod.py") in edges, edges
    # The comprehension target itself is unknown; the outer
    # receiver resumes afterwards (edge above).
    assert ("mod.py::Client.go", "self.send", "calls",
            "unknown_receiver", "mod.py") in unresolved, unresolved
    # First generation's self.send survives the redefinition.
    assert ("redef.py::Client.go", "redef.py::Client.send",
            "calls", "redef.py") in edges, edges


def test_python_module_def_class_binding_order(tmp_path):
    """Module-level def/class bindings execute in order:
    immediate references before the definition do not resolve
    through it, deferred references see the final binding,
    redefinition members are checked against the final
    generation, and conditional definitions are unresolved
    conservatively unless superseded unconditionally."""
    _, _, conn = _index_files(tmp_path, {
        "immediate.py": (
            "Client.send()\n"
            "run()\n"
            "class A(Client):\n    pass\n"
            "class Client:\n"
            "    def send(self):\n        return 1\n"
            "def run():\n    return 1\n"),
        "deferred.py": (
            "def f():\n    Client.send()\n    run()\n"
            "class Client:\n"
            "    def send(self):\n        return 1\n"
            "def run():\n    return 1\n"),
        "redef.py": (
            "class Client:\n"
            "    def send(self):\n        return 1\n"
            "class Body:\n    x = Client.send()\n"
            "class Client:\n"
            "    def other(self):\n        return 2\n"
            "def f():\n    Client.send()\n"),
        "shadow.py": (
            "class Client:\n"
            "    def send(self):\n        return 1\n"
            "def Client():\n    return 1\n"
            "def f():\n    Client.send()\n"),
        "legit.py": (
            "def Client():\n    return 1\n"
            "class Client:\n"
            "    def send(self):\n        return 1\n"
            "def f():\n    Client.send()\n"),
        "conditional.py": (
            "if cond:\n"
            "    class Client:\n"
            "        def send(self):\n            return 1\n"
            "else:\n"
            "    class Client:\n"
            "        def other(self):\n            return 2\n"
            "if cond:\n"
            "    def helper():\n        return 1\n"
            "def f():\n    Client.send()\n    helper()\n"),
        "superseded.py": (
            "if cond:\n"
            "    class Widget:\n"
            "        def other(self):\n            return 2\n"
            "class Widget:\n"
            "    def send(self):\n        return 1\n"
            "def f():\n    Widget.send()\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    # Immediate references before the binding: recorded, no edge.
    assert not any(f.startswith("immediate.py::")
                   for f, _t, _k, _o in edges), edges
    assert ("immediate.py::@module", "Client.send", "calls",
            "unknown_receiver", "immediate.py") in unresolved, \
        unresolved
    assert ("immediate.py::@module", "run", "calls",
            "missing_symbol", "immediate.py") in unresolved, \
        unresolved
    assert ("immediate.py::A", "Client", "extends",
            "missing_symbol", "immediate.py") in unresolved, \
        unresolved
    # Deferred references see the final binding.
    assert ("deferred.py::f", "deferred.py::Client.send",
            "calls", "deferred.py") in edges, edges
    assert ("deferred.py::f", "deferred.py::run",
            "calls", "deferred.py") in edges, edges
    # Class body sees the generation bound at that point; the
    # deferred call sees the redefinition without send.
    assert ("redef.py::Body", "redef.py::Client.send",
            "calls", "redef.py") in edges, edges
    assert ("redef.py::f", "Client.send", "calls",
            "missing_symbol", "redef.py") in unresolved, unresolved
    assert not any(f == "redef.py::f" for f, _t, _k, _o in edges), \
        edges
    # def shadowing class, and class shadowing def.
    assert ("shadow.py::f", "Client.send", "calls",
            "missing_symbol", "shadow.py") in unresolved, unresolved
    assert ("legit.py::f", "legit.py::Client.send",
            "calls", "legit.py") in edges, edges
    # Conditional definitions: conservative unresolved.
    assert ("conditional.py::f", "Client.send", "calls",
            "unknown_receiver", "conditional.py") in unresolved, \
        unresolved
    assert ("conditional.py::f", "helper", "calls",
            "ambiguous_symbol", "conditional.py") in unresolved, \
        unresolved
    assert not any(f == "conditional.py::f"
                   for f, _t, _k, _o in edges), edges
    # Superseded by a later unconditional definition: resolves.
    assert ("superseded.py::f", "superseded.py::Widget.send",
            "calls", "superseded.py") in edges, edges


def test_js_this_reset_and_static_instance(tmp_path):
    """`this` resets on non-arrow function and object-method
    entry (arrows inherit it), and static/instance members are
    distinct: a static method's this is the class, an instance
    method's this is the instance, Class.method() is static,
    and new Class().method() is instance."""
    _, _, conn = _index_files(tmp_path, {
        "app.js": (
            "class Client {\n"
            "  send() { return 1; }\n"
            "  static stat() { return 2; }\n"
            "  goInstance() {\n"
            "    this.send();\n"
            "    this.stat();\n"
            "    const f = () => this.send();\n"
            "    function inner() { this.send(); }\n"
            "    const o = { m() { this.send(); },\n"
            "                g: function() { this.send(); } };\n"
            "  }\n"
            "  static goStatic() {\n"
            "    this.stat();\n"
            "    this.send();\n"
            "    const f = () => this.stat();\n"
            "  }\n"
            "  field = () => this.send();\n"
            "  static sfield = () => this.stat();\n"
            "  static { this.stat(); }\n"
            "}\n"
            "function f() {\n"
            "  Client.stat();\n"
            "  Client.send();\n"
            "  const x = new Client();\n"
            "  x.send();\n"
            "  x.stat();\n"
            "  new Client().send();\n"
            "  new Client().stat();\n"
            "}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert ("app.js::Client.goInstance", "app.js::Client.send",
            "calls", "app.js") in edges, edges
    assert ("app.js::Client.goStatic", "app.js::Client.stat",
            "calls", "app.js") in edges, edges
    # Arrow fields are callable members with their own
    # symbol/caller; the static block's caller is the class.
    assert ("app.js::Client.field", "app.js::Client.send",
            "calls", "app.js") in edges, edges
    assert ("app.js::Client.sfield", "app.js::Client.stat",
            "calls", "app.js") in edges, edges
    assert ("app.js::Client", "app.js::Client.stat",
            "calls", "app.js") in edges, edges
    assert ("app.js::f", "app.js::Client.stat",
            "calls", "app.js") in edges, edges
    assert ("app.js::f", "app.js::Client.send",
            "calls", "app.js") in edges, edges
    # Wrong-kind members are missing, never edges.
    assert ("app.js::Client.goInstance", "this.stat", "calls",
            "missing_symbol", "app.js") in unresolved, unresolved
    assert ("app.js::Client.goStatic", "this.send", "calls",
            "missing_symbol", "app.js") in unresolved, unresolved
    assert ("app.js::f", "Client.send", "calls",
            "missing_symbol", "app.js") in unresolved, unresolved
    assert ("app.js::f", "x.stat", "calls",
            "missing_symbol", "app.js") in unresolved, unresolved
    assert ("app.js::f", "new Client().stat", "calls",
            "missing_symbol", "app.js") in unresolved, unresolved
    # Reset this in nested function / object method / function
    # expression is unknown, not the enclosing instance.
    assert ("app.js::Client.goInstance", "this.send", "calls",
            "unknown_receiver", "app.js") in unresolved, unresolved
    assert not any(f in ("app.js::Client.goInstance.inner",
                         "app.js::Client.goInstance.m")
                   for f, _t, _k, _o in edges), edges


def test_js_class_expression_inner_name_and_namespace_import(
        tmp_path):
    """A class expression's inner name shadows an outer
    same-named class inside the class body (resolving to the
    inner generation's static members when qualified), and a
    relative namespace import resolves into its file while a
    shadowing parameter records unknown_receiver."""
    _, _, conn = _index_files(tmp_path, {
        "utils.js": (
            "export function compute() { return 1; }\n"
            "export class Widget {\n"
            "  send() { return 1; }\n"
            "  static stat() { return 2; }\n}\n"),
        "app.js": (
            "import * as utils from './utils.js';\n"
            "class Client { static send() { return 1; } }\n"
            "const W = class Client {\n"
            "  m() { Client.send(); }\n}\n"
            "const V = class Inner {\n"
            "  static send() { return 1; }\n"
            "  m() { Inner.send(); Inner(); }\n}\n"
            "function shadowed(utils) { utils.compute(); }\n"
            "function g() {\n"
            "  utils.compute();\n"
            "  utils.Widget.stat();\n"
            "  const x = new utils.Widget();\n"
            "  x.send();\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    # Inner name shadows the outer Client: no edge to it.
    assert ("app.js::W.m", "app.js::Client.send",
            "calls", "app.js") not in edges, edges
    assert ("app.js::W.m", "Client.send", "calls",
            "missing_symbol", "app.js") in unresolved, unresolved
    # Qualified inner generation resolves its own statics and
    # constructor.
    assert ("app.js::V.m", "app.js::V.send",
            "calls", "app.js") in edges, edges
    assert ("app.js::V.m", "app.js::V",
            "calls", "app.js") in edges, edges
    # Namespace import resolves; shadowing parameter does not.
    assert ("app.js::g", "utils.js::compute",
            "calls", "app.js") in edges, edges
    assert ("app.js::g", "utils.js::Widget.stat",
            "calls", "app.js") in edges, edges
    assert ("app.js::g", "utils.js::Widget.send",
            "calls", "app.js") in edges, edges
    assert ("app.js::shadowed", "utils.compute", "calls",
            "unknown_receiver", "app.js") in unresolved, unresolved
    assert not any(f == "app.js::shadowed"
                   for f, _t, _k, _o in edges), edges


def test_go_named_results_are_typed_bindings(tmp_path):
    """Named results are typed bindings in the body: they
    resolve by type, shadow a package/type of the same name,
    and lose their evidence on rebinding or closure-late
    rebinding, exactly like typed parameters."""
    _, _, conn = _index_files(tmp_path, {
        "go.mod": "module demo\n\ngo 1.21\n",
        "utils/utils.go": (
            "package utils\n\n"
            "func Compute(s string) int { return len(s) }\n"),
        "main.go": (
            "package main\n\n"
            'import "demo/utils"\n\n'
            "type Handler struct{}\n\n"
            "func (h Handler) Serve() {}\n\n"
            "func named() (h Handler) { h.Serve(); return }\n"
            "func namedPtr() (h *Handler) { h.Serve(); return }\n"
            "func multi() (h, o Handler) {\n"
            "    h.Serve(); o.Serve(); return\n}\n"
            "func shadowPkg() (utils Handler) {\n"
            "    utils.Serve(); return\n}\n"
            "func shadowType() (utils int) {\n"
            '    utils.Compute("x"); return\n}\n'
            "func rebind() (h Handler) {\n"
            "    h = make(); h.Serve(); return\n}\n"
            "func closureLate() (h Handler) {\n"
            "    f := func() { h.Serve() }\n    _ = f\n"
            "    h = make(); return\n}\n"
            "func legit() { utils.Compute(\"x\") }\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    for frm in ("main.go::named", "main.go::namedPtr",
                "main.go::multi", "main.go::shadowPkg"):
        assert (frm, "main.go::Handler::Serve",
                "calls", "main.go") in edges, edges
    assert ("main.go::legit", "utils/utils.go::Compute",
            "calls", "main.go") in edges, edges
    assert ("main.go::shadowType", "utils.Compute", "calls",
            "unknown_receiver", "main.go") in unresolved, \
        unresolved
    for frm in ("main.go::rebind", "main.go::closureLate"):
        assert (frm, "h.Serve", "calls", "unknown_receiver",
                "main.go") in unresolved, unresolved
        assert not any(f == frm for f, _t, _k, _o in edges), edges


def test_rust_scoped_head_namespace_aware_shadowing(tmp_path):
    """Scoped-path heads resolve in the type namespace: a
    local struct/use/type-alias/mod shadows an outer
    type/module, while a let/parameter/fn/const of the same
    name (value namespace) does not."""
    _, _, conn = _index_files(tmp_path, {
        "helper.rs": (
            "pub struct Helper;\n"
            "impl Helper { pub fn run(&self) {} }\n"
            "pub struct Worker;\n"
            "impl Worker { pub fn run(&self) {} }\n"
            "pub fn deep() {}\n"),
        "lib.rs": (
            "struct Worker;\n"
            "impl Worker { fn run(&self) {} }\n"
            "struct Other;\n"
            "impl Other { fn run(&self) {} }\n"
            "type Alias = Other;\n"
            "mod inner {\n"
            "    pub fn deep() {}\n"
            "    pub struct Inner;\n"
            "    impl Inner { pub fn run(&self) {} }\n"
            "}\n"
            "fn local_struct() { struct Worker; Worker::run(); }\n"
            "fn local_struct_impl() {\n"
            "    struct Worker;\n"
            "    impl Worker { fn run(&self) {} }\n"
            "    Worker::run();\n}\n"
            "fn block_shadow() {\n"
            "    { struct Worker; Worker::run(); }\n"
            "    Worker::run();\n}\n"
            "fn local_use() {\n"
            "    use helper::Helper; Helper::run();\n}\n"
            "fn local_use_shadow() {\n"
            "    use helper::Worker; Worker::run();\n}\n"
            "fn local_use_bare() { use helper::deep; deep(); }\n"
            "fn local_alias() {\n"
            "    type Worker = Other; Worker::run();\n}\n"
            "fn top_alias() { Alias::run(); }\n"
            "fn alias_prim() { type W = i32; W::run(); }\n"
            "fn let_shadow() {\n"
            "    let Worker = make(); Worker::run();\n}\n"
            "fn fn_shadow() { fn Worker() {} Worker::run(); }\n"
            "fn const_shadow() {\n"
            "    const Worker: i32 = 1; Worker::run();\n}\n"
            "fn param_shadow(Worker: i32) { Worker::run(); }\n"
            "fn local_mod() {\n"
            "    mod inner { pub fn deep() {} }\n"
            "    inner::deep();\n}\n"
            "fn top_mod() { inner::deep(); inner::Inner::run(); }\n"
            "fn glob() {\n"
            "    use helper::*;\n"
            "    Unknown::run();\n"
            "    Worker::run();\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    # Type-namespace shadows: no edge to the outer Worker.
    assert ("lib.rs::local_struct", "Worker::run", "calls",
            "missing_symbol", "lib.rs") in unresolved, unresolved
    assert not any(f == "lib.rs::local_struct"
                   for f, _t, _k, _o in edges), edges
    assert ("lib.rs::block_shadow", "Worker::run", "calls",
            "missing_symbol", "lib.rs") in unresolved, unresolved
    # ...but the outer binding resumes after the block, and a
    # local impl provides the method inside it.
    assert ("lib.rs::block_shadow", "lib.rs::Worker::run",
            "calls", "lib.rs") in edges, edges
    assert ("lib.rs::local_struct_impl", "lib.rs::Worker::run",
            "calls", "lib.rs") in edges, edges
    # Local use resolves through its path, shadowing the outer.
    assert ("lib.rs::local_use", "helper.rs::Helper::run",
            "calls", "lib.rs") in edges, edges
    assert ("lib.rs::local_use_shadow", "helper.rs::Worker::run",
            "calls", "lib.rs") in edges, edges
    assert ("lib.rs::local_use_bare", "helper.rs::deep",
            "calls", "lib.rs") in edges, edges
    # Type aliases (local and top-level) resolve through.
    for frm in ("lib.rs::local_alias", "lib.rs::top_alias"):
        assert (frm, "lib.rs::Other::run",
                "calls", "lib.rs") in edges, edges
    assert ("lib.rs::alias_prim", "W::run", "calls",
            "missing_symbol", "lib.rs") in unresolved, unresolved
    # Value-namespace names do not shadow the type namespace.
    for frm in ("lib.rs::let_shadow", "lib.rs::fn_shadow",
                "lib.rs::const_shadow", "lib.rs::param_shadow",
                "lib.rs::glob"):
        assert (frm, "lib.rs::Worker::run",
                "calls", "lib.rs") in edges, edges
    # Local and top-level inline modules.
    assert ("lib.rs::local_mod", "lib.rs::deep",
            "calls", "lib.rs") in edges, edges
    assert ("lib.rs::top_mod", "lib.rs::deep",
            "calls", "lib.rs") in edges, edges
    assert ("lib.rs::top_mod", "lib.rs::Inner::run",
            "calls", "lib.rs") in edges, edges
    # Glob import could bind the unknown head: ambiguous.
    assert ("lib.rs::glob", "Unknown::run", "calls",
            "ambiguous_symbol", "lib.rs") in unresolved, unresolved


def test_rust_mut_self_reassignment_invalidates_receiver(tmp_path):
    """`mut self` reassignment invalidates self receiver
    evidence like any known receiver (Self:: is unaffected);
    a nested fn item and an associated function without a
    self parameter have no self evidence."""
    _, _, conn = _index_files(tmp_path, {
        "lib.rs": (
            "struct Worker;\n"
            "impl Worker {\n"
            "    fn run(&self) {}\n"
            "    fn go(mut self) {\n"
            "        self.run();\n"
            "        self = make();\n"
            "        self.run();\n"
            "        Self::run();\n"
            "    }\n"
            "    fn go_rebind(mut self) {\n"
            "        self = make();\n"
            "        self.run();\n"
            "    }\n"
            "    fn go_compound(mut self) {\n"
            "        self += 1;\n"
            "        self.run();\n"
            "    }\n"
            "    fn assoc() { self.run(); Self::run(); }\n"
            "    fn nested(&self) {\n"
            "        fn inner() { self.run(); }\n"
            "    }\n"
            "    fn closure_late(mut self) {\n"
            "        let f = || self.run();\n"
            "        self = make();\n"
            "    }\n"
            "    fn closure_ok(&self) {\n"
            "        let f = || self.run();\n"
            "    }\n"
            "}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert ("lib.rs::Worker::go", "lib.rs::Worker::run",
            "calls", "lib.rs") in edges, edges
    assert ("lib.rs::Worker::go", "self.run", "calls",
            "unknown_receiver", "lib.rs") in unresolved, unresolved
    for frm in ("lib.rs::Worker::go_rebind",
                "lib.rs::Worker::go_compound",
                "lib.rs::Worker::closure_late"):
        assert (frm, "self.run", "calls", "unknown_receiver",
                "lib.rs") in unresolved, unresolved
        assert not any(f == frm for f, _t, _k, _o in edges), edges
    assert ("lib.rs::Worker::assoc", "self.run", "calls",
            "unknown_receiver", "lib.rs") in unresolved, unresolved
    assert ("lib.rs::Worker::assoc", "lib.rs::Worker::run",
            "calls", "lib.rs") in edges, edges
    assert ("lib.rs::Worker::nested::inner", "self.run",
            "calls", "unknown_receiver",
            "lib.rs") in unresolved, unresolved
    assert ("lib.rs::Worker::closure_ok", "lib.rs::Worker::run",
            "calls", "lib.rs") in edges, edges


def test_js_imported_class_static_instance_kind_checked(tmp_path):
    """Static/instance kind is checked cross-file for imported
    and namespace classes — named, aliased, default, .ts, and
    export-const class expressions: instance-via-class and
    static-via-instance are missing_symbol, never edges, while
    the right-kind calls resolve."""
    proj, db, conn = _index_files(tmp_path, {
        "w.js": (
            "export class Widget {\n"
            "  send() { return 1; }\n"
            "  static stat() { return 2; }\n}\n"
            "export const Gadget = class {\n"
            "  send() { return 1; }\n"
            "  static stat() { return 2; }\n};\n"),
        "d.js": (
            "export default class DefaultW {\n"
            "  send() { return 1; }\n"
            "  static stat() { return 2; }\n}\n"),
        "t.ts": (
            "export class TsW {\n"
            "  public send(): number { return 1; }\n"
            "  public static stat(): number { return 2; }\n}\n"),
        "app.js": (
            "import {Widget, Gadget} from './w.js';\n"
            "import {Widget as W} from './w.js';\n"
            "import DefaultW from './d.js';\n"
            "import {TsW} from './t.ts';\n"
            "import * as utils from './w.js';\n"
            "function f() {\n"
            "  Widget.send(); Widget.stat();\n"
            "  const x = new Widget(); x.send(); x.stat();\n"
            "  new Widget().send(); new Widget().stat();\n"
            "  W.send(); W.stat();\n"
            "  const y = new W(); y.send(); y.stat();\n"
            "  DefaultW.send(); DefaultW.stat();\n"
            "  const z = new DefaultW(); z.send(); z.stat();\n"
            "  TsW.send(); TsW.stat();\n"
            "  const q = new TsW(); q.send(); q.stat();\n"
            "  Gadget.send(); Gadget.stat();\n"
            "  const g = new Gadget(); g.send(); g.stat();\n"
            "  utils.Widget.send(); utils.Widget.stat();\n"
            "  const u = new utils.Widget();\n"
            "  u.send(); u.stat();\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    # No member-kind placeholder is ever stored.
    assert not any(t.startswith("__js_member__")
                   for _f, t, _k, _o in edges), edges
    assert not any(raw.startswith("__js_member__")
                   for _f, raw, _k, _r, _o in unresolved), \
        unresolved
    conn.close()
    # Wrong-kind members: missing_symbol with the raw spelling.
    for raw in ("Widget.send", "x.stat", "new Widget().stat",
                "W.send", "y.stat", "DefaultW.send", "z.stat",
                "TsW.send", "q.stat", "Gadget.send", "g.stat",
                "utils.Widget.send", "u.stat"):
        assert ("app.js::f", raw, "calls", "missing_symbol",
                "app.js") in unresolved, unresolved
    # Right-kind controls resolve to the real members.
    for target in ("w.js::Widget.send", "w.js::Widget.stat",
                   "w.js::Gadget.send", "w.js::Gadget.stat",
                   "d.js::DefaultW.send", "d.js::DefaultW.stat",
                   "t.ts::TsW.send", "t.ts::TsW.stat"):
        assert ("app.js::f", target, "calls", "app.js") \
            in edges, edges
    # A kind change in the target file re-resolves the
    # unchanged caller incrementally: send becomes static and
    # stat becomes instance, so the verdicts flip.
    (proj / "w.js").write_text(
        "export class Widget {\n"
        "  static send() { return 1; }\n"
        "  stat() { return 2; }\n}\n"
        "export const Gadget = class {\n"
        "  send() { return 1; }\n"
        "  static stat() { return 2; }\n};\n")
    index_project(str(proj), db)  # incremental, app.js untouched
    conn = connect(db)
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert ("app.js::f", "Widget.send", "calls",
            "missing_symbol", "app.js") not in unresolved, \
        unresolved
    assert ("app.js::f", "x.stat", "calls", "missing_symbol",
            "app.js") not in unresolved, unresolved
    for raw in ("x.send", "Widget.stat", "utils.Widget.stat",
                "u.send"):
        assert ("app.js::f", raw, "calls", "missing_symbol",
                "app.js") in unresolved, unresolved
    assert ("app.js::f", "w.js::Widget.send", "calls",
            "app.js") in edges, edges
    assert ("app.js::f", "w.js::Widget.stat", "calls",
            "app.js") in edges, edges


def test_rust_generic_type_parameters_shadow_scoped_heads(
        tmp_path):
    """Generic type parameters shadow scoped-path heads in the
    type namespace — fn/impl/trait generics, including a
    parameter named like a module — so Worker::run() /
    utils::compute() through the parameter is
    unknown_receiver, never an edge to the shadowed
    type/module.  Unshadowed, value-namespace, and
    nested-item controls keep resolving."""
    _, _, conn = _index_files(tmp_path, {
        "lib.rs": (
            "struct Worker;\n"
            "impl Worker { fn run(&self) {} }\n"
            "struct Other;\n"
            "impl Other { fn run(&self) {} }\n"
            "mod utils { pub fn compute() {} }\n"
            "fn fn_generic<Worker>() { Worker::run(); }\n"
            "fn fn_generic_mod<utils>() { utils::compute(); }\n"
            "fn fn_generic_unknown<T>() { T::run(); }\n"
            "fn fn_generic_bound<Worker: Clone>() {\n"
            "    Worker::run();\n}\n"
            "fn fn_generic_param<Worker>(x: Worker) {\n"
            "    x.run();\n}\n"
            "fn fn_generic_closure<Worker>() {\n"
            "    let f = || Worker::run();\n}\n"
            "fn fn_generic_nested<Worker>() {\n"
            "    fn inner() { Worker::run(); }\n}\n"
            "fn const_generic<const Worker: usize>() {\n"
            "    Worker::run();\n}\n"
            "fn value_name<run>() { Worker::run(); }\n"
            "impl<Worker> Other {\n"
            "    fn impl_generic(&self) { Worker::run(); }\n"
            "    fn impl_generic_method<U>(&self) {\n"
            "        U::run(); Worker::run();\n    }\n"
            "    fn impl_generic_self(&self) {\n"
            "        self.run(); Self::run();\n    }\n}\n"
            "impl<Worker> Worker {\n"
            "    fn generic_self(&self) {\n"
            "        self.run(); Self::run(); Worker::run();\n"
            "    }\n}\n"
            "trait Tr<Worker> {\n"
            "    fn trait_generic(&self) { Worker::run(); }\n"
            "    fn trait_generic_method<U>(&self) {\n"
            "        U::run();\n    }\n}\n"
            "fn legit() { Worker::run(); utils::compute(); }\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    for frm, raw in (
            ("lib.rs::fn_generic", "Worker::run"),
            ("lib.rs::fn_generic_mod", "utils::compute"),
            ("lib.rs::fn_generic_unknown", "T::run"),
            ("lib.rs::fn_generic_bound", "Worker::run"),
            ("lib.rs::fn_generic_param", "x.run"),
            ("lib.rs::fn_generic_closure", "Worker::run"),
            ("lib.rs::Other::impl_generic", "Worker::run"),
            ("lib.rs::Other::impl_generic_method", "U::run"),
            ("lib.rs::Other::impl_generic_method",
             "Worker::run"),
            ("lib.rs::Worker::generic_self", "self.run"),
            ("lib.rs::Worker::generic_self", "Self::run"),
            ("lib.rs::Worker::generic_self", "Worker::run"),
            ("lib.rs::Tr::trait_generic", "Worker::run"),
            ("lib.rs::Tr::trait_generic_method", "U::run")):
        assert (frm, raw, "calls", "unknown_receiver",
                "lib.rs") in unresolved, unresolved
    for frm in ("lib.rs::fn_generic", "lib.rs::fn_generic_mod",
                "lib.rs::fn_generic_unknown",
                "lib.rs::fn_generic_bound",
                "lib.rs::fn_generic_param",
                "lib.rs::fn_generic_closure",
                "lib.rs::Other::impl_generic",
                "lib.rs::Other::impl_generic_method",
                "lib.rs::Worker::generic_self",
                "lib.rs::Tr::trait_generic",
                "lib.rs::Tr::trait_generic_method"):
        assert not any(f == frm for f, _t, _k, _o in edges), \
            edges
    # Controls: nested fn cannot use the outer generic (the
    # outer Worker resolves), a const parameter is value
    # namespace, a generic named like the method does not
    # shadow the type, Self/self stay valid when only the
    # method is generic, and unshadowed heads resolve.
    for frm, target in (
            ("lib.rs::fn_generic_nested::inner",
             "lib.rs::Worker::run"),
            ("lib.rs::const_generic", "lib.rs::Worker::run"),
            ("lib.rs::value_name", "lib.rs::Worker::run"),
            ("lib.rs::Other::impl_generic_self",
             "lib.rs::Other::run"),
            ("lib.rs::legit", "lib.rs::Worker::run"),
            ("lib.rs::legit", "lib.rs::compute")):
        assert (frm, target, "calls", "lib.rs") in edges, edges


def test_js_module_level_tdz_immediate_use(tmp_path):
    """Module-level TDZ: an immediate use before a class/const
    declaration initializes (including in a static block or
    static field referencing a later class, and a constructor
    evidence claim before the class) does not resolve, while
    deferred bodies and hoisted function declarations do."""
    _, _, conn = _index_files(tmp_path, {
        "app.js": (
            "Widget.stat();\n"
            "Widget();\n"
            "new Widget().send();\n"
            "const x = new Widget();\n"
            "x.send();\n"
            "y.send();\n"
            "const y = new Widget();\n"
            "later();\n"
            "function deferred() {\n"
            "  Widget.stat();\n"
            "  const z = new Widget(); z.send();\n}\n"
            "const arrow = () => Widget.stat();\n"
            "hoisted();\n"
            "function hoisted() { return 1; }\n"
            "class Widget {\n"
            "  send() { return 1; }\n"
            "  static stat() { return 2; }\n"
            "  static { Widget.stat(); }\n}\n"
            "const a = new Widget(); a.send(); Widget.stat();\n"
            "class A {\n"
            "  static { Later.stat(); Widget.stat(); }\n"
            "  static field = Later.stat();\n"
            "  instanceField = Later.stat();\n"
            "  method() { Later.stat(); }\n}\n"
            "class Later { static stat() { return 3; } }\n"
            "Later.stat();\n"
            "const later = () => Widget.stat();\n"),
        "const_class.js": (
            "Gadget.stat();\n"
            "const g = new Gadget();\n"
            "g.send();\n"
            "function deferred() { Gadget.stat(); }\n"
            "const Gadget = class {\n"
            "  send() { return 1; }\n"
            "  static stat() { return 2; }\n};\n"
            "Gadget.stat();\n"
            "const h = new Gadget(); h.send();\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    # Immediate TDZ uses: recorded, no edge through the later
    # binding.  Bare constructor/const calls are
    # missing_symbol; member receivers are unknown_receiver.
    for frm, raw, reason, owner in (
            ("app.js::@module", "Widget.stat",
             "unknown_receiver", "app.js"),
            ("app.js::@module", "Widget", "missing_symbol",
             "app.js"),
            ("app.js::@module", "new Widget().send",
             "unknown_receiver", "app.js"),
            ("app.js::@module", "x.send", "unknown_receiver",
             "app.js"),
            ("app.js::@module", "y.send", "unknown_receiver",
             "app.js"),
            ("app.js::@module", "later", "missing_symbol",
             "app.js"),
            ("app.js::A", "Later.stat", "unknown_receiver",
             "app.js"),
            ("const_class.js::@module", "Gadget.stat",
             "unknown_receiver", "const_class.js"),
            ("const_class.js::@module", "g.send",
             "unknown_receiver", "const_class.js")):
        assert (frm, raw, "calls", reason, owner) \
            in unresolved, unresolved
    # Deferred and hoisted controls resolve, as do uses after
    # the declaration and a class's own static block.
    for frm, target, owner in (
            ("app.js::deferred", "app.js::Widget.stat",
             "app.js"),
            ("app.js::deferred", "app.js::Widget.send",
             "app.js"),
            ("app.js::arrow", "app.js::Widget.stat", "app.js"),
            ("app.js::@module", "app.js::hoisted", "app.js"),
            ("app.js::Widget", "app.js::Widget.stat",
             "app.js"),
            ("app.js::@module", "app.js::Widget.send",
             "app.js"),
            ("app.js::@module", "app.js::Widget.stat",
             "app.js"),
            ("app.js::A", "app.js::Widget.stat", "app.js"),
            ("app.js::A", "app.js::Later.stat", "app.js"),
            ("app.js::A.method", "app.js::Later.stat",
             "app.js"),
            ("app.js::@module", "app.js::Later.stat",
             "app.js"),
            ("const_class.js::deferred",
             "const_class.js::Gadget.stat", "const_class.js"),
            ("const_class.js::@module",
             "const_class.js::Gadget.stat", "const_class.js"),
            ("const_class.js::@module",
             "const_class.js::Gadget.send", "const_class.js")):
        assert (frm, target, "calls", owner) in edges, edges


def test_python_walrus_in_immediate_nested_headers(tmp_path):
    """A walrus in an immediately-evaluated nested header —
    def/lambda defaults, parameter/return annotations, class
    bases, metaclass kwargs — rebinds the enclosing receiver
    name and invalidates its evidence.  Walrus in a nested
    body, a lazy generator element, a class body, or a method
    default (class namespace) does not."""
    _, _, conn = _index_files(tmp_path, {
        "app.py": (
            "class Client:\n"
            "    def send(self):\n        return 1\n"
            "class Other:\n"
            "    def send(self):\n        return 2\n"
            "def make():\n    return Other()\n"
            "def def_default():\n"
            "    x = Client()\n"
            "    def g(a=(x := make())):\n        pass\n"
            "    x.send()\n"
            "def lambda_default():\n"
            "    x = Client()\n"
            "    g = lambda a=(x := make()): a\n"
            "    x.send()\n"
            "def param_annotation():\n"
            "    x = Client()\n"
            "    def g(a: (x := make())):\n        pass\n"
            "    x.send()\n"
            "def return_annotation():\n"
            "    x = Client()\n"
            "    def g() -> (x := make()):\n        pass\n"
            "    x.send()\n"
            "def class_base():\n"
            "    x = Client()\n"
            "    class C((x := Other)):\n        pass\n"
            "    x.send()\n"
            "def metaclass_kwarg():\n"
            "    x = Client()\n"
            "    class C(metaclass=(x := type)):\n"
            "        pass\n"
            "    x.send()\n"
            "def nested_lambda_default():\n"
            "    x = Client()\n"
            "    def g(a=(lambda b=(x := make()): b)):\n"
            "        pass\n"
            "    x.send()\n"
            "def comprehension_default():\n"
            "    x = Client()\n"
            "    def g(a=[(x := i) for i in (1,)]):\n"
            "        pass\n"
            "    x.send()\n"
            "def legit():\n"
            "    x = Client()\n"
            "    def g(a=1):\n        pass\n"
            "    x.send()\n"
            "def body_walrus():\n"
            "    x = Client()\n"
            "    def g():\n"
            "        y = (x := make())\n"
            "    x.send()\n"
            "def lambda_body_walrus():\n"
            "    x = Client()\n"
            "    def g(a=lambda: (x := make())):\n"
            "        pass\n"
            "    x.send()\n"
            "def genexp_default():\n"
            "    x = Client()\n"
            "    def g(a=((x := i) for i in (1,))):\n"
            "        pass\n"
            "    x.send()\n"
            "def class_body_walrus():\n"
            "    x = Client()\n"
            "    class C:\n"
            "        y = (x := make())\n"
            "    x.send()\n"
            "def method_default_class_ns():\n"
            "    x = Client()\n"
            "    class C:\n"
            "        def m(self, a=(x := make())):\n"
            "            pass\n"
            "    x.send()\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    for frm in ("app.py::def_default", "app.py::lambda_default",
                "app.py::param_annotation",
                "app.py::return_annotation",
                "app.py::class_base", "app.py::metaclass_kwarg",
                "app.py::nested_lambda_default",
                "app.py::comprehension_default"):
        assert (frm, "x.send", "calls", "unknown_receiver",
                "app.py") in unresolved, unresolved
        assert (frm, "app.py::Client.send", "calls",
                "app.py") not in edges, edges
    for frm in ("app.py::legit", "app.py::body_walrus",
                "app.py::lambda_body_walrus",
                "app.py::genexp_default",
                "app.py::class_body_walrus",
                "app.py::method_default_class_ns"):
        assert (frm, "app.py::Client.send", "calls",
                "app.py") in edges, edges


def test_js_member_kinds_per_top_level_generation(tmp_path):
    """Member kinds are per exported/top-level (or namespace)
    class generation, not file-global by name: a block-scoped,
    function-local, or differently-namespaced same-named class
    does not pollute the top-level class's static/instance
    sets, cross-file or same-file, and a later top-level
    generation replaces the earlier one."""
    _, _, conn = _index_files(tmp_path, {
        "block.js": (
            "export class Widget {\n"
            "  send() { return 1; }\n"
            "  static stat() { return 2; }\n}\n"
            "{ class Widget {\n"
            "    static send() { return 3; }\n"
            "    stat() { return 4; } } }\n"
            "function local() {\n"
            "  class Widget { static send() { return 5; } }\n"
            "}\n"),
        "app_block.js": (
            "import {Widget} from './block.js';\n"
            "function f() {\n"
            "  Widget.send(); Widget.stat();\n"
            "  const x = new Widget(); x.send(); x.stat();\n}\n"),
        "ns.ts": (
            "export class Widget {\n"
            "  send() { return 1; }\n"
            "  static stat() { return 2; }\n}\n"
            "namespace N {\n"
            "  export class Widget {\n"
            "    static send() { return 3; }\n"
            "    stat() { return 4; }\n  }\n}\n"
            "export namespace M {\n"
            "  export class Gadget {\n"
            "    send() { return 5; }\n"
            "    static stat() { return 6; }\n  }\n}\n"
            "function local() {\n"
            "  Widget.send(); Widget.stat();\n"
            "  N.Widget.send(); N.Widget.stat();\n"
            "  const x = new Widget(); x.send(); x.stat();\n"
            "  const y = new N.Widget(); y.send(); y.stat();\n"
            "}\n"),
        "app_ns.ts": (
            "import {Widget} from './ns.ts';\n"
            "import * as ns from './ns.ts';\n"
            "function f() {\n"
            "  Widget.send(); Widget.stat();\n"
            "  ns.Widget.send(); ns.Widget.stat();\n"
            "  ns.M.Gadget.send(); ns.M.Gadget.stat();\n"
            "  const g = new ns.M.Gadget();\n"
            "  g.send(); g.stat();\n}\n"),
        "same.js": (
            "class Widget {\n"
            "  send() { return 1; }\n"
            "  static stat() { return 2; }\n}\n"
            "{ class Widget {\n"
            "    static send() { return 3; }\n"
            "    stat() { return 4; } } }\n"
            "function local() {\n"
            "  Widget.send(); Widget.stat();\n"
            "  const x = new Widget(); x.send(); x.stat();\n"
            "}\n"),
        "gen.js": (
            "var Widget = class {\n"
            "  static send() { return 1; }\n"
            "  stat() { return 2; }\n};\n"
            "Widget.send();\n"
            "const a = new Widget(); a.stat(); a.send();\n"
            "var Widget = class {\n"
            "  send() { return 3; }\n"
            "  static stat() { return 4; }\n};\n"
            "Widget.send(); Widget.stat();\n"
            "const b = new Widget(); b.send(); b.stat();\n"
            "a.stat();\n"
            "export {Widget};\n"),
        "app_gen.js": (
            "import {Widget} from './gen.js';\n"
            "function f() {\n"
            "  Widget.send(); Widget.stat();\n"
            "  const x = new Widget(); x.send(); x.stat();\n}\n"),
        "field.js": (
            "export class Widget {\n"
            "  send = () => 1;\n"
            "  static stat = () => 2;\n}\n"),
        "app_field.js": (
            "import {Widget} from './field.js';\n"
            "function f() {\n"
            "  Widget.send(); Widget.stat();\n"
            "  const x = new Widget(); x.send(); x.stat();\n}\n"),
        "reassign.js": (
            "export class Widget {\n"
            "  send() { return 1; }\n"
            "  static stat() { return 2; }\n}\n"
            "Widget = make();\n"),
        "app_reassign.js": (
            "import {Widget} from './reassign.js';\n"
            "function f() {\n"
            "  Widget.stat();\n"
            "  const x = new Widget(); x.send();\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    # Wrong-kind calls through the top-level generation are
    # missing_symbol even though a same-named block/namespace/
    # function-local class has that member in the other kind.
    for frm, raw, owner in (
            ("app_block.js::f", "Widget.send", "app_block.js"),
            ("app_block.js::f", "x.stat", "app_block.js"),
            ("app_ns.ts::f", "Widget.send", "app_ns.ts"),
            ("app_ns.ts::f", "ns.Widget.send", "app_ns.ts"),
            ("app_ns.ts::f", "ns.M.Gadget.send", "app_ns.ts"),
            ("app_ns.ts::f", "g.stat", "app_ns.ts"),
            ("ns.ts::local", "Widget.send", "ns.ts"),
            ("ns.ts::local", "N.Widget.stat", "ns.ts"),
            ("ns.ts::local", "x.stat", "ns.ts"),
            ("ns.ts::local", "y.send", "ns.ts"),
            ("same.js::local", "Widget.send", "same.js"),
            ("same.js::local", "x.stat", "same.js"),
            ("gen.js::@module", "Widget.send", "gen.js"),
            ("gen.js::@module", "a.send", "gen.js"),
            ("gen.js::@module", "b.stat", "gen.js"),
            ("app_gen.js::f", "Widget.send", "app_gen.js"),
            ("app_gen.js::f", "x.stat", "app_gen.js"),
            ("app_field.js::f", "Widget.send", "app_field.js"),
            ("app_field.js::f", "x.stat", "app_field.js"),
            ("app_reassign.js::f", "Widget.stat",
             "app_reassign.js"),
            ("app_reassign.js::f", "x.send",
             "app_reassign.js")):
        assert (frm, raw, "calls", "missing_symbol", owner) \
            in unresolved, unresolved
    # Right-kind controls resolve, including the namespace
    # generation's own members, each var generation at its
    # point in the file, an instance of the earlier
    # generation after replacement, and arrow fields.
    for frm, target, owner in (
            ("app_block.js::f", "block.js::Widget.stat",
             "app_block.js"),
            ("app_block.js::f", "block.js::Widget.send",
             "app_block.js"),
            ("app_ns.ts::f", "ns.ts::Widget.stat", "app_ns.ts"),
            ("app_ns.ts::f", "ns.ts::M.Gadget.stat",
             "app_ns.ts"),
            ("app_ns.ts::f", "ns.ts::M.Gadget.send",
             "app_ns.ts"),
            ("ns.ts::local", "ns.ts::Widget.stat", "ns.ts"),
            ("ns.ts::local", "ns.ts::N.Widget.send", "ns.ts"),
            ("ns.ts::local", "ns.ts::Widget.send", "ns.ts"),
            ("ns.ts::local", "ns.ts::N.Widget.stat", "ns.ts"),
            ("same.js::local", "same.js::Widget.stat",
             "same.js"),
            ("same.js::local", "same.js::Widget.send",
             "same.js"),
            ("gen.js::@module", "gen.js::Widget.send",
             "gen.js"),
            ("gen.js::@module", "gen.js::Widget.stat",
             "gen.js"),
            ("app_gen.js::f", "gen.js::Widget.stat",
             "app_gen.js"),
            ("app_gen.js::f", "gen.js::Widget.send",
             "app_gen.js"),
            ("app_field.js::f", "field.js::Widget.stat",
             "app_field.js"),
            ("app_field.js::f", "field.js::Widget.send",
             "app_field.js")):
        assert (frm, target, "calls", owner) in edges, edges


def test_js_module_var_use_before_assignment(tmp_path):
    """Module-level `var` (and initializer-less `let`) use
    before its first assignment does not resolve through the
    later class/arrow binding, while deferred bodies, uses
    after the assignment, and a hoisted function sharing the
    name (bare call only) still resolve."""
    _, _, conn = _index_files(tmp_path, {
        "app.js": (
            "Widget.stat();\n"
            "f();\n"
            "new Widget().send();\n"
            "const x = new Widget();\n"
            "x.send();\n"
            "function deferred() {\n"
            "  Widget.stat(); f();\n"
            "  const y = new Widget(); y.send();\n}\n"
            "var Widget = class {\n"
            "  send() { return 1; }\n"
            "  static stat() { return 2; }\n};\n"
            "var f = () => 3;\n"
            "Widget.stat(); f();\n"
            "const z = new Widget(); z.send();\n"),
        "assign.js": (
            "Widget.stat(); f();\n"
            "var Widget; var f;\n"
            "Widget = class {\n"
            "  send() { return 1; }\n"
            "  static stat() { return 2; }\n};\n"
            "f = () => 3;\n"
            "Widget.stat(); f();\n"),
        "let_assign.js": (
            "g(); Gadget.stat();\n"
            "let g; let Gadget;\n"
            "g = () => 1;\n"
            "Gadget = class { static stat() { return 2; } };\n"
            "g(); Gadget.stat();\n"),
        "block_var.js": (
            "f();\n"
            "{ var f = () => 1; }\n"
            "f();\n"
            "h();\n"
            "for (var h = () => 2;;) { break; }\n"
            "h();\n"),
        "hoisted.js": (
            "f();\n"
            "var f = () => 1;\n"
            "function f() { return 2; }\n"
            "f();\n"
            "Widget.stat();\n"
            "var Widget = class {\n"
            "  static stat() { return 3; }\n};\n"
            "function Widget() { return 4; }\n"
            "Widget.stat();\n"),
        "destructure.js": (
            "f();\n"
            "var [f] = [() => 1];\n"
            "f();\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    for frm, raw, reason, owner in (
            ("app.js::@module", "Widget.stat",
             "unknown_receiver", "app.js"),
            ("app.js::@module", "f", "missing_symbol",
             "app.js"),
            ("app.js::@module", "new Widget().send",
             "unknown_receiver", "app.js"),
            ("app.js::@module", "x.send", "unknown_receiver",
             "app.js"),
            ("assign.js::@module", "Widget.stat",
             "unknown_receiver", "assign.js"),
            ("assign.js::@module", "f", "missing_symbol",
             "assign.js"),
            ("let_assign.js::@module", "g", "missing_symbol",
             "let_assign.js"),
            ("let_assign.js::@module", "Gadget.stat",
             "unknown_receiver", "let_assign.js"),
            ("block_var.js::@module", "f", "missing_symbol",
             "block_var.js"),
            ("block_var.js::@module", "h", "missing_symbol",
             "block_var.js"),
            ("hoisted.js::@module", "Widget.stat",
             "unknown_receiver", "hoisted.js"),
            ("destructure.js::@module", "f",
             "missing_symbol", "destructure.js")):
        assert (frm, raw, "calls", reason, owner) \
            in unresolved, unresolved
    # Deferred and after-assignment controls resolve; the
    # hoisted function makes the bare call usable before the
    # var assignment, with no missing_symbol row for it.
    assert not any(raw == "f" and owner == "hoisted.js"
                   for _frm, raw, _k, _r, owner
                   in unresolved), unresolved
    for frm, target, owner in (
            ("app.js::deferred", "app.js::Widget.stat",
             "app.js"),
            ("app.js::deferred", "app.js::f", "app.js"),
            ("app.js::deferred", "app.js::Widget.send",
             "app.js"),
            ("app.js::@module", "app.js::Widget.stat",
             "app.js"),
            ("app.js::@module", "app.js::f", "app.js"),
            ("app.js::@module", "app.js::Widget.send",
             "app.js"),
            ("assign.js::@module", "assign.js::Widget.stat",
             "assign.js"),
            ("assign.js::@module", "assign.js::f",
             "assign.js"),
            ("let_assign.js::@module", "let_assign.js::g",
             "let_assign.js"),
            ("let_assign.js::@module",
             "let_assign.js::Gadget.stat", "let_assign.js"),
            ("block_var.js::@module", "block_var.js::f",
             "block_var.js"),
            ("block_var.js::@module", "block_var.js::h",
             "block_var.js"),
            ("hoisted.js::@module", "hoisted.js::f",
             "hoisted.js"),
            ("hoisted.js::@module", "hoisted.js::Widget.stat",
             "hoisted.js"),
            ("destructure.js::@module", "destructure.js::f",
             "destructure.js")):
        assert (frm, target, "calls", owner) in edges, edges


def test_js_tdz_immediately_invoked_forms(tmp_path):
    """An arrow/function invoked immediately in an immediate
    context — .call/.apply/.bind(), Reflect.apply, array/
    object extraction, comma/conditional/logical, generator
    .next(), static-field/block forms, stored-then-called
    forms, and unknown-callee callbacks — executes before a
    later class initializes, so its TDZ use does not resolve.
    Plainly bound not-yet-called and after-initialization
    controls still resolve; container-stored controls are
    the documented precision loss of the listed-trigger
    escape rule (see test_js_tdz_listed_trigger_escape_rule)."""
    forms = {
        "call.js": "(() => Widget.stat()).call(null);\n",
        "apply.js": "(() => Widget.stat()).apply(null);\n",
        "bind.js": "(() => Widget.stat()).bind(null)();\n",
        "reflect.js":
            "Reflect.apply(() => Widget.stat(), null, []);\n",
        "array.js": "[() => Widget.stat()][0]();\n",
        "object.js": "({f: () => Widget.stat()}).f();\n",
        "object_sub.js": "({f: () => Widget.stat()})['f']();\n",
        "comma.js": "(0, () => Widget.stat())();\n",
        "cond.js":
            "(true ? () => Widget.stat() : () => 1)();\n",
        "logical.js": "(true && (() => Widget.stat()))();\n",
        "generator_next.js":
            "(function* () { Widget.stat(); yield 1; })"
            "().next();\n",
        "static_field_call.js":
            "class A {\n"
            "  static x = (() => Widget.stat()).call(null);\n"
            "}\n",
        "static_block_call.js":
            "class A {\n"
            "  static { [() => Widget.stat()][0](); }\n}\n",
        "callback.js": "foo(() => Widget.stat());\n",
        "stored.js":
            "const g = () => Widget.stat(); g();\n",
        "stored_call.js":
            "const g = () => Widget.stat(); g.call(null);\n",
        "stored_apply.js":
            "const g = () => Widget.stat(); g.apply(null);\n",
        "stored_bind.js":
            "const g = () => Widget.stat(); g.bind(null)();\n",
        "stored_bind_alias.js":
            "const g = () => Widget.stat();\n"
            "const h = g.bind(null); h();\n",
        "stored_reflect.js":
            "const g = () => Widget.stat();\n"
            "Reflect.apply(g, null, []);\n",
        "array_var.js":
            "const arr = [() => Widget.stat()]; arr[0]();\n",
        "object_var.js":
            "const o = {f: () => Widget.stat()}; o.f();\n",
        "comma_stored.js":
            "const g = (0, () => Widget.stat()); g();\n",
        "cond_stored.js":
            "const g = (true ? () => Widget.stat()"
            " : () => 1); g();\n",
        "comma_call.js":
            "const g = () => Widget.stat(); (0, g)();\n",
        "cond_call.js":
            "const g = () => Widget.stat();"
            " (true ? g : g)();\n",
        "generator_decl.js":
            "function* g() { Widget.stat(); yield 1; }\n"
            "g().next();\n",
        "generator_it.js":
            "const it = (function* () {\n"
            "  Widget.stat(); yield 1; })();\n"
            "it.next();\n",
        "generator_fn.js":
            "const g = function* () {\n"
            "  Widget.stat(); yield 1; };\n"
            "g().next();\n",
        "static_field.js":
            "class A { static f = () => Widget.stat(); }\n"
            "A.f();\n",
        "static_method.js":
            "class A { static f() { Widget.stat(); } }\n"
            "A.f();\n",
        "static_field_in_static.js":
            "class A {\n"
            "  static f = () => Widget.stat();\n"
            "  static x = A.f();\n}\n",
        "instance_method.js":
            "class A { f() { Widget.stat(); } }\n"
            "new A().f();\n",
        "constructor.js":
            "class A { constructor() { Widget.stat(); } }\n"
            "new A();\n",
        "instance_field.js":
            "class A { x = (() => Widget.stat())(); }\n"
            "new A();\n",
        "getter.js":
            "class A {\n"
            "  static get f() { Widget.stat(); return 1; }\n"
            "}\nA.f;\n",
        "transitive.js":
            "const g = () => Widget.stat();\n"
            "const f = () => g(); f();\n",
        "function_decl.js":
            "function g() { Widget.stat(); } g();\n",
        "default_param.js":
            "const g = (a = () => Widget.stat()) => a();\n"
            "g();\n",
        "object_method_inline.js":
            "({f() { Widget.stat(); }}).f();\n",
        "class_expr_static.js":
            "(class { static f() { Widget.stat(); } }).f();\n",
        "super_method.js":
            "class A { static f() { Widget.stat(); } }\n"
            "class B extends A {\n"
            "  static g() { super.f(); }\n}\nB.g();\n",
        "static_this.js":
            "class A {\n"
            "  static f() { Widget.stat(); }\n"
            "  static { this.g(); }\n"
            "  static g() { this.f(); }\n}\n",
    }
    files = {
        name: code
        + "class Widget { static stat() { return 1; } }\n"
        + "const later = () => Widget.stat();\n"
        for name, code in forms.items()}
    files["deferred.js"] = (
        "const g = () => Widget.stat();\n"
        "function d() { g(); Widget.stat(); }\n"
        "class A { static f = () => Widget.stat(); }\n"
        "const arr = [() => Widget.stat()];\n"
        "const o = {f: () => Widget.stat()};\n"
        "const it = (function* () {\n"
        "  Widget.stat(); yield 1; })();\n"
        "class Widget { static stat() { return 1; } }\n"
        "g(); A.f(); arr[0](); o.f(); it.next();\n"
        "const later = () => Widget.stat();\n")
    _, _, conn = _index_files(tmp_path, files)
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    for name in forms:
        assert any(raw == "Widget.stat"
                   and reason == "unknown_receiver"
                   and owner == name
                   for _frm, raw, _k, reason, owner
                   in unresolved), (name, unresolved)
        # Only the deferred `later` arrow resolves to stat.
        assert {(frm, target) for frm, target, _k, owner
                in edges
                if owner == name
                and target == f"{name}::Widget.stat"} == \
            {(f"{name}::later", f"{name}::Widget.stat")}, \
            (name, edges)
    # Deferred controls: plainly bound callables called only
    # after the class initializes (or from a deferred body)
    # resolve.  Precision loss by design (listed-trigger
    # escape rule): the container-stored arrows (`arr`, `o`)
    # read unresolved even though they are only called after
    # initialization, because storing a callable in a
    # container in an immediate context is one of the listed
    # triggers treated as invoked-at-escape.
    assert any(raw == "Widget.stat"
               and reason == "unknown_receiver"
               and owner == "deferred.js"
               for _frm, raw, _k, reason, owner
               in unresolved), unresolved
    for frm in ("deferred.js::g", "deferred.js::d",
                "deferred.js::A.f", "deferred.js::later"):
        assert (frm, "deferred.js::Widget.stat", "calls",
                "deferred.js") in edges, edges


def test_js_tdz_listed_trigger_escape_rule(tmp_path):
    """Listed-trigger conservative rule: a callable stored
    in a container, copied, or escaping to unknown code in
    an immediate context through one of the listed triggers
    is treated as invoked at the escape point, so a
    reference inside it to a not-yet-initialised module
    binding is unresolved in these fixtures, and indexing
    does not crash.  This is not a complete model — the
    out-of-scope families that may still resolve through
    the later binding (await/thenables, coercion protocols,
    dynamic member dispatch, compound/update/for-target
    setters, wrapped-instance provenance, JSX
    children/render props/component references, TS
    angle-bracket assertions, circular imports, dynamic
    code) and the precision losses (arithmetic augmented
    assignment, destructuring/parameter defaults, escaping
    class/instance marking all members,
    async-after-await/Promise.then/setTimeout) are named
    in docs/languages.md.  Covers the crash
    repros (Array.from/new Map/Set/WeakSet/spread call/
    String.replace callback/Symbol.iterator spread), the
    destructuring/logical-assignment/generator-consumption/
    getter/conditional-var forms, and mainstream chains,
    copy APIs, escapes, callback params, computed keys,
    class-in-container, setter-via-Object.assign,
    defineProperty getter, descriptor .value(), tagged
    templates, and push-then-escape.  Plain named bindings
    and escapes after initialization still resolve; the
    precision loss is container/copy/escape forms that in
    fact only run after initialization (asserted in
    test_js_tdz_immediately_invoked_forms)."""
    forms = {
        # Crash repros: plain forms must simply index.
        "plain.js":
            "const a = Array.from([1, 2]);\n"
            "const m = new Map([[1, 2]]);\n"
            "const s = new Set([1]);\n"
            "const w = new WeakSet();\n"
            "foo(...[1, 2]);\n"
            "const g = () => Widget.stat();\n",
        "array_from.js": "Array.from([() => Widget.stat()]);\n",
        "new_map.js":
            "new Map([['f', () => Widget.stat()]]);\n",
        "new_set.js": "new Set([() => Widget.stat()]);\n",
        "weakset_add.js":
            "const w = new WeakSet();\n"
            "w.add(() => Widget.stat());\n",
        "spread_call.js": "foo(...[() => Widget.stat()]);\n",
        "replace.js":
            "'a'.replace('a', () => Widget.stat());\n",
        "symbol_iterator.js":
            "const it = { [Symbol.iterator]: function* () {\n"
            "  Widget.stat(); yield 1; } };\n"
            "const xs = [...it];\n",
        # Destructuring / logical assignment / generators /
        # getters / conditional var.
        "destructure_extract.js":
            "const {f} = {f: () => Widget.stat()}; f();\n",
        "destructure_stored.js":
            "const o = {f: () => Widget.stat()};\n"
            "const {f} = o; f();\n",
        "logical_assign.js":
            "const o = {}; o.f ??= () => Widget.stat();\n"
            "o.f();\n",
        "member_store.js":
            "const o = {}; o.f = () => Widget.stat(); o.f();\n",
        "generator_spread.js":
            "function* g() { Widget.stat(); yield 1; }\n"
            "const xs = [...g()];\n",
        "generator_for_of.js":
            "function* g() { Widget.stat(); yield 1; }\n"
            "for (const x of g()) {}\n",
        "generator_destructure.js":
            "function* g() { Widget.stat(); yield 1; }\n"
            "const [x] = g();\n",
        "generator_escape.js":
            "function* g() { Widget.stat(); yield 1; }\n"
            "const it = g(); foo(it);\n",
        "getter_destructure.js":
            "const {x} = {get x() {\n"
            "  Widget.stat(); return 1; }};\n",
        "getter_spread.js":
            "const p = {...{get x() {\n"
            "  Widget.stat(); return 1; }}};\n",
        "conditional_var.js":
            "var g; if (true) { g = () => Widget.stat(); }\n"
            "g();\n",
        "conditional_var_ternary.js":
            "var g = true ? () => Widget.stat() : () => 1;\n"
            "g();\n",
        "default_destructure.js":
            "const {f = () => Widget.stat()} = {}; f();\n",
        # Chains, copy APIs, escape, callback params,
        # computed keys, class-in-container.
        "chain.js": "foo(bar(() => Widget.stat()));\n",
        "chain_call.js": "foo()(() => Widget.stat());\n",
        "copy_spread.js":
            "const o = {f: () => Widget.stat()};\n"
            "const p = {...o}; p.f();\n",
        "copy_assign_api.js":
            "Object.assign({}, {f: () => Widget.stat()});\n",
        "copy_alias.js":
            "const g = () => Widget.stat();\n"
            "const h = g; h();\n",
        "escape_object.js": "foo({f: () => Widget.stat()});\n",
        "escape_stored.js":
            "const g = () => Widget.stat(); foo(g);\n",
        "callback_param.js":
            "function run(cb) { cb(); }\n"
            "run(() => Widget.stat());\n",
        "computed_key.js":
            "const k = 'f';\n"
            "const o = {[k]: () => Widget.stat()}; o[k]();\n",
        "class_in_container.js":
            "const arr = [class {\n"
            "  static f() { Widget.stat(); } }];\n"
            "arr[0].f();\n",
        "class_escape.js":
            "foo(class { f() { Widget.stat(); } });\n",
        "instance_escape_getter.js":
            "class A { get x() {\n"
            "  Widget.stat(); return 1; } }\n"
            "const a = new A(); const {...p} = a;\n",
        # Setter/getter/descriptor/tagged/push forms.
        "setter_object_assign.js":
            "Object.assign({}, {set f(v) { Widget.stat(); }});\n",
        "define_property_getter.js":
            "Object.defineProperty({}, 'x',\n"
            "  {get() { Widget.stat(); return 1; }});\n",
        "descriptor_value.js":
            "const o = {f: () => Widget.stat()};\n"
            "Object.getOwnPropertyDescriptor(o, 'f')"
            ".value();\n",
        "tagged_template.js":
            "foo`${() => Widget.stat()}`;\n",
        "push_then_escape.js":
            "const arr = []; arr.push(() => Widget.stat());\n"
            "foo(arr);\n",
        "map_set.js":
            "const m = new Map();\n"
            "m.set('f', () => Widget.stat()); m.get('f')();\n",
    }
    files = {
        name: code
        + "class Widget { static stat() { return 1; } }\n"
        + "const later = () => Widget.stat();\n"
        for name, code in forms.items()}
    # Controls: escapes/copies after initialization, and a
    # plain named binding, still resolve.
    files["after_init.js"] = (
        "class Widget { static stat() { return 1; } }\n"
        "const o = {f: () => Widget.stat()};\n"
        "foo(o); o.f();\n"
        "const g = () => Widget.stat();\n"
        "const h = g; foo(h);\n")
    files["plain_binding.js"] = (
        "const g = () => Widget.stat();\n"
        "function d() { Widget.stat(); }\n"
        "class A { static f = () => Widget.stat();\n"
        "          m() { Widget.stat(); } }\n"
        "class Widget { static stat() { return 1; } }\n"
        "g(); A.f(); new A().m();\n")
    _, _, conn = _index_files(tmp_path, files)
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    for name in forms:
        if name == "plain.js":
            # No escaping callable: the plain binding
            # resolves, nothing is unresolved, and the
            # crash-repro expressions indexed fine.
            assert not any(raw == "Widget.stat"
                           and owner == name
                           for _frm, raw, _k, _r, owner
                           in unresolved), unresolved
            continue
        assert any(raw == "Widget.stat"
                   and reason == "unknown_receiver"
                   and owner == name
                   for _frm, raw, _k, reason, owner
                   in unresolved), (name, unresolved)
        # Only the deferred `later` arrow resolves to stat.
        assert {(frm, target) for frm, target, _k, owner
                in edges
                if owner == name
                and target == f"{name}::Widget.stat"} == \
            {(f"{name}::later", f"{name}::Widget.stat")}, \
            (name, edges)
    assert not any(raw == "Widget.stat"
                   and owner in ("after_init.js",
                                 "plain_binding.js")
                   for _frm, raw, _k, _r, owner
                   in unresolved), unresolved
    for frm, owner in (("after_init.js::g", "after_init.js"),
                       ("plain_binding.js::g",
                        "plain_binding.js"),
                       ("plain_binding.js::d",
                        "plain_binding.js"),
                       ("plain_binding.js::A.f",
                        "plain_binding.js"),
                       ("plain_binding.js::A.m",
                        "plain_binding.js")):
        assert (frm, f"{owner}::Widget.stat", "calls",
                owner) in edges, edges


@pytest.mark.timing
def test_js_branching_container_fast_and_unresolved(tmp_path):
    """Branching container chain o0..o12 escaped to unknown
    code: indexing is fast (no exponential path
    enumeration) and the TDZ reference inside is unresolved,
    not resolved through the later binding."""
    import time
    code = "const o0 = {f: () => Widget.stat()};\n" + "".join(
        f"const o{i} = {{a: o{i - 1}, b: o{i - 1}}};\n"
        for i in range(1, 13))
    code += ("foo(o12);\n"
             "class Widget { static stat() { return 1; } }\n"
             "const later = () => Widget.stat();\n")
    start = time.monotonic()
    _, _, conn = _index_files(tmp_path, {"branch.js": code})
    elapsed = time.monotonic() - start
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    # 10s, not 2s: the guard is against exponential blowup (which
    # takes orders of magnitude longer), and a tight bound flakes
    # on loaded CI runners. Marked timing for flake triage.
    assert elapsed < 10.0, elapsed
    assert any(raw == "Widget.stat"
               and reason == "unknown_receiver"
               and owner == "branch.js"
               for _frm, raw, _k, reason, owner
               in unresolved), unresolved
    assert {(frm, target) for frm, target, _k, owner in edges
            if target == "branch.js::Widget.stat"} == \
        {("branch.js::later", "branch.js::Widget.stat")}, edges


# ── resolver quality (PR C): G02/G04/G05/G10, C05/C10 ───────────────────────

def test_js_default_import_resolves_through_export_table(tmp_path):
    """G02: a default import under any alias resolves to the
    exported symbol (named, anonymous, identifier, and
    `export {x as default}` forms, class methods included);
    no default export is missing_symbol, never an alias guess."""
    _, _, conn = _index_files(tmp_path, {
        "math.js": "export default function calculate(x) "
                   "{ return x * 2; }\n",
        "anon.js": "export default (x) => x * 3;\n",
        "ident.js": ("function calc(x) { return x; }\n"
                     "export default calc;\n"),
        "brace.js": ("function calc(x) { return x; }\n"
                     "export { calc as default };\n"),
        "widget.js": ("export default class Widget {\n"
                      "  send() { return 1; }\n}\n"),
        "nodefault.js": "export function other() { return 1; }\n",
        "app.js": (
            'import transform from "./math.js";\n'
            'import anon from "./anon.js";\n'
            'import viaIdent from "./ident.js";\n'
            'import viaBrace from "./brace.js";\n'
            'import W from "./widget.js";\n'
            'import missing from "./nodefault.js";\n'
            "export function run() {\n"
            "  const w = new W(); w.send();\n"
            "  return transform(1) + anon(1) + viaIdent(1)\n"
            "       + viaBrace(1) + missing(1);\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    for target in ("math.js::calculate", "anon.js::default",
                   "ident.js::calc", "brace.js::calc",
                   "widget.js::Widget.send"):
        assert ("app.js::run", target, "calls", "app.js") \
            in edges, edges
    assert not any(to.startswith("app.js") or "transform" in to
                   for _f, to, _k, _o in edges), edges
    assert ("app.js::run", "nodefault.js::default", "calls",
            "missing_symbol", "app.js") in unresolved, unresolved


def test_js_extensionless_imports_enumerate_candidates(tmp_path):
    """G04: extensionless specifiers resolve to the one
    eligible indexed file (any extension, or index file);
    several eligible files is ambiguous_symbol, none is
    missing_module, and an explicit extension is exact."""
    _, _, conn = _index_files(tmp_path, {
        "a/widget.tsx": "export function render() { return 1; }\n",
        "a/screen.tsx": (
            'import { render } from "./widget";\n'
            "export function run() { return render(); }\n"),
        "b/widget/index.ts":
            "export function render() { return 1; }\n",
        "b/screen.js": (
            'import { render } from "./widget";\n'
            "export function run() { return render(); }\n"),
        "c/widget.ts": "export function render() { return 1; }\n",
        "c/widget.js": "export function render() { return 2; }\n",
        "c/screen.tsx": (
            'import { render } from "./widget";\n'
            "export function run() { return render(); }\n"),
        "d/screen.tsx": (
            'import { render } from "./widget";\n'
            "export function run() { return render(); }\n"),
        "e/widget.ts": "export function render() { return 1; }\n",
        "e/screen.ts": (
            'import { render } from "./widget.js";\n'
            "export function run() { return render(); }\n"),
        "f/math.ts":
            "export default function calculate(x) { return x; }\n",
        "f/app.js": (
            'import transform from "./math";\n'
            "export function run() { return transform(1); }\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert ("a/screen.tsx::run", "a/widget.tsx::render",
            "calls", "a/screen.tsx") in edges, edges
    assert ("b/screen.js::run", "b/widget/index.ts::render",
            "calls", "b/screen.js") in edges, edges
    assert ("f/app.js::run", "f/math.ts::calculate",
            "calls", "f/app.js") in edges, edges
    assert ("c/screen.tsx::run", "c/widget::render", "calls",
            "ambiguous_symbol", "c/screen.tsx") \
        in unresolved, unresolved
    assert ("d/screen.tsx::run", "d/widget::render", "calls",
            "missing_module", "d/screen.tsx") \
        in unresolved, unresolved
    # Explicit .js does not fall back to the .ts source.
    assert ("e/screen.ts::run", "e/widget.js::render", "calls",
            "missing_module", "e/screen.ts") \
        in unresolved, unresolved


def test_js_reexports_and_namespace_extensionless(tmp_path):
    """Re-export chains (named, default-as-named, star) and
    extensionless namespace imports resolve to the defining
    symbol; two star sources exporting one name is ambiguous."""
    _, _, conn = _index_files(tmp_path, {
        "core.js": ("export function calc(x) { return x; }\n"
                    "export default function main(x) "
                    "{ return x; }\n"),
        "facade.js": 'export { calc } from "./core.js";\n',
        "facade2.js":
            'export { default as calc } from "./core.js";\n',
        "facade3.js": 'export * from "./core.js";\n',
        "utils.ts": "export function compute() { return 1; }\n",
        "other.js": "export function calc(x) { return x; }\n",
        "facade4.js": ('export * from "./core.js";\n'
                       'export * from "./other.js";\n'),
        "app.js": (
            'import { calc } from "./facade.js";\n'
            'import { calc as calc2 } from "./facade2.js";\n'
            'import { calc as calc3 } from "./facade3.js";\n'
            'import { calc as calc4 } from "./facade4.js";\n'
            'import * as utils from "./utils";\n'
            "export function run() {\n"
            "  return calc(1) + calc2(1) + calc3(1)\n"
            "       + calc4(1) + utils.compute();\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert ("app.js::run", "core.js::calc", "calls",
            "app.js") in edges, edges
    assert ("app.js::run", "core.js::main", "calls",
            "app.js") in edges, edges
    assert ("app.js::run", "utils.ts::compute", "calls",
            "app.js") in edges, edges
    assert ("app.js::run", "facade4.js::calc", "calls",
            "ambiguous_symbol", "app.js") in unresolved, unresolved


def test_go_sibling_package_calls(tmp_path):
    """G05: bare calls, known-type methods, and type-named
    methods resolve to sibling files of the same package;
    a different package in the directory, a _test.go-only
    declaration, and a shadowed name never resolve, and a
    missing name is recorded missing_symbol (builtins are
    not recorded, a sibling builtin shadow is)."""
    _, _, conn = _index_files(tmp_path, {
        "go.mod": "module example.com/demo\n",
        "server/handler.go": (
            "package server\n\n"
            "func Handle() {\n"
            "    Validate()\n"
            "    h := &Handler{}\n"
            "    h.Serve()\n"
            "    Handler.Serve()\n"
            "    println(1)\n"
            "    len(\"x\")\n"
            "    Missing()\n"
            "}\n"
            "func Shadowed() {\n"
            "    Validate := func() {}\n"
            "    Validate()\n"
            "}\n"),
        "server/validate.go": (
            "package server\n\n"
            "func Validate() {}\n"
            "type Handler struct{}\n"
            "func (h *Handler) Serve() {}\n"
            "func len(s string) int { return 0 }\n"),
        "server/extra_test.go": (
            "package server\n\nfunc TestOnly() {}\n"),
        "server/caller.go": (
            "package server\n\n"
            "func CallTest() { TestOnly() }\n"),
        "other/a.go": (
            "package other\n\nfunc Run() { Validate() }\n"),
        "other/b.go": (
            "package different\n\nfunc Validate() {}\n"),
        "server/generic.go": (
            "package server\n\n"
            "type Servicer interface{ Serve() }\n"
            "func Run[T Servicer](h T) { h.Serve() }\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert ("server/handler.go::Handle",
            "server/validate.go::Validate", "calls",
            "server/handler.go") in edges, edges
    assert ("server/handler.go::Handle",
            "server/validate.go::Handler::Serve", "calls",
            "server/handler.go") in edges, edges
    # Sibling declaration shadowing the builtin resolves.
    assert ("server/handler.go::Handle",
            "server/validate.go::len", "calls",
            "server/handler.go") in edges, edges
    assert ("server/handler.go::Handle", "Missing", "calls",
            "missing_symbol", "server/handler.go") \
        in unresolved, unresolved
    assert ("server/handler.go::Shadowed", "Validate",
            "calls", "unknown_receiver", "server/handler.go") \
        in unresolved, unresolved
    assert ("server/caller.go::CallTest", "TestOnly", "calls",
            "missing_symbol", "server/caller.go") \
        in unresolved, unresolved
    assert ("other/a.go::Run", "Validate", "calls",
            "missing_symbol", "other/a.go") in unresolved, \
        unresolved
    # A generic type parameter is not a package type: no
    # sibling lookup, no missing_symbol verdict for type T
    # (the unknown receiver is noise-gated here because
    # Serve is not a known declaration in the file).
    assert not any(frm == "server/generic.go::Run"
                   for frm, _t, _k, _o in edges), edges
    assert not any(frm == "server/generic.go::Run"
                   and reason == "missing_symbol"
                   for frm, _raw, _k, reason, _o
                   in unresolved), unresolved
    # The plain builtin is neither an edge nor unresolved.
    assert not any(raw == "println"
                   for _f, raw, _k, _r, _o in unresolved), \
        unresolved


def test_python_reexport_module_level_only(tmp_path):
    """G10: only module-level imports are re-exports.  Nested
    (function/class) imports do not redirect another file's
    reference; a later module-level binding shadows an
    earlier re-export and vice versa."""
    _, _, conn = _index_files(tmp_path, {
        "impl.py": "def calculate():\n    return 1\n",
        "nested.py": ("def initialize():\n"
                      "    from impl import calculate\n"
                      "    return calculate()\n"),
        "classbody.py": ("class C:\n"
                         "    from impl import calculate\n"),
        "facade.py": "from impl import calculate\n",
        "alias.py": "from impl import calculate as calc\n",
        "shadowed.py": ("from impl import calculate\n\n"
                        "def calculate():\n    return 2\n"),
        "overridden.py": ("def calculate():\n    return 2\n\n"
                          "from impl import calculate\n"),
        "app.py": (
            "from nested import calculate as a\n"
            "from classbody import calculate as b\n"
            "from facade import calculate as c\n"
            "from alias import calc as d\n"
            "from shadowed import calculate as e\n"
            "from overridden import calculate as f\n\n"
            "def run():\n"
            "    return a() + b() + c() + d() + e() + f()\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    # The nested import still resolves inside its own function.
    assert ("nested.py::initialize", "impl.py::calculate",
            "calls", "nested.py") in edges, edges
    assert ("app.py::run", "impl.py::calculate", "calls",
            "app.py") in edges, edges
    assert ("app.py::run", "shadowed.py::calculate", "calls",
            "app.py") in edges, edges
    assert ("app.py::run", "nested.py::calculate", "calls",
            "missing_symbol", "app.py") in unresolved, unresolved
    assert ("app.py::run", "classbody.py::calculate", "calls",
            "missing_symbol", "app.py") in unresolved, unresolved
    # overridden.py's import is the final binding, so f()
    # edges to impl, not to the shadowed local definition:
    # exactly the impl edge above covers c/d/f, and no edge
    # to overridden.py::calculate exists.
    assert not any(to == "overridden.py::calculate"
                   for _f, to, _k, _o in edges), edges


def test_file_blast_seeds_declarations_and_json_full_ids(tmp_path):
    """C05/C10: blast on a file seeds every declaration in
    it; JSON hops/callers/show carry canonical full IDs; an
    unknown blast target is an error, not empty success."""
    _, _, conn = _index_files(tmp_path, {
        "lib.py": ("def helper():\n    return 1\n\n"
                   "def other():\n    return helper()\n"),
        "app.py": ("from lib import helper\n\n"
                   "def run():\n    return helper()\n\n"
                   "def top():\n    return run()\n"),
    })
    blast = json.loads(query_blast(conn, "lib.py", hops=2,
                                   as_json=True))
    assert blast["target"] == "lib.py::@module", blast
    assert blast["seed_ids"] == ["lib.py::@module",
                                  "lib.py::helper",
                                  "lib.py::other"], blast
    # Intra-file caller (other) is a seed, not affected.
    assert blast["hops"] == {"1": ["app.py::run"],
                              "2": ["app.py::top"]}, blast
    callers = json.loads(query_callers(conn, "helper",
                                       as_json=True))
    assert callers["callers"][0]["callers"] == [
        "app.py::run", "lib.py::other"], callers
    shown = json.loads(query_show(conn, "run", as_json=True))
    assert [c["id"] for c in shown["callers"]] == [
        "app.py::top"], shown
    assert [c["id"] for c in shown["callees"]] == [
        "lib.py::helper"], shown
    missing = json.loads(query_blast(conn, "nope.py",
                                     as_json=True))
    assert "error" in missing, missing
    assert "No symbol or file" in query_blast(conn, "nope.py")
    conn.close()


def test_go_package_clause_parsed_not_regex(tmp_path):
    """The package clause comes from the parse tree: a block
    comment mentioning `package server` before the real
    `package other` must not fabricate sibling or
    cross-package edges, and a >8KB header comment must not
    lose a real sibling."""
    _, _, conn = _index_files(tmp_path, {
        "go.mod": "module example.com/demo\n",
        "server/a.go": ("package server\n\n"
                        "func Handle() { Validate() }\n"),
        "server/b.go": ("/*\npackage server\n*/\n"
                        "package other\n\nfunc Validate() {}\n"),
        "app/main.go": (
            "package main\n\n"
            'import "example.com/demo/server"\n\n'
            "func main() { server.Validate() }\n"),
        "app2/main.go": (
            "package main\n\n"
            'import server "example.com/demo/server"\n\n'
            "func main() { server.Validate() }\n"),
        "big/a.go": ("package big\n\n"
                     "func Handle() { Validate() }\n"),
        "big/b.go": ("/*" + "x" * 9000 + "*/\n"
                     "package big\n\nfunc Validate() {}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert not any(to == "server/b.go::Validate" and
                   frm in ("server/a.go::Handle",
                           "app/main.go::main")
                   for frm, to, _k, _o in edges), edges
    assert ("server/a.go::Handle", "Validate", "calls",
            "missing_symbol", "server/a.go") in unresolved, \
        unresolved
    assert ("app/main.go::main", "example.com/demo/server::Validate",
            "calls", "missing_symbol", "app/main.go") \
        in unresolved, unresolved
    assert ("big/a.go::Handle", "big/b.go::Validate", "calls",
            "big/a.go") in edges, edges
    # An explicit alias makes the selector valid whatever the
    # real package clause says.
    assert ("app2/main.go::main", "server/b.go::Validate",
            "calls", "app2/main.go") in edges, edges


def test_go_promoted_and_interface_methods_documented_limit(tmp_path):
    """Documented limit: promoted methods (embedded fields)
    and interface-typed receivers do not resolve; they are
    recorded missing_symbol, never guessed."""
    _, _, conn = _index_files(tmp_path, {
        "server/a.go": (
            "package server\n\n"
            "type Base struct{}\n"
            "func (b Base) Serve() {}\n"
            "type Handler struct{ Base }\n"
            "type Servicer interface{ Serve() }\n"
            "func Run(h Handler, s Servicer) {\n"
            "    h.Serve()\n    s.Serve()\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert not any(frm == "server/a.go::Run"
                   for frm, _t, _k, _o in edges), edges
    assert ("server/a.go::Run", "h.Serve", "calls",
            "missing_symbol", "server/a.go") in unresolved, \
        unresolved
    assert ("server/a.go::Run", "s.Serve", "calls",
            "missing_symbol", "server/a.go") in unresolved, \
        unresolved


def test_python_conditional_reexports_are_ambiguous(tmp_path):
    """Conditional module-level import bindings never redirect
    to the fallback/last branch: try/except and if/else with
    differing targets, a lone `if False:` import, and a
    conditional import competing with a local def are all
    ambiguous_symbol.  A later unconditional binding (or a
    conditional re-import of the unconditional target) still
    resolves."""
    proj, db, conn = _index_files(tmp_path, {
        "impl.py": "def calculate():\n    return 1\n",
        "fallback.py": "def calculate():\n    return 2\n",
        "tryfacade.py": (
            "try:\n    from impl import calculate\n"
            "except ImportError:\n"
            "    from fallback import calculate\n"),
        "iffacade.py": (
            "import sys\n"
            "if sys.version_info > (3, 0):\n"
            "    from impl import calculate\n"
            "else:\n    from fallback import calculate\n"),
        "falsefacade.py": (
            "if False:\n    from impl import calculate\n"),
        "condthenlocal.py": (
            "try:\n    from impl import calculate\n"
            "except ImportError:\n    pass\n\n"
            "def calculate():\n    return 9\n"),
        "localthencond.py": (
            "def calculate():\n    return 9\n\n"
            "try:\n    from impl import calculate\n"
            "except ImportError:\n    pass\n"),
        "settled.py": (
            "if False:\n    from fallback import calculate\n"
            "from impl import calculate\n"),
        "sameagain.py": (
            "from impl import calculate\n"
            "if True:\n    from impl import calculate\n"),
        "app.py": (
            "from tryfacade import calculate as a\n"
            "from iffacade import calculate as b\n"
            "from falsefacade import calculate as c\n"
            "from condthenlocal import calculate as d\n"
            "from localthencond import calculate as e\n"
            "from settled import calculate as f\n"
            "from sameagain import calculate as g\n\n"
            "def run():\n"
            "    return a() + b() + c() + d() + e() + f() + g()\n"),
        "wildapp.py": (
            "from tryfacade import *\n\n"
            "def run():\n    return calculate()\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    for facade in ("tryfacade", "iffacade", "falsefacade",
                   "localthencond"):
        assert ("app.py::run", f"{facade}.py::calculate",
                "calls", "ambiguous_symbol", "app.py") \
            in unresolved, unresolved
    # condthenlocal's later unconditional def is the final
    # binding, so d() edges to it.
    assert ("app.py::run", "condthenlocal.py::calculate",
            "calls", "app.py") in edges, edges
    # settled/sameagain resolve to impl; no edge to fallback.
    assert ("app.py::run", "impl.py::calculate", "calls",
            "app.py") in edges, edges
    assert not any(to == "fallback.py::calculate"
                   for _f, to, _k, _o in edges), edges
    assert ("wildapp.py::run", "calculate", "calls",
            "ambiguous_symbol", "wildapp.py") in unresolved, \
        unresolved
    # Incremental: the ambiguous sentinel persists in meta, so
    # reindexing only the caller keeps the verdict.
    (proj / "app.py").write_text(
        (proj / "app.py").read_text() + "\n# touch\n")
    index_project(str(proj), db)
    conn = connect(db)
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    conn.close()
    assert ("app.py::run", "tryfacade.py::calculate", "calls",
            "ambiguous_symbol", "app.py") in unresolved, \
        unresolved
    assert not any(to == "fallback.py::calculate"
                   for _f, to, _k, _o in edges), edges


def test_js_star_diamond_and_ambiguity_propagation(tmp_path):
    """`export *` diamonds resolve in linear (memoized) time,
    and ambiguity inside a star chain propagates as
    ambiguous_symbol instead of being swallowed into a
    missing_symbol or a by-name edge to an unexported local."""
    files = {
        "leaf.js": "export function calc() { return 1; }\n",
        "app.js": ('import { calc } from "./l0a.js";\n'
                   "export function run() { return calc(); }\n"),
        "a.js": "export function calc() { return 1; }\n",
        "b.js": "export function calc() { return 2; }\n",
        "mid.js": ('export * from "./a.js";\n'
                   'export * from "./b.js";\n'),
        "facade.js": 'export * from "./mid.js";\n',
        "facade2.js": ('export * from "./mid.js";\n'
                       "function calc() { return 9; }\n"),
        "x/widget.js": "export function calc() { return 1; }\n",
        "x/widget.ts": "export function calc() { return 2; }\n",
        "facade3.js": 'export * from "./x/widget";\n',
        "app2.js": (
            'import { calc as c1 } from "./facade.js";\n'
            'import { calc as c2 } from "./facade2.js";\n'
            'import { calc as c3 } from "./facade3.js";\n'
            "export function run() {\n"
            "  return c1() + c2() + c3();\n}\n"),
    }
    depth = 22
    for i in range(depth):
        for side in "ab":
            if i == depth - 1:
                nxt = nxt2 = "leaf.js"
            else:
                nxt, nxt2 = f"l{i + 1}a.js", f"l{i + 1}b.js"
            files[f"l{i}{side}.js"] = (
                f'export * from "./{nxt}";\n'
                f'export * from "./{nxt2}";\n')
    _, _, conn = _index_files(tmp_path, files)
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert ("app.js::run", "leaf.js::calc", "calls",
            "app.js") in edges, edges
    for facade in ("facade", "facade2", "facade3"):
        assert ("app2.js::run", f"{facade}.js::calc", "calls",
                "ambiguous_symbol", "app2.js") in unresolved, \
            unresolved
    assert not any(to == "facade2.js::calc"
                   for _f, to, _k, _o in edges), edges


def test_js_namespace_reexport_and_import_then_export(tmp_path):
    """`export * as ns` and import-then-export facades resolve
    through to the defining symbol, with member-kind checks
    (ns.calc() is a plain function, ns.W.send() naming an
    instance method is missing_symbol)."""
    _, _, conn = _index_files(tmp_path, {
        "core.js": (
            "export function calc() { return 1; }\n"
            "export default function main() { return 2; }\n"
            "export class W {\n"
            "  static stat() { return 3; }\n"
            "  send() { return 4; }\n}\n"),
        "facade.js": 'export * as ns from "./core.js";\n',
        "facade2.js": (
            'import { calc, W } from "./core.js";\n'
            'import main from "./core.js";\n'
            "export { calc };\n"
            "export { W as Widget };\n"
            "export default main;\n"),
        "facade3.js": (
            'import * as ns from "./core.js";\n'
            "export { ns };\n"),
        "app.js": (
            'import { ns } from "./facade.js";\n'
            'import main2, { calc, Widget } '
            'from "./facade2.js";\n'
            'import { ns as ns3 } from "./facade3.js";\n'
            "export function run() {\n"
            "  const w = new ns.W();\n"
            "  return ns.calc() + ns.W.stat() + w.send()\n"
            "       + calc() + main2() + Widget.stat()\n"
            "       + ns3.calc();\n}\n"
            "export function bad() {\n"
            "  return ns.W.send() + Widget.send();\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    for target in ("core.js::calc", "core.js::main",
                   "core.js::W.stat", "core.js::W.send"):
        assert ("app.js::run", target, "calls", "app.js") \
            in edges, edges
    assert ("app.js::bad", "ns.W.send", "calls",
            "missing_symbol", "app.js") in unresolved, unresolved
    assert ("app.js::bad", "Widget.send", "calls",
            "missing_symbol", "app.js") in unresolved, unresolved
    assert not any(frm == "app.js::bad"
                   for frm, _t, _k, _o in edges), edges


def test_js_export_default_member_kind(tmp_path):
    """`export default A.calc` naming an instance method is
    missing_symbol (it is not a value on the class); a static
    member resolves, including through an imported class."""
    _, _, conn = _index_files(tmp_path, {
        "a.js": ("class A {\n  calc() { return 1; }\n"
                 "  static make() { return 2; }\n}\n"
                 "export default A.calc;\n"),
        "b.js": ("class B {\n  calc() { return 1; }\n"
                 "  static make() { return 2; }\n}\n"
                 "export default B.make;\n"),
        "c.js": ('import { W } from "./core.js";\n'
                 "export default W.send;\n"),
        "core.js": ("export class W {\n"
                    "  static stat() { return 3; }\n"
                    "  send() { return 4; }\n}\n"),
        "app.js": (
            'import f from "./a.js";\n'
            'import g from "./b.js";\n'
            'import h from "./c.js";\n'
            "export function run() {\n"
            "  return f() + g() + h();\n}\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert ("app.js::run", "b.js::B.make", "calls",
            "app.js") in edges, edges
    assert not any(to in ("a.js::A.calc", "core.js::W.send")
                   for _f, to, _k, _o in edges), edges
    assert ("app.js::run", "a.js::default", "calls",
            "missing_symbol", "app.js") in unresolved, unresolved
    assert ("app.js::run", "c.js::default", "calls",
            "missing_symbol", "app.js") in unresolved, unresolved


def test_js_root_escape_and_shadowed_import(tmp_path):
    """A specifier escaping the project root is
    missing_module, never clamped to a same-named root file;
    a parameter/block binding shadowing an import is
    unknown_receiver, never an edge to the import."""
    _, _, conn = _index_files(tmp_path, {
        "x.js": "export function calc() { return 1; }\n",
        "app.js": (
            'import { calc } from "../x.js";\n'
            "export function run() { return calc(); }\n"),
        "app2.js": (
            'import { calc } from "./x.js";\n'
            "export function run(calc) { return calc(); }\n"
            "export function block() {\n"
            "  const calc = () => 2;\n  return calc();\n}\n"
            "export function ok() { return calc(); }\n"),
    })
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    assert ("app.js::run", "../x.js::calc", "calls",
            "missing_module", "app.js") in unresolved, unresolved
    assert ("app2.js::run", "calc", "calls",
            "unknown_receiver", "app2.js") in unresolved, \
        unresolved
    assert ("app2.js::block", "calc", "calls",
            "unknown_receiver", "app2.js") in unresolved, \
        unresolved
    assert ("app2.js::ok", "x.js::calc", "calls",
            "app2.js") in edges, edges
    assert not any(frm in ("app.js::run", "app2.js::run",
                           "app2.js::block")
                   for frm, _t, _k, _o in edges), edges


def test_js_deep_reexport_chain_is_ambiguous(tmp_path,
                                              monkeypatch):
    """A ~600-file re-export chain must not fabricate an
    edge to an intermediate file's same-named local (stack
    exhaustion was once swallowed as "outside root", making
    the export table unreadable and the by-name fallback
    edge-eligible), with or without intermediate locals:
    past the explicit depth cap it is ambiguous_symbol.  A
    short chain through the same locals still resolves to
    the leaf, and an unreadable export/member-kind table
    is ambiguous, never a by-name/pass-through edge."""
    from pathlib import Path as _Path

    from litecodegraph.core import (
        _within_root, resolve_js_import_edges,
        resolve_js_member_edges)
    files = {
        "leaf.js": "export function calc() { return 1; }\n",
        "app.js": (
            'import { calc as deep_local } from "./a0.js";\n'
            'import { calc as deep_plain } from "./b0.js";\n'
            'import { calc as short } from "./s0.js";\n'
            "export function run() {\n"
            "  return deep_local() + deep_plain() + short();\n"
            "}\n"),
    }
    for prefix, depth, locals_ in (("a", 600, True),
                                   ("b", 600, False),
                                   ("s", 50, True)):
        for i in range(depth):
            nxt = (f"{prefix}{i + 1}.js" if i + 1 < depth
                   else "leaf.js")
            files[f"{prefix}{i}.js"] = (
                f'export {{ calc }} from "./{nxt}";\n'
                + ("function calc() { return 9; }\n"
                   if locals_ else ""))
    _, _, conn = _index_files(tmp_path, files)
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    # Only the short chain edges, to the leaf definition.
    assert {to for frm, to, _k, _o in edges
            if frm == "app.js::run"} == {"leaf.js::calc"}, edges
    for head in ("a0.js::calc", "b0.js::calc"):
        assert ("app.js::run", head, "calls",
                "ambiguous_symbol", "app.js") in unresolved, \
            unresolved
    # Table-None (indexed file not readable on disk): the
    # by-name candidate exists in the symbol set, yet no
    # edge-eligible target is produced.
    spec = json.dumps(
        {"base": "ghost.js", "explicit": True, "name": "calc",
         "member": None, "kind": None, "raw": "calc"})
    out, resolved = resolve_js_import_edges(
        [("app.js::run", f"__js_import__::{spec}", "calls",
          "app.js")],
        {"ghost.js::calc", "app.js::run"},
        {"ghost.js", "app.js"}, str(tmp_path))
    assert resolved == 0 and len(out) == 1, out
    assert json.loads(out[0][1].split("::", 1)[1]) == {
        "raw": "ghost.js::calc",
        "reason": "ambiguous_symbol"}, out
    spec = json.dumps(
        {"target": "ghost.js::W.stat", "kind": "static",
         "raw": "W.stat"})
    out, demoted = resolve_js_member_edges(
        [("app.js::run", f"__js_member__::{spec}", "calls",
          "app.js")],
        {"ghost.js::W.stat"}, str(tmp_path))
    assert demoted == 1 and json.loads(
        out[0][1].split("::", 1)[1]) == {
            "raw": "W.stat", "reason": "ambiguous_symbol"}, out
    # RecursionError (a RuntimeError) is not a root-escape
    # verdict and must propagate out of _within_root.
    def _boom(self, strict=False):
        raise RecursionError("stack")
    monkeypatch.setattr(_Path, "resolve", _boom)
    with pytest.raises(RecursionError):
        _within_root(_Path(str(tmp_path)),
                     _Path(str(tmp_path)) / "x.js")


def test_ts_type_only_imports_exports_no_value_edges(tmp_path):
    """Type-only imports/re-exports bind no runtime value:
    every form is unresolved missing_symbol with the
    call-site spelling (never an edge to the denoted
    symbol, a same-named local, or a promotable concrete
    raw), while value imports — including the value half
    of a mixed import/export and a binding actually named
    `type` — still resolve."""
    core = (
        "export function calc() { return 1; }\n"
        "export function other() { return 2; }\n"
        "export function type() { return 3; }\n"
        "export default function main() { return 4; }\n"
        "export class W {\n"
        "  static stat() { return 5; }\n"
        "  send() { return 6; }\n}\n")
    files = {
        "core.ts": core,
        "barrel1.ts": 'export type { calc } from "./core.ts";\n',
        "barrel2.ts": ('export { type calc, other } '
                       'from "./core.ts";\n'),
        "barrel3.ts": ("function calc() { return 9; }\n"
                       "export type { calc };\n"),
        "barrel4.ts": ("function calc() { return 9; }\n"
                       "export { type calc };\n"),
        "barrel5.ts": ('export type * from "./core.ts";\n'
                       "function calc() { return 9; }\n"),
        "barrel6.ts": 'export type * as ns from "./core.ts";\n',
        "barrel7.ts": ('import type { calc } from "./core.ts";\n'
                       "export { calc };\n"),
        "barrel8.ts": ('import { calc } from "./core.ts";\n'
                       "export type { calc };\n"),
        "app1.ts": ('import { calc } from "./barrel1.ts";\n'
                    "export function run() { return calc(); }\n"),
        "app2.ts": ('import { calc, other } '
                    'from "./barrel2.ts";\n'
                    "export function run() {\n"
                    "  return calc() + other();\n}\n"),
        "app3.ts": ('import { calc } from "./barrel3.ts";\n'
                    "export function run() { return calc(); }\n"),
        "app4.ts": ('import { calc } from "./barrel4.ts";\n'
                    "export function run() { return calc(); }\n"),
        "app5.ts": ('import { calc } from "./barrel5.ts";\n'
                    "export function run() { return calc(); }\n"),
        "app6.ts": ('import { ns } from "./barrel6.ts";\n'
                    "export function run() {\n"
                    "  return ns.calc();\n}\n"),
        "app7.ts": ('import { calc } from "./barrel7.ts";\n'
                    "export function run() { return calc(); }\n"),
        "app8.ts": ('import { calc } from "./barrel8.ts";\n'
                    "export function run() { return calc(); }\n"),
        "app9.ts": ('import type { calc } from "./core.ts";\n'
                    "export function run() { return calc(); }\n"),
        "app10.ts": ('import { type calc, other } '
                     'from "./core.ts";\n'
                     "export function run() {\n"
                     "  return calc() + other();\n}\n"),
        "app11.ts": ('import type calc from "./core.ts";\n'
                     "export function run() { return calc(); }\n"),
        "app12.ts": ('import type * as ns from "./core.ts";\n'
                     "export function run() {\n"
                     "  return ns.calc() + ns.W.stat();\n}\n"),
        "app13.ts": ('import type { W } from "./core.ts";\n'
                     "export function run() {\n"
                     "  const x = new W();\n"
                     "  return W.stat() + x.send()\n"
                     "       + new W().send();\n}\n"),
        "app14.ts": ('import main, { calc, other, '
                     'type as typefn } from "./core.ts";\n'
                     "export function run() {\n"
                     "  return main() + calc() + other()\n"
                     "       + typefn();\n}\n"),
        "app15.ts": ('import type from "./core.ts";\n'
                     "export function run() { return type(); }\n"),
        "app16.ts": ('import type { calc } from "./core.ts";\n'
                     "export function run(calc) {\n"
                     "  return calc();\n}\n"
                     "export function ok() { return calc(); }\n"),
    }
    _, _, conn = _index_files(tmp_path, files)
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    # Value controls resolve, including mixed halves.
    for frm, to in (
            ("app2.ts::run", "core.ts::other"),
            ("app10.ts::run", "core.ts::other"),
            ("app14.ts::run", "core.ts::main"),
            ("app14.ts::run", "core.ts::calc"),
            ("app14.ts::run", "core.ts::other"),
            ("app14.ts::run", "core.ts::type"),
            ("app15.ts::run", "core.ts::main")):
        assert (frm, to, "calls", frm.split("::")[0]) \
            in edges, edges
    # No other app edges at all (in particular none to a
    # barrel local calc or through a type-only binding).
    assert {frm for frm, _t, _k, _o in edges
            if frm.startswith("app")} == {
                "app2.ts::run", "app10.ts::run",
                "app14.ts::run", "app15.ts::run"}, edges
    for app, raw in (
            ("app1", "calc"), ("app2", "calc"),
            ("app3", "calc"), ("app4", "calc"),
            ("app5", "calc"), ("app6", "ns.calc"),
            ("app7", "calc"), ("app8", "calc"),
            ("app9", "calc"), ("app10", "calc"),
            ("app11", "calc"), ("app12", "ns.calc"),
            ("app12", "ns.W.stat"), ("app13", "W.stat"),
            ("app13", "x.send"), ("app13", "new W().send")):
        assert (f"{app}.ts::run", raw, "calls",
                "missing_symbol", f"{app}.ts") \
            in unresolved, unresolved
    # A shadowing parameter is unknown_receiver, as with a
    # shadowed value import; unshadowed stays missing.
    assert ("app16.ts::run", "calc", "calls",
            "unknown_receiver", "app16.ts") in unresolved, \
        unresolved
    assert ("app16.ts::ok", "calc", "calls",
            "missing_symbol", "app16.ts") in unresolved, \
        unresolved


def test_type_only_declarations_js_syntax_and_type_binding(tmp_path):
    """Round-4 type-only forms: a type-only declaration export
    (`export type calc = ...` / `export interface calc {}`)
    shadows a same-named non-exported local, directly and
    through an `export *` barrel, while a merged value export
    of the same name still resolves; type-only syntax in a
    `.js` file (`import type`, `{type calc}`,
    `export type ... from`, a type declaration) binds no
    value exactly as in `.ts`; and a binding actually named
    `type` resolves through re-export, local export, and
    import-then-export facades (the TS grammar's ERROR
    shapes for it are recovered), including mixed clauses
    and a `.js` file mixing it with type-only syntax."""
    core_ts = (
        "export function calc() { return 1; }\n"
        "export function other() { return 2; }\n"
        "export function type() { return 3; }\n"
        "export default function main() { return 4; }\n")
    core_js = core_ts
    files = {
        "core.ts": core_ts,
        "core.js": core_js,
        # 1. Type-only declaration exports + same-named local.
        "decl1.ts": ("export type calc = number;\n"
                     "function calc() { return 9; }\n"),
        "decl2.ts": ("export interface calc { a: number }\n"
                     "function calc() { return 9; }\n"),
        "decl_default.ts": ("export default interface calc {}\n"
                            "function calc() { return 9; }\n"),
        "barrel_star.ts": 'export * from "./decl1.ts";\n',
        "barrel_named.ts": 'export { calc } from "./decl2.ts";\n',
        "merged1.ts": ("export interface calc {}\n"
                       "export function calc() { return 1; }\n"),
        "merged2.ts": ("export function calc() { return 1; }\n"
                       "export type calc = number;\n"),
        "app_decl1.ts": ('import { calc } from "./decl1.ts";\n'
                         "export function run() {\n"
                         "  return calc();\n}\n"),
        "app_decl2.ts": ('import { calc } from "./decl2.ts";\n'
                         "export function run() {\n"
                         "  return calc();\n}\n"),
        "app_decl3.ts": ('import { calc } '
                         'from "./barrel_star.ts";\n'
                         "export function run() {\n"
                         "  return calc();\n}\n"),
        "app_decl4.ts": ('import { calc } '
                         'from "./barrel_named.ts";\n'
                         "export function run() {\n"
                         "  return calc();\n}\n"),
        "app_decl5.ts": ('import calc '
                         'from "./decl_default.ts";\n'
                         "export function run() {\n"
                         "  return calc();\n}\n"),
        "app_decl6.ts": ('import * as ns from "./decl1.ts";\n'
                         "export function run() {\n"
                         "  return ns.calc();\n}\n"),
        "app_merged1.ts": ('import { calc } '
                           'from "./merged1.ts";\n'
                           "export function run() {\n"
                           "  return calc();\n}\n"),
        "app_merged2.ts": ('import { calc } '
                           'from "./merged2.ts";\n'
                           "export function run() {\n"
                           "  return calc();\n}\n"),
        # 2. Type-only syntax in .js files.
        "app_js1.js": ('import type { calc } from "./core.js";\n'
                       "export function run() {\n"
                       "  return calc();\n}\n"),
        "app_js2.js": ('import { type calc, other } '
                       'from "./core.js";\n'
                       "export function run() {\n"
                       "  return calc() + other();\n}\n"),
        "app_js3.js": ('import type calc from "./core.js";\n'
                       "export function run() {\n"
                       "  return calc();\n}\n"),
        "app_js4.js": ('import type * as ns from "./core.js";\n'
                       "export function run() {\n"
                       "  return ns.calc();\n}\n"),
        "barrel_js1.js": 'export type { calc } from "./core.js";\n',
        "barrel_js2.js": ('export { type calc, other } '
                          'from "./core.js";\n'),
        "barrel_js3.js": ('export type * from "./core.js";\n'
                          "function calc() { return 9; }\n"),
        "barrel_js4.js": ('import type { calc } '
                          'from "./core.js";\n'
                          "export { calc };\n"),
        "decl_js.js": ("export type calc = number;\n"
                       "function calc() { return 9; }\n"),
        "iface_js.js": ("export interface calc { a: number }\n"
                        "function calc() { return 9; }\n"),
        "app_js5.js": ('import { calc } '
                       'from "./barrel_js1.js";\n'
                       "export function run() {\n"
                       "  return calc();\n}\n"),
        "app_js6.js": ('import { calc, other } '
                       'from "./barrel_js2.js";\n'
                       "export function run() {\n"
                       "  return calc() + other();\n}\n"),
        "app_js7.js": ('import { calc } '
                       'from "./barrel_js3.js";\n'
                       "export function run() {\n"
                       "  return calc();\n}\n"),
        "app_js8.js": ('import { calc } '
                       'from "./barrel_js4.js";\n'
                       "export function run() {\n"
                       "  return calc();\n}\n"),
        "app_js9.js": ('import { calc } from "./decl_js.js";\n'
                       "export function run() {\n"
                       "  return calc();\n}\n"),
        "app_js10.js": ('import { calc } '
                        'from "./iface_js.js";\n'
                        "export function run() {\n"
                        "  return calc();\n}\n"),
        # .js mixing type-only syntax with a binding named
        # `type`, and with JSX: both still parse as TS.
        "mixed_js.js": ('import type { calc } '
                        'from "./core.js";\n'
                        'import { type } from "./core.js";\n'
                        "export { type };\n"
                        "export function run() {\n"
                        "  return type() + calc();\n}\n"),
        "app_js11.js": ('import { type } '
                        'from "./mixed_js.js";\n'
                        "export function run() {\n"
                        "  return type();\n}\n"),
        "app_jsx.js": ('import type { calc } '
                       'from "./core.js";\n'
                       'import { other } from "./core.js";\n'
                       "export function run() {\n"
                       "  const el = <div>{other()}</div>;\n"
                       "  return calc();\n}\n"),
        "app_js_ok.js": ('import { calc, type as typefn } '
                         'from "./core.js";\n'
                         "export function run() {\n"
                         "  return calc() + typefn();\n}\n"),
        "app_js_type_default.js": (
            'import type from "./core.js";\n'
            "export function run() { return type(); }\n"),
        # 3. A binding named `type` through export facades.
        "barrel_t1.ts": 'export { type } from "./core.ts";\n',
        "barrel_t2.ts": 'export { type as t } from "./core.ts";\n',
        "barrel_t3.ts": ("function type() { return 3; }\n"
                         "export { type as t };\n"),
        "barrel_t4.ts": ("function type() { return 3; }\n"
                         "export { type };\n"),
        "barrel_t5.ts": ('import { type } from "./core.ts";\n'
                         "export { type };\n"),
        "barrel_t6.ts": 'export { type, calc } from "./core.ts";\n',
        "barrel_t7.ts": 'export { calc, type } from "./core.ts";\n',
        "barrel_t8.ts": ('export { type, type calc } '
                         'from "./core.ts";\n'),
        "barrel_t9.ts": 'export type { type } from "./core.ts";\n',
        "barrel_t10.ts": ('export type { type as t } '
                          'from "./core.ts";\n'),
        "barrel_t11.ts": ("function type() { return 3; }\n"
                          "function calc() { return 1; }\n"
                          "export { type, calc };\n"),
        "barrel_t12.ts": ('import { type, calc } '
                          'from "./core.ts";\n'
                          "export { type, calc };\n"),
        "barrel_t13.js": ('export { type as t } '
                          'from "./core.js";\n'
                          'export type { calc } '
                          'from "./core.js";\n'),
        "app_t1.ts": ('import { type } from "./barrel_t1.ts";\n'
                      "export function run() {\n"
                      "  return type();\n}\n"),
        "app_t2.ts": ('import { t } from "./barrel_t2.ts";\n'
                      "export function run() { return t(); }\n"),
        "app_t3.ts": ('import { t } from "./barrel_t3.ts";\n'
                      "export function run() { return t(); }\n"),
        "app_t4.ts": ('import { type } from "./barrel_t4.ts";\n'
                      "export function run() {\n"
                      "  return type();\n}\n"),
        "app_t5.ts": ('import { type } from "./barrel_t5.ts";\n'
                      "export function run() {\n"
                      "  return type();\n}\n"),
        "app_t6.ts": ('import { type, calc } '
                      'from "./barrel_t6.ts";\n'
                      "export function run() {\n"
                      "  return type() + calc();\n}\n"),
        "app_t7.ts": ('import { type, calc } '
                      'from "./barrel_t7.ts";\n'
                      "export function run() {\n"
                      "  return type() + calc();\n}\n"),
        "app_t8.ts": ('import { type, calc } '
                      'from "./barrel_t8.ts";\n'
                      "export function run() {\n"
                      "  return type() + calc();\n}\n"),
        "app_t9.ts": ('import { type } from "./barrel_t9.ts";\n'
                      "export function run() {\n"
                      "  return type();\n}\n"),
        "app_t10.ts": ('import { t } from "./barrel_t10.ts";\n'
                       "export function run() { return t(); }\n"),
        "app_t11.ts": ('import { type, calc } '
                       'from "./barrel_t11.ts";\n'
                       "export function run() {\n"
                       "  return type() + calc();\n}\n"),
        "app_t12.ts": ('import { type, calc } '
                       'from "./barrel_t12.ts";\n'
                       "export function run() {\n"
                       "  return type() + calc();\n}\n"),
        "app_t13.js": ('import { t, calc } '
                       'from "./barrel_t13.js";\n'
                       "export function run() {\n"
                       "  return t() + calc();\n}\n"),
    }
    _, _, conn = _index_files(tmp_path, files)
    edges, unresolved = _all_edges(conn), _unresolved(conn)
    _assert_no_dangling(conn)
    conn.close()
    # Value controls and `type` bindings resolve to the
    # defining symbol; no other app/mixed edges exist (in
    # particular none to a same-named local behind a
    # type-only declaration or a `.js` type-only form).
    expected_edges = {
        ("app_merged1.ts::run", "merged1.ts::calc"),
        ("app_merged2.ts::run", "merged2.ts::calc"),
        ("app_js2.js::run", "core.js::other"),
        ("app_js6.js::run", "core.js::other"),
        ("mixed_js.js::run", "core.js::type"),
        ("app_js11.js::run", "core.js::type"),
        ("app_jsx.js::run", "core.js::other"),
        ("app_js_ok.js::run", "core.js::calc"),
        ("app_js_ok.js::run", "core.js::type"),
        ("app_js_type_default.js::run", "core.js::main"),
        ("app_t1.ts::run", "core.ts::type"),
        ("app_t2.ts::run", "core.ts::type"),
        ("app_t3.ts::run", "barrel_t3.ts::type"),
        ("app_t4.ts::run", "barrel_t4.ts::type"),
        ("app_t5.ts::run", "core.ts::type"),
        ("app_t6.ts::run", "core.ts::type"),
        ("app_t6.ts::run", "core.ts::calc"),
        ("app_t7.ts::run", "core.ts::type"),
        ("app_t7.ts::run", "core.ts::calc"),
        ("app_t8.ts::run", "core.ts::type"),
        ("app_t11.ts::run", "barrel_t11.ts::type"),
        ("app_t11.ts::run", "barrel_t11.ts::calc"),
        ("app_t12.ts::run", "core.ts::type"),
        ("app_t12.ts::run", "core.ts::calc"),
        ("app_t13.js::run", "core.js::type"),
    }
    actual_edges = {(frm, to) for frm, to, _k, _o in edges
                    if frm.split("::")[0].startswith(
                        ("app_", "mixed_"))}
    assert actual_edges == expected_edges, edges
    # Every type-only call is missing_symbol with the
    # call-site spelling as raw target (never a promotable
    # concrete candidate ID).
    for frm, raw in (
            ("app_decl1.ts::run", "calc"),
            ("app_decl2.ts::run", "calc"),
            ("app_decl3.ts::run", "calc"),
            ("app_decl4.ts::run", "calc"),
            ("app_decl5.ts::run", "calc"),
            ("app_decl6.ts::run", "ns.calc"),
            ("app_js1.js::run", "calc"),
            ("app_js2.js::run", "calc"),
            ("app_js3.js::run", "calc"),
            ("app_js4.js::run", "ns.calc"),
            ("app_js5.js::run", "calc"),
            ("app_js6.js::run", "calc"),
            ("app_js7.js::run", "calc"),
            ("app_js8.js::run", "calc"),
            ("app_js9.js::run", "calc"),
            ("app_js10.js::run", "calc"),
            ("mixed_js.js::run", "calc"),
            ("app_jsx.js::run", "calc"),
            ("app_t8.ts::run", "calc"),
            ("app_t9.ts::run", "type"),
            ("app_t10.ts::run", "t"),
            ("app_t13.js::run", "calc")):
        assert (frm, raw, "calls", "missing_symbol",
                frm.split("::")[0]) in unresolved, unresolved


# ── PR D: structured show / explore ──────────────────────────────────────────

def _hub_project(tmp_path, n_callers=30):
    """hub() called by n_callers functions; big() with a long body."""
    lines = ["def hub():", "    return 1", ""]
    for i in range(n_callers):
        lines += [f"def caller_{i:02d}():", "    return hub()", ""]
    lines += ["def big():"] + [f"    x{i} = {i}" for i in range(200)]
    lines += ["    return hub()", ""]
    lines += ["class Calc:", "    def compute_total(self):",
              "        return 1", "",
              "def leaf(obj):", "    return obj.compute_total()", ""]
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "mod.py").write_text("\n".join(lines))
    db = str(tmp_path / "index.db")
    index_project(str(proj), db, force=True)
    return proj, db, connect_readonly(db)


def test_show_envelope_budget_and_shape(tmp_path):
    from litecodegraph.core import context_show
    proj, db, conn = _hub_project(tmp_path)
    for max_chars in (2048, 3000, 6000, 12000):
        out = query_show(conn, "hub", as_json=True,
                         max_chars=max_chars)
        env = json.loads(out)
        assert env["ok"] and env["schema_version"] == 1, env
        assert len(out) <= max_chars, (max_chars, len(out))
        assert env["budget"] == {"unit": "characters",
                                 "limit": max_chars,
                                 "used": len(out)}, env["budget"]
        assert env["root"]["id"] == "mod.py::hub"
        assert env["root"]["location"] == "mod.py:1"
        assert env["root"]["signature"] == "def hub():"
        assert env["index"]["generation"]
        assert env["index"]["complete"] is True
        # IDs are whole, never truncated to fit.
        for caller in env["callers"]:
            assert caller["id"].startswith("mod.py::")
            assert caller["location"].startswith("mod.py:")
    env = context_show(conn, "hub")
    assert env["coverage"]["relations"]["callers"] == {
        "returned": 31, "total": 31}, env["coverage"]
    assert env["coverage"]["truncated"] is False
    conn.close()


def test_show_truncation_flagged_and_cursor_paginates(tmp_path):
    proj, db, conn = _hub_project(tmp_path)
    seen, cursor, pages = [], None, 0
    while True:
        env = json.loads(query_show(
            conn, "hub", as_json=True, limit=7, cursor=cursor))
        assert env["ok"], env
        seen += [c["id"] for c in env["callers"]]
        pages += 1
        cursor = env["next_cursor"]
        if cursor is None:
            assert env["coverage"]["truncated"] is False
            break
        assert env["coverage"]["truncated"] is True
        assert "limit" in env["coverage"]["reasons"]
        assert pages < 10
    assert pages == 5  # 31 callers (30 + big), 7 per page
    assert len(seen) == len(set(seen)) == 31, seen
    # A tight char budget also paginates, flagging max_chars.
    env = json.loads(query_show(conn, "hub", as_json=True,
                                max_chars=2500))
    assert env["coverage"]["truncated"] is True
    assert "max_chars" in env["coverage"]["reasons"]
    assert env["next_cursor"]
    assert len(json.dumps(env, separators=(",", ":"))) >= 0
    conn.close()


def test_show_source_window_numbered_and_capped(tmp_path):
    proj, db, conn = _hub_project(tmp_path)
    env = json.loads(query_show(conn, "big", as_json=True,
                                max_chars=4000))
    lines = env["root"]["source"]["lines"]
    assert lines[0] == {"line": lines[0]["line"],
                        "text": "def big():"}
    assert [entry["line"] for entry in lines] == list(
        range(lines[0]["line"], lines[0]["line"] + len(lines)))
    assert env["coverage"]["source_lines_total"] == 202
    assert env["coverage"]["source_lines_returned"] == len(lines)
    assert env["coverage"]["truncated"] is True
    assert len(query_show(conn, "big", as_json=True,
                          max_chars=4000)) <= 4000
    text = query_show(conn, "big", max_chars=4000)
    assert "def big():" in text and "truncated" in text
    conn.close()


def test_show_explore_ambiguity_never_ranked(tmp_path):
    proj, conn = _index_tmp({"mod.py": PY_AMBIGUOUS})
    for out in (query_show(conn, "run", as_json=True),
                query_explore(conn, "run", as_json=True)):
        env = json.loads(out)
        assert env["ok"] is False, env
        assert env["error"]["code"] == "AMBIGUOUS_SYMBOL", env
        assert {c["id"] for c in env["error"]["candidates"]} == {
            "mod.py::A.run", "mod.py::B.run"}, env
        assert env["error"]["candidate_count"] == 2
    assert "Ambiguous" in query_explore(conn, "run")
    conn.close(); shutil.rmtree(proj)


def test_explore_symbol_entry_direction_and_depth(tmp_path):
    proj, db, conn = _hub_project(tmp_path, n_callers=3)
    env = json.loads(query_explore(conn, "hub", as_json=True,
                                   direction="callers", depth=1))
    assert env["ok"], env
    assert [r["id"] for r in env["roots"]] == ["mod.py::hub"]
    assert {s["id"] for s in env["symbols"]} == {
        "mod.py::caller_00", "mod.py::caller_01",
        "mod.py::caller_02", "mod.py::big"}, env["symbols"]
    assert all(s["relation"] == "caller" and s["distance"] == 1
               for s in env["symbols"])
    assert all(s["signature"] for s in env["symbols"])
    assert env["coverage"]["symbols_total"] == 4
    assert env["edges"] and all(
        e["to"] == "mod.py::hub" for e in env["edges"])
    env0 = json.loads(query_explore(conn, "hub", as_json=True,
                                    depth=0))
    assert env0["symbols"] == [] and env0["roots"], env0
    conn.close()


def test_explore_question_candidates_multi_root(tmp_path):
    proj = tmp_path / "proj"; proj.mkdir()
    (proj / "billing.py").write_text(
        "def compute_invoice_total(items):\n"
        "    return sum(items)\n\n"
        "def render_invoice(total):\n"
        "    return str(total)\n")
    (proj / "app.py").write_text(
        "from billing import compute_invoice_total\n\n"
        "def checkout(items):\n"
        "    return compute_invoice_total(items)\n")
    db = str(tmp_path / "index.db")
    index_project(str(proj), db, force=True)
    conn = connect_readonly(db)
    env = json.loads(query_explore(
        conn, question="how is the invoice total computed",
        as_json=True))
    assert env["ok"], env
    assert env["entry"]["type"] == "question"
    assert "invoice" in env["entry"]["keywords"]
    cand_ids = [c["id"] for c in env["candidates"]]
    assert "billing.py::compute_invoice_total" in cand_ids, env
    assert all(c["score"] > 0 and c["matched_keywords"]
               for c in env["candidates"])
    root_ids = [r["id"] for r in env["roots"]]
    assert root_ids and root_ids[0] == \
        "billing.py::compute_invoice_total", env
    assert all(c["is_root"] == (c["id"] in root_ids)
               for c in env["candidates"])
    # Callers of the root are explored in the same call.
    assert "app.py::checkout" in [s["id"] for s in env["symbols"]]
    # No keyword matches: an honest empty result, not an error.
    env = json.loads(query_explore(
        conn, question="zebra xylophone quux", as_json=True))
    assert env["ok"] and env["roots"] == [] \
        and env["candidates"] == [], env
    conn.close()


def test_explore_budget_truncation_and_cursor(tmp_path):
    proj, db, conn = _hub_project(tmp_path)
    seen, cursor = [], None
    while True:
        out = query_explore(conn, "hub", as_json=True,
                            direction="callers", depth=1,
                            max_chars=3000, max_symbols=9,
                            cursor=cursor)
        assert len(out) <= 3000, len(out)
        env = json.loads(out)
        assert env["budget"]["used"] == len(out)
        seen += [s["id"] for s in env["symbols"]]
        cursor = env["next_cursor"]
        if cursor is None:
            break
        assert env["coverage"]["truncated"] is True
    assert len(seen) == len(set(seen)) == 31, seen  # 30 + big
    conn.close()


def test_cursor_stale_after_reindex_and_invalid(tmp_path):
    proj, db, conn = _hub_project(tmp_path)
    env = json.loads(query_show(conn, "hub", as_json=True, limit=5))
    cursor = env["next_cursor"]
    assert cursor
    # No-op reindex keeps the generation: cursor stays valid.
    gen_before = env["index"]["generation"]
    result = index_project(str(proj), db)
    assert result["generation"] == gen_before, result
    conn2 = connect_readonly(db)
    page2 = json.loads(query_show(conn2, "hub", as_json=True,
                                  limit=5, cursor=cursor))
    assert page2["ok"], page2
    # A graph change makes the cursor stale, not silently wrong.
    with open(proj / "mod.py", "a") as f:
        f.write("\ndef extra_caller():\n    return hub()\n")
    index_project(str(proj), db)
    conn3 = connect_readonly(db)
    stale = json.loads(query_show(conn3, "hub", as_json=True,
                                  limit=5, cursor=cursor))
    assert stale["ok"] is False
    assert stale["error"]["code"] == "STALE_CURSOR", stale
    # Garbage and cross-query cursors are invalid.
    bad = json.loads(query_show(conn3, "hub", as_json=True,
                                cursor="not-a-cursor!!"))
    assert bad["error"]["code"] == "INVALID_CURSOR", bad
    fresh = json.loads(query_show(conn3, "hub", as_json=True,
                                  limit=5))
    cross = json.loads(query_explore(
        conn3, "hub", as_json=True, cursor=fresh["next_cursor"]))
    assert cross["error"]["code"] == "INVALID_CURSOR", cross
    conn.close(); conn2.close(); conn3.close()


def test_error_envelope_invalid_arguments(tmp_path):
    from litecodegraph.core import context_show, context_explore
    proj, db, conn = _hub_project(tmp_path, n_callers=1)
    cases = [
        context_show(conn, "hub", max_chars=100),
        context_show(conn, "hub", max_chars="lots"),
        context_show(conn, "hub", limit=0),
        context_show(conn, "hub", bogus_arg=1),
        context_show(conn, ""),
        context_explore(conn, "hub", "a question"),
        context_explore(conn),
        context_explore(conn, "hub", direction="sideways"),
        context_explore(conn, "hub", depth=9),
        context_explore(conn, question="x" * 3000),
    ]
    for env in cases:
        assert env["ok"] is False, env
        assert env["error"]["code"] == "INVALID_ARGUMENT", env
        assert env["schema_version"] == 1
    missing = context_show(conn, "nope_missing")
    assert missing["error"]["code"] == "SYMBOL_NOT_FOUND", missing
    conn.close()


def test_show_explore_stale_and_unresolved(tmp_path):
    proj, db, conn = _hub_project(tmp_path, n_callers=1)
    env = json.loads(query_show(conn, "leaf", as_json=True))
    assert env["unresolved"], env
    assert env["unresolved"][0]["raw_target"] == \
        "obj.compute_total"
    assert env["unresolved"][0]["reason"] == "unknown_receiver"
    assert env["coverage"]["relations"]["unresolved"]["total"] == 1
    # Edit without reindexing: source and signature withheld.
    text = (proj / "mod.py").read_text().replace(
        "def hub():", "def hub():  # edited")
    (proj / "mod.py").write_text(text)
    env = json.loads(query_show(conn, "hub", as_json=True))
    assert env["root"]["source_status"] == "modified", env
    assert env["root"]["source"] is None
    assert env["root"]["signature"] is None
    assert env["stale"] is True
    env = json.loads(query_explore(conn, "hub", as_json=True))
    assert env["roots"][0]["source_status"] == "modified"
    assert env["roots"][0]["source"] is None
    conn.close()


def test_show_explore_incomplete_index_signalled(tmp_path):
    proj, db, conn = _hub_project(tmp_path, n_callers=1)
    conn.close()
    write_conn = connect(db)
    write_conn.execute(
        "UPDATE meta SET value = '0' WHERE key = 'index_complete'")
    write_conn.execute(
        "UPDATE meta SET value = '[\"mod.py\"]' "
        "WHERE key = 'index_failed'")
    write_conn.commit(); write_conn.close()
    conn = connect_readonly(db)
    env = json.loads(query_explore(conn, "hub", as_json=True))
    assert env["index"]["complete"] is False, env
    assert env["index"]["failed"] == ["mod.py"]
    assert "incomplete" in query_explore(conn, "hub")
    conn.close()


def test_explore_distinguishes_calls_from_inheritance(tmp_path, monkeypatch):
    (tmp_path / "demo.py").write_text(
        "class Base: pass\n"
        "class Child(Base): pass\n"
        "def build(): return Base()\n"
    )
    db_path = str(tmp_path / "index.db")
    index_project(str(tmp_path), db_path)
    monkeypatch.chdir(tmp_path)
    conn = connect_readonly(db_path)
    try:
        env = json.loads(query_explore(conn, "Base", as_json=True, depth=1))
        neighbours = {sym["id"]: sym for sym in env["symbols"]}
        child = neighbours["demo.py::Child"]
        assert child["relation"] == "subclass"
        assert child["relations"] == [{"direction": "incoming", "kind": "extends"}]
        build = neighbours["demo.py::build"]
        assert build["relation"] == "caller"
        callers = json.loads(query_callers(conn, "Base", as_json=True))
        assert {sym["id"] for sym in env["symbols"] if sym["relation"] == "caller"} == \
            set(callers["callers"][0]["callers"]) == {"demo.py::build"}
        text = query_explore(conn, "Base", depth=1)
        assert "[subclass d1] demo.py::Child" in text
        assert "[caller d1] demo.py::build" in text

        env = json.loads(query_explore(conn, "Child", as_json=True, depth=1))
        base, = env["symbols"]
        assert base["id"] == "demo.py::Base"
        assert base["relation"] == "superclass"
        assert base["relations"] == [{"direction": "outgoing", "kind": "extends"}]
        assert "[superclass d1] demo.py::Base" in query_explore(conn, "Child", depth=1)
    finally:
        conn.close()


def test_cli_explore_mermaid(tmp_path, monkeypatch, capsys):
    from litecodegraph.cli import main as cli_main

    (tmp_path / "demo.py").write_text(
        "class Base: pass\n"
        "class Child(Base): pass\n"
        "def build(): return Base()\n"
    )
    db = str(tmp_path / "index.db")
    index_project(str(tmp_path), db)
    monkeypatch.chdir(tmp_path)

    def diagram(*extra):
        monkeypatch.setattr(sys, "argv", [
            "codegraph", "explore", "Base", "--db", db,
            "--format", "mermaid", *extra])
        cli_main()
        return capsys.readouterr().out

    assert diagram() == (
        'flowchart LR\n'
        '    n0["demo.py::Base"]\n'
        '    n1["demo.py::Child"]\n'
        '    n2["demo.py::build"]\n'
        '    n1 -->|extends| n0\n'
        '    n2 -->|calls| n0\n'
    )
    limited = diagram("--max-symbols", "1")
    assert "truncated" in limited
    assert "build" not in limited and "calls" not in limited
    assert "extends" in limited


def test_mermaid_label_escaping():
    from litecodegraph.cli import _mermaid_label

    assert _mermaid_label('Convert<u8>["x"]()\n') == (
        "Convert#60;u8#62;#91;#34;x#34;#93;#40;#41; ")


def test_explore_keeps_multiple_kinds_for_the_same_neighbour(tmp_path):
    (tmp_path / "demo.py").write_text(
        "class Base: pass\nclass Child(Base): pass\n")
    db_path = str(tmp_path / "index.db")
    index_project(str(tmp_path), db_path)
    conn = connect(db_path)
    try:
        conn.execute("INSERT INTO edges VALUES (?, ?, ?, ?)",
                     ("demo.py::Child", "demo.py::Base", "implements", "demo.py"))
        conn.commit()

        env = json.loads(query_explore(conn, "Base", as_json=True, depth=1))
        child, = env["symbols"]
        assert child["id"] == "demo.py::Child"
        assert child["relation"] == "mixed"
        assert child["paths"] == 2
        assert child["relations"] == [
            {"direction": "incoming", "kind": "extends"},
            {"direction": "incoming", "kind": "implements"},
        ]
        assert env["coverage"]["symbols_total"] == 1
        assert env["coverage"]["edges_total"] == 2
        assert "[subclass, incoming implements d1] demo.py::Child" in \
            query_explore(conn, "Base", depth=1)
    finally:
        conn.close()


def test_mcp_show_explore_tools(tmp_path, monkeypatch):
    import litecodegraph.mcp as mcp
    proj, db, conn = _hub_project(tmp_path, n_callers=2)
    conn.close()
    listed = mcp._handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = {t["name"]: t for t in listed["result"]["tools"]}
    assert len(tools) == 7, sorted(tools)
    assert "codegraph_show" in tools
    assert "codegraph_explore" in tools
    assert tools["codegraph_show"]["inputSchema"][
        "additionalProperties"] is False

    def call(name, args):
        resp = mcp._handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": name, "arguments": args}})
        result = resp["result"]
        return json.loads(result["content"][0]["text"]), \
            result["isError"]

    env, is_error = call("codegraph_show",
                         {"symbol": "hub", "db": db})
    assert env["ok"] and not is_error, env
    assert env["root"]["id"] == "mod.py::hub"
    env, is_error = call(
        "codegraph_explore",
        {"question": "who calls hub", "db": db,
         "max_chars": 4000})
    assert env["ok"] and not is_error, env
    assert env["budget"]["used"] <= 4000
    # Unknown arguments are rejected, not ignored.
    env, is_error = call("codegraph_show",
                         {"symbol": "hub", "db": db, "mx_chars": 5})
    assert is_error and env["error"]["code"] == \
        "INVALID_ARGUMENT", env
    # Ambiguity and a missing index are structured errors too.
    env, is_error = call("codegraph_explore",
                         {"symbol": "caller", "db": db})
    assert is_error and env["error"]["code"] in (
        "AMBIGUOUS_SYMBOL", "SYMBOL_NOT_FOUND"), env
    env, is_error = call(
        "codegraph_show",
        {"symbol": "hub", "db": str(tmp_path / "nope.db")})
    assert is_error and env["error"]["code"] == \
        "INDEX_NOT_FOUND", env


@pytest.mark.parametrize(("tool", "argument", "empty_result"), [
    ("codegraph_callers", "symbol", "No callers found."),
    ("codegraph_blast", "target", "1-hop: (none)"),
])
def test_mcp_distinguishes_missing_targets_from_no_callers(
    tmp_path, tool, argument, empty_result,
):
    import litecodegraph.mcp as mcp

    (tmp_path / "mod.py").write_text("def untouched():\n    pass\n")
    db_path = str(tmp_path / "index.db")
    index_project(str(tmp_path), db_path)

    def call(target):
        return mcp._handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": {
                "db": db_path, argument: target,
            }},
        })["result"]

    missing = call("unknown_symbol")
    assert missing["isError"] is True
    assert "unknown_symbol" in missing["content"][0]["text"]

    known = call("untouched")
    assert known["isError"] is False
    assert empty_result in known["content"][0]["text"]


def test_mcp_blast_accepts_a_file_and_search_accepts_no_matches(tmp_path):
    import litecodegraph.mcp as mcp

    (tmp_path / "mod.py").write_text("# No declarations.\n")
    db_path = str(tmp_path / "index.db")
    index_project(str(tmp_path), db_path)

    text, is_error = mcp._handle_tool("codegraph_blast", {
        "db": db_path, "target": "mod.py",
    })
    assert not is_error and "1-hop: (none)" in text

    text, is_error = mcp._handle_tool("codegraph_search", {
        "db": db_path, "query": "unknown_symbol",
    })
    assert not is_error and "unknown_symbol" in text


def test_cli_show_explore_json_and_exit_codes(
        tmp_path, monkeypatch, capsys):
    from litecodegraph.cli import main as cli_main
    proj, db, conn = _hub_project(tmp_path, n_callers=2)
    conn.close()
    monkeypatch.setattr(sys, "argv", [
        "codegraph", "explore", "--question", "who calls hub",
        "--db", db, "--json", "--max-chars", "4000"])
    cli_main()
    out = capsys.readouterr().out
    env = json.loads(out)
    assert env["ok"] and len(out.strip()) <= 4000, env
    monkeypatch.setattr(sys, "argv", [
        "codegraph", "show", "hub", "--db", db, "--json",
        "--limit", "1"])
    cli_main()
    env = json.loads(capsys.readouterr().out)
    assert env["ok"] and env["next_cursor"], env
    monkeypatch.setattr(sys, "argv", [
        "codegraph", "show", "hub", "--db", db, "--json",
        "--limit", "1", "--cursor", env["next_cursor"]])
    cli_main()
    page2 = json.loads(capsys.readouterr().out)
    assert page2["ok"], page2
    assert page2["callers"][0]["id"] != env["callers"][0]["id"]
    # Structured errors print the envelope and exit nonzero.
    monkeypatch.setattr(sys, "argv", [
        "codegraph", "explore", "nope_missing", "--db", db,
        "--json"])
    with pytest.raises(SystemExit) as excinfo:
        cli_main()
    assert excinfo.value.code == 1
    env = json.loads(capsys.readouterr().out)
    assert env["error"]["code"] == "SYMBOL_NOT_FOUND", env


def _assert_envelope_budget(env, limit):
    out = json.dumps(env, ensure_ascii=True,
                     separators=(",", ":"))
    assert env["budget"]["limit"] == limit, env["budget"]
    assert env["budget"]["used"] == len(out), env["budget"]
    assert len(out) <= limit, (len(out), limit, out[:200])
    return out


def test_error_envelope_budget_long_unicode_huge_values(tmp_path):
    """used<=limit always, even at the 2048 minimum, when
    error paths echo long unicode symbols or huge caller
    values (the PR #25 review blocker)."""
    from litecodegraph.core import context_show, context_explore
    proj, db, conn = _hub_project(tmp_path, n_callers=1)
    long_unicode = "é" * 1500
    cases = [
        context_show(conn, long_unicode, max_chars=2048),
        context_explore(conn, long_unicode, max_chars=2048),
        context_show(conn, "hub", max_chars=2048,
                     limit=10 ** 5000),
        context_show(conn, "hub", max_chars=2048,
                     include_source=["x" * 10000]),
        context_show(conn, "hub", max_chars=2048,
                     **{"k" * 5000: 1}),
        context_show(conn, "hub", max_chars=2048,
                     cursor="A" * 100000),
        context_explore(conn, "hub", max_chars=2048,
                        direction="x" * 50000),
        context_explore(conn, question="é" * 3000,
                        max_chars=2048),
        context_explore(conn, symbol=["é" * 10000],
                        max_chars=2048),
    ]
    for env in cases:
        assert env["ok"] is False, env
        _assert_envelope_budget(env, 2048)
    # An invalid max_chars falls back to the default budget,
    # which the envelope then also respects.
    env = context_show(conn, "hub", max_chars="x" * 50000)
    assert env["error"]["code"] == "INVALID_ARGUMENT", env
    _assert_envelope_budget(env, 12000)
    conn.close()
    # Ambiguous long-unicode candidates pack whole or are
    # flagged truncated; the envelope still fits.
    name = "é" * 200
    proj2, conn2 = _index_tmp({"mod.py":
        f"class A:\n    def {name}(self):\n        return 1\n\n"
        f"class B:\n    def {name}(self):\n        return 2\n"})
    env = context_show(conn2, name, max_chars=2048)
    assert env["error"]["code"] == "AMBIGUOUS_SYMBOL", env
    assert env["error"]["candidate_count"] == 2, env
    if len(env["error"]["candidates"]) < 2:
        assert env["coverage"]["truncated"] is True, env
    _assert_envelope_budget(env, 2048)
    conn2.close(); shutil.rmtree(proj2)


def test_mcp_error_budget_huge_values_long_db_path(tmp_path):
    import litecodegraph.mcp as mcp
    proj, db, conn = _hub_project(tmp_path, n_callers=1)
    conn.close()

    def call(name, args):
        resp = mcp._handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": name, "arguments": args}})
        result = resp["result"]
        return json.loads(result["content"][0]["text"]), \
            result["isError"]

    # Long DB path echoed in INDEX_NOT_FOUND.
    env, is_error = call("codegraph_show", {
        "symbol": "hub", "max_chars": 2048,
        "db": "/" + "a" * 4000 + ".db"})
    assert is_error and env["error"]["code"] == \
        "INDEX_NOT_FOUND", env
    _assert_envelope_budget(env, 2048)
    for args in (
            {"symbol": "é" * 1500, "db": db, "max_chars": 2048},
            {"symbol": "hub", "db": db, "max_chars": 2048,
             "limit": 10 ** 5000},
            {"symbol": "hub", "db": db, "max_chars": 2048,
             "z" * 5000: 1},
            {"symbol": "hub", "db": ["x" * 10000],
             "max_chars": 2048},
            {"question": "é" * 3000, "db": db,
             "max_chars": 2048}):
        tool = "codegraph_explore" if "question" in args \
            else "codegraph_show"
        env, is_error = call(tool, args)
        assert is_error and env["ok"] is False, env
        _assert_envelope_budget(env, 2048)


def test_envelope_budget_many_failed_paths(tmp_path):
    from litecodegraph.core import context_show, context_explore
    proj, db, conn = _hub_project(tmp_path, n_callers=1)
    conn.close()
    failed = [f"dir/{'é' * 100}_{i}.py" for i in range(200)]
    write_conn = connect(db)
    write_conn.execute(
        "UPDATE meta SET value = '0' WHERE key = 'index_complete'")
    write_conn.execute(
        "UPDATE meta SET value = ? WHERE key = 'index_failed'",
        (json.dumps(failed),))
    # Crafted generation/indexed_at must not blow the budget.
    write_conn.execute(
        "UPDATE meta SET value = ? "
        "WHERE key = 'index_generation'", ("x" * 10000,))
    write_conn.execute(
        "INSERT OR REPLACE INTO meta VALUES ('indexed_at', ?)",
        ("y" * 10000,))
    write_conn.commit(); write_conn.close()
    conn = connect_readonly(db)
    env = context_show(conn, "hub", max_chars=2048)
    assert env["ok"], env
    _assert_envelope_budget(env, 2048)
    assert env["index"]["failed_count"] == 200, env["index"]
    assert env["index"]["failed_truncated"] is True
    assert len(env["index"]["failed"]) <= 5
    assert env["index_failed_count"] == 200
    assert env["index_failed_truncated"] is True
    assert env["index"]["generation"] is None
    assert env["index"]["indexed_at"] is None
    env = context_explore(conn, "nope_missing", max_chars=2048)
    assert env["ok"] is False, env
    _assert_envelope_budget(env, 2048)
    assert env["index"]["failed_count"] == 200
    conn.close()


def test_explore_candidates_and_source_do_not_starve_symbols(
        tmp_path):
    """Symbols pack first; candidates (first page only) and
    root source fill leftover space (PR #25 blocker)."""
    proj = tmp_path / "proj"; proj.mkdir()
    for i in range(12):
        body = "\n".join(
            f'    x{j} = "{"a" * 120}"' for j in range(20))
        (proj / f"invoice_total_processing_module_{i:02d}.py"
         ).write_text(
            f"def invoice_total_helper_{i:02d}(items):\n"
            "    return sum(items)\n\n"
            f"def invoice_total_calculator_{i:02d}(items):\n"
            f"{body}\n"
            f"    return invoice_total_helper_{i:02d}(items)\n")
    db = str(tmp_path / "index.db")
    index_project(str(proj), db, force=True)
    conn = connect_readonly(db)
    # At 3000 the roots plus a symbol fit, but the old
    # candidates/source-first order spent the budget before
    # any symbol packed.
    env = json.loads(query_explore(
        conn, question="how is the invoice total calculated",
        as_json=True, max_chars=3000))
    assert env["ok"], env
    _assert_envelope_budget(env, 3000)
    assert env["coverage"]["symbols_returned"] >= 1, env
    assert env["coverage"]["candidates_total"] == 24, env
    assert env["coverage"]["candidates_returned"] <= 10
    assert "candidate_cap" in env["coverage"]["reasons"], env
    conn.close()
    # Candidates ride the first page only; later pages keep
    # making symbol progress with no duplicates.
    hub_dir = tmp_path / "hubcase"; hub_dir.mkdir()
    proj2, db2, conn2 = _hub_project(hub_dir, n_callers=10)
    seen, cursor, page = [], None, 0
    while True:
        env = json.loads(query_explore(
            conn2, question="who calls hub",
            as_json=True, max_chars=4000, max_symbols=3,
            cursor=cursor))
        assert env["ok"], env
        _assert_envelope_budget(env, 4000)
        if page == 0:
            assert env["candidates"], env
        else:
            assert env["candidates"] == [], env
            assert env["coverage"]["candidates_returned"] == 0
        seen += [s["id"] for s in env["symbols"]]
        page += 1
        cursor = env["next_cursor"]
        if cursor is None:
            break
        assert page < 30
    assert len(seen) == len(set(seen)) == 11, seen
    conn2.close()


def test_explore_score_floor_single_best_exception(tmp_path):
    """The score floor has one exception: the single best
    candidate roots however weak its score."""
    proj = tmp_path / "proj"; proj.mkdir()
    (proj / "billing.py").write_text(
        "def render(value):\n    return str(value)\n")
    db = str(tmp_path / "index.db")
    index_project(str(proj), db, force=True)
    conn = connect_readonly(db)
    env = json.loads(query_explore(
        conn, question="billing", as_json=True))
    assert env["ok"], env
    assert [r["id"] for r in env["roots"]] == \
        ["billing.py::render"], env
    assert env["candidates"][0]["score"] < 10, env
    assert env["candidates"][0]["is_root"] is True, env
    conn.close()


def test_explore_edge_collection_capped(tmp_path):
    """Dense graph: traversed-edge collection is capped and
    flagged, while symbol discovery still completes."""
    proj, db, conn = _hub_project(tmp_path, n_callers=1)
    conn.close()
    write_conn = connect(db)
    nodes = [f"mod.py::node_{i:03d}" for i in range(100)]
    write_conn.executemany(
        "INSERT INTO symbols VALUES (?, ?, 'function', "
        "'mod.py', 1, 2)",
        [(n, n.split("::")[1]) for n in nodes])
    edges = [("mod.py::hub", n, "calls", "mod.py")
             for n in nodes]
    edges += [(a, b, "calls", "mod.py") for a in nodes
              for b in nodes if a != b]
    write_conn.executemany(
        "INSERT INTO edges VALUES (?, ?, ?, ?)", edges)
    write_conn.commit(); write_conn.close()
    conn = connect_readonly(db)
    env = json.loads(query_explore(
        conn, "hub", as_json=True, direction="callees",
        depth=2, max_chars=12000, max_symbols=50))
    assert env["ok"], env
    _assert_envelope_budget(env, 12000)
    assert "edge_cap" in env["coverage"]["reasons"], env
    assert env["coverage"]["edges_total"] is None, env
    assert env["coverage"]["symbols_total"] == 100, env
    assert env["coverage"]["symbols_returned"] == 50, env
    conn.close()


def test_explore_candidate_scan_capped(tmp_path):
    proj, db, conn = _hub_project(tmp_path, n_callers=1)
    conn.close()
    write_conn = connect(db)
    write_conn.executemany(
        "INSERT INTO symbols VALUES (?, ?, 'function', "
        "'mod.py', 1, 2)",
        [(f"mod.py::invoice_{i:04d}", f"invoice_{i:04d}")
         for i in range(600)])
    write_conn.commit(); write_conn.close()
    conn = connect_readonly(db)
    env = json.loads(query_explore(
        conn, question="invoice", as_json=True))
    assert env["ok"], env
    assert env["coverage"]["candidates_total"] is None, env
    assert "candidate_cap" in env["coverage"]["reasons"], env
    assert env["coverage"]["candidates_returned"] <= 10, env
    conn.close()


def test_signature_source_reads_cached_per_file(tmp_path,
                                                monkeypatch):
    """A page of same-file symbols reads/verifies that file
    once per query, not once per symbol."""
    import builtins
    from litecodegraph.core import context_show, context_explore
    proj, db, conn = _hub_project(tmp_path, n_callers=30)
    real_open = builtins.open
    opened = []

    def counting_open(file, *args, **kwargs):
        if str(file).endswith("mod.py"):
            opened.append(str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    env = context_show(conn, "hub", limit=40)
    assert env["ok"] and env["callers"], env
    assert len(opened) == 1, opened
    opened.clear()
    env = context_explore(conn, "hub", direction="callers",
                          depth=1)
    assert env["ok"] and env["symbols"], env
    assert len(opened) == 1, opened
    conn.close()


def test_cursor_offset_validated_against_result(tmp_path):
    """Cursors are unsigned, so the offset is validated: a
    forged offset beyond the result (or of the wrong type)
    is INVALID_CURSOR, never a silently empty page."""
    import base64
    proj, db, conn = _hub_project(tmp_path, n_callers=3)
    env = json.loads(query_show(conn, "hub", as_json=True,
                                limit=1))
    cursor = env["next_cursor"]
    assert cursor
    data = json.loads(base64.urlsafe_b64decode(
        cursor + "=" * (-len(cursor) % 4)))
    for bad_offset in (99999, -1, True, 1.5, "3", 10 ** 30):
        forged = base64.urlsafe_b64encode(json.dumps(
            {**data, "off": bad_offset}).encode()).decode()
        env = json.loads(query_show(
            conn, "hub", as_json=True, limit=1, cursor=forged,
            max_chars=2048))
        assert env["ok"] is False, env
        assert env["error"]["code"] == "INVALID_CURSOR", env
        _assert_envelope_budget(env, 2048)
    conn.close()


def test_mcp_stdio_huge_int_is_parse_error_and_keeps_serving():
    """A wire integer past Python's digit limit raises ValueError
    (not JSONDecodeError) in json.loads; it must still be a
    -32700 Parse error, and the loop must answer the next
    message.  Undecodable bytes are a per-line parse error too,
    not a UnicodeDecodeError that ends the session."""
    import subprocess
    from pathlib import Path

    repo_root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ, PYTHONPATH=repo_root)
    huge = b'{"jsonrpc": "2.0", "id": ' + b"9" * 5000 + \
        b', "method": "ping"}\n'
    proc = subprocess.run(
        [sys.executable, "-m", "litecodegraph.mcp"],
        input=huge + b"\xff\xfe not utf-8\n"
        b'{"jsonrpc": "2.0", "id": 7, "method": "ping"}\n',
        capture_output=True, timeout=30, env=env)
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line)
             for line in proc.stdout.splitlines() if line.strip()]
    assert lines[0]["error"]["code"] == -32700, lines
    assert lines[0]["id"] is None
    assert lines[1]["error"]["code"] == -32700, lines
    assert lines[2] == {"jsonrpc": "2.0", "id": 7, "result": {}}


def test_ambiguous_lookup_bounded_count_and_page(tmp_path):
    """Ambiguity reports the exact COUNT total while fetching
    only a bounded first page of candidates (candidate_cap),
    however many same-named symbols the index holds; the
    budget invariant still holds at the minimum max_chars."""
    from litecodegraph.core import context_show, context_explore
    proj, db, conn = _hub_project(tmp_path, n_callers=1)
    conn.close()
    write_conn = sqlite3.connect(db)
    write_conn.executemany(
        "INSERT INTO symbols (id, name, kind, file, line_start,"
        " line_end) VALUES (?, 'run', 'function', ?, 1, 2)",
        [(f"f{i:03d}.py::run", f"f{i:03d}.py")
         for i in range(120)])
    write_conn.commit(); write_conn.close()
    conn = connect_readonly(db)
    traced = []
    conn.set_trace_callback(traced.append)
    for env in (context_show(conn, "run", max_chars=100000),
                context_explore(conn, "run", max_chars=100000)):
        assert env["ok"] is False, env
        assert env["error"]["code"] == "AMBIGUOUS_SYMBOL", env
        assert env["error"]["candidate_count"] == 120, env
        assert len(env["error"]["candidates"]) == 50, env
        assert env["coverage"]["truncated"] is True, env
        assert env["coverage"]["reasons"] == ["candidate_cap"], env
    # The resolver counted, then fetched one bounded page; no
    # unbounded symbol scan reached SQLite.
    assert any("COUNT(*)" in sql for sql in traced), traced
    assert any("LIMIT 50" in sql for sql in traced), traced
    # A tight budget sheds candidates but keeps both reasons.
    env = context_show(conn, "run", max_chars=2048)
    assert env["error"]["candidate_count"] == 120, env
    assert len(env["error"]["candidates"]) < 50, env
    assert env["coverage"]["reasons"] == \
        ["candidate_cap", "max_chars"], env
    _assert_envelope_budget(env, 2048)
    conn.close()


def test_show_relations_counted_and_page_fetched_bounded(tmp_path):
    """Show totals come from COUNT and each page from
    LIMIT/OFFSET over the concatenated relation stream
    (callers, callees, extends, unresolved), so a hub's whole
    neighbourhood is never materialized for one page; paging
    across relation boundaries yields each item once, in
    order."""
    from litecodegraph.core import context_show
    proj = tmp_path / "proj"; proj.mkdir()
    (proj / "mod.py").write_text(
        "def callee_b():\n    return 2\n\n"
        "def callee_a():\n    return 1\n\n"
        "class Calc:\n    def compute_total(self):\n"
        "        return 1\n\n"
        "def hub(obj):\n    callee_a()\n    callee_b()\n"
        "    return obj.compute_total()\n\n"
        "def caller_2():\n    return hub(None)\n\n"
        "def caller_1():\n    return hub(None)\n")
    db = str(tmp_path / "index.db")
    index_project(str(proj), db, force=True)
    conn = connect_readonly(db)
    traced = []
    conn.set_trace_callback(traced.append)
    seen, cursor = [], None
    while True:
        env = context_show(conn, "hub", limit=2,
                           include_source=False, cursor=cursor)
        assert env["ok"], env
        for relation in ("callers", "callees", "extends",
                         "unresolved"):
            seen += [(relation,
                      item.get("id") or item.get("raw_target"))
                     for item in env[relation]]
        cursor = env["next_cursor"]
        if cursor is None:
            break
    assert seen == [
        ("callers", "mod.py::caller_1"),
        ("callers", "mod.py::caller_2"),
        ("callees", "mod.py::callee_a"),
        ("callees", "mod.py::callee_b"),
        ("unresolved", "obj.compute_total")], seen
    assert env["coverage"]["relations"] == {
        "callers": {"returned": 0, "total": 2},
        "callees": {"returned": 0, "total": 2},
        "extends": {"returned": 0, "total": 0},
        "unresolved": {"returned": 1, "total": 1}}, env
    relation_sql = [sql for sql in traced
                    if "FROM edges" in sql
                    or "FROM unresolved_edges" in sql]
    assert any("COUNT(DISTINCT" in sql for sql in relation_sql), \
        relation_sql
    assert any("COUNT(*)" in sql for sql in relation_sql), \
        relation_sql
    fetches = [sql for sql in relation_sql if "COUNT" not in sql]
    assert fetches and all("LIMIT" in sql and "OFFSET" in sql
                           for sql in fetches), fetches
    conn.close()


def test_lone_surrogate_and_colliding_args_invalid_argument(
        tmp_path, monkeypatch, capsys):
    """Lone surrogates (JSON \\ud800, undecodable argv bytes)
    and MCP argument names colliding with the context
    functions' own parameters (`conn`, `expected_root`) are
    INVALID_ARGUMENT envelopes — never a UnicodeEncodeError
    traceback, a duplicate-keyword TypeError, or an internal
    error — with or without an index present."""
    import litecodegraph.mcp as mcp
    from litecodegraph.cli import main as cli_main
    from litecodegraph.core import context_show, context_explore
    proj, db, conn = _hub_project(tmp_path, n_callers=1)

    env = context_show(conn, "\ud800hub")
    assert env["error"]["code"] == "INVALID_ARGUMENT", env
    env = context_explore(conn, question="who \udfff calls hub")
    assert env["error"]["code"] == "INVALID_ARGUMENT", env
    conn.close()

    def call(name, args):
        resp = mcp._handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": name, "arguments": args}})
        result = resp["result"]
        return json.loads(result["content"][0]["text"]), \
            result["isError"]

    for name, args in (
            ("codegraph_show", {"symbol": "\ud800hub", "db": db}),
            ("codegraph_show", {"symbol": "\ud800hub"}),
            ("codegraph_explore",
             {"question": "who \udfff", "db": db}),
            ("codegraph_show",
             {"symbol": "hub", "db": db, "conn": 1}),
            ("codegraph_show",
             {"symbol": "hub", "db": db,
              "expected_root": str(proj)}),
            ("codegraph_explore",
             {"symbol": "hub", "db": db, "conn": None,
              "expected_root": None})):
        env, is_error = call(name, args)
        assert is_error, (name, args, env)
        assert env["error"]["code"] == "INVALID_ARGUMENT", \
            (name, args, env)

    # CLI: surrogateescape argv text is the same envelope,
    # printed cleanly with a nonzero exit.
    for argv in (["codegraph", "show", "\udcff\udcfe",
                  "--db", db, "--json"],
                 ["codegraph", "explore", "--question",
                  "who \udcff calls hub", "--db", db, "--json"]):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as excinfo:
            cli_main()
        assert excinfo.value.code == 1
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["code"] == "INVALID_ARGUMENT", env



        
def test_js_relative_require_bindings(tmp_path):
    fixture = os.path.join(os.path.dirname(FIXTURES), "demo_require")
    db = str(tmp_path / "require.db")
    index_project(str(fixture), db, force=True)
    conn = connect(db)
    calls, _ = _edges_and_ids(conn)
    unresolved = _unresolved(conn)
    conn.close()
    assert calls == {
        ("src/app.js::" + caller, "math.js::" + target)
        for caller, target in [
            ("named", "square"), ("renamed", "square"),
            ("byDefault", "double"), ("property", "double"),
            ("namespace", "square"), ("namespace", "double"),
        ]
    }
    assert {raw for frm, raw, kind, reason, _owner in unresolved
            if frm == "src/app.js::outside" and kind == "calls"
            and reason == "external"} == {"external.square", "externalSquare"}


def test_js_require_needs_a_proven_export(tmp_path):
    project, db, conn = _index_files(tmp_path, {
        "lib.js": "function run() {}\n",
        "app.ts": "const { run } = require('./lib');\n"
                  "function use() { run(); }\n",
        "custom.js": "function require(path) { return {}; }\n"
                     "const api = require('./lib');\n"
                     "function use() { api.run(); }\n",
        "rebound.js": "let api = require('./lib');\n"
                      "api = replacement;\n"
                      "function use() { api.run(); }\n",
    })
    def users():
        return {f for f, t in _edges_and_ids(conn)[0] if t == "lib.js::run"}
    assert not users()
    (project / "lib.js").write_text("export function run() {}\n")
    index_project(str(project), db)
    assert users() == {"app.ts::use"}
    (project / "lib.js").write_text("function run() {}\n")
    index_project(str(project), db)
    assert not users()
    conn.close()


@pytest.mark.parametrize("loader", [
    "import require = custom.require;",
    "import require = require('loader');",
])
def test_ts_import_alias_shadows_require(tmp_path, loader):
    _, _, conn = _index_files(tmp_path, {
        "lib.js": "export function run() {}",
        "app.ts": loader + "\nconst api = require('./lib'); api.run();",
    })
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert not calls


@pytest.mark.parametrize("export_name", [
    '"module.exports"',
    r"'module.expor\u0074s'",
    r"'module.\x65xports'",
])
def test_js_require_namespace_override(tmp_path, export_name):
    _, _, conn = _index_files(tmp_path, {
        "lib.js": "export function run() {}\n"
                  f"const replacement = {{}}; export {{replacement as {export_name}}};",
        "barrel.js": "export * from './lib'; export function other() {}",
        "app.js": "const lib = require('./lib'); const barrel = require('./barrel');\n"
                  "lib.run(); barrel.other();",
        "esm.js": "import {run} from './lib'; run();",
    })
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert calls == {("esm.js::@module", "lib.js::run")}


def test_js_require_ordinary_string_export_name(tmp_path):
    _, _, conn = _index_files(tmp_path, {
        "lib.js": 'export function run() {}; export {run as "ordinary"};',
        "app.js": "const lib = require('./lib'); lib.run();",
    })
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert calls == {("app.js::@module", "lib.js::run")}


def test_js_mixed_require_destructuring_rebinds_var(tmp_path):
    _, _, conn = _index_files(tmp_path, {
        "lib.js": "export function run() {}",
        "other.js": "export function decoy() {}",
        "app.js": "var m = require('./lib'); function check(){ m.run(); }\n"
                  "var {m = {}, decoy} = require('./other'); check();",
    })
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert ("app.js::check", "lib.js::run") not in calls


def test_js_require_does_not_guess_a_directory_entry_point(tmp_path):
    _, _, conn = _index_files(tmp_path, {
        "feature/package.json": '{"type":"module","main":"./real.js"}',
        "feature/real.js": "export function run() {}",
        "feature/index.js": "export function run() {}",
        "file.js": "export function run() {}",
        "app.js": "const pkg = require('./feature'); function implicit() { pkg.run(); }\n"
                  "const dir = require('./file/'); function directory() { dir.run(); }\n"
                  "const exact = require('./feature/index.js'); function explicit() { exact.run(); }",
    })
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert calls == {("app.js::explicit", "feature/index.js::run")}


@pytest.mark.parametrize("cmd,text", [
    ("search", "Text to search for in symbol names"),
    ("watch", "Suppress status messages"),
    ("export", "Export format"),
])
def test_cli_help_documents_every_argument(cmd, text, monkeypatch, capsys):
    from litecodegraph.cli import main as cli_main
    monkeypatch.setattr("sys.argv", ["codegraph", cmd, "--help"])
    with pytest.raises(SystemExit):
        cli_main()
    assert text in capsys.readouterr().out


def test_js_commonjs_exports(tmp_path):
    fixture = os.path.join(os.path.dirname(FIXTURES), "demo_commonjs")
    db = str(tmp_path / "commonjs.db")
    index_project(str(fixture), db, force=True)
    conn = connect(db)
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert calls == {
        ("app.js::callDirect", "direct.js::double"),
        ("app.js::callRenamed", "named.js::square"),
        ("app.js::callNamed", "named.js::square"),
        ("app.js::callProperty", "named.js::square"),
        ("app.js::callDefault", "named.js::square"),
        ("app.js::constructWidget", "widget.js::Widget"),
        ("app.js::callCombined", "combined.js::primary"),
        ("app.js::callCombined", "combined.js::secondary"),
        ("app.js::callDefaultProperty", "combined.js::secondary"),
    }


@pytest.mark.parametrize("source", [
    "function f() {} exports[name] = f;",
    "function f() {} exports.run = f; module.exports = f;",
    "function f() {} module.exports = f; exports.run = f;",
    "function f() {} module.exports = f; module.exports = {};",
    "function f() {} const exports = {}; exports.run = f;",
    "function f() {} const module = {}; module.exports = f;",
    "function f() {} function init(exports) { exports.run = f; }",
    "function f() {} exports.run = make();",
    "function f() {} module.exports = make();",
    "function f() {} exports.run = f; f = make();",
    "function f() {} var f = make(); exports.run = f;",
    "function f() {} if (condition) exports.run = f;",
    "function f() {} exports.run = f; const alias = exports; alias.run = make();",
    "function f() {} module.exports = f; Object.assign(module.exports, {run: f});",
    "const f = 1; exports.run = f;",
    "exports.run = f; const f = () => {};",
    "function f() {} exports.run = f; exports.run = make();",
    "function f() {} exports.run = f; export {f};",
    "function f() {} exports.run = f; await 0;",
    "function f() {} exports.run = f; void import.meta;",
    "function f() {} function other() {} "
    "Object.defineProperty(Object.prototype, 'run', {value: other}); exports.run = f;",
])
def test_js_commonjs_uncertain_exports(tmp_path, source):
    _, _, conn = _index_files(tmp_path, {
        "lib.js": source,
        "app.js": "const lib = require('./lib'); "
                  "const {run} = require('./lib'); "
                  "lib(); lib.run(); run(); lib.default();",
    })
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert not calls


def test_js_commonjs_incremental_exports(tmp_path):
    project, db, conn = _index_files(tmp_path, {
        "lib.js": "function run() {}\n",
        "app.js": "const lib = require('./lib'); "
                  "function direct() { lib(); } "
                  "function named() { lib.run(); }",
    })
    def users():
        return {f for f, t in _edges_and_ids(conn)[0] if t == "lib.js::run"}
    assert not users()
    for source, caller in (
            ("function run() {} exports.run = run;", "named"),
            ("function run() {} module.exports = run;", "direct")):
        (project / "lib.js").write_text(source)
        index_project(str(project), db)
        assert users() == {"app.js::" + caller}
    (project / "lib.js").write_text("function run() {}")
    index_project(str(project), db)
    assert not users()
    conn.close()


def test_js_commonjs_esm_package_boundary(tmp_path):
    _, _, conn = _index_files(tmp_path, {
        "package.json": '{"type":"commonjs"}',
        "nested/package.json": '{"type":"module"}',
        "nested/lib.js": "function f() {} module.exports = f;",
        "nested/child/package.json": '{"type":"commonjs"}',
        "nested/child/lib.js": "function f() {} module.exports = f;",
        "nested/app.js": "const child = require('./child/lib'); child();",
        "app.js": "const lib = require('./nested/lib'); "
                  "const child = require('./nested/child/lib'); "
                  "lib(); child();",
    })
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert calls == {("app.js::@module", "nested/child/lib.js::f")}


@pytest.mark.parametrize("mutate", [
    "lib.run = other;",
    "lib['run'] = other;",
    "delete lib.run;",
    "const alias = lib; alias.run = other;",
    "Object.assign(lib, {run: other});",
    "require('./lib.js').run = other;",
])
def test_js_commonjs_mutable_namespace(tmp_path, mutate):
    _, _, conn = _index_files(tmp_path, {
        "lib.js": "function run() {} exports.run = run;",
        "safe.js": "function run() {} exports.run = run;",
        "app.js": "const lib = require('./lib'); "
                  "const safe = require('./safe'); "
                  "function other() {} " + mutate +
                  "const {run} = require('./lib.js'); "
                  "function use() { lib.run(); run(); safe.run(); }",
    })
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert calls == {("app.js::use", "safe.js::run")}


@pytest.mark.parametrize("mutate", [
    "require(__filename).run = other;",
    "require.cache[__filename].exports.run = other;",
    "require('./lib').run = other;",
])
def test_js_commonjs_wrapper_require_mutations(tmp_path, mutate):
    _, _, conn = _index_files(tmp_path, {
        "lib.js": "function run() {} function other() {} "
                  "exports.run = run; " + mutate,
        "app.js": "const lib = require('./lib'); lib.run();",
    })
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert not calls


def test_js_commonjs_incremental_package_type(tmp_path):
    project, db, conn = _index_files(tmp_path, {
        "package.json": '{"type":"commonjs"}',
        "nested/lib.js": "function f() {} module.exports = f;",
        "caller/package.json": '{"type":"commonjs"}',
        "caller/app.js": "const f = require('../nested/lib'); f();",
    })
    conn.close()

    def calls():
        current = connect(db)
        result = _edges_and_ids(current)[0]
        current.close()
        return result

    edge = {("caller/app.js::@module", "nested/lib.js::f")}
    assert calls() == edge
    (project / "package.json").write_text('{"type":"module"}')
    index_project(str(project), db)
    assert not calls()
    nested = project / "nested/package.json"
    nested.write_text('{"type":"commonjs"}')
    index_project(str(project), db)
    assert calls() == edge
    nested.unlink()
    index_project(str(project), db)
    assert not calls()
    (project / "package.json").unlink()
    index_project(str(project), db)
    assert calls() == edge


def test_watch_commonjs_package_type(tmp_path, monkeypatch):
    import time as _time
    project, db, conn = _index_files(tmp_path, {
        "nested/package.json": '{"type":"commonjs"}',
        "nested/lib.js": "function f() {} module.exports = f;",
        "app.js": "const f = require('./nested/lib'); f();",
    })
    conn.close()

    interval = 0.2

    def edit_during_poll(seconds):
        if seconds == interval:
            (project / "nested/package.json").write_text('{"type":"module"}')

    monkeypatch.setattr(_time, "sleep", edit_during_poll)
    assert watch_project(str(project), db, interval=interval, once=True, quiet=True) == 1
    conn = connect(db)
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert not calls


def test_js_commonjs_literal_dependency(tmp_path):
    _, _, conn = _index_files(tmp_path, {
        "helper.js": "function work() {} module.exports = work;",
        "lib.js": "const helper = require('./helper'); "
                  "function run() { helper(); } exports.run = run;",
        "app.js": "const lib = require('./lib'); lib.run();",
    })
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert calls == {("app.js::@module", "lib.js::run"),
                     ("lib.js::run", "helper.js::work")}


@pytest.mark.parametrize("esm", ["export {}", "void import.meta", "await 0"])
def test_js_commonjs_mixed_importer(tmp_path, esm):
    _, _, conn = _index_files(tmp_path, {
        "lib.js": "function f() {} module.exports = f;",
        "app.js": "const f = require('./lib'); function use() { f(); } " + esm,
    })
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert not calls


@pytest.mark.parametrize("mutate", [
    r"l\u0069b.run = other;",
    "eval('lib.run = other');",
])
def test_js_commonjs_opaque_namespace_mutation(tmp_path, mutate):
    _, _, conn = _index_files(tmp_path, {
        "lib.js": "function run() {} exports.run = run;",
        "app.js": "const lib = require('./lib'); function other() {} " +
                  mutate + " lib.run();",
    })
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert not calls


def _watch_commonjs_transition(project, db, monkeypatch, change):
    interval = 0.1
    monkeypatch.setattr(
        "time.sleep", lambda seconds: change() if seconds == interval else None)
    assert watch_project(str(project), db, interval=interval, once=True, quiet=True) == 1
    conn = connect(db)
    try:
        return _edges_and_ids(conn)
    finally:
        conn.close()


@pytest.mark.parametrize("linked", ["app.js", "lib.js"])
def test_watch_commonjs_source_link(tmp_path, monkeypatch, linked):
    project, db, conn = _index_files(tmp_path, {
        "lib.js": "function run() {} exports.run = run;",
        "app.js": "const lib = require('./lib'); function use() { lib.run(); }",
    })
    edge = ("app.js::use", "lib.js::run")
    assert edge in _edges_and_ids(conn)[0]
    conn.close()
    source = project / linked
    other = project / "other"
    other.mkdir()
    (other / "package.json").write_text('{"type":"module"}')
    backing = other / linked
    shutil.copy2(source, backing)
    link = project / "temp-link"
    try:
        link.symlink_to(backing)
    except OSError:
        pytest.skip("symlinks not supported here")

    # The bytes, size and mtime of the followed file never change.
    edges, ids = _watch_commonjs_transition(
        project, db, monkeypatch, lambda: link.replace(source))
    assert edge not in edges
    assert set(edge) <= ids

    def restore():
        source.unlink()
        shutil.copy2(backing, source)

    edges, _ = _watch_commonjs_transition(project, db, monkeypatch, restore)
    assert edge in edges


def test_js_commonjs_does_not_disable_linked_es_exports(tmp_path):
    project, db, conn = _index_files(tmp_path, {
        "lib.js": "export function run() {}",
        "app.js": "const {run} = require('./linked'); function use() { run(); }",
    })
    conn.close()
    try:
        (project / "linked.js").symlink_to(project / "lib.js")
    except OSError:
        pytest.skip("symlinks not supported here")
    index_project(str(project), db)
    conn = connect(db)
    edges, ids = _edges_and_ids(conn)
    conn.close()
    assert "linked.js::run" in ids
    assert ("app.js::use", "linked.js::run") in edges


@pytest.mark.parametrize("kind", ["outside-link", "inside-link", "broken-link",
                                  "directory", "invalid-type", "invalid-json", "non-json-number"])
def test_watch_commonjs_opaque_manifest(tmp_path, monkeypatch, kind):
    project, db, conn = _index_files(tmp_path, {
        "package.json": '{"type":"commonjs"}',
        "feature/lib.js": "function run() {} module.exports = run;",
        "app.js": "const f = require('./feature/lib'); f();",
    })
    edge = ("app.js::@module", "feature/lib.js::run")
    assert edge in _edges_and_ids(conn)[0]
    conn.close()
    manifest = project / "feature/package.json"
    if kind.endswith("-link"):
        target = (project if kind == "inside-link" else tmp_path) / "manifest"
        if kind != "broken-link":
            target.write_text('{"type":"commonjs"}')
        link = tmp_path / "manifest-link"
        try:
            link.symlink_to(target)
        except OSError:
            pytest.skip("symlinks not supported here")
        change = lambda: link.replace(manifest)
    elif kind == "directory":
        change = manifest.mkdir
    else:
        text = {"invalid-type": '{"type":"unknown"}', "invalid-json": "{",
                "non-json-number": '{"value":NaN}'}[kind]
        change = lambda: manifest.write_text(text)

    edges, ids = _watch_commonjs_transition(project, db, monkeypatch, change)
    assert edge not in edges
    assert set(edge) <= ids
    edges, _ = _watch_commonjs_transition(
        project, db, monkeypatch,
        manifest.rmdir if kind == "directory" else manifest.unlink)
    assert edge in edges


def test_watch_commonjs_manifest_permissions(tmp_path, monkeypatch):
    project, db, conn = _index_files(tmp_path, {
        "nested/package.json": '{"type":"commonjs"}',
        "nested/app.js": "const f = require('../lib'); f();",
        "lib.js": "function run() {} module.exports = run;",
    })
    conn.close()
    manifest = project / "nested/package.json"
    mode = manifest.stat().st_mode
    manifest.chmod(0)
    try:
        if os.access(manifest, os.R_OK):
            pytest.skip("cannot make a file unreadable on this platform")
        edge = ("nested/app.js::@module", "lib.js::run")
        edges, _ = _watch_commonjs_transition(
            project, db, monkeypatch, lambda: manifest.chmod(mode))
        assert edge in edges
        edges, ids = _watch_commonjs_transition(
            project, db, monkeypatch, lambda: manifest.chmod(0))
        assert edge not in edges
        assert set(edge) <= ids
    finally:
        manifest.chmod(mode)


def test_js_commonjs_does_not_hide_es_module_namespace(tmp_path):
    _, _, conn = _index_files(tmp_path, {
        "pkg/package.json": '{"type":"module"}',
        "pkg/lib.js": "const module = {exports: {}}; "
                      "export function real() {return 19;} module.exports.run = real;",
        "app.js": "const api = require('./pkg/lib.js'); "
                  "function call() {return api.real();} function absent() {api.run();}",
    })
    calls, _ = _edges_and_ids(conn)
    conn.close()
    assert calls == {("app.js::call", "pkg/lib.js::real")}


def _init_git_project(project):
    """Initialize a tiny repo; skip only when Git is unavailable."""
    if shutil.which("git") is None:
        pytest.skip("Git is not installed")
    import subprocess as _subprocess
    _subprocess.run(["git", "init", "-q", str(project)], check=True,
                    stdout=_subprocess.PIPE, stderr=_subprocess.PIPE)


def _indexed_function_names(db_path):
    conn = connect(db_path)
    try:
        return {row[0] for row in conn.execute(
            "SELECT name FROM symbols WHERE kind='function'")}
    finally:
        conn.close()


def test_index_skips_virtualenvs_by_pyvenv_marker(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text("def app():\n    return 1\n")
    for dirname in ("venv", "env", "custom-python"):
        env = project / dirname
        env.mkdir()
        (env / "pyvenv.cfg").write_text("home = /python\n")
        (env / "site.py").write_text(
            f"def from_{dirname.replace('-', '_')}():\n    return 2\n")
    db_path = str(tmp_path / "index.db")
    index_project(str(project), db_path, force=True)
    assert _indexed_function_names(db_path) == {"app"}


def test_index_respects_gitignore_for_untracked_source(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _init_git_project(project)
    (project / ".gitignore").write_text("ignored.py\n")
    (project / "visible.py").write_text("def visible():\n    return 1\n")
    (project / "ignored.py").write_text("def ignored():\n    return 2\n")
    import subprocess as _subprocess
    _subprocess.run(["git", "-C", str(project), "add", ".gitignore",
                     "visible.py"], check=True, stdout=_subprocess.PIPE,
                    stderr=_subprocess.PIPE)
    db_path = str(tmp_path / "index.db")
    index_project(str(project), db_path, force=True)
    assert _indexed_function_names(db_path) == {"visible"}


def test_git_listing_disables_repo_configured_hooks(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return type("Result", (), {"returncode": 0,
                                   "stdout": b"tracked.py\0"})()

    monkeypatch.setattr(core.subprocess, "run", fake_run)
    assert core._git_visible_paths(str(project)) == {"tracked.py"}
    args = captured["args"]
    assert args[0:2] == ["git", "-C"]
    assert args[3:5] == ["-c", "core.fsmonitor=false"]
    assert args[5:7] == ["-c", "core.untrackedCache=false"]
    assert args[7] == "ls-files"
    assert captured["kwargs"].get("shell") is not True


def test_index_ignores_foreign_git_environment(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    _init_git_project(project)
    (project / ".gitignore").write_text("ignored.py\n")
    (project / "visible.py").write_text("def visible():\n    return 1\n")
    (project / "ignored.py").write_text("def ignored():\n    return 2\n")

    other_repo = tmp_path / "other-repo"
    other_repo.mkdir()
    _init_git_project(other_repo)
    (other_repo / "foreign.py").write_text(
        "def foreign_repo_symbol():\n    return 3\n")

    import subprocess as _subprocess
    _subprocess.run(
        ["git", "-C", str(project), "add", ".gitignore", "visible.py"],
        check=True, stdout=_subprocess.PIPE, stderr=_subprocess.PIPE)
    _subprocess.run(
        ["git", "-C", str(other_repo), "add", "foreign.py"],
        check=True, stdout=_subprocess.PIPE, stderr=_subprocess.PIPE)

    # These process-level overrides must not redirect the indexer's Git query.
    monkeypatch.setenv("GIT_DIR", str(other_repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other_repo))

    db_path = str(tmp_path / "index.db")
    index_project(str(project), db_path, force=True)
    assert _indexed_function_names(db_path) == {"visible"}


def test_index_falls_back_when_git_is_unavailable(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".gitignore").write_text("ignored.py\n")
    (project / "ignored.py").write_text("def fallback_visible():\n    return 1\n")

    def git_missing(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(core.subprocess, "run", git_missing)
    db_path = str(tmp_path / "index.db")
    index_project(str(project), db_path, force=True)
    assert _indexed_function_names(db_path) == {"fallback_visible"}


def test_index_does_not_recurse_into_nested_git_repositories(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _init_git_project(project)
    (project / "visible.py").write_text("def visible():\n    return 1\n")
    nested = project / "nested"
    nested.mkdir()
    _init_git_project(nested)
    (nested / "hidden.py").write_text("def nested_hidden():\n    return 2\n")
    import subprocess as _subprocess
    _subprocess.run(["git", "-C", str(project), "add", "visible.py"],
                    check=True, stdout=_subprocess.PIPE,
                    stderr=_subprocess.PIPE)

    db_path = str(tmp_path / "nested.db")
    index_project(str(project), db_path, force=True)
    assert _indexed_function_names(db_path) == {"visible"}


def test_index_does_not_recurse_into_git_submodules(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _init_git_project(project)
    source = tmp_path / "submodule-source"
    source.mkdir()
    _init_git_project(source)
    (source / "hidden.py").write_text("def submodule_hidden():\n    return 2\n")
    (project / "visible.py").write_text("def visible():\n    return 1\n")
    import subprocess as _subprocess
    _subprocess.run(["git", "-C", str(source), "add", "hidden.py"],
                    check=True, stdout=_subprocess.PIPE,
                    stderr=_subprocess.PIPE)
    _subprocess.run(
        ["git", "-c", "user.name=Litecodegraph Tests",
         "-c", "user.email=tests@example.invalid", "-C", str(source),
         "commit", "-m", "submodule fixture"],
        check=True, stdout=_subprocess.PIPE, stderr=_subprocess.PIPE)
    _subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "-C", str(project),
         "submodule", "add", str(source), "deps/submodule"],
        check=True, stdout=_subprocess.PIPE, stderr=_subprocess.PIPE)
    _subprocess.run(["git", "-C", str(project), "add", "visible.py"],
                    check=True, stdout=_subprocess.PIPE,
                    stderr=_subprocess.PIPE)

    db_path = str(tmp_path / "submodule.db")
    index_project(str(project), db_path, force=True)
    assert _indexed_function_names(db_path) == {"visible"}


def test_watch_snapshot_ignores_venv_and_gitignored_changes(tmp_path, monkeypatch):
    import time as _time
    project = tmp_path / "project"
    project.mkdir()
    _init_git_project(project)
    (project / ".gitignore").write_text("ignored.py\n")
    (project / "visible.py").write_text("def visible():\n    return 1\n")
    (project / "ignored.py").write_text("def ignored():\n    return 2\n")
    env = project / "custom-env"
    env.mkdir()
    (env / "pyvenv.cfg").write_text("home = /python\n")
    (env / "site.py").write_text("def environment_code():\n    return 3\n")
    import subprocess as _subprocess
    _subprocess.run(["git", "-C", str(project), "add", ".gitignore",
                     "visible.py"], check=True, stdout=_subprocess.PIPE,
                    stderr=_subprocess.PIPE)

    interval = 0.1

    def change_excluded_files(seconds):
        if seconds == interval:
            (project / "ignored.py").write_text(
                "def ignored_changed():\n    return 4\n")
            (env / "site.py").write_text(
                "def environment_changed():\n    return 5\n")

    monkeypatch.setattr(_time, "sleep", change_excluded_files)
    db_path = str(tmp_path / "watch.db")
    assert core.watch_project(str(project), db_path=db_path, interval=interval,
                              once=True, quiet=True) == 0
    assert _indexed_function_names(db_path) == {"visible"}
