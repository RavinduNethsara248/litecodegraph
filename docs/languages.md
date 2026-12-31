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
  The method receiver parameter (`self`/`cls` by convention) is
  ordinary known-receiver evidence for that class definition:
  rebinding it (assignment, `for`/comprehension/match/walrus
  targets, a nested parameter, closure-late rebinding, …)
  invalidates it, and a `@staticmethod` receiver is just an
  argument with no established type.
- Re-exports are module-level only: `from impl import calculate`
  in a facade redirects `from facade import calculate` to
  `impl.py::calculate` (aliases included), and the last
  module-level binding wins — a later `def calculate` shadows
  the re-export, a later import shadows an earlier definition.
  An import inside a function or class body binds a local name,
  not a module attribute, so it never redirects another file's
  reference (that reference is `missing_symbol`). Conditional
  module-level import bindings are conservative: try/except or
  if/else imports of differing targets, a lone conditional
  import (`if False: from impl import calculate`), and a
  conditional import competing with a local definition are
  all `ambiguous_symbol` — never a redirect to the fallback
  or last branch. Only a later unconditional binding, or a
  conditional re-import of the unconditional target, settles
  the name.
- Module-level `def`/`class` bindings are tracked in execution
  order: an immediate module/class-body/default reference before
  the definition does not resolve through it, a deferred
  function-body reference sees the final binding, and a
  redefinition's members are checked against that generation
  (a method defined only in an earlier `class Client` is
  `missing_symbol` after `Client` is redefined without it).
  A definition inside a conditional construct (`if`/`try`/
  `for`/`while`/`with`/`match`) may not have executed, so a
  reference it could decide is unresolved conservatively
  unless a later unconditional binding supersedes it.

- For `from . import helpers` and `from pkg import helpers`, a call to
  `helpers.run()` resolves to the indexed submodule when the package
  initializer has no competing binding, even for calls in the initializer
  itself. A wildcard import or module-level `__getattr__` in the initializer
  can supply the name, so the resolver leaves it ambiguous in those cases.
  If only the initializer defines
  a function named `helpers`, a call to `helpers()` resolves there.

**Unresolved (no resolved edge):** dynamic dispatch,
conditional/dynamic `__all__`, competing package bindings and submodules
(including conditional imports), imports of missing modules/symbols
(recorded `missing_module`/`missing_symbol` — an absent
stdlib/third-party module looks like a missing local module in
one file, so it is not labelled `external`), and
unknown-receiver calls. Known-receiver evidence
(`x = Client(); x.send()`) is invalidated by any rebinding of
`x`: plain and augmented reassignment, parameters in all
forms, `for`/comprehension targets, unpacking, walrus,
`with`/`except` targets, `del`, imports, `match` captures,
nested `def`/`class` names, a walrus in an
immediately-evaluated nested header (`def`/`lambda`
defaults, parameter/return annotations, class bases, and
metaclass keyword arguments rebind in the enclosing scope;
a walrus in a nested body or class body does not), and
`type x = ...` aliases
(including generic aliases and a module-level alias shadowing
an earlier class). A name bound anywhere in a function is
local throughout it, and a closure's inherited evidence is
invalidated if the name is rebound anywhere after the closure
is created in the enclosing function (closures capture the
variable, not its value at creation).

## JavaScript / TypeScript — ◐ Partial

**Indexed:** functions, classes, methods, relative imports (including
aliases — `import {original as alias}` edges to the original exported
symbol), JSX and TSX. The JavaScript grammar parses `.js`, `.jsx`,
`.mjs` and `.cjs`; `.ts` and `.tsx` use their TypeScript grammars.

**Unresolved (no resolved edge):** bare/external imports (`react`,
`@org/pkg`, including namespace imports) are recorded in
`unresolved_edges` with reason `external` — no `react.js::React`
edges are invented for them, though an `import_map` prefix remap
can still resolve them. A relative namespace import
(`import * as utils from "./utils.js"`) resolves
`utils.compute()` and `utils.Widget.stat()` into that file, and
the namespace name shadows a same-named local container; a
shadowing local binding of that name is `unknown_receiver`.

