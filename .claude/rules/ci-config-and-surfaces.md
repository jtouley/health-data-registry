---
paths:
  - "src/**"
  - "scripts/**"
  - ".github/**"
  - "catalog/**"
  - "contracts/**"
  - "semantic/**"
  - "transform/**"
  - "control_plane/**"
  - "eval/**"
  - "Makefile"
  - "pyproject.toml"
  - ".pre-commit-config.yaml"
  - "tests/test_surfaces.py"
---

# CI, sealed sets, config and surfaces

Full text of these hard rules; CLAUDE.md, "Hard rules", has the short forms.

## Rule 13

13. **Mutation tests are an optional manual run (workflow_dispatch, make mutate); they gate nothing.** Floor 70%.
    `.github/workflows/mutation.yml` has no schedule; a run, when someone starts one, files each survivor as an
    issue (label `mutation-survivors`) to kill with a test or explain there. No pull request, merge, data refresh,
    hub publish, tag, release or Space deploy waits for a mutation run or a survivor issue, and `make check` does
    not run them (the maintainer's decision of 12 Dec 2026: "Fix the mutation gate once and for all, just pull it as an optional run, no schedule.").

## Rule 14

14. **Sealed sets stay sealed.** Don't read `eval/sealed/` while developing, and never change prompts, contracts or
    metrics because of a held-out result.

## Rule 16

16. **Nothing hard-coded.** Thresholds, weights, model paths and lists of datasets are control-plane config (e.g.
    `control_plane/golive.yaml`), read by the code that applies them; no threshold or dataset id is written in code.
    The config changes only in a PR that changes nothing else (`contract_check.py`), for the maintainer to approve.
    By the maintainer's decision of 23 Dec 2026, the discovery settings and the sitemap list live in a private
    Hugging Face dataset instead (`private_settings.py`), and change there without a PR; the limits that protect
    publishers and keys stay fixed in code.

## Rule 17

17. **The go-live question tests are optional**
    ([ADR 0024](../../docs/adr/0024-go-live-checks-qualify-not-block.md), amended 25 Dec 2026; `golive.py`,
    [eval/README.md](../../eval/README.md), `.github/workflows/golive-eval.yml`). The maintainer's decision of 25 Dec 2026:
    "the question test may need to just be an optional thing and shouldn't block datasets from going live but it
    sounds like it might be incredibly expensive, should shouldn't be on a set schedule. We might just need a golden
    question set to check for overall regressions that hits enough of the data sources".
    - They run only when the maintainer starts them, on the datasets they name, and block and gate nothing. The
      workflow is disabled in the repository's Actions settings; only the maintainer enables or starts it.
    - A run of a dataset writes 3 new question sets: a Sonnet writer (from `context-pack` alone), a Sonnet answerer
      through the real MCP server, and an Opus judge on the fixed rubric (`eval/rubric.md`), with the score computed
      by `eval/score.py`, never by the judge. A dataset passes when all 3 sets, for its exact contract text, score
      at least the config's threshold (80%) with every question answered.
    - Passing qualifies an answer; it doesn't gate one. Every licence-allowed (`hosting: public`) dataset is in the
      hub release, and the hosted server serves every source, restricted ones live or from their private store
      ([ADR 0027](../../docs/adr/0027-every-source-served-off-switch-per-source.md); rule 10 still keeps restricted
      licences out of the release). `HDR_SOURCES_OFF` switches sources off by id. Since 25 Dec
      2026 (the maintainer's decision: "No you can't show doctors this or anything that would make them question out tool … Ai inherently carries this risk") no answer says whether a dataset has passed;
      `readiness` and the release manifest do. The data checks that ran (quality.py, the release
      gate's dbt build) qualify answers as before.
    - They run in CI (the `eval` GitHub environment holds the keys), from main only, one matrix job per dataset.
      Fix items become labelled issues; the readiness export (`control_plane/readiness_runs/`) lands by a bot PR
      that changes nothing else.
    - Replies to physicians name the source in plain words; the URL, date and APA 7 citation only when asked; never
      a hash, snapshot id or contract version (the rubric marks each as a defect).
    - Mutation tests gate nothing here (rule 13: an optional manual run).

## Rule 18

18. **Thin surfaces over one core** ([ADR 0028](../../docs/adr/0028-surfaces-are-thin-adapters.md), #51). The MCP server,
    the hosted HTTP API and the CLI are thin adapters over one shared core (registry, query, tools). No surface may
    contain its own query, aggregation, refusal or provenance logic. `tests/test_surfaces.py` checks what a test can
    (the machinery imports, engine reads and provenance fields, and the same answer through each surface; ADR 0028
    lists what it can't), and review catches the rest.
