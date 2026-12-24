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
import sys

from litecodegraph.core import (
    default_db_path,
    connect,
    index_project,
    query_callers,
    query_blast,
    query_search,
    query_show,
    query_stats,
    _find_db,
)


def main():
    parser = argparse.ArgumentParser(
        prog="codegraph",
        description="Local code-graph indexer: tree-sitter + SQLite + FTS5. No cloud, no daemon.",
    )
    sub = parser.add_subparsers(dest="command")

    # index
    p = sub.add_parser("index", help="Index a project into SQLite")
    p.add_argument("project", help="Project directory")
    p.add_argument("--db", help="Output DB path (default: ~/.codegraph/<project>.db)")
    p.add_argument("--force", action="store_true", help="Clear tables before indexing")
    p.add_argument("--json", action="store_true")

    # callers
    p = sub.add_parser("callers", help="Who calls a symbol?")
    p.add_argument("symbol")
    p.add_argument("--db")
    p.add_argument("--json", action="store_true")

    # blast
    p = sub.add_parser("blast", help="N-hop blast radius")
    p.add_argument("target")
    p.add_argument("--hops", type=int, default=2, help="Max hops (default 2)")
    p.add_argument("--db")
    p.add_argument("--json", action="store_true")

    # search
    p = sub.add_parser("search", help="FTS5 symbol search")
    p.add_argument("query")
    p.add_argument("--db")
    p.add_argument("--json", action="store_true")

    # show
    p = sub.add_parser("show", help="Show symbol: source + callers + callees")
    p.add_argument("symbol")
    p.add_argument("--db")
    p.add_argument("--json", action="store_true")

    # stats
    p = sub.add_parser("stats", help="Index statistics")
    p.add_argument("--db")
    p.add_argument("--json", action="store_true")

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)

    # ── index ──
    if args.command == "index":
        db_path = args.db or default_db_path(args.project)
        result = index_project(args.project, db_path, force=args.force)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(
                f"Indexed {result['indexed']} files | "
                f"{result['symbols']} symbols | "
                f"{result['edges']} edges | "
                f"{result['elapsed_s']}s → {result['db']}"
            )
        return

    # ── query commands ──
    try:
        db_path = _find_db(args.db)
    except FileNotFoundError as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)

    conn = connect(db_path)
    as_json = args.json

    try:
        if args.command == "callers":
            print(query_callers(conn, args.symbol, as_json))
        elif args.command == "blast":
            print(query_blast(conn, args.target, hops=args.hops, as_json=as_json))
        elif args.command == "search":
            print(query_search(conn, args.query, as_json))
        elif args.command == "show":
            print(query_show(conn, args.symbol, as_json))
        elif args.command == "stats":
            print(query_stats(conn, as_json))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
