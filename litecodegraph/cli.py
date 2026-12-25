"""CLI entry point for litecodegraph.

Usage:
    codegraph index <dir> [--db PATH] [--force] [--json]
    codegraph callers <symbol> [--db PATH] [--json]
    codegraph blast <target> [--hops N] [--db PATH] [--json]
    codegraph search <query> [--db PATH] [--json]
    codegraph show <symbol> [--db PATH] [--json]
    codegraph stats [--db PATH] [--json]
"""

import argparse
import json
import os
import sqlite3
import sys

from litecodegraph import __version__

from litecodegraph.core import (
    default_db_path,
    connect_readonly,
    index_project,
    query_callers,
    query_blast,
    query_search,
    query_show,
    query_stats,
    export_graph,
    watch_project,
    diff_indexes,
    load_import_map,
    _find_db_bound,
    _completeness_warning,
)


def _fail(message, hint=None):
    print(f"error: {message}", file=sys.stderr)
    if hint:
        print(f"hint: {hint}", file=sys.stderr)
    sys.exit(1)


def main():
    parser = argparse.ArgumentParser(
        prog="codegraph",
        description="Local code-graph indexer: tree-sitter + SQLite + FTS5. No cloud, no daemon.",
        epilog=(
            "examples:\n"
            "  codegraph index .\n"
            "  codegraph callers format_tokens\n"
            "  codegraph blast format_tokens --hops 2\n"
            "  codegraph search report --json"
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
    p.add_argument("--db", help="Index DB path (default: DB bound to this project)")
    p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # blast
    p = sub.add_parser("blast", help="N-hop blast radius (ambiguous names report candidates)")
    p.add_argument("target", help="Bare name, qualified name, full symbol ID, or file path")
    p.add_argument("--hops", type=int, default=2, help="Max hops (default 2)")
    p.add_argument("--db", help="Index DB path (default: DB bound to this project)")
    p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # search
    p = sub.add_parser("search", help="FTS5 symbol search")
    p.add_argument("query")
    p.add_argument("--db", help="Index DB path (default: DB bound to this project)")
    p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # show
    p = sub.add_parser("show", help="Show symbol: source + callers + callees (ambiguous names report candidates)")
    p.add_argument("symbol", help="Bare name, qualified name, or full symbol ID")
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
    p.add_argument("--interval", type=float, default=2.0, help="Poll interval seconds")
    p.add_argument("--once", action="store_true", help="Check one cycle then exit")
    p.add_argument("--quiet", action="store_true")

    # export
    p = sub.add_parser("export", help="Export graph to JSON or GraphML")
    p.add_argument("--format", choices=["json", "graphml"], default="json")
    p.add_argument("--db", help="Index DB path (default: DB bound to this project)")
    p.add_argument("--out", help="Write to file instead of stdout")

    args = parser.parse_args()
    if not args.command:
        parser.print_help(sys.stderr)
        sys.exit(2)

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
        except (FileNotFoundError, NotADirectoryError, OSError,
                sqlite3.Error) as e:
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
            print(query_callers(conn, args.symbol, as_json))
        elif args.command == "blast":
            print(query_blast(conn, args.target, hops=args.hops, as_json=as_json))
        elif args.command == "search":
            print(query_search(conn, args.query, as_json))
            if as_json:
                # search --json stdout is a bare list (kept for
                # compatibility), so completeness cannot ride in
                # the payload; warn on stderr instead of silently
                # answering from a partial graph.  Text search
                # already carries the warning inline.
                warning = _completeness_warning(conn)
                if warning:
                    print(warning, file=sys.stderr)
        elif args.command == "show":
            print(query_show(conn, args.symbol, as_json,
                             expected_root=expected_root))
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
