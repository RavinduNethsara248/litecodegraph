# Changelog

All notable changes to litecodegraph. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## Unreleased

### Changed
- **Breaking:** `search --json` prints an object instead of a bare list:
  `query`, `results` (the same rows as before), exact `total`, `truncated`,
  and `index_complete`/`index_failed`. Read `results` where a script read the
  list. The completeness warning on stderr is gone, since the payload carries it.
- `search` output is capped at 30 symbols by default for every kind of query
  (`--limit` CLI, `limit` MCP, at least 1, no maximum). Qualified-name lookups
  had no cap, full-text and substring matches stopped at 30 without saying so.
  Text adds a `(+ N more)` line.
- Re-indexing an unchanged project is now a no-op short-circuit: every file
  is hash-verified (mtime/size are never trusted alone, and a touched but
  identical file is unchanged), and when the stored markers are exactly
  current the run publishes only metadata (`indexed_at`, git-boundary mode,
  dependency backfill, mtime/size drift), keeps the stored generation
  (trusted as stored, shape-checked only; `--force` repairs an untrusted
  DB) so cursors stay valid, and skips resolution, edge revalidation and
  the FTS rebuild. Anything less exact takes the full path and re-stamps
  the DB.
- The index result's `db` is now the canonical DB path (symlinks resolved),
  matching the path the index lockfile is taken on.
- `blast` now caps `hops` at 10 (range 1–10, default 2). Passing `--hops`
  above 10 in the CLI or `hops` above 10 in MCP `codegraph_blast` fails
  with `hops must be at most 10`, and the MCP schema sets `maximum: 10`.
- `callers`/`blast` output is now capped at 200 shown per matched symbol /
  per hop by default (`--limit` CLI, `limit` MCP, at least 1, no maximum).
  JSON always reports exact `total`/`truncated` (plus per-candidate totals
  and blast `hop_totals`); text adds a `(+ N more)` line. Nothing is
  silently dropped.
- Rust bare calls through wildcard imports now resolve to a unique local
  function. Competing targets stay unresolved. Existing indexes rebuild once.
- **Index visibility:** exclude Python virtual environments (detected by
  `pyvenv.cfg`) and Git-ignored files while retaining tracked files; document
  that Git-based listing does not recurse into nested repositories or submodules.
- Rust methods from different specializations of the same trait now have
  distinct IDs. Existing indexes rebuild once on the next index or watch run.

### Added
- **Software Factory Lite guards.** A docs-claims lint in the test
  suite now fails if README/docs mention a `--flag` the CLI does not
  have. `scripts/check_pr_guards.py` enforces CHANGELOG entries and
  `RESOLVER_VERSION` bumps (never backwards) per PR, and a ready-to-copy
  workflow (`docs/release-workflows/factory-guards.yml.ready`) also
  warns on PRs that become conflicted — both activate once the
  maintainer copies that file into `.github/workflows/`. The one
  wall-clock timing test is marked `timing` with a bound that catches
  exponential blowups without flaking on loaded runners.
- JavaScript and TypeScript classes now have an `extends` edge to their base,
  local or imported. A base that is not established is recorded unresolved.
  Existing indexes rebuild once on the next index or watch run.
- `codegraph doctor` checks index health and reports parser versions in text or JSON.
- Git-boundary mode (`git` vs filesystem-walk `fallback`) is stored in index
  metadata, returned in the index result, and shown by `stats` and `doctor`;
  databases with no recorded mode report `unknown`. Fallback is never
  treated as incomplete.

