#!/usr/bin/env python3
"""
litecodegraph — Local SQLite code-graph indexer and query tool for AI agents.

For the command-line interface, run `codegraph --help` or
`python -m litecodegraph --help`. Use `codegraph <command> --help` for
options and see the CLI reference in README.md for examples.
"""
from __future__ import annotations

import ast
import errno
import os
import json
import math
import sqlite3
import stat
import hashlib
import time
import re
import posixpath
import tempfile
import subprocess
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

# OS advisory file locking for the index lockfile (see _index_lock).
# Exactly one of these exists per platform; both are stdlib.
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

# ── Tree-sitter ─────────────────────────────────────────────────────────────────
import tree_sitter
import tree_sitter_python
import tree_sitter_javascript
import tree_sitter_typescript
import tree_sitter_go
import tree_sitter_rust

# ── Language registry ───────────────────────────────────────────────────────────
JAVASCRIPT_EXTENSIONS = (".js", ".jsx", ".mjs", ".cjs")
TYPESCRIPT_EXTENSIONS = (".ts", ".tsx")
JS_EXTENSIONS = JAVASCRIPT_EXTENSIONS + TYPESCRIPT_EXTENSIONS
LANGUAGE_BY_EXTENSION = {
    ".py": "python",
    **dict.fromkeys(JAVASCRIPT_EXTENSIONS, "javascript"),
    **dict.fromkeys(TYPESCRIPT_EXTENSIONS, "typescript"),
    ".go": "go", ".rs": "rust",
}
SUPPORTED_EXTENSIONS = frozenset(LANGUAGE_BY_EXTENSION)

def _make_langs() -> dict[str, tree_sitter.Language]:
    langs: dict[str, tree_sitter.Language] = {
        ".py":  tree_sitter.Language(tree_sitter_python.language()),
        ".js":  tree_sitter.Language(tree_sitter_javascript.language()),
        ".go":  tree_sitter.Language(tree_sitter_go.language()),
        ".rs":  tree_sitter.Language(tree_sitter_rust.language()),
    }
    langs.update(dict.fromkeys(JAVASCRIPT_EXTENSIONS, langs[".js"]))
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

def _parse_js_ts(src: bytes, ext: str) -> Optional[Any]:
    """Parse JS/TS source, treating TS syntax in a `.js` or `.jsx` file
    as TypeScript.

    A `.js` file that parses cleanly with the JavaScript
    grammar keeps that parse exactly.  One that does not —
    `import type {calc}`, `import {type calc}`,
    `export type {calc} from ...`, type annotations, an
    `export interface` — is reparsed with the TSX and TS
    grammars (TSX first, so JSX in a `.js` file still works;
    TS second, for angle-bracket casts TSX rejects) and the
    candidate with strictly fewer parse errors wins, so
    type-only syntax in `.js` binds no value exactly as in
    `.ts`.  A file no grammar parses better than JavaScript
    (a genuine syntax error) keeps the JavaScript parse.
    ERROR shapes the export-table reader recovers (a binding
    named `type` in an export clause, the `export type *`
    modifier) do not count as errors: a `.js` file mixing
    `import type {calc}` with `export {type};` has one
    ERROR under each grammar, but only the TS parse means
    what the code says.
    """
    parser = get_parser(ext)
    if not parser:
        return None
    tree = parser.parse(src)
    if ext not in (".js", ".jsx") or not tree.root_node.has_error:
        return tree

    def recovered(node: Any, parent: Any, prev: Any) -> bool:
        if parent is None:
            return False
        kids = node.children
        if parent.type in ("export_statement",
                           "export_clause") and \
                [c.type for c in kids] == ["type"]:
            return True
        if parent.type == "export_clause" and \
                len(kids) == 1 and \
                kids[0].type in ("identifier", "as") and \
                prev is not None and \
                prev.type == "export_specifier" and \
                [c.type for c in prev.children] == \
                ["type", "identifier"] and \
                node_text(src, prev.children[1]) == "as":
            return True
        if parent.type == "export_specifier" and \
                parent.children and \
                parent.children[0].type == "type" and \
                len(kids) == 1 and \
                node_text(src, kids[0]) in (",", "as"):
            return True
        return False

    def error_score(root: Any) -> tuple:
        count = 0
        span = 0
        stack = [(root, None, None)]
        while stack:
            node, parent, prev = stack.pop()
            if node.type == "ERROR" and \
                    not recovered(node, parent, prev):
                count += 1
                span += node.end_byte - node.start_byte
            prev_child = None
            for child in node.children:
                stack.append((child, node, prev_child))
                prev_child = child
        return count, span

    best, best_score = tree, error_score(tree.root_node)
    for cand_ext in (".tsx", ".ts"):
        cand_parser = get_parser(cand_ext)
        if not cand_parser:
            continue
        cand = cand_parser.parse(src)
        score = (0, 0) if not cand.root_node.has_error \
            else error_score(cand.root_node)
        if score < best_score:
            best, best_score = cand, score
            if score == (0, 0):
                break
    return best

def detect_language(filename: str) -> Optional[str]:
    ext = Path(filename).suffix.lower()
    return LANGUAGE_BY_EXTENSION.get(ext)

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
    -- Candidate provenance for stored-edge promotion: 1 only
    -- when raw_target is a concrete candidate symbol ID the
    -- resolver/demotion emitted as such (see
    -- _split_candidate), never for a raw spelling that merely
    -- looks like a symbol ID (external import paths, type-only
    -- or unknown-receiver spellings).  Rows predating this
    -- column default to 0 and are never promoted; dependency
    -- invalidation re-resolves their owners instead.
    promotable INTEGER NOT NULL DEFAULT 0,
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
# trait-qualified Rust impl methods (file::<Type as Trait>::method);
# 4 = resolver semantics (JS default/extensionless/re-export
# resolution, Go sibling-package calls, Python module-level-only
# re-exports, anonymous JS default-export symbols) — stored edges
# from an older resolver cannot be trusted incrementally.
# A populated DB with an older marker is force-reindexed once on
# the next index/watch run so old and new IDs never mix
# incrementally.  Schema migration (connect()) preserves rows
# where valid, but merged trait methods / a lost `def file()`
# cannot be reconstructed from an old DB — only reindexing can.
# 5 = Rust trait method IDs retain trait type arguments.
ID_VERSION = "5"

# Resolver/extraction semantics version, persisted as
# meta.resolver_version.  Bump this whenever a change to
# extraction or resolution could make stored edges, unresolved
# rows, or dependency tokens stale in ways per-file invalidation
# cannot see (a new edge kind the old resolver never emitted, a
# changed candidate policy, new dependency discovery).  A
# populated DB whose marker is missing or different is
# force-reindexed once on the next index/watch run, through the
# same atomic rebuild path as an ID-version mismatch, and the
# new marker is persisted with that rebuild — so the rebuild
# happens exactly once, not on every run.  This is separate
# from ID_VERSION: semantics can change without the ID scheme
# changing (e.g. literal relative require() edges, #41, landed
# after ID_VERSION reached "4", so pre-#41 DBs would never have
# gained those edges incrementally).  1 = first persisted marker;
# every DB built before it exists is treated as older.
RESOLVER_VERSION = "6"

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
# "promotable": true is candidate provenance: the emitter asserts
# raw is a concrete candidate symbol ID (not a spelling), so a
# missing_module/missing_symbol row may later promote when that
# exact symbol appears.  Without it a row never promotes, even
# when its raw spelling coincides with an existing symbol ID
# (e.g. a Go external import path "utils.go" beside a local
# utils.go::Compute) — spelling coincidence is not evidence.
UNRESOLVED_PREFIX = "__unresolved__::"

# Reasons eligible for promotion, given candidate provenance.
# external / ambiguous_symbol / unknown_receiver /
# incomplete_index rows never promote: the resolver already
# decided the target is outside the project, not unique, not
# established, or not decidable from the available config.
_PROMOTABLE_REASONS = ("missing_module", "missing_symbol")
_CANDIDATE_EXTENSIONS = tuple(LANGUAGE_BY_EXTENSION)


def _is_candidate_id(raw: str) -> bool:
    """True when raw has concrete symbol-ID shape file::Qualified.

    Shape alone is not provenance (an external import path can
    have this shape); it is only a necessary condition checked
    alongside the promotable flag, so a flagged spelling such as
    a bare name can never promote either.
    """
    file, sep, qualified = raw.partition("::")
    return bool(sep and qualified
                and file.endswith(_CANDIDATE_EXTENSIONS)
                and not raw.startswith(UNRESOLVED_PREFIX))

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


def _unresolved_target(raw: str, reason: str,
                       promotable: bool = False) -> str:
    spec = {"raw": raw, "reason": reason}
    # Only an eligible reason with candidate-ID shape can carry
    # provenance; flagging anything else is a no-op here and in
    # _promotable_flag, so no emitter can widen promotion.
    if promotable and reason in _PROMOTABLE_REASONS and \
            _is_candidate_id(raw):
        spec["promotable"] = True
    return UNRESOLVED_PREFIX + json.dumps(
        spec, separators=(",", ":"))


def _parse_unresolved_target(to_id: str) -> Optional[tuple]:
    """(raw, reason, promotable) or None for a concrete ID."""
    if not to_id.startswith(UNRESOLVED_PREFIX):
        return None
    try:
        spec = json.loads(to_id[len(UNRESOLVED_PREFIX):])
    except ValueError:
        return (to_id, "missing_symbol", False)
    if isinstance(spec, dict) and isinstance(spec.get("raw"), str):
        return (spec["raw"],
                str(spec.get("reason") or "missing_symbol"),
                spec.get("promotable") is True)
    return (to_id, "missing_symbol", False)


def _promotable_flag(raw: str, reason: str,
                     candidate_provenance: bool) -> int:
    """Stored promotable value: provenance + eligible reason
    + candidate-ID shape, all three required."""
    return int(bool(candidate_provenance)
               and reason in _PROMOTABLE_REASONS
               and _is_candidate_id(raw))