Top-level bindings from literal relative `require` calls use the same
call edges as ES imports: `const ns = require('./lib'); ns.run()`,
`const {run: f} = require('../lib'); f()`, and `ns.default()` or
`const f = require('./lib').default; f()`. The target must have a matching
ES value export or a proven CommonJS export. An ES namespace itself
is not a callable default. Calls through bare-package bindings are unresolved
(`external`); dynamic specifiers and rebound bindings give no
require edge. Directory entry points are not inferred; name the file
instead (e.g. `./lib/index.js`). An ES export named `"module.exports"`
overrides the namespace. Require calls through that module, or through an
uninterpreted escaped export name that might be such an override, stay
unresolved (including through star re-exports).

Simple top-level CommonJS assignments resolve only when their right-hand
side is a bare identifier denoting a stable local function or class
declaration or initialized callable variable. With `module.exports = fn`,
`const f = require('./lib'); f()` resolves to `fn`; a direct class export
resolves `new C()` through that binding.
Neither assignment creates a `.default` property. Explicit
`exports.run = fn` and `module.exports.run = fn` resolve destructured,
namespace and property calls, including a property explicitly named
`default`. The table is used for `require` only; ES import and re-export
resolution is unchanged.

Limits: computed names, non-addressable right-hand sides, duplicate writes,
assignments inside control flow, replacing `module.exports` after property
writes, use of the detached `exports` alias after replacement, other uses
of the CommonJS wrapper bindings (including shadowing), uncertain
local bindings and mixed ES/CommonJS files remain unresolved for CommonJS.
A mutable require namespace that is written to or escapes its caller
also disables matching CommonJS edges; escaped bindings, direct eval
and other opaque effects are treated conservatively. Exporters with dynamic/self
requires, bare package dependencies or other uses of the require wrapper
(e.g. its cache) are unresolved. Properties explicitly added after a
direct function export are supported only when the function does not
escape through its local binding; class property exports after
replacement, nested member chains and named constructor calls are not
handled. CommonJS call inference requires regular caller and target files.
In-root source symlinks still contribute symbols and existing ES exports.
A regular `.cjs` file is CommonJS and a `.mjs` file is ESM, regardless
of the nearest package manifest. For the other indexed JS/TS extensions,
the nearest `package.json` inside the project must be a readable regular
file with a missing or `"commonjs"` type; an absent manifest defaults to
CommonJS. A `"module"` type, unknown type, malformed or unreadable
manifest, directory or manifest symlink blocks the new edges. Index and
watch apply these rules when links or package boundaries change. Arbitrary execution, including prototype mutation through other
modules, and package resolution beyond the indexed project are not modeled.

A class with a base is an `extends` edge: `class Sub extends Base {}`,
with `Base` a class or constructor function of the file, an import in any
of the forms above, or a member of a namespace (`extends ns.Base`). The
base has to exist when the class statement runs: one whose declaration
comes later is `missing_symbol`, unless a function that runs later holds
the class. A name that a parameter or a nearer declaration takes over is
`unknown_receiver`, a base from a bare package (`extends React.Component`)
is `external`, and a name found nowhere in the file, such as the global
`Error`, is `missing_symbol`. An expression (`extends mixin(Base)`) gives no
`extends` edge, only the call to `mixin`, and a class without a symbol of its
own (`return class extends Base {}`) has none either. `implements`, and an
interface that extends another, give no edge: interfaces and types are not
indexed symbols, and `implements` uses only the type of a class.

