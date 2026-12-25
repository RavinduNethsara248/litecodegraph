> **Archived.** This was the v0.3.0 milestone plan, kept for history.
> All three features shipped; current behavior is documented in
> [../how-it-works.md](../how-it-works.md) and the
> [CHANGELOG](../../CHANGELOG.md). Note one plan detail that did not
> ship as written: re-export following is always on (there is no
> `--resolve-reexports` flag).

# v0.3.0 Milestone

Focus: close the "unresolvable import" gap that static resolution can't
cross on its own. Three features, ordered by value-to-effort.

## 1. import_map config — ✅ implemented
A small optional JSON file that maps import prefixes to on-disk roots,
letting the resolver correct cases where the *import name* and the
*filesystem layout* disagree (the `headroom.proxy.server` vs
`headroom/proxy/server.py` mismatch, 3,774 unresolved edges measured).

- File: `.litecodegraph.json` at the project root, or `--import-map <path>`.
- Shape:
  ```json
  {
    "import_map": {
      "headroom": "headroom/",
      "myorg": "crates/myorg/"
    }
  }
  ```
  Meaning: an import starting with `headroom.` resolves against the
  `headroom/` directory instead of the repo root.
- CLI: `codegraph index <dir> --import-map .litecodegraph.json`
- Resolver applies the mapping *before* the dotted→path conversion.
- Ships with a test using a synthetic mismatch fixture.

## 2. Re-export chain following (bounded) — ✅ implemented
> Shipped in this dev cycle. Single-hop pass `resolve_reexport_edges()`:
> for each unresolved `calls`/`extends` target `file::name`, if `file`
> re-exports `name` (recorded in `_REEXPORTS` during extraction), the edge
> is redirected to the defining module. Verified on headroom: `ProxyConfig`
> edges now resolve to `headroom/proxy/models.py` (58 edges, was 0).
> `index_project()` result now includes a `reexports_followed` count.
>
> Remaining (deferred): depth >1 chains, wildcard `import *` re-exports,
> and relative-import re-export targets (the resolver mangles a leading `.`).
When a symbol isn't defined in the module an import points at, look for a
`from X import Y` / `import Y` *in that module* and follow the chain one
level, so `from headroom.proxy.server import ProxyConfig` (where server.py
re-exports it from models.py) resolves to `headroom/proxy/models.py::ProxyConfig`.
- Depth-limited to 2 hops to stay deterministic + fast.
- Off by default; enable with `--resolve-reexports`.
- Only fires when the direct target is unresolved (no behavior change
  otherwise).

## 3. `codegraph diff` — ✅ implemented
Compare two index DBs (or an index vs. the same project re-indexed after a
change) and report:
- new / removed symbols
- new / removed / changed edges
- a per-file "impact" summary (which files gained/lost call edges)
- Use case: PR review — "what did this commit's changes do to the call
  graph?" `codegraph diff before.db after.db`.

## Out of scope for v0.3
- Embeddings / semantic search (deliberately deterministic-only)
- Watching via inotify/FSEvents (keep the zero-dep polling watcher)
- Multi-repo / monorepo-wide cross-project graphs