def _merge_unresolved(rows: dict, row: tuple) -> None:
    """Insert an unresolved row keyed by its primary key,
    merging promotable by OR: if any provenance for the same
    stored row is a concrete candidate, that reference is
    legitimately promotable."""
    key = row[:5]
    existing = rows.get(key)
    if existing is None or (row[5] and not existing[5]):
        rows[key] = row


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
    exist, else ("unresolved",
    (from, raw, kind, reason, owner, promotable)).
    This is the single gate every stored edge passes through.

    A concrete candidate ID whose endpoint is missing carries
    candidate provenance by construction (the extractor/resolver
    emitted that exact ID, or it is a demoted stored edge), so
    its missing_module/missing_symbol row is promotable.  A
    placeholder row is promotable only when its emitter flagged
    candidate provenance; a raw spelling is not.
    """
    parsed = _parse_unresolved_target(to)
    if parsed is not None:
        raw, reason, promotable = parsed
        return ("unresolved",
                (frm, raw, kind, reason, owner,
                 _promotable_flag(raw, reason, promotable)))
    if frm in symbols_set and to in symbols_set:
        return ("edge", (frm, to, kind, owner))
    missing = to if frm in symbols_set else frm
    reason = _classify_missing(missing, files_set)
    return ("unresolved",
            (frm, to, kind, reason, owner,
             _promotable_flag(to, reason, True)))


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


# ── Index lockfile ──────────────────────────────────────────────────────────────
# Two index runs against the same DB (a manual `index` racing `watch`, two
# MCP servers, a force rebuild racing an incremental run) must never
# interleave: the incremental path purges/inserts in one long transaction
# while the force path atomically replaces the file, so a race can lose
# rows or resurrect a stale graph.  index_project() therefore holds an OS
# advisory lock on a sidecar file, `<canonical-db>.lock`, for the whole
# run.  The lock is the kernel's, not the file's existence: the sidecar
# is never unlinked (unlinking would let a waiter lock a fresh inode
# while the holder still holds the old one), a crashed holder's lock is
# released by the kernel with no stale-lock stealing, and leftover
# holder metadata in the file is ignored.  Read-only paths never take
# (or create) the lock.  Different DBs lock independently.

# How long an index run waits for another run on the same DB before
# giving up with IndexLockTimeout.  Module-level so tests (and embedders)
# can monkeypatch it; read at acquire time, never captured as a default.
_INDEX_LOCK_TIMEOUT_S = 30.0
_INDEX_LOCK_POLL_S = 0.05


class IndexLockTimeout(OSError):
    """Another index run holds this DB's lock past the wait bound.

    Carries `db_path` / `lock_path` (canonical), `waited_s`, and the
    holder's `holder_pid` when its metadata could be read (else None).
    An OSError, so existing OSError handlers keep working; the CLI
    catches it first to print a wait/retry hint.
    """

    def __init__(self, db_path: str, lock_path: str, waited_s: float,
                 holder_pid: Optional[int] = None):
        self.db_path = db_path
        self.lock_path = lock_path
        self.waited_s = waited_s
        self.holder_pid = holder_pid
        holder = (f" (holder pid {holder_pid})"
                  if holder_pid is not None else "")
        super().__init__(
            f"another index running for {db_path}{holder}: timed out "
            f"after waiting {waited_s:.1f}s for lock file {lock_path}; "
            "retry once it finishes (do not delete the lock file — "
            "the lock is held by the OS and released when the holder "
            "exits, even if it crashes)")


def _canonical_db_path(db_path: str) -> str:
    """Canonical path for locking/dispatch, so aliases share one lock.

    An existing DB resolves fully (a symlinked DB locks beside its
    target); a not-yet-created DB resolves its parent directory (a
    symlinked parent aliases to the same lock) and keeps its basename.
    """
    expanded = os.path.expanduser(db_path)
    if os.path.exists(expanded):
        return os.path.realpath(expanded)
    absolute = os.path.abspath(expanded)
    return os.path.join(os.path.realpath(os.path.dirname(absolute)),
                        os.path.basename(absolute))


def _try_lock_fd(fd: int) -> bool:
    """One non-blocking lock attempt: True acquired, False contended.

    POSIX locks the whole file with flock; Windows locks byte 0 only
    (holder metadata lives at offset >= 1, readable by waiters on both
    platforms).  Any error other than contention propagates — indexing
    fails closed rather than running unlocked.
    """
    try:
        if os.name == "nt" and msvcrt is not None:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        elif fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:  # pragma: no cover - no stdlib locker on this platform
            raise OSError("no OS file-locking primitive available")
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK,
                       getattr(errno, "EDEADLK", errno.EAGAIN)):
            return False
        raise
    return True


def _unlock_fd(fd: int) -> None:
    if os.name == "nt" and msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    elif fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _read_lock_holder_pid(fd: int) -> Optional[int]:
    """Best-effort holder pid from lockfile metadata (offset >= 1)."""
    try:
        os.lseek(fd, 1, os.SEEK_SET)
        data = os.read(fd, 4096)
    except OSError:
        return None
    for line in data.decode("utf-8", errors="replace").splitlines():
        if line.startswith("pid="):
            try:
                return int(line[4:].strip())
            except ValueError:
                return None
    return None


@contextmanager
def _index_lock(db_path: str):
    """Hold the exclusive index lock for canonical `db_path`.

    Polls non-blockingly for up to _INDEX_LOCK_TIMEOUT_S, then raises
    IndexLockTimeout.  A lock path that is a symlink, a directory, or
    otherwise unopenable fails closed with OSError before any indexing:
    following a planted symlink could truncate an unrelated file, and
    running unlocked would reintroduce the race this exists to stop.
    The sidecar file itself is never unlinked.
    """
    lock_path = db_path + ".lock"
    if os.path.islink(lock_path) or os.path.isdir(lock_path):
        raise OSError(
            f"Refusing to index: index lock path {lock_path} exists "
            "but is not a regular file. Move it aside and retry; "
            "nothing was indexed.")
    flags = os.O_RDWR | os.O_CREAT
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(lock_path, flags, 0o644)
    except OSError as e:
        raise OSError(
            f"cannot open index lock file {lock_path} ({e}); "
            "refusing to index without the lock") from e
    try:
        os.set_inheritable(fd, False)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(
                f"Refusing to index: index lock path {lock_path} is "
                "not a regular file. Move it aside and retry; "
                "nothing was indexed.")
        timeout = max(0.0, float(_INDEX_LOCK_TIMEOUT_S))
        started = time.monotonic()
        deadline = started + timeout
        while not _try_lock_fd(fd):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise IndexLockTimeout(
                    db_path, lock_path, time.monotonic() - started,
                    _read_lock_holder_pid(fd))
            time.sleep(min(_INDEX_LOCK_POLL_S, remaining))
        try:
            # Byte 0 is the Windows lock byte; holder metadata starts
            # at offset 1 so waiters can read the pid on both platforms.
            # Truncating first drops any stale metadata from a previous
            # (possibly crashed) holder.
            os.ftruncate(fd, 1)
            metadata = (
                f"pid={os.getpid()}\n"
                f"started={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
                f"db={db_path}\n").encode("utf-8")
            os.lseek(fd, 0, os.SEEK_SET)
            payload = memoryview(b"\0" + metadata)
            while payload:
                payload = payload[os.write(fd, payload):]
        except BaseException:
            try:
                _unlock_fd(fd)
            except OSError:
                pass  # close() in the outer finally releases it
            raise
        try:
            yield
        finally:
            # Clear holder metadata before unlocking so a waiter that
            # times out never reports this (finished) run as holder.
            try:
                os.ftruncate(fd, 1)
            except OSError:
                pass
            try:
                _unlock_fd(fd)
            except OSError:
                pass  # close() below releases the lock regardless
    finally:
        os.close(fd)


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
        ["from_id", "raw_target", "kind", "reason", "owner_file",
         "promotable"])
        if all(r[:5])]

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
    for frm, raw, kind, reason, owner, promotable in old_unresolved:
        if owner in files_set:
            raw = remap(raw)
            _merge_unresolved(new_unresolved, (
                remap(frm), raw, kind, reason, owner,
                _promotable_flag(raw, reason, bool(promotable))))
    dropped = 0
    for frm, to, kind in edge_rows:
        frm, to = remap(frm), remap(to)
        owner = frm.partition("::")[0]
        if owner not in files_set:
            dropped += 1
            continue
        outcome, row = _split_candidate(
            frm, to, kind, owner, symbols_set, files_set)
        if outcome == "edge":
            new_edges[row] = row
        else:
            _merge_unresolved(new_unresolved, row)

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
    promotable INTEGER NOT NULL DEFAULT 0,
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
            "INSERT INTO unresolved_edges_new VALUES (?,?,?,?,?,?)",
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
    conn = sqlite3.connect(db_path, timeout=5)
    try:
        # Wait out a concurrent reader/writer briefly instead of
        # failing instantly with "database is locked"; the index
        # lockfile serializes index runs, this covers the rest.
        # Journal mode stays the default (no WAL sidecars).
        conn.execute("PRAGMA busy_timeout = 5000")
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        if tables & {"files", "symbols", "edges"} and \
                not _is_current_schema(conn, tables):
            _migrate_legacy_schema(conn, tables)
        conn.executescript(SCHEMA)
        # A current-schema DB predating candidate provenance has
        # no promotable column (CREATE TABLE IF NOT EXISTS does
        # not add one); existing rows default to 0, never
        # promoted, until their owners are re-resolved.
        unresolved_cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(unresolved_edges)")}
        if unresolved_cols and "promotable" not in unresolved_cols:
            conn.execute(
                "ALTER TABLE unresolved_edges ADD COLUMN "
                "promotable INTEGER NOT NULL DEFAULT 0")
            conn.commit()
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
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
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
    """True when `candidate` (symlinks resolved) stays in the root.

    RecursionError is a RuntimeError subclass but is not a
    root-escape verdict: swallowing it here once turned a deep
    JS re-export chain's stack exhaustion into "outside root",
    which the export-table fallback then turned into a
    fabricated edge to an intermediate file's local symbol.
    It must propagate to the caller's recursion handling.
    """
    try:
        candidate.resolve().relative_to(root_resolved)
    except RecursionError:
        raise
    except (ValueError, RuntimeError):
        return False
    return True



def _git_visible_paths(project_dir: str) -> Optional[set[str]]:
    """Git-tracked and non-ignored files, or None when Git cannot answer.

    Tracked files remain visible even if a later .gitignore rule matches
    them, matching Git's own semantics.  A non-repository, missing Git
    executable, timeout, or other Git failure falls back to the normal
    filesystem walk instead of making indexing unavailable.
    """
    # Git environment overrides can redirect this command to a different
    # repository (for example, when called from a Git hook or wrapper).
    # Always discover visibility from the project being indexed.
    git_env = os.environ.copy()
    for key in (
            "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_PREFIX"):
        git_env.pop(key, None)
    try:
        result = subprocess.run(
            ["git", "-C", project_dir,
             "-c", "core.fsmonitor=false",
             "-c", "core.untrackedCache=false",
             "ls-files", "--cached", "--others",
             "--exclude-standard", "-z"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=False, timeout=10, env=git_env)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return {
        os.fsdecode(path).replace(os.sep, "/")
        for path in result.stdout.split(b"\0") if path
    }


def _git_visible_directories(paths: set[str]) -> set[str]:
    """Directory prefixes containing at least one Git-visible file."""
    directories = set()
    for path in paths:
        parent = posixpath.dirname(path)
        while parent:
            directories.add(parent)
            parent = posixpath.dirname(parent)
    return directories


def _is_python_venv_dir(path: str) -> bool:
    """Detect a virtual environment by its marker, not its directory name."""
    return os.path.isfile(os.path.join(path, "pyvenv.cfg"))


def _git_boundary_value(raw) -> str:
    """Stored git-boundary mode; anything unrecognised is unknown.

    DB-controlled values are never echoed verbatim: a legacy DB
    without the key, or a crafted/corrupt value, reports
    "unknown" — never assumed to be either mode.
    """
    return raw if raw in ("git", "fallback") else "unknown"


def _git_boundary_note(boundary: str) -> str:
    """One-line explanation of a git-boundary mode for stats/doctor.

    "fallback" deliberately does not claim a cause: it covers a
    non-repository, a missing Git executable, a timeout, and any
    other Git failure alike.
    """
    return {
        "git": "git (tracked + non-ignored untracked files only)",
        "fallback": "fallback (filesystem walk; git-ignored/generated "
                    "files may be included)",
        # Neutral: "unknown" also covers a missing/broken DB and
        # an invalid stored value, not only a pre-feature DB.
        "unknown": "unknown (not recorded; re-run "
                   "`codegraph index` to record it)",
    }[_git_boundary_value(boundary)]


def _index_completeness(conn: sqlite3.Connection, *, strict: bool = False) -> tuple:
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
        if strict:
            raise
        return None, []
    # Doctor cannot certify an index using the legacy empty-list fallback.
    raw = meta.get("index_failed")
    if strict and (meta.get("index_complete") not in ("0", "1")
                   or not isinstance(raw, str)):
        return None, None
    if "index_complete" not in meta:
        return None, []
    try:
        parsed = json.loads(raw or "")
    except (ValueError, RecursionError):
        parsed = None
    complete = meta["index_complete"] == "1"
    if strict:
        if not isinstance(parsed, list) or not all(isinstance(p, str) for p in parsed):
            return None, None
        if complete and parsed:
            return None, parsed
    return complete, [str(p) for p in parsed] if isinstance(parsed, list) else []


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
    # A truthy non-object (a list/string/number config, or an
    # import_map of the wrong shape) is a config error, never
    # an AttributeError traceback from .items().  Falsy values
    # ([], null, {"import_map": null}, ...) keep the historical
    # "no remapping" meaning.  The content is never echoed.
    if data and not isinstance(data, dict):
        raise ValueError(
            "invalid import map: expected object, got "
            + type(data).__name__)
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


def _module_binding_state(tree: Any, rel_path: str, *,
                          package_bindings: bool = False) -> dict:
    """Possible final module-level bindings per name.

    Returns {name: {value, ...}} where a value is
    (source_file, original_name) for `from mod import name`,
    (source_file, None) for a bound module/submodule, None for
    a local binding (def/class/assignment/...), and False for
    "possibly not bound at all" (a conditional import with no
    earlier binding).  An unconditional binding resets the set
    to itself (last binding wins); a conditional binding
    (inside if/try/for/while/with/match, a short-circuit
    branch, ...) only adds a possibility, so try/except or
    if/else imports of differing targets — and a lone
    `if False:` import — stay multi-valued and therefore
    ambiguous, never last-branch-wins.  Function/class/lambda
    bodies do not bind module names; their headers
    (decorators/defaults/bases) evaluate at module level.
    """
    state: dict[str, set] = {}

    def bind(name: str, value: Any, conditional: bool) -> None:
        if not conditional:
            state[name] = {value}
        elif name in state:
            state[name].add(value)
        else:
            # A conditional local binding still names this
            # file's symbol (or nothing); a conditional import
            # may also leave the name unbound.
            state[name] = {value} if value is None \
                else {False, value}

    def targets(node: Any) -> list:
        if isinstance(node, ast.Name):
            return [node.id]
        if isinstance(node, (ast.Tuple, ast.List)):
            return [nm for elt in node.elts
                    for nm in targets(elt)]
        if isinstance(node, ast.Starred):
            return targets(node.value)
        return []

    def visit(node: Any, conditional: bool) -> None:
        if isinstance(node, ast.Module):
            for stmt in node.body:
                visit(stmt, conditional)
        elif isinstance(node, (ast.FunctionDef,
                               ast.AsyncFunctionDef,
                               ast.ClassDef)):
            for part in node.decorator_list:
                visit(part, conditional)
            if isinstance(node, ast.ClassDef):
                for part in node.bases:
                    visit(part, conditional)
                for kw in node.keywords:
                    visit(kw.value, conditional)
            else:
                for part in node.args.defaults:
                    visit(part, conditional)
                for part in node.args.kw_defaults:
                    if part is not None:
                        visit(part, conditional)
                # Annotations evaluate at module level too.
                for arg in (node.args.posonlyargs
                            + node.args.args
                            + node.args.kwonlyargs
                            + [node.args.vararg, node.args.kwarg]):
                    if arg is not None and \
                            arg.annotation is not None:
                        visit(arg.annotation, conditional)
                if node.returns is not None:
                    visit(node.returns, conditional)
            bind(node.name, None, conditional)
        elif isinstance(node, ast.Lambda):
            for part in node.args.defaults:
                visit(part, conditional)
            for part in node.args.kw_defaults:
                if part is not None:
                    visit(part, conditional)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                target = _resolve_relative_module(
                    rel_path, node.level, node.module)
            elif node.module:
                target = dotted_to_file(node.module)
            else:
                return
            for alias in node.names:
                if package_bindings:
                    if alias.name == "*":
                        # Any child name could be supplied by this import.
                        bind("*", None, conditional)
                        continue
                    if (target == rel_path and
                            (alias.asname or alias.name) == alias.name):
                        # From . import x reads the package's own x. It
                        # neither competes with x.py nor clears a prior x.
                        continue
                if alias.name != "*":
                    bind(alias.asname or alias.name,
                         (target, alias.name), conditional)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    bind(alias.asname,
                         (dotted_to_file(alias.name), None),
                         conditional)
                else:
                    first = alias.name.split(".")[0]
                    bind(first, (dotted_to_file(first), None),
                         conditional)
        elif isinstance(node, (ast.Assign, ast.AugAssign,
                               ast.AnnAssign)):
            if isinstance(node, ast.AnnAssign) and \
                    node.value is None:
                return  # annotation alone does not bind
            if node.value is not None:
                visit(node.value, conditional)
            if isinstance(node, ast.AnnAssign):
                visit(node.annotation, conditional)
            tgts = node.targets if isinstance(
                node, ast.Assign) else [node.target]
            for tgt in tgts:
                visit(tgt, conditional)
            for tgt in tgts:
                for nm in targets(tgt):
                    bind(nm, None, conditional)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            visit(node.iter, conditional)
            for nm in targets(node.target):
                bind(nm, None, True)
            for stmt in node.body + node.orelse:
                visit(stmt, True)
        elif isinstance(node, ast.While):
            visit(node.test, conditional)
            for stmt in node.body + node.orelse:
                visit(stmt, True)
        elif isinstance(node, ast.If):
            visit(node.test, conditional)
            for stmt in node.body + node.orelse:
                visit(stmt, True)
        elif isinstance(node, (ast.Try, ast.TryStar)) \
                if hasattr(ast, "TryStar") else \
                isinstance(node, ast.Try):
            for stmt in node.body + node.orelse + node.finalbody:
                visit(stmt, True)
            for handler in node.handlers:
                visit(handler, True)
        elif isinstance(node, ast.ExceptHandler):
            if node.type is not None:
                visit(node.type, True)
            if node.name:
                bind(node.name, None, True)
            for stmt in node.body:
                visit(stmt, True)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                visit(item.context_expr, conditional)
                if item.optional_vars is not None:
                    for nm in targets(item.optional_vars):
                        bind(nm, None, True)
            for stmt in node.body:
                visit(stmt, True)
        elif isinstance(node, ast.Match):
            visit(node.subject, conditional)
            for case in node.cases:
                visit(case, True)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)):
            if node.name:
                bind(node.name, None, True)
            for child in ast.iter_child_nodes(node):
                visit(child, True)
        elif isinstance(node, ast.MatchMapping):
            if node.rest:
                bind(node.rest, None, True)
            for child in ast.iter_child_nodes(node):
                visit(child, True)
        elif isinstance(node, ast.NamedExpr):
            visit(node.value, conditional)
            bind(node.target.id, None, conditional)
        elif isinstance(node, ast.Delete):
            for tgt in node.targets:
                for nm in targets(tgt):
                    bind(nm, None, conditional)
        elif isinstance(node, ast.IfExp):
            visit(node.test, conditional)
            visit(node.body, True)
            visit(node.orelse, True)
        elif isinstance(node, ast.BoolOp):
            visit(node.values[0], conditional)
            for part in node.values[1:]:
                visit(part, True)
        elif isinstance(node, (ast.ListComp, ast.SetComp,
                               ast.DictComp, ast.GeneratorExp)):
            # Only the outermost iterable evaluates
            # unconditionally; the rest may run zero times.
            visit(node.generators[0].iter, conditional)
            for gen in node.generators:
                for part in gen.ifs:
                    visit(part, True)
            for gen in node.generators[1:]:
                visit(gen.iter, True)
            if isinstance(node, ast.DictComp):
                visit(node.key, True)
                visit(node.value, True)
            else:
                visit(node.elt, True)
        elif type(node).__name__ == "TypeAlias":
            visit(node.value, conditional)
            bind(node.name.id, None, conditional)
        else:
            for child in ast.iter_child_nodes(node):
                visit(child, conditional)

    visit(tree, False)
    return state


def _reexports_from_state(state: dict,
                          wildcard: bool = False) -> dict:
    """Re-export table from a _module_binding_state().

    A name with several possible final bindings maps to the
    (None, None) ambiguous sentinel: resolution records it
    ambiguous_symbol rather than redirecting to any branch.
    A sole local/module binding maps to no entry (for
    wildcard exports a bound submodule keeps its
    (file, None) entry so `sub.func()` can follow it).
    """
    out: dict[str, tuple] = {}
    for name, values in state.items():
        if len(values) > 1:
            out[name] = (None, None)
        else:
            value = next(iter(values))
            if isinstance(value, tuple) and (
                    wildcard or value[1] is not None):
                out[name] = value
    return out


def _python_bindings(tree: Any, rel_path: str) -> dict:
    package = posixpath.basename(rel_path) == "__init__.py"
    state = _module_binding_state(tree, rel_path, package_bindings=package)
    exports = _reexports_from_state(state)
    if package:
        # Keep local package bindings too. Even an assignment without
        # a symbol row can compete with a same-named submodule.
        for name in state:
            exports.setdefault(name, (rel_path, name))
    return exports


def _python_reexports(code: str, rel_path: str) -> dict:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return {}
    return _python_bindings(tree, rel_path)


def extract_python(code: str, rel_path: str,
                   indexed_files: Optional[set] = None) -> tuple[list[Symbol], list[Edge]]:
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
                # Regex-scraping the argument list invented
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
                # Only a from-import can implicitly load a child module.
                # Plain 'import pkg' does not imply 'import pkg.helpers'.
                if indexed_files and target_file not in indexed_files:
                    init = target_file[:-3] + "/__init__.py"
                    if init in indexed_files:
                        target_file = init
                # Only a module-level import is a re-export: an
                # import inside a function/class/lambda binds a
                # local name, not a module attribute another
                # file can import (G10).  The re-export table
                # itself is derived from the module binding
                # state at the end of extraction (conditional
                # imports are ambiguous, never last-branch).
                module_level = not container and not in_lambda
                wildcard_imports_list = \
                    _WILDCARD_IMPORTS.setdefault(rel_path, []) \
                    if module_level else []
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
        container, no edge is stored (returns None) rather than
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
                        # missing_symbol, not an invented
                        # edge and not silently dropped.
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
                    # unresolved: no edge stored.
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

    _REEXPORTS[rel_path] = _python_reexports(code, rel_path)
    symbols.append((f"{rel_path}::{MODULE_SENTINEL}", MODULE_SENTINEL, "file", rel_path, 1, code.count("\n") + 1))
    return symbols, edges


# The export resolver can follow this marker through export * without
# treating it as a dotted member name or changing ES import resolution.
_JS_REQUIRE_OVERRIDE = "\x00require-override"
_JS_REQUIRE_DIRECT = "\x00require-direct"


def _js_specifier_base(import_src: str,
                       rel_path: str) -> Optional[tuple]:
    """(base, explicit_extension) for a JS/TS module specifier.

    Relative specifiers (./ ../ . ..) resolve against the
    importing file; bare specifiers are external (None)
    unless the import map remaps their prefix.  A specifier
    escaping the project root keeps its leading ../ segments
    in the base, so no indexed candidate matches and it is
    missing_module — never clamped to a same-named root file.
    An explicit indexed JS/TS extension names exactly one
    file; anything else is an extensionless base whose
    eligible candidates are enumerated by
    _js_candidate_files() against the indexed file set.  One
    shared model for imports, re-exports, and dependency
    tracking — never a guess from the importer's extension.
    """
    rel_posix = rel_path.replace("\\", "/")
    file_dir = rel_posix.rsplit("/", 1)[0] \
        if "/" in rel_posix else ""
    target: Optional[str] = None
    if import_src in (".", "..") or import_src.startswith(
            ("./", "../")):
        parts = ((file_dir + "/" + import_src)
                 if file_dir else import_src).split("/")
        resolved: list = []
        escaped = 0
        for p in parts:
            if p == "..":
                if resolved:
                    resolved.pop()
                else:
                    escaped += 1
            elif p not in (".", ""):
                resolved.append(p)
        target = "../" * escaped + "/".join(resolved)
    else:
        for prefix, mapped in sorted(
                _IMPORT_MAP.items(), key=lambda kv: -len(kv[0])):
            if import_src == prefix:
                target = mapped.rstrip("/")
                break
            if import_src.startswith(prefix + "/"):
                target = (mapped.rstrip("/") + "/"
                          + import_src[len(prefix) + 1:])
                break
    if target is None:
        return None
    return target, target.endswith(JS_EXTENSIONS)


def _js_candidate_files(base: str, explicit: bool) -> list:
    """Files an import specifier could mean, in policy order.

    Explicit: exactly that file.  Extensionless: base plus each
    indexed extension, then base/index plus each extension.
    Resolution requires exactly one eligible (indexed)
    candidate; several is ambiguous_symbol, none is
    missing_module.  No bundler/Node/TypeScript precedence is
    emulated beyond that.
    """
    if explicit:
        return [base]
    return ([base + e for e in JS_EXTENSIONS]
            + [base + "/index" + e for e in JS_EXTENSIONS])


def _js_require_bindings(src: bytes, decl: Any):
    """Yield (local, specifier, export); None denotes the namespace itself."""
    value = decl.child_by_field_name("value")
    name = decl.child_by_field_name("name")
    if name is None or value is None:
        return
    export = None
    if value.type == "member_expression":
        prop = value.child_by_field_name("property")
        if prop is None or prop.type != "property_identifier":
            return
        export = node_text(src, prop)
        value = value.child_by_field_name("object")
    if value is None or value.type != "call_expression":
        return
    fn = value.child_by_field_name("function")
    args = value.child_by_field_name("arguments")
    if fn is None or fn.type != "identifier" or node_text(src, fn) != "require" \
            or args is None or args.type != "arguments":
        return
    args = [n for n in args.named_children if n.type != "comment"]
    if len(args) != 1 or args[0].type != "string" or any(
            c.type != "string_fragment" for c in args[0].named_children):
        return
    specifier = node_text(src, args[0])[1:-1]
    if name.type == "identifier":
        yield node_text(src, name), specifier, export
    elif name.type == "object_pattern" and export is None:
        for prop in name.named_children:
            if prop.type == "shorthand_property_identifier_pattern":
                key = node_text(src, prop)
                yield key, specifier, key
            elif prop.type == "pair_pattern":
                key = prop.child_by_field_name("key")
                alias = prop.child_by_field_name("value")
                if key is not None and key.type == "property_identifier" \
                        and alias is not None and alias.type == "identifier":
                    yield node_text(src, alias), specifier, node_text(src, key)


def extract_js_ts(code: str, rel_path: str, lang: str) -> tuple[list[Symbol], list[Edge]]:
    # Grammar by file extension: .tsx needs the TSX grammar or JSX
    # silently eats symbols; lang alone cannot distinguish .ts/.tsx.
    ext = Path(rel_path).suffix.lower()
    if ext not in JS_EXTENSIONS:
        ext = ".ts" if lang == "typescript" else ".js"
    src = code.encode("utf-8")
    tree = _parse_js_ts(src, ext)
    if tree is None:
        return [], []
    symbols: list[Symbol] = []
    edges: list[Edge] = []
    local_names: set[str] = set()
    # local name -> (specifier base, original exported name,
    # explicit extension?).  The original differs for
    # `import {original as alias}` (calls through the alias must
    # target the original symbol, not a phantom `file::alias`)
    # and is "default" for a default import (the exported
    # symbol's own name lives in the target file, never guessed
    # from the local alias).  An extensionless specifier keeps
    # its base (`./widget` -> `widget`, explicit=False): which
    # eligible file it means is decided at index time against
    # the whole project, not guessed from the importer's
    # extension here.
    imported_names: dict[str, tuple[str, str, bool]] = {}
    # Names imported from bare/external specifiers: unresolved, and
    # not turned into invented `package.js::Name` edges.
    external_names: set[str] = set()
    # Namespace imports from relative/import-mapped specifiers:
    # local name -> (specifier base, explicit extension?), so
    # `import * as utils from "./utils.js"; utils.compute()`
    # resolves into that file and the namespace name shadows any
    # same-named local container.
    namespace_imports: dict[str, tuple[str, bool]] = {}
    # Names bound only in type space (`import type {calc}`,
    # `import {type calc}`, `import type calc`,
    # `import type * as ns`): no runtime value exists, so a
    # call through one is unresolved missing_symbol with the
    # call-site spelling as raw target — never an edge to the
    # symbol the type denotes, and never promoted if a
    # same-named value symbol appears (only removing the
    # `type` modifier, which re-extracts this file, can make
    # it a value import).  A mixed import
    # (`import {type X, calc}`) puts only X here; calc is a
    # value import and resolves normally.
    type_only_names: set[str] = set()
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
                    key = pair.child_by_field_name("key")
                    if key is not None:
                        pairs[node_text(src, key).strip(
                            "\"'")] = pair.child_by_field_name(
                                "value")
            for pat in name_node.children:
                if pat.type == "pair_pattern":
                    key = pat.child_by_field_name("key")
                    if key is not None:
                        for nm in pattern_names(
                                pat.child_by_field_name(
                                    "value")):
                            out[nm] = pairs.get(node_text(
                                src, key).strip("\"'"))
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
            if name_node and parent_class_info is not None \
                    and callable_field:
                name = node_text(src, name_node)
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
            elif name_node and node.type == "method_definition":
                # Object-literal method: no class generation.
                name = node_text(src, name_node)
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
                    "identifier", "member_expression"):
                qualified = node_text(src, left) \
                    if left.type == "member_expression" else \
                    ".".join(container + (node_text(src, left),))
                if right is not None and right.type == "class" \
                        and node.type == "assignment_expression":
                    pass  # registered via the class hint below
                elif right is not None and right.type in (
                        "arrow_function", "function_expression",
                        "generator_function") \
                        and node.type == "assignment_expression":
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
                        "identifier", "member_expression") \
                        and node.type == "assignment_expression":
                    gens = top_generations.get(
                        node_text(src, right))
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
                # Bare specifiers are external unless the
                # import map remaps them — no phantom
                # `react.js::React` edge is invented.
                spec = _js_specifier_base(import_src, rel_path)
                target_file = spec[0] if spec else None
                explicit = spec[1] if spec else False
                # `import type ...` binds every name in the
                # statement in type space only.  The modifier
                # is a direct `type` child of the statement;
                # a default import actually named `type`
                # (`import type from ...`) has it inside the
                # import clause instead and stays a value.
                stmt_type_only = any(
                    c.type == "type" for c in node.children)

                def record(local: str, original: str,
                           type_only: bool = False) -> None:
                    local_names.add(local)
                    if type_only:
                        # A value binding of the same name
                        # (duplicate import, invalid TS) is
                        # not demoted by a type-only one.
                        if local not in imported_names and \
                                local not in external_names and \
                                local not in namespace_imports:
                            type_only_names.add(local)
                    elif target_file is None:
                        type_only_names.discard(local)
                        external_names.add(local)
                    else:
                        type_only_names.discard(local)
                        imported_names[local] = (
                            target_file, original, explicit)

                def find_names(n: Any) -> None:
                    if n.type == "named_imports":
                        for sub in n.children:
                            if sub.type == "import_specifier":
                                idents = [node_text(src, c)
                                          for c in sub.children
                                          if c.type in (
                                              "identifier",
                                              "default")]
                                if idents:
                                    # {original}, {original as
                                    # alias}, or {default as alias};
                                    # a leading `type` token is
                                    # the type-only modifier
                                    # ({type calc}), while a
                                    # binding named `type`
                                    # ({type}, {type as alias})
                                    # parses as an identifier.
                                    record(
                                        idents[-1], idents[0],
                                        stmt_type_only or any(
                                            c.type == "type"
                                            for c in sub.children))
                    elif n.type == "namespace_import":
                        for sub in n.children:
                            if sub.type == "identifier":
                                name = node_text(src, sub)
                                local_names.add(name)
                                if stmt_type_only:
                                    if name not in \
                                            namespace_imports and \
                                            name not in \
                                            imported_names and \
                                            name not in \
                                            external_names:
                                        type_only_names.add(name)
                                elif target_file is None:
                                    # import * as React from
                                    # 'react': external namespace.
                                    type_only_names.discard(name)
                                    external_names.add(name)
                                else:
                                    type_only_names.discard(name)
                                    namespace_imports[name] = (
                                        target_file, explicit)
                    elif n.type == "import_clause":
                        for sub in n.children:
                            find_names(sub)
                        for sub in n.children:
                            if sub.type == "identifier":
                                # Default import: record the
                                # exported name as "default";
                                # the target file's export
                                # table decides which symbol
                                # that is, never the alias.
                                name = node_text(src, sub)
                                record(name, "default",
                                       stmt_type_only)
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
            elif node.type == "assignment_expression" \
                    and is_top_decl:
                left = node.child_by_field_name("left")
                right = node.child_by_field_name("right")
                if right is not None \
                        and child.id == right.id \
                        and right.type == "class" \
                        and left is not None and left.type in (
                            "identifier", "member_expression"):
                    child_hint = node_text(src, left) \
                        if left.type == "member_expression" \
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
                    and child.type in (
                        "class", "function_declaration",
                        "generator_function_declaration",
                        "arrow_function", "function_expression",
                        "generator_function") \
                    and any(c.type == "default"
                            for c in node.children) \
                    and child.child_by_field_name("name") is None:
                # Anonymous default export: addressable as
                # `file::default` (`default` cannot be a real
                # declaration name), so a default import under
                # any alias resolves to this symbol and its
                # outgoing calls are owned by it.
                child_hint = ".".join(container + ("default",))
                child_cont = container + ("default",)
                child_hint_top = True
                child_hint_effective = node.end_byte
                local_names.add("default")
                defined.setdefault("default", []).append(
                    child_hint)
                symbols.append((
                    f"{rel_path}::{child_hint}", "default",
                    "class" if child.type == "class"
                    else "function", rel_path,
                    node.start_point[0] + 1,
                    node.end_point[0] + 1))
                if child.type != "class":
                    register_generation(
                        child_hint, None, node.end_byte)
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

    def import_candidate(local: str, base: str, explicit: bool, name: str,
                         member: Optional[str] = None,
                         required: Optional[str] = None,
                         raw: Optional[str] = None) -> str:
        # Cross-file import reference: which file an
        # extensionless specifier means, which symbol a
        # default/re-exported name denotes, and the
        # static/instance kind of a member all live outside
        # this file, so emit a placeholder for
        # resolve_js_import_edges() (then the member-kind
        # pass) instead of a guessed candidate ID that
        # existence validation would promote to an edge even
        # when wrong (`import transform from "./math.js"`
        # targeting a phantom `math.js::transform`, or
        # `Widget.send()` naming an instance method).
        spec = {"base": base, "explicit": explicit, "name": name,
                "member": member, "kind": required, "raw": raw}
        if local in require_names:
            if (local in namespace_imports and required == "instance"
                    and not member):
                return _unresolved_target(raw, "unknown_receiver")
            spec["require"] = True
            if (mixed_module or unsafe_require_files.intersection(
                    _js_candidate_files(base, explicit))):
                spec["commonjs_unsafe"] = True
        return "__js_import__::" + json.dumps(spec, separators=(",", ":"))

    def resolve_bare(callee: str, container: tuple = (),
                     required: Optional[str] = None) -> Optional[str]:
        """Bare callee -> qualified ID, or None when ambiguous.

        Imported names keep file::name; a locally defined name resolves
        when unique in the file or present in the caller's container.
        Ambiguous same-named methods with an unknown receiver get no
        invented edge.
        """
        if callee in imported_names:
            base, original, explicit = imported_names[callee]
            return import_candidate(callee, base, explicit, original,
                                    required=required, raw=callee)
        if callee in require_names and callee in namespace_imports:
            base, explicit = namespace_imports[callee]
            return import_candidate(callee, base, explicit,
                                    _JS_REQUIRE_DIRECT,
                                    required=required, raw=callee)
        if callee in type_only_names:
            # Type-space binding only: no value to call.
            return _unresolved_target(callee, "missing_symbol")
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
        if candidates:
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

    def scan_module_bindings(node: Any) -> None:
        if node.type in ("function_declaration",
                         "generator_function_declaration",
                         "function_expression",
                         "generator_function", "arrow_function",
                         "method_definition", "class_declaration",
                         "abstract_class_declaration", "class",
                         "internal_module", "module"):
            return
        if node.type == "variable_declaration":
            for d in node.children:
                if d.type != "variable_declarator":
                    continue
                for nm in pattern_names(
                        d.child_by_field_name("name")):
                    module_var_names.add(nm)
                    if d.child_by_field_name("value") \
                            is not None and (
                                nm not in first_assignment
                                or d.end_byte
                                < first_assignment[nm]):
                        first_assignment[nm] = d.end_byte
        elif node.type == "assignment_expression":
            for nm in pattern_names(
                    node.child_by_field_name("left")):
                if nm not in first_assignment or \
                        node.end_byte < first_assignment[nm]:
                    first_assignment[nm] = node.end_byte
        for child in node.children:
            scan_module_bindings(child)

    scan_module_bindings(tree.root_node)
    for nm in module_var_names | pending_assignment:
        if nm in first_assignment:
            note_bound(nm, first_assignment[nm])
        elif nm not in module_not_yet_bound:
            module_not_yet_bound[nm] = never_bound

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
                           ancestor_ids: set, ignored_decls: Optional[dict] = None) -> set:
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
                        names = set(pattern_names(d.child_by_field_name("name")))
                        if ignored_decls:
                            names.difference_update(ignored_decls.get(d.id, ()))
                        record(names, shadowed)
            for child in node.children:
                scan(child, inner_shadow)

        scan(tree.root_node, set())
        return found

    # Unlike ES imports, require is an ordinary (shadowable) name and its
    # result can be reassigned. Only register stable module-scope bindings.
    require_decls: dict[int, set] = {}
    require_names: set[str] = set()
    unsafe_require_files: set[str] = set()
    mixed_module = any(stmt.type in ("import_statement", "export_statement",
                                    "import_alias")
                       for stmt in tree.root_node.named_children)
    bindings = []
    for stmt in tree.root_node.named_children:
        alias = stmt.child_by_field_name("declaration") or stmt
        if alias.type == "import_statement" and not any(
                c.type == "type" for c in alias.children):
            alias = next((c for c in alias.named_children
                          if c.type == "import_require_clause"), alias)
        if alias.type in ("import_alias", "import_require_clause"):
            name = next((c for c in alias.named_children if c.type == "identifier"), None)
            if name is not None and node_text(src, name) == "require":
                bindings.clear()
                break
        if stmt.type in ("lexical_declaration", "variable_declaration"):
            for decl in stmt.named_children:
                if decl.type == "variable_declarator":
                    bindings.extend((decl.id, *binding)
                                    for binding in _js_require_bindings(src, decl))
    if bindings and not any("require" in names for names in (
            module_not_yet_bound, module_hoisted_functions, imported_names,
            namespace_imports, external_names)):
        names = Counter(name for _, name, _, _ in bindings)
        for decl, name, _, _ in bindings:
            require_decls.setdefault(decl, set()).add(name)
        rebound = late_rebound_names(0, set(names) | {"require"}, set(),
                                     require_decls)
        if "require" not in rebound:
            for decl, name, specifier, export in bindings:
                if (name in rebound or names[name] != 1 or specifier in (".", "..")
                        or (specifier.startswith(("./", "../"))
                            and specifier.endswith(("/", "/.", "/..")))):
                    continue
                require_names.add(name)
                local_names.add(name)
                if not specifier.startswith(("./", "../")):
                    external_names.add(name)
                else:
                    base, explicit = _js_specifier_base(specifier, rel_path)
                    if export is None:
                        namespace_imports[name] = (base, explicit)
                    else:
                        imported_names[name] = (base, export, explicit)

    # CommonJS returns mutable objects, unlike ES namespaces. If a
    # caller writes to or lets a namespace escape, the exported property
    # may no longer be the original one, also for other require bindings
    # of the same file. Mark the affected candidates without changing ES
    # import resolution.
    if bindings:
        namespaces = {}
        all_require_files: set[str] = set()
        for decl, name, specifier, export in bindings:
            if not specifier.startswith(("./", "../")):
                continue
            spec = _js_specifier_base(specifier, rel_path)
            if spec is not None:
                candidates = set(_js_candidate_files(*spec))
                all_require_files.update(candidates)
                if export is None:
                    namespaces.setdefault(name, set()).update(candidates)

        def as_callee(node: Any, parent: Any) -> bool:
            if parent is None:
                return False
            if parent.type in ("class_heritage", "extends_clause"):
                return True  # `extends ns.Base` only reads it, like `new`
            field = ("function" if parent.type == "call_expression"
                     else "constructor" if parent.type == "new_expression"
                     else None)
            child = parent.child_by_field_name(field) if field else None
            return child is not None and child.id == node.id

        todo = [tree.root_node]
        while todo:
            node = todo.pop()
            todo.extend(node.named_children)
            if _js_excludes_commonjs(node):
                unsafe_require_files.update(all_require_files)
            if node.type not in ("identifier", "shorthand_property_identifier",
                                 "shorthand_property_identifier_pattern"):
                continue
            name = node_text(src, node)
            if "\\" in name or name == "eval":
                unsafe_require_files.update(all_require_files)
            parent = node.parent
            if name in namespaces:
                if (parent is not None and parent.id in require_decls
                        and name in require_decls[parent.id]
                        and parent.child_by_field_name("name") == node):
                    continue
                if as_callee(node, parent):
                    continue
                if (parent is not None and parent.type == "member_expression"
                        and parent.child_by_field_name("object") == node
                        and as_callee(parent, parent.parent)):
                    continue
                unsafe_require_files.update(namespaces[name])
            if name != "require":
                continue
            if not as_callee(node, parent) or parent.type != "call_expression":
                unsafe_require_files.update(all_require_files)
                continue
            args = parent.child_by_field_name("arguments")
            args = ([n for n in args.named_children if n.type != "comment"]
                    if args is not None else [])
            if (len(args) != 1 or args[0].type != "string"
                    or any(n.type != "string_fragment" for n in args[0].named_children)):
                unsafe_require_files.update(all_require_files)
                continue
            specifier = node_text(src, args[0])[1:-1]
            if not specifier.startswith(("./", "../")):
                continue
            owner = parent.parent
            if owner is not None and owner.type == "member_expression":
                owner = owner.parent
            if owner is not None and owner.id in require_decls:
                continue
            spec = _js_specifier_base(specifier, rel_path)
            if spec is not None:
                unsafe_require_files.update(_js_candidate_files(*spec))

    def _prop_name(node: Any) -> Optional[str]:
        prop = node.child_by_field_name("property") \
            if node.type == "member_expression" else \
            node.child_by_field_name("index")
        if prop is None:
            return None
        return node_text(src, prop).strip("\"'")

    def immediately_invoked(node: Any,
                            ancestors: tuple,
                            stage: Optional[str] = None,
                            getter: bool = False,
                            setter: bool = False) -> Optional[int]:
        """Invocation byte pos if a function/arrow/generator
        expression is invoked during evaluation of the
        enclosing immediate context, else None.

        Listed forms only: direct calls, `.call`/`.apply`,
        `.bind(...)()`, `Reflect.apply` and any other call
        argument (an unknown callee may invoke a callback
        synchronously), array/object extraction then call,
        comma/conditional/logical result then call, tagged
        templates, decorators, return/yield/throw of the
        function to an immediate caller, and a generator
        whose iterator is `.next()`/`.return()`/`.throw()`n
        all count.  Plain stored forms (variable/field/export
        assignment whose result is discarded) and discarded
        forms (condition, comparison, `typeof`) do not count
        here; container storage, copies, parameter defaults,
        and JSX attribute handlers are separate listed
        triggers in scan_call_sites(), not this inline check.
        Forms outside both lists are not modelled (see
        record_escape).
        """
        if stage is None:
            stage = "gen" if node.type == \
                "generator_function" else "fn"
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
            if pt == "assignment_expression":
                right = parent.child_by_field_name("right")
                left = parent.child_by_field_name("left")
                if setter and stage == "fn" \
                        and left is not None \
                        and cur.id == left.id:
                    return parent.start_byte
                if right is None or cur.id != right.id:
                    return None
                cur = parent
                continue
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
                    stage = "fn"
                elif stage.startswith("container_"):
                    stage = stage[len("container_"):]
                    if stage == "fn" and getter:
                        return parent.start_byte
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
                if call is not None and call.type in (
                        "call_expression", "new_expression"):
                    func = call.child_by_field_name(
                        "function" if call.type ==
                        "call_expression" else "constructor")
                    args = [c for c in parent.children
                            if c.type not in ("(", ")", ",")]
                    if stage == "gen" and args and \
                            cur.id == args[0].id and \
                            func is not None and \
                            func.type == "member_expression" \
                            and node_text(
                                src, func.child_by_field_name(
                                    "object")) == "Reflect" \
                            and _prop_name(func) in (
                                "apply", "construct"):
                        # Reflect.apply(gen, ...) only
                        # creates the iterator.
                        stage = "iterator"
                        cur = call
                        i -= 1
                        continue
                    return call.start_byte
                return cur.start_byte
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
                      "update_expression", "await_expression",
                      "template_string", "template_substitution",
                      "computed_property_name", "extends_clause",
                      "class_declaration",
                      "abstract_class_declaration", "class",
                      "if_statement", "while_statement",
                      "do_statement", "for_statement",
                      "for_in_statement", "switch_statement",
                      "switch_case", "switch_default",
                      "augmented_assignment_expression",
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
                               for c in node.children))
            if container.type in ("function_declaration",
                                  "arrow_function",
                                  "function_expression",
                                  "method_definition"):
                return None
        return None

    # Immediate invocation of stored callables: a function/
    # arrow/method/static-field/array/object member that is
    # called through one of the listed call forms from an
    # immediate context, or from another callable that is
    # itself marked immediately invoked, executes then —
    # its body is not deferred past a module-level TDZ/var
    # assignment.  Call/escape sites are collected with
    # their enclosing callable as context and propagated by
    # earliest invocation time.  On top of actual calls,
    # the listed escape triggers in scan_call_sites() treat
    # a callable stored in a container, copied, or escaping
    # to unknown code in an immediate context as invoked at
    # the escape point.  This is a listed-trigger rule, not
    # a complete model: forms outside the list are not
    # modelled and may still resolve through a later
    # binding (see record_escape).
    bound_callables: dict[str, list[tuple]] = {}
    bound_iterators: dict[str, list[tuple]] = {}
    bound_instances: dict[str, list[tuple]] = {}
    class_bases: dict[str, str] = {}
    alias_bindings: list[tuple] = []

    def bind_callable(path: str, effective: int, node: Any,
                      kind: str = "function") -> None:
        if path:
            bound_callables.setdefault(path, []).append(
                (effective, node, kind))

    def expr_path(node: Any) -> Optional[str]:
        if node is None:
            return None
        if node.type == "identifier":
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

    def register_value(path: str, effective: int,
                       value: Any) -> None:
        if value is None or not path:
            return
        if value.type in ("arrow_function",
                          "function_expression",
                          "generator_function"):
            bind_callable(path, effective, value)
        elif value.type == "class":
            for node, kind in class_callable_nodes(value):
                bind_callable(path, effective, node, kind)
        elif value.type in ("identifier", "member_expression",
                            "subscript_expression",
                            "parenthesized_expression",
                            "sequence_expression",
                            "ternary_expression",
                            "binary_expression",
                            "call_expression",
                            "new_expression"):
            alias_bindings.append((path, effective, value))
        elif value.type == "object":
            for pair in value.children:
                if pair.type == "pair":
                    key = pair.child_by_field_name("key")
                    val = pair.child_by_field_name("value")
                    if key is not None:
                        register_value(
                            f"{path}."
                            f"{node_text(src, key).strip(chr(34)+chr(39))}",
                            effective, val)
                elif pair.type == "method_definition":
                    name_node = pair.child_by_field_name("name")
                    if name_node is not None:
                        kind = "getter" if any(
                            c.type == "get"
                            for c in pair.children) else \
                            "setter" if any(
                                c.type == "set"
                                for c in pair.children) \
                            else "function"
                        bind_callable(
                            f"{path}.{node_text(src, name_node)}",
                            effective, pair, kind)
        elif value.type == "array":
            elems = [c for c in value.children
                     if c.type not in ("[", "]", ",")]
            for idx, elem in enumerate(elems):
                register_value(f"{path}.{idx}", effective, elem)

    def collect_bindings(node: Any,
                         container: tuple = (),
                         class_start: Optional[int] = None) -> None:
        child_container = container
        child_class_start = class_start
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
                qualified = ".".join(container) or None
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
                                      "identifier")), None)
            if name_node is not None:
                name = node_text(src, name_node)
                if node.type == "method_definition":
                    kind = "getter" if any(
                        c.type == "get"
                        for c in node.children) else \
                        "setter" if any(
                            c.type == "set"
                            for c in node.children) \
                        else "function"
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
                    val = node.child_by_field_name("value")
                    if val is not None and val.type in (
                            "arrow_function",
                            "function_expression",
                            "generator_function"):
                        bind_callable(
                            ".".join(container + (name,)),
                            node.end_byte, val)
                child_container = container + (name,)
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if name_node is not None \
                    and name_node.type == "identifier":
                name = node_text(src, name_node)
                register_value(name, node.end_byte, val_node)
                if val_node is not None and val_node.type in (
                        "arrow_function", "function_expression",
                        "generator_function", "class", "object",
                        "array"):
                    child_container = container + (name,)
            elif name_node is not None and val_node is not None:
                # Destructured callable: const [f] = [arrow],
                # const {f: g} = {f: arrow}.
                if name_node.type == "array_pattern" \
                        and val_node.type == "array":
                    pats = [c for c in name_node.children
                            if c.type not in ("[", "]", ",")]
                    elems = [c for c in val_node.children
                             if c.type not in ("[", "]", ",")]
                    for pat, elem in zip(pats, elems):
                        for nm in pattern_names(pat):
                            register_value(nm, node.end_byte,
                                           elem)
                elif name_node.type == "object_pattern" \
                        and val_node.type == "object":
                    pairs = {}
                    for pair in val_node.children:
                        if pair.type == "pair":
                            key = pair.child_by_field_name(
                                "key")
                            if key is not None:
                                pairs[node_text(
                                    src, key).strip("\"'")] = \
                                    pair.child_by_field_name(
                                        "value")
                    for pat in name_node.children:
                        if pat.type == "pair_pattern":
                            key = pat.child_by_field_name("key")
                            if key is not None:
                                for nm in pattern_names(
                                        pat.child_by_field_name(
                                            "value")):
                                    register_value(
                                        nm, node.end_byte,
                                        pairs.get(node_text(
                                            src, key).strip(
                                                "\"'")))
                        elif pat.type == \
                                "shorthand_property_identifier_pattern":
                            nm = node_text(src, pat)
                            register_value(nm, node.end_byte,
                                           pairs.get(nm))
        elif node.type == "assignment_expression":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            path = expr_path(left)
            if path is not None:
                register_value(path, node.end_byte, right)
                child_container = tuple(path.split("."))
            elif left is not None and right is not None:
                for nm in pattern_names(left):
                    register_value(nm, node.end_byte, right)
        for child in node.children:
            collect_bindings(child, child_container,
                             child_class_start)

    collect_bindings(tree.root_node)

    def resolve_callable(expr: Any,
                         call_pos: Optional[int]) -> list:
        """Callable nodes an expression may denote."""
        if expr is None:
            return []
        if expr.type in ("arrow_function",
                         "function_expression",
                         "generator_function"):
            return [(expr, "function")]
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
                expr.child_by_field_name("right"), call_pos)
        if expr.type == "call_expression":
            func = expr.child_by_field_name("function")
            if func is not None and func.type in (
                    "member_expression",
                    "subscript_expression") \
                    and _prop_name(func) == "bind":
                return resolve_callable(
                    func.child_by_field_name("object"),
                    call_pos)
            return []
        if expr.type in ("member_expression",
                         "subscript_expression"):
            obj = expr.child_by_field_name("object")
            if obj is not None and \
                    obj.type == "new_expression":
                ctor_path = expr_path(
                    obj.child_by_field_name("constructor"))
                prop = _prop_name(expr)
                if ctor_path is not None and prop is not None:
                    entries = bound_callables.get(
                        f"{ctor_path}.{prop}", [])
                    return [(node, kind)
                            for eff, node, kind in entries
                            if call_pos is None
                            or eff <= call_pos]
                return []
        path = expr_path(expr)
        if path is None:
            return []
        entries = bound_callables.get(path, [])
        usable = [(node, kind) for eff, node, kind in entries
                  if call_pos is None or eff <= call_pos]
        if usable:
            return usable
        # Instance member: a = new A(); a.f()
        obj_path, sep, prop = path.rpartition(".")
        if sep:
            for eff, class_path in bound_instances.get(
                    obj_path, []):
                if call_pos is None or eff <= call_pos:
                    usable.extend(
                        (node, kind) for e2, node, kind in
                        bound_callables.get(
                            f"{class_path}.{prop}", [])
                        if call_pos is None
                        or e2 <= call_pos)
        return usable

    # Aliases and iterator bindings, resolved after all
    # direct bindings are known.  Subpath copies
    # (`const B = A` copying every A.* entry to B.*) are
    # budgeted: a branching container chain
    # (o1 = {a: o0, b: o0}, o2 = {a: o1, b: o1}, ...)
    # would otherwise materialise exponentially many
    # paths.  Past the budget, alias subpaths are simply
    # not tracked — a stored-then-called use through such
    # an alias stays unresolved (precision loss), and the
    # listed escape triggers below do not depend on these
    # copies.
    alias_copy_budget = [4096]
    for path, effective, value in alias_bindings:
        for node, kind in resolve_callable(value, effective):
            bind_callable(path, effective, node, kind)
        if value.type == "new_expression":
            ctor_path = expr_path(
                value.child_by_field_name("constructor"))
            if ctor_path is not None:
                bound_instances.setdefault(path, []).append(
                    (effective, ctor_path))
        source_path = expr_path(value)
        if source_path is not None:
            # Class/object alias: const B = A; B.f() denotes
            # A.f.  Instance alias likewise.
            if alias_copy_budget[0] > 0:
                for other, entries in list(
                        bound_callables.items()):
                    if other.startswith(source_path + "."):
                        for eff, node, kind in entries:
                            if eff <= effective and \
                                    alias_copy_budget[0] > 0:
                                alias_copy_budget[0] -= 1
                                bind_callable(
                                    path
                                    + other[len(source_path):],
                                    effective, node, kind)
            for eff, class_path in bound_instances.get(
                    source_path, []):
                if eff <= effective:
                    bound_instances.setdefault(
                        path, []).append(
                            (effective, class_path))
        # Iterator alias: const it = gen() / Reflect.apply(gen)
        gen_nodes = []
        if value.type == "call_expression":
            func = value.child_by_field_name("function")
            args_node = value.child_by_field_name("arguments")
            args = [c for c in args_node.children
                    if c.type not in ("(", ")", ",")] \
                if args_node is not None else []
            if func is not None and func.type in (
                    "member_expression",
                    "subscript_expression") \
                    and _prop_name(func) in (
                        "apply", "construct") \
                    and node_text(
                        src, func.child_by_field_name(
                            "object")) == "Reflect" and args:
                gen_nodes = resolve_callable(args[0], effective)
            elif func is not None:
                gen_nodes = resolve_callable(func, effective)
        for node, _kind in gen_nodes:
            if node.type in ("generator_function",
                             "generator_function_declaration"):
                bound_iterators.setdefault(path, []).append(
                    (effective, node))

    # Prefix index over bound_callables for the escape
    # rule: escaping a container/class/instance path
    # escapes every callable bound under it.
    callable_subpaths: dict[str, list] = {}
    for _path, _entries in bound_callables.items():
        _parts = _path.split(".")
        for _i in range(1, len(_parts)):
            callable_subpaths.setdefault(
                ".".join(_parts[:_i]), []).extend(_entries)

    # Call/escape sites, deduplicated by (context, target)
    # keeping the earliest position: the same callable
    # escaping through many container paths is one site,
    # so branching containers stay linear in distinct
    # callables, not in paths.
    call_site_best: dict[tuple, int] = {}

    def scan_call_sites(node: Any, ancestors: tuple = (),
                        context_id: Optional[int] = None,
                        exec_pos: Optional[int] = None,
                        container: tuple = ()) -> None:
        def record(entries: list, pos: int,
                   mode: str = "call",
                   ctx: Any = None) -> None:
            for target, _kind in entries:
                if mode == "call" and target.type in (
                        "generator_function",
                        "generator_function_declaration"):
                    # Calling a generator only creates the
                    # iterator; the body runs on .next().
                    continue
                key = (context_id if ctx is None else ctx,
                       exec_pos, target.id)
                if key not in call_site_best or \
                        pos < call_site_best[key]:
                    call_site_best[key] = pos

        def record_escape(expr: Any, pos: int,
                          ctx: Any = None) -> None:
            # Listed-trigger conservative rule: a callable
            # that is stored in a container, copied to
            # another binding/member, or escapes to unknown
            # code — call/new argument (incl. spread and
            # tagged-template substitution),
            # return/yield/throw, decorator, destructuring
            # source, for-of source, JSX attribute handler,
            # destructuring/parameter default,
            # augmented-assignment right-hand side — in an
            # immediate context is treated as invoked at
            # the escape point, so a not-yet-initialised
            # module binding referenced inside it reads
            # unresolved.  This is not a complete model of
            # JS evaluation.  Out of scope — a reference
            # reached only that way may still resolve
            # through the later binding: circular-import
            # invocation during module evaluation, dynamic
            # code (eval/Function/proxies), await copy/call
            # forms and thenables, implicitly invoked
            # coercion protocols (toString/valueOf/
            # Symbol.hasInstance/Symbol.dispose), dynamic
            # member dispatch (A[k]()), setters reached
            # through compound/update assignment or
            # for-loop targets, wrapped-instance provenance
            # (ternary-/parenthesized-new), JSX
            # children/render props/component references,
            # and TS angle-bracket type assertions.  The
            # cost the other way is precision: a
            # container-stored/copied/escaped callable only
            # ever called after the binding initializes
            # also reads unresolved, as do an arithmetic
            # augmented assignment's right-hand side,
            # destructuring/parameter defaults, every
            # member of an escaping class/instance, and
            # async-after-await/Promise.then/setTimeout
            # bodies (not modelled as deferred).  A plain
            # named binding (`const g = () => ...`,
            # function/class/method/field definitions)
            # is not by itself a trigger and stays deferred
            # unless actually called from an immediate
            # context.  Escapes inside a deferred callable
            # are recorded against that callable as context
            # and only take effect if it is itself invoked
            # immediately (propagation below).
            if expr is None:
                return
            t = expr.type
            if t in ("parenthesized_expression",
                     "as_expression", "satisfies_expression",
                     "non_null_expression",
                     "instantiation_expression"):
                inner = [c for c in expr.children
                         if c.type not in ("(", ")", "as",
                                           "satisfies", "!")]
                if inner:
                    record_escape(inner[0], pos, ctx)
                return
            if t in ("arrow_function", "function_expression",
                     "generator_function"):
                record([(expr, "function")], pos,
                       mode="unknown", ctx=ctx)
                return
            if t == "class":
                # An escaping class expression: unknown
                # code may construct it or call/read/write
                # any member, so every member body counts
                # as invoked at the escape point.
                body = next((c for c in expr.children
                             if c.type == "class_body"), None)
                if body is not None:
                    for member in body.children:
                        if member.type in (
                                "method_definition",
                                "field_definition",
                                "public_field_definition"):
                            record([(member, "function")],
                                   pos, mode="unknown", ctx=ctx)
                return
            if t in ("array", "object"):
                for child in expr.children:
                    if child.type == "pair":
                        record_escape(
                            child.child_by_field_name(
                                "value"), pos, ctx)
                    elif child.type == "method_definition":
                        # Object method/getter/setter stored
                        # in the container.
                        record([(child, "function")], pos,
                               mode="unknown", ctx=ctx)
                    elif child.type not in (
                            "[", "]", "{", "}", ","):
                        record_escape(child, pos, ctx)
                return
            if t == "pair":
                record_escape(
                    expr.child_by_field_name("value"), pos, ctx)
                return
            if t == "spread_element":
                record_escape(
                    next((c for c in expr.children
                          if c.type != "..."), None),
                    pos, ctx)
                return
            if t == "sequence_expression":
                operands = [c for c in expr.children
                            if c.type != ","]
                if operands:
                    record_escape(operands[-1], pos, ctx)
                return
            if t == "ternary_expression":
                for field in ("consequence", "alternative"):
                    record_escape(
                        expr.child_by_field_name(field), pos, ctx)
                return
            if t == "binary_expression" and any(
                    c.type in ("&&", "||", "??")
                    for c in expr.children):
                for child in expr.children:
                    if child.type not in ("&&", "||", "??"):
                        record_escape(child, pos, ctx)
                return
            if t == "assignment_expression":
                record_escape(
                    expr.child_by_field_name("right"), pos, ctx)
                return
            if t == "template_string":
                for child in expr.children:
                    if child.type == "template_substitution":
                        for sub in child.children:
                            if sub.type not in ("${", "}"):
                                record_escape(sub, pos, ctx)
                return
            if t in ("call_expression", "new_expression"):
                # The result escapes (or is consumed):
                # a generator call's iterator may be
                # advanced by the consumer, so the
                # generator body counts as invoked here,
                # unlike a plain stored iterator.
                func = expr.child_by_field_name(
                    "function" if t == "call_expression"
                    else "constructor")
                if func is not None:
                    record(resolve_callable(func, pos), pos,
                           mode="unknown", ctx=ctx)
                    record_escape_path(func, pos, ctx)
                return
            record_escape_path(expr, pos, ctx)

        def record_escape_path(expr: Any, pos: int,
                               ctx: Any = None) -> None:
            # A stored callable/container/class/instance
            # referenced by path escapes with everything
            # bound under it (members, getters, setters,
            # iterator), plus a stored iterator itself.
            record(resolve_callable(expr, pos), pos,
                   mode="unknown", ctx=ctx)
            path = expr_path(expr)
            if path is None:
                return
            record([(node, kind) for eff, node, kind in
                    callable_subpaths.get(path, [])
                    if eff <= pos], pos, mode="unknown", ctx=ctx)
            record([(node, "function") for eff, node in
                    bound_iterators.get(path, [])
                    if eff <= pos], pos, mode="unknown", ctx=ctx)
            for eff, class_path in bound_instances.get(
                    path, []):
                if eff <= pos:
                    record(
                        [(node, kind)
                         for e2, node, kind in
                         callable_subpaths.get(
                             class_path, [])
                         if e2 <= pos],
                        pos, mode="unknown", ctx=ctx)
                    record(
                        [(node, kind)
                         for e2, node, kind in
                         bound_callables.get(
                             class_path, [])
                         if e2 <= pos],
                        pos, mode="unknown", ctx=ctx)

        # A callable passed to an unknown callee, or
        # returned/yielded/thrown to an immediate caller,
        # escapes: see record_escape.
        record_expr_callables = record_escape

        def is_simple_binding(value: Any) -> bool:
            # `const g = () => ...` / `g = class {...}`:
            # a plain named binding, deferred until called.
            while value is not None and value.type in (
                    "parenthesized_expression",
                    "as_expression", "satisfies_expression",
                    "non_null_expression",
                    "instantiation_expression"):
                inner = [c for c in value.children
                         if c.type not in ("(", ")", "as",
                                           "satisfies", "!")]
                value = inner[0] if inner else None
            return value is not None and value.type in (
                "arrow_function", "function_expression",
                "generator_function", "class")

        def record_copy(value: Any, pos: int,
                        ctx: Any = None) -> None:
            # Copying a stored callable/container to a new
            # binding (`const h = g`, `const h = o.f`,
            # conditional/logical/comma selection, a
            # `.bind()` result) is an escape; binding a
            # fresh inline callable/class, a fresh
            # instance/iterator, or a plain value is not.
            if value is None or is_simple_binding(value):
                return
            if value.type in (
                    "identifier", "member_expression",
                    "subscript_expression",
                    "ternary_expression", "binary_expression",
                    "sequence_expression",
                    "parenthesized_expression",
                    "as_expression", "satisfies_expression",
                    "non_null_expression",
                    "instantiation_expression"):
                record_escape(value, pos, ctx)
            elif value.type == "call_expression":
                func = value.child_by_field_name("function")
                if func is not None and func.type in (
                        "member_expression",
                        "subscript_expression") \
                        and _prop_name(func) == "bind":
                    record_escape(
                        func.child_by_field_name("object"),
                        pos, ctx)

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
                        "object", "array"):
                child_container = container + (
                    node_text(src, name_node),)
        if node.type in ("call_expression", "new_expression"):
            func = node.child_by_field_name(
                "function" if node.type == "call_expression"
                else "constructor")
            args_node = node.child_by_field_name("arguments")
            args = [c for c in args_node.children
                    if c.type not in ("(", ")", ",")] \
                if args_node is not None else []
            handled = False
            if func is not None and func.type in (
                    "member_expression",
                    "subscript_expression"):
                prop = _prop_name(func)
                obj = func.child_by_field_name("object")
                if prop in ("call", "apply"):
                    record(resolve_callable(
                        obj, node.start_byte),
                        node.start_byte)
                    handled = True
                elif prop in ("next", "return", "throw"):
                    # Generator iterator advancement.
                    targets = []
                    path = expr_path(obj)
                    if path is not None:
                        targets = [
                            (n, "function")
                            for eff, n in bound_iterators.get(
                                path, [])
                            if eff <= node.start_byte]
                    if obj is not None and obj.type == \
                            "call_expression":
                        inner_func = obj.child_by_field_name(
                            "function")
                        targets.extend(resolve_callable(
                            inner_func, node.start_byte))
                    elif obj is not None:
                        targets.extend(resolve_callable(
                            obj, node.start_byte))
                    record(targets, node.start_byte,
                           mode="next")
                    handled = True
                elif node_text(src, obj) == "Reflect" \
                        and prop in ("apply", "construct") \
                        and args:
                    record(resolve_callable(
                        args[0], node.start_byte),
                        node.start_byte)
                    handled = True
            if not handled and func is not None:
                obj_text = node_text(
                    src, func.child_by_field_name("object")) \
                    if func.type in ("member_expression",
                                     "subscript_expression") \
                    else None
                if obj_text in ("this", "super") and container:
                    base_path = ".".join(container) \
                        if obj_text == "this" else \
                        class_bases.get(".".join(container))
                    if base_path:
                        record([(n, k) for eff, n, k in
                                bound_callables.get(
                                    base_path + "."
                                    + (_prop_name(func) or ""),
                                    [])
                                if eff <= node.start_byte],
                               node.start_byte)
                else:
                    record(resolve_callable(
                        func, node.start_byte),
                        node.start_byte)
            for arg in args:
                record_expr_callables(arg, node.start_byte)
            for child in node.children:
                if child.type == "template_string":
                    # Tagged template: substitutions escape
                    # to the tag function.
                    record_escape(child, node.start_byte)
        elif node.type == "decorator":
            for child in node.children:
                if child.type != "@":
                    record_escape(child, node.start_byte)
        elif node.type in ("return_statement",
                           "yield_expression",
                           "throw_statement"):
            for child in node.children:
                if child.type not in ("return", "yield",
                                      "throw", ";", "*"):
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
        elif node.type == "assignment_expression":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            record([(n, k) for n, k in resolve_callable(
                        left, node.start_byte)
                    if k == "setter"],
                   node.start_byte, mode="unknown")
            if left is not None and left.type in (
                    "member_expression",
                    "subscript_expression"):
                # Stored into a container/member.
                record_escape(right, node.start_byte)
            elif left is not None and left.type in (
                    "object_pattern", "array_pattern"):
                # Destructuring assignment consumes the
                # source (getters/iterator may run).
                record_escape(right, node.start_byte)
            else:
                record_copy(right, node.start_byte)
        elif node.type == "augmented_assignment_expression":
            # Incl. logical assignment storage
            # (`o.f ??= () => ...`, `g ||= () => ...`).
            record_escape(
                node.child_by_field_name("right"),
                node.start_byte)
        elif node.type in ("array", "object"):
            # Stored in a container literal.
            record_escape(node, node.start_byte)
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if name_node is not None and name_node.type in (
                    "object_pattern", "array_pattern"):
                # Destructuring consumes the source:
                # extraction, getter access, spread, and
                # generator-iterator consumption.
                record_escape(val_node, node.start_byte)
            else:
                record_copy(val_node, node.start_byte)
        elif node.type in ("field_definition",
                           "public_field_definition"):
            val_node = node.child_by_field_name("value")
            if any(c.type == "static"
                   for c in node.children):
                record_copy(val_node, node.start_byte)
            else:
                # Instance field: the copy/storage happens
                # at construction, i.e. in the field's own
                # context, not the enclosing one.
                record_copy(val_node, node.start_byte,
                            ctx=node.id)
                if val_node is not None and \
                        val_node.type in ("array", "object"):
                    record_escape(val_node, node.start_byte,
                                  ctx=node.id)
        elif node.type == "assignment_pattern":
            # Default value (`const {f = () => ...} = {}`,
            # parameter defaults): the callable is stored
            # for later extraction/invocation by unknown
            # code in this context.
            record_escape(
                node.child_by_field_name("right"),
                node.start_byte)
        elif node.type == "for_in_statement":
            if any(c.type == "of" for c in node.children):
                # Iteration consumes the source (iterator
                # protocol / generator body may run).
                record_escape(
                    node.child_by_field_name("right"),
                    node.start_byte)
        elif node.type == "jsx_attribute":
            for child in node.children:
                if child.type == "jsx_expression":
                    for sub in child.children:
                        if sub.type not in ("{", "}"):
                            record_escape(
                                sub, node.start_byte)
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
            scan_call_sites(child, ancestors + (node,),
                            child_context, child_exec,
                            child_container)

    scan_call_sites(tree.root_node)
    # Earliest immediate-invocation time per callable:
    # immediate-context sites seed their position, and a
    # site inside a callable inherits that callable's
    # invocation time.  Min-time propagation with a heap
    # (each callable finalised once) instead of rescanning
    # all sites to a fixpoint.
    import heapq
    sites_by_context: dict[int, list] = {}
    invoked_immediately: dict[int, int] = {}
    heap: list = []
    for (context_id, site_exec, target_id), pos in \
            call_site_best.items():
        if context_id is None:
            when = site_exec if site_exec is not None else pos
            if target_id not in invoked_immediately or \
                    when < invoked_immediately[target_id]:
                invoked_immediately[target_id] = when
                heapq.heappush(heap, (when, target_id))
        else:
            sites_by_context.setdefault(
                context_id, []).append(target_id)
    while heap:
        when, context_id = heapq.heappop(heap)
        if invoked_immediately.get(context_id) != when:
            continue
        for target_id in sites_by_context.get(context_id, []):
            if target_id not in invoked_immediately or \
                    when < invoked_immediately[target_id]:
                invoked_immediately[target_id] = when
                heapq.heappush(heap, (when, target_id))

    def scoped_names(node: Any) -> Optional[set]:
        # Names a block, switch body, for head or catch clause
        # declares for its own scope; None for any other node.
        if node.type == "statement_block":
            return declared_names(node.children)
        if node.type == "switch_body":
            return declared_names([
                c for case in node.children
                if case.type in ("switch_case", "switch_default")
                for c in case.children])
        if node.type in ("for_statement", "for_in_statement"):
            head = node.child_by_field_name(
                "initializer" if node.type == "for_statement"
                else "left")
            return declared_names([head] if head is not None else [])
        if node.type == "catch_clause":
            param = node.child_by_field_name("parameter")
            if param is None:
                param = next((c for c in node.children if c.type in (
                    "identifier", "object_pattern",
                    "array_pattern")), None)
            return set(pattern_names(param))
        return None

    def locally_bound_class(name: str, class_node: Any,
                            ancestors: tuple) -> tuple:
        """(name is bound by a function or block around the class,
        qualified name of the class it is there or None, usable
        when the class statement runs?)."""
        deferred = False
        for scope in reversed(ancestors):
            names = scoped_names(scope)
            if names and name in names:
                for stmt in scope.children:
                    decls = stmt.children if stmt.type == \
                        "lexical_declaration" else [stmt]
                    for decl in decls:
                        name_node = decl.child_by_field_name("name")
                        if name_node is None or \
                                node_text(src, name_node) != name:
                            continue
                        value = decl.child_by_field_name("value")
                        info = class_info_by_node.get(
                            (value if value is not None else decl).id)
                        return (True, info and info["qualified"],
                                deferred or decl.start_byte
                                < class_node.start_byte)
                return True, None, True
            if scope.type in ("function_declaration",
                              "generator_function_declaration",
                              "function_expression",
                              "generator_function", "arrow_function",
                              "method_definition"):
                own = scope.child_by_field_name("name") if scope.type \
                    in ("function_expression", "generator_function") \
                    else None
                if name in pattern_names(
                        scope.child_by_field_name("parameters")) \
                        or name in pattern_names(
                            scope.child_by_field_name("parameter")) \
                        or name in var_names_in_function(scope) \
                        or own is not None \
                        and node_text(src, own) == name:
                    return True, None, True
                deferred = True
        return False, None, True

    def heritage_target(class_node: Any, container: tuple,
                        ancestors: tuple, inner_names: dict,
                        in_tdz: Any, pos: Optional[int]) -> Optional[str]:
        """Target of a class's `extends` edge, None without a base
        that is a name or a dotted name.

        `extends mixin(Base)` has no static base (the call is a
        `calls` edge as elsewhere), and `implements` names a type.
        """
        heritage = next((c for c in class_node.children
                         if c.type == "class_heritage"), None)
        if heritage is None:
            return None
        # TypeScript wraps the base in an extends_clause.
        clause = next((c for c in heritage.children
                       if c.type == "extends_clause"), heritage)
        base = next((c for c in clause.children if c.type in (
            "identifier", "member_expression")), None)
        text = node_text(src, base) if base is not None else ""
        if not re.fullmatch(r"[\w$]+(\.[\w$]+)*", text):
            return None
        head, _, rest = text.partition(".")
        # No value yet / a value of which nothing is known.
        unbound = _unresolved_target(
            text, "unknown_receiver" if rest else "missing_symbol")
        unknown = _unresolved_target(text, "unknown_receiver")
        name_node = class_node.child_by_field_name("name")
        if name_node is not None and node_text(src, name_node) == head:
            # The class's own name is not initialized until its
            # heritage has been evaluated.
            return unbound
        if head in inner_names:
            info = inner_names[head]
            if rest or info["qualified"] is None:
                return unknown
            return f"{rel_path}::{info['qualified']}"
        bound, qualified, usable = locally_bound_class(
            head, class_node, ancestors)
        if bound:
            if not usable:
                return unbound
            if rest or qualified is None:
                return unknown
            return f"{rel_path}::{qualified}"
        if in_tdz(head, class_node.start_byte):
            return unbound
        # A require binding may name a class or a constructor
        # function; an ES import is not kind-checked.
        required = "base" if head in require_names else None
        if not rest:
            gen = generation_at(head, pos)
            if head in defined_classes and gen is not None \
                    and gen["info"] is None:
                # `Base = wrap(Base)`: no longer the class.
                return unknown
            return resolve_bare(head, container, required) \
                or unbound
        if head in type_only_names:
            return _unresolved_target(text, "missing_symbol")
        if head in external_names:
            return _unresolved_target(text, "external")
        if head in namespace_imports:
            file, explicit = namespace_imports[head]
            name, _, member = rest.partition(".")
            return import_candidate(head, file, explicit, name,
                                    member or None, required, text)
        if head in imported_names:
            file, original, explicit = imported_names[head]
            return import_candidate(head, file, explicit, original,
                                    rest, required, text)
        if text in defined.get(text.rpartition(".")[2], []):
            return f"{rel_path}::{text}"
        return unknown

    def find_calls(node: Any, container: tuple = (),
                   enclosing: Optional[str] = None,
                   local_types: Optional[dict] = None,
                   local_bound: Optional[set] = None,
                   ancestors: tuple = (),
                   this_binding: Optional[tuple] = None,
                   class_info: Optional[dict] = None,
                   inner_names: Optional[dict] = None,
                   deferred: bool = False,
                   exec_pos: Optional[int] = None) -> None:
        nonlocal src
        if local_types is None:
            local_types = {}
        if local_bound is None:
            local_bound = set()
        if inner_names is None:
            inner_names = {}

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
            if node.type in ("function_declaration",
                             "generator_function_declaration",
                             "function_expression",
                             "generator_function"):
                # The function's own name binds inside itself.
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    local_types.pop(node_text(src, name_node), None)
                    local_bound.add(node_text(src, name_node))
            inner_names = dict(inner_names)
            for nm in pattern_names(
                    node.child_by_field_name("parameters")):
                local_types.pop(nm, None)
                local_bound.add(nm)
                inner_names.pop(nm, None)
            # Single unparenthesised arrow parameter: x => ...
            for nm in pattern_names(
                    node.child_by_field_name("parameter")):
                local_types.pop(nm, None)
                local_bound.add(nm)
                inner_names.pop(nm, None)
            for nm in var_names_in_function(node):
                local_types.pop(nm, None)
                local_bound.add(nm)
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
                for nm in pattern_names(left):
                    local_types.pop(nm, None)
                    local_bound.add(nm)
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
                enclosing = ".".join(container + (node_text(src, name_node),))
                container = container + (node_text(src, name_node),)
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if name_node and val_node and val_node.type in ("arrow_function", "function_expression", "generator_function", "class"):
                enclosing = ".".join(container + (node_text(src, name_node),))
                container = container + (node_text(src, name_node),)
        elif node.type == "assignment_expression":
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
                enclosing = ".".join(
                    container + (node_text(src, name_node),))
                container = container + (
                    node_text(src, name_node),)
        elif node.type in ("internal_module", "module"):
            parts = namespace_parts(node)
            if parts:
                container = container + parts
        elif node.type == "export_statement" and not container \
                and any(c.type == "default"
                        for c in node.children) \
                and any(c.type in (
                    "function_declaration",
                    "generator_function_declaration",
                    "arrow_function", "function_expression",
                    "generator_function")
                    and c.child_by_field_name("name") is None
                    for c in node.children):
            # Anonymous default-export callable: its body's
            # calls are owned by the `default` symbol, not by
            # module level.
            enclosing = "default"
            container = ("default",)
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
                elif callee in local_bound and (
                        callee in imported_names
                        or callee in external_names
                        or callee in type_only_names
                        or callee in namespace_imports):
                    # A parameter/block/var binding shadows the
                    # import: the call does not denote the
                    # imported symbol (pre-existing gap — member
                    # calls already checked local_bound).
                    callee_id = _unresolved_target(
                        callee, "unknown_receiver")
                elif callee in local_names:
                    callee_id = resolve_bare(callee, container[:-1])
            elif func_node and func_node.type in ("member_expression", "member_expression_chain"):
                obj_node = func_node.child_by_field_name("object")
                prop_node = func_node.child_by_field_name("property")
                callee = node_text(src, prop_node) if prop_node else None
                obj = node_text(src, obj_node) if obj_node else ""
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
                        and in_tdz(obj.split(".")[0],
                                   node.start_byte):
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
                        and in_tdz(
                            node_text(
                                src,
                                obj_node.child_by_field_name(
                                    "constructor") or obj_node
                            ).split(".")[0],
                            node.start_byte):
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
                    elif ctor_head in type_only_names:
                        # `const x = new W()` where W is a
                        # type-only import constructs nothing.
                        callee_id = _unresolved_target(
                            f"{obj}.{callee}", "missing_symbol")
                    elif ctor_head in namespace_imports:
                        rest = ctor_name.split(".")[1:]
                        base, explicit = \
                            namespace_imports[ctor_head]
                        callee_id = import_candidate(
                            ctor_head, base, explicit,
                            rest[0] if rest else callee,
                            ".".join(rest[1:] + [callee])
                            if rest else None,
                            "instance", f"{obj}.{callee}")
                    elif has_member(
                            ctor_name, callee, "instance",
                            effective_pos(node.start_byte)):
                        callee_id = f"{rel_path}::" + member_target(
                            ctor_name, callee,
                            effective_pos(node.start_byte))
                    elif ctor_head in imported_names:
                        # Imported class, or a class reached
                        # through an imported namespace
                        # re-export (`new ns.W()`): the rest of
                        # the chain is the member path.
                        base, original, explicit = \
                            imported_names[ctor_head]
                        rest = ctor_name.split(".")[1:]
                        callee_id = import_candidate(
                            ctor_head, base, explicit, original,
                            ".".join(rest + [callee]),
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
                    elif ctor_head in type_only_names and \
                            ctor_head not in local_bound:
                        callee_id = _unresolved_target(
                            f"new {ctor_name}().{callee}",
                            "missing_symbol")
                    elif ctor_head in namespace_imports and \
                            ctor_head not in local_bound:
                        rest = ctor_name.split(".")[1:]
                        base, explicit = \
                            namespace_imports[ctor_head]
                        callee_id = import_candidate(
                            ctor_head, base, explicit,
                            rest[0] if rest else callee,
                            ".".join(rest[1:] + [callee])
                            if rest else None,
                            "instance",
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
                                or head in type_only_names \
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
                    elif ctor_head in imported_names:
                        base, original, explicit = \
                            imported_names[ctor_head]
                        rest = ctor_name.split(".")[1:]
                        callee_id = import_candidate(
                            ctor_head, base, explicit, original,
                            ".".join(rest + [callee]),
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
                            or head in type_only_names \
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
                        type_only_names:
                    # Member call through a type-only import
                    # (`import type * as ns; ns.calc()`,
                    # `import type {W}; W.stat()`): no value.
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
                    base, explicit = namespace_imports[head]
                    if rest:
                        callee_id = import_candidate(
                            head, base, explicit, rest[0],
                            ".".join(rest[1:] + [callee]),
                            "static", f"{obj}.{callee}")
                    else:
                        callee_id = import_candidate(
                            head, base, explicit, callee,
                            raw=f"{obj}.{callee}")
                elif callee and has_member(
                        obj, callee, "static",
                        effective_pos(node.start_byte)):
                    # ClassName.method() names a static member
                    # of the generation effective here (final
                    # generation for a deferred use) explicitly.
                    callee_id = f"{rel_path}::" + member_target(
                        obj, callee,
                        effective_pos(node.start_byte))
                elif callee and obj.split(".")[0] in \
                        imported_names:
                    # Imported class name: Widget.stat() names
                    # a static member; Widget.send() naming an
                    # instance method is missing_symbol, checked
                    # against the target file's member kinds.
                    # A chain through an imported namespace
                    # re-export (ns.W.stat(), ns.calc()) carries
                    # the rest as the member path; resolution
                    # decides whether a kind check applies.
                    base, original, explicit = \
                        imported_names[obj.split(".")[0]]
                    callee_id = import_candidate(
                        obj.split(".")[0], base, explicit, original,
                        ".".join(obj.split(".")[1:] + [callee]),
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
            if callee_id:
                caller_id = f"{rel_path}::{enclosing}" if enclosing else f"{rel_path}::{MODULE_SENTINEL}"
                edges.append((caller_id, callee_id, "calls"))
        elif node.type == "new_expression":
            ctor = node.child_by_field_name("constructor")
            if ctor is not None and ctor.type == "identifier":
                name = node_text(src, ctor)
                if (name in require_names and name in namespace_imports
                        and name not in local_bound
                        and not in_tdz(name, node.start_byte)):
                    base, explicit = namespace_imports[name]
                    target = import_candidate(
                        name, base, explicit, _JS_REQUIRE_DIRECT,
                        required="construct", raw=f"new {name}")
                    caller = enclosing or MODULE_SENTINEL
                    edges.append((f"{rel_path}::{caller}", target, "calls"))
        elif node.type in ("class_declaration",
                           "abstract_class_declaration", "class"):
            own = class_info_by_node.get(node.id)
            if own is not None and own["qualified"] is not None:
                target = heritage_target(
                    node, container[:-1], ancestors, inner_names,
                    in_tdz, effective_pos(node.start_byte))
                if target:
                    edges.append((f"{rel_path}::{own['qualified']}",
                                  target, "extends"))
        # Block-scoped declarations (let/const/class/function in
        # a block, switch body, for head, or catch parameter)
        # shadow outer evidence inside the scope and restore it
        # afterwards; assignments to outer names merge back.
        scoped_declared = scoped_names(node)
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
            # immediate context, or stored in a container,
            # copied, or escaping to unknown code there
            # (listed escape triggers in scan_call_sites();
            # unlisted forms are not modelled),
            # before the binding initializes.  Static
            # blocks/fields, heritage,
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
                if inv is not None:
                    return False, exec_pos \
                        if exec_pos is not None else inv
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
                if inv is not None:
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
                           c_deferred, c_exec)
        else:
            # Block-scoped declarations shadow for the whole
            # scope: function declarations hoist and
            # let/const/class bindings are in TDZ before their
            # declaration point, so outer evidence is invalid
            # even for calls textually before the declaration.
            inner = dict(local_types)
            inner_bound = set(local_bound) | scoped_declared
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
                           c_deferred, c_exec)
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
                            node.start_byte):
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
            if node.id in require_decls:
                local_bound.difference_update(require_decls[node.id] & require_names)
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
    imported_names: dict[str, tuple] = {}
    method_owners: dict[str, list[str]] = {}
    function_names: set[str] = set()
    type_names: set[str] = set()
    # This file's package name: bare calls and known-type
    # methods may denote declarations in sibling files of the
    # same package (same directory, same package clause), which
    # one file cannot see — those become __go_sibling__
    # placeholders for resolve_go_edges().  A different package
    # in the same directory, or a _test.go declaration seen
    # from a non-test file, is never a candidate.
    package_name: Optional[str] = None
    for child in tree.root_node.children:
        if child.type == "package_clause":
            for sub in child.children:
                if sub.type == "package_identifier":
                    package_name = node_text(src, sub)
            break
    go_builtins = {
        "append", "cap", "clear", "close", "complex", "copy",
        "delete", "imag", "len", "make", "max", "min", "new",
        "panic", "print", "println", "real", "recover"}
    go_predeclared_types = {
        "any", "bool", "byte", "comparable", "complex64",
        "complex128", "error", "float32", "float64", "int",
        "int8", "int16", "int32", "int64", "rune", "string",
        "uint", "uint8", "uint16", "uint32", "uint64",
        "uintptr"}

    def sibling_candidate(spec: dict) -> str:
        spec = {"package": package_name, **spec}
        return "__go_sibling__::" + json.dumps(
            spec, separators=(",", ":"))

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
                        # (import path, explicit alias?): an
                        # implicit alias is only the assumed
                        # last path segment — the selector is
                        # valid only when the target directory's
                        # real package clause matches it, which
                        # resolve_go_edges() checks.  An explicit
                        # alias is valid whatever the clause says.
                        imported_names[alias] = (
                            import_path, name_node is not None)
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
            # Generic type parameters shadow package types:
            # `func Run[T S](h T)` — T is not a package type,
            # so h.Serve() is an unknown receiver, never a
            # sibling-package lookup for type T.  The grammar
            # node is type_parameter_list, and the parameter
            # names are its declarations' identifiers (the
            # constraint is a type_identifier).
            type_params = node.child_by_field_name(
                "type_parameters") or next(
                (c for c in node.children
                 if c.type == "type_parameter_list"), None)
            if type_params is not None:
                for decl in type_params.children:
                    if decl.type != \
                            "type_parameter_declaration":
                        continue
                    for c in decl.children:
                        if c.type == "identifier":
                            local_types.pop(
                                node_text(src, c), None)
                            local_bound.add(node_text(src, c))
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
                    if callee in local_bound:
                        # A local binding (parameter, short-var
                        # func value, local type, generic type
                        # parameter) shadows any package-level
                        # declaration of the name: never an edge
                        # to it.  Recorded only when it shadows
                        # a known declaration; a plain local
                        # func-variable call is dropped like
                        # other unknown-target calls.
                        if callee in function_names \
                                or callee in type_names \
                                or callee in method_owners \
                                or callee in imported_names:
                            edges.append((caller_id,
                                _unresolved_target(
                                    callee, "unknown_receiver"),
                                "calls"))
                        else:
                            # It may shadow a sibling-file
                            # declaration this file cannot see;
                            # the resolver records
                            # unknown_receiver only then.
                            edges.append((caller_id,
                                sibling_candidate({
                                    "name": callee,
                                    "shadowed": True,
                                    "fallback": "drop",
                                    "raw": callee}), "calls"))
                    elif callee in function_names or callee in type_names:
                        callee_id = f"{rel_path}::{callee}"
                        if callee_id != caller_id:
                            edges.append((caller_id, callee_id, "calls"))
                    elif callee in imported_names:
                        # Calling an imported package name is
                        # not a declaration reference.
                        pass
                    else:
                        # Possibly a sibling-file declaration of
                        # this package (func or type conversion),
                        # a builtin, or a missing name.  A bare
                        # call cannot invoke a method, so a
                        # same-file method of the name is only
                        # the fallback verdict when no sibling
                        # declaration exists.
                        owners = method_owners.get(callee, [])
                        edges.append((caller_id, sibling_candidate({
                            "name": callee,
                            "builtin": callee in go_builtins,
                            "fallback": (
                                "ambiguous_symbol"
                                if len(owners) > 1
                                else "missing_symbol"),
                            "raw": callee}), "calls"))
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
                            elif known not in go_predeclared_types \
                                    and known not in local_bound:
                                # The type (or its method) may
                                # live in a sibling file of this
                                # package — methods of one type
                                # are routinely split across
                                # files.  A locally bound type
                                # name (generic parameter, local
                                # type declaration) is not a
                                # package type and never takes
                                # this path.
                                edges.append((caller_id,
                                    sibling_candidate({
                                        "type": known,
                                        "method": fn,
                                        "fallback":
                                            "missing_symbol",
                                        "raw":
                                            f"{pkg_alias}.{fn}"}),
                                    "calls"))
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
                            import_path, explicit_alias = \
                                imported_names[pkg_alias]
                            edges.append((caller_id,
                                "__go_import__::" + json.dumps(
                                    {"path": import_path,
                                     "alias": pkg_alias,
                                     "explicit": explicit_alias,
                                     "name": fn},
                                    separators=(",", ":")),
                                "calls"))
                        elif pkg_alias in type_names:
                            # Type.Method(...) names the
                            # container; the method may live in
                            # a sibling file, and a missing
                            # method is missing_symbol, never
                            # silently dropped.
                            edges.append((caller_id,
                                sibling_candidate({
                                    "type": pkg_alias,
                                    "explicit_container": True,
                                    "method": fn,
                                    "fallback": "missing_symbol",
                                    "raw": f"{pkg_alias}.{fn}"}),
                                "calls"))
                        elif pkg_alias not in local_bound:
                            # Possibly a sibling-file type naming
                            # its method (Handler.Serve() with
                            # both in another file of the
                            # package).  If no such type exists
                            # in the package this is an unknown
                            # receiver, recorded only when the
                            # method name is known in this file
                            # (the usual noise gate).
                            edges.append((caller_id,
                                sibling_candidate({
                                    "type": pkg_alias,
                                    "explicit_container": True,
                                    "method": fn,
                                    "fallback": (
                                        "unknown_receiver"
                                        if fn in local_names
                                        else "drop"),
                                    "raw": f"{pkg_alias}.{fn}"}),
                                "calls"))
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
    # HashMap::new() / Display impls get no edge.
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
    # `crate::nonexistent::bar`) from inventing phantom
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
        cb (original cube) against helper.rs. Wildcards are handled
        separately by parse_use_bindings at the call site.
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

    def path_segments(text: str) -> list:
        """'foo::Bar<T>' -> ['foo', 'Bar']; 'Bar' -> ['Bar']."""
        text = text.split("<")[0].strip()
        text = text.removeprefix("&").strip()
        for kw in ("dyn ", "impl "):
            if text.startswith(kw):
                text = text[len(kw):].strip()
        return [p.strip() for p in text.split("::") if p.strip()]

    def impl_identity(node: Any, segments: list, *, trait: bool = False) -> str:
        """Keep generic arguments in IDs without source formatting or comments."""
        path = "::".join(segments) if trait else segments[-1]
        arguments = node.child_by_field_name("type_arguments")
        if arguments is None:
            return path
        parts = []
        stack = [arguments]
        while stack:
            token = stack.pop()
            if token.type in ("line_comment", "block_comment"):
                continue
            if token.children and not token.type.endswith("_literal"):
                stack.extend(reversed(token.children))
                continue
            text = node_text(src, token)
            # Preserve token boundaries, e.g. `dyn Read` vs `dynRead`.
            if parts and parts[-1][-1:].isidentifier() and text[:1].isidentifier():
                parts.append(" ")
            parts.append(text)
        return path + "".join(parts)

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
                    child_container = impl_identity(type_node, type_segs)
                    if trait_node:
                        trait_segs = path_segments(
                            node_text(src, trait_node))
                        if trait_segs:
                            child_container = (
                                f"<{child_container} as "
                                f"{impl_identity(trait_node, trait_segs, trait=True)}>")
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
        # identifier is safe (a lost edge, not an invented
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
            path = list(prefix)
            for child in node.named_children:
                path.extend(flatten_scoped(child))
            return [(None, path, True)]
        return []

    def glob_source(path: list) -> tuple:
        if path and path[0] in ("std", "core", "alloc"):
            return (), "external"
        if path and path[0] in ("crate", "self", "super"):
            return module_candidates(path), None
        if path and path[0] in declared_mods:
            return module_candidates(["self"] + path), None
        return (), "missing_module"

    def scan_block_bindings(stmts: list, outer_types: dict,
                            outer_values: dict,
                            outer_wildcard: tuple) -> tuple:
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
                        wildcard += (glob_source(full),)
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
                trait = None
                if trait_node is not None:
                    trait_segs = path_segments(node_text(src, trait_node))
                    trait = impl_identity(trait_node, trait_segs, trait=True)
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
                    (impl_identity(type_node, type_segs), trait, methods))
            elif stmt.type in ("function_item", "const_item",
                               "static_item"):
                # Value-namespace item: shadows a value use
                # binding for bare calls, never the type
                # namespace.
                name_node = stmt.child_by_field_name("name")
                if name_node is not None:
                    values.pop(node_text(src, name_node), None)
        for type_name, trait, methods in impl_members:
            binding = types.get(type_name.partition("<")[0])
            if binding is not None and \
                    binding[0] == "local_type":
                for method in methods:
                    if trait:
                        qualified = f"<{type_name} as {trait}>::{method}"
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
                   wildcard_use: tuple = (),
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
                    self_type = impl_identity(type_node, segs)
                    self_trait = None
                    trait_item = None
                    container = self_type
                    if trait_node:
                        trait_segs = path_segments(
                            node_text(src, trait_node))
                        if trait_segs:
                            self_trait = impl_identity(trait_node, trait_segs, trait=True)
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
                elif wildcard_use and callee not in local_bound:
                    callee_ids = ["__rust_glob__::" + json.dumps(
                        [callee, wildcard_use], separators=(",", ":"))]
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
                value_use_bindings,
                wildcard_use if node.type == "block" else ())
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
    _root_wildcard = tuple(
        glob_source(full)
        for child in tree.root_node.children
        if child.type == "use_declaration"
        for _local, full, is_wild in parse_use_bindings(child)
        if is_wild)
    find_calls(tree.root_node, wildcard_use=_root_wildcard)
    symbols.append((f"{rel_path}::{MODULE_SENTINEL}", MODULE_SENTINEL, "file", rel_path, 1, code.count("\n") + 1))
    return symbols, edges

def extract_symbols_and_edges(code: str, file_path: str, rel_path: str, lang: str = "python",
                              indexed_files: Optional[set] = None) -> tuple[list[Symbol], list[Edge]]:
    if lang == "python":
        return extract_python(code, rel_path, indexed_files)
    elif lang in ("javascript", "typescript"):
        return extract_js_ts(code, rel_path, lang)
    elif lang == "go":
        return extract_go(code, rel_path)
    elif lang == "rust":
        return extract_rust(code, rel_path)
    else:
        return ([], [])

# ── Indexing ────────────────────────────────────────────────────────────────────

def resolve_reexport_edges(symbols_set: set, edges: list,
                           files_set: Optional[set] = None) -> int:
    """Follow re-export chains one hop for call/extends targets.

    If an edge points at `file::Qualified.name` and `file`
    re-exports the first segment `Qualified` (module-level
    import from another module, possibly under an alias, and
    not shadowed by a later module-level binding), redirect
    the edge to the re-export source, preserving the
    remainder: exports.py::Widget.run -> core.py::Widget.run.
    The redirect applies even when `file::Qualified` also
    exists as a definition: `def calculate(): ...` followed
    by `from impl import calculate` leaves the import as the
    module attribute.  When the redirected target does not
    exist but the shadowed definition does, the reference is
    unresolved rather than an edge to the shadowed definition.
    A (None, None) entry is a name with several possible final
    bindings (conditional imports of differing targets, a
    conditional import competing with a local definition):
    the reference is ambiguous_symbol, never a redirect to
    any branch and never an edge to the local definition.
    Returns the number of edges redirected.  Single hop only.
    """
    redirected = 0
    for i, edge in enumerate(edges):
        frm, to, kind = edge[0], edge[1], edge[2]
        if kind not in ("calls", "extends"):
            continue
        if to.startswith(UNRESOLVED_PREFIX):
            continue
        if "::" not in to:
            continue
        to_file, _, qualified = to.partition("::")
        m = re.match(r"([^.:]+)(.*)", qualified, re.DOTALL)
        if not m:
            continue
        first, remainder = m.group(1), m.group(2)
        if (files_set and posixpath.basename(to_file) == "__init__.py"
                and to_file in files_set):
            base = posixpath.join(posixpath.dirname(to_file), first)
            modules = [path for path in (base + ".py", base + "/__init__.py")
                       if path in files_set]
            bindings = _REEXPORTS.get(to_file, {})
            if len(modules) > 1 or (modules and (
                    first in bindings or "*" in bindings or "__getattr__" in bindings)):
                edges[i] = (frm, _unresolved_target(to, "ambiguous_symbol"),
                            kind) + tuple(edge[3:])
                continue
            if modules and remainder.startswith("."):
                to_file, qualified = modules[0], remainder[1:]
                first, _, rest = qualified.partition(".")
                remainder = "." + rest if rest else ""
                to = f"{to_file}::{qualified}"
                edges[i] = (frm, to, kind) + tuple(edge[3:])
        entry = _REEXPORTS.get(to_file, {}).get(first)
        if not entry:
            continue
        src_file, original = entry
        if src_file is None:
            edges[i] = (frm, _unresolved_target(
                to, "ambiguous_symbol"),
                kind) + tuple(edge[3:])
            continue
        new_target = f"{src_file}::{original}{remainder}"
        if new_target in symbols_set:
            if new_target != to:
                edges[i] = (frm, new_target, kind) \
                    + tuple(edge[3:])
                redirected += 1
        elif to in symbols_set:
            # The import is the final module binding but its
            # target is missing: unresolved, never an edge to
            # the shadowed local definition.
            # new_target is the concrete candidate the re-export
            # table denotes: candidate provenance.
            edges[i] = (frm, _unresolved_target(
                new_target,
                _classify_missing(new_target,
                                  files_set or set()),
                promotable=True),
                kind) + tuple(edge[3:])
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
    direct = {id(stmt) for stmt in tree.body}

    def visit_module(node) -> None:
        """Walk module-level code (not function/class bodies),
        flagging any `__all__` binding that is not a plain
        top-level literal assignment.  Bound/re-exported names
        come from _module_binding_state() below, so conditional
        imports are ambiguous rather than last-branch-wins.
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
                if "__all__" in names and not plain_all_stmt:
                    dynamic_all = True
                if isinstance(child, ast.AugAssign) and \
                        "__all__" in names and \
                        not isinstance(child.op, ast.Add):
                    dynamic_all = True
            elif isinstance(child, (ast.For, ast.AsyncFor)):
                names = _ast_target_names(child.target)
                if "__all__" in names:
                    dynamic_all = True
            elif isinstance(child, (ast.With, ast.AsyncWith)):
                for item in child.items:
                    if item.optional_vars is not None:
                        names = _ast_target_names(item.optional_vars)
                        if "__all__" in names:
                            dynamic_all = True
            elif isinstance(child, ast.ExceptHandler):
                if child.name:
                    if child.name == "__all__":
                        dynamic_all = True
            elif isinstance(child, ast.NamedExpr):
                names = _ast_target_names(child.target)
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
                for alias in child.names:
                    bound = alias.asname or (
                        alias.name.split(".")[0]
                        if isinstance(child, ast.Import)
                        else alias.name)
                    if bound == "__all__":
                        dynamic_all = True
            elif isinstance(child, (ast.MatchAs, ast.MatchStar)):
                if child.name:
                    if child.name == "__all__":
                        dynamic_all = True
            elif isinstance(child, ast.MatchMapping):
                if child.rest:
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
    state = _module_binding_state(tree, actual)
    reexports = _reexports_from_state(state, wildcard=True)
    bound_names = set(state)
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
        if reexports.get(first) == (None, None):
            # Several possible final bindings in the target
            # (conditional imports of differing targets, or a
            # conditional import competing with a local def):
            # ambiguous, never the local candidate or a branch.
            return None, "ambiguous_symbol"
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
    """Resolve Go placeholder edges to real symbol IDs.

    Two placeholder shapes, because one file cannot know which
    file of a package defines a name:

    - Cross-package `__go_import__::` (extract_go): the package
      index maps (package directory, name) -> symbol IDs from
      every indexed Go file.  With a go.mod, an import under the
      module path maps to that directory exactly (the module
      root itself is ".") and anything else is external.
      Without one, the longest directory suffix of the import
      path is used.  _test.go files are never cross-package
      candidates, and candidates from several package names in
      one directory are ambiguous, never merged.  An implicit
      import alias (assumed last path segment) only matches
      files whose real package clause equals it; an explicit
      alias matches whatever the clause says.
    - Sibling `__go_sibling__::` (bare calls and known-type /
      type-named method calls): candidates are declarations in
      the caller's own directory whose package clause matches
      the caller's package; a non-test caller never sees
      _test.go declarations.  A builtin with no sibling
      declaration is dropped (it is the builtin); any other
      missing name is unresolved with the extractor's fallback
      reason, never silently dropped or guessed.

    External, ambiguous, or missing targets become
    __unresolved__ candidates (external / ambiguous_symbol /
    missing_module / missing_symbol) for the insert-time split:
    a phantom `demo/utils::Compute` ID that no symbol has is
    never stored as an edge.  An unreadable go.mod (passed in
    by the indexer, which reports the index incomplete)
    likewise leaves every cross-package placeholder unresolved
    (incomplete_index): configuration failure is not
    configuration absence, so the suffix fallback must not
    guess.  Sibling resolution does not depend on go.mod and
    still applies.  Returns (kept_edges, resolved_count).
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

    # Package clause per Go file, read lazily and cached: the
    # symbol set alone cannot distinguish two packages sharing
    # a directory (or a package from its external test package).
    # Parsed with tree-sitter, never regex-scraped: a block
    # comment containing `package server` before the real
    # clause must not fabricate membership, and a header
    # comment longer than any fixed read cap must not lose it.
    pkg_cache: dict[str, Optional[str]] = {}

    def package_of(file: str) -> Optional[str]:
        if file in pkg_cache:
            return pkg_cache[file]
        name: Optional[str] = None
        full = os.path.join(project_dir,
                            file.replace("/", os.sep))
        parser = get_parser(".go")
        if parser is not None and _within_root(
                Path(project_dir).expanduser().resolve(),
                Path(full)):
            try:
                with open(full, "rb") as fh:
                    src = fh.read()
            except OSError:
                src = b""
            if src:
                tree = parser.parse(src)
                for child in tree.root_node.children:
                    if child.type == "package_clause":
                        for sub in child.children:
                            if sub.type == "package_identifier":
                                name = node_text(src, sub)
                        break
        pkg_cache[file] = name
        return name

    # (dir, qualified name) -> [symbol IDs]; qualified is a
    # top-level name or Type::method.
    package_index: dict[tuple[str, str], list[str]] = {}
    for sym_id in symbols_set:
        file, sep, qualified = sym_id.partition("::")
        if not sep or not file.endswith(".go") \
                or qualified == MODULE_SENTINEL:
            continue
        pkg_dir = posixpath.dirname(file.replace("\\", "/")) or "."
        package_index.setdefault((pkg_dir, qualified),
                                 []).append(sym_id)

    def sibling_candidates(caller_file: str, package: Any,
                           qualified: str) -> list:
        caller_dir = posixpath.dirname(
            caller_file.replace("\\", "/")) or "."
        out = []
        for sym_id in package_index.get((caller_dir, qualified),
                                        []):
            file = sym_id.partition("::")[0]
            if not caller_file.endswith("_test.go") \
                    and file.endswith("_test.go"):
                continue
            if package is None or package_of(file) != package:
                continue
            out.append(sym_id)
        return sorted(out)

    kept: list = []
    resolved = 0
    for edge in edges:
        frm, to, kind = edge[0], edge[1], edge[2]
        rest = tuple(edge[3:])
        caller_file = frm.partition("::")[0]
        if kind == "calls" and to.startswith("__go_sibling__::"):
            try:
                spec = json.loads(to[len("__go_sibling__::"):])
            except ValueError:
                spec = {}
            if not isinstance(spec, dict):
                spec = {}
            raw = spec.get("raw") if isinstance(
                spec.get("raw"), str) else to
            if isinstance(spec.get("name"), str):
                qualified = spec["name"]
            elif isinstance(spec.get("type"), str) and \
                    isinstance(spec.get("method"), str):
                qualified = f"{spec['type']}::{spec['method']}"
            else:
                kept.append((frm, _unresolved_target(
                    raw, "missing_symbol"), kind) + rest)
                continue
            candidates = sibling_candidates(
                caller_file, spec.get("package"), qualified)
            candidate_raw = False
            if spec.get("shadowed"):
                # A local binding shadows the sibling
                # declaration: recorded, never an edge to it.
                if candidates:
                    kept.append((frm, _unresolved_target(
                        raw, "unknown_receiver"), kind) + rest)
                continue
            if len(candidates) == 1:
                kept.append((frm, candidates[0], kind) + rest)
                resolved += 1
            elif len(candidates) > 1:
                kept.append((frm, _unresolved_target(
                    raw, "ambiguous_symbol"), kind) + rest)
            elif spec.get("builtin"):
                continue  # the predeclared builtin; no edge
            else:
                fallback = spec.get("fallback")
                # A type-named call whose type exists in the
                # package but whose method does not is
                # missing_symbol (explicit container), even
                # when the extractor's noise gate would
                # otherwise drop/record it as unknown receiver.
                if isinstance(spec.get("type"), str):
                    type_candidates = sibling_candidates(
                        caller_file, spec.get("package"),
                        spec["type"])
                    if type_candidates:
                        fallback = "missing_symbol"
                    if type_candidates and spec.get(
                            "explicit_container"):
                        # Candidate-ID raw form (the type's
                        # file), like other explicit-container
                        # missing methods, so it promotes if
                        # the method appears.
                        raw = (f"{type_candidates[0].partition('::')[0]}"
                               f"::{qualified}")
                        candidate_raw = True
                if fallback == "drop":
                    continue
                if fallback not in ("missing_symbol",
                                    "ambiguous_symbol",
                                    "unknown_receiver"):
                    fallback = "missing_symbol"
                kept.append((frm, _unresolved_target(
                    raw, fallback,
                    promotable=candidate_raw), kind) + rest)
            continue
        if kind != "calls" or \
                not to.startswith("__go_import__::") or \
                not caller_file.endswith(".go"):
            kept.append((frm, to, kind) + rest)
            continue
        try:
            spec = json.loads(to[len("__go_import__::"):])
        except ValueError:
            spec = {}
        if not isinstance(spec, dict) or not isinstance(
                spec.get("path"), str) or not isinstance(
                spec.get("name"), str):
            kept.append((frm, _unresolved_target(
                to, "missing_symbol"), kind) + rest)
            continue
        import_path = spec["path"]
        fn = spec["name"]
        raw = f"{import_path}::{fn}"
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
        candidates = []
        if pkg_dir:
            # _test.go declarations are not importable, and
            # several package names in the directory defining
            # the name is ambiguous, never a merged guess.
            by_package: dict[Any, list] = {}
            for sym_id in package_index.get((pkg_dir, fn), []):
                file = sym_id.partition("::")[0]
                if file.endswith("_test.go"):
                    continue
                by_package.setdefault(package_of(file),
                                      []).append(sym_id)
            if not spec.get("explicit"):
                # Implicit alias: the selector name is the
                # package clause, not the directory — a
                # directory whose files declare a different
                # package (whatever a comment claims) is not
                # what this selector denotes.
                by_package = {
                    pkg: ids for pkg, ids in by_package.items()
                    if pkg == spec.get("alias")}
            if len(by_package) == 1:
                candidates = next(iter(by_package.values()))
            elif len(by_package) > 1:
                reason = "ambiguous_symbol"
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
            kept.append((frm, _unresolved_target(raw, reason),
                         kind) + rest)
    return kept, resolved


def resolve_rust_edges(edges: list, symbols_set: set,
                       project_dir: Optional[str] = None,
                       functions: Optional[set] = None) -> tuple[list, int]:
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
    exist, so `impl Display for String` invents neither end.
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
        if to.startswith("__rust_glob__::"):
            name, sources = json.loads(to[len("__rust_glob__::"):])
            matches = set()
            unknown = set()
            for files, reason in sources:
                if reason or not indexed_rs.intersection(files):
                    unknown.add(reason or "missing_module")
                    continue
                for file in files:
                    target = f"{file}::{name}"
                    if target in (functions if functions is not None else symbols_set):
                        matches.add(target)
            if len(matches) == 1 and not unknown:
                target = matches.pop()
            else:
                if matches or len(unknown) > 1:
                    reason = "ambiguous_symbol"
                else:
                    reason = next(iter(unknown), "missing_symbol")
                target = _unresolved_target(name, reason)
            kept.append((frm, target, kind) + rest)
            continue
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
                    _classify_missing(raw_from, files_set),
                    promotable=True),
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
                # candidates[0] is a concrete candidate ID from
                # the prioritised candidate list: provenance.
                kept.append((frm, _unresolved_target(
                    candidates[0],
                    _classify_missing(candidates[0], files_set),
                    promotable=True),
                    kind) + rest)
            continue
        if caller_file.endswith(".rs") and (
                to not in symbols_set
                or (kind == "implements" and frm not in symbols_set)):
            dropped += 1
            missing = to if frm in symbols_set else frm
            kept.append((frm, _unresolved_target(
                to, _classify_missing(missing, files_set),
                promotable=True),
                kind) + rest)
            continue
        kept.append((frm, to, kind) + rest)
    return kept, dropped


def _js_excludes_commonjs(node: Any) -> bool:
    if node.type == "with_statement":
        return True
    if node.type == "meta_property":
        return node.children[0].type == "import"
    if node.type != "await_expression" and not (
            node.type == "for_in_statement" and any(c.type == "await" for c in node.children)):
        return False
    # Top-level await implies ESM; await inside an async function does not.
    while node.parent is not None:
        node = node.parent
        if node.type in ("function_declaration", "function_expression", "arrow_function",
                         "generator_function_declaration", "generator_function", "method_definition"):
            return False
    return True


def _js_commonjs_exports(src: bytes, root: Any,
                         rel_path: str) -> Optional[dict]:
    """Require-only exports from literal, module-scope assignments.

    None means no recognized CommonJS assignment; an empty table means
    assignments were seen but their effects cannot safely be determined.
    """
    def identifier(node: Any, text: str) -> bool:
        return (node is not None and node.type == "identifier"
                and node_text(src, node) == text)

    def property_of(node: Any) -> tuple:
        if node is None or node.type != "member_expression":
            return None, None
        prop = node.child_by_field_name("property")
        if prop is None or prop.type != "property_identifier":
            return None, None
        return node.child_by_field_name("object"), node_text(src, prop)

    writes = []
    receivers = set()
    for stmt in root.named_children:
        if stmt.type != "expression_statement":
            continue
        expr = next((c for c in stmt.named_children
                     if c.type == "assignment_expression"), None)
        if expr is None:
            continue
        obj, prop = property_of(expr.child_by_field_name("left"))
        if identifier(obj, "exports"):
            key, receiver, alias = prop, obj, True
        elif prop == "exports" and identifier(obj, "module"):
            key, receiver, alias = _JS_REQUIRE_DIRECT, obj, False
        else:
            base, inner = property_of(obj)
            if inner != "exports" or not identifier(base, "module"):
                continue
            key, receiver, alias = prop, base, False
        receivers.add(receiver.id)
        writes.append((key, expr.child_by_field_name("right"),
                       expr.start_byte, alias))
    # ES syntax selects the existing namespace, even if a local object
    # called "module" also has an exports property.
    if not writes or any(stmt.type in ("import_statement", "export_statement", "import_alias")
                         for stmt in root.named_children):
        return None
    if root.has_error:
        return {}

    # Only addressable local function/class declarations and initialized
    # callable variables. Functions declared with a name are hoisted.
    declarations = {}
    callable_types = ("function_declaration", "generator_function_declaration",
                      "function_expression", "generator_function",
                      "arrow_function", "class_declaration", "class")
    for stmt in root.named_children:
        for decl in (stmt.named_children if stmt.type in
                     ("lexical_declaration", "variable_declaration") else (stmt,)):
            value = (decl.child_by_field_name("value")
                     if decl.type == "variable_declarator" else decl)
            name = decl.child_by_field_name("name")
            if (value is None or value.type not in callable_types
                    or name is None
                    or name.type not in ("identifier", "type_identifier")):
                continue
            kind = ("class" if value.type in ("class", "class_declaration")
                    else "function")
            ready = (0 if decl.type in ("function_declaration",
                                        "generator_function_declaration")
                     else decl.end_byte)
            declarations[node_text(src, name)] = name.id, kind, ready

    exports = {}
    bindings = set()
    direct = None
    for key, rhs, pos, alias in writes:
        if (key in exports or "\\" in key or key == "__proto__"
                or key == _JS_REQUIRE_DIRECT and exports
                or alias and direct is not None
                or rhs is None or rhs.type != "identifier"):
            return {}
        name = node_text(src, rhs)
        binding = declarations.get(name)
        if binding is None or binding[2] > pos:
            return {}
        bindings.add(rhs.id)
        if key == _JS_REQUIRE_DIRECT:
            direct = name
        elif direct is not None and (key in ("name", "length", "prototype",
                                            "caller", "arguments")
                                     or declarations[direct][1] == "class"):
            return {}
        exports[key] = (name, binding[1])

    exported_names = {name for name, _ in exports.values()}
    bound_ids = {declarations[name][0] for name in exported_names}
    id_types = ("identifier", "type_identifier",
                "shorthand_property_identifier",
                "shorthand_property_identifier_pattern")

    def touches_binding(node: Any) -> bool:
        if node is None:
            return False
        todo = [node]
        while todo:
            item = todo.pop()
            if (item.type in id_types and item.id not in bound_ids
                    and node_text(src, item) in exported_names):
                return True
            todo.extend(item.named_children)
        return False

    # A reference to the wrapper bindings outside the assignments above
    # could shadow, rebind, escape or mutate the exports. Do not guess its
    # effect; the same applies to rebindings of the exported local values.
    todo = [root]
    while todo:
        node = todo.pop()
        if node.type in id_types:
            name = node_text(src, node)
            if ("\\" in name or name == "eval"
                    or name in ("module", "exports")
                    and node.id not in receivers):
                return {}
            if name == "require":
                call = node.parent
                if (call is None or call.type != "call_expression"
                        or call.child_by_field_name("function") != node):
                    return {}
                args = call.child_by_field_name("arguments")
                args = ([n for n in args.named_children if n.type != "comment"]
                        if args is not None else [])
                if (len(args) != 1 or args[0].type != "string"
                        or any(n.type != "string_fragment" for n in args[0].named_children)):
                    return {}
                specifier = node_text(src, args[0])[1:-1]
                if not specifier.startswith(("./", "../")):
                    return {}
                spec = _js_specifier_base(specifier, rel_path)
                if spec is None or rel_path in _js_candidate_files(*spec):
                    return {}
            # Properties on a callable export may also be mutated through
            # its original binding or an alias.
            if (direct is not None and len(exports) > 1 and name == direct
                    and node.id not in bound_ids and node.id not in bindings):
                return {}
        # Access to shared prototypes can change which value a property
        # assignment exposes (for example an inherited, non-writable key).
        if node.type in ("member_expression", "subscript_expression"):
            prop = node.child_by_field_name("property") or node.child_by_field_name("index")
            if prop is not None and node_text(src, prop).strip("'\"") in (
                    "prototype", "__proto__", "getPrototypeOf", "setPrototypeOf"):
                return {}
        if _js_excludes_commonjs(node):
            return {}
        fields = ()
        if node.type in ("variable_declarator", "function_declaration",
                         "generator_function_declaration", "class_declaration",
                         "class", "function_expression", "generator_function",
                         "arrow_function", "method_definition"):
            fields = ("name", "parameter", "parameters")
        elif node.type in ("assignment_expression",
                           "augmented_assignment_expression", "for_in_statement"):
            fields = ("left",)
        elif node.type == "update_expression":
            fields = ("argument",)
        elif node.type == "catch_clause":
            fields = ("parameter",)
        if any(touches_binding(node.child_by_field_name(field)) for field in fields):
            return {}
        todo.extend(node.named_children)
    return exports


def _js_exports(code: str, rel_path: str) -> tuple:
    """Export table of one JS/TS file.

    Returns (exports, star_sources, type_star_sources, commonjs_exports).
    The last table is used only for require, not for ES imports or re-exports.
    exports maps an exported name to one of:
      ("local", qualified)      defined in this file
      ("reexport", base, explicit, original)
      ("namespace", base, explicit)   export * as ns from ...
      ("external",)             re-exported from a bare specifier
      ("unknown",)              default export of an expression
                                with no addressable symbol
      ("type_only",)            exported in type space only
                                (`export type {calc} from ...`,
                                `export {type calc}`, a local
                                `export type {calc}`, a facade
                                over a type-only import, or a
                                type-only declaration export
                                `export type calc = ...` /
                                `export interface calc {}`):
                                no value is exported, so a call
                                through it is missing_symbol,
                                never an edge to the denoted
                                symbol or a same-named local
    star_sources is [(base, explicit)] for `export * from ...`
    (which never re-exports the default); type_star_sources
    is the same for `export type * from ...`, whose names are
    likewise type-only and shadow the by-name fallback.
    Only top-level export statements count; an
    import-then-export facade
    (`import {calc} from ...; export {calc};`, likewise
    `export default main;` / `export {ns};` for a namespace
    import) redirects through the import binding instead of
    naming a phantom local symbol.  This table redirects
    names; it does not gatekeep them — a named import of a symbol that
    exists in the target file but is not exported still
    resolves by name (CommonJS interop and plain scripts have
    no ESM export table to check against), while a default
    import with no default export never falls back to guessing
    by the importer's alias.
    """
    ext = Path(rel_path).suffix.lower()
    if ext not in JS_EXTENSIONS:
        ext = ".js"
    exports: dict[str, tuple] = {}
    stars: list = []
    type_stars: list = []
    src = code.encode("utf-8")
    tree = _parse_js_ts(src, ext)
    if tree is None:
        return exports, stars, type_stars, None

    def decl_names(node: Any) -> list:
        names = []
        if node.type in ("function_declaration",
                         "generator_function_declaration",
                         "class_declaration",
                         "abstract_class_declaration",
                         "interface_declaration",
                         "type_alias_declaration",
                         "enum_declaration",
                         "internal_module", "module"):
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                names.append(node_text(src, name_node))
        elif node.type in ("lexical_declaration",
                           "variable_declaration"):
            for child in node.children:
                if child.type != "variable_declarator":
                    continue
                name_node = child.child_by_field_name("name")
                if name_node is None:
                    continue
                stack = [name_node]
                while stack:
                    cur = stack.pop()
                    if cur.type == "identifier":
                        names.append(node_text(src, cur))
                    else:
                        stack.extend(cur.children)
        return names

    # Top-level import bindings, for import-then-export
    # facades: local name -> export-table entry denoting the
    # imported value itself.
    imports: dict[str, tuple] = {}
    for stmt in tree.root_node.children:
        if stmt.type != "import_statement":
            continue
        source = stmt.child_by_field_name("source")
        if source is None:
            continue
        spec = _js_specifier_base(
            node_text(src, source).strip("\"'"), rel_path)
        # Direct `type` child: `import type ...` (a default
        # import named `type` keeps it in the clause).
        stmt_type_only = any(c.type == "type"
                             for c in stmt.children)

        def record_import(local: str, entry: tuple,
                          type_only: bool = False) -> None:
            if type_only:
                # Facade over a type-only import exports no
                # value; a value binding of the same name
                # (duplicate import) is not demoted.
                if imports.get(local, ("type_only",))[0] \
                        == "type_only":
                    imports[local] = ("type_only",)
            else:
                imports[local] = entry if spec \
                    else ("external",)

        def find_imports(n: Any) -> None:
            if n.type == "named_imports":
                for sub in n.children:
                    if sub.type == "import_specifier":
                        idents = [node_text(src, c)
                                  for c in sub.children
                                  if c.type in ("identifier",
                                                "default")]
                        if idents:
                            record_import(
                                idents[-1],
                                ("reexport", spec[0], spec[1],
                                 idents[0]) if spec
                                else ("external",),
                                stmt_type_only or any(
                                    c.type == "type"
                                    for c in sub.children))
            elif n.type == "namespace_import":
                for sub in n.children:
                    if sub.type == "identifier":
                        record_import(
                            node_text(src, sub),
                            ("namespace", spec[0], spec[1])
                            if spec else ("external",),
                            stmt_type_only)
            elif n.type == "import_clause":
                for sub in n.children:
                    find_imports(sub)
                for sub in n.children:
                    if sub.type == "identifier":
                        record_import(
                            node_text(src, sub),
                            ("reexport", spec[0], spec[1],
                             "default")
                            if spec else ("external",),
                            stmt_type_only)
        for child in stmt.children:
            find_imports(child)

    def set_export(name: str, entry: tuple) -> None:
        # A name exported both as a type and as a value
        # (`export type {calc} from ...; export {calc};`,
        # either order) has a value export; the type-only
        # entry must not shadow it, nor be shadowed by a
        # later type-only entry.
        if entry[0] == "type_only" and \
                exports.get(name, ("type_only",))[0] \
                != "type_only":
            return
        exports[name] = entry

    def note_require_override(name: Any) -> None:
        # Node returns the "module.exports" ES export instead of the
        # namespace. Escaped export names may denote it, so do not
        # resolve require calls through a name we cannot decode.
        if name is not None and name.type == "string" and (
                node_text(src, name)[1:-1] == "module.exports" or
                "\\" in node_text(src, name)):
            set_export(_JS_REQUIRE_OVERRIDE, ("unknown",))

    for stmt in tree.root_node.children:
        if stmt.type != "export_statement":
            continue
        source = stmt.child_by_field_name("source")
        spec = None
        if source is not None:
            spec = _js_specifier_base(
                node_text(src, source).strip("\"'"), rel_path)
        is_default = any(c.type == "default"
                         for c in stmt.children)
        # `export type {..} from ..` / `export type {..}`:
        # direct `type` child.  `export type * from ..` and
        # `export type * as ns from ..` put the modifier in
        # an ERROR child in the TS grammar; both are
        # type-only.  (`export type Calc = ...` has no
        # direct `type` child — it is a declaration below.)
        stmt_type_only = any(
            c.type == "type" or (
                c.type == "ERROR" and any(
                    g.type == "type" for g in c.children))
            for c in stmt.children)
        clause = next((c for c in stmt.children
                       if c.type == "export_clause"), None)
        ns_export = next((c for c in stmt.children
                          if c.type == "namespace_export"), None)
        if ns_export is not None:
            if not stmt_type_only:
                note_require_override(next((c for c in ns_export.named_children
                                            if c.type == "string"), None))
            name_node = next(
                (c for c in ns_export.children
                 if c.type == "identifier"), None)
            if name_node is not None:
                set_export(node_text(src, name_node), (
                    ("type_only",) if stmt_type_only else
                    ("namespace", spec[0], spec[1])
                    if spec else ("external",)))
            continue
        if clause is not None:
            def record(original: str, exported: str,
                       type_only: bool) -> None:
                if type_only:
                    set_export(exported, ("type_only",))
                elif source is not None:
                    set_export(exported, (
                        ("reexport", spec[0], spec[1], original)
                        if spec else ("external",)))
                else:
                    set_export(exported, imports.get(
                        original, ("local", original)))

            def idents_of(nodes: list) -> list:
                return [node_text(src, c) for c in nodes
                        if c.type in ("identifier", "default")]

            # A binding actually named `type` is valid in an
            # export clause (`export {type} from ...`,
            # `export {type as t}`, a local `export {type}`,
            # an import-then-export facade), but the TS
            # grammar cannot parse it there: it errors in
            # shapes that must be recovered, or the name is
            # dropped / misread as a type-only modifier and
            # resolution falls back to a by-name guess.
            #   {type} / {calc, type}
            #     ERROR[type] clause child
            #   {type, calc} / {type, calc as c}
            #     specifier[type, ERROR[,], calc...] — two
            #     value specifiers, not a type-only calc
            #   {type, type calc}
            #     specifier[type, identifier ""] (zero-width
            #     missing name), then the type-only specifier
            #   {type as t} / {type as as}
            #     specifier[type, identifier "as"] followed
            #     by an ERROR[t] / ERROR[as] clause child
            #   {type as default} / {type as type}
            #     specifier[type, ERROR[as], default|type]
            # An `export type {...}` statement makes every
            # recovered specifier type-only, as usual.  The
            # ordinary modifier form {type calc} /
            # {type calc as c} is specifier[type, calc...].
            children = clause.children
            i = 0
            while i < len(children):
                sub = children[i]
                i += 1
                if sub.type == "ERROR":
                    if [c.type for c in sub.children] == ["type"]:
                        record("type", "type", stmt_type_only)
                    continue
                if sub.type != "export_specifier":
                    continue
                kids = sub.children
                if not stmt_type_only and not any(c.type == "type" for c in kids):
                    note_require_override(sub.child_by_field_name("alias")
                                          or sub.child_by_field_name("name"))
                if not kids or kids[0].type != "type":
                    idents = idents_of(kids)
                    if idents:
                        record(idents[0], idents[-1],
                               stmt_type_only)
                    continue
                rest = kids[1:]
                if rest and rest[0].type == "identifier" and \
                        node_text(src, rest[0]) == "":
                    record("type", "type", stmt_type_only)
                elif rest and rest[0].type == "ERROR" and \
                        [c.type for c in rest[0].children] == [","]:
                    record("type", "type", stmt_type_only)
                    idents = idents_of(rest[1:])
                    if idents:
                        record(idents[0], idents[-1],
                               stmt_type_only)
                elif len(rest) == 1 and \
                        rest[0].type == "identifier" and \
                        node_text(src, rest[0]) == "as" and \
                        i < len(children) and \
                        children[i].type == "ERROR" and \
                        len(children[i].children) == 1 and \
                        children[i].children[0].type in (
                            "identifier", "as"):
                    alias = node_text(
                        src, children[i].children[0])
                    i += 1  # consume the ERROR alias child
                    record("type", alias, stmt_type_only)
                elif rest and rest[0].type == "ERROR" and any(
                        node_text(src, g) == "as"
                        for g in rest[0].children):
                    idents = idents_of(rest[1:])
                    if idents:
                        record("type", idents[-1],
                               stmt_type_only)
                else:
                    # {type calc} / {type calc as c}: the
                    # leading `type` token is the modifier.
                    idents = idents_of(rest)
                    if idents:
                        record(idents[0], idents[-1], True)
            continue
        if source is not None:
            # export * from "..." (or export type * ...)
            if spec:
                (type_stars if stmt_type_only
                 else stars).append(spec)
            continue
        decl = next((c for c in stmt.children if c.type in (
            "function_declaration",
            "generator_function_declaration", "class_declaration",
            "abstract_class_declaration", "class",
            "lexical_declaration", "variable_declaration",
            "interface_declaration", "type_alias_declaration",
            "enum_declaration", "internal_module", "module",
            "arrow_function", "function_expression",
            "generator_function", "identifier",
            "member_expression")), None)
        if is_default:
            if decl is None:
                exports["default"] = ("unknown",)
            elif decl.type == "identifier":
                name = node_text(src, decl)
                exports["default"] = imports.get(
                    name, ("local", name))
            elif decl.type == "member_expression":
                text = node_text(src, decl)
                head, _, rest = text.partition(".")
                entry = imports.get(head)
                if entry is None:
                    exports["default"] = ("local", text)
                elif entry[0] == "namespace":
                    exports["default"] = (
                        "reexport", entry[1], entry[2], rest)
                elif entry[0] == "reexport":
                    exports["default"] = (
                        "reexport", entry[1], entry[2],
                        entry[3] + "." + rest)
                else:
                    exports["default"] = entry
            elif decl.type in ("interface_declaration",
                               "type_alias_declaration"):
                # `export default interface calc {}` exports
                # a type only; a same-named local function is
                # not the default value.
                exports["default"] = ("type_only",)
            else:
                names = decl_names(decl)
                exports["default"] = (
                    "local", names[0] if names else "default")
        elif decl is not None:
            # `export type calc = ...` / `export interface
            # calc {}` export a type only: the entry shadows
            # the by-name fallback, so a same-named
            # non-exported local function is never edged to
            # through it (directly or via an `export *`
            # barrel).  A merged value export of the same
            # name (`export interface calc {}` plus
            # `export function calc() {}`, either order)
            # still wins via set_export.
            type_decl = decl.type in (
                "interface_declaration",
                "type_alias_declaration")
            for name in decl_names(decl):
                set_export(name, ("type_only",) if type_decl
                           else ("local", name))
    return exports, stars, type_stars, _js_commonjs_exports(
        src, tree.root_node, rel_path)


def _js_package_type(manifest: Path) -> str:
    """Classify a package boundary without following manifest links."""
    try:
        st = manifest.lstat()
        if not stat.S_ISREG(st.st_mode):
            return "opaque"

        def open_regular(path, flags):
            return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0)
                           | getattr(os, "O_NONBLOCK", 0))

        def invalid_constant(token):
            raise ValueError(token)  # NaN and Infinity are not JSON numbers.

        with open(manifest, encoding="utf-8", opener=open_regular) as fh:
            if not os.path.samestat(st, os.fstat(fh.fileno())):
                return "unreadable"

            package = json.load(fh, parse_constant=invalid_constant)
    except OSError:
        return "unreadable"
    except (ValueError, RecursionError):
        return "unknown"
    if not isinstance(package, dict):
        return "unknown"
    mode = package.get("type", "commonjs")
    return mode if mode in ("commonjs", "module") else "unknown"


def resolve_js_import_edges(edges: list, symbols_set: set,
                            files_set: set, project_dir: str,
                            package_types: Optional[dict] = None,
                            source_links: Optional[set] = None) -> tuple:
    """Resolve `__js_import__::` placeholders against the project.

    Extraction cannot know which file an extensionless
    specifier means, which symbol a default import denotes, or
    where a re-exported name ultimately lives, so it emits a
    placeholder carrying (specifier base, explicit?, exported
    name, member path, required member kind, raw spelling).
    Here: explicit specifiers name exactly one file;
    extensionless ones resolve only when exactly one eligible
    candidate file is indexed (several is ambiguous_symbol,
    none is missing_module — no bundler precedence is
    emulated).  The name is then followed through the target
    file's export table (default, alias, re-export and
    `export *` chains, cycle-guarded; an explicit export beats
    a star re-export, and two star sources exporting the same
    name to different symbols is ambiguous_symbol, as is
    ambiguity inside a star chain — never swallowed into a
    by-name guess).  Resolution is memoized per
    (file, name, member) so `export *` diamonds stay linear,
    with a work cap and an explicit chain-depth cap (100
    nested export-table hops) degrading to ambiguous_symbol
    — a deeper chain is never followed into interpreter-stack
    exhaustion and never resolved to an intermediate file's
    same-named local.  A target file whose export table
    cannot be read (unreadable, or resolving outside the
    root) is likewise ambiguous_symbol: the by-name fallback
    applies only when a table was read and does not export
    the name, never when no table could be read.  A
    type-only export (`export type {calc} from ...`,
    `export {type calc}`, local `export type {calc}`,
    `export type * from ...`, a facade over a type-only
    import, a declaration export `export type calc = ...`
    / `export interface calc {}` — including through an
    `export *` barrel, and in a `.js` file, which is parsed
    as TypeScript when it uses TS syntax) exports no value:
    a call through it is
    missing_symbol with the call-site spelling as raw
    target, so it never edges to the denoted symbol and
    never promotes if a same-named value symbol appears.
    A member call is handed to the member-kind pass as a
    `__js_member__::` placeholder; anything unresolvable
    becomes an __unresolved__ candidate with its reason, never
    a guessed edge.  Returns (edges, resolved_count).
    """
    cache: dict[str, Optional[tuple]] = {}

    def exports_of(target_file: str) -> Optional[tuple]:
        if target_file in cache:
            return cache[target_file]
        result: Optional[tuple] = None
        full = os.path.join(project_dir,
                            target_file.replace("/", os.sep))
        if _within_root(Path(project_dir).expanduser().resolve(),
                        Path(full)) and os.path.isfile(full):
            try:
                with open(full, encoding="utf-8",
                          errors="replace") as fh:
                    result = _js_exports(fh.read(), target_file)
            except OSError:
                result = None
        cache[target_file] = result
        return result

    def commonjs_allowed(target_file: str) -> bool:
        # The nearest package.json in the indexed project controls the
        # module format. An explicitly ES module or unreadable manifest
        # cannot establish a CommonJS wrapper.
        if source_links and Path(target_file).as_posix() in source_links:
            return False
        suffix = Path(target_file).suffix.lower()
        if suffix == ".cjs":
            return True
        if suffix == ".mjs":
            return False
        directory = Path(target_file).parent
        for parent in (directory, *directory.parents):
            key = parent.as_posix()
            if key in (package_types or {}):
                return package_types[key] == "commonjs"
        return True

    def pick_file(base: str, explicit: bool) -> tuple:
        """(file or None, reason or None) for a specifier."""
        eligible = [f for f in _js_candidate_files(base, explicit)
                    if f in files_set]
        if len(eligible) == 1:
            return eligible[0], None
        if len(eligible) > 1:
            return None, "ambiguous_symbol"
        return None, "missing_module"

    kinds_cache: dict[str, Optional[dict]] = {}

    def kinds_of(target_file: str) -> Optional[dict]:
        if target_file in kinds_cache:
            return kinds_cache[target_file]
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
                extract_js_ts(
                    code, target_file,
                    detect_language(target_file) or "javascript")
                kinds = _JS_MEMBER_KINDS.get(target_file, {})
        kinds_cache[target_file] = kinds
        return kinds

    def dotted_member_target(target_file: str,
                             qualified: str) -> tuple:
        """(qualified name or None, reason or None).

        `export default A.calc` denotes a value only when calc
        is a static member of A (or A is not a known class
        generation at all, e.g. a namespace): an instance
        method is not a property of the class, so naming it
        is missing_symbol, never an edge to A.calc.  A static
        member of an alias generation targets the real class.
        An unreadable member-kind table is ambiguous_symbol,
        not a pass-through to an unchecked edge.
        """
        parent, _, last = qualified.rpartition(".")
        kinds = kinds_of(target_file)
        if kinds is None:
            return None, "ambiguous_symbol"
        if parent not in kinds:
            return qualified, None
        generation = kinds[parent]
        if generation is None:
            return None, "missing_symbol"
        if last in generation[0]:
            return f"{generation[2]}.{last}", None
        if last in generation[1]:
            return None, "missing_symbol"
        return qualified, None

    # Memoized by (file, name, member): an `export *` diamond
    # otherwise re-resolves shared subtrees exponentially.
    # A result computed through a cycle cut (or the work or
    # depth cap) is tainted — it depended on the visiting
    # set — and is never memoized, so a later direct
    # resolution of the same name is not poisoned by an
    # earlier cyclic/deep context.
    memo: dict[tuple, tuple] = {}
    visiting: set = set()
    budget = [100_000]
    # Explicit chain-depth cap, far below interpreter-stack
    # exhaustion (each hop is several frames, and indexing
    # already runs deep): a re-export/star/namespace chain
    # longer than this is ambiguous_symbol, never a
    # RecursionError swallowed somewhere into a by-name
    # edge to an intermediate file's local symbol.
    max_depth = 100

    def resolve_name(target_file: str, name: str,
                     member: Optional[str]) -> tuple:
        """(target ID or None, reason or None, proven export?,
        member-kind check applies?, tainted?, no-promote?).

        Proven means an export table actually denotes the
        name (local/re-export/star chain), as opposed to the
        by-name fallback — star resolution only counts proven
        exports, or every star source would claim every name.
        Kind-applies is False when the member path was consumed
        by a namespace re-export naming a plain function
        (`ns.calc()`), so the extraction-time static guess
        must not demote it in the member-kind pass.
        No-promote marks a verdict (type-only export) whose
        unresolved row must keep the call-site spelling as
        raw target, so stored-edge promotion can never turn
        it into an edge when a same-named symbol appears.
        """
        key = (target_file, name, member)
        if key in memo:
            return memo[key]
        if key in visiting:
            return (None, "missing_symbol", False, False,
                    True, False)
        if len(visiting) >= max_depth or budget[0] <= 0:
            return (None, "ambiguous_symbol", True, False,
                    True, False)
        budget[0] -= 1
        visiting.add(key)
        try:
            result = compute_name(target_file, name, member)
        finally:
            visiting.discard(key)
        if not result[4]:
            memo[key] = result
        return result

    def compute_name(target_file: str, name: str,
                     member: Optional[str]) -> tuple:
        table = exports_of(target_file)
        suffix = f".{member}" if member else ""
        if table is None:
            # Indexed but its export table cannot be read
            # (unreadable, vanished, or resolving outside
            # the root): ambiguous, and never edge-eligible
            # by name — a same-named local in that file is
            # not evidence this import denotes it.  Proven,
            # so a star source in this state counts as a
            # verdict instead of being swallowed into the
            # star file's by-name fallback.
            return (None, "ambiguous_symbol", True, False,
                    False, False)
        exports, stars, type_stars, _commonjs = table
        entry = exports.get(name)
        if entry is not None:
            if entry[0] == "local":
                qualified = entry[1]
                if "." in qualified and not member:
                    checked, reason = dotted_member_target(
                        target_file, qualified)
                    if checked is None:
                        return (None, reason, True, False,
                                False, False)
                    qualified = checked
                return (f"{target_file}::{qualified}{suffix}",
                        None, True, bool(member), False, False)
            if entry[0] == "external":
                return (None, "external", True, False, False,
                        False)
            if entry[0] == "type_only":
                # Exported in type space only: no value.
                return (None, "missing_symbol", True, False,
                        False, True)
            if entry[0] == "unknown":
                return (None, "missing_symbol", True, False,
                        False, False)
            if entry[0] == "namespace":
                if not member:
                    return (None, "missing_symbol", True,
                            False, False, False)
                head, _, rest = member.partition(".")
                nxt, reason = pick_file(entry[1], entry[2])
                if nxt is None:
                    return (None, reason, True, False, False,
                            False)
                return resolve_name(nxt, head, rest or None)
            # reexport
            nxt, reason = pick_file(entry[1], entry[2])
            if nxt is None:
                return (None, reason, True, False, False,
                        False)
            return resolve_name(nxt, entry[3], member)
        if name == "default":
            # No default export: never guess by alias.
            return (None, "missing_symbol", False, False,
                    False, False)
        if stars:
            found: dict[str, bool] = {}
            proven_reasons: list = []
            tainted = False
            for base, explicit in stars:
                nxt, reason = pick_file(base, explicit)
                if nxt is None:
                    # An ambiguous star source (several eligible
                    # extensionless files) could export the
                    # name: ambiguity, never swallowed.  A
                    # missing source keeps the by-name fallback
                    # below (documented CommonJS interop).
                    if reason == "ambiguous_symbol":
                        proven_reasons.append((reason, False))
                    continue
                target, reason, proven, kind_applies, sub, \
                    no_promote = resolve_name(nxt, name, member)
                tainted = tainted or sub
                if not proven:
                    continue
                if target is not None:
                    found[target] = kind_applies
                elif reason is not None:
                    proven_reasons.append((reason, no_promote))
            reasons = [r for r, _np in proven_reasons]
            if len(found) > 1 or (
                    found and proven_reasons) or \
                    "ambiguous_symbol" in reasons or \
                    len(set(reasons)) > 1:
                return (None, "ambiguous_symbol", True,
                        False, tainted, False)
            if len(found) == 1:
                target = next(iter(found))
                return (target, None, True, found[target],
                        tainted, False)
            if proven_reasons:
                # A star source provably exports the name but
                # it is unaddressable/external/type-only:
                # that verdict, not a by-name edge to an
                # unexported local.
                return (None, proven_reasons[0][0], True,
                        False, tainted,
                        all(np for _r, np in proven_reasons))
        if type_stars:
            # `export type * from ...`: a name a type-star
            # source provably exports is type-only here and
            # shadows the by-name fallback below.  A value
            # star verdict above already returned, so a
            # merged type+value name still resolves to the
            # value.  A missing type-star source keeps the
            # documented by-name fallback, like a missing
            # value star.
            tainted = False
            for base, explicit in type_stars:
                nxt, reason = pick_file(base, explicit)
                if nxt is None:
                    if reason == "ambiguous_symbol":
                        return (None, "ambiguous_symbol",
                                True, False, tainted, False)
                    continue
                _target, _reason, proven, _ka, sub, _np = \
                    resolve_name(nxt, name, member)
                tainted = tainted or sub
                if proven and _reason == "ambiguous_symbol":
                    return (None, "ambiguous_symbol", True,
                            False, tainted, False)
                if proven:
                    return (None, "missing_symbol", True,
                            False, tainted, True)
        if "." in name and not member:
            # Dotted re-export original (`export default
            # W.send` through an imported class): same
            # member-kind check as a local dotted export.
            checked, reason = dotted_member_target(
                target_file, name)
            if checked is None:
                return (None, reason, True, False, False,
                        False)
            return (f"{target_file}::{checked}", None,
                    False, False, False, False)
        # Not exported: resolve by name when the symbol
        # exists — see _js_exports.  Existence validation
        # at insert decides edge vs missing_symbol.
        return (f"{target_file}::{name}{suffix}", None,
                False, bool(member), False, False)

    out: list = []
    resolved = 0
    for edge in edges:
        frm, to, kind = edge[0], edge[1], edge[2]
        rest = tuple(edge[3:])
        if not to.startswith("__js_import__::"):
            out.append(edge)
            continue
        try:
            spec = json.loads(to[len("__js_import__::"):])
        except ValueError:
            spec = {}
        if not isinstance(spec, dict) or not isinstance(
                spec.get("base"), str) or not isinstance(
                spec.get("name"), str):
            out.append((frm, _unresolved_target(
                str(to), "missing_symbol"), kind) + rest)
            continue
        base, name = spec["base"], spec["name"]
        explicit = bool(spec.get("explicit"))
        member = spec.get("member") \
            if isinstance(spec.get("member"), str) else None
        required = spec.get("kind")
        raw = spec.get("raw") if isinstance(
            spec.get("raw"), str) else None
        qualified_guess = name + (f".{member}" if member else "")
        target_file, reason = pick_file(base, explicit)
        if spec.get("require") and target_file and target_file.startswith(base + "/"):
            # A package manifest may select an entry other than index.js.
            target_file, reason = None, "missing_module"
        target = None
        kind_applies = bool(member)
        no_promote = False
        if target_file is not None:
            try:
                table = exports_of(target_file) if spec.get("require") else None
                cjs = table[3] if table is not None else None
                if cjs is not None:
                    entry = cjs.get(name)
                    if (entry is not None and not member
                            and not spec.get("commonjs_unsafe")
                            and commonjs_allowed(target_file)
                            and commonjs_allowed(rest[0] if rest else frm.rpartition("::")[0])
                            and (required == "base"
                                 or (entry[1] == "class") == (required == "construct"))):
                        target, reason = f"{target_file}::{entry[0]}", None
                    else:
                        reason = "missing_symbol"
                elif name == _JS_REQUIRE_DIRECT or required == "construct":
                    reason = "missing_symbol"
                else:
                    target, reason, _proven, kind_applies, _t, \
                        no_promote = resolve_name(
                            target_file, name, member)
                    if spec.get("require") and target is not None:
                        if not _proven:
                            target, reason = None, "missing_symbol"
                        elif resolve_name(target_file, _JS_REQUIRE_OVERRIDE, None)[2]:
                            target, reason = None, "unknown_receiver"
            except RecursionError:
                # Backstop only (the depth cap should fire
                # first): a chain deeper than the interpreter
                # stack is ambiguous, never a crashed index
                # and never a swallowed by-name edge.
                target, reason = None, "ambiguous_symbol"
        if target is None:
            # Raw form: the concrete candidate ID when the
            # specifier was explicit (so a later-created file
            # promotes it), the extensionless base otherwise
            # (dependency invalidation re-extracts the importer
            # when a candidate appears/disappears, and a base
            # raw can never promote by name coincidence).
            raw_target = raw if reason in (
                "external",) and raw else \
                f"{base}::{qualified_guess}"
            if spec.get("require") or no_promote or (
                    reason == "missing_symbol" and required) or \
                    (reason in ("missing_module",
                                "missing_symbol", "external")
                     and raw_target in symbols_set):
                # Keep the call-site spelling, like the
                # member pass: a type-only verdict must
                # never promote when a same-named value
                # symbol appears, a wrong-kind/missing
                # member verdict names no symbol, and a
                # missing verdict whose concrete candidate
                # already exists has proven that symbol is
                # NOT the target (e.g. a re-export from a
                # missing module beside a same-named local)
                # — a concrete raw would promote straight
                # back into the fabricated edge.
                raw_target = raw or qualified_guess
            # Candidate provenance only when the raw kept the
            # concrete explicit-specifier candidate form (not
            # munged back to the call-site spelling above, and
            # not an extensionless base that could coincide
            # with a symbol ID by spelling).
            out.append((frm, _unresolved_target(
                raw_target, reason or "missing_symbol",
                promotable=(
                    raw_target == f"{base}::{qualified_guess}"
                    and base.endswith(JS_EXTENSIONS))),
                kind) + rest)
            continue
        resolved += 1
        if required in ("static", "instance") and kind_applies:
            out.append((frm, "__js_member__::" + json.dumps(
                {"target": target, "kind": required,
                 "raw": raw or target},
                separators=(",", ":")), kind) + rest)
        else:
            out.append((frm, target, kind) + rest)
    return out, resolved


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
    classification there.  An unreadable member-kind table
    for a target symbol that exists is ambiguous_symbol,
    never an unchecked pass-through edge.
    Returns (edges, demoted).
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
            if kinds is None and target in symbols_set:
                out.append((frm, _unresolved_target(
                    raw, "ambiguous_symbol"), kind)
                    + tuple(edge[3:]))
                demoted += 1
                continue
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


def _js_syntax_specifiers(code: str, rel_path: str) -> list:
    """Module specifiers in JS/TS source, from the syntax tree.

    Import statements (including side-effect and type-only),
    export-from re-exports (named, star, namespace, type-only),
    `import x = require(...)`, literal `require(...)` calls, and
    literal dynamic `import(...)` calls.  Reading the tree —
    never a regex over the text — means a comment between
    `from` and the specifier (`export {calc} from /*c*/
    "./core.js"`), or any other legal trivia, cannot hide a
    dependency, and a specifier-shaped string or comment cannot
    invent one.  Specifiers are returned raw (quotes stripped,
    matching how the resolver reads them); mapping them to
    candidate files is _js_specifier_base/_js_candidate_files,
    shared with resolution.
    """
    ext = Path(rel_path).suffix.lower()
    if ext not in JS_EXTENSIONS:
        ext = ".js"
    src = code.encode("utf-8")
    tree = _parse_js_ts(src, ext)
    if tree is None:
        return []
    specifiers: list = []

    def literal(node: Any) -> Optional[str]:
        if node is None or node.type != "string":
            return None
        text = node_text(src, node)
        if len(text) >= 2 and text[0] in ('"', "'") and \
                text[-1] == text[0]:
            return text[1:-1]
        return None

    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in ("import_statement", "export_statement",
                         "import_require_clause"):
            spec = literal(node.child_by_field_name("source"))
            if spec is not None:
                specifiers.append(spec)
        elif node.type == "call_expression":
            fn = node.child_by_field_name("function")
            is_require = fn is not None and \
                fn.type == "identifier" and \
                node_text(src, fn) == "require"
            is_dynamic_import = fn is not None and \
                fn.type == "import"
            if is_require or is_dynamic_import:
                args = node.child_by_field_name("arguments")
                if args is not None:
                    named = [c for c in args.named_children
                             if c.type != "comment"]
                    if named:
                        spec = literal(named[0])
                        if spec is not None:
                            specifiers.append(spec)
        stack.extend(node.children)
    return specifiers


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
        try:
            tree = ast.parse(code)
        except (SyntaxError, ValueError):
            _REEXPORTS[rel_path] = {}
            return deps
        # Dependency discovery is broad (every import anywhere
        # can affect this file's own edges), but the re-export
        # table is module-level only: an import inside a
        # function/class/lambda binds a local name, not a
        # module attribute another file can import (G10).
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
                    # `from pkg import sub` may bind pkg/sub.py.
                    if target_file.endswith(".py"):
                        base = (posixpath.dirname(target_file)
                                if posixpath.basename(target_file) == "__init__.py"
                                else target_file[:-3])
                        add_py_module(posixpath.join(base, alias.name + ".py"))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    for i in range(1, len(parts) + 1):
                        add_py_module(
                            dotted_to_file(".".join(parts[:i])))

        # Module-level bindings only (G10), with conditional
        # imports ambiguous rather than last-branch-wins:
        # see _module_binding_state().
        _REEXPORTS[rel_path] = _python_bindings(tree, rel_posix)
        return deps
    if lang == "rust":
        _symbols, edges = extract_rust(code, rel_path)
        needs_membership = False
        for frm, to, _kind in edges:
            targets = [to]
            if to.startswith("__rust_glob__::"):
                # Adding a second definition can invalidate a unique edge.
                _, sources = json.loads(to[len("__rust_glob__::"):])
                targets = [file for files, _ in sources for file in files]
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
        # Sibling-package resolution: any file in this file's
        # own package directory can add/remove/rename a
        # declaration this file's bare or known-type calls
        # resolve through (root package: ".").
        own_dir = posixpath.dirname(rel_posix)
        deps.add(own_dir + "/" if own_dir else ".")
        _symbols, edges = extract_go(code, rel_path)
        for _frm, to, _kind in edges:
            if to.startswith(UNRESOLVED_PREFIX) \
                    or to.startswith("__go_sibling__::"):
                continue
            if to.startswith("__go_import__::"):
                try:
                    spec = json.loads(
                        to[len("__go_import__::"):])
                except ValueError:
                    spec = {}
                import_path = spec.get("path") \
                    if isinstance(spec, dict) else None
                if not isinstance(import_path, str):
                    continue
            else:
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
            if to.startswith("__js_import__::"):
                # Import resolution reads the target file's
                # export table and enumerates extensionless
                # candidates, so a change to any candidate
                # (created, deleted, renamed export, kind
                # change) re-resolves this file — including
                # import_map imports the specifier scan below
                # cannot see.
                try:
                    spec = json.loads(
                        to[len("__js_import__::"):])
                except ValueError:
                    spec = {}
                if isinstance(spec, dict) and isinstance(
                        spec.get("base"), str):
                    for cand in _js_candidate_files(
                            spec["base"],
                            bool(spec.get("explicit"))):
                        if cand != rel_posix:
                            deps.add(cand)
                continue
            target_file = to.partition("::")[0]
            if target_file != rel_posix:
                deps.add(target_file)
        # Import/re-export specifiers with no call edge still make
        # this file's resolution depend on the target file (a
        # re-export facade has no edge of its own, but its
        # importers resolve through it).  Specifiers come from
        # the syntax tree, so comment-separated forms
        # (`export {calc} from /*c*/ "./core.js"`) are found
        # exactly like plain ones, and candidate files use the
        # same specifier model as resolution (explicit vs
        # extensionless, import map included).
        for specifier in _js_syntax_specifiers(code, rel_path):
            resolved = _js_specifier_base(specifier, rel_path)
            if resolved is None:
                continue  # bare/external specifier: no local file
            base, explicit = resolved
            for cand in _js_candidate_files(base, explicit):
                if cand != rel_posix and \
                        not cand.startswith("../"):
                    deps.add(cand)
        return deps
    return deps


def _revalidate_stored_edges(cur) -> tuple:
    """Demote dangling stored edges; promote newly-resolved ones.

    Runs inside the indexing transaction after new rows are
    inserted, before commit (the deferred endpoint FKs are the
    backstop).  An edge whose endpoint was deleted/renamed in
    another file is demoted to unresolved_edges with its owner
    preserved — deleting/reindexing one file never silently
    destroys another file's facts.  An unresolved row is promoted
    back to an edge only when it is eligible on all three counts:
    reason missing_module/missing_symbol, candidate provenance
    (promotable truthy, normally stored as 1: the raw_target was
    emitted as a concrete candidate symbol ID, not a spelling),
    and that exact symbol (in the file its ID names) plus from_id
    now exist — so a target appearing later resolves even when
    dependency
    invalidation did not re-extract the owner, while an
    external/ambiguous/unknown_receiver/incomplete_index row
    never promotes by raw-spelling coincidence with a symbol ID.
    Returns (demoted, promoted).
    """
    symbol_files = {r[0]: r[1] for r in cur.execute(
        "SELECT id, file FROM symbols")}
    symbols_set = set(symbol_files)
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
        # A demoted edge re-entering unresolved may meet an
        # existing non-promotable row with the same key; the
        # demotion is candidate provenance, so merge by OR
        # instead of INSERT OR IGNORE keeping promotable=0.
        cur.execute(
            "INSERT INTO unresolved_edges "
            "(from_id, raw_target, kind, reason, owner_file, "
            "promotable) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(from_id, raw_target, kind, reason, "
            "owner_file) DO UPDATE SET promotable = "
            "MAX(promotable, excluded.promotable)", row)
        cur.execute(
            "DELETE FROM edges WHERE from_id = ? AND to_id = ? "
            "AND kind = ? AND owner_file = ?", (frm, to, kind, owner))
        demoted += 1
    promoted = 0
    for frm, raw, kind, reason, owner, promotable in cur.execute(
            "SELECT from_id, raw_target, kind, reason, owner_file, "
            "promotable FROM unresolved_edges").fetchall():
        if reason not in _PROMOTABLE_REASONS or not promotable:
            continue
        if frm in symbols_set and raw in symbols_set and \
                symbol_files[raw] == raw.partition("::")[0] and \
                raw.partition("::")[0] in files_set:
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
    (ID/resolver version, project root, or config fingerprint)
    and the rebuild must go through the atomic temp-DB path in
    index_project()."""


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
    # Resolution also depends on go.mod (Go package mapping), the
    # import map and package.json module types. Changes can stale
    # stored edges invisibly to per-file invalidation.
    # An unreadable go.mod is not an absent go.mod: it gets its
    # own fingerprint (so a later readable go.mod forces a clean
    # re-resolve) and is reported in result["failed"] with
    # complete=False, with Go cross-package references unresolved rather
    # than suffix-guessed (see resolve_go_edges).
    _go_mod_text, _go_mod_failed = _read_go_mod(project_dir)
    # Files that could not be read/stat'd this run.  Their previously
    # indexed rows are preserved (never purged on a failed read) and
    # they are surfaced in result["failed"] / result["complete"].
    failed_reads: list[str] = ["go.mod"] if _go_mod_failed else []
    walk_errors: list[str] = []
    py_files: list[str] = []
    package_types: dict[str, str] = {}
    source_links: set[str] = set()
    # Symlink policy (documented in docs/how-it-works.md):
    # directory symlinks are never followed; a file symlink whose
    # target resolves inside the project root is indexed under the
    # link's path; a file symlink resolving outside the root is
    # neither indexed nor read, and is reported in
    # result["skipped_outside_root"] (not as a read failure — the
    # graph is complete for the project as defined by its root).
    skipped_outside_root: list[str] = []
    root_resolved = Path(project_dir).resolve()
    git_files = _git_visible_paths(project_dir)
    # Which boundary built this graph, derived from the same
    # listing that drives the walk (never re-queried, so it cannot
    # disagree with the graph).  An empty repository returns an
    # empty set and is still "git" mode.
    git_boundary = "git" if git_files is not None else "fallback"
    git_dirs = (_git_visible_directories(git_files)
                if git_files is not None else None)
    for root, dirs, files in os.walk(
            project_dir,
            onerror=lambda e: walk_errors.append(e.filename or str(e))):
        rel_root = Path(root).relative_to(root_resolved).as_posix()
        package_rel = (rel_root + "/package.json"
                       if rel_root != "." else "package.json")
        if ("package.json" in files or "package.json" in dirs) and (
                git_files is None or package_rel in git_files):
            package_types[rel_root] = _js_package_type(
                Path(root) / "package.json")
        dirs[:] = [
            d for d in dirs
            if not d.startswith(".")
            and d not in ("__pycache__", "node_modules", "venv", ".venv")
            and not _is_python_venv_dir(os.path.join(root, d))
            and not os.path.islink(os.path.join(root, d))
            and (git_dirs is None or
                 ((rel_root + "/" + d) if rel_root != "." else d)
                 in git_dirs)
        ]
        for f in files:
            if Path(f).suffix.lower() in SUPPORTED_EXTENSIONS:
                full = os.path.join(root, f)
                rel = Path(full).relative_to(root_resolved).as_posix()
                if git_files is not None and rel not in git_files:
                    continue
                if not _within_root(root_resolved, Path(full)):
                    skipped_outside_root.append(
                        os.path.relpath(full, project_dir))
                    continue
                if Path(f).suffix.lower() in JS_EXTENSIONS and os.path.islink(full):
                    source_links.add(rel)
                py_files.append(full)

    # Include the nearest-package map, so adding, editing or deleting
    # a manifest can never leave previous CommonJS edges in the graph.
    config_fingerprint = hashlib.sha256(json.dumps(
        [_IMPORT_MAP,
         "\0go.mod-unreadable" if _go_mod_failed
         else (_go_mod_text or ""), package_types, sorted(source_links)],
        sort_keys=True).encode()).hexdigest()

    meta: dict[str, str] = {}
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
        #   * Resolver version: extraction/resolution semantics
        #     changed since this DB was built (or it predates the
        #     marker), so stored edges/deps may be stale invisibly.
        # The extra keys feed the no-op gate below (completeness,
        # generation, recorded boundary); the guards use only the
        # first four.
        meta = dict(cur.execute(
            "SELECT key, value FROM meta WHERE key IN "
            "('id_version', 'resolver_version', 'project_root', "
            "'config_fingerprint', 'git_boundary', "
            "'index_generation', 'index_complete', 'index_failed', "
            "'indexed_at')"
        ).fetchall())
        has_symbols = cur.execute(
            "SELECT COUNT(*) FROM symbols").fetchone()[0] > 0
        if has_symbols and (
                meta.get("id_version") != ID_VERSION
                or meta.get("resolver_version") != RESOLVER_VERSION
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
        cur.execute("SELECT path, mtime, hash, size FROM files")
        existing = {r[0]: (r[1], r[2], r[3]) for r in cur.fetchall()}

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
    # (mtime, size, rel) for hash-equal files whose stored stat
    # drifted (touch, checkout, legacy NULL mtime): the graph is
    # unchanged, but the files row is refreshed on publish so the
    # stored stat never stays stale (or NULL) forever.
    stat_drift: list[tuple] = []
    for full in py_files:
        rel = os.path.relpath(full, project_dir)
        try:
            st = os.stat(full)
        except OSError:
            # Vanished/unreadable between walk and stat: preserve any
            # previously indexed rows, report, move on.
            failed_reads.append(rel)
            continue
        if rel in existing and not force:
            # Neither mtime nor size is proof of unchanged content
            # (git checkout, touch -r, same-size edit with a
            # preserved mtime), and a changed mtime is not proof of
            # changed content either (touch): always verify against
            # the stored hash, whatever the stat says.
            try:
                code = open(full, "r", errors="replace").read()
            except OSError:
                failed_reads.append(rel)
                continue
            file_hash = hashlib.md5(code.encode("utf-8", errors="replace")).hexdigest()
            if existing[rel][1] is not None and file_hash == existing[rel][1]:
                if existing[rel][0] != st.st_mtime \
                        or existing[rel][2] != st.st_size:
                    stat_drift.append((st.st_mtime, st.st_size, rel))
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

    # No-op short-circuit: every current file hash-verified equal
    # to its stored row, nothing deleted, nothing failed to read,
    # and the stored markers are exactly current — same ID/resolver
    # versions, root and config fingerprint, persisted complete
    # with no failures, a well-shaped stored generation, FTS rows
    # exactly matching symbols (rowid plus name/file/kind, checked
    # in both directions, so same-count FTS corruption is still
    # desync), and stored edges that revalidation would leave
    # untouched (no dangling edge, no promotable unresolved row
    # whose target now exists — a crafted or legacy DB can hold
    # either even when every file is unchanged).  The promotable
    # predicate mirrors revalidation's Python truthiness
    # (`not promotable`: NULL/0 skip, any nonzero promotes), and
    # the target-file expression mirrors str.partition("::")[0]
    # (the whole string when there is no "::").
    # "Exactly current" is a claim about those markers and checks,
    # not forgery-proofing: the stored generation is shape-checked
    # only and, with the other meta markers, is trusted as stored
    # rather than recomputed against the graph (recomputing it
    # would hash every stored row and defeat the short-circuit),
    # so a crafted or corrupt DB whose generation/meta do not
    # match its graph can still no-op and keep echoing them.
    # `--force` is the repair for a DB not trusted that far: it
    # rebuilds the graph and re-stamps the metadata.  Within that
    # trust, the stored graph is taken to be the graph this run
    # would publish, so skip staging, resolution, edge
    # revalidation, the FTS rebuild and the generation hash;
    # publish only metadata (fresh indexed_at, the current git
    # boundary — provenance, not a gate condition, so a
    # git/fallback flip is still a no-op — any deps/reexports
    # backfill, and stat drift) in one transaction and return the
    # stored generation unchanged, so show/explore cursors stay
    # valid.  Anything less exact — a deleted/renamed/newly-ignored
    # file, a failed read or walk, a config/resolver/ID change, a
    # legacy DB missing a marker, FTS desync, an incomplete index
    # becoming complete, an empty project not yet stamped — falls
    # through to the full path below, which repairs and re-stamps
    # it.
    if (not force and not to_reindex and not deleted_paths
            and not failed_reads
            and meta.get("id_version") == ID_VERSION
            and meta.get("resolver_version") == RESOLVER_VERSION
            and meta.get("project_root") == project_dir
            and meta.get("config_fingerprint") == config_fingerprint
            and meta.get("index_complete") == "1"
            and meta.get("index_failed") == "[]"
            and (stored_generation := _index_generation(conn))
            is not None
            and not cur.execute(
                "SELECT EXISTS(SELECT 1 FROM symbols s "
                "LEFT JOIN symbols_fts f ON f.rowid = s.rowid "
                "WHERE f.rowid IS NULL "
                "OR f.name IS NOT s.name "
                "OR f.file IS NOT s.file "
                "OR f.kind IS NOT s.kind)").fetchone()[0]
            and not cur.execute(
                "SELECT EXISTS(SELECT 1 FROM symbols_fts f "
                "LEFT JOIN symbols s ON s.rowid = f.rowid "
                "WHERE s.rowid IS NULL "
                "OR f.name IS NOT s.name "
                "OR f.file IS NOT s.file "
                "OR f.kind IS NOT s.kind)").fetchone()[0]
            and not cur.execute(
                "SELECT EXISTS(SELECT 1 FROM edges e "
                "LEFT JOIN symbols f ON f.id = e.from_id "
                "LEFT JOIN symbols t ON t.id = e.to_id "
                "WHERE f.id IS NULL OR t.id IS NULL)").fetchone()[0]
            and not cur.execute(
                "SELECT EXISTS(SELECT 1 FROM unresolved_edges u "
                "JOIN symbols f ON f.id = u.from_id "
                "JOIN symbols t ON t.id = u.raw_target "
                "JOIN files tf ON tf.path = t.file "
                "WHERE u.promotable IS NOT NULL "
                "AND u.promotable <> 0 "
                "AND u.reason IN (?, ?) "
                "AND t.file = CASE "
                "WHEN instr(u.raw_target, '::') > 0 "
                "THEN substr(u.raw_target, 1, "
                "instr(u.raw_target, '::') - 1) "
                "ELSE u.raw_target END)",
                _PROMOTABLE_REASONS).fetchone()[0]):
        unresolved_total = cur.execute(
            "SELECT COUNT(*) FROM unresolved_edges").fetchone()[0]
        indexed_at = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        cur.executemany(
            "DELETE FROM meta WHERE key = ?",
            [(k,) for k in sorted(meta_deletes - set(meta_updates))],
        )
        cur.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            [("indexed_at", indexed_at),
             ("git_boundary", git_boundary)]
            + sorted(meta_updates.items()),
        )
        cur.executemany(
            "UPDATE files SET mtime = ?, size = ? WHERE path = ?",
            stat_drift,
        )
        conn.commit()
        conn.close()
        return {
            "indexed": 0,
            "skipped": len(py_files) + len(skipped_outside_root),
            "skipped_outside_root": sorted(skipped_outside_root),
            "symbols": 0,
            "edges": 0,
            "unresolved": unresolved_total,
            "edges_demoted": 0,
            "unresolved_promoted": 0,
            "reexports_followed": 0,
            "wildcard_edges_resolved": 0,
            "go_edges_resolved": 0,
            "rust_edges_dropped": 0,
            "js_imports_resolved": 0,
            "js_members_demoted": 0,
            "invalidated": 0,
            "failed": [],
            "complete": True,
            "git_boundary": git_boundary,
            "elapsed_s": round(time.time() - t0, 2),
            "db": db_path,
            "project_root": project_dir,
            "indexed_at": indexed_at,
            "generation": stored_generation,
        }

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
        symbols, edges = extract_symbols_and_edges(code, full, rel, lang, current_rel_paths)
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
    _files_for_reexport = {r[0] for r in cur.execute(
        "SELECT path FROM files")}
    _files_for_reexport.update(
        rel for rel, *_rest in all_files)
    reexports_followed = resolve_reexport_edges(
        symbols_set, all_edges, _files_for_reexport)
    # Go cross-package placeholders -> real IDs or unresolved rows.
    all_edges, go_edges_resolved = resolve_go_edges(
        all_edges, symbols_set, project_dir,
        go_mod_text=(_GO_MOD_UNREADABLE if _go_mod_failed
                     else _go_mod_text))
    # Globs need function kinds, including those in unchanged files.
    # Ordinary Rust paths still use the first existing candidate.
    rust_functions = None
    if any(e[1].startswith("__rust_glob__::") for e in all_edges):
        rust_functions = {s[0] for s in all_symbols
                          if s[2] == "function" and s[3].endswith(".rs")}
        rust_functions.update(r[0] for r in cur.execute(
            "SELECT id FROM symbols WHERE kind='function' AND file LIKE '%.rs'"))
    all_edges, rust_edges_dropped = resolve_rust_edges(
        all_edges, symbols_set, project_dir, rust_functions)
    # JS import placeholders -> candidate IDs via the target
    # files' export tables (default/extensionless/re-export),
    # then member placeholders -> candidate IDs with wrong-kind
    # members (instance via class, static via instance)
    # demoted to unresolved missing_symbol.  The file set is
    # the DB's surviving files plus this run's staged files.
    files_set = {r[0] for r in cur.execute(
        "SELECT path FROM files")}
    files_set.update(rel for rel, *_rest in all_files)
    all_edges, js_imports_resolved = resolve_js_import_edges(
        all_edges, symbols_set, files_set, project_dir, package_types, source_links)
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
        if outcome == "edge":
            resolved_edges[row] = row
        else:
            _merge_unresolved(unresolved_rows, row)
    cur.executemany(
        "INSERT OR IGNORE INTO edges "
        "(from_id, to_id, kind, owner_file) VALUES (?,?,?,?)",
        sorted(resolved_edges.values()),
    )
    # ON CONFLICT merge, not INSERT OR IGNORE: a fresh candidate-
    # provenance row must upgrade a stored non-promotable row
    # with the same key (and vice versa never downgrade).
    cur.executemany(
        "INSERT INTO unresolved_edges "
        "(from_id, raw_target, kind, reason, owner_file, "
        "promotable) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(from_id, raw_target, kind, reason, "
        "owner_file) DO UPDATE SET promotable = "
        "MAX(promotable, excluded.promotable)",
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
    # Generation: content hash of the graph being published, so
    # show/explore cursors can pin to this exact graph state
    # (indexed_at has only second precision).  Computed inside
    # the transaction, before commit, from the stored rows.
    generation = _graph_generation(
        cur, not failed_sorted, failed_sorted)
    # Refresh drifted stats for hash-equal files this run did not
    # reindex (reindexed files already upserted theirs above).
    cur.executemany(
        "UPDATE files SET mtime = ?, size = ? WHERE path = ?",
        stat_drift,
    )
    cur.executemany(
        "DELETE FROM meta WHERE key = ?",
        [(k,) for k in sorted(meta_deletes - set(meta_updates))],
    )
    cur.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        [("id_version", ID_VERSION),
         ("resolver_version", RESOLVER_VERSION),
         ("project_root", project_dir),
         ("indexed_at", indexed_at),
         ("config_fingerprint", config_fingerprint),
         # Provenance, not graph content: deliberately kept out of
         # the config fingerprint and the graph generation, so
         # recording it forces no rebuild and invalidates no
         # show/explore cursors.
         ("git_boundary", git_boundary),
         # Completeness is persisted with the graph itself, so a
         # later queries (CLI or MCP) can tell "complete
         # graph, no callers" from "incomplete graph, no indexed
         # callers" instead of only the indexing caller knowing.
         ("index_generation", generation),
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
        "js_imports_resolved": js_imports_resolved,
        "js_members_demoted": js_members_demoted,
        "invalidated": len(invalidated),
        "failed": failed_sorted,
        "complete": not failed_sorted,
        "git_boundary": git_boundary,
        "elapsed_s": round(elapsed, 2),
        "db": db_path,
        "project_root": project_dir,
        "indexed_at": indexed_at,
        "generation": generation,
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
    existing DB (ID version / resolver version / project root /
    config fingerprint) —
    is atomic: it builds a replacement DB beside the target and
    swaps it in only on success, so a failed rebuild preserves the
    prior graph.  Files that cannot be read keep their previously
    indexed rows and are reported in result["failed"] with
    result["complete"] False, never silently dropped.

    Runs on the same DB are serialized by an OS advisory lockfile
    (`<db>.lock`, never unlinked): a concurrent run waits up to
    _INDEX_LOCK_TIMEOUT_S, then raises IndexLockTimeout without
    touching the DB.
    """
    # force is a boolean, never truthiness: force="false" (a
    # stringly-typed MCP/JSON caller) must not trigger a rebuild.
    # _check_bool is defined with the structured validators
    # below; the name resolves at call time.
    problem = _check_bool("force", force)
    if problem:
        raise ValueError(problem)
    # Validate the project before creating anything (DB parent, lock
    # file): a typo'd path must leave no trace and hold no lock.
    if not os.path.exists(os.path.expanduser(project_dir)):
        raise FileNotFoundError(
            f"Project directory does not exist: {project_dir}. "
            "Refusing to index (an existing index is left untouched).")
    if not os.path.isdir(os.path.expanduser(project_dir)):
        raise NotADirectoryError(
            f"Project path is not a directory: {project_dir}. "
            "Refusing to index (an existing index is left untouched).")
    resolved = str(Path(project_dir).expanduser().resolve())
    db = _canonical_db_path(
        default_db_path(resolved) if db_path is None
        else os.path.expanduser(db_path))
    parent = os.path.dirname(db)
    if parent:
        os.makedirs(parent, exist_ok=True)
    # One index run per DB at a time (see _index_lock): the ownership
    # check and the whole dispatch — incremental, force, and the
    # incompatible-DB fallback to an atomic rebuild — happen inside
    # the lock, so a racing run cannot swap the destination between
    # the check and the write.  _index_project_in_place and
    # _atomic_force_rebuild deliberately do not re-acquire it.
    with _index_lock(db):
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


def _resolve_symbol_bounded(conn: sqlite3.Connection,
                            symbol: str, limit: int) -> tuple:
    """(first_page_rows, total) with _resolve_symbol's exact
    precedence (exact ID, then qualified suffix, then every
    match), but bounded: one COUNT aggregate decides which
    class wins and its total, and only `limit` rows are ever
    fetched.  Show/explore ambiguity must not materialize
    every same-named symbol in a large index just to report
    that the name is ambiguous."""
    suffix = "::" + symbol
    dotted_suffix = "::" + symbol.replace(".", "::")
    partial_suffix = "." + symbol
    qual = ("(substr(id, -length(?)) = ? "
            "OR substr(id, -length(?)) = ? "
            "OR substr(id, -length(?)) = ?)")
    qual_params = [suffix, suffix, dotted_suffix, dotted_suffix,
                   partial_suffix, partial_suffix]
    base = ("kind != 'file' AND (id = ? OR name = ? OR "
            + qual + ")")
    base_params = [symbol, symbol] + qual_params
    total_all, total_exact, total_qual = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(id = ?), 0), "
        f"COALESCE(SUM({qual}), 0) FROM symbols WHERE {base}",
        [symbol] + qual_params + base_params).fetchone()
    if total_exact:
        where, where_params, total = "id = ?", [symbol], total_exact
    elif ("." in symbol or "::" in symbol) and total_qual:
        where, where_params, total = qual, qual_params, total_qual
    else:
        where, where_params, total = "1", [], total_all
    rows = conn.execute(
        "SELECT id, name, kind, file, line_start, line_end "
        f"FROM symbols WHERE {base} AND ({where}) "
        "ORDER BY file, line_start, id LIMIT ?",
        base_params + where_params + [limit]).fetchall()
    return rows, total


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


class _SourceCache:
    """Per-query source reader with the _read_source trust
    and freshness gates, caching per file.

    One show/explore call needs signatures for up to a page
    of symbols, often many in the same file; reading and
    hash-verifying the whole file per symbol made that
    quadratic in file size.  The project root is resolved
    and validated once, and each file is read and verified
    once per query, then sliced per symbol.  The cache is
    never shared across queries, so an edit between calls is
    always rechecked.  Retention is bounded (file count and
    total characters, oldest evicted first); a single file
    larger than the character bound is verified but not
    retained.
    """

    _MAX_FILES = 64
    _MAX_CHARS = 8_000_000

    def __init__(self, conn, expected_root=None,
                 project_root=None):
        self._conn = conn
        self._expected_root = expected_root
        self._project_root = project_root
        self._root_state = None  # (failure_status, root_resolved)
        self._files: dict = {}   # file_path -> (status, text)
        self._cached_chars = 0

    def _root(self) -> tuple:
        if self._root_state is not None:
            return self._root_state
        cur = self._conn.cursor()
        try:
            root_row = cur.execute(
                "SELECT value FROM meta WHERE key = "
                "'project_root'").fetchone()
        except sqlite3.Error:
            root_row = None
        stored_root = root_row[0] if root_row else None
        # A stored root that is present but invalid is a
        # refusal, not a reason to fall back to a
        # caller-supplied root.  With no stored root (legacy
        # DB), the independently established expected_root
        # wins over the caller's guess.
        root = stored_root if stored_root is not None else (
            self._expected_root
            if self._expected_root is not None
            else self._project_root)
        if not isinstance(root, str) or not root:
            self._root_state = ("unverified", None)
            return self._root_state
        root_path = Path(root).expanduser()
        if not root_path.is_dir():
            self._root_state = ("unverified", None)
            return self._root_state
        root_resolved = root_path.resolve()
        if self._expected_root is not None and \
                root_resolved != Path(
                    self._expected_root).expanduser().resolve():
            self._root_state = ("outside_project", None)
            return self._root_state
        if stored_root is not None:
            # A default-named DB file binds its root in its
            # filename: `<basename>-<sha256(root)[:10]>.db`.
            # A mismatch means the stored root was not the
            # root this DB was bound to.
            try:
                db_rows = cur.execute(
                    "PRAGMA database_list").fetchall()
            except sqlite3.Error:
                db_rows = []
            db_file = next(
                (r[2] for r in db_rows if r[1] == "main"), "")
            m = re.search(r"-([0-9a-f]{10})\.db$",
                          db_file or "")
            # Only default-location DBs carry that binding
            # promise; a custom --db filename that happens to
            # match the pattern is the caller's own choice,
            # gated by the hash check.
            if m and Path(db_file).parent.resolve() == \
                    Path(_codegraph_dir()).expanduser().resolve():
                digest = hashlib.sha256(
                    str(root_resolved).encode(
                        "utf-8")).hexdigest()[:10]
                name = os.path.basename(db_file)[
                    :-(len(m.group(0)))]
                if m.group(1) != digest or \
                        name != (root_resolved.name or "root"):
                    self._root_state = ("outside_project", None)
                    return self._root_state
        self._root_state = (None, root_resolved)
        return self._root_state

    def _verify_file(self, file_path: str,
                     root_resolved: Path) -> tuple:
        """(status, full_text) — text only when fresh."""
        candidate = Path(file_path)
        if not candidate.is_absolute():
            candidate = root_resolved / candidate
        # resolve() collapses `..` and follows symlinks in
        # every existing component, so all three escape
        # shapes land here.
        candidate = candidate.resolve()
        try:
            rel_candidate = candidate.relative_to(root_resolved)
        except ValueError:
            return "outside_project", ""
        if not candidate.exists():
            return "missing", ""
        try:
            with open(candidate, "r", errors="replace") as f:
                text = f.read()
        except FileNotFoundError:
            return "missing", ""
        except OSError:
            return "unreadable", ""
        # The stored hash is the proof this is the indexed
        # content.  No hash row (crafted/legacy DB) means
        # unverified: withhold rather than return whatever
        # the DB points at.  The lookup accepts the stored
        # path as-is, root-relative, or absolute, and a match
        # against any of those rows verifies — picking one
        # row by set-iteration order made the verdict depend
        # on hash randomisation when absolute and relative
        # rows for the same file disagreed.
        cur = self._conn.cursor()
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
            return "unverified", ""
        current_hash = hashlib.md5(
            text.encode("utf-8", errors="replace")).hexdigest()
        if current_hash not in stored_hashes:
            return "modified", ""
        return "fresh", text

    def read_row(self, file_path, ls, le) -> tuple:
        """(source, status) for one symbol row."""
        if not isinstance(file_path, str) or not file_path:
            return "", "unverified"
        try:
            ls, le = int(ls), int(le)
        except (TypeError, ValueError):
            return "", "unverified"
        if ls < 1 or le < ls:
            return "", "unverified"
        failure, root_resolved = self._root()
        if failure is not None:
            return "", failure
        cached = self._files.get(file_path)
        if cached is None:
            cached = self._verify_file(file_path, root_resolved)
            if len(cached[1]) <= self._MAX_CHARS:
                self._files[file_path] = cached
                self._cached_chars += len(cached[1])
                while len(self._files) > 1 and (
                        len(self._files) > self._MAX_FILES
                        or self._cached_chars > self._MAX_CHARS):
                    oldest = next(iter(self._files))
                    self._cached_chars -= len(
                        self._files.pop(oldest)[1])
        status, text = cached
        if status != "fresh":
            return "", status
        lines = text.splitlines(keepends=True)
        return "".join(lines[max(ls - 1, 0):le]), "fresh"


def _read_source(db_conn: sqlite3.Connection, sym_id: str, project_root: str = None,
                 stale_out: Optional[dict] = None,
                 expected_root: Optional[str] = None,
                 cache: Optional[_SourceCache] = None) -> str:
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
    cur = db_conn.cursor()
    cur.execute("SELECT file, line_start, line_end FROM symbols WHERE id=?", (sym_id,))
    row = cur.fetchone()
    if not row:
        if stale_out is not None:
            stale_out["stale"] = True
            stale_out["source_status"] = "missing"
        return ""
    if cache is None:
        cache = _SourceCache(db_conn, expected_root, project_root)
    source, status = cache.read_row(row[0], row[1], row[2])
    if stale_out is not None:
        stale_out["stale"] = status != "fresh"
        stale_out["source_status"] = status
    return source


# ── Query functions ────────────────────────────────────────────────────────────

# Default cap for callers/blast output, per matched symbol (callers)
# or per hop (blast).  There is deliberately no maximum: these tools
# have no cursor/pagination, so capping an explicit limit would make
# full results unreachable.  Totals are always reported, so a capped
# list is never silently partial.
DEFAULT_RESULT_LIMIT = 200
# Default cap for search output: one flat list of matches.
DEFAULT_SEARCH_LIMIT = 30


def _validate_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be an integer of at least 1")


def _require_text(name: str, value: Any) -> None:
    """Legacy query text gate: the same _check_text contract
    show/explore apply (non-empty string, at most 2048 chars,
    no lone surrogates), raised as ValueError.  _check_text is
    defined with the structured validators below; the name
    resolves at call time."""
    problem = _check_text(name, value)
    if problem:
        raise ValueError(problem)


def query_search(conn: sqlite3.Connection, query: str, as_json: bool = False,
                 limit: int = DEFAULT_SEARCH_LIMIT) -> str:
    _require_text("query", query)
    _validate_limit(limit)
    # An explicit limit past SQLite's int64 range is valid ("no
    # maximum") and must not raise OverflowError when bound.
    bound = min(limit, 2 ** 63 - 1)
    cur = conn.cursor()
    results: list = []
    total = 0
    # Qualified name / full ID search resolves exactly (all candidates
    # when a partial qualified name is ambiguous), like show/callers.
    if "." in query or "::" in query:
        matches, total = _resolve_symbol_bounded(conn, query, bound)
        results = [(r[2], r[1], r[3], r[4], r[5], r[0]) for r in matches]

    def fetch(source: str, param: str) -> tuple:
        # The total is counted over the same source as the rows, so
        # it always describes the path that answered.
        count = cur.execute(f"SELECT COUNT(*) FROM {source}",
                            (param,)).fetchone()[0]
        rows = cur.execute(
            "SELECT s.kind, s.name, s.file, s.line_start, s.line_end, s.id "
            f"FROM {source} ORDER BY s.kind, s.name, s.id LIMIT ?",
            (param, bound)).fetchall()
        return rows, count

    # Use FTS5 when the index is populated; fall back to LIKE for short/odd queries
    if not results:
        try:
            results, total = fetch(
                "symbols_fts f JOIN symbols s ON s.rowid = f.rowid "
                "WHERE f.name MATCH ? AND s.kind != 'file'", query)
        except sqlite3.OperationalError:
            pass
    if not results:
        # LIKE fallback: the query is literal text, never a
        # pattern — %, _ and \ must not widen the match
        # (search "_" finds names with an underscore, not
        # every symbol).  Same escaping idiom as
        # _question_candidates.
        like = "%" + query.replace("\\", "\\\\") \
            .replace("%", "\\%").replace("_", "\\_") + "%"
        results, total = fetch(
            "symbols s WHERE s.name LIKE ? ESCAPE '\\' AND s.kind != 'file'",
            like)
    truncated = total > len(results)
    if as_json:
        return json.dumps({
            "query": query,
            "results": [{"kind": r[0], "name": r[1], "file": r[2],
                         "line_start": r[3], "line_end": r[4], "id": r[5]}
                        for r in results],
            "total": total, "truncated": truncated,
            **_completeness_fields(conn)}, indent=2)
    warning = _completeness_warning(conn)
    lines = [warning] if warning else []
    if not results:
        lines.append(f"No symbols matching '{query}'.")
        return "\n".join(lines)
    lines.append(f"Symbols matching '{query}':")
    for r in results:
        qualified = r[5].partition("::")[2] or r[1]
        lines.append(f"  {r[0]:8s}  {qualified:25s}  {r[2]}:{r[3]}")
    if truncated:
        lines.append(f"  (+ {total - len(results)} more)")
    return "\n".join(lines)


def query_callers(conn: sqlite3.Connection, symbol: str, as_json: bool = False,
                  limit: int = DEFAULT_RESULT_LIMIT,
                  *, raise_on_missing: bool = False) -> str:
    _require_text("symbol", symbol)
    _validate_limit(limit)
    cur = conn.cursor()
    matches = _resolve_symbol(conn, symbol)
    if not matches:
        text = f"No symbol '{symbol}' found."
        if as_json and not raise_on_missing:
            return json.dumps({"error": text,
                               **_completeness_fields(conn)})
        warning = _completeness_warning(conn)
        text = f"{warning}\n{text}" if warning else text
        if raise_on_missing:
            raise LookupError(text)
        return text
    out: dict[str, Any] = {"symbol": symbol, "callers": [],
                           "total": 0, "truncated": False}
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
        # Exact total plus a bounded fetch: DISTINCT is
        # load-bearing (the edges key includes owner_file), and
        # ORDER BY from_id matches the previous Python sorted()
        # order, so the shown callers are the lexicographically
        # first `limit` full IDs — deterministic, not ranked.
        total = cur.execute(
            "SELECT COUNT(DISTINCT e.from_id) FROM edges e "
            "WHERE e.to_id = ? AND e.kind = 'calls'",
            (sym_id,)).fetchone()[0]
        # Bind min(limit, total): an explicit limit past SQLite's
        # int64 range is valid ("no maximum") and must not raise
        # OverflowError; showing `total` rows is the same result.
        cur.execute("""
            SELECT DISTINCT e.from_id FROM edges e
            WHERE e.to_id = ? AND e.kind = 'calls'
            ORDER BY e.from_id LIMIT ?
        """, (sym_id, min(limit, total)))
        # JSON carries canonical full IDs; only the text
        # rendering shortens them for display.
        caller_ids = [r[0] for r in cur.fetchall()]
        callers = [_fmt_caller(c) for c in caller_ids]
        entry = {"id": sym_id, "file": file, "line_start": ls,
                 "callers": caller_ids, "total": total,
                 "truncated": total > len(caller_ids)}
        out["callers"].append(entry)
        out["total"] += total
        out["truncated"] = out["truncated"] or entry["truncated"]
        text_lines.append(f"{sym_id} ({file}:{ls})")
        if callers:
            text_lines.append("  Called by:")
            for c in callers:
                text_lines.append(f"    - {c}")
            if entry["truncated"]:
                text_lines.append(
                    f"    (+ {total - len(caller_ids)} more)")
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


def _validate_blast_hops(hops: int) -> None:
    if isinstance(hops, bool) or not isinstance(hops, int) or hops < 1:
        raise ValueError("hops must be an integer of at least 1")
    if hops > 10:
        raise ValueError("hops must be at most 10")


def query_blast(conn: sqlite3.Connection, target: str, hops: int = 2,
                as_json: bool = False, limit: int = DEFAULT_RESULT_LIMIT,
                *, raise_on_missing: bool = False) -> str:
    _require_text("target", target)
    _validate_blast_hops(hops)
    _validate_limit(limit)
    cur = conn.cursor()
    matches = _resolve_symbol(conn, target)
    if len(matches) > 1:
        return _ambiguous(target, matches, as_json, conn=conn)
    if matches:
        target_id = matches[0][0]
        target_file = matches[0][3]
        seed_ids = [target_id]
    else:
        # No symbol match: the target may be a file path.
        # File blast seeds every declaration in the file (plus
        # its @module node), not just module level — callers
        # of any declaration are the file's blast radius.
        # Declarations in the file itself are seeds, so
        # intra-file callers are not reported as affected.
        seed_ids = sorted(r[0] for r in cur.execute(
            "SELECT id FROM symbols WHERE file = ?",
            (target,)).fetchall())
        if not seed_ids:
            try:
                known_file = cur.execute(
                    "SELECT 1 FROM files WHERE path = ?",
                    (target,)).fetchone()
            except sqlite3.Error:
                known_file = None
            if not known_file:
                text = f"No symbol or file '{target}' found."
                if as_json and not raise_on_missing:
                    return json.dumps(
                        {"error": text,
                         **_completeness_fields(conn)},
                        indent=2)
                warning = _completeness_warning(conn)
                text = f"{warning}\n{text}" if warning else text
                if raise_on_missing:
                    raise LookupError(text)
                return text
            seed_ids = [f"{target}::{MODULE_SENTINEL}"]
        target_id = f"{target}::{MODULE_SENTINEL}"
        target_file = target

    out: dict[str, Any] = {"target": target_id, "file": target_file,
                           "seed_ids": seed_ids, "hops": {},
                           "hop_totals": {}, "total": 0,
                           "truncated": False}
    text_lines = [f"Blast radius for: {target_id}"]
    if len(seed_ids) > 1:
        text_lines.append(
            f"  (seeded from {len(seed_ids)} declarations "
            f"in {target_file})")
    current_ids = set(seed_ids)
    # Visited set: a node is reported at its first (shortest) hop
    # only.  Without it a cycle a<->b repeats a,b,a,b across hops
    # and a self-recursive target lists itself as its own caller.
    visited = set(seed_ids)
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
        # Cap only what is shown, never the frontier: deeper-hop
        # totals must be computed from the full caller set.
        shown = callers[:limit]
        # Canonical full IDs in JSON; text shortens for display.
        out["hops"][str(hop)] = shown
        out["hop_totals"][str(hop)] = len(callers)
        out["total"] += len(callers)
        out["truncated"] = (out["truncated"]
                            or len(callers) > len(shown))
        text_lines.append(f"  {hop}-hop ({len(callers)}):")
        for cid in shown:
            text_lines.append(f"    - {_fmt_caller(cid)}")
        if len(callers) > len(shown):
            text_lines.append(
                f"    (+ {len(callers) - len(shown)} more)")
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


# ── Structured show / explore (schema_version 1) ─────────────────────────────
#
# One-call budgeted context for agents, shared by the CLI and MCP.
# Design rules (docs/mcp.md has the public contract):
#   * `max_chars` is the primary budget and bounds the exact
#     escaped, compact serialized JSON envelope — never source
#     text alone, and the JSON is never cut mid-string.  IDs are
#     never truncated; an item that cannot fit whole is omitted
#     (and flagged) or, when even an empty page cannot hold the
#     next item, reported as BUDGET_TOO_SMALL.
#   * Ambiguity is never settled by ranking: a symbol lookup with
#     several matches returns AMBIGUOUS_SYMBOL with candidates.
#     Ranking only orders presentation (explore symbols) and the
#     explicitly-labelled candidate roots of a question query.
#   * Pagination is deterministic recomputation pinned to the
#     index generation (a content hash of the stored graph, see
#     _graph_generation): a cursor carries tool, generation, a
#     fingerprint of the query parameters, and the offset into
#     the deterministic item order.  Same generation + same
#     parameters => no duplicates or omissions across pages.
#     Cursors are unsigned — they cannot elevate access, because
#     the DB is chosen by the caller and the parameters must
#     match the fingerprint.
#   * Source is returned only through _read_source's trust and
#     freshness gates; stale/missing/unverified source is
#     withheld and labelled, never presented as current.

import base64 as _base64

_CONTEXT_SCHEMA = 1
_MAX_CHARS_DEFAULT = 12000
_MAX_CHARS_MIN = 2048
_MAX_CHARS_MAX = 100000
_TRAVERSAL_CAP = 2000
# Traversed-edge collection is capped separately from the
# symbol cap: a dense graph can have far more edges than
# symbols, and collecting/sorting all of them would let a
# small response budget authorize unbounded work.  Edge rows
# examined during traversal are capped too; hitting any cap
# flags coverage and nulls the affected totals (unknown,
# never fabricated).
_EDGE_CAP = 4000
_EDGE_SCAN_CAP = 20000
_UNRESOLVED_CAP = 1000
_CANDIDATE_SCAN_CAP = 500
_CANDIDATE_RETURN_CAP = 10
# Ambiguity reports a COUNT total plus at most this many
# candidate rows (the first page, deterministic order);
# fetching every same-named symbol is unbounded work for an
# error envelope.  More matches flag candidate_cap.
_AMBIGUOUS_PAGE_CAP = 50
_SIGNATURE_CAP = 200
# index.failed is a bounded sample in the envelope: at most
# this many paths, each echo-capped, plus failed_count /
# failed_truncated so the bound is never silent.
_FAILED_CAP = 3
_CURSOR_CAP = 4096


def _graph_generation(cur, complete: bool, failed: list) -> str:
    """Content hash identifying one published graph state.

    Hashes the stored files (path+content hash), symbols, edges
    and unresolved rows in a fixed order, plus completeness.
    A no-op reindex therefore keeps the same generation (cursors
    stay valid), while any graph change produces a new one.
    `indexed_at` alone cannot do this: it has second precision.
    """
    h = hashlib.sha256()
    h.update(f"id_version={ID_VERSION}\n"
             f"resolver_version={RESOLVER_VERSION}\n"
             f"complete={complete}\n"
             f"failed={json.dumps(failed)}\n".encode())
    for table, query in (
        ("files", "SELECT path, hash FROM files ORDER BY path"),
        ("symbols", "SELECT id, name, kind, file, line_start, "
                    "line_end FROM symbols ORDER BY id"),
        ("edges", "SELECT from_id, to_id, kind, owner_file FROM "
                  "edges ORDER BY from_id, to_id, kind, owner_file"),
        ("unresolved", "SELECT from_id, raw_target, kind, reason, "
                       "owner_file, promotable FROM "
                       "unresolved_edges ORDER BY "
                       "from_id, raw_target, kind, reason, owner_file"),
    ):
        h.update(f"[{table}]\n".encode())
        for row in cur.execute(query):
            h.update(json.dumps(row, ensure_ascii=True).encode())
            h.update(b"\n")
    return h.hexdigest()[:32]


def _index_generation(conn: sqlite3.Connection) -> Optional[str]:
    """Stored generation, or None for a DB that predates it.

    The stored value is DB-controlled: only the exact shape
    _graph_generation writes (32 lowercase hex chars) is
    echoed, so a crafted DB cannot blow the char budget (or
    mint a generation) through this field.
    """
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'index_generation'"
        ).fetchone()
    except sqlite3.Error:
        return None
    value = row[0] if row else None
    if isinstance(value, str) \
            and re.fullmatch(r"[0-9a-f]{32}", value):
        return value
    return None


def _index_block(conn: sqlite3.Connection) -> dict:
    complete, failed = _index_completeness(conn)
    try:
        meta = dict(conn.execute(
            "SELECT key, value FROM meta WHERE key IN "
            "('indexed_at')").fetchall())
    except sqlite3.Error:
        meta = {}
    indexed_at = meta.get("indexed_at")
    if not isinstance(indexed_at, str) or len(indexed_at) > 64:
        indexed_at = None
    # Bounded sample, never the whole list: many/long failed
    # paths must not starve or break the envelope budget.
    sample = [_cap_echo(path, 64) for path in failed[:_FAILED_CAP]]
    return {"generation": _index_generation(conn),
            "complete": complete, "failed": sample,
            "failed_count": len(failed),
            "failed_truncated": len(failed) > len(sample)
            or sample != failed[:len(sample)],
            "indexed_at": indexed_at}


def _dumps(obj: Any) -> str:
    """The exact serialization the char budget is measured on."""
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"))


def _cap_echo(value: Any, cap: int = 96) -> str:
    """Bounded echo of caller/DB-controlled text for messages
    and entry fields.  The cap is on the *escaped* serialized
    length (ensure_ascii expands non-ASCII up to 6x), so a
    long unicode symbol/question/path cannot break the char
    budget through an echo.  Truncation is marked with an
    ellipsis; identity-bearing IDs in result items are never
    capped this way — they pack whole or not at all."""
    text = value if isinstance(value, str) else str(value)
    if len(text) > cap * 2:
        # The kept prefix can be at most `cap` characters, so
        # never serialize more than twice that while capping.
        text = text[:cap * 2]
    elif len(_dumps(text)) <= cap + 2:
        return text
    # Binary-search the longest prefix whose escaped form,
    # plus the ellipsis, fits the cap.
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(_dumps(text[:mid] + "…")) <= cap + 2:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + "…"


def _safe_repr(value: Any, cap: int = 64) -> str:
    """Bounded repr for validation messages: never repr() a
    huge string/int/container/object a caller (e.g. an MCP
    client) supplied — that echo alone could exceed the whole
    char budget, and repr of an arbitrary object is unbounded."""
    if isinstance(value, str):
        return repr(_cap_echo(value, cap))
    if isinstance(value, bool) or value is None:
        return repr(value)
    if isinstance(value, int):
        if value.bit_length() > 63:
            return f"<integer with {value.bit_length()} bits>"
        return repr(value)
    if isinstance(value, float):
        return repr(value)
    return f"<{type(value).__name__}>"


def _envelope(conn: sqlite3.Connection, max_chars: int) -> dict:
    return {"schema_version": _CONTEXT_SCHEMA, "ok": True,
            "index": _index_block(conn),
            "budget": {"unit": "characters", "limit": max_chars,
                       "used": 0},
            "coverage": {"truncated": False, "reasons": []},
            "next_cursor": None}


def _finalize(env: dict, max_chars: int) -> int:
    """Set budget.used to the exact serialized length (fixed
    point: the digit count of `used` itself is part of it)."""
    for _ in range(6):
        size = len(_dumps(env))
        if env["budget"]["used"] == size:
            return size
        env["budget"]["used"] = size
    return len(_dumps(env))


def _fits(env: dict, max_chars: int) -> bool:
    return _finalize(env, max_chars) <= max_chars


def _shrink_error_envelope(env: dict, max_chars: int) -> dict:
    """Force an error envelope inside the budget, always.

    Error paths echo caller/DB-controlled text (symbol,
    question, DB path, failed paths, candidate IDs); without
    this, a long unicode symbol or a huge MCP value made
    budget.used exceed budget.limit — the one invariant the
    envelope promises.  Shed order: candidate entries, hint,
    extra string fields, failed-path sample, then the message
    itself (marked truncated).  The skeleton (schema, code,
    budget, index counts) always fits the 2048 minimum.
    """
    error = env["error"]
    # Up-front caps keep the shrink loop's serializations
    # bounded even for megabyte-scale echoes.
    if isinstance(error.get("message"), str):
        error["message"] = _cap_echo(error["message"], 1024)
    for key, value in list(error.items()):
        if key not in ("code", "message", "candidates") \
                and isinstance(value, str):
            error[key] = _cap_echo(value, 256)
    while not _fits(env, max_chars):
        candidates = error.get("candidates")
        if isinstance(candidates, list) and candidates:
            candidates.pop()
            env["coverage"]["truncated"] = True
            env["coverage"]["reasons"] = sorted(
                set(env["coverage"]["reasons"]) | {"max_chars"})
            continue
        if "hint" in error:
            del error["hint"]
            continue
        extra = [k for k in error
                 if k not in ("code", "message",
                              "candidates", "candidate_count")]
        if extra:
            del error[extra[-1]]
            continue
        failed = env["index"].get("failed")
        if isinstance(failed, list) and failed:
            failed.pop()
            env["index"]["failed_truncated"] = True
            continue
        message = error.get("message") or ""
        if len(message) > 32:
            error["message"] = _cap_echo(
                message, max(32, len(_dumps(message)) // 2))
            error["message_truncated"] = True
            continue
        # Last resort: a minimal message always fits.
        error["message"] = "Error; see error.code."
        error["message_truncated"] = True
        if not _fits(env, max_chars):
            # Only reachable below the documented minimum
            # budget; keep the exact used count honest.
            _finalize(env, max_chars)
            break
    _finalize(env, max_chars)
    return env


def _error_envelope(conn, max_chars: int, code: str, message: str,
                    **extra) -> dict:
    # A budget outside the documented range (direct callers,
    # unsanitized MCP values) falls back to the default, the
    # same rule the context functions apply, so used<=limit
    # is always achievable.
    if isinstance(max_chars, bool) \
            or not isinstance(max_chars, int) \
            or not _MAX_CHARS_MIN <= max_chars <= _MAX_CHARS_MAX:
        max_chars = _MAX_CHARS_DEFAULT
    env = _envelope(conn, max_chars) if conn is not None else {
        "schema_version": _CONTEXT_SCHEMA, "ok": False,
        "index": {"generation": None, "complete": None,
                  "failed": [], "failed_count": 0,
                  "failed_truncated": False, "indexed_at": None},
        "budget": {"unit": "characters", "limit": max_chars,
                   "used": 0},
        "coverage": {"truncated": False, "reasons": []},
        "next_cursor": None}
    env["ok"] = False
    env["error"] = {"code": code, "message": message, **extra}
    return _shrink_error_envelope(env, max_chars)


def _check_int(name: str, value: Any, lo: int, hi: int):
    if isinstance(value, bool) or not isinstance(value, int) \
            or not lo <= value <= hi:
        return (f"{name} must be an integer between {lo} and "
                f"{hi}, got {_safe_repr(value)}.")
    return None


def _check_bool(name: str, value: Any):
    if not isinstance(value, bool):
        return f"{name} must be a boolean, got {_safe_repr(value)}."
    return None


def _unknown_problem(unknown: dict) -> str:
    """Bounded unknown-argument message: at most 5 names,
    each echo-capped, plus a count of the rest."""
    names = sorted(unknown, key=str)
    shown = ", ".join(_cap_echo(name, 48) for name in names[:5])
    if len(names) > 5:
        shown += f", and {len(names) - 5} more"
    return "unknown argument(s): " + shown + "."


def _cursor_problem(cursor: Any):
    if cursor is None:
        return None
    if not isinstance(cursor, str):
        return "cursor must be a string."
    if len(cursor) > _CURSOR_CAP:
        return "cursor is too long; start again without a cursor."
    return None


def _check_text(name: str, value: Any):
    if not isinstance(value, str) or not value.strip() \
            or len(value) > 2048:
        return (f"{name} must be a non-empty string of at most "
                "2048 characters.")
    # Lone surrogates (JSON "\ud800", undecodable argv bytes
    # via surrogateescape) cannot be UTF-8 encoded: binding
    # one into SQLite or printing it raises
    # UnicodeEncodeError.  Reject as INVALID_ARGUMENT here,
    # before any lookup, never as an internal error/crash.
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        return (f"{name} must be valid Unicode text "
                "(lone surrogates are not allowed).")
    return None


def _fingerprint(params: dict) -> str:
    return hashlib.sha256(
        _dumps(params).encode()).hexdigest()[:16]


def _make_cursor(tool: str, generation, fingerprint: str,
                 offset: int) -> str:
    raw = _dumps({"v": 1, "tool": tool, "gen": generation,
                  "fp": fingerprint, "off": offset})
    return _base64.urlsafe_b64encode(raw.encode()).decode()


def _parse_cursor(cursor, tool: str, generation, fingerprint: str):
    """(offset, error_code, error_message).

    Cursors are unsigned by design: they carry no authority
    (the caller chooses the DB, and tool + parameter
    fingerprint + generation must all match), so forging one
    can only page within a result the caller could already
    request.  The offset is still validated — a non-negative
    integer here, and against the recomputed result length
    by the caller — so a forged/huge offset is
    INVALID_CURSOR, never a silently empty page.
    """
    if cursor is None:
        return 0, None, None
    try:
        if not isinstance(cursor, str) \
                or len(cursor) > _CURSOR_CAP:
            raise ValueError
        raw = _base64.urlsafe_b64decode(
            cursor.encode() + b"=" * (-len(cursor) % 4))
        data = json.loads(raw.decode())
        if not isinstance(data, dict) or data.get("v") != 1 \
                or not isinstance(data.get("tool"), str) \
                or not isinstance(data.get("fp"), str) \
                or not (data.get("gen") is None
                        or isinstance(data.get("gen"), str)) \
                or not isinstance(data.get("off"), int) \
                or isinstance(data.get("off"), bool) \
                or data["off"] < 0:
            raise ValueError
    except Exception:
        return None, "INVALID_CURSOR", \
            "Cursor is malformed; start again without a cursor."
    if data.get("tool") != tool or data.get("fp") != fingerprint:
        return None, "INVALID_CURSOR", \
            ("Cursor does not belong to this query (tool or "
             "parameters differ); start again without a cursor.")
    if data.get("gen") != generation:
        return None, "STALE_CURSOR", \
            ("The index changed since this cursor was issued; "
             "start again without a cursor.")
    return data["off"], None, None


def _signature(source: str) -> tuple:
    """(signature, truncated) — declaration line(s) from
    fresh source: the first non-empty lines up to a
    `:`/`{`/`;` terminator, at most 3 lines,
    whitespace-collapsed and length-capped."""
    parts = []
    for line in source.splitlines():
        stripped = line.strip()
        if not stripped and not parts:
            continue
        if stripped:
            parts.append(stripped)
        if len(parts) >= 3 or stripped.endswith((":", "{", ";")):
            break
    if not parts:
        return None, False
    full = " ".join(parts)
    joined = full[:_SIGNATURE_CAP]
    # Cap the escaped length too: a unicode signature must
    # not cost 6x its character count against the budget.
    while joined and len(_dumps(joined)) > _SIGNATURE_CAP + 2:
        joined = joined[:len(joined) * 3 // 4]
    return (joined or None), joined != full


def _symbol_block(conn, row, expected_root, with_signature=True,
                  cache: Optional[_SourceCache] = None):
    """Structured symbol entry; signature only from fresh,
    hash-verified source (None + source_status otherwise).
    `cache` is the per-query _SourceCache, so a page of
    same-file symbols reads/verifies that file once."""
    sym_id, name, kind, file, ls, le = row
    block = {"id": sym_id, "kind": kind,
             "file": file, "line_start": ls, "line_end": le,
             "location": f"{file}:{ls}",
             "signature": None, "source_status": "not_checked"}
    if kind == "file":
        block["source_status"] = "not_applicable"
        return block, ""
    if with_signature:
        if cache is None:
            cache = _SourceCache(conn, expected_root, os.getcwd())
        source, status = cache.read_row(file, ls, le)
        block["source_status"] = status
        if source:
            signature, truncated = _signature(source)
            block["signature"] = signature
            if truncated:
                block["signature_truncated"] = True
        return block, source
    return block, ""


def _source_window(source: str, line_start: int,
                   max_lines: int) -> tuple:
    """(lines, total) — numbered source lines from line_start,
    capped at max_lines; total is the symbol's line count."""
    raw = source.splitlines()
    total = len(raw)
    lines = [{"line": line_start + i, "text": text}
             for i, text in enumerate(raw[:max_lines])]
    return lines, total


def _ambiguous_envelope(conn, symbol: str, matches: list,
                        total: int, max_chars: int) -> dict:
    """Ambiguity error from a bounded first page: `matches`
    holds at most _AMBIGUOUS_PAGE_CAP rows while `total` is
    the COUNT of every match, so candidate_count is exact
    without fetching them all."""
    candidates = [{"id": r[0], "kind": r[2], "file": r[3],
                   "line_start": r[4],
                   "location": f"{r[3]}:{r[4]}"} for r in matches]
    env = _error_envelope(
        conn, max_chars, "AMBIGUOUS_SYMBOL",
        f"Ambiguous symbol '{_cap_echo(symbol)}': "
        f"{total} matches. "
        "Use a qualified name or full ID.",
        candidates=[], candidate_count=total,
        hint="Retry with a canonical symbol ID.")
    if total > len(candidates):
        # The fetched page is not the whole match set, even
        # if every fetched candidate fits the budget.
        env["coverage"]["truncated"] = True
        env["coverage"]["reasons"] = ["candidate_cap"]
    # Candidates are packed whole within the budget; any that
    # do not fit are flagged, never silently dropped.  The
    # coverage flag itself costs chars, so the final shrink
    # re-checks the invariant after packing.
    for cand in candidates:
        env["error"]["candidates"].append(cand)
        if not _fits(env, max_chars):
            env["error"]["candidates"].pop()
            env["coverage"]["truncated"] = True
            env["coverage"]["reasons"] = sorted(
                set(env["coverage"]["reasons"]) | {"max_chars"})
            break
    return _shrink_error_envelope(env, max_chars)


def context_show(conn: sqlite3.Connection, symbol: Any = None, *,
                 max_chars: int = _MAX_CHARS_DEFAULT,
                 limit: int = 40, max_source_lines: int = 80,
                 include_source: bool = True,
                 include_callers: bool = True,
                 include_callees: bool = True,
                 include_unresolved: bool = True,
                 cursor: Optional[str] = None,
                 expected_root: Optional[str] = None,
                 **unknown) -> dict:
    """Structured show envelope (schema_version 1).

    Root symbol with signature and a numbered source window,
    plus caller/callee/extends/unresolved relations packed
    whole within `max_chars` of serialized JSON.  `limit` caps
    relation items per page; `next_cursor` continues the
    deterministic relation order on the same index generation.
    Source is included on the first page only.
    """
    problems = [p for p in (
        _check_text("symbol", symbol),
        _check_int("max_chars", max_chars,
                   _MAX_CHARS_MIN, _MAX_CHARS_MAX),
        _check_int("limit", limit, 1, 200),
        _check_int("max_source_lines", max_source_lines, 0, 300),
        _check_bool("include_source", include_source),
        _check_bool("include_callers", include_callers),
        _check_bool("include_callees", include_callees),
        _check_bool("include_unresolved", include_unresolved),
    ) if p]
    if unknown:
        problems.append(_unknown_problem(unknown))
    cursor_issue = _cursor_problem(cursor)
    if cursor_issue:
        problems.append(cursor_issue)
    if problems:
        budget = max_chars if isinstance(max_chars, int) \
            and not isinstance(max_chars, bool) \
            and _MAX_CHARS_MIN <= max_chars <= _MAX_CHARS_MAX \
            else _MAX_CHARS_DEFAULT
        return _error_envelope(conn, budget, "INVALID_ARGUMENT",
                               " ".join(problems))

    matches, match_total = _resolve_symbol_bounded(
        conn, symbol, _AMBIGUOUS_PAGE_CAP)
    if not matches:
        return _error_envelope(
            conn, max_chars, "SYMBOL_NOT_FOUND",
            f"No symbol '{_cap_echo(symbol)}' found.",
            hint="Search first, or check the spelling.")
    if match_total > 1:
        return _ambiguous_envelope(
            conn, symbol, matches, match_total, max_chars)

    fingerprint = _fingerprint({
        "tool": "show", "symbol": matches[0][0],
        "max_source_lines": max_source_lines,
        "include_source": include_source,
        "include_callers": include_callers,
        "include_callees": include_callees,
        "include_unresolved": include_unresolved})
    generation = _index_generation(conn)
    offset, code, message = _parse_cursor(
        cursor, "show", generation, fingerprint)
    if code:
        return _error_envelope(conn, max_chars, code, message)

    cache = _SourceCache(conn, expected_root, os.getcwd())
    root, source = _symbol_block(conn, matches[0], expected_root,
                                 cache=cache)
    cur = conn.cursor()

    # Relations are counted, never materialized: a COUNT per
    # relation gives the exact total, and only the requested
    # page window [offset, offset+limit) of the concatenated
    # deterministic stream (callers, callees, extends,
    # unresolved; ID order within each) is fetched, via
    # LIMIT/OFFSET per relation.  A hub with 100k callers
    # costs one count plus at most `limit` rows, however
    # small the char budget.  Signatures likewise are
    # computed only for the returned page.
    def neighbour_spec(relation, join_on, where):
        return (relation,
                "SELECT COUNT(DISTINCT s.id) FROM edges e "
                f"JOIN symbols s ON s.id = e.{join_on} "
                f"WHERE {where}",
                "SELECT DISTINCT s.id, s.name, s.kind, s.file, "
                "s.line_start, s.line_end FROM edges e "
                f"JOIN symbols s ON s.id = e.{join_on} "
                f"WHERE {where} ORDER BY s.id LIMIT ? OFFSET ?")

    specs = []
    if include_callers:
        specs.append(neighbour_spec(
            "callers", "from_id",
            "e.to_id = ? AND e.kind = 'calls'"))
    if include_callees:
        specs.append(neighbour_spec(
            "callees", "to_id",
            "e.from_id = ? AND e.kind = 'calls'"))
        specs.append(neighbour_spec(
            "extends", "to_id",
            "e.from_id = ? AND e.kind = 'extends'"))
    if include_unresolved:
        specs.append((
            "unresolved",
            "SELECT COUNT(*) FROM unresolved_edges "
            "WHERE from_id = ?",
            "SELECT raw_target, kind, reason, owner_file FROM "
            "unresolved_edges WHERE from_id = ? ORDER BY "
            "raw_target, kind, reason, owner_file "
            "LIMIT ? OFFSET ?"))
    totals = {}
    for relation, count_sql, _fetch_sql in specs:
        try:
            totals[relation] = cur.execute(
                count_sql, (root["id"],)).fetchone()[0]
        except sqlite3.Error:
            if relation != "unresolved":
                raise
            # Legacy DB without unresolved_edges: no rows.
            totals[relation] = 0
    stream_total = sum(totals.values())

    if offset > stream_total:
        return _error_envelope(
            conn, max_chars, "INVALID_CURSOR",
            "Cursor offset is beyond this result; start again "
            "without a cursor.")
    env = _envelope(conn, max_chars)
    # Legacy scalar aliases (cheap, kept for existing consumers);
    # the structured root/relations are the contract.
    env.update({"symbol": root["id"],
                "stale": root["source_status"] != "fresh",
                "source_status": root["source_status"],
                "index_complete": env["index"]["complete"],
                "index_failed": env["index"]["failed"],
                "index_failed_count":
                    env["index"]["failed_count"],
                "index_failed_truncated":
                    env["index"]["failed_truncated"],
                "root": root, "callers": [], "callees": [],
                "extends": [], "unresolved": []})
    root["source"] = None
    source_lines, source_total = ([], 0)
    if include_source and offset == 0 and source:
        source_lines, source_total = _source_window(
            source, root["line_start"], max_source_lines)
    elif source:
        source_total = len(source.splitlines())
    root["source_total_lines"] = source_total
    if not _fits(env, max_chars) and root.get("signature"):
        # The signature is presentation, not identity: shed
        # it (flagged) before declaring the budget too small.
        root["signature"] = None
        root["signature_truncated"] = True
    if not _fits(env, max_chars):
        return _error_envelope(
            conn, max_chars, "BUDGET_TOO_SMALL",
            "max_chars cannot hold even the root symbol entry; "
            "increase max_chars.")

    reasons: list = []
    # Reserve the final coverage/cursor overhead up front
    # (placeholder counts at their maximum digit width), so
    # packing decisions account for the whole envelope and
    # the final shed loop is a safety net, not the mechanism
    # that discovers coverage does not fit.
    env["coverage"].update({
        "relations": {k: {"returned": v, "total": v}
                      for k, v in totals.items()},
        "source_lines_returned": len(source_lines),
        "source_lines_total": source_total,
        "source_included": False,
    })
    env["coverage"]["reasons"] = sorted(
        {"limit", "max_chars", "max_source_lines"})
    env["coverage"]["truncated"] = False
    if offset < stream_total:
        env["next_cursor"] = _make_cursor(
            "show", generation, fingerprint, offset)
    # Phase 1: source up to half the budget, so neighbours are
    # not starved; phase 2 (below) fills leftover space.
    packed_source: list = []

    def pack_source(cap: int) -> None:
        while len(packed_source) < len(source_lines):
            packed_source.append(source_lines[len(packed_source)])
            root["source"] = {"start_line": root["line_start"],
                              "lines": packed_source}
            if _finalize(env, max_chars) > cap:
                packed_source.pop()
                break
        root["source"] = ({"start_line": root["line_start"],
                           "lines": packed_source}
                          if packed_source else None)

    if source_lines:
        pack_source(max_chars // 2)

    # Fetch only this page's window of the stream: walk the
    # relations in order, skipping whole relations before
    # the offset and LIMIT/OFFSET-ing the ones the window
    # overlaps.  At most `limit` rows are materialized.
    page_rows: list = []
    skip, remaining = offset, limit
    for relation, _count_sql, fetch_sql in specs:
        if remaining <= 0:
            break
        if skip >= totals[relation]:
            skip -= totals[relation]
            continue
        take = min(remaining, totals[relation] - skip)
        try:
            rows = cur.execute(
                fetch_sql, (root["id"], take, skip)).fetchall()
        except sqlite3.Error:
            if relation != "unresolved":
                raise
            rows = []
        if relation == "unresolved":
            page_rows += [(relation,
                           {"raw_target": r[0], "kind": r[1],
                            "reason": r[2], "owner_file": r[3],
                            "relation": "unresolved"})
                          for r in rows]
        else:
            page_rows += [(relation, row) for row in rows]
        remaining -= len(rows)
        skip = 0

    # Pack lazily in stream order: signature reads (cached
    # per file) happen only for items actually attempted, so
    # a tight budget never pays for a full page of reads.
    returned = {k: 0 for k in totals}
    packed = 0
    first_item = None
    for relation, row in page_rows:
        if relation == "unresolved":
            item = row
        else:
            item, _ = _symbol_block(conn, row, expected_root,
                                    cache=cache)
            item["relation"] = relation
        if first_item is None:
            first_item = (relation, item)
        env[relation].append(item)
        if not _fits(env, max_chars):
            env[relation].pop()
            break
        returned[relation] += 1
        packed += 1
    if page_rows and packed == 0:
        # The next relation item cannot fit even on an empty
        # page (source already trimmed to half the budget):
        # shed source, then signatures, and retry before
        # failing — progress beats presentation.
        relation, item = first_item
        packed_source = []
        root["source"] = None
        env[relation].append(item)
        if not _fits(env, max_chars) and item.get("signature"):
            item["signature"] = None
            item["signature_truncated"] = True
        if not _fits(env, max_chars) and root.get("signature"):
            root["signature"] = None
            root["signature_truncated"] = True
        if _fits(env, max_chars):
            returned[relation] += 1
            packed = 1
            reasons.append("max_chars")
        else:
            env[relation].pop()
            return _error_envelope(
                conn, max_chars, "BUDGET_TOO_SMALL",
                "max_chars cannot hold the next relation item "
                "whole; increase max_chars.")
    if source_lines and packed == len(page_rows):
        pack_source(max_chars)  # fill leftover with more source

    consumed = offset + packed
    if consumed >= stream_total:
        env["next_cursor"] = None
    if consumed < stream_total:
        env["next_cursor"] = _make_cursor(
            "show", generation, fingerprint, consumed)
        reasons.append("limit" if packed == limit
                       and offset + limit < stream_total
                       else "max_chars")
    if source_total > len(packed_source) and include_source \
            and offset == 0 and source:
        reasons.append("max_source_lines"
                       if len(source_lines) >= max_source_lines
                       and len(packed_source) == len(source_lines)
                       else "max_chars")
    env["coverage"].update({
        "relations": {k: {"returned": returned[k], "total": v}
                      for k, v in totals.items()},
        "source_lines_returned": len(packed_source),
        "source_lines_total": source_total,
        "source_included": bool(packed_source),
    })
    env["coverage"]["reasons"] = sorted(set(reasons))
    env["coverage"]["truncated"] = bool(reasons)
    # Coverage/cursor additions may have pushed the envelope
    # over budget: shed source lines first, then relation
    # items (rewinding the cursor), never the flags.
    while not _fits(env, max_chars):
        if packed_source:
            packed_source.pop()
            root["source"] = ({"start_line": root["line_start"],
                               "lines": packed_source}
                              if packed_source else None)
            env["coverage"]["source_lines_returned"] = \
                len(packed_source)
            env["coverage"]["source_included"] = \
                bool(packed_source)
            if "max_chars" not in env["coverage"]["reasons"]:
                env["coverage"]["reasons"] = sorted(
                    env["coverage"]["reasons"] + ["max_chars"])
                env["coverage"]["truncated"] = True
            continue
        if packed <= 1 and root.get("signature"):
            # Shed the root signature before the last relation
            # item: shedding that would return an empty page
            # whose cursor makes no progress.
            root["signature"] = None
            root["signature_truncated"] = True
            if "max_chars" not in env["coverage"]["reasons"]:
                env["coverage"]["reasons"] = sorted(
                    env["coverage"]["reasons"] + ["max_chars"])
                env["coverage"]["truncated"] = True
            continue
        shed = False
        for relation in ("unresolved", "extends", "callees",
                         "callers"):
            if env.get(relation):
                env[relation].pop()
                returned[relation] -= 1
                packed -= 1
                consumed -= 1
                env["coverage"]["relations"][relation][
                    "returned"] = returned[relation]
                env["next_cursor"] = _make_cursor(
                    "show", generation, fingerprint, consumed)
                if "max_chars" not in env["coverage"]["reasons"]:
                    env["coverage"]["reasons"] = sorted(
                        env["coverage"]["reasons"] + ["max_chars"])
                    env["coverage"]["truncated"] = True
                shed = True
                break
        if not shed or (packed == 0 and offset < stream_total):
            return _error_envelope(
                conn, max_chars, "BUDGET_TOO_SMALL",
                "max_chars cannot hold a valid show envelope; "
                "increase max_chars.")
    if packed == 0 and offset < stream_total:
        # Shedding for coverage growth must not produce an
        # empty page whose cursor loops forever.
        return _error_envelope(
            conn, max_chars, "BUDGET_TOO_SMALL",
            "max_chars cannot hold the next relation item "
            "whole; increase max_chars.")
    _finalize(env, max_chars)
    return env


_STOPWORDS = frozenset(
    "how does do did what where when why which who whom the a an "
    "and or of to in on for with from into is are was were be "
    "been it its this that these those i we you he she they "
    "work works working used use using".split())


def _keywords(question: str) -> list:
    """Deterministic keyword extraction: whole identifiers plus
    their snake/camel parts, minus stopwords, order-stable."""
    seen: list = []
    for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", question):
        parts = [token.lower()]
        parts += [p.lower() for p in
                  re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|"
                             r"[a-z0-9]+", token)]
        parts += token.lower().split("_")
        for part in parts:
            # Cap keyword length: keywords are echoed in the
            # envelope (entry + matched_keywords), so one huge
            # token must not blow the budget.  A 64-char prefix
            # still substring-matches the full identifier.
            part = part[:64]
            if len(part) >= 3 and part not in _STOPWORDS \
                    and part not in seen:
                seen.append(part)
    return seen[:12]


def _question_candidates(conn, question: str) -> list:
    """Ranked candidate symbols for a question.  Ranking here
    only proposes roots for exploration — it never settles the
    identity of a symbol lookup.  The scan is capped at
    _CANDIDATE_SCAN_CAP rows (deterministic ID order); hitting
    it flags the scan capped and the caller nulls the total."""
    keywords = _keywords(question)
    if not keywords:
        return [], keywords, False
    clauses, params = [], []
    for kw in keywords:
        like = "%" + kw.replace("\\", "\\\\") \
            .replace("%", "\\%").replace("_", "\\_") + "%"
        clauses.append("(lower(name) LIKE ? ESCAPE '\\' OR "
                       "lower(id) LIKE ? ESCAPE '\\' OR "
                       "lower(file) LIKE ? ESCAPE '\\')")
        params += [like, like, like]
    rows = conn.execute(
        "SELECT id, name, kind, file, line_start, line_end FROM "
        "symbols WHERE kind != 'file' AND ("
        + " OR ".join(clauses) + ") ORDER BY id LIMIT ?",
        params + [_CANDIDATE_SCAN_CAP]).fetchall()
    scored = []
    for row in rows:
        sym_id, name, kind, file, ls, le = row
        name_l = name.lower()
        name_parts = set(_keywords(name)) | {name_l}
        qualified = sym_id.partition("::")[2].lower()
        file_parts = set(re.split(r"[^a-z0-9]+", file.lower()))
        score, matched = 0, []
        for kw in keywords:
            points = 0
            if name_l == kw:
                points = 20
            elif kw in name_parts:
                points = 10
            elif kw in name_l:
                points = 4
            if kw in qualified and points < 6:
                points = max(points, 6) if points else 6
            if kw in file_parts:
                points += 3
            if points:
                score += points
                matched.append(kw)
        if score:
            scored.append((score, row, matched))
    scored.sort(key=lambda item: (-item[0], item[1][0]))
    return scored, keywords, len(rows) >= _CANDIDATE_SCAN_CAP


def context_explore(conn: sqlite3.Connection, symbol: Any = None,
                    question: Any = None, *,
                    direction: str = "both", depth: int = 2,
                    max_chars: int = _MAX_CHARS_DEFAULT,
                    max_symbols: int = 50, max_roots: int = 3,
                    source: str = "root",
                    max_source_lines: int = 40,
                    include_unresolved: bool = True,
                    cursor: Optional[str] = None,
                    expected_root: Optional[str] = None,
                    **unknown) -> dict:
    """Structured explore envelope (schema_version 1).

    Entry is either `symbol` (unique lookup; ambiguity is an
    error with candidates) or `question` (keywords -> ranked
    candidate roots, explored multi-root; candidates are
    proposals, not identity claims).  Breadth-first traversal
    over callers/callees to `depth`, symbols ordered by
    (distance, relation, capped path count, ID) and packed
    whole within `max_chars`; `next_cursor` continues the
    symbol order on the same index generation.
    """
    problems = [p for p in (
        _check_int("max_chars", max_chars,
                   _MAX_CHARS_MIN, _MAX_CHARS_MAX),
        _check_int("depth", depth, 0, 4),
        _check_int("max_symbols", max_symbols, 1, 200),
        _check_int("max_roots", max_roots, 1, 5),
        _check_int("max_source_lines", max_source_lines, 0, 300),
        _check_bool("include_unresolved", include_unresolved),
    ) if p]
    if direction not in ("both", "callers", "callees"):
        problems.append("direction must be 'both', 'callers' or "
                        "'callees'.")
    if source not in ("none", "root"):
        problems.append("source must be 'none' or 'root'.")
    if (symbol is None) == (question is None):
        problems.append("exactly one of symbol or question is "
                        "required.")
    elif symbol is not None:
        p = _check_text("symbol", symbol)
        if p:
            problems.append(p)
    else:
        p = _check_text("question", question)
        if p:
            problems.append(p)
    if unknown:
        problems.append(_unknown_problem(unknown))
    cursor_issue = _cursor_problem(cursor)
    if cursor_issue:
        problems.append(cursor_issue)
    if problems:
        budget = max_chars if isinstance(max_chars, int) \
            and not isinstance(max_chars, bool) \
            and _MAX_CHARS_MIN <= max_chars <= _MAX_CHARS_MAX \
            else _MAX_CHARS_DEFAULT
        return _error_envelope(conn, budget, "INVALID_ARGUMENT",
                               " ".join(problems))

    candidates: list = []
    keywords: list = []
    candidates_total = 0
    candidates_capped = False
    if symbol is not None:
        matches, match_total = _resolve_symbol_bounded(
            conn, symbol, _AMBIGUOUS_PAGE_CAP)
        if not matches:
            return _error_envelope(
                conn, max_chars, "SYMBOL_NOT_FOUND",
                f"No symbol '{_cap_echo(symbol)}' found.",
                hint="Search first, or check the spelling.")
        if match_total > 1:
            return _ambiguous_envelope(
                conn, symbol, matches, match_total, max_chars)
        root_rows = matches
        entry = {"type": "symbol", "symbol": symbol}
    else:
        scored, keywords, scan_capped = _question_candidates(
            conn, question)
        candidates_total = None if scan_capped else len(scored)
        candidates_capped = scan_capped \
            or len(scored) > _CANDIDATE_RETURN_CAP
        # Roots must clear a score floor (a name-token match, or
        # a third of the top score): weak substring/file matches
        # stay candidates for the caller to judge, they do not
        # silently become traversal roots.  The single best
        # candidate always roots, however weak.
        if scored:
            floor = max(10, scored[0][0] // 3)
            eligible = [item for item in scored
                        if item[0] >= floor] or scored[:1]
        else:
            eligible = []
        root_rows = [row for _, row, _ in eligible[:max_roots]]
        root_ids = {r[0] for r in root_rows}
        candidates = [{"id": row[0], "kind": row[2],
                       "file": row[3], "line_start": row[4],
                       "location": f"{row[3]}:{row[4]}",
                       "score": score, "matched_keywords": matched,
                       "is_root": row[0] in root_ids}
                      for score, row, matched
                      in scored[:_CANDIDATE_RETURN_CAP]]
        entry = {"type": "question", "question": question,
                 "keywords": keywords}

    fingerprint = _fingerprint({
        "tool": "explore", "entry": entry,
        "root_ids": [r[0] for r in root_rows],
        "direction": direction, "depth": depth,
        "max_roots": max_roots, "source": source,
        "max_source_lines": max_source_lines,
        "include_unresolved": include_unresolved})
    generation = _index_generation(conn)
    offset, code, message = _parse_cursor(
        cursor, "explore", generation, fingerprint)
    if code:
        return _error_envelope(conn, max_chars, code, message)
    # The serialized entry echoes caller text; cap it (the
    # fingerprint above used the full entry, and roots carry
    # the full IDs, so identity is not lost).
    if entry["type"] == "symbol":
        capped = _cap_echo(entry["symbol"], 160)
        if capped != entry["symbol"]:
            entry = {**entry, "symbol": capped,
                     "truncated": True}
    else:
        capped = _cap_echo(entry["question"], 256)
        if capped != entry["question"]:
            entry = {**entry, "question": capped,
                     "truncated": True}

    # Breadth-first traversal, server-side capped so a small
    # response budget never authorizes unbounded work.  Three
    # caps, all deterministic: _TRAVERSAL_CAP symbols,
    # _EDGE_CAP traversed edges collected, and
    # _EDGE_SCAN_CAP edge rows examined.  Hitting the symbol
    # or scan cap flags traversal_cap and nulls both totals;
    # hitting only the edge-collection cap flags edge_cap and
    # nulls edges_total (symbol discovery still completes).
    root_ids = [r[0] for r in root_rows]
    root_set = set(root_ids)
    nodes: dict = {}   # id -> [distance, ordering relation, paths, edge relations]
    traversed_edges: set = set()
    frontier = list(root_ids)
    visited = set(root_ids)
    traversal_capped = False
    edge_capped = False
    edges_examined = 0
    cur = conn.cursor()
    for distance in range(1, depth + 1):
        if not frontier or traversal_capped and \
                edges_examined >= _EDGE_SCAN_CAP:
            break
        next_frontier: list = []
        for node_id in sorted(frontier):
            if edges_examined >= _EDGE_SCAN_CAP:
                traversal_capped = True
                break
            found = []
            # Fetch is capped per node (deterministic order)
            # and by the remaining scan budget, so one hub
            # cannot make traversal unbounded; a fetch that
            # returns the cap+1 sentinel flags traversal_cap.
            fetch_cap = min(_TRAVERSAL_CAP + 1,
                            _EDGE_SCAN_CAP - edges_examined + 1)
            if direction in ("both", "callees"):
                rows = cur.execute(
                    "SELECT to_id, kind FROM edges "
                    "WHERE from_id = ? ORDER BY to_id, kind "
                    "LIMIT ?", (node_id, fetch_cap)).fetchall()
                if len(rows) >= fetch_cap:
                    traversal_capped = True
                found += [(node_id, r[0], r[1], "callee")
                          for r in rows]
            if direction in ("both", "callers"):
                rows = cur.execute(
                    "SELECT from_id, kind FROM edges "
                    "WHERE to_id = ? ORDER BY from_id, kind "
                    "LIMIT ?", (node_id, fetch_cap)).fetchall()
                if len(rows) >= fetch_cap:
                    traversal_capped = True
                found += [(r[0], node_id, r[1], "caller")
                          for r in rows]
            for frm, to, kind, relation in sorted(found):
                if edges_examined >= _EDGE_SCAN_CAP:
                    traversal_capped = True
                    break
                edges_examined += 1
                edge = (frm, to, kind)
                if edge in traversed_edges:
                    pass
                elif len(traversed_edges) < _EDGE_CAP:
                    traversed_edges.add(edge)
                else:
                    edge_capped = True
                neighbour = to if relation == "callee" else frm
                if neighbour in root_set:
                    continue
                edge_direction = "outgoing" if relation == "callee" else "incoming"
                edge_relation = (edge_direction, kind)
                if neighbour in nodes:
                    entry_node = nodes[neighbour]
                    if entry_node[0] == distance:
                        entry_node[2] = min(entry_node[2] + 1, 99)
                        if entry_node[1] != relation:
                            entry_node[1] = "mixed"
                        entry_node[3].add(edge_relation)
                    continue
                if len(nodes) >= _TRAVERSAL_CAP:
                    traversal_capped = True
                    continue
                nodes[neighbour] = [distance, relation, 1, {edge_relation}]
                if neighbour not in visited:
                    visited.add(neighbour)
                    next_frontier.append(neighbour)
        frontier = next_frontier

    relation_rank = {"caller": 0, "callee": 1, "mixed": 2}
    ordered_ids = sorted(
        nodes, key=lambda i: (nodes[i][0],
                              relation_rank[nodes[i][1]],
                              -min(nodes[i][2], 4), i))
    # Drop phantom neighbours (edge endpoints with no symbol
    # row in a crafted/legacy DB): they cannot be returned,
    # and counting them would stall cursor progress.
    rows_by_id = {}
    for i in range(0, len(ordered_ids), 500):
        chunk = ordered_ids[i:i + 500]
        placeholders = ",".join(["?"] * len(chunk))
        for row in cur.execute(
                "SELECT id, name, kind, file, line_start, "
                f"line_end FROM symbols WHERE id IN "
                f"({placeholders})", chunk):
            rows_by_id[row[0]] = row
    ordered_ids = [i for i in ordered_ids if i in rows_by_id]
    depth_reached = max((nodes[i][0] for i in ordered_ids),
                        default=0)
    if offset > len(ordered_ids):
        return _error_envelope(
            conn, max_chars, "INVALID_CURSOR",
            "Cursor offset is beyond this result; start again "
            "without a cursor.")

    cache = _SourceCache(conn, expected_root, os.getcwd())
    env = _envelope(conn, max_chars)
    env.update({"entry": entry, "roots": [], "candidates": [],
                "symbols": [], "edges": [], "unresolved": []})
    root_sources = []
    for row in root_rows:
        block, src = _symbol_block(conn, row, expected_root,
                                   cache=cache)
        block["source"] = None
        block["source_total_lines"] = \
            len(src.splitlines()) if src else 0
        env["roots"].append(block)
        root_sources.append(src)
    if not _fits(env, max_chars):
        # Root signatures are presentation, not identity:
        # shed them (flagged) before failing the budget.
        for block in env["roots"]:
            if block.get("signature"):
                block["signature"] = None
                block["signature_truncated"] = True
    if not _fits(env, max_chars):
        return _error_envelope(
            conn, max_chars, "BUDGET_TOO_SMALL",
            "max_chars cannot hold even the root entries; "
            "increase max_chars.")

    reasons: list = []
    if traversal_capped:
        reasons.append("traversal_cap")
    if edge_capped:
        reasons.append("edge_cap")
    if candidates_capped:
        reasons.append("candidate_cap")

    # Unresolved references from the roots are fetched (and
    # capped) before packing so their total is known when
    # reserving coverage overhead below.
    unresolved_items = []
    unresolved_capped = False
    if include_unresolved and root_ids:
        placeholders = ",".join(["?"] * len(root_ids))
        try:
            rows = cur.execute(
                "SELECT from_id, raw_target, kind, reason, "
                "owner_file FROM unresolved_edges WHERE "
                f"from_id IN ({placeholders}) ORDER BY "
                "from_id, raw_target, kind, reason LIMIT ?",
                root_ids + [_UNRESOLVED_CAP + 1]).fetchall()
        except sqlite3.Error:
            rows = []
        unresolved_capped = len(rows) > _UNRESOLVED_CAP
        if unresolved_capped:
            reasons.append("unresolved_cap")
            rows = rows[:_UNRESOLVED_CAP]
        unresolved_items = [
            {"from": r[0], "raw_target": r[1], "kind": r[2],
             "reason": r[3], "owner_file": r[4]} for r in rows]

    # Packing priority: symbols first — they are the result
    # the cursor pages through, and candidates/source must
    # never starve them into a no-progress BUDGET_TOO_SMALL.
    # Then edges, unresolved, question candidates (first
    # page only, like source windows), and root source
    # windows fill whatever is left.
    page_ids = ordered_ids[offset:offset + max_symbols]
    # Reserve final coverage/cursor overhead (placeholder
    # counts at maximum digit width) so packing accounts
    # for the whole envelope; see context_show.
    source_total_all = sum(b["source_total_lines"]
                           for b in env["roots"])
    env["coverage"].update({
        "depth_requested": depth,
        "depth_reached": depth_reached,
        "roots_returned": len(env["roots"]),
        "candidates_returned": len(candidates)
                               if offset == 0 else 0,
        "candidates_total": candidates_total,
        "symbols_returned": len(page_ids),
        "symbols_total": None if traversal_capped
                         else len(ordered_ids),
        "edges_returned": len(traversed_edges),
        "edges_total": None if traversal_capped or edge_capped
                       else len(traversed_edges),
        "unresolved_returned": len(unresolved_items),
        "unresolved_total": None if unresolved_capped
                            else len(unresolved_items),
        "source_lines_returned": min(
            source_total_all,
            max_source_lines * len(env["roots"])),
        "source_lines_total": source_total_all,
    })
    env["coverage"]["reasons"] = sorted(set(reasons) | {
        "max_chars", "max_symbols", "max_source_lines"})
    env["coverage"]["truncated"] = False
    if offset < len(ordered_ids):
        env["next_cursor"] = _make_cursor(
            "explore", generation, fingerprint, offset)
    packed = 0
    first_block = None
    for sym_id in page_ids:
        distance, _, paths, edge_relations = nodes[sym_id]
        relations = [{"direction": d, "kind": k}
                     for d, k in sorted(edge_relations)]
        relation = (_explore_relation_label(**relations[0])
                    if len(relations) == 1 else "mixed")
        block, _ = _symbol_block(
            conn, rows_by_id[sym_id], expected_root,
            with_signature=distance <= 1, cache=cache)
        block.update({"distance": distance, "relation": relation,
                      "paths": paths})
        # The existing caller/callee values already encode calls and direction.
        # Include explicit pairs when the label alone cannot carry both.
        if relation not in ("caller", "callee"):
            block["relations"] = relations
        if first_block is None:
            first_block = block
        env["symbols"].append(block)
        if not _fits(env, max_chars):
            env["symbols"].pop()
            break
        packed += 1
    if page_ids and packed == 0:
        # Shed signatures (first symbol, then roots) and
        # retry before failing: progress beats presentation.
        env["symbols"].append(first_block)
        if not _fits(env, max_chars) \
                and first_block.get("signature"):
            first_block["signature"] = None
            first_block["signature_truncated"] = True
        if not _fits(env, max_chars):
            for block in env["roots"]:
                if block.get("signature"):
                    block["signature"] = None
                    block["signature_truncated"] = True
        if _fits(env, max_chars):
            packed = 1
            reasons.append("max_chars")
        else:
            env["symbols"].pop()
            return _error_envelope(
                conn, max_chars, "BUDGET_TOO_SMALL",
                "max_chars cannot hold the next symbol entry "
                "whole; increase max_chars.")
    consumed = offset + packed
    if consumed >= len(ordered_ids):
        env["next_cursor"] = None
    if consumed < len(ordered_ids):
        env["next_cursor"] = _make_cursor(
            "explore", generation, fingerprint, consumed)
        reasons.append("max_symbols"
                       if packed == max_symbols
                       and offset + max_symbols < len(ordered_ids)
                       else "max_chars")

    # Edges incident to this page (or the roots) and
    # unresolved references from the roots, packed whole.
    page_set = set(page_ids[:packed]) | set(root_ids)
    edge_items = [{"from": frm, "to": to, "kind": kind}
                  for frm, to, kind in sorted(traversed_edges)
                  if frm in page_set or to in page_set]
    edges_packed = 0
    for item in edge_items:
        env["edges"].append(item)
        if not _fits(env, max_chars):
            env["edges"].pop()
            reasons.append("max_chars")
            break
        edges_packed += 1
    unresolved_packed = 0
    for item in unresolved_items:
        env["unresolved"].append(item)
        if not _fits(env, max_chars):
            env["unresolved"].pop()
            reasons.append("max_chars")
            break
        unresolved_packed += 1

    # Question candidates are proposals for judging the
    # roots; they ride the first page only and pack after
    # symbols/edges, so they can never starve the result.
    candidates_packed = 0
    if offset == 0:
        for cand in candidates:
            env["candidates"].append(cand)
            if not _fits(env, max_chars):
                env["candidates"].pop()
                reasons.append("max_chars")
                break
            candidates_packed += 1

    # Root source windows fill leftover space, first page
    # only (later pages continue the symbol order).
    packed_source: list = [[] for _ in root_rows]
    source_windows = []
    for block, src in zip(env["roots"], root_sources):
        if source == "root" and offset == 0 and src:
            lines, _ = _source_window(src, block["line_start"],
                                      max_source_lines)
        else:
            lines = []
        source_windows.append(lines)

    def pack_root_source(cap: int) -> None:
        progress = True
        while progress:
            progress = False
            for idx, lines in enumerate(source_windows):
                if len(packed_source[idx]) >= len(lines):
                    continue
                packed_source[idx].append(
                    lines[len(packed_source[idx])])
                block = env["roots"][idx]
                block["source"] = {
                    "start_line": block["line_start"],
                    "lines": packed_source[idx]}
                if _finalize(env, max_chars) > cap:
                    packed_source[idx].pop()
                    block["source"] = (
                        {"start_line": block["line_start"],
                         "lines": packed_source[idx]}
                        if packed_source[idx] else None)
                    continue
                progress = True

    if any(source_windows):
        pack_root_source(max_chars)
    source_returned = sum(len(p) for p in packed_source)
    source_total = sum(b["source_total_lines"]
                       for b in env["roots"])
    if source == "root" and offset == 0 and \
            source_total > source_returned and root_sources and \
            any(root_sources):
        reasons.append("max_source_lines"
                       if all(len(p) == len(w) for p, w in
                              zip(packed_source, source_windows))
                       and any(len(w) >= max_source_lines
                               for w in source_windows)
                       else "max_chars")
    env["coverage"].update({
        "depth_requested": depth,
        "depth_reached": depth_reached,
        "roots_returned": len(env["roots"]),
        "candidates_returned": candidates_packed,
        "candidates_total": candidates_total,
        "symbols_returned": packed,
        "symbols_total": None if traversal_capped
                         else len(ordered_ids),
        "edges_returned": edges_packed,
        "edges_total": None if traversal_capped or edge_capped
                       else len(traversed_edges),
        "unresolved_returned": unresolved_packed,
        "unresolved_total": None if unresolved_capped
                            else len(unresolved_items),
        "source_lines_returned": source_returned,
        "source_lines_total": source_total,
    })
    env["coverage"]["reasons"] = sorted(set(reasons))
    env["coverage"]["truncated"] = bool(reasons)
    # Final shed loop: coverage/cursor growth must not break
    # the budget.  Shed in reverse packing priority — source,
    # candidates, unresolved, edges, root signatures, then
    # symbols (rewinding the cursor) — never the flags, and
    # never so many symbols that the page makes no progress.
    while not _fits(env, max_chars):
        if any(packed_source):
            for idx in range(len(packed_source) - 1, -1, -1):
                if packed_source[idx]:
                    packed_source[idx].pop()
                    block = env["roots"][idx]
                    block["source"] = (
                        {"start_line": block["line_start"],
                         "lines": packed_source[idx]}
                        if packed_source[idx] else None)
                    break
            env["coverage"]["source_lines_returned"] = sum(
                len(p) for p in packed_source)
        elif env["candidates"]:
            env["candidates"].pop()
            candidates_packed -= 1
            env["coverage"]["candidates_returned"] = \
                candidates_packed
        elif env["unresolved"]:
            env["unresolved"].pop()
            unresolved_packed -= 1
            env["coverage"]["unresolved_returned"] = \
                unresolved_packed
        elif env["edges"]:
            env["edges"].pop()
            edges_packed -= 1
            env["coverage"]["edges_returned"] = edges_packed
        elif any(b.get("signature") for b in env["roots"]):
            for block in env["roots"]:
                if block.get("signature"):
                    block["signature"] = None
                    block["signature_truncated"] = True
        elif env["symbols"]:
            env["symbols"].pop()
            packed -= 1
            consumed -= 1
            env["coverage"]["symbols_returned"] = packed
            env["next_cursor"] = _make_cursor(
                "explore", generation, fingerprint, consumed)
        else:
            return _error_envelope(
                conn, max_chars, "BUDGET_TOO_SMALL",
                "max_chars cannot hold a valid explore "
                "envelope; increase max_chars.")
        if "max_chars" not in env["coverage"]["reasons"]:
            env["coverage"]["reasons"] = sorted(
                env["coverage"]["reasons"] + ["max_chars"])
            env["coverage"]["truncated"] = True
    if packed == 0 and offset < len(ordered_ids):
        return _error_envelope(
            conn, max_chars, "BUDGET_TOO_SMALL",
            "max_chars cannot hold the next symbol entry "
            "whole; increase max_chars.")
    _finalize(env, max_chars)
    return env


def _render_error_text(env: dict) -> str:
    error = env["error"]
    lines = [f"Error [{error['code']}]: {error['message']}"]
    for cand in error.get("candidates", []):
        lines.append(f"  - {cand['id']} ({cand['location']})")
    if env["coverage"].get("truncated"):
        lines.append("(candidate list truncated; "
                     "narrow the query)")
    if error.get("hint"):
        lines.append(f"Hint: {error['hint']}")
    return "\n".join(lines)


def _render_show_text(env: dict) -> str:
    if not env["ok"]:
        return _render_error_text(env)
    root = env["root"]
    lines = [f"=== {root['id']} ({root['location']}"
             f"-{root['line_end']}) ==="]
    status = root["source_status"]
    if status == "modified":
        lines.append("Warning: source changed since indexing; "
                     "re-run `codegraph index` (source withheld).")
    elif status == "missing":
        lines.append("Warning: source file is missing since "
                     "indexing; re-run `codegraph index` "
                     "(source withheld).")
    elif status != "fresh":
        lines.append(f"Warning: source could not be verified "
                     f"({status}); re-run `codegraph index` "
                     "(source withheld).")
    if env["index"]["complete"] is False:
        failed = ", ".join(env["index"]["failed"])
        if env["index"].get("failed_truncated"):
            failed += (f", and "
                       f"{env['index']['failed_count'] - len(env['index']['failed'])}"
                       " more")
        lines.append("Warning: index is incomplete (could not "
                     "read " + failed
                     + "); callers/callees may be missing.")
    elif env["index"]["complete"] is None:
        lines.append("Warning: index completeness is unknown; "
                     "callers/callees may be missing.")
    if root.get("signature"):
        lines.append(root["signature"])
    for relation, label in (("extends", "Extends"),
                            ("callers", "Called by"),
                            ("callees", "Calls")):
        items = env[relation]
        total = env["coverage"]["relations"].get(
            relation, {}).get("total", len(items))
        if items or total:
            lines.append(f"{label} ({len(items)} of {total}):")
            for item in items:
                lines.append(f"  - {item['id']} "
                             f"({item['location']})")
    if env["unresolved"] or env["coverage"]["relations"].get(
            "unresolved", {}).get("total"):
        total = env["coverage"]["relations"]["unresolved"]["total"]
        lines.append(f"Unresolved references "
                     f"({len(env['unresolved'])} of {total}):")
        for item in env["unresolved"]:
            lines.append(f"  - {item['raw_target']} "
                         f"[{item['reason']}]")
    if root.get("source"):
        lines.append("\n--- Source ---")
        for entry in root["source"]["lines"]:
            lines.append(f"{entry['line']:>5}  {entry['text']}")
    if env["coverage"]["truncated"]:
        lines.append("(truncated: "
                     + ", ".join(env["coverage"]["reasons"])
                     + "; use --json with a larger --max-chars"
                     + (" or --cursor to continue)"
                        if env["next_cursor"] else ")"))
    return "\n".join(lines)


def _explore_relation_label(direction: str, kind: str) -> str:
    if kind == "calls":
        return "caller" if direction == "incoming" else "callee"
    if kind == "extends":
        return "subclass" if direction == "incoming" else "superclass"
    return f"{direction} {kind}"


def _render_explore_text(env: dict) -> str:
    if not env["ok"]:
        return _render_error_text(env)
    entry = env["entry"]
    if entry["type"] == "question":
        lines = [f"Explore question: {entry['question']}",
                 "Keywords: " + ", ".join(entry["keywords"])]
        if env["candidates"]:
            lines.append("Candidates (ranked proposals, not "
                         "identity claims):")
            for cand in env["candidates"]:
                marker = " [root]" if cand["is_root"] else ""
                lines.append(
                    f"  - {cand['id']} ({cand['location']}) "
                    f"score {cand['score']}{marker}")
        if not env["roots"]:
            lines.append("No candidate symbols matched the "
                         "question keywords.")
    else:
        lines = [f"Explore: {entry['symbol']}"]
    if env["index"]["complete"] is False:
        lines.append("Warning: index is incomplete; results "
                     "may be partial.")
    elif env["index"]["complete"] is None:
        lines.append("Warning: index completeness is unknown; "
                     "results may be partial.")
    for root in env["roots"]:
        lines.append(f"Root: {root['id']} ({root['location']})"
                     f" [{root['source_status']}]")
        if root.get("signature"):
            lines.append(f"  {root['signature']}")
        if root.get("source"):
            for entry_line in root["source"]["lines"]:
                lines.append(f"{entry_line['line']:>5}  "
                             f"{entry_line['text']}")
    coverage = env["coverage"]
    if env["symbols"] or coverage.get("symbols_total"):
        lines.append(
            f"Symbols ({coverage['symbols_returned']} of "
            f"{coverage['symbols_total']}):")
        for sym in env["symbols"]:
            labels = ", ".join(_explore_relation_label(**item)
                               for item in sym.get("relations", []))
            lines.append(
                f"  - [{labels or sym['relation']} d{sym['distance']}] "
                f"{sym['id']} ({sym['location']})")
    if env["unresolved"]:
        lines.append(f"Unresolved references from roots "
                     f"({len(env['unresolved'])} of "
                     f"{coverage['unresolved_total']}):")
        for item in env["unresolved"]:
            lines.append(f"  - {item['raw_target']} "
                         f"[{item['reason']}]")
    if coverage["truncated"]:
        lines.append("(truncated: "
                     + ", ".join(coverage["reasons"])
                     + "; use --json with a larger --max-chars"
                     + (" or --cursor to continue)"
                        if env["next_cursor"] else ")"))
    return "\n".join(lines)


def query_show(conn: sqlite3.Connection, symbol: str,
               as_json: bool = False,
               expected_root: Optional[str] = None,
               **kwargs) -> str:
    """Show one symbol: structured envelope as JSON, or the
    text rendering of the same envelope.  Extra keyword
    arguments are context_show's budget/pagination options."""
    env = context_show(conn, symbol, expected_root=expected_root,
                       **kwargs)
    return _dumps(env) if as_json else _render_show_text(env)


def query_explore(conn: sqlite3.Connection, symbol: Any = None,
                  question: Any = None, as_json: bool = False,
                  expected_root: Optional[str] = None,
                  **kwargs) -> str:
    """Explore from a symbol or a question: structured
    envelope as JSON, or its text rendering."""
    env = context_explore(conn, symbol, question,
                          expected_root=expected_root, **kwargs)
    return _dumps(env) if as_json else _render_explore_text(env)


def _graph_counts(conn: sqlite3.Connection) -> tuple:
    cur = conn.cursor()
    n_files = cur.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    n_syms  = cur.execute("SELECT COUNT(*) FROM symbols WHERE kind != 'file'").fetchone()[0]
    edge_kinds = dict(cur.execute("SELECT kind, COUNT(*) FROM edges GROUP BY kind").fetchall())
    return n_files, n_syms, sum(edge_kinds.values()), edge_kinds


def diagnose_index(db_path: Optional[str] = None) -> dict:
    """Inspect a snapshot without creating, migrating or rebuilding the index."""
    result = dict(status="ok", error=None, db_path=db_path, project_root=None,
                  schema_version=None, id_version=None, resolver_version=None,
                  git_boundary="unknown",
                  index_complete=None, index_failed=None, counts=None,
                  edges_by_kind=None, foreign_key_violations=None)
    try:
        path, _ = _find_db_bound(db_path)
        result["db_path"] = os.path.abspath(path)
        conn = connect_readonly(path)
        try:
            conn.execute("BEGIN")
            try:
                healthy = conn.execute("PRAGMA quick_check").fetchone() == ("ok",)
            except sqlite3.DatabaseError as exc:
                result.update(status="broken", error=str(exc))
                return result
            if not healthy:
                result.update(status="broken", error="SQLite quick check failed")
                return result
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            # There is no numeric schema marker. Use the same layout
            # check as the indexer's migration decision.
            current = _is_current_schema(conn, tables)
            result["schema_version"] = "current" if current else "legacy"
            if "meta" in tables:
                metadata = dict(conn.execute(
                    "SELECT key, value FROM meta WHERE key IN "
                    "('project_root', 'id_version', 'resolver_version', "
                    "'git_boundary')"))
                # Informational only: normalise before the type
                # check so this field can never flip the verdict.
                # A fallback (or unknown) boundary is a legitimate
                # index, never "incomplete" or "unreadable".
                result["git_boundary"] = _git_boundary_value(
                    metadata.pop("git_boundary", None))
                if any(v is not None and not isinstance(v, str) for v in metadata.values()):
                    raise ValueError("Expected text in index metadata")
                result.update(metadata)
                result["index_complete"], result["index_failed"] = _index_completeness(
                    conn, strict=True)
            files, symbols, edges, kinds = _graph_counts(conn)
            if any(not isinstance(k, str) for k in kinds):
                raise ValueError("Expected text for edge kinds")
            violations = sum(1 for _ in conn.execute("PRAGMA foreign_key_check"))
            result.update(counts=dict(files=files, symbols=symbols, edges=edges),
                          edges_by_kind=kinds, foreign_key_violations=violations)
            if violations:
                result.update(status="broken", error="Foreign key check failed")
            elif (not current or result["id_version"] != ID_VERSION
                  or result["resolver_version"] != RESOLVER_VERSION):
                result.update(status="outdated", error="Version mismatch. Rebuild with "
                              "codegraph index <project> --force")
            elif not (result["project_root"] or "").strip() or result["index_complete"] is None:
                result.update(status="unreadable", error="Missing or inconsistent index metadata")
            elif result["index_complete"] is False:
                result.update(status="incomplete", error="Some files could not be indexed")
        finally:
            conn.close()
    except FileNotFoundError as exc:
        result.update(status="missing", error=str(exc))
    except (OSError, sqlite3.Error, ValueError) as exc:
        result.update(status="unreadable", error=str(exc))
    return result


def query_stats(conn: sqlite3.Connection, as_json: bool = False) -> str:
    cur = conn.cursor()
    n_files, n_syms, n_edges, edge_kinds = _graph_counts(conn)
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
            "SELECT key, value FROM meta WHERE key IN "
            "('project_root', 'indexed_at', 'git_boundary')"
        ).fetchall())
    except sqlite3.Error:
        meta = {}  # pre-meta legacy DB: unknown, not an error
    # Persisted completeness: complete is True/False, or None for
    # DBs indexed before it was recorded (unknown, never assumed).
    complete, failed = _index_completeness(conn)
    out = {"files": n_files, "symbols": n_syms, "edges": n_edges,
           "generation": _index_generation(conn),
           "edge_kinds": edge_kinds,
           "unresolved": n_unresolved,
           "unresolved_reasons": unresolved_reasons,
           "project_root": meta.get("project_root"),
           "indexed_at": meta.get("indexed_at"),
           "git_boundary": _git_boundary_value(meta.get("git_boundary")),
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
    text += f"\nGit boundary: {_git_boundary_note(out['git_boundary'])}"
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
    still detected.  Root `go.mod` / `.litecodegraph.json` and project
    `package.json` boundaries are watched too, since they steer resolution.  Returns the number
    of reindexes.
    """
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("interval must be finite and greater than 0 seconds")

    project_dir = str(Path(project_dir).expanduser().resolve())
    db_path = default_db_path(project_dir) if db_path is None else os.path.expanduser(db_path)

    config_files = {"go.mod", ".litecodegraph.json"}

    root_resolved = Path(project_dir).resolve()

    def snapshot() -> dict:
        snap = {}
        git_files = _git_visible_paths(project_dir)
        git_dirs = (_git_visible_directories(git_files)
                    if git_files is not None else None)
        for root, dirs, files in os.walk(project_dir):
            # Same traversal exclusions as indexing: virtualenv markers,
            # Git-ignored paths, and directory symlinks are never scanned.
            rel_root = Path(root).relative_to(root_resolved).as_posix()
            package_rel = (rel_root + "/package.json"
                           if rel_root != "." else "package.json")
            if ("package.json" in files or "package.json" in dirs) and (
                    git_files is None or package_rel in git_files):
                manifest = Path(root) / "package.json"
                snap[os.path.relpath(manifest, project_dir)] = _js_package_type(manifest)
            dirs[:] = [
                d for d in dirs
                if not d.startswith(".")
                and d not in ("__pycache__", "node_modules", "venv", ".venv")
                and not _is_python_venv_dir(os.path.join(root, d))
                and not os.path.islink(os.path.join(root, d))
                and (git_dirs is None or
                     ((rel_root + "/" + d) if rel_root != "." else d)
                     in git_dirs)
            ]
            for f in files:
                full = os.path.join(root, f)
                rel = os.path.relpath(full, project_dir).replace(os.sep, "/")
                if (git_files is not None and rel not in git_files
                        and rel not in config_files and f != ".gitignore"):
                    continue
                if (Path(f).suffix.lower() not in SUPPORTED_EXTENSIONS
                        and rel not in config_files and f != ".gitignore"):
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
                snap[rel] = (st.st_mtime_ns, st.st_size, digest,
                             Path(f).suffix.lower() in JS_EXTENSIONS and os.path.islink(full))
        return snap

    # Baseline BEFORE the initial index, then re-check: a change
    # landing during that index is detected and reindexed, not
    # silently absorbed into the baseline.
    #
    # Another index run holding the DB lock past the wait bound is
    # not fatal to watch: warn, keep the baseline where it was (so
    # the change is retried next poll, not absorbed), and do not
    # count a reindex that never ran.  If even the initial index
    # times out, baseline=None is the sentinel for "no successful
    # index yet": the first poll reindexes unconditionally, since
    # there is no trustworthy baseline to diff against.
    baseline = snapshot()
    try:
        index_project(project_dir, db_path, force=False)
    except IndexLockTimeout as e:
        if not quiet:
            print(f"warning: {e}; will retry on the next poll")
        baseline = None
    if baseline is not None:
        current = snapshot()
        if current != baseline:
            try:
                index_project(project_dir, db_path, force=False)
                baseline = current
            except IndexLockTimeout as e:
                if not quiet:
                    print(f"warning: {e}; will retry on the next poll")
                baseline = None
    if not quiet:
        print(f"Watching {project_dir} → {db_path} (poll {interval}s, Ctrl-C to stop)")

    reindexes = 0
    try:
        while True:
            time.sleep(interval)
            current = snapshot()
            if baseline is None:
                changed = []
            else:
                changed = (
                    [p for p, m in current.items() if baseline.get(p) != m]
                    + [p for p in baseline if p not in current]
                )
            if baseline is None or changed:
                try:
                    result = index_project(project_dir, db_path, force=False)
                except IndexLockTimeout as e:
                    if not quiet:
                        print(f"warning: {e}; will retry on the next poll")
                else:
                    if baseline is not None:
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