Default imports
resolve through the target file's export table, never by the
importer's alias: `import transform from "./math.js"` where the
default export is `calculate` edges to `math.js::calculate`
(named, anonymous — addressable as `file::default` —
identifier, and `export {x as default}` forms, class methods
included); a file with no default export is `missing_symbol`.
Re-export chains resolve likewise (`export {calc} from ...`,
`export {default as calc} from ...`, `export * from ...`,
`export * as ns from ...` with `ns.calc()` / `ns.W.stat()`,
and import-then-export facades — `import {calc} from ...;
export {calc};`, `export default main;`, `export {ns};` —
an explicit export beats a star re-export, two star
sources exporting one name to different symbols is
`ambiguous_symbol`, and ambiguity inside a star chain
propagates as `ambiguous_symbol` rather than being
swallowed into a by-name guess; `export *` diamonds are
memoized, so shared subtrees resolve once; a chain deeper
than 100 export-table hops is `ambiguous_symbol`, never an
edge to an intermediate file's same-named local, and a
target whose export table cannot be read is likewise
`ambiguous_symbol` — the by-name fallback below applies
only when a table was read and does not export the name).
Type-only imports and re-exports bind no runtime value:
`import type {calc}`, `import {type calc}`, `import type
calc`, `import type * as ns`, `export type {calc} from
...`, `export {type calc} from ...`, a local `export type
{calc}` / `export {type calc}`, `export type * from ...`,
a facade over a type-only import, and a type-only
declaration export (`export type calc = ...` /
`export interface calc {}`, including through an
`export *` barrel — a same-named non-exported local
function behind one is not the exported value, though a
merged value export of the same name still resolves) all
make a call through the name `missing_symbol` (call-site
spelling as the raw target, so it never promotes if a
same-named value symbol appears), never an edge to the
denoted symbol. The same type-only syntax in a `.js` or `.jsx` file
is treated as TypeScript (a file that does not parse
as plain JavaScript but parses as TS/TSX is parsed that
way, JSX included), so it binds no value there either;
the value half of a mixed `import {type X, calc}` /
`export {type X, calc}` still resolves, as does a binding
actually named `type` — imported, re-exported
(`export {type} from ...`, `export {type as t} from
...`), locally exported (`export {type}`,
`export {type as t}`), or passed through an
import-then-export facade. A specifier
escaping the project root (`../x.js` from a root file) is
`missing_module`, never clamped to a same-named root file,
and a parameter/block binding shadowing an imported name
is `unknown_receiver`, never an edge to the import.
Extensionless specifiers (`"./widget"`) enumerate the eligible indexed files (`widget.js`/`.jsx`/`.mjs`/`.cjs`/`.ts`/`.tsx`,
`widget/index.*`): exactly one resolves, several is
`ambiguous_symbol`, none is `missing_module` — no
Node/bundler/TypeScript precedence is emulated, an explicit
extension is exact (a `"./widget.js"` specifier does not fall
back to `widget.ts`), and `.mts`/`.cts` files remain unindexed. Limits: a named import
of a symbol that exists in the target file but is not exported
still resolves by name (CommonJS interop has no ESM export
table to check), a default export of a non-addressable
expression (`export default {calc() {}}`) is `missing_symbol`,
`export default A.calc` naming an instance method is
`missing_symbol` (a static member resolves), a copy of an
imported binding (`const f = transform; f()`, likewise
`export const g = calc`) is not tracked, and a star
re-export from a missing/external module does not by itself
make a name ambiguous (the by-name fallback above applies).
An import of a missing module is `missing_module`. Unknown-receiver calls are
recorded `unknown_receiver`, never attributed by unique name;
`this.run()`, `new A().run()`, and `const x = new A(); x.run()`
resolve. `this` resets on entry to a non-arrow function or an
object-literal method (arrows inherit it), and static/instance
members are distinct: a static method's `this` is the class
(static members only), an instance method's `this` is the
instance (instance members only), `Class.method()` names a
static member, and `new Class().method()` an instance member —
a wrong-kind member is `missing_symbol`, including cross-file
through an imported or namespace class (named, aliased,
default, `.ts`, or `export const Widget = class {...}`):
`Widget.send()` naming an instance method and `x.stat()`
naming a static one are `missing_symbol`, never edges.
Member kinds are per exported/top-level (or
namespace-top-level) class generation, not file-global by
name: a block-scoped, function-local, or
differently-namespaced same-named class does not pollute
the top-level class's sets, a later top-level generation
replaces the earlier one, and arrow/function fields are
callable members of their generation. A
class expression's inner name shadows an outer same-named
class inside the class body and resolves to that
generation's static members. The
`const x = new A()` evidence is invalidated by any rebinding of
`x`: plain, augmented, and update (`x++`) reassignment,
defaulted/destructured/rest/TS parameters, destructuring
declaration and assignment, `catch` bindings, `for...of`
targets, and bare declarations. Block-scoped declarations
shadow for the whole block — a nested function declaration
hoists, `let`/`const`/`class` bindings are in TDZ before
their declaration point, and `var` declarations hoist to the
enclosing function — so a call before the declaration point
does not see outer evidence, and a function/class name used
as a receiver is `unknown_receiver`. Module-level
`let`/`const`/`class` bindings are likewise in TDZ until
their declaration initializes, and a module-level `var`
(or initializer-less `let`) binding is unusable until its
first assignment: an immediate module-level use before
that point (`Widget.stat(); class Widget {...}`,
`Widget.stat(); var Widget = class {...}`,
`f(); var f = () => ...`, `const x = new Widget()`
before the class, a static block or static field
referencing a later class) does not resolve through the
later binding, while deferred bodies, after-assignment
uses, and hoisted-function bare calls still do. For a
callable body, immediacy is a listed-trigger conservative
rule, not a complete model of JS evaluation: only the
triggers listed here mark a body as invoked at a point in
an immediate context, so a TDZ use inside it is
`unknown_receiver`. The triggers are: a call from an
immediate context (directly, via
`.call`/`.apply`/`.bind()`/`Reflect.apply`, extraction,
generator `.next()`, or transitively through another
callable marked invoked this way); storage in a container
(array/object literal, member assignment including
logical assignment); a copy to another binding or member;
escape to unknown code in an immediate context (call/new
argument including spread and tagged-template
substitutions, return/yield/throw, decorator,
destructuring or `for...of` source, JSX attribute
handler); a getter read or plain setter assignment; a
destructuring or parameter default; and the right-hand
side of an augmented assignment. A plain named binding
(`const g = () => ...`, function/class/method/field
definitions) is not by itself a trigger and remains
deferred unless called from an immediate context, and a
trigger after the binding initializes resolves normally.

