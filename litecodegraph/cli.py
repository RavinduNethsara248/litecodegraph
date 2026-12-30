"""CLI entry point for litecodegraph.

Run `codegraph --help` or `python -m litecodegraph --help` to list the
available commands. Run `codegraph <command> --help` for a command's
options, or see the CLI reference in README.md for examples.
"""

import argparse
import json
import os
import sqlite3
import sys

from litecodegraph import __version__

from litecodegraph.core import (
    IndexLockTimeout,
    default_db_path,
    diagnose_index,
    connect_readonly,
    index_project,
    query_callers,
    query_blast,
    query_search,
    query_show,
    query_explore,
    query_stats,
    export_graph,
    DEFAULT_RESULT_LIMIT,
    DEFAULT_SEARCH_LIMIT,
    watch_project,
    diff_indexes,
    load_import_map,
    _find_db_bound,
    _validate_blast_hops,
    _validate_limit,
    _git_boundary_note,
    _check_text,
    _dumps,
    _error_envelope,
    _render_error_text,
)


def _fail(message, hint=None):
    print(f"error: {message}", file=sys.stderr)
    if hint:
        print(f"hint: {hint}", file=sys.stderr)
    sys.exit(1)


def _mermaid_label(text):
    # Mermaid uses decimal entities such as #34; inside quoted labels.
    return "".join(
        " " if not ch.isprintable() else
        ch if ch.isalnum() or ch in " ._:/-" else f"#{ord(ch)};"
        for ch in text)


def _render_mermaid(env):
    lines = ["flowchart LR"]
    if env["index"]["complete"] is not True:
        lines.append("    %% Index may be incomplete")
    if env["coverage"]["truncated"]:
        lines.append("    %% Results truncated: "
                     + ", ".join(env["coverage"]["reasons"]))
    ids = sorted({s["id"] for s in env["roots"] + env["symbols"]})
    nodes = {symbol: f"n{i}" for i, symbol in enumerate(ids)}
    for symbol, node in nodes.items():
        lines.append(f'    {node}["{_mermaid_label(symbol)}"]')
    # The envelope can include edges to symbols on a different page.
    # Mermaid would silently create extra nodes for those endpoints.
    for edge in env["edges"]:
        source, target = edge["from"], edge["to"]
        if source in nodes and target in nodes:
            kind = _mermaid_label(edge["kind"])
            lines.append(f"    {nodes[source]} -->|{kind}| {nodes[target]}")
    return "\n".join(lines)


