"""`extends` edges for JavaScript and TypeScript classes (#43)."""
import json

import pytest

from litecodegraph.core import context_show, index_project
from litecodegraph.tests.test_indexer import (
    _all_edges, _index_files, _unresolved,
)

BASE = "export class Base {}\n"


def _heritage(tmp_path, files):
    """({(class, base)} of the edges, {(class, raw, reason)} unresolved)."""
    _, _, conn = _index_files(tmp_path, files)
    edges = {(f, t) for f, t, kind, _ in _all_edges(conn) if kind == "extends"}
    unresolved = {(f, raw, reason) for f, raw, kind, reason, _
                  in _unresolved(conn) if kind == "extends"}
    conn.close()
    return edges, unresolved


@pytest.mark.parametrize("ext", ["js", "ts"])
@pytest.mark.parametrize("code, sub, base", [
    ("class Base {}\nclass Sub extends Base {}", "Sub", "Base"),
    ("class Base {}\nexport default class extends Base {}", "default", "Base"),
    ("class Base {}\nconst Sub = class extends Base {};", "Sub", "Base"),
    ("class Base {}\nlet Sub;\nSub = class Inner extends Base {};", "Sub", "Base"),
    ("function Base() {}\nclass Sub extends Base {}", "Sub", "Base"),
    # Deferred: the class statement runs after the module has.
    ("function make() { class Sub extends Base {} }\nclass Base {}",
     "make.Sub", "Base"),
    # The nearest declaration, not the module's.
    ("class Base {}\nfunction make() { class Base {}\nclass Sub extends Base {} }",
     "make.Sub", "make.Base"),
    ("function make() { const Base = class {};\nreturn () => { class Sub extends Base {} } }",
     "make.Sub", "make.Base"),
    # Inside its own body, the class is what its name says.
    ("class Base { static { class Sub extends Base {} } }", "Base.Sub", "Base"),
])
def test_a_local_base_is_an_edge(tmp_path, ext, code, sub, base):
    edges, unresolved = _heritage(tmp_path, {f"a.{ext}": code})
    assert edges == {(f"a.{ext}::{sub}", f"a.{ext}::{base}")}
    assert not unresolved


@pytest.mark.parametrize("code, sub, base", [
    ("abstract class Base<T> {}\nabstract class Sub extends Base<string> {}",
     "Sub", "Base"),
    ("namespace NS { export class Base {}\nexport class Sub extends Base {} }",
     "NS.Sub", "NS.Base"),
    ("namespace NS { export class Base {} }\nclass Sub extends NS.Base {}",
     "Sub", "NS.Base"),
])
def test_typescript_forms_of_a_local_base(tmp_path, code, sub, base):
    edges, unresolved = _heritage(tmp_path, {"a.ts": code})
    assert edges == {(f"a.ts::{sub}", f"a.ts::{base}")}
    assert not unresolved


@pytest.mark.parametrize("code", [
    'import {Base} from "./base.js";\nclass Sub extends Base {}',
    'import {Base as B} from "./base";\nclass Sub extends B {}',
    'import B from "./base.js";\nclass Sub extends B {}',
    'import * as ns from "./base.js";\nclass Sub extends ns.Base {}',
    'import {Base} from "./barrel.js";\nclass Sub extends Base {}',
    'import {ns} from "./barrel.js";\nclass Sub extends ns.Base {}',
    'const {Base} = require("./base.js");\nclass Sub extends Base {}',
    'const ns = require("./base.js");\nclass Sub extends ns.Base {}',
    'const Base = require("./direct.cjs");\nclass Sub extends Base {}',
    'const {Base} = require("./named.cjs");\nclass Sub extends Base {}',
    'const ns = require("./named.cjs");\nclass Sub extends ns.Base {}',
])
def test_an_imported_base_is_an_edge(tmp_path, code):
    edges, unresolved = _heritage(tmp_path, {
        "base.js": BASE + "export default Base;\n",
        "barrel.js": 'export * from "./base.js";\n'
                     'export * as ns from "./base.js";\n',
        "direct.cjs": "class Base {}\nmodule.exports = Base;\n",
        "named.cjs": "class Base {}\nexports.Base = Base;\n",
        "app.js": code,
    })
    file = next((f for f in ("direct.cjs", "named.cjs") if f in code), "base.js")
    assert edges == {("app.js::Sub", f"{file}::Base")}
    assert not unresolved


