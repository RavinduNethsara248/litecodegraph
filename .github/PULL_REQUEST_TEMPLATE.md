## What this changes

<!-- One or two sentences. Link the issue it closes, if any: Closes #NN -->

## Why

<!-- The problem this solves. For resolver changes: which construct
     resolves now that didn't before? -->

## Checklist

- [ ] Tests pass: `python -m pytest litecodegraph/tests/ -q`
- [ ] New/changed behavior has tests (resolver changes: a fixture case
      for the edge that now resolves **and** a nearby case that still
      correctly produces no edge)
- [ ] Conservative resolution: unresolvable targets store no edge
      where the resolver can tell (known exceptions stay documented)
- [ ] Docs updated where behavior changed (README / `docs/`, including
      the ◐ Partial language table if coverage changed)
- [ ] `CHANGELOG.md` entry added under "Unreleased"
- [ ] No unverified performance numbers added (claims need a
      reproducible benchmark in this PR)
- [ ] No new runtime dependencies (or justified above)
