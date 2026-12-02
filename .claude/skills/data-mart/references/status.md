# What exists, and what is pending

Several parts of this process were decided on 2 Dec 2026 and are still being built. This page records where each
stood when the skill was written. Before relying on one, check whether it has reached main:

```bash
git fetch origin main
git ls-tree -r --name-only origin/main | grep -E '<a file named below>'
```

If it is on main, use it and say so in the PR; if not, follow the "until then" line. Update this page in the PR
that lands each part.

| Part | Where it was on 2 Dec 2026 | Until it is on main |
|---|---|---|
| Mart generator (model contracts with `source`, `sourceField`, `derivedBy`, `sourceModel`, `calendar`, `candidateKey`, `conformedDimensions`; period models; `<flag>_not_reported`) | Branch `pre-pr/feat/marts-a` (`transform_gen.py`) | Build on that branch, or wait for it |
| Go-live gate (hard rule 17): `golive.py`, `control_plane/golive.yaml`, `eval/golive/` (writer, answerer and evaluator prompts, rubric v2, `evaluation.schema.json`), `eval/golive_run.py`, `eval/golive_ci.py`, `.github/workflows/golive-eval.yml`, the readiness-runs export | Branch `wip/feat-golive-gate` (work in progress) | No command to run. The PR body says "go-live: pending (gate not on main)", and the dataset is not live |
| No-hard-coding guard (hard rule 16 in its PR): `scripts/hardcode_guard.py`, `ci/hardcode-baseline.yaml`, `ci/hardcode-allowlist.yaml` | Branch `pre-pr/fix/nothing-hard-coded` | Read your own diff for literals that are words in a declaration |
| `dim_place` | Issue #223 | Declare `conformedDimensions.place` on the mart's place key column |
| `dim_condition` and the label crosswalk | The conditions work | Declare `conformedDimensions.condition` on the catalog's condition column |
| In-memory models for live-only sources | The live-models lane (#283) | The catalog entry keeps `dbt_models: {status: pending, tracked_in: "#283"}` |
| Hand-written marts moved to generated ones | #283 | Their catalog entries keep `dbt_models: pending`; don't copy them |

What the go-live gate's config says on that branch (`control_plane/golive.yaml`, config not code): 3 passing
runs, each from a different, newly written, sealed set of at least 12 questions, at least 60% of them expecting a
number; each run at least 80% correct and 80% answered. The evaluator scores correct and correct_decline 1,
partly_correct 0.5, anything else 0, and classifies each failure as contract, semantic_model_or_context,
mart_or_dbt, tool_code, catalog or key, with ranked fix items. Readiness runs are recorded by CI in an append-only
log and exported to `control_plane/readiness_runs/`; never edit that export. The config expects the mart at
`transform/models/marts/fct_{id}.sql`, so name a source's fact `fct_<id>`. Its header comment still mentions a
maintainer's review decision; `golive.py` on the same branch says the passing runs are the review and
`decide review` is not required, which is the maintainer's decision of 2 Dec 2026. The model roles (a Sonnet
writer and answerer, an Opus judge) are the maintainer's design; the runner on that branch takes the answerer and evaluator models as arguments and
records the writer's model in each set's header.

Five datasets already live before the gate keep serving at release-2026-11-25's exact contract text until they
pass it (the maintainer's decision of 2 Dec 2026, listed in that config as grandfathered).
