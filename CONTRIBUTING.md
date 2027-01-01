# Contributing to litecodegraph

Thanks for helping. litecodegraph is a small, single-maintainer project;
contributions that keep it small, deterministic, and honest are the most
welcome kind.

## Ground rules (the project's honesty constraints)

These are load-bearing design rules, not style preferences:

1. **No fabricated edges (design rule).** If a call/import/extends
   target cannot be resolved honestly, store no edge. A missing
   edge means "not statically resolvable" — never guess a target
   to make the graph look more complete. The current
   implementation does not fully meet this rule yet (the known
   exceptions are documented in the README/docs); treat them as
   bugs to close, not as licence to add more guessing.
2. **Language support stays ◐ Partial until it isn't.** If your change
   adds coverage, update [docs/languages.md](docs/languages.md) and
   the README table with the new coverage *and* the remaining limits.
   No "Full" claims without the unresolved cases named.
3. **No unverified numbers.** Performance claims need a reproducible
   benchmark (pinned corpus, command, machine) in the PR. Until a
   benchmark harness is published, the docs claim no index/query times.
4. **Deterministic, local, zero-cloud.** No LLM in the indexer, no
   embeddings, no network calls, no daemon. New runtime dependencies
   need a strong justification in the PR description.

## Development setup

Requires Python 3.9+.

```bash
git clone https://github.com/RavinduNethsara248/litecodegraph
cd litecodegraph
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"     # package + pytest; tree-sitter grammars come with it
python -m pytest litecodegraph/tests/ -q
```

The codebase is deliberately compact:

- `litecodegraph/core.py` — DB schema, indexer, all query functions
- `litecodegraph/cli.py` — argparse CLI (`codegraph` entry point)
- `litecodegraph/mcp.py` — stdio JSON-RPC MCP server (7 tools)
- `litecodegraph/tests/` — tests plus per-language fixtures
  (`fixtures/demo`, `demo_golang`, `demo_reexport`, `demo_require`,
  `demo_rust`)

## Good first issues

New here? Start with an issue labelled
[`good first issue`](https://github.com/RavinduNethsara248/litecodegraph/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22)
— each one is scoped to a small, self-contained change with acceptance
criteria, the files to touch, and the test command to run. Issues
labelled `help wanted` are also open to anyone, but may need a little
more context. Comment on the issue before you start so two people don't
do the same work, and ask questions there if anything is unclear —
that is expected, not a bother.

## Making a change

1. Open an issue first for anything beyond a small fix, so scope can be
   agreed before you invest time. Bug reports with a minimal
   reproducing project (a few files that index wrong) are gold.
2. Branch from `main`; `main` is protected and changes land via pull
   request with CI green.
3. Add or update tests. Resolver changes need a fixture case proving
   both sides: the edge that now resolves, and a nearby case that
   still correctly produces *no* edge.
4. Update the docs your change touches (README, `docs/`) and add a
   `CHANGELOG.md` entry under an "Unreleased" heading describing the
   user-visible change.
5. Keep the PR focused: one concern per PR, no drive-by refactors of
   unrelated code.


## PR guards (Software Factory Lite)

- Docs may only mention real CLI flags: the test suite lints
  README/`docs/*.md` `--flags` against the CLI parser. Flags belonging
  to other tools (pip, twine, `check_release.py`) are allowlisted with
  a comment in `litecodegraph/tests/test_factory_guards.py`.
- Package-code changes need a `CHANGELOG.md` Unreleased entry, or
  `[skip-changelog]` in the PR title.
- `litecodegraph/core.py` changes need a `RESOLVER_VERSION` bump
  (always above main's current value — rebase first if your branch is
  old), or `[no-resolver-change]` in the PR title when resolution and
  indexing behaviour are unchanged. The diff-based check lives in
  `scripts/check_pr_guards.py`; it runs in CI once the maintainer has
  copied `docs/release-workflows/factory-guards.yml.ready` into
  `.github/workflows/` and added it to the required checks.
- If your PR conflicts with `main`, rebase rather than merge; the
  same ready workflow posts a heads-up comment on conflicted PRs
  once installed.
- A red CI run that goes green on re-run is a flake: say so on the
  PR. Wall-clock tests are marked `timing`
  (`python -m pytest -m timing`); they are the first suspect.

## Reporting bugs

Use the bug report template. The most useful reports include: the
litecodegraph version (`pip show litecodegraph`), your Python version,
the exact command, what you expected, what happened, and — for
indexing/resolution bugs — the smallest set of source files that
reproduces it.

## Security issues

Please do not open a public issue for a vulnerability. See
[SECURITY.md](SECURITY.md).
