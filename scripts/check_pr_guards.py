#!/usr/bin/env python3
"""PR guards: CHANGELOG + RESOLVER_VERSION discipline.

Pure-stdlib. The rules that used to live in reviewer memory, as a check:

1. A PR that changes package code (``litecodegraph/*.py`` outside
   ``tests/``) must also change ``CHANGELOG.md``, unless the PR title
   contains ``[skip-changelog]``.
2. A PR that changes ``litecodegraph/core.py`` (the resolver/indexer)
   must change the ``RESOLVER_VERSION`` line, unless the PR title
   contains ``[no-resolver-change]``. Bumping the version forces
   existing indexes to rebuild once, so a resolver change without a
   bump silently serves stale edges; a non-resolver core change
   (docs strings, stats, doctor) uses the escape tag instead.
3. When ``RESOLVER_VERSION`` does change, it must increase. A branch
   based on old main can otherwise *lower* it (the PR #69 trap: branch
   set "3" while main was already "6").

Usage in CI (see docs/release-workflows/factory-guards.yml.ready):

    python scripts/check_pr_guards.py --base <base-sha> --head <head-sha> \
        --title "$PR_TITLE"

Exit code 0 = pass, 1 = guard violated (reasons printed), 2 = usage/git error.
"""
import argparse
import re
import subprocess
import sys

PACKAGE_PREFIX = "litecodegraph/"
TESTS_PREFIX = "litecodegraph/tests/"
CORE_PATH = "litecodegraph/core.py"
CHANGELOG_PATH = "CHANGELOG.md"
SKIP_CHANGELOG_TAG = "[skip-changelog]"
NO_RESOLVER_CHANGE_TAG = "[no-resolver-change]"

_VERSION_RE = re.compile(r'^RESOLVER_VERSION\s*=\s*"(\d+)"', re.MULTILINE)


def _changelog_diff(diff_text):
    """The CHANGELOG.md portion of a unified diff ('' if absent)."""
    parts = re.split(r"(?m)^diff --git ", diff_text or "")
    for part in parts:
        if part.startswith("a/%s b/%s" % (CHANGELOG_PATH, CHANGELOG_PATH)):
            return part
    return ""


def _is_package_code(path):
    return (
        path.startswith(PACKAGE_PREFIX)
        and path.endswith(".py")
        and not path.startswith(TESTS_PREFIX)
    )


def _version_in(text):
    if not text:
        return None
    match = _VERSION_RE.search(text)
    return int(match.group(1)) if match else None


def evaluate(changed_files, diff_text, title, base_core_text=None,
             head_core_text=None):
    """Return a list of guard violations (empty = pass).

    ``changed_files``: iterable of repo-relative paths changed in the PR.
    ``diff_text``: unified diff of the PR (used to see whether the
    RESOLVER_VERSION line itself changed).
    ``title``: PR title (escape tags live here).
    ``base_core_text``/``head_core_text``: core.py contents at base/head,
    when available, to enforce that a version change is an increase.
    """
    changed = set(changed_files)
    title = title or ""
    errors = []

    changelog_added = any(
        line.startswith("+") and not line.startswith("+++")
        and line[1:].strip()
        for line in _changelog_diff(diff_text).splitlines()
    ) if diff_text else CHANGELOG_PATH in changed
    if any(_is_package_code(p) for p in changed):
        if not changelog_added and SKIP_CHANGELOG_TAG not in title:
            errors.append(
                "package code changed but CHANGELOG.md did not; add an "
                "Unreleased entry or put %s in the PR title" % SKIP_CHANGELOG_TAG
            )

    if CORE_PATH in changed and NO_RESOLVER_CHANGE_TAG not in title:
        version_line_changed = bool(re.search(
            r'^\+RESOLVER_VERSION\s*=\s*"\d+"', diff_text or "",
            re.MULTILINE))
        if not version_line_changed:
            errors.append(
                "litecodegraph/core.py changed but RESOLVER_VERSION did not; "
                "bump it so existing indexes rebuild, or put %s in the PR "
                "title if resolution/indexing behaviour is unchanged"
                % NO_RESOLVER_CHANGE_TAG
            )

    base_version = _version_in(base_core_text)
    head_version = _version_in(head_core_text)
    if base_version is not None and head_version is not None:
        if head_version < base_version:
            errors.append(
                "RESOLVER_VERSION went backwards (%d -> %d); the branch is "
                "probably based on old main — rebase and set it above %d"
                % (base_version, head_version, base_version)
            )

    return errors


def _git(*args):
    return subprocess.run(
        ["git"] + list(args), capture_output=True, text=True, check=True
    ).stdout


def _git_show(ref, path):
    try:
        return _git("show", "%s:%s" % (ref, path))
    except subprocess.CalledProcessError:
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="base ref/sha")
    parser.add_argument("--head", default="HEAD", help="head ref/sha")
    parser.add_argument("--title", default="", help="PR title")
    args = parser.parse_args(argv)

    try:
        changed = _git(
            "diff", "--name-only", "%s...%s" % (args.base, args.head)
        ).splitlines()
        diff_text = _git("diff", "%s...%s" % (args.base, args.head))
    except subprocess.CalledProcessError as exc:
        print("check_pr_guards: git failed: %s" % exc.stderr.strip(),
              file=sys.stderr)
        return 2

    errors = evaluate(
        changed,
        diff_text,
        args.title,
        base_core_text=_git_show(args.base, CORE_PATH),
        head_core_text=_git_show(args.head, CORE_PATH),
    )
    if errors:
        for error in errors:
            print("PR guard: %s" % error, file=sys.stderr)
        return 1
    print("PR guards passed (%d changed files)" % len(changed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
