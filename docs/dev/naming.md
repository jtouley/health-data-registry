# Hugging Face repository names

Every Hugging Face repository of this project starts `<owner>/health-data-registry`, so one prefix finds all
of them, and a token's repository list can be checked at a glance. `<owner>` is `jtouley` unless a variable
says otherwise: `HDR_HF_OWNER` for the public dataset and the Space, `HDR_PRIVATE_HF_OWNER` for the private and
ops datasets (where a workflow or the hosted server sets it).

| Repository | Name | Visibility | Read by | Written by |
|---|---|---|---|---|
| Public dataset (open data releases) | `health-data-registry` | Public | Anyone; the hosted server | `refresh.yml` publish |
| Space (hosted MCP server) | `health-data-registry-mcp` | Public | Clinicians' MCP clients | `deploy-space.yml` |
| Private tier, one per source | `health-data-registry-private-<source-id>` | Private | The hosted server (`private.py`) | The source's crawl workflow |
| Operational state, one per job | `health-data-registry-ops-<job>` | Private | The job that owns it | The job that owns it |

Rules:

- Lowercase letters, digits and hyphens only. No abbreviations: never `hdr-`.
- `<source-id>` is the catalog id with `_` changed to `-`: `croi_abstracts_index` becomes
  `croi-abstracts-index`. One private dataset per source, so one source can be deleted on its own.
- `<job>` names the workflow job: `croi-crawl`, `raw-archive`, `sitemaps`.
- `ops` datasets hold checkpoints, fetch logs and raw bytes. They are never a data product and never public.
- A private or ops dataset is never made public. Its dataset card says so and links here.

## Where the names are built

[`src/health_data_registry/naming.py`](../../src/health_data_registry/naming.py) builds every name. Code calls
`naming.private_dataset(source_id)` or `naming.ops_dataset(job)`; workflows call

```bash
uv run python -m health_data_registry.naming --owner "$OWNER" private croi_abstracts_index
uv run python -m health_data_registry.naming --owner "$OWNER" ops croi-crawl
```

No other file spells a name out. `refresh.yml` builds the `raw-archive` name from `HDR_PRIVATE_HF_OWNER` too, so
nothing can point the archive at another repository or account.

Before any upload to a private or ops dataset, code calls `naming.assert_private(api, repo)` and workflows call

```bash
uv run python -m health_data_registry.naming assert-private "$REPO"
```

It refuses any repo that isn't `<HDR_PRIVATE_HF_OWNER>/health-data-registry-private-...` or `...-ops-...`,
reads an existing repo (so a token that may write to it but not create repos works), creates a missing repo
private, and refuses if Hugging Face reports it public. A missing repo the token can't create is refused with a
message that names it. `hf upload --private`
alone is not enough: it is ignored for a repo that already exists. A new private source or job gets its name
from `naming.py`; it is created by the maintainer before its first run, except `ops-sitemaps`, `ops-release-gate` and `ops-golden`, which
`sitemaps snapshot`, the refresh and `golden.yml` (`naming assert-private`) create private at run time if missing. The refresh's
hand-off bucket is created the same way.

## The repositories today

