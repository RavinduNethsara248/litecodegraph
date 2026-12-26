"""Release-gating tests: version/tag/changelog consistency and
wheel contents (scripts/check_release.py).

These run on every PR so a version bump that forgets the package,
the changelog, or SECURITY.md — or ships stray top-level
packages — fails CI before any tag exists. The tag check itself
runs at release time via
``python scripts/check_release.py --tag vX.Y.Z`` (see
docs/releasing.md). Wheel checks here use synthetic wheels; the
built wheel is checked by the pre-tag step and, once landed, the
release workflow.
"""

import importlib.util
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_release.py"
if not SCRIPT.is_file():
    if (ROOT / "pyproject.toml").is_file():
        raise AssertionError(
            "scripts/check_release.py missing from the repo — "
            "the release gate must not silently disable itself")
    # Installed-package run (site-packages): the repo script is not
    # shipped, so there is nothing to gate.
    pytest.skip("scripts/check_release.py not present (installed "
                "package)", allow_module_level=True)
_spec = importlib.util.spec_from_file_location(
    "check_release", str(SCRIPT))
check_release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_release)

VERSION = check_release.pyproject_version(ROOT)


def _make_root(tmp_path, pyproject="0.6.0", package="0.6.0",
               changelog=None, security="0.6"):
    root = tmp_path / "repo"
    (root / "litecodegraph").mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "litecodegraph"\n'
        'version = "{}"\n'.format(pyproject))
    (root / "litecodegraph" / "__init__.py").write_text(
        '__version__ = "{}"\n'.format(package))
    if changelog is None:
        changelog = ("# Changelog\n\n## Unreleased\n\n"
                     "## 0.6.0 — 2026-12-26\n\n"
                     "## 0.5.2 — 2026-12-25\n")
    (root / "CHANGELOG.md").write_text(changelog)
    (root / "SECURITY.md").write_text(
        "| {}.x (latest) | ✅ |\n| < {} | ❌ |\n".format(
            security, security))
    return root


def test_version_consistency():
    assert check_release.check_consistency(ROOT) == []


def test_tag_must_match_version(tmp_path):
    # A working checkout may have pending entries. Only a release is tag-ready.
    root = _make_root(tmp_path)
    assert check_release.check_consistency(root, tag="v0.6.0") == []
    errors = check_release.check_consistency(root, tag="v9.9.9")
    assert any("does not match" in e for e in errors)


def test_changelog_latest_is_current_version():
    assert check_release.changelog_versions(ROOT)[0] == VERSION


def test_consistency_fixture_ok(tmp_path):
    assert check_release.check_consistency(_make_root(tmp_path)) == []


def test_pyproject_package_mismatch(tmp_path):
    root = _make_root(tmp_path, package="0.5.2")
    errors = check_release.check_consistency(root)
    assert any("version mismatch" in e for e in errors)


def test_malformed_version(tmp_path):
    root = _make_root(tmp_path, pyproject="0.6", package="0.6")
    errors = check_release.check_consistency(root)
    assert any("malformed" in e for e in errors)


def test_duplicate_changelog_headings(tmp_path):
    root = _make_root(tmp_path, changelog=(
        "## Unreleased\n\n## 0.6.0 — 2026-12-26\n\n"
        "## 0.6.0 — 2026-12-25\n"))
    errors = check_release.check_consistency(root)
    assert any("duplicate" in e for e in errors)


def test_changelog_heading_must_be_strict(tmp_path):
    for bad in ("## 0.6.0-alpha — 2026-12-26\n",
                "## 0.6.0\n",
                "## 0.6.0 garbage\n"):
        root = _make_root(tmp_path, changelog=(
            "## Unreleased\n\n" + bad))
        errors = check_release.check_consistency(root)
        assert errors, bad


def test_unreleased_must_come_first(tmp_path):
    root = _make_root(tmp_path, changelog=(
        "## 0.6.0 — 2026-12-26\n\n## Unreleased\n"))
    errors = check_release.check_consistency(root)
    assert any("Unreleased" in e for e in errors)


def test_changelog_descending_order(tmp_path):
    root = _make_root(tmp_path, changelog=(
        "## Unreleased\n\n## 0.6.0 — 2026-12-26\n\n"
        "## 0.7.0 — 2026-12-25\n"))
    errors = check_release.check_consistency(root)
    assert any("descending" in e for e in errors)


def test_security_supported_version(tmp_path):
    root = _make_root(tmp_path, security="0.5")
    errors = check_release.check_consistency(root)
    assert any("SECURITY.md" in e for e in errors)


