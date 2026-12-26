# Releasing litecodegraph

## Current process (active today)

Releases publish from the existing tag workflow
(`.github/workflows/release.yml`): pushing a `v*` tag builds the
sdist + wheel and uploads to PyPI with a token secret. It does
**not** run the test suite first — the gates below are how that
risk is covered until the ready workflow files land.

1. **Version bump PR.** Bump `version` in `pyproject.toml` and
   `__version__` in `litecodegraph/__init__.py` (CLI and MCP
   read `__version__`), and the supported-versions table in
   `SECURITY.md` (`X.Y.x (latest)`), move
   `CHANGELOG.md` Unreleased entries under
   `## X.Y.Z — YYYY-MM-DD`, and leave an empty `## Unreleased`.
   The test suite enforces this agreement
   (`litecodegraph/tests/test_release.py`), so a forgotten bump
   fails CI on the PR.
2. **Merge on green CI** (branch protection requires the `test`
   check; no direct pushes to main).
3. **Pre-tag check** from a clean checkout of merged main:

   ```bash
   python scripts/check_release.py --tag vX.Y.Z
   pip install build
   python -m build && python scripts/check_release.py \
       --tag vX.Y.Z --wheel dist/*.whl
   ```

4. **Tag and publish.** Create the GitHub release with new tag
   `vX.Y.Z` targeting main — verify the target commit is the
   merged bump commit before publishing. The tag push triggers
   the release workflow.
5. **Verify live.** Watch the workflow to success, then in a
   fresh venv: `pip install litecodegraph==X.Y.Z`,
   `codegraph --version`, and an index/search smoke test.
   `--skip-existing` is set in the workflow, so tagging the wrong
   commit publishes nothing silently — step 4's SHA check and
   step 5's install check are what catch that. (The ready
   workflow below drops `--skip-existing` for PyPI, so after it
   lands a wrong-commit re-tag fails loudly instead.)
   A `test*` tag instead uploads to TestPyPI with its own token;
   it is a rehearsal path, not a release.

## Ready to land: workflow hardening

Two prepared workflow files live in `docs/release-workflows/`.
They are **not active** — the maintainer's current tooling cannot
push `.github/workflows/` files (the GitHub App lacks the
workflows permission), so they must land through the GitHub web
editor or a local push, each as its own PR so the required `test`
check runs on the change:

- `ci.yml.ready` → replace `.github/workflows/ci.yml`.
  Python 3.9/3.11/3.13 matrix — oldest claimed, a mid version,
  and newest; 3.10/3.12 are not sampled (the package claims 3.9+;
  CI currently tests 3.12 only) — quickstart example run, and a gate
  job named `test` so branch protection's required check name is
  unchanged. Expect the matrix to surface 3.9/Windows-era
  breakage the single-version CI never saw; fix forward.
- `release.yml.ready` → replace `.github/workflows/release.yml`.
  Adds a test job the publish jobs depend on (single Python
  3.12 — the matrix above is the version-spread gate), tag/version/
  changelog and wheel-contents gates (`scripts/check_release.py`;
  the `test*` TestPyPI path deliberately skips the tag gate, as
  its tag carries no version), and PyPI Trusted Publishing (no
  long-lived token).

### Landing them via the web editor

1. Open the repo on github.com → `.github/workflows/ci.yml` →
   pencil (Edit) → select all, paste the contents of
   `docs/release-workflows/ci.yml.ready` (drop the STATUS header
   comment) → "Commit changes" → choose **Create a new branch
   and start a pull request**.
2. Wait for the required `test` check on that PR, then merge.
   Note the first matrix run may fail on real 3.9 issues
   (ubuntu-only; no Windows coverage) — that
   is the point; fix them in follow-up PRs, don't weaken the
   matrix to get green.
3. Repeat for `release.yml.ready` → `.github/workflows/release.yml`,
   but first do the Trusted Publishing registration below, or the
   next `v*` tag will fail at publish (fail-safe: nothing uploads,
   but the release stalls).

### Trusted Publishing registration (maintainer clicks, one-time)

1. pypi.org → litecodegraph → **Publishing** → add a GitHub
   publisher: owner `RavinduNethsara248`, repository
   `litecodegraph`, workflow `release.yml`, environment `pypi`.
2. GitHub repo → Settings → **Environments** → create `pypi`
   (optionally add yourself as required reviewer so publishes
   pause for approval).
3. Land `release.yml.ready` as above, cut the next release, and
   confirm the publish job succeeds via OIDC.
4. Only then delete the `PYPI_API_TOKEN` secret
   (Settings → Secrets and variables → Actions) and revoke the
   token on PyPI. TestPyPI keeps its token until registered the
   same way at test.pypi.org.

## Other pending Settings items

Social preview upload, homepage field, Wiki/Projects tabs off,
private vulnerability reporting, Dependabot alerts + secret
scanning + CodeQL enablement, and profile pinning are repo
Settings actions, tracked separately from releases.