This rule has known gaps in both directions. Out of
scope — a reference reached only this way may still
resolve through the later binding even if it in fact runs
before initialization: invocation during module
evaluation through circular imports of an exported
callable; dynamic code (`eval`, `Function`, proxies);
`await` copy/call forms and thenables; coercion protocols
invoked implicitly (`toString`/`valueOf`/
`Symbol.hasInstance`/`Symbol.dispose`); dynamic member
dispatch (`A[k]()`); setters reached through compound or
update assignment or `for`-loop targets; wrapped-instance
provenance (a ternary- or parenthesized-`new` instance
whose methods then run immediately); JSX children, render
props, and component references; and TS angle-bracket
type assertions (`<T>expr`). Precision is also lost the
other way — these read unresolved even when the body in
fact only runs after initialization: container-stored,
copied, or escaped callables generally; an arithmetic
augmented assignment escaping its right-hand side;
destructuring and parameter defaults treated as escaped;
an escaping class or instance marking all of its members
invoked; and async bodies after `await`, `Promise.then`
callbacks, and `setTimeout` callbacks, which are not
modelled as deferred. A closure's inherited evidence is
likewise invalidated if the
name is rebound (assignment-form or `var`) after the
closure is created.

## Go — ◐ Partial

**Indexed:** functions, methods, imports (including aliases).
Cross-package calls within the module resolve to real symbols through
a package index (`go.mod` module path → package directory → real
symbol ID, e.g. `utils/utils.go::Compute`, module root included).
Bare calls, known-type methods, and type-named methods also
resolve to sibling files of the same package (same directory,
same package clause — methods of one type split across files
included); a different package in the directory and a
`_test.go`-only declaration seen from a non-test file are never
candidates, a shadowed name is `unknown_receiver`, a missing
name is `missing_symbol`, and predeclared builtins produce no
row unless a sibling declaration shadows them. Package
membership comes from the parsed package clause, never from
comment text or a capped header read; an implicit import
alias only matches a directory whose real package clause
equals the selector name (an explicit alias matches whatever
the clause says). Limits: dot imports (`import . "pkg"`) do
not resolve (recorded `missing_symbol`), package-level
func-valued variables are not symbols (calls to them are
`missing_symbol`), promoted methods through embedded fields
(`type Handler struct{ Base }`, `h.Serve()`) and
interface-typed receivers (`var s Servicer; s.Serve()`) do
not resolve (recorded `missing_symbol` — only explicit
type methods do), and build tags are ignored, so
same-package duplicates across build-tagged files read
`ambiguous_symbol`.