@pytest.mark.parametrize("code, raw, reason", [
    # Not initialized yet when the class statement runs.
    ("class Sub extends Base {}\nclass Base {}", "Base", "missing_symbol"),
    ("class Sub extends Base {}\nvar Base = class {};", "Base", "missing_symbol"),
    ("var Base;\nclass Sub extends Base {}\nBase = class {};",
     "Base", "missing_symbol"),
    ("class Base {}\nfunction make() { class Sub extends Base {}\nclass Base {} }",
     "Base", "missing_symbol"),
    ("class Base {}\nconst Sub = class Base extends Base {};",
     "Base", "missing_symbol"),
    ("class Sub extends ns.Base {}\nconst ns = {};", "ns.Base", "unknown_receiver"),
    # Another value has the name where the class stands.
    ("class Base {}\nfunction make(Base) { class Sub extends Base {} }",
     "Base", "unknown_receiver"),
    ("class Base {}\nfunction make() { var Base = pick();\nclass Sub extends Base {} }",
     "Base", "unknown_receiver"),
    ("function make() { class Base {}\nreturn (Base) => { class Sub extends Base {} } }",
     "Base", "unknown_receiver"),
    ('import {Base} from "./base.js";\nfunction make(Base) { class Sub extends Base {} }',
     "Base", "unknown_receiver"),
    ('import * as ns from "./base.js";\nfunction make(ns) { class Sub extends ns.Base {} }',
     "ns.Base", "unknown_receiver"),
    ("let Base = class {};\nBase = wrap(Base);\nclass Sub extends Base {}",
     "Base", "unknown_receiver"),
    # Outside the project, or nowhere in it.
    ('import React from "react";\nclass Sub extends React.Component {}',
     "React.Component", "external"),
    ('import {Component} from "react";\nclass Sub extends Component {}',
     "Component", "external"),
    ("class Sub extends Missing {}", "Missing", "missing_symbol"),
    ("class Sub extends Phaser.Scene {}", "Phaser.Scene", "unknown_receiver"),
    ("class Other { Base() {} }\nclass Sub extends Base {}",
     "Base", "missing_symbol"),
    ('import {Gone} from "./base.js";\nclass Sub extends Gone {}',
     "base.js::Gone", "missing_symbol"),
    ('import {Base} from "./gone.js";\nclass Sub extends Base {}',
     "gone.js::Base", "missing_module"),
])
def test_a_base_that_is_not_established_is_no_edge(tmp_path, code, raw, reason):
    edges, unresolved = _heritage(tmp_path, {"base.js": BASE, "app.js": code})
    assert not edges
    assert {(r, why) for _, r, why in unresolved} == {(raw, reason)}


@pytest.mark.parametrize("ext, code", [
    ("js", "class Base {}\nfunction mixin(b) { return b; }\n"
           "class Sub extends mixin(Base) {}"),
    ("js", "class Base {}\nfunction mixin(b) { return b; }\n"
           "class Sub extends mixin(Base).Inner {}"),
    # No symbol of its own to start an edge from.
    ("js", "class Base {}\nfunction mixin() { return class extends Base {}; }\n"
           "mixin();"),
    ("ts", "class Base {}\nfunction mixin(b) { return b; }\nmixin(1);\n"
           "interface Shape {}\nclass Sub implements Shape, Base {}"),
    ("ts", "class Base {}\nfunction mixin(b) { return b; }\nmixin(1);\n"
           "interface Shape extends Base {}"),
])
def test_an_expression_or_a_type_is_no_base(tmp_path, ext, code):
    _, _, conn = _index_files(tmp_path, {f"a.{ext}": code})
    kinds = {(t, kind) for _, t, kind, _ in _all_edges(conn)}
    assert (f"a.{ext}::mixin", "calls") in kinds
    assert not any(kind == "extends" for _, kind in kinds)
    assert not any(row[2] == "extends" for row in _unresolved(conn))
    conn.close()


def test_a_type_only_import_is_no_base(tmp_path):
    edges, unresolved = _heritage(tmp_path, {
        "base.ts": BASE,
        "app.ts": 'import type {Base} from "./base";\n'
                  'import type * as ns from "./base";\n'
                  "class A extends Base {}\nclass B extends ns.Base {}",
    })
    assert not edges
    assert unresolved == {("app.ts::A", "Base", "missing_symbol"),
                          ("app.ts::B", "ns.Base", "missing_symbol")}


def test_show_lists_the_base_and_follows_a_change(tmp_path):
    project, db, conn = _index_files(tmp_path, {
        "app.js": 'import {Base} from "./base.js";\nclass Sub extends Base {}',
    })
    edge = ("app.js::Sub", "base.js::Base", "extends", "app.js")
    assert edge not in _all_edges(conn)
    (project / "base.js").write_text(BASE)
    index_project(str(project), db)
    assert edge in _all_edges(conn)
    shown = context_show(conn, "app.js::Sub")
    assert "base.js::Base" in json.dumps(shown["extends"])
    conn.close()
