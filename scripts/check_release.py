#!/usr/bin/env python3
"""Release consistency gate (not an adversarial wheel validator:
it catches maintainer mistakes — forgotten bumps, stray packages,
wrong tags — not a deliberately crafted wheel).

Release gate: version/tag/changelog consistency and wheel contents.

Stdlib only, Python 3.9+. Versions are X.Y.Z with an optional
a/b/rc prerelease suffix; .post/.dev versions are not supported.
Run before tagging, and (once the ready workflow files in
docs/release-workflows/ are landed via the web editor) in CI on
tag push:

    python scripts/check_release.py --tag v0.6.0
    python scripts/check_release.py --tag v0.6.0 --wheel dist/*.whl

Exits 0 when every check passes, 1 with one ``error:`` line per
failure otherwise. Without --tag it checks internal consistency
only (pyproject vs package vs changelog vs SECURITY.md), which is
what the test suite asserts on every PR.
"""

import argparse
import configparser
import datetime
import io
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?$")


def pyproject_version(root=ROOT):
    """The [project] table's version, section-aware."""
    section = None
    for line in (root / "pyproject.toml").read_text(
            encoding="utf-8").splitlines():
        header = re.match(r"^\[([^\]]+)\]\s*$", line.strip())
        if header:
            section = header.group(1)
            continue
        if section == "project":
            match = re.match(r'^version\s*=\s*"([^"]+)"', line.strip())
            if match:
                return match.group(1)
    return None


def package_version(root=ROOT):
    """The last __version__ assignment wins, as at import time."""
    text = (root / "litecodegraph" / "__init__.py").read_text(
        encoding="utf-8")
    matches = re.findall(r'^__version__\s*=\s*"([^"]+)"', text,
                         re.MULTILINE)
    return matches[-1] if matches else None


def changelog_versions(root=ROOT):
    """Released versions in changelog order (Unreleased excluded).

    Only strict ``## X.Y.Z — YYYY-MM-DD`` headings count; anything
    looser (``## 0.6.0-alpha``, a missing date, trailing text) is
    not a release heading and will fail the latest-version check.
    """
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    return re.findall(
        r"^## (\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?) — \d{4}-\d{2}-\d{2}\s*$",
        text, re.MULTILINE)


def _version_key(version):
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:(a|b|rc)(\d+))?$",
                     version)
    major, minor, patch, stage, num = match.groups()
    rank = {"a": 0, "b": 1, "rc": 2, None: 3}[stage]
    return (int(major), int(minor), int(patch), rank,
            int(num) if num else 0)


def check_consistency(root=ROOT, tag=None):
    errors = []
    proj = pyproject_version(root)
    pkg = package_version(root)
    if not proj or not VERSION_RE.match(proj):
        errors.append("pyproject.toml [project] version missing or "
                      "malformed: {!r}".format(proj))
    if proj != pkg:
        errors.append("version mismatch: pyproject.toml={!r} "
                      "litecodegraph/__init__.py={!r}".format(proj, pkg))
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    headings = re.findall(r"^## (.+?)\s*$", text, re.MULTILINE)
    if not headings or headings[0] != "Unreleased":
        errors.append("CHANGELOG.md must start its version headings "
                      "with '## Unreleased'")
    if headings.count("Unreleased") != 1:
        errors.append("CHANGELOG.md must have exactly one "
                      "'## Unreleased' heading")
    for date_text in re.findall(
            r"^## \d+\.\d+\.\d+(?:(?:a|b|rc)\d+)? — "
            r"(\d{4}-\d{2}-\d{2})\s*$", text, re.MULTILINE):
        try:
            datetime.date.fromisoformat(date_text)
        except ValueError:
            errors.append("CHANGELOG.md heading has invalid date "
                          "{}".format(date_text))
    versions = changelog_versions(root)
    if not versions:
        errors.append("CHANGELOG.md has no released version heading "
                      "(expected '## X.Y.Z — YYYY-MM-DD')")
    elif proj and versions[0] != proj:
        errors.append("CHANGELOG.md latest release is {} but "
                      "pyproject.toml says {} — move Unreleased "
                      "entries under a '## {} — YYYY-MM-DD' heading "
                      "before tagging".format(versions[0], proj, proj))
    if len(versions) != len(set(versions)):
        errors.append("CHANGELOG.md has duplicate version headings")
    keys = [_version_key(v) for v in versions]
    if keys != sorted(keys, reverse=True):
        errors.append("CHANGELOG.md release headings are not in "
                      "descending version order: {}".format(versions))
    security = root / "SECURITY.md"
    if proj and security.is_file():
        supported = re.findall(r"\|\s*(\d+\.\d+)\.x \(latest\)",
                               security.read_text(encoding="utf-8"))
        expected = ".".join(proj.split(".")[:2])
        if supported != [expected]:
            errors.append("SECURITY.md supported-versions table "
                          "should list exactly '{}.x (latest)', "
                          "found {}".format(expected, supported))
    if tag is not None:
        expected = "v" + proj if proj else None
        if tag != expected:
            errors.append("tag {!r} does not match package version "
                          "{!r} (expected {!r})".format(tag, proj,
                                                         expected))
    return errors


