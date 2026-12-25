# Language support

Every language is **◐ Partial**: the common, statically resolvable
cases produce real edges, and resolution is conservative in intent
— many unresolvable targets produce *no* edge rather than a
guessed one. That is not yet a guarantee: some import-derived
edges can still point at symbols that were not indexed (for
example a renamed JS default import or an import of a missing
module), and some unknown-receiver calls are attributed by a
unique-name heuristic. This page lists the known unresolved
cases — if a construct is listed as unresolved, `callers`/`blast`
will not see through it (see [how-it-works.md](how-it-works.md)).
Absence of an edge is not proof that a call does not exist.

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
- `self.run()`, `ClassName.method()`, and `ClassName().method()`
  resolve to the named class.

**Unresolved (no edge):** dynamic dispatch, conditional/dynamic
`__all__`, and `from . import submodule` module-vs-symbol ambiguity.

## JavaScript / TypeScript — ◐ Partial

**Indexed:** functions, classes, methods, relative imports (including
aliases — `import {original as alias}` edges to the original exported
symbol), TSX (`.tsx` files are parsed with the TSX grammar).

**Unresolved (no edge):** bare/external imports (`react`, `@org/pkg`)
are unresolved — no `react.js::React` edges are invented for them,
though an `import_map` prefix remap can still resolve them. There
are no `require`, namespace-import, re-export, or heritage edges
yet. Known exception to the conservative rule: a renamed default
import, or an import of a missing module, can still produce an
edge pointing at a symbol that was not indexed.

## Go — ◐ Partial

**Indexed:** functions, methods, imports (including aliases).
Cross-package calls within the module resolve to real symbols through
a package index (`go.mod` module path → package directory → real
symbol ID, e.g. `utils/utils.go::Compute`).

**Unresolved (no edge):** external, ambiguous, or missing packages
produce no edge instead of a phantom target. If `go.mod` exists
but cannot be read, it is not treated as absent: cross-package
edges are dropped and the index is reported incomplete.

## Rust — ◐ Partial

**Indexed:** functions, structs, traits/impls, `use` imports including
nested/aliased trees (`use crate::helper::{square, cube as cb}`),
cross-module calls with file-as-module `self::`/`super::` semantics
(`main.rs`/`lib.rs` root, `mod.rs`, `helper.rs` submodules in
`helper/`), and local/imported macro invocations.

**Unresolved (no edge):** wildcard `use` is unresolved, and external
crates/macros produce no edge and never fall back to a same-named
local/imported callee. Candidate interpretations of one call site
dedupe at index time to the first existing target (submodule before
crate-root namesake, lib/main by crate membership).

## Symbol ID shapes

- Python / JS / TS: `file.py::Class.method` (nested classes included,
  e.g. `file.py::Outer.Inner.deep`)
- Go / Rust: `file.go::Type::Method`, `file.rs::Type::method`

See [how-it-works.md](how-it-works.md#qualified-symbol-ids) for how
bare, qualified, and full-ID lookups behave, including ambiguity.

> Indexed extensions: `.py`, `.js`, `.ts`, `.tsx`, `.go`, `.rs`. Other extensions (`.jsx`, `.mjs`, `.cjs`, …) are currently skipped.
