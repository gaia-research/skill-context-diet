# Handoff: five-rule audit remediation (skill-context-diet)

Refs: https://github.com/gaia-research/skill-context-diet/issues/8, umbrella gaia-research/gaia-skill-tree#2668.

## Findings addressed
- **F1 (rule 1, minor)**: no CI ran the 22 existing tests; workflow scripts were only string-grepped.
- **F2 (rule 3, material)**: designer == judge, and the designer could also be a subject model, with nothing disclosing it.

## Implementation
- `.github/workflows/test.yml`: on pull_request and push to main, runs `python3 -m pytest -q tests` and `node --check` on every `*.workflow.js` (glob, so PR #7's `bakeoff-any-size.workflow.js` is covered once merged).
- `context_diet_ablation.py`: `session_summary` (returned by `status`, `accept` and all other session commands) now carries `selfJudged` (true when designerModel is in models) and `selfJudgedNote`; each `modelGuidance` cell carries `selfJudged` (judge == that model). Text output prints a `selfJudged:` line. Derived from existing state, so existing sessions need no migration. Not a ban.
- `ABLATION.md`: Limitations entry on self-judging with suggested claim wording.
- `tests/test_context_diet_ablation.py`: one appended test (designer in models -> true; not in models -> false). No reorganization, to limit conflicts with open PR #7.

## Validation evidence
- `python3 -m pytest -q tests` -> 23 passed (22 existing + 1 new).
- Same command with the fix stashed -> 1 failed (the new test), 22 passed.
- `node --check` on ablation.workflow.js and bakeoff.workflow.js -> exit 0; on a file containing `x = = 1` -> exit 1 (so the job goes red).
- `.github/workflows/test.yml` parses as YAML.

## Real usage
Ran the CLI against a temp file with a temp CONTEXT_DIET_STATE_DIR: `ablate init --designer-model p/m1 --models p/m1 p/m2 --json` printed `selfJudged: true` at top level, true for p/m1 and false for p/m2 in guidance; `ablate status` text printed the `selfJudged:` line. The `accept` path returns the same summary function (covered by shared code, not separately exercised with a full trial).

## Not addressed
None.

## Limitations
- The workflow has not run on GitHub yet (first run is on this PR); validated locally only.
- The flag is disclosure only; the judge is still always the designer.
- Per-cell `selfJudged` for recorded evidence compares the stored judge to the model.

## Owner decisions
- Whether to later require a distinct judge when more than one model is available.
- Whether to make the CI check required in branch protection.

Independent review: pending (separate reviewer, recorded by campaign lead).
