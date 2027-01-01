"""Software Factory Lite P0 guards, run by the existing pytest CI.

- Docs-claims lint: every ``--flag`` mentioned in README/docs must be a
  real CLI flag (or a known external-tool flag). Catches fabricated
  flags in docs before they merge.
- PR-guard logic: unit tests for scripts/check_pr_guards.py, which CI
  runs against the PR diff once the ready workflow file is copied into
  .github/workflows/ (see docs/release-workflows/factory-guards.yml.ready).
"""
import importlib.util
import os
import re

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")

# Flags belonging to other tools that docs legitimately mention:
# --help (argparse, implicit), check_release.py (--tag/--wheel),
# twine (--skip-existing/--repository-url), pip (--upgrade).
EXTERNAL_FLAGS = {
    "--help",
    "--tag",
    "--wheel",
    "--skip-existing",
    "--repository-url",
    "--upgrade",
}


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


def _cli_flags():
    source = _read("litecodegraph", "cli.py")
    return set(re.findall(r'add_argument\(\s*"(--[a-z0-9-]+)"', source))


def _docs_flags():
    flags = {}
    paths = [os.path.join(ROOT, "README.md"), os.path.join(ROOT, "CONTRIBUTING.md")]
    docs_dir = os.path.join(ROOT, "docs")
    for name in sorted(os.listdir(docs_dir)):
        if name.endswith(".md"):
            paths.append(os.path.join(docs_dir, name))
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
            # Link targets/anchors (e.g. #why-not-grep--sourcegraph)
            # and URLs are not flag mentions.
            text = re.sub(r"\]\([^)]*\)", "]", text)
            text = re.sub(r"https?://\S+", "", text)
            for flag in re.findall(r"--[a-z][a-z0-9-]+", text):
                flags.setdefault(flag, []).append(os.path.relpath(path, ROOT))
    return flags


def test_docs_only_mention_real_cli_flags():
    known = _cli_flags() | EXTERNAL_FLAGS
    unknown = {f: p for f, p in _docs_flags().items() if f not in known}
    assert not unknown, (
        "docs mention flags the CLI does not have: %r "
        "(fix the docs, add the flag, or extend EXTERNAL_FLAGS with a "
        "comment naming the external tool)" % (unknown,)
    )


def _load_guards():
    path = os.path.join(ROOT, "scripts", "check_pr_guards.py")
    spec = importlib.util.spec_from_file_location("check_pr_guards", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guards = _load_guards()


def test_guard_package_code_needs_changelog():
    errors = guards.evaluate(["litecodegraph/cli.py"], "", "feat: x")
    assert any("CHANGELOG" in e for e in errors)


CHANGELOG_DIFF = (
    "diff --git a/CHANGELOG.md b/CHANGELOG.md\n"
    "--- a/CHANGELOG.md\n+++ b/CHANGELOG.md\n"
    "+- Added a thing.\n"
)


def test_guard_changelog_present_passes():
    errors = guards.evaluate(
        ["litecodegraph/cli.py", "CHANGELOG.md"], CHANGELOG_DIFF, "feat: x")
    assert errors == []


def test_guard_skip_changelog_tag():
    errors = guards.evaluate(
        ["litecodegraph/cli.py"], "", "refactor: x [skip-changelog]")
    assert errors == []


def test_guard_tests_and_docs_do_not_need_changelog():
    errors = guards.evaluate(
        ["litecodegraph/tests/test_x.py", "docs/faq.md", "README.md"],
        "", "docs: x")
    assert errors == []


def test_guard_core_change_needs_resolver_bump():
    errors = guards.evaluate(
        ["litecodegraph/core.py", "CHANGELOG.md"],
        CHANGELOG_DIFF + "+    return resolve(node)\n", "fix: resolver")
    assert any("RESOLVER_VERSION" in e for e in errors)


def test_guard_core_change_with_bump_passes():
    diff = CHANGELOG_DIFF + '-RESOLVER_VERSION = "6"\n+RESOLVER_VERSION = "7"\n'
    errors = guards.evaluate(
        ["litecodegraph/core.py", "CHANGELOG.md"], diff, "fix: resolver",
        base_core_text='RESOLVER_VERSION = "6"\n',
        head_core_text='RESOLVER_VERSION = "7"\n')
    assert errors == []


def test_guard_no_resolver_change_tag():
    errors = guards.evaluate(
        ["litecodegraph/core.py", "CHANGELOG.md"],
        CHANGELOG_DIFF + "+    # comment only\n", "docs: core comment [no-resolver-change]")
    assert errors == []


def test_guard_resolver_version_must_not_go_backwards():
    diff = CHANGELOG_DIFF + '-RESOLVER_VERSION = "6"\n+RESOLVER_VERSION = "3"\n'
    errors = guards.evaluate(
        ["litecodegraph/core.py", "CHANGELOG.md"], diff, "fix: stale branch",
        base_core_text='RESOLVER_VERSION = "6"\n',
        head_core_text='RESOLVER_VERSION = "3"\n')
    assert any("backwards" in e for e in errors)


def test_guard_changelog_deletion_only_fails():
    diff = ("diff --git a/CHANGELOG.md b/CHANGELOG.md\n"
            "--- a/CHANGELOG.md\n+++ b/CHANGELOG.md\n"
            "-- Removed an old entry.\n")
    errors = guards.evaluate(
        ["litecodegraph/cli.py", "CHANGELOG.md"], diff, "feat: x")
    assert any("CHANGELOG" in e for e in errors)


def test_guard_version_comment_only_fails():
    diff = CHANGELOG_DIFF + "+    # RESOLVER_VERSION bumped last release\n"
    errors = guards.evaluate(
        ["litecodegraph/core.py", "CHANGELOG.md"], diff, "fix: resolver")
    assert any("RESOLVER_VERSION" in e for e in errors)