### Fixed
- **Legacy validation pass.** The legacy MCP tools
  (`codegraph_index`/`search`/`callers`/`blast`/`stats`) now validate
  every argument before any DB lookup or indexing — required
  query/symbol/target text (non-empty, at most 2048 characters, no
  lone surrogates), index `path`, `db` (non-empty string or null),
  `force` (a real boolean, so `"false"` no longer rebuilds) and
  `limit`/`hops` — collecting all problems into one plain-text
  `ERROR: ...` `isError` result instead of a KeyError, a silently
  defaulted value, or a missing-index error masking the real
  problem; unknown arguments are still ignored and no schema
  changed. The same text contract now applies in core
  `query_search`/`query_callers`/`query_blast` (ValueError) and the
  CLI `search`/`callers`/`blast` commands (clean stderr error,
  exit 1, before the DB lookup, in text and `--json` mode), and
  `index_project` rejects a non-boolean `force`. Search's LIKE
  fallback now escapes `\`, `%` and `_`, so those characters match
  literally instead of widening the match. A truthy non-object
  import map (e.g. a list config) is a clean
  `invalid import map: expected object, got ...` error instead of
  a traceback, while falsy configs (`[]`, `null`,
  `{"import_map": null}`) still mean no remapping.
- Concurrent index runs on the same DB are now serialized by an OS advisory
  lockfile (`<db>.lock`, never deleted; a crashed holder's lock is released
  by the kernel). A second run waits up to 30 seconds, then fails naming the
  holder pid and lock file without touching the DB; `watch` warns and
  retries on its next poll. Queries stay lock-free and read-only, and SQLite
  connections set a 5-second `busy_timeout` (journal mode unchanged).
- Python package imports resolve calls through a unique submodule or package
  symbol. Competing bindings remain unresolved.

### Removed
- Removed dead code with no behavior change: a duplicate `id_index` in the
  GraphML export, a local `time` import in `watch_project`, and unused
  imports (`sys` in `core.py`, `os` in `mcp.py`).

## 0.6.1 — 2026-12-27

### Fixed
- **Unresolved references no longer promote to edges by
  spelling** (#58). External, ambiguous, unknown-receiver and
  incomplete-index unresolved rows stay unresolved; promotion
  requires an eligible reason, candidate provenance and an
  exact indexed symbol.
- **Resolver changes invalidate old indexes** (#59).
  `RESOLVER_VERSION` is persisted with the index; a missing or
  mismatched marker triggers a one-time atomic rebuild instead
  of serving stale resolution results.
- **Comment-separated JS re-exports invalidate correctly**
  (#60). Module specifiers now come from tree-sitter syntax
  rather than regex, so incremental indexing matches a forced
  rebuild.
- **Explore labels preserve relation kind** (#62, @shi1720).
  Subclass/superclass/implements neighbours are no longer
  mislabelled as callers/callees; non-call and mixed relations
  carry a `relations` array.
- **MCP legacy tools report unknown symbols as errors**
  (#61, @shi1720). `codegraph_callers`/`codegraph_blast`
  return `isError: true` for a missing target instead of a
  successful empty result.
- **CLI numeric arguments are validated** (#51, @shi1720).
  Invalid `--hops` and watch `--interval` values fail with a
  clean error instead of silent empty output or a traceback.
- **Changelog/release-gate trap removed** (#65, @leofratu).
  Contributors can add Unreleased entries without breaking the
  release tests; tagging with a non-empty Unreleased is still
  blocked by the release gate.

### Added
- **Mermaid export for explore** (#64, @leofratu).
  `codegraph explore <symbol> --format mermaid` renders the
  bounded explore page as a flowchart with edge-kind labels,
  escaped names, and truncation/incomplete-index comments.
  Unresolved references are excluded.
- **CommonJS export resolution** (#63, @axmeliee; require
  edges #41). `require()` calls resolve into proven
  `module.exports` / `exports.name` targets, including direct
  calls and `new C()`; `.default()` resolves only when
  explicitly exported. Symlink or unreadable-`package.json`
  sources stay unresolved rather than guessed.
- **Contributor documentation** (#37/#38 @rajumuke-dev,
  #39 @shi1720, #40 @Jackson33bo): FAQ updated to 7 MCP
  tools, CLI `--help` text, quickstart `show`/`explore`
  examples, a synced README CLI synopsis, and module
  docstrings pointing at live CLI help (#57, @shi1720).
  CONTRIBUTING improved (#28).

## 0.6.0 — 2026-12-26

### Added
- **Structured show/explore: one-call budgeted context for
  agents** (CLI `show` upgraded, new CLI `explore`, MCP
  `codegraph_show` + `codegraph_explore` — 7 tools).
  Both return a versioned envelope (`schema_version: 1`):
  root symbol(s) with signature, `file:line` and a numbered
  source window; callers/callees/extends/unresolved (show) or
  breadth-first symbols + edges (explore), all with full IDs.
  `explore` accepts a symbol or a question — keywords are
  matched deterministically against names/qualified
  names/paths (no embeddings/LLM), ranked candidates above a
  score floor become multi-root traversal roots (the single
  best candidate always roots, however weak — the floor's one
  exception; candidate scan capped at 500 rows, at most 10
  candidates returned, first page only, packed after symbols
  so they cannot starve them), and
  candidates stay labelled proposals; an ambiguous symbol
  lookup still returns candidates, never a ranked pick.
  `max_chars` (default 12000, 2048–100000) bounds the exact
  escaped serialized JSON, error envelopes included (echoed
  symbols/questions/DB paths and validation messages are
  capped; `index.failed` is a bounded sample with
  `failed_count`/`failed_truncated`); items pack whole (IDs
  never truncated), `coverage` flags truncation with reasons
  and returned/total counts, and `next_cursor` paginates the
  deterministic order pinned to the index generation (a new
  content hash of the stored graph, also in `stats`/index
  results; a no-op reindex keeps it, a changed graph makes
  old cursors `STALE_CURSOR`; cursors are unsigned but the
  offset is validated against the result length). Traversal
  caps: 2000 symbols, 4000 traversed edges, 20000 edge rows
  examined. Stale/missing/unverified
  source and signatures are withheld and labelled;
  completeness rides in the envelope. Errors are structured
  (`ok: false`, `error.code`); unknown MCP arguments are
  rejected. **Breaking:** `show --json` now returns this
  envelope instead of the old flat object (`source` string
  and ID-list `callers`/`callees` are replaced by
  `root.source` numbered lines and structured relation
  entries; `symbol`/`stale`/`source_status`/
  `index_complete`/`index_failed` are kept), it is compact
  rather than pretty-printed, and CLI `show`/`explore` exit
  nonzero on a structured error. **Breaking (text):** CLI
  `show` text is now a rendering of the envelope — full-ID
  header, signature line, relations as full IDs with
  `(returned of total)` counts (was shortened names capped
  at 10), an unresolved section, numbered budget-capped
  source (was the whole unnumbered body), a truncation note,
  and `Error [CODE]: ...` errors; scripts parsing text
  `show` should move to `--json`. Descoped, documented:
  edges/unresolved/candidates have no cursor of their own
  (raise `max_chars`), signatures only for roots/direct
  neighbours, source windows and candidates on the first
  page only.
- **Resolver quality: JS default/extensionless/re-export,
  Go sibling-package, Python module-level re-exports**
  (external audit G02/G04/G05/G10; G03/G09 already held and
  are now regression-tested in the differential harness).
  A JS default import resolves through the target file's
  export table under any alias (anonymous defaults are
  addressable as `file::default`); re-export and `export *`
  chains resolve to the defining symbol (two star sources
  exporting one name, or ambiguity inside a star chain, is
  `ambiguous_symbol`; `export * as ns` and import-then-export
  facades resolve through, and `export *` diamonds are
  memoized; a chain deeper than 100 export-table hops, or a
  target whose export table cannot be read, is
  `ambiguous_symbol`, never a by-name edge to an
  intermediate file's same-named local; TS type-only
  imports/exports (`import type {calc}`, `import {type
  calc}`, default/namespace forms, `export type {calc}
  from ...`, `export {type calc}`, local `export type
  {calc}`, `export type * from ...`, and a declaration
  export `export type calc = ...` / `export interface
  calc {}` shadowing a same-named non-exported local,
  including through an `export *` barrel) bind no value,
  in a `.js` file as in `.ts` (TS syntax in `.js` is
  parsed as TypeScript), so a call through one is
  `missing_symbol` with the call-site spelling as raw
  target, while the value half of a mixed import/export
  and a binding actually named `type` (re-exported,
  locally exported, or facaded) still resolve); an
  extensionless
  specifier resolves only when exactly one eligible indexed
  candidate file exists (several `ambiguous_symbol`, none
  `missing_module`, explicit extensions exact). Go bare
  calls, known-type methods, and type-named methods resolve
  to sibling files of the same package (same directory and
  package clause; `_test.go` declarations are invisible to
  non-test callers, shadowed names are `unknown_receiver`,
  missing names `missing_symbol`, builtins produce no row
  unless shadowed by a sibling declaration). Python
  re-exports are module-level only, so a nested import no
  longer redirects another file's reference; conditional
  import bindings (try/except or if/else differing targets,
  a lone `if False:` import) are `ambiguous_symbol`, never a
  redirect to the fallback branch. Package membership is
  read from the parsed Go package clause. The index result
  gains `js_imports_resolved`. Documented limits: JS
  `require`/heritage edges, named imports of non-exported
  symbols resolving by name, imported-binding copies, Go dot
  imports, func-valued variables, promoted/interface
  methods, and build tags (see docs/languages.md).
  Resolver semantics changed, so `id_version` is now `4`:
  an older DB is force-reindexed once on the next index.
- **File blast radius seeds declarations; JSON carries full
  IDs** (external audit C05/C10). `blast <file>` seeds every
  declaration in the file (JSON `seed_ids`), not just module
  level; intra-file callers are seeds, not affected nodes,
  and an unknown target is an error instead of empty
  success. `blast` hops and `callers`/`show`
  callers/callees/extends in JSON are now canonical full
  symbol IDs instead of shortened display names (text output
  unchanged) — a breaking change for JSON consumers that
  parsed the shortened forms.
- **Graph integrity: unresolved references are stored separately
  from edges** (external audit C01/G01/G06–G08). Every candidate
  reference is validated at insert: only references whose
  endpoints both exist become `edges` rows; the rest land in a
  new `unresolved_edges` table (`from_id`, `raw_target`, `kind`,
  `reason`, `owner_file`) with reasons `missing_module`,
  `missing_symbol`, `ambiguous_symbol`, `unknown_receiver`,
  `external`, or `incomplete_index`. A renamed JS default import
  and an import of a missing Python module therefore produce no
  dangling edge. `stats` reports `unresolved` /
  `unresolved_reasons` (additive; `null` on a legacy DB),
  `export --format json` gains `unresolved_edges` and
  `owner_file` per edge, `diff` reports unresolved movement, and
  the index result gains `unresolved` / `edges_demoted` /
  `unresolved_promoted`. GraphML contains resolved edges only.
  JS bare-specifier imports (`react`, `@org/pkg`, incl. namespace
  imports) and Rust `std`/`core`/`alloc` references are recorded
  with reason `external`, like Go non-module imports; a Python
  or Rust import of an absent module is `missing_module`, since
  a stdlib/third-party module and a missing local module look
  alike in one file.
- **Owner-driven purge with foreign keys.** Edges and unresolved
  rows carry `owner_file` (the declaration site's file — for a
  Rust `implements` edge, the impl file). Reindexing/deleting a
  file purges only facts it owns; incoming edges owned by other
  files are demoted to `unresolved_edges` when their target
  vanishes and promoted back when it reappears, never
  cascade-deleted. Endpoint FKs are deferred `NO ACTION`;
  `symbols.file` and `owner_file` cascade on file deletion.
  Pre-integrity (v0.5.2) DBs are migrated atomically when opened
  for writing — valid rows preserved, dangling legacy edges
  moved to `unresolved_edges` with reasons, ownerless edges
  dropped and counted in `meta.migration_dropped_edges` — and
  force-reindexed once on the next index for the new ID scheme.
  Queries remain read-only and never migrate.
- **`@module` sentinel and trait-qualified Rust IDs** (ID scheme
  3): module-level references use `file::@module`, so a real
  `def file()` no longer collides with the synthetic file node;
  Rust trait-impl methods are `file::<Type as Trait>::method`,
  distinct per trait and from the inherent `Type::method`, and
  `self.`/`Self::` resolution inside a trait impl is trait-aware.

- **Release gating checks** (`scripts/check_release.py`; the
  consistency half runs in the test suite, the built-wheel half
  in the pre-tag step): pyproject, package `__version__`, and the latest
  CHANGELOG heading must agree, a `--tag vX.Y.Z` argument must match
  the package version, and a built wheel is checked for stray top-level
  packages, its `.dist-info` name/version, and the `codegraph`
  entry point. The CI Python matrix, release-workflow
  test gate, and Trusted Publishing are prepared as ready-to-land
  files in `docs/release-workflows/` with web-editor instructions in
  `docs/releasing.md` — they are **not** landed yet, because the
  current tooling cannot push workflow files; releases still publish
  from the existing tag workflow until those land.

### Fixed
- **Unknown-receiver calls are never attributed by unique name**
  (C09/G08, all languages): `client.send()` is recorded
  `unknown_receiver` even when exactly one class defines `send`.
  Known receivers still resolve: `self`/`this`, explicit
  containers, constructor calls, straightforward local
  assignment to a known constructor (`x = Client(); x.send()`
  and JS/Go/Rust equivalents), typed Go/Rust parameters, and
  the Go receiver variable. That local evidence is invalidated
  by every rebinding form, not just plain reassignment:
  augmented, update (`x++`/`h++`), and compound (`x += 1`)
  reassignment; parameters in all forms (typed, defaulted,
  `*args`/`**kwargs`, rest, destructured, TS
  required/optional); lambda/closure/func-literal parameters;
  `for`/range/comprehension targets; tuple/destructuring
  unpacking and assignment (including Rust shorthand field
  patterns, `let Point { x } = p`); walrus;
  `with`/`except`/`catch` bindings; `del`; imports and Rust
  `use` declarations; Python `match` captures and `type x =
  ...` aliases (generic and module-level shadowing included);
  nested def/class/function names; Go multi-assign,
  type-switch and `if`/`switch`/`select` init bindings; and
  Rust pattern bindings (`let`/`for`/`match`/`if let`/`while
  let`) and `const`/`static`/`type`/`mod`/`fn` item
  declarations. A local name shadowing an explicit
  module/package/container/import (Go `utils := makeThing();
  utils.Compute()`, `Handler := makeThing(); Handler.Serve()`,
  Python `os = make(); os.getcwd()`, JS parameter/declaration
  shadowing a class) is recorded `unknown_receiver`, never an
  edge to the shadowed target; an explicit container, known
  local type, or `self`/`this` receiver without the method is
  recorded `missing_symbol` in every language. JS nested
  function declarations hoist and `let`/`const`/`class`
  bindings shadow in TDZ (and `var` hoists to the function),
  so calls before the declaration point do not see outer
  evidence. Block-scoped shadows restore the outer evidence
  after the block; closures still inherit it, but lose it
  conservatively if the name is rebound anywhere after the
  closure is created in the enclosing scope (a closure
  captures the variable, not its value at creation).
  Parametrized regression tests cover each form.
- **Receiver and scoped-head shadowing, round 3**: Python
  `self`/`cls` is ordinary known-receiver evidence subject to
  every rebinding form (including nested parameters and
  closure-late rebinding; `@staticmethod` receivers establish
  nothing), and module-level `def`/`class` bindings are tracked
  in execution order — immediate references before a definition
  do not resolve through it, redefinition members are checked
  against the final generation, and conditional definitions are
  unresolved conservatively. JS `this` resets on non-arrow
  function and object-method entry with static/instance members
  kept distinct, a class expression's inner name shadows an
  outer same-named class inside the class body, and relative
  namespace imports resolve into their file (shadowing a
  same-named local container). Go named results are typed
  bindings that resolve by type and shadow packages/types. Rust
  scoped-path heads are shadow-checked in the type namespace
  against block-local items, `use` declarations, and type
  aliases — a `let`/parameter/`fn`/`const` of the same name
  (value namespace) does not shadow the type — and `mut self`
  reassignment invalidates `self` receiver evidence (`Self::`
  unaffected).
- **Receiver and scoped-head shadowing, round 4**: JS
  static/instance kind is now checked cross-file for imported
  and namespace classes (named, aliased, default, `.ts`, and
  `export const Widget = class {...}`) — instance-via-class
  (`Widget.send()`, `utils.Widget.send()`) and
  static-via-instance (`x.stat()`) are `missing_symbol`, never
  edges, and a kind change in the target file re-resolves
  unchanged callers incrementally. Module-level JS
  `let`/`const`/`class` bindings are TDZ-tracked: an immediate
  use before the declaration initializes (including static
  blocks/fields referencing a later class and
  `const x = new Widget()` before the class) does not
  resolve, while deferred bodies and hoisted function
  declarations still do. Rust generic type parameters shadow
  scoped-path heads (fn/impl/trait generics, including a
  parameter named like a module) as `unknown_receiver`. A
  Python walrus in an immediately-evaluated nested header
  (`def`/`lambda` defaults, annotations, class bases,
  metaclass kwargs) invalidates enclosing receiver evidence.
- **Receiver and scoped-head shadowing, round 5**: JS member
  kinds are per exported/top-level (or namespace-top-level)
  class generation, not file-global by name — a block-scoped,
  function-local, or differently-namespaced same-named class
  no longer pollutes the top-level class's static/instance
  sets, cross-file or same-file, a later top-level generation
  replaces the earlier one, and arrow/function fields are
  callable members of their generation. Module-level `var`
  (and initializer-less `let`) use before its first assignment
  (`Widget.stat(); var Widget = class {...}`,
  `f(); var f = () => ...`) no longer resolves through the
  later binding, while deferred bodies, after-assignment uses,
  and hoisted-function bare calls still do. Immediacy
  detection for TDZ is a listed-trigger conservative rule,
  not a complete model of JS evaluation: only the listed
  triggers — a call from an immediate context, storage in
  a container, a copy to another binding/member, escape to
  unknown code in an immediate context (argument,
  return/yield/throw, destructuring/`for...of` source,
  tagged-template substitution, JSX attribute handler), a
  getter read or plain setter assignment, a destructuring
  or parameter default, an augmented-assignment right-hand
  side — mark a callable invoked at that point, so its TDZ
  use is `unknown_receiver`; plain named bindings remain
  deferred unless called immediately, and triggers after
  initialization resolve. Known gaps remain in both
  directions. Out of scope, so a reference reached only
  that way may still resolve through the later binding:
  circular-import invocation of an exported callable
  during module evaluation, dynamic code (`eval`,
  `Function`, proxies), `await` copy/call forms and
  thenables, implicitly invoked coercion protocols
  (`toString`/`valueOf`/`Symbol.hasInstance`/
  `Symbol.dispose`), dynamic member dispatch (`A[k]()`),
  setters reached through compound/update assignment or
  `for`-loop targets, wrapped-instance provenance
  (ternary-/parenthesized-`new`), JSX children/render
  props/component references, and TS angle-bracket type
  assertions. Precision losses the other way (unresolved
  even when the body only runs after initialization):
  container-stored/copied/escaped callables generally, an
  arithmetic augmented assignment escaping its right-hand
  side, destructuring/parameter defaults treated as
  escaped, an escaping class/instance marking all members
  invoked, and async-after-`await`/`Promise.then`/
  `setTimeout` bodies not modelled as deferred.
- **Incremental == force differential test**: a multi-language
  fixture is edited/deleted/renamed/recreated step by step and
  the incremental `symbols`/`edges`/`unresolved_edges`/`files`
  tables are asserted equal to a force index after every step.
- **Docs honesty pass, completed** (external audit D01–D04): the FAQ,
  how-it-works, and languages pages (plus issue/PR templates and
  CONTRIBUTING) no longer make the unqualified
  never-invents-an-edge promise, force-index equivalence,
  or single-pass indexing more strongly
  than the README; all now carry the same qualified wording
  (conservative resolution as intent, known exceptions named).
  MCP docs now state that indexing does not bind later queries —
  pass the returned `db` explicitly or launch the server inside
  the project — and the privacy wording names the MCP-client
  boundary.
- **DB-controlled project root is binding-checked where a
  binding exists** (S02): for auto-bound DBs (bare queries) and
  default-named DBs in the default location, `show` checks the
  stored root exists, is a directory, and matches that binding
  before reading source, so a crafted DB in those flows cannot
  redirect source reads to a root of its own choosing. An
  explicit `--db` at a custom path is the caller's own choice,
  so its stored root is trusted as the project root subject to
  containment inside that root and the indexed content-hash
  gate — a hash the DB itself controls, so only pass `--db`
  for a DB you trust. Source is only returned when its content
  hash matches an indexed hash row (absolute or relative).
- **Queries are read-only** (S03): CLI/MCP query tools, `export`,
  and `diff` open the DB with SQLite `mode=ro`, run no schema
  creation or migration, and error on a missing or non-index
  explicit `--db` without mutating it. Legacy DBs without
  `meta`/FTS still answer queries.
- **Symlinked files escaping the project root are not indexed**
  (S04): directory symlinks are never followed; a file symlink
  resolving inside the root is indexed under the link's path; one
  resolving outside is neither indexed nor read and is reported
  in `skipped_outside_root`. The same policy covers `watch`,
  config reads, and `show`.
- **`--force` refuses non-index destinations** (S07): indexing
  into an existing file that is not a litecodegraph database (a
  plain-text file, a foreign SQLite file) errors and leaves it
  untouched instead of overwriting it.
- **Unreadable `go.mod` is not treated as absent** (N06): Go
  cross-package edges drop instead of being guessed by
  directory-suffix matching, and indexing reports incomplete.
- **Deleted source is not reported fresh** (N09): `show` reports
  `stale: true` with an explicit `source_status`
  (`fresh`/`modified`/`missing`/`unreadable`/`outside_project`/
  `unverified`) and withholds unverified source.
- **Incompleteness is persisted and surfaced** (N05): the DB
  records `index_complete`/`index_failed`; `stats` JSON gains
  `complete`/`failed` and `show`/`callers`/`blast` JSON gains
  `index_complete`/`index_failed` (additive; `null` means a
  pre-tracking DB), the text renderings (CLI text and the MCP
  search/callers/blast/stats tools) carry a warning line for an
  incomplete index (callers/blast/search/stats also when
  completeness is unknown), the CLI `index`
  command exits nonzero on an incomplete index after printing
  the result, and the MCP index tool returns `isError` for one.
  `search --json` stdout stays a bare list of symbol rows for
  compatibility — it cannot carry the fields in-band without
  breaking list consumers — so the CLI prints its completeness
  warning to stderr instead.

## 0.5.2 — 2026-12-25

### Fixed
- **Hero quickstart works as written**: the README example indexed
  `~/my-project` and then queried from the caller's cwd, where DB
  binding (correctly) refuses to guess — so the first-run commands
  failed. The example now `cd`s into the project and indexes `.`
  before querying, and a test exercises that exact sequence
  (index → blast → show → search from inside the project) in CI.
  Source-install instructions also gained the missing
  `cd litecodegraph`.
- **README honesty pass** (external audit): the unqualified
  never-invents-an-edge wording is softened to the
  conservative-resolution intent plus the known
  exceptions (renamed JS default imports, missing-module imports,
  unique-name receiver heuristic); one-pass indexing, force-index
  equivalence, diff completeness, and embedding determinism claims
  are qualified; SpannerCG's local Docker (Spanner Omni) option is
  credited — the differentiator is no Docker/service, not "local";
  the completed PyPI-metadata roadmap item is removed.
- **Vacuous tests made real**: callers/blast/search/stats/show tests
  asserted `or`-fallbacks that passed on failure output; they now
  assert exact identities in parsed JSON. The watch test actually
  changes a file mid-poll and requires exactly one reindex with the
  old symbol gone. The wide fan-in test runs two hops so the
  1,200-wide frontier really exercises IN-list chunking. GraphML
  output is parsed as XML and node/edge counts and endpoints are
  checked against the DB. The Rust demo fixture is now valid Rust
  (`mod helper;` + `pub fn`), and the incremental Rust test asserts
  the edge existed before the rename it checks for.
- **Quickstart actually run in CI**: `examples/demo/quickstart.py`
  is executed by the test suite, so the claim corrected below is
  true from this release on.
- **Atomic force rebuild**: `--force` (and automatic rebuilds for
  ID-version / project-root / config changes) used to DELETE the
  existing graph and commit before scanning, so a failed rebuild
  destroyed the last good index. Rebuilds now build a replacement
  DB beside the target and atomically replace it only on success;
  a failed or incomplete rebuild leaves the previous index intact
  and queryable. Regression tests inject an extraction failure and
  an unreadable file mid-rebuild.
- **Unreadable files no longer silently damage the index**:
  reindex reads are staged before any purge, so a changed file
  that cannot be read keeps its previously indexed symbols/edges.
  Index results now report `failed` (paths) and `complete`
  (bool); the CLI warns on stderr. Incomplete directory traversal
  is no longer mistaken for file deletion.
- **Watch freshness parity**: watch snapshots hash file contents
  (plus mtime_ns/size), so same-size edits with a preserved mtime
  are detected, matching `index`. Root `go.mod` and
  `.litecodegraph.json` are watched, and the baseline is taken
  before the initial index so a change landing during it is not
  absorbed silently.
- **`show` withholds stale source**: if the file changed since
  indexing (hash mismatch), `show` returns no source and flags
  `stale: true` in JSON (a warning line in text) instead of
  returning whatever now sits at the stored line range.
- Deferred from this round: a dedicated read-only DB connection
  for query paths (audit D01) — worthwhile, but it touches every
  read path and legacy-DB handling, so it gets its own change
  rather than riding along with index-integrity fixes.

## 0.5.1 — 2026-12-25

### Fixed
- **Example quickstart works again**: `examples/demo/quickstart.py` imported a
  removed `init_db`, used a stale `index_project` signature, and hardcoded a
  path from the author's machine. Rewritten self-contained against the current
  API. (Correction: this entry originally claimed the quickstart was
  "run in CI so it cannot rot silently" — it was not; the CI step
  containing it was blocked by a workflow-permission limit and the
  changelog was not updated. It is run by the test suite from the
  next release; see Unreleased.) `mcp_config.json` now uses the
  standard `mcpServers` shape and points at `docs/mcp.md`.
- **Author email corrected** in package metadata.
- **MCP `codegraph_stats` description** said "per-language counts"; it returns
  per-kind edge counts plus project root / indexed-at. Description fixed.
- **CLI errors are errors, not tracebacks**: bad import-map, unwritable
  `--out`, and database errors now print `error: ...` with a next step and
  exit 1. No command prints help to stderr and exits 2.

### Added
- **`codegraph --version`**, help examples, and `--db`/`--json` help text on
  subcommands where applicable.
- **PyPI metadata**: classifiers, project URLs, and keywords — and this
  release carries the new README (hero, demo, honest Partial table) to PyPI,
  replacing the stale README on the 0.5.0 page.
- **Repo hygiene**: Dependabot (pip + Actions, weekly, grouped), `.editorconfig`,
  `.gitattributes`, release-notes categories, issue-template contact links.

## 0.5.0 — 2026-12-25

### Removed
- **Dead modular split deleted**: `litecodegraph/db.py`,
  `litecodegraph/parsers/` (`__init__`, `common`, `go`, `jsts`, `python`,
  `rust`), and `litecodegraph/languages/__init__.py` were an unfinished
  extraction that nothing imported — the shipped code has always lived in
  `core.py` (plus `cli.py`/`mcp.py`). Verified no importers or references
  in code, tests, examples, `pyproject.toml`, or CI before removal.
  Finishing the split would mean re-extracting from today's larger
  `core.py`, a bigger and riskier change than deleting the stale copy;
  it can be redone deliberately if wanted. No behavior change.

### Fixed
- **Python/Rust remainder + blast** (Phase 3 PR C): Python wildcard
  imports now resolve — `from mod import *` calls and class bases
  edge to the names `mod` actually exports (its literal `__all__`,
  or public top-level names without one, following package
  `__init__` re-exports); names it does not export, a non-literal
  `__all__`, and external targets are explicitly unresolved
  (placeholder edges are resolved or dropped at index time, never
  stored; `_WILDCARD_IMPORTS` is read by that pass, not write-only).
  Class bases come from the AST superclass list, so
  `class Repo(Generic[T], metaclass=Meta)` extends `Generic` only —
  no `extends metaclass` / `extends Meta` / `extends T` edge.
  Rust `use` trees are walked recursively, so
  `use crate::helper::{square, cube as cb}` edges `square()` and
  `cb()` to `helper.rs::square` / `helper.rs::cube`; the dead
  unreachable `struct_item`/`use_declaration` branches are deleted,
  wildcard `use` and external macros/crates are unresolved (no
  phantom edge), and local/imported macro invocations edge to the
  macro. Blast radius keeps a visited set (each caller reported
  once, at its shortest hop; cycles no longer repeat nodes) and
  chunks its `IN (...)` placeholders. README downgrades Python
  from "Full" to "Partial" with the remaining limitations named.
  Follow-up review fixes on the same PR: Rust candidate edges are
  dropped at index time when the target symbol does not exist
  (external crates/macros and `crate::nonexistent` produce no
  phantom edge, like Go), and `self::`/`super::` follow
  file-as-module semantics (`src/helper.rs` submodules in
  `src/helper/`, `super::` from `src/sub.rs` is `src/helper.rs`,
  `mod.rs` layouts resolve). Python wildcard resolution honors
  module binding order (an earlier local/explicit binding is
  shadowed by a wildcard that exports the name and stands when it
  does not; a conditional/nested/dynamic `__all__` is unresolved,
  not a public-names fallback). Incremental indexing persists
  per-file dependency tokens and re-resolves transitive importers
  of changed/new/deleted files, so a wildcard (or Rust/Go) target
  change with an unchanged caller matches a force index;
  `index_project` also reports `rust_edges_dropped` and
  `invalidated` counts. Re-review residuals: a Rust scoped/macro
  path with an unknown head (`external_crate::square()`,
  `serde_json::local_mac!()`) no longer falls back to a bare
  local/imported callee sharing the name, and candidate
  interpretations of one call site are deduped to the first
  existing candidate in priority order (submodule before
  crate-root namesake; `crate::root_fn` resolves to the
  lib.rs/main.rs root whose `mod` tree includes the caller).
  A Python immediate module/class-body reference before
  `from mod import *` no longer resolves through the wildcard,
  and an unpacked `__all__` target (`__all__, _x = [...], 1`)
  is dynamic/unresolved instead of a public-names fallback.
- **JS/TS + Go resolver honesty** (Phase 3 PR B): `.tsx` files are
  parsed with the TSX grammar (selected by extension), so JSX no
  longer eats symbols. `import {original as alias}` calls now edge
  to the original exported symbol instead of a phantom alias target,
  and bare/external imports (`react`, `@org/pkg`) are unresolved —
  no `react.js::React` edges (an `import_map` prefix
  remap still resolves). Go cross-package calls resolve through a
  package index (`go.mod` module path → package directory → real
  symbol ID, e.g. `utils/utils.go::Compute`); external, ambiguous,
  or missing packages produce no edge instead of a phantom
  `demo/utils::Compute`. The Go test fixture is now a valid module
  layout (`go.mod`, `package utils` in `utils/`). README language
  table downgraded from "Full" to "Partial" for JS/TS, Go, and Rust
  with the actual limitations named.
- **Index/query safety pack** (Phase 3 PR A): indexing a nonexistent
  (or non-directory) project path now errors before opening any DB,
  instead of pruning every row of an existing index and rebinding it
  to the typo'd root. The MCP server answers non-object JSON-RPC
  messages with Invalid Request (`-32600`) instead of crashing,
  handles `ping`, and reports the real package version in
  `serverInfo` (was a stale hardcoded `0.3.1`). `show` only reads
  source whose fully resolved path stays inside the stored
  `project_root` — `../` escapes, absolute paths outside the root,
  and in-project symlinks pointing outside are refused. An explicit
  `--db` that does not exist now errors on read paths (queries,
  `export`, `diff`, MCP query tools) instead of silently creating an
  empty DB; `index --db <new>` still creates it.
- **Project-root binding + freshness** (audit finding 5): the default DB
  is now `~/.codegraph/<project>-<root-hash>.db` (hash of the absolute
  project root), so two same-named projects no longer share one DB and
  prune each other. Each DB stores `project_root` and `indexed_at` in
  `meta`; `stats` (text and JSON) reports both, and `show` reads source
  from the stored root instead of guessing from the caller's cwd. Bare
  queries resolve only the DB bound to the current directory or a
  parent directory — the most-recently-modified DB is never picked, so
  a query outside an indexed project errors with guidance instead of
  silently answering from an unrelated project. Legacy unbound
  `~/.codegraph/<project>.db` files are reported in that error but not
  used automatically; re-run `codegraph index <project>` or pass `--db`
  explicitly (explicit `--db` behavior is otherwise unchanged).
  Indexing a different project into a bound DB rebinds it via a full
  reindex instead of incrementally merging/pruning. `import_map`
  auto-detection now looks for `.litecodegraph.json` at the project
  root, not the caller's cwd (CLI, MCP, and `watch` included).
- **Qualified symbol identity** (audit finding 3): Python/JS/TS method IDs
  are now `file::Container.name` (nested classes included), so same-named
  methods in different classes no longer merge into one symbol with merged
  callers. Rust `impl` methods are indexed once, qualified as
  `file::Type::method`, instead of twice (qualified + unqualified); Go
  already qualified by receiver type. `show`/`blast` no longer take
  `LIMIT 1` on an ambiguous bare name — they report all candidates
  (qualified ID, file, line); `callers` reports the ambiguity and keeps
  callers separate per candidate. Bare names still work when unambiguous;
  qualified names (including partial, e.g. `Inner.deep`) and full IDs are
  accepted by `callers`/`blast`/`show`/`search` and the MCP callers/blast
  tools. Call sites with an undeterminable receiver and an ambiguous
  method name get no edge, and an explicit container
  (`self`/`this`/`ClassName`) that lacks the method no longer falls back
  to a unique unrelated definition. Python module imports
  (`import mod`, `import pkg.mod as m`) and aliased symbol imports
  (`from mod import A as B`) resolve to the original symbol
  (`mod.py::A.run`, not `mod.py::mod.A.run`/`mod.py::B.run`), and
  re-export following preserves qualified remainders
  (`exports.py::Widget.run` → `core.py::Widget.run`). Databases created
  before qualified IDs carry no `id_version` marker and are
  force-reindexed once automatically on the next index/watch run, so old
  and new ID schemes never mix.
- **Incremental indexing correctness**: edge purging on reindex/delete
  uses exact-prefix matching instead of SQL `LIKE`, so touching
  `a_b.py` no longer destroys `aXb.py`'s edges (`_`/`%` in filenames
  are literal). Staleness is hash-verified: a file whose mtime is
  unchanged but whose content changed is re-indexed. Incoming edges
  to a deleted file are kept (they heal if the file returns, e.g. on
  branch switch-back) rather than permanently dropped.
- **Python relative imports**: `from .core import x` and
  `from ..sub import y` resolve against the importing file's package.
  (`from . import submodule` module-vs-symbol ambiguity remains
  unresolved, as the README notes.)
- **Documentation corrected**: the 0.4.0 changelog claimed features
  that were never shipped (recursive-CTE blast, FTS triggers, MCP
  pagination and extra tools, a `meta` migration); those claims are
  removed with a dated correction note, and README examples/performance
  claims were reconciled with the actual CLI.

## 0.4.0 — 2026-12-24

### Fixed
- `connect()`: bare-filename DB paths no longer crash — path is made absolute
  and the parent directory is created if missing.
- GraphML export: removed invalid `<nodeList>`/`<edgeList>` wrappers.

### Corrected (2026-12-25 audit)
- An earlier version of this section described features that were not in
  the shipped code path (recursive-CTE blast radius, external-content FTS5
  triggers, MCP pagination and `codegraph_callees`/`outline`/
  `implementors` tools, a `meta` schema-version table, and an MCP
  connection cache). The FTS triggers and a `meta` table did exist in the
  tree, but only inside `litecodegraph/db.py` — part of an unfinished
  modular split that nothing imported, so they never ran; that dead code
  has since been deleted (see 0.5.0 above). In v0.4.0 itself none of those
  features existed: `query_blast` is a Python loop, the MCP server exposes
  5 unpaginated tools, and FTS is rebuilt on each index (still true — core
  has no FTS triggers). Since v0.4.0 a `meta` table has genuinely been
  added to `core.py` (the `id_version`, `project_root`, and `indexed_at`
  markers described under 0.5.0 above) — that is new work, not the old
  claim becoming true. The original entries have been removed so the
  changelog only claims what shipped.

## 0.3.1 — 2026-12-24

### Changed
- Release-pipeline verification: no functional change. Published via the
  GitHub Actions `release.yml` workflow to confirm the automated
  build-and-upload path (with the `PYPI_API_TOKEN` secret) works end-to-end.

## 0.3.0 — 2026-12-24

### Added
- **`import_map` config** — `.litecodegraph.json` (auto-detected at the project
  root) or `--import-map <file>` remaps import prefixes to filesystem roots.
  Fixes package-root mismatches where the import name differs from the on-disk
  layout (monorepos, `src/` trees, `crates/` layouts).
- **Re-export chain following** — single-hop deterministic pass
  (`resolve_reexport_edges`) redirects unresolved call/extends targets through
  per-file re-export tables, so `from x.server import Y` (where `server`
  re-exports `Y` from elsewhere) resolves to the defining module.
  `index_project()` now reports a `reexports_followed` count.
- **`codegraph diff <before.db> <after.db>`** — compare two indexes: new/
  removed symbols and edges plus a per-file call-graph impact summary. Text and
  `--json` output. For PR review: "what did this change do to the call graph?"

### Notes
- Re-export following is intentionally single-hop; depth >1 chains, wildcard
  `import *` re-exports, and relative-import re-export targets are deferred.

## 0.2.0 — 2026-12-23

### Fixed
- **Import path resolution (Python).** `from lib.utils import X` in `src/`
  now resolves to `lib/utils.py`, not the broken `src/lib.utils.py`. Dotted
  module names are converted to paths; no more hardcoded `src/` prefix.
  Cross-file call edges now match real symbol IDs.

### Added
- **Go call-edge extraction.** Named imports (`import utils "demo/utils"`),
  import aliases, cross-package calls (`pkg.Func()`), and local method calls.
- **Rust call-edge extraction.** `use mymod::fn` imports resolve to module
  files; intra- and cross-module function calls.
- **`codegraph watch <dir>`** — dependency-free polling file watcher for live
  incremental reindexing (`--once`, `--interval`, `--quiet`).
- **`codegraph export`** — dump the graph as JSON or GraphML (for Neo4j,
  Gephi, etc.).
- **Tests.** 21 passing tests covering all four languages, the import fix,
  export, and watch.

## 0.1.0 — 2026-12-23

Initial release. Local, zero-cloud code-graph indexer.

- tree-sitter + SQLite + FTS5. No daemon, no cloud, no LLM in the indexer.
- 6 CLI commands: `index`, `callers`, `blast`, `search`, `show`, `stats`.
- All commands support `--json`.
- N-hop blast radius (`--hops N`), class-hierarchy (`extends`) edges,
  attribute/method call tracking, batch inserts.
- MCP server exposing 5 tools over stdio JSON-RPC.
