# Language support

Every language is **◐ Partial**: the common, statically resolvable
cases produce real edges, and resolution is conservative and
endpoint-validated — every stored edge references two indexed
symbols, and an unresolvable reference is stored separately in
`unresolved_edges` with a reason (`missing_module`,
`missing_symbol`, `ambiguous_symbol`, `unknown_receiver`,
`external`, `incomplete_index`), never as an edge and never
guessed by unique name. `stats` counts unresolved references by
reason; `export --format json` lists them. This page lists the
known unresolved cases — if a construct is listed as unresolved,
`callers`/`blast` will not see through it (see
[how-it-works.md](how-it-works.md)). Absence of an edge is not
proof that a call does not exist, and ◐ Partial resolution means
a present edge is a strong hint, not a proof.

| Language | Status |
|---|---|
| Python | ◐ Partial |
| JavaScript / TypeScript | ◐ Partial |
| Go | ◐ Partial |
| Rust | ◐ Partial |

## Python — ◐ Partial

**Indexed:** functions, classes, methods, imports (including aliases
and `import *`), attribute calls, AST class bases.

Details that matter:

- `from mod import *` honors a plain top-level literal `__all__`, or
  public exports when there is none, with module binding order: a
  wildcard shadows earlier local/explicit bindings it exports, and
  stands aside for names it does not export.
- Class bases come from the AST superclass list — keyword arguments
  (`metaclass=Meta`) and subscript type arguments (`Generic[T]`) are
  not bases, so they do not become `extends` edges.
- `self.run()`, `ClassName.method()`, `ClassName().method()`, and
  `x = ClassName(); x.method()` resolve to the named class. An
  unknown receiver (`client.send()`) is recorded
  `unknown_receiver` even when exactly one class defines `send`.

**Unresolved (no resolved edge):** dynamic dispatch,
conditional/dynamic `__all__`, `from . import submodule`
module-vs-symbol ambiguity, imports of missing modules/symbols
(recorded `missing_module`/`missing_symbol` — an absent
stdlib/third-party module looks like a missing local module in
one file, so it is not labelled `external`), and
unknown-receiver calls. Known-receiver evidence
(`x = Client(); x.send()`) is invalidated by any rebinding of
`x` (parameters in all forms, `for`/comprehension targets,
unpacking, walrus, `with`/`except` targets, augmented
assignment, `del`, imports, `match` captures, nested
`def`/`class` names).

## JavaScript / TypeScript — ◐ Partial

**Indexed:** functions, classes, methods, relative imports (including
aliases — `import {original as alias}` edges to the original exported
symbol), TSX (`.tsx` files are parsed with the TSX grammar).

**Unresolved (no resolved edge):** bare/external imports (`react`,
`@org/pkg`, including namespace imports) are recorded in
`unresolved_edges` with reason `external` — no `react.js::React`
edges are invented for them, though an `import_map` prefix remap
can still resolve them. There are no `require`, namespace-import, re-export,
or heritage edges yet. A renamed default import
(`import transform from "./math.js"` where the default export is
`calculate`) does not yet resolve to the exported name; it is
recorded unresolved (`missing_symbol`), as is an import of a
missing module (`missing_module`). Unknown-receiver calls are
recorded `unknown_receiver`, never attributed by unique name;
`this.run()`, `new A().run()`, and `const x = new A(); x.run()`
resolve, with that evidence invalidated by any rebinding of
`x` (defaulted/destructured/rest/TS parameters, destructuring
assignment, `catch` bindings, `for...of` targets, augmented
assignment).

## Go — ◐ Partial

**Indexed:** functions, methods, imports (including aliases).
Cross-package calls within the module resolve to real symbols through
a package index (`go.mod` module path → package directory → real
symbol ID, e.g. `utils/utils.go::Compute`).

**Unresolved (no resolved edge):** external, ambiguous, or missing
packages are recorded unresolved (`external` /
`ambiguous_symbol` / `missing_module` / `missing_symbol`) instead
of a phantom target. If `go.mod` exists but cannot be read, it is
not treated as absent: cross-package references are recorded
`incomplete_index` and the index is reported incomplete.
Unknown-receiver selector calls are recorded `unknown_receiver`;
the enclosing method's receiver, a typed parameter, and
`h := Handler{}; h.Serve()` resolve, with that evidence
invalidated by any rebinding of `h` (multi-assign, `range`
targets, type-switch bindings, func-literal parameters).

## Rust — ◐ Partial

**Indexed:** functions, structs, traits/impls, `use` imports including
nested/aliased trees (`use crate::helper::{square, cube as cb}`),
cross-module calls with file-as-module `self::`/`super::` semantics
(`main.rs`/`lib.rs` root, `mod.rs`, `helper.rs` submodules in
`helper/`), and local/imported macro invocations.

**Unresolved (no resolved edge):** wildcard `use` is unresolved,
and external crates/macros produce no resolved edge and never fall
back to a same-named local/imported callee. `std`/`core`/`alloc`
paths and names imported from them are recorded `external`;
other candidate references with no existing target are recorded
`missing_module` / `missing_symbol` (an absent external crate
looks like a missing local module in one file). Candidate interpretations of one call site
dedupe at index time to the first existing target (submodule before
crate-root namesake, lib/main by crate membership).
Unknown-receiver calls are recorded `unknown_receiver`;
`self.run()` inside `impl Trait for Type` resolves trait-aware
(inherent and own-trait candidates only), as do typed parameters
and `let w = Worker; w.run()`, with that evidence invalidated by
any rebinding of `w` (destructuring `let`/assignment, closure
parameters, `for`/`match`/`if let` pattern bindings).

## Symbol ID shapes

- Python / JS / TS: `file.py::Class.method` (nested classes included,
  e.g. `file.py::Outer.Inner.deep`)
- Go / Rust: `file.go::Type::Method`, `file.rs::Type::method`
- Rust trait impls: `file.rs::<Type as Trait>::method` (distinct
  from the inherent `file.rs::Type::method`)
- Module level: `file.py::@module` (synthetic sentinel; cannot
  collide with a real `def file()`)

See [how-it-works.md](how-it-works.md#qualified-symbol-ids) for how
bare, qualified, and full-ID lookups behave, including ambiguity.

> Indexed extensions: `.py`, `.js`, `.ts`, `.tsx`, `.go`, `.rs`. Other extensions (`.jsx`, `.mjs`, `.cjs`, …) are currently skipped.