| Repository | Holds |
|---|---|
| `jtouley/health-data-registry` | Public releases of the public-domain sources |
| `jtouley/health-data-registry-mcp` | The Space |
| `jtouley/health-data-registry-private-croi-abstracts-index` | CROI abstract metadata rows (no text) |
| `jtouley/health-data-registry-private-croi-abstracts-text` | CROI abstract text. CROI Foundation's, never redistributed |
| `jtouley/health-data-registry-ops-croi-crawl` | CROI crawl checkpoint, fetch log and rows so far |
| `jtouley/health-data-registry-ops-raw-archive` | Raw publisher bytes, fetch logs and raw records with their load metadata; created only when the raw archive is turned on |
| `jtouley/health-data-registry-ops-refresh-handoff` | A private **bucket**, not a dataset: the lake as one refresh job hands it to the next, and each source's last published pull; created private by `refresh.yml`, and checked private before every read and write (`naming.assert_private_bucket`) |
| `jtouley/health-data-registry-ops-release-gate` | The release gate's `SERVING`, `builds.jsonl` and `serving_log.jsonl`; created private by `refresh.yml` on its first run with a token |
| `jtouley/health-data-registry-ops-sitemaps` | Weekly sitemap copies, latest page lists and diffs; created by `sitemaps.yml` on its first run |
| `jtouley/health-data-registry-ops-golden` | The golden questions' figures, checked against the publishers (`figures.ndjson`, append-only); created private by `golden.yml` on its first run with a token |
| `jtouley/health-data-registry-ops-source-index` | Dataset discovery runs, the maintainer's Michigan source list, and the weekly dashboard scan |
| `jtouley/health-data-registry-private-<conference>-abstracts` | DOI-harvested abstracts (IDWeek, SHEA, APIC, ICID and others), one per conference: `idweek`, `shea`, `apic`, `icid` (created private on 17 Dec 2026), and `stjude`, `ipasc`, `stihiv`, `bashh`, `hivglasgow` (created private on their first harvest, or by the maintainer where the token cannot create), and `chest`, `ats`, `asn`, `acc` and `aha` (**to be created**) |
| `jtouley/health-data-registry-private-mdhhs-measles-county` | Dated reads of that dashboard, as rows the dashboard shows (no raw answers). Filled by `fill-dashboards.yml`; **to be created** |
| `jtouley/health-data-registry-private-detroit-dhd-covid-archive-daily` | Dated reads of that dashboard, as rows the dashboard shows (no raw answers). Filled by `fill-dashboards.yml`; **to be created** |
| `jtouley/health-data-registry-private-detroit-dhd-covid-deaths-daily` | Dated reads of that dashboard, as rows the dashboard shows (no raw answers). Filled by `fill-dashboards.yml`; **to be created** |
| `jtouley/health-data-registry-private-detroit-dhd-covid-demographics` | Dated reads of that dashboard, as rows the dashboard shows (no raw answers). Filled by `fill-dashboards.yml`; **to be created** |
| `jtouley/health-data-registry-private-detroit-dhd-epi-annual` | Dated reads of that dashboard, as rows the dashboard shows (no raw answers). Filled by `fill-dashboards.yml`; **to be created** |
| `jtouley/health-data-registry-private-detroit-dhd-resp-ed-weekly` | Dated reads of that dashboard, as rows the dashboard shows (no raw answers). Filled by `fill-dashboards.yml`; **to be created** |

The three CROI datasets were created private on 24 Nov 2026, each holding only a dataset card.

## Tokens

The workflows use one secret, `HF_TOKEN`, with write access to the repositories above. Three optional secrets
can override it for one use each, if narrower tokens are wanted later; each would be fine-grained and name its
repositories one by one. The crawl, sitemap and dashboard jobs are moving to the token in the `crawl` GitHub
environment; [automation.md](automation.md#github-environments-maintainer-once) has the order.

| Token | Repositories | Access |
|---|---|---|
| `HF_TOKEN` | Every repository above | Read and write |
| `HF_PUBLISH_TOKEN` (optional) | `health-data-registry` | Write |
| `HF_SPACE_TOKEN` (optional) | `health-data-registry-mcp` | Write |
| `HF_CRAWL_TOKEN` (optional) | The `private-` and `ops-` datasets | Read and write |
| `HDR_PRIVATE_HF_TOKEN` (Space secret) | `health-data-registry-private-croi-abstracts-index`, `health-data-registry-private-croi-abstracts-text`, the four `health-data-registry-private-<conference>-abstracts`, `health-data-registry-ops-source-index`, and the six dashboard datasets (`health-data-registry-private-mdhhs-measles-county`, `...-detroit-dhd-*`) | Read |

When a repository is added or deleted, change any narrower token's list in the same pull request that changes
this page.
Secrets and variables for the workflows are in [automation.md](automation.md).
