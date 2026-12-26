"""Quickstart: index a small project and query its code graph.

Self-contained — creates a tiny sample project in a temp directory,
indexes it, and runs blast, callers, search, show, and explore queries.
Run from a checkout:

    pip install .
    python examples/demo/quickstart.py
"""
import os
import tempfile

from litecodegraph.core import (
    connect,
    index_project,
    query_blast,
    query_callers,
    query_explore,
    query_search,
    query_show,
)

SAMPLE = {
    "utils.py": "def format_tokens(n):\n    return f'{n} tokens'\n",
    "main.py": (
        "from utils import format_tokens\n\n"
        "def report(n):\n    return format_tokens(n)\n\n"
        "def main():\n    print(report(42))\n"
    ),
}


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        project = os.path.join(tmp, "sample")
        os.makedirs(project)
        for name, code in SAMPLE.items():
            with open(os.path.join(project, name), "w") as f:
                f.write(code)

        db = os.path.join(tmp, "quickstart.db")
        result = index_project(project, db, force=True)
        print(f"Indexed {result['indexed']} files | {result['symbols']} symbols "
              f"| {result['edges']} edges")

        conn = connect(db)
        try:
            print("\n--- Blast radius of 'format_tokens' (2 hops) ---")
            print(query_blast(conn, "format_tokens", hops=2))
            print("\n--- Callers of 'format_tokens' ---")
            print(query_callers(conn, "format_tokens"))
            print("\n--- Search 'report' ---")
            print(query_search(conn, "report"))
            print()
            print(query_show(conn, "report", limit=2, include_source=False))
            print()
            print(query_explore(
                conn, "format_tokens", direction="callers", depth=2,
                max_symbols=2, source="none",
            ))
        finally:
            conn.close()


if __name__ == "__main__":
    main()
