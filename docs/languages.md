# Language support

Every language is **◐ Partial**: the common, statically resolvable
cases produce real edges, and the rest produce *no* edge rather than a
fabricated one. This page is the precise version of that claim — if a
construct is listed as unresolved, `callers`/`blast` will not see
through it, and that is by design (see
[how-it-works.md](how-it-works.md)).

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
  not bases, so no fabricated `extends` edges.
- `self.run()`, `ClassName.method()`, and `ClassName().method()`
  resolve to the named class.

**Unresolved (no edge):** dynamic dispatch, conditional/dynamic
`__all__`, and `from . import submodule` module-vs-symbol ambiguity.

## JavaScript / TypeScript — ◐ Partial

**Indexed:** functions, classes, methods, relative imports (including
aliases — `import {original as alias}` edges to the original exported
symbol), TSX (`.tsx` files are parsed with the TSX grammar).

**Unresolved (no edge):** bare/external imports (`react`, `@org/pkg`)
are unresolved — no fabricated `react.js::React` edges, though an
`import_map` prefix remap can still resolve them. There are no
`require`, namespace-import, re-export, or heritage edges yet.

## Go — ◐ Partial

**Indexed:** functions, methods, imports (including aliases).
Cross-package calls within the module resolve to real symbols through
a package index (`go.mod` module path → package directory → real
symbol ID, e.g. `utils/utils.go::Compute`).

**Unresolved (no edge):** external, ambiguous, or missing packages
produce no edge instead of a phantom target.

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