def check_wheel(wheel_path, version=None):
    """A wheel must ship exactly the package and its own metadata."""
    errors = []
    path = Path(wheel_path)
    if not path.is_file():
        return ["wheel not found: {}".format(path)]
    try:
        with zipfile.ZipFile(str(path)) as zf:
            names = zf.namelist()
            contents = {name: zf.read(name) for name in names
                        if name.endswith(
                            (".dist-info/METADATA",
                             ".dist-info/entry_points.txt"))}
    except zipfile.BadZipFile:
        return ["not a valid wheel (zip): {}".format(path)]
    if version and not path.name.startswith(
            "litecodegraph-{}-".format(version)):
        errors.append("wheel filename {} does not carry version "
                      "{}".format(path.name, version))
    if len(names) != len(set(names)):
        errors.append("wheel has duplicate entries")
    dist_info = ("litecodegraph-{}.dist-info".format(version)
                 if version else None)
    for name in names:
        parts = name.split("/")
        if ".." in parts or name.startswith("/"):
            errors.append("wheel entry escapes the archive root: "
                          "{}".format(name))
        elif parts[0] == "litecodegraph":
            continue
        elif dist_info and parts[0] == dist_info:
            continue
        elif not dist_info and re.match(
                r"^litecodegraph-[^/]+\.dist-info$", parts[0]):
            continue
        else:
            errors.append("wheel ships unexpected top-level entry: "
                          "{}".format(name))
    for required in ("litecodegraph/__init__.py",
                     "litecodegraph/cli.py",
                     "litecodegraph/core.py",
                     "litecodegraph/mcp.py"):
        if required not in names:
            errors.append("wheel is missing {}".format(required))
    if dist_info:
        metadata_name = dist_info + "/METADATA"
        if metadata_name not in names:
            errors.append("wheel is missing {}".format(metadata_name))
        else:
            metadata = contents[metadata_name].decode("utf-8",
                                                       "replace")
            names_found = re.findall(r"^Name: (.+?)\s*$", metadata,
                                     re.MULTILINE)
            if names_found != ["litecodegraph"]:
                errors.append("wheel METADATA Name must be exactly "
                              "one 'litecodegraph', found "
                              "{}".format(names_found))
            versions_found = re.findall(r"^Version: (.+?)\s*$",
                                        metadata, re.MULTILINE)
            if versions_found != [version]:
                errors.append("wheel METADATA Version must be "
                              "exactly one {!r}, found "
                              "{}".format(version, versions_found))
        entry_name = dist_info + "/entry_points.txt"
        if entry_name not in names:
            errors.append("wheel is missing {}".format(entry_name))
        else:
            entry = contents[entry_name].decode("utf-8", "replace")
            parser = configparser.ConfigParser()
            try:
                parser.read_file(io.StringIO(entry))
                target = parser.get("console_scripts", "codegraph",
                                    fallback=None)
            except configparser.Error:
                target = None
            if target is None or target.strip() != \
                    "litecodegraph.cli:main":
                errors.append("wheel entry_points.txt has no "
                              "'codegraph = litecodegraph.cli:main' "
                              "console script")
        record_name = dist_info + "/RECORD"
        if record_name not in names:
            errors.append("wheel is missing {}".format(record_name))
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="release tag, e.g. v0.6.0")
    parser.add_argument("--wheel", nargs="+", default=[],
                        help="wheel file(s) to inspect")
    parser.add_argument("--root", default=str(ROOT),
                        help="repository root (default: script's repo)")
    args = parser.parse_args(argv)
    root = Path(args.root)
    errors = check_consistency(root, tag=args.tag)
    version = pyproject_version(root)
    for wheel in args.wheel:
        errors.extend(check_wheel(wheel, version=version))
    for error in errors:
        print("error: {}".format(error), file=sys.stderr)
    if errors:
        return 1
    print("release check ok: version {}{}".format(
        version, ", tag {}".format(args.tag) if args.tag else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