def _doctor_versions():
    import platform
    from importlib import metadata

    versions = {"litecodegraph": __version__, "python": platform.python_version()}
    for package in ("tree-sitter", "tree-sitter-python", "tree-sitter-javascript",
                    "tree-sitter-typescript", "tree-sitter-go", "tree-sitter-rust"):
        try:
            versions[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            versions[package] = None
    return versions


def main():
    parser = argparse.ArgumentParser(
        prog="codegraph",
        description="Local code-graph indexer: tree-sitter + SQLite + FTS5. No cloud, no daemon.",
        epilog=(
            "examples:\n"
            "  codegraph index .\n"
            "  codegraph callers format_tokens\n"
            "  codegraph blast format_tokens --hops 2\n"
            "  codegraph search report --json\n"
            "  codegraph explore --question 'how does format_tokens work' --json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version",
                        version=f"codegraph {__version__} (litecodegraph)")
    sub = parser.add_subparsers(dest="command")

    # index
    p = sub.add_parser("index", help="Index a project into SQLite")
    p.add_argument("project", help="Project directory")
    p.add_argument("--db", help="Output DB path (default: ~/.codegraph/<project>-<root-hash>.db)")
    p.add_argument("--force", action="store_true", help="Clear tables before indexing")
    p.add_argument("--import-map", help="Import-prefix remap JSON (default: auto-detect .litecodegraph.json at the project root)")
    p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # callers
    p = sub.add_parser("callers", help="Who calls a symbol? (bare, Class.method, or file::Class.method)")
    p.add_argument("symbol", help="Bare name, qualified name, or full symbol ID")
    p.add_argument("--limit", type=int, default=DEFAULT_RESULT_LIMIT,
                   help="Max callers shown per matched symbol (at least 1, "
                        "default 200); JSON reports total/truncated, text "
                        "adds a (+ N more) line")
    p.add_argument("--db", help="Index DB path (default: DB bound to this project)")
    p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # blast
    p = sub.add_parser("blast", help="N-hop blast radius (ambiguous names report candidates)")
    p.add_argument("target", help="Bare name, qualified name, full symbol ID, or file path")
    p.add_argument("--hops", type=int, default=2, help="Max hops (1-10, default 2)")
    p.add_argument("--limit", type=int, default=DEFAULT_RESULT_LIMIT,
                   help="Max affected symbols shown per hop (at least 1, "
                        "default 200); JSON reports total/truncated, text "
                        "adds a (+ N more) line")
    p.add_argument("--db", help="Index DB path (default: DB bound to this project)")
    p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # search
    p = sub.add_parser("search", help="FTS5 symbol search")
    p.add_argument("query", help="Text to search for in symbol names")
    p.add_argument("--limit", type=int, default=DEFAULT_SEARCH_LIMIT,
                   help="Max symbols shown (at least 1, default 30); JSON "
                        "reports total/truncated, text adds a (+ N more) "
                        "line")
    p.add_argument("--db", help="Index DB path (default: DB bound to this project)")
    p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # show
    p = sub.add_parser("show", help="Show symbol: budgeted structured context (source window + callers/callees; ambiguous names report candidates)")
    p.add_argument("symbol", help="Bare name, qualified name, or full symbol ID")
    p.add_argument("--max-chars", type=int, default=12000,
                   help="Character budget for the serialized JSON envelope (2048-100000, default 12000)")
    p.add_argument("--limit", type=int, default=40,
                   help="Max relation items per page (default 40)")
    p.add_argument("--max-source-lines", type=int, default=80,
                   help="Max source lines in the window (default 80)")
    p.add_argument("--no-source", action="store_true",
                   help="Omit the source window")
    p.add_argument("--cursor", help="Continuation cursor from a previous show page")
    p.add_argument("--db", help="Index DB path (default: DB bound to this project)")
    p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # explore
    p = sub.add_parser("explore", help="Explore budgeted context from a symbol or a question (keywords -> candidate roots)")
    p.add_argument("symbol", nargs="?",
                   help="Bare name, qualified name, or full symbol ID (omit with --question)")
    p.add_argument("--question",
                   help="Natural-language question; keywords propose candidate roots")
    p.add_argument("--direction", choices=["both", "callers", "callees"],
                   default="both", help="Traversal direction (default both)")
    p.add_argument("--depth", type=int, default=2,
                   help="Traversal depth 0-4 (default 2)")
    p.add_argument("--max-chars", type=int, default=12000,
                   help="Character budget for the serialized JSON envelope (2048-100000, default 12000)")
    p.add_argument("--max-symbols", type=int, default=50,
                   help="Max symbols per page (default 50); the char budget is primary")
    p.add_argument("--max-roots", type=int, default=3,
                   help="Max candidate roots for --question (default 3)")
    p.add_argument("--source", choices=["none", "root"], default="root",
                   help="Include root source windows (default root)")
    p.add_argument("--max-source-lines", type=int, default=40,
                   help="Max source lines per root window (default 40)")
    p.add_argument("--cursor", help="Continuation cursor from a previous explore page")
    p.add_argument("--db", help="Index DB path (default: DB bound to this project)")
    output = p.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    output.add_argument("--format", choices=["mermaid"],
                        help="Draw resolved edges on this page only, omitting unresolved references")

    p = sub.add_parser("doctor", help="Check index health without modifying the database")
    p.add_argument("--db", help="Index DB path (default: DB bound to this project)")
    p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # stats
    p = sub.add_parser("stats", help="Index statistics")
    p.add_argument("--db", help="Index DB path (default: DB bound to this project)")
    p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # diff
    p = sub.add_parser("diff", help="Compare two index DBs (call-graph changes)")
    p.add_argument("before", help="Before DB path")
    p.add_argument("after", help="After DB path")
    p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # watch
    p = sub.add_parser("watch", help="Reindex incrementally when files change (polling)")
    p.add_argument("project", help="Project directory to watch")
    p.add_argument("--db", help="DB path (default: ~/.codegraph/<project>-<root-hash>.db)")
    p.add_argument("--interval", type=float, default=2.0,
                   help="Poll interval in seconds (finite and greater than 0, default 2)")
    p.add_argument("--once", action="store_true", help="Check one cycle then exit")
    p.add_argument("--quiet", action="store_true",
                   help="Suppress status messages (startup, reindex and stop notices)")

    # export
    p = sub.add_parser("export", help="Export graph to JSON or GraphML")
    p.add_argument("--format", choices=["json", "graphml"], default="json",
                   help="Export format (default json)")
    p.add_argument("--db", help="Index DB path (default: DB bound to this project)")
    p.add_argument("--out", help="Write to file instead of stdout")

    args = parser.parse_args()
    if not args.command:
        parser.print_help(sys.stderr)
        sys.exit(2)

    if args.command == "doctor":
        report = diagnose_index(args.db)
        report["versions"] = _doctor_versions()
        if args.json:
            print(_dumps(report))
        else:
            for key, value in report.items():
                if key == "error" and value is None:
                    continue
                if key == "git_boundary":
                    value = _git_boundary_note(value)
                elif isinstance(value, dict):
                    value = ", ".join(f"{k}={v}" for k, v in value.items()) or "none"
                elif isinstance(value, list):
                    value = ", ".join(value) or "none"
                print(f"{key.replace('_', ' ').capitalize()}: "
                      f"{value if value is not None else 'unknown'}")
        if report["status"] != "ok":
            sys.exit(1)
        return

    # ── diff ──
    if args.command == "diff":
        try:
            print(diff_indexes(args.before, args.after, as_json=args.json))
        except (FileNotFoundError, NotADirectoryError, sqlite3.Error) as e:
            _fail(e)
        return

    # ── watch ──
    if args.command == "watch":
        try:
            watch_project(args.project, db_path=args.db,
                          interval=args.interval, once=args.once, quiet=args.quiet)
        except (OSError, sqlite3.Error, ValueError) as e:
            _fail(e)
        return

    # ── export ──
    if args.command == "export":
        try:
            data = export_graph(args.db, fmt=args.format)
        except (FileNotFoundError, NotADirectoryError, sqlite3.Error) as e:
            _fail(e)
        if args.out:
            try:
                with open(args.out, "w") as f:
                    f.write(data)
            except OSError as e:
                _fail(f"cannot write {args.out}: {e.strerror or e}",
                      "choose a writable --out path")
            print(f"Wrote {args.out}")
        else:
            print(data)
        return

    # ── index ──
    if args.command == "index":
        try:
            db_path = args.db or default_db_path(args.project)
            imap = load_import_map(getattr(args, "import_map", None), args.project)
            result = index_project(args.project, db_path, force=args.force, import_map=imap)
        except (FileNotFoundError, NotADirectoryError, ValueError) as e:
            _fail(e, "check the project path and --import-map JSON")
        except IndexLockTimeout as e:
            # Another index run on this DB outlasted the wait bound;
            # the DB was not touched.  Wait/retry, never delete the
            # lock file (the OS releases the lock when it exits).
            _fail(e, "wait for the other index to finish, then retry; "
                     "do not delete the .lock file")
        except OSError as e:
            # e.g. an incomplete force rebuild refusing to replace
            # the previous index (unreadable files), or a --db
            # destination that is not a litecodegraph database.
            _fail(e, "fix the unreadable file(s) or choose another "
                     "--db path, then re-run")
        except sqlite3.Error as e:
            _fail(f"database error: {e}", "try --force to rebuild the index")
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(
                f"Indexed {result['indexed']} files | "
                f"{result['symbols']} symbols | "
                f"{result['edges']} edges | "
                f"{result.get('unresolved', 0)} unresolved | "
                f"{result['elapsed_s']}s → {result['db']}"
            )
        if result.get("failed"):
            print("warning: could not read "
                  + ", ".join(result["failed"])
                  + " (previous index rows kept; "
                    "index is incomplete)",
                  file=sys.stderr)
            # Incomplete indexing is not success: scripts and CI
            # must be able to tell.  The result above is still
            # printed (JSON included) before exiting nonzero.
            sys.exit(1)
        return

    # ── query commands ──
    if args.command in ("callers", "blast", "search"):
        try:
            _validate_limit(args.limit)
        except ValueError as e:
            _fail(e)
    if args.command == "blast":
        try:
            _validate_blast_hops(args.hops)
        except ValueError as e:
            _fail(e)

    if args.command in ("callers", "blast", "search"):
        # Legacy lookup text is validated before the DB
        # lookup, like show/explore below: an empty/blank,
        # over-long or lone-surrogate (undecodable argv bytes
        # via surrogateescape) query/symbol/target is a clean
        # error on stderr with exit 1 — in text and --json
        # mode alike, never an envelope, a traceback from
        # SQLite/print(), or a missing-DB error masking it.
        field = {"callers": "symbol", "blast": "target",
                 "search": "query"}[args.command]
        value = getattr(args, field)
        problem = _check_text(field, value)
        if problem:
            _fail(problem)

    if args.command in ("show", "explore"):
        # Validate the lookup text before the DB lookup: a
        # lone surrogate (undecodable argv bytes arrive via
        # surrogateescape) is an INVALID_ARGUMENT envelope
        # with a nonzero exit, never a UnicodeEncodeError
        # traceback from SQLite or print().
        problems = []
        for field, value in (("symbol", args.symbol),
                             ("question",
                              getattr(args, "question", None))):
            if value is not None:
                problem = _check_text(field, value)
                if problem:
                    problems.append(problem)
        if problems:
            budget = args.max_chars \
                if 2048 <= args.max_chars <= 100000 else 12000
            env = _error_envelope(
                None, budget, "INVALID_ARGUMENT",
                " ".join(problems))
            print(_dumps(env) if args.json
                  else _render_error_text(env))
            sys.exit(1)
    try:
        db_path, expected_root = _find_db_bound(args.db)
    except FileNotFoundError as e:
        _fail(e, "run `codegraph index <dir>` first, or pass --db PATH")

    try:
        # Queries are read-only: no schema creation/migration,
        # and a non-index file errors instead of being mutated.
        conn = connect_readonly(db_path)
    except sqlite3.Error as e:
        _fail(f"cannot open index DB {db_path}: {e}",
              "run `codegraph index <dir>` to rebuild it")
    as_json = args.json

    try:
        if args.command == "callers":
            print(query_callers(conn, args.symbol, as_json,
                                limit=args.limit))
        elif args.command == "blast":
            print(query_blast(conn, args.target, hops=args.hops,
                              as_json=as_json, limit=args.limit))
        elif args.command == "search":
            print(query_search(conn, args.query, as_json,
                               limit=args.limit))
        elif args.command in ("show", "explore"):
            if args.command == "show":
                out = query_show(
                    conn, args.symbol, as_json,
                    expected_root=expected_root,
                    max_chars=args.max_chars, limit=args.limit,
                    max_source_lines=args.max_source_lines,
                    include_source=not args.no_source,
                    cursor=args.cursor)
            else:
                out = query_explore(
                    conn, args.symbol, args.question, as_json or args.format == "mermaid",
                    expected_root=expected_root,
                    direction=args.direction, depth=args.depth,
                    max_chars=args.max_chars,
                    max_symbols=args.max_symbols,
                    max_roots=args.max_roots, source=args.source,
                    max_source_lines=args.max_source_lines,
                    cursor=args.cursor)
                if args.format == "mermaid":
                    env = json.loads(out)
                    out = _render_mermaid(env) if env["ok"] else _render_error_text(env)
            print(out)
            # A structured error envelope (ambiguous, not
            # found, invalid argument, stale cursor, ...) is
            # printed in full, then the CLI exits nonzero so
            # scripts and agents can tell it from success.
            if as_json and not json.loads(out)["ok"]:
                sys.exit(1)
            if not as_json and out.startswith("Error ["):
                sys.exit(1)
        elif args.command == "stats":
            print(query_stats(conn, as_json))
    except sqlite3.Error as e:
        conn.close()
        _fail(f"database error: {e}",
              "the index may be corrupt; re-run `codegraph index <dir> --force`")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