def _make_wheel(path, extra=(), version=None, metadata_version=None,
                entry_points=True, entry_text=None):
    version = version or VERSION
    with zipfile.ZipFile(str(path), "w") as zf:
        for name in ("litecodegraph/__init__.py",
                     "litecodegraph/cli.py",
                     "litecodegraph/core.py",
                     "litecodegraph/mcp.py"):
            zf.writestr(name, "")
        info = "litecodegraph-{}.dist-info".format(version)
        zf.writestr(info + "/METADATA",
                    "Name: litecodegraph\nVersion: {}\n".format(
                        metadata_version or version))
        zf.writestr(info + "/RECORD",
                    "litecodegraph/__init__.py,,\n")
        zf.writestr(info + "/WHEEL", "Wheel-Version: 1.0\n")
        if entry_points:
            zf.writestr(info + "/entry_points.txt", entry_text or (
                "[console_scripts]\n"
                "codegraph = litecodegraph.cli:main\n"))
        for name in extra:
            zf.writestr(name, "")


def _wheel(tmp_path, version=None):
    return tmp_path / "litecodegraph-{}-py3-none-any.whl".format(
        version or VERSION)


def test_wheel_contents_ok(tmp_path):
    wheel = _wheel(tmp_path)
    _make_wheel(wheel)
    assert check_release.check_wheel(wheel, version=VERSION) == []


def test_wheel_rejects_stray_top_level(tmp_path):
    wheel = _wheel(tmp_path)
    _make_wheel(wheel, extra=("assets/logo.svg",))
    errors = check_release.check_wheel(wheel, version=VERSION)
    assert any("assets/logo.svg" in e for e in errors)


def test_wheel_rejects_foreign_dist_info(tmp_path):
    wheel = _wheel(tmp_path)
    _make_wheel(wheel, extra=("evil-9.9.dist-info/METADATA",))
    errors = check_release.check_wheel(wheel, version=VERSION)
    assert any("evil-9.9.dist-info" in e for e in errors)


def test_wheel_rejects_traversal_entry(tmp_path):
    wheel = _wheel(tmp_path)
    _make_wheel(wheel, extra=("litecodegraph/../evil.py",))
    errors = check_release.check_wheel(wheel, version=VERSION)
    assert any("escapes" in e for e in errors)


def test_wheel_requires_entry_point(tmp_path):
    wheel = _wheel(tmp_path)
    _make_wheel(wheel, entry_points=False)
    errors = check_release.check_wheel(wheel, version=VERSION)
    assert any("entry_points" in e for e in errors)
    _make_wheel(wheel, entry_text="# notcodegraph\n")
    errors = check_release.check_wheel(wheel, version=VERSION)
    assert any("console script" in e for e in errors)


def test_wheel_metadata_version_checked(tmp_path):
    wheel = _wheel(tmp_path)
    _make_wheel(wheel, metadata_version="9.9.9")
    errors = check_release.check_wheel(wheel, version=VERSION)
    assert any("METADATA Version" in e for e in errors)


def test_wheel_filename_version_checked(tmp_path):
    wheel = _wheel(tmp_path, version="9.9.9")
    _make_wheel(wheel)  # contents carry the real version
    errors = check_release.check_wheel(wheel, version=VERSION)
    assert any("filename" in e for e in errors)


def test_wheel_entry_point_must_be_console_script(tmp_path):
    wheel = _wheel(tmp_path)
    _make_wheel(wheel, entry_text=(
        "[gui_scripts]\ncodegraph = litecodegraph.cli:main\n"))
    errors = check_release.check_wheel(wheel, version=VERSION)
    assert any("console script" in e for e in errors)


def test_changelog_invalid_date_and_duplicate_unreleased(tmp_path):
    root = _make_root(tmp_path, changelog=(
        "## Unreleased\n\n## Unreleased\n\n"
        "## 0.6.0 — 2026-99-99\n"))
    errors = check_release.check_consistency(root)
    assert any("exactly one" in e for e in errors)
    assert any("invalid date" in e for e in errors)


def test_security_missing_and_stale_rows(tmp_path):
    root = _make_root(tmp_path)
    (root / "SECURITY.md").unlink()
    assert any("missing" in e
               for e in check_release.check_consistency(root))
    root = _make_root(tmp_path)
    with open(str(root / "SECURITY.md"), "a") as fh:
        fh.write("| 0.5.x | ✅ |\n")
    assert any("stale" in e
               for e in check_release.check_consistency(root))


def test_unreleased_must_be_empty_at_tag(tmp_path):
    root = _make_root(tmp_path, changelog=(
        "## Unreleased\n\n- forgotten entry\n\n"
        "## 0.6.0 — 2026-12-26\n"))
    assert check_release.check_consistency(root) == []
    errors = check_release.check_consistency(root, tag="v0.6.0")
    assert any("not empty" in e for e in errors)


def test_wheel_backslash_and_case_entry(tmp_path):
    wheel = _wheel(tmp_path)
    _make_wheel(wheel, extra=("litecodegraph/..\\evil.py",))
    assert check_release.check_wheel(wheel, version=VERSION)
    _make_wheel(wheel, entry_text=(
        "[console_scripts]\nCodeGraph = litecodegraph.cli:main\n"))
    assert check_release.check_wheel(wheel, version=VERSION)