**Unresolved (no resolved edge):** external, ambiguous, or missing
packages are recorded unresolved (`external` /
`ambiguous_symbol` / `missing_module` / `missing_symbol`) instead
of a phantom target. If `go.mod` exists but cannot be read, it is
not treated as absent: cross-package references are recorded
`incomplete_index` and the index is reported incomplete.
Unknown-receiver selector calls are recorded `unknown_receiver`;
the enclosing method's receiver, a typed parameter, a named
result (`func f() (h Handler)` — a typed binding that also
shadows a package/type of the same name), and
`h := Handler{}; h.Serve()` resolve, with that evidence
invalidated by any rebinding of `h`: plain, augmented, and
inc/dec (`h++`) reassignment, multi-assign, `range` targets,
type-switch bindings, `if`/`switch`/`select` init bindings,
and func-literal parameters. A local variable or parameter
named like an imported package or a type shadows it
(`utils := makeThing(); utils.Compute()` and
`Handler := makeThing(); Handler.Serve()` are
`unknown_receiver`, never edges to the package/type; a typed
parameter of that name resolves through its established
type). A func literal's inherited evidence is invalidated if
the name is rebound after the literal is created in the
enclosing function (including short-var redeclaration in an
enclosing block).

## Rust — ◐ Partial

**Indexed:** functions, structs, traits/impls, `use` imports including
nested/aliased trees (`use crate::helper::{square, cube as cb}`),
cross-module calls with file-as-module `self::`/`super::` semantics
(`main.rs`/`lib.rs` root, `mod.rs`, `helper.rs` submodules in
`helper/`), and local/imported macro invocations.

For `use crate::helper::*;`, a bare `square()` resolves if exactly one
imported module defines that top-level function. Local bindings and
explicit imports take precedence. A block's imports stay in that block.
Bare module paths need a local `mod` declaration. This lookup does not
check visibility or follow re-exports.

**Unresolved (no resolved edge):** competing glob targets, including a
local match alongside an unknown module, give `ambiguous_symbol`.
External crates/macros produce no resolved edge and never fall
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
and `let w = Worker; w.run()`. A `mut self` reassignment
invalidates the `self` receiver evidence (`Self::` is
unaffected), and a nested `fn` item or an associated function
without a `self` parameter has no `self` evidence. Scoped-path
heads resolve in the type namespace: a block-local
struct/enum/union/trait/type alias/`mod`/`use` shadows an outer
type/module of the same name (`type W = Other; W::run()`
resolves through the alias), while a `let`, parameter, `fn`,
`const`, or `static` of that name (value namespace) does not
shadow it. A generic type parameter also shadows it:
`fn f<Worker>() { Worker::run() }`, impl/trait generics, and
a parameter named like a module (`fn g<utils>() {
utils::compute() }`) are `unknown_receiver`, never edges to
the shadowed type/module (a const parameter is value
namespace and does not shadow). A glob `use` could bind an otherwise unknown scoped
head, so that reference is `ambiguous_symbol` (explicit
local/imported heads take precedence over the glob). The
`let w = Worker` evidence is invalidated by
any rebinding of `w`: plain and compound (`w += 1`)
reassignment, destructuring `let`/assignment (including
shorthand field patterns, `let Point { w } = p`), closure
parameters, `for`/`match`/`if let`/`while let` pattern
bindings, and `use`/`const`/`static`/`type`/`mod`/`fn` (and
other item) declarations of the same name in the block. A
nested `fn` item inherits no receiver evidence (it cannot
capture), and a closure's inherited evidence is invalidated
if the name is assigned after the closure is created in the
enclosing function (a shadowing `let` after the closure does
not affect the capture and does not invalidate it).

## Symbol ID shapes

- Python / JS / TS: `file.py::Class.method` (nested classes included,
  e.g. `file.py::Outer.Inner.deep`)
- Go / Rust: `file.go::Type::Method`, `file.rs::Type::method`
- Rust trait impls: `file.rs::<Type as Trait>::method` (distinct
  from the inherent `file.rs::Type::method`). Generic arguments on
  both sides of `as` are part of the ID. For example,
  `<Pair<u8> as Convert<u8>>::get` and `<Pair<u16> as Convert<u8>>::get`
  have separate source ranges. Spacing and comments inside the
  argument lists do not affect the ID.
  The type still has one `implements` edge to the trait definition.
- Module level: `file.py::@module` (synthetic sentinel; cannot
  collide with a real `def file()`)

See [how-it-works.md](how-it-works.md#qualified-symbol-ids) for how
bare, qualified, and full-ID lookups behave, including ambiguity.

> Indexed extensions: `.py`, `.js`, `.jsx`, `.mjs`, `.cjs`, `.ts`, `.tsx`, `.go`, `.rs`. Other extensions (`.mts`, `.cts`, …) are currently skipped.
