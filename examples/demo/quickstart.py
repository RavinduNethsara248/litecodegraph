"""Quickstart: index a directory and query it."""
import os
import tempfile
from litecodegraph.core import init_db, index_project, query_blast, query_callers

# Point this at any real project
PROJECT = os.path.expanduser("~/headroom")  # or any Python/JS project
DB = os.path.join(tempfile.gettempdir(), "quickstart.db")

conn = init_db(DB)
result = index_project(conn, PROJECT, force=True)
print(result)

print("\n--- Blast radius of 'compress' (2 hops) ---")
print(query_blast(conn, "compress", hops=2))

print("\n--- Callers of 'format_tokens' ---")
print(query_callers(conn, "format_tokens"))

conn.close()
os.unlink(DB)
