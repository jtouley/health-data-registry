# The skills this repo uses

## Which skill for which work

This repo uses the outside skills that earned their place in the maintainer's ratings
([Outside skills we've used](https://claude.ai/code/artifact/bb6ca1eb-0207-44d6-ac03-23141120ea9e)), each for the
work below. Skills rated 2 or lower there are left out. Two CI skills are on trial and marked Unrated until the
maintainer rates them; github-actions-templates is the CI and merge-gating area review, and
deployment-pipeline-design is a builder criterion. The two ODCS skills are here at the maintainer's request.

CLAUDE.md, "Skills and how to use them", has the rules for every skill.

| Work | Skill (source) | When to use it |
|---|---|---|
| README and docs | good-readme ([adewale/good-readme](https://github.com/adewale/good-readme)) | Every change to the README, design docs, runbooks, SECURITY, CONTRIBUTING or CHANGELOG; checks that docs match the code. Rated 4.5 |
| README and docs | better-writing ([jakubkrehel/skills](https://github.com/jakubkrehel/skills)) | Wording of docs, tool descriptions and every user-facing answer template. Rated 4 |
| README and docs | readme-roast ([hidai25/readme-roast](https://github.com/hidai25/readme-roast)) | README structure and install steps only; ignore its growth-hacking advice. Rated 3.5 |
| New source | add-source (this repo, [.claude/skills/add-source/](../../.claude/skills/add-source/SKILL.md)) | Every new dataset, from the publisher's link to a PR ready for review: `/add-source <link>` |
| Contracts and models | using-dbt-for-analytics-engineering ([dbt-labs/dbt-agent-skills](https://github.com/dbt-labs/dbt-agent-skills)) | Every dbt model and semantic-model change; run its column-level impact check. Rated 4.5 |
| Contracts and models | adding-dbt-unit-test (dbt Labs) | Unit tests for metric logic: totals never summed, rates never summed, snapshot changes. Rated 4.5 |
| Contracts and models | maintaining-dbt-documentation (dbt Labs) | Describe every column in clinical words, never restate its name. Rated 2.5; docs only |
| Contracts and models | dbt-transformation-patterns ([wshobson/agents](https://github.com/wshobson/agents)) | Layering: sources → staging → marts → metrics. Rated 3.5 |
| Contracts and models | odcs-data-contracts ([bitol-io/open-data-contract-standard#390](https://github.com/bitol-io/open-data-contract-standard/pull/390), in [.claude/skills/](../../.claude/skills/odcs-data-contracts/SKILL.md)) | Every contract; also the ODCS area review ([Review round](../../.claude/skills/land-pr/SKILL.md#review-round)). Where either ODCS skill says to run its validator script, run `uv run health-data-registry validate` |
| Contracts and models | odcs-context ([bitol-io/open-data-contract-standard#390](https://github.com/bitol-io/open-data-contract-standard/pull/390), in [.claude/skills/](../../.claude/skills/odcs-context/SKILL.md)) | Every `context` block; read by the ODCS review when a PR touches one |
| Pipeline | build-data-pipeline, model-data, load-data ([motherduckdb/agent-skills](https://github.com/motherduckdb/agent-skills)) | Adapters, snapshot loading into Parquet, DuckDB modelling, constraints; never build-data-pipeline's AI-enrichment step (hard rule 9). Rated 4 |
| Data quality | gx-configure-expectations (Great Expectations, shipped in the package) | Contract quality rules: only assert what the codebook states; an all-null column passes value checks, so add fill-rate checks; keep a metric error apart from a data failure. Rated 4 |
| Data quality | SodaCL docs (no public skill) | Freshness and reconciliation rules per source. Rated 3 |
| Security | sharp-edges ([trailofbits/skills](https://github.com/trailofbits/skills)) | Every change to fetchers, the SQL sandbox, workflows, tokens or the hosted server. Rated 4.5 |
| Hosting | cloud-run-basics, google-cloud-waf-security, cloud-run-alert-configuration ([google/skills](https://github.com/google/skills)) | Only if the server moves to the Cloud Run fallback: pinned image digests, one service account per job, job-failure alerts. Rated 4.5 |
| Hosting | terraform-skill ([antonbabenko/terraform-skill](https://github.com/antonbabenko/terraform-skill)) | Only if infrastructure moves to Terraform: reviewed plan files, drift, blast radius. Rated 4 |
| Start page and guide | site-design (this repo, [.claude/skills/site-design/](../../.claude/skills/site-design/SKILL.md)) | Every change to `site/`, `docs/site.yaml` or `webpages.py`: open every screenshot and judge the look by eye |
| Catalog site, later | Owl-Listener designer-skills, Krehel UI set, no-ai-design-slop | Only when a public catalog page is built. Rated 4–4.5 |
| CI and merge gating | deployment-pipeline-design, github-actions-templates ([wshobson/agents](https://github.com/wshobson/agents)) | CI and merge gating: every change to workflows or the ruleset (github-actions-templates also reviews it; [Review round](../../.claude/skills/land-pr/SKILL.md#review-round)). Unrated (on trial) |
| Review round | code-review (built into Claude Code), plus one or two area reviews: sharp-edges, odcs-data-contracts, using-dbt-for-analytics-engineering, github-actions-templates or better-writing | The one review round only, up to three fresh agents: `/code-review <PR number>` always, then the first area that applies (security, ODCS, data, CI and merge gating, docs), and a second only when the PR spans two or more areas ([Review round](../../.claude/skills/land-pr/SKILL.md#review-round)). Each agent's entire prompt is the skill name and the PR number, and each posts its full review to the PR itself. Every other skill here is a builder criterion, not a review agent |
| Fix round | fix-round (this repo, [.claude/skills/fix-round/](../../.claude/skills/fix-round/SKILL.md)) | The one fix round only, run by the builder once the reviews are posted ([Fix round](../../.claude/skills/land-pr/SKILL.md#fix-round)) |
| Fix round | simplify (built into Claude Code) | Optional, inside the one fix round only; never a separate round |

Left out: DuckDB's duckdb-skills (rated 1; DuckDB's own docs are more useful), wshobson data-quality-frameworks
(rated 2; the changes made with it were reverted), and HashiCorp terraform-style-guide (rated 1.5).

## Installing the outside skills in a session

The table above names the outside skills this repo uses and where each comes from. They are third-party
text, so a session installs only their markdown, with nothing that grants tools or runs code, and outside the repo
(`~/.claude/skills/`), where they are never committed. These are the steps a new session repeats. The two
[ODCS skills](#the-odcs-skills) are versioned in the repo instead, so these steps don't apply to them.

### For each skill in the table

1. **Find the skill's folder in its source repository.** It is the folder that holds a `SKILL.md`. For example,
   `plugins/sharp-edges/skills/sharp-edges/` in trailofbits/skills, `skills/better-writing/` in jakubkrehel/skills,
   or `plugins/cicd-automation/skills/github-actions-templates/` in wshobson/agents. Read its `SKILL.md` on GitHub
   first and list the other files it links to (often a `references/` folder).
2. **Download the markdown files only**, pinned to a specific commit SHA rather than `main`, into a scratch folder
   of their own:
   `curl -sSfL https://raw.githubusercontent.com/<owner>/<repo>/<commit-sha>/<path>/SKILL.md -o <scratch>/SKILL.md`,
   then the same for each linked `.md` file. Never clone the repository, and never download scripts, binaries,
   `package.json`, `requirements.txt` or anything else the skill folder holds.
3. **Check that nothing executable came along.** Every downloaded file must be plain markdown with no shebangs and
   no inline shell-command syntax (bang plus backticks):
   `find <scratch> -type f ! -name '*.md'` prints nothing, `grep -rlE '^#!' <scratch>` prints nothing, and
   ``grep -rn '!\`' <scratch>`` prints nothing. Read each file once, as you would third-party code. A skill whose
   instructions need its scripts, an installer, an API key or a network install is skipped (CLAUDE.md, "Rules for
   every skill").
4. **Replace the front matter with an allowlist (`name` and `description` only)** so neither `allowed-tools:`
   (single-line or YAML list form) nor `hooks:` can survive, and install:

   ```sh
   mkdir -p ~/.claude/skills/<name>/references
   # Keep only the body after the second '---', prefixed with minimal front matter:
   { printf -- '---\nname: <name>\ndescription: <one-line description>\n---\n'; \
     awk 'BEGIN{n=0} /^---$/{n++; next} n>=2{print}' <scratch>/SKILL.md; \
   } > ~/.claude/skills/<name>/SKILL.md
   cp <scratch>/references/*.md ~/.claude/skills/<name>/references/   # only if the skill has references
   grep -rnE '^(allowed-tools|hooks):' ~/.claude/skills/<name>/       # prints nothing
   ```

   `<name>` is the `name:` in the skill's front matter, so `/<name> <PR number>` starts it.
5. **Start review agents after installing.** A fresh agent loads the skills present when it starts, so install a
   skill before the review round that names it.

## The repo's own skills

Six skills are versioned in the repo, under `.claude/skills/`: our own add-source, fix-round, land-pr and site-design,
and odcs-data-contracts and odcs-context ([docs/dev/outside-skills.md](#the-odcs-skills)). The other outside skills
are installed in each session's `~/.claude/skills`, outside the repo, from the sources in the table below: their
markdown files only, with their `allowed-tools` lines removed. They are never committed; `.gitignore` ignores
everything under `.claude/skills/` except those six as a guard (the `.claude/skills/*` form is needed so the
exceptions can re-include their directories).

`fix-round` and `add-source` are two of this repo's own skills, versioned at
[.claude/skills/fix-round/SKILL.md](../../.claude/skills/fix-round/SKILL.md) and
[.claude/skills/add-source/SKILL.md](../../.claude/skills/add-source/SKILL.md).
A session opened on the repository loads them from there as project skills, so they are never copied into
`~/.claude/skills/`. That way they can't fall out of step with the repo: a change to one lands through a pull
request like any other file. If either is in
`~/.claude/skills/` from an older session, delete it there, so the repo's copy is the only one.

## The ODCS skills

`odcs-data-contracts` and `odcs-context` are versioned in `.claude/skills/` at the maintainer's request. They come
from [bitol-io/open-data-contract-standard#390](https://github.com/bitol-io/open-data-contract-standard/pull/390),
commit `5e1292fe8284329a346678a99414d024b4121a42`, under the Apache-2.0 licence, which each `SKILL.md` states. Each
folder holds the upstream `SKILL.md` and `references/`, byte for byte.

- **To update them,** copy those files again from a newer commit, change the commit named here, and land it through
  a pull request. Don't edit the copies.
- **The validator script is left out.** `validate_contract.py` fails this repo's lint, and `selftest.py` needs the
  ODCS repository's examples. Where a skill says to run the script, run `uv run health-data-registry validate`,
  which checks every contract against the official ODCS schema.
- **Delete any copy in `~/.claude/skills/`,** as with fix-round, so the repo's copy is the one used.
