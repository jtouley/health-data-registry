# Access audit: data dictionary and reviewer worksheet

When the crawler can't get a table, what does that tell us about whether a clinician can find and reuse it? A
robots.txt exclusion, a refused request, a browser-only dashboard, a PDF that won't parse, a suppressed count and a
county that publishes nothing are different findings, and a later success must not erase an earlier one. The
access audit ([#908](https://github.com/jtouley/health-data-registry/issues/908)) records them apart and counts
them without folding one into another.

It has a data dictionary, synthetic fixtures (`tests/fixtures/access_audit/`), an offline report
(`src/health_data_registry/access_audit.py`) and a list of the policy conflicts the maintainer has to settle. It:

- fetches nothing and adds no crawler;
- changes no host permission or access rule;
- adds nothing to the MCP server or the hub.

It reads two inputs: a reviewer's tables, kept in an approved workspace outside this repository, and the records
the registry already keeps in its lake: the fetch log (`fetch_log/`) and the snapshot manifests
(`datasets/<id>/.../manifest.json`). Publisher permissions and policy decisions stay with the maintainer: the audit
records what was found, never what is allowed.

## Running it

```bash
uv run health-data-registry access-audit <folder> [--lake <lake>] [--as-of 2026-06-30]
```

`<folder>` holds the five CSV tables below, saved as UTF-8 (a spreadsheet's byte-order mark is fine). `--lake`
adds the automated attempts in that lake's fetch log and snapshot manifests. `--as-of` counts only the
observations made by then: a date counts the whole of that day (UTC), and a time counts up to that moment. The report and the records it was built
from, cut at the same moment, are printed as JSON. Keep that output in the workspace too; don't commit it.

## Records

Five tables, one per record type, so changing one never rewrites another. Every table needs every column listed
for it; a blank cell is allowed only where a column says "optional". Any other column (a reviewer's name, notes,
copied data rows) is dropped when the table is read and never reaches the report.

A `locator` must be an absolute `http` or `https` address, and so must a `discovery_path` or `evidence_locator`
that holds one; anything else is refused. Every such address loses its user name and password, its fragment, and
the query parameters known to carry credentials, such as `api_key`, `token` and `signature` (`access.redact_url`).
A parameter with another name is kept, so never put a credential in an address, in its query or in its path.

### `agencies.csv`: one public-health department each

| Column | Meaning |
|---|---|
| `agency_id` | Its identity. One department is one row, however many websites, reports or dashboards it has. |
| `name` | Its name. |
| `level` | `federal`, `state`, `regional`, `county`, `city`, `tribal` or `other`. |
| `eligible` | `yes` if it is in the audit's cohort, else `no`. Only eligible agencies are counted. |

### `coverage.csv`: the places an agency serves

| Column | Meaning |
|---|---|
| `agency_id` | The agency. |
| `geography_id` | A place. Each agency and place appear together once. |
| `extent` | `whole`, `partial` (it serves part of the place) or `excluded` (inside its area but served by another department, such as a city with its own health department). |

### `resources.csv`: one thing an agency publishes

| Column | Meaning |
|---|---|
| `resource_id` | Its identity, kept when it moves: a relocation is a new attempt with a new `locator`, not a new resource. |
| `agency_id` | The agency that publishes it. A dashboard is a resource, never another agency. |
| `resource_type` | `homepage`, `page`, `report`, `dashboard`, `data_file` or `api`. |
| `locator` | Its address when it was recorded (optional). Two resources never share one. |
| `discovery_path` | How it was found, such as `search`, `catalog`, `referral` or `link_from:<resource_id>` (optional). |
| `publisher_terms` | What the publisher's own words say: `permits_reuse`, `restricts_reuse`, `no_language_located` or `not_checked`. No reuse language located is an unknown, never a prohibition. |
| `institutional_interpretation` | How the institution reads those terms: `not_reviewed`, `reuse_allowed`, `reuse_not_allowed` or `unclear`. |
| `application_policy` | What the registry is set to do with it: `snapshot`, `live_only`, `metadata_only`, `not_fetched` or `maintainer_decision_pending`. |
| `actual_storage` | What the registry actually holds: `none`, `metadata_only`, `live_only` or `snapshot`. |

The last four are separate on purpose: they can disagree, and the disagreement is a finding.

### `tasks.csv`: one question about one agency's place

| Column | Meaning |
|---|---|
| `task_id` | Its identity. |
| `agency_id` | The agency whose place it asks about. |
| `geography_id` | The place. The agency must serve it (`whole` or `partial`), not exclude it. |
| `question` | What is asked, such as "reported chlamydia cases in the county". |
| `period` | The period asked for (optional). |

Another agency's resource can answer a task: a state-hosted table of county counts can answer a county's task.

### `attempts.csv`: one dated observation

Attempts are only ever added. A retry, a relocation or a retirement is a new row; the earlier row stays as it was.

A row with no `task_id` is about the resource as a whole and counts for every task that resource has an attempt
for. It can only say whether the resource was reached (one of the outcomes from `policy_exclusion` to
`fetch_failed` below, or `downloaded`) or that it was retired (`no_qualifying_result` with `resource_state`
`retired`). Any other judgement needs a task.

| Column | Meaning |
|---|---|
| `attempt_id` | Its identity. |
| `resource_id` | The resource looked at. |
| `task_id` | The task it was for (optional: blank means the resource as a whole). |
| `method` | `manual` (a reviewer) or `automated` (the crawler). |
| `attempted_at` | When: an ISO date or time. A time without a zone is read as UTC, and a date as 00:00 UTC that day, so it sorts before a timed row from the same day. Give a time when two rows on one day must be ordered. |
| `locator` | The address used this time (optional). |
| `discovery_path` | How the address was reached (optional). |
| `outcome` | One of the outcomes below. |
| `format` | The machine-readable format found, such as `csv`, `xlsx`, `pdf` or `html` (optional). |
| `period` | The period the result covers (optional). |
| `scope` | `whole` or `partial`: how much of the task's place the result covers. Required on a success. |
| `flags` | Short codes separated by `;`, in lower case, digits and `_` only, such as `provisional;small_cell` (optional). |
| `evidence_locator` | Where the evidence is (optional): an `http(s)` address, or `workspace:<path>` for evidence kept in the workspace. It leaves the workspace only as an `https` address, and only for a resource whose `publisher_terms` are `permits_reuse`, whose `institutional_interpretation` is not `reuse_not_allowed`, and whose `application_policy` and `actual_storage` are not `live_only`. Unknown terms keep it in. Never give a link into the workspace itself (a shared drive) as an `https` address. |
| `resource_state` | `current`, `relocated`, `retired` or `unknown` (optional). A success is never of a `retired` resource. Otherwise it is information for the reader; a retirement is counted through its outcome, `no_qualifying_result`. |

## Outcomes

| Outcome | Meaning |
|---|---|
| `policy_exclusion` | Our access policy (robots.txt, terms) kept the program out. Not a failed request, and not the publisher's answer. |
| `timeout` | The publisher took too long. |
| `access_denied` | The publisher refused the request (401, 403, a block). |
| `browser_only` | The table opens in a browser but not to a program. |
| `parse_failed` | It downloaded but could not be read as a table. |
| `suppressed` | The publisher withholds the figure on purpose. |
| `wrong_geography` | A table, but for another place or level. |
| `no_qualifying_result` | Nothing that answers the task, including a retired resource. |
| `success` | A result that answers the task, for the `whole` place or `partial`. |
| `downloaded` | From the fetch log or a snapshot manifest: bytes arrived, not judged yet. |
| `fetch_failed` | From the fetch log: any other failed request. |

A fetch-log row becomes an automated attempt when its address is a resource's `locator`, or an address an attempt
used. Failing that, it matches the one resource whose address it shares without its query, as each page of a paged
API or listing does; an address two resources share that way matches neither. It counts for every task a reviewer already tried that resource for, and otherwise for the resource alone.
Its outcome comes from the row's refusal `code` (`fetch.FetchRefused.code`), never from the wording, and every
code the package raises is classified on purpose (`access_audit.POLICY_CODES` and `FAILED_CODES`):

- Our own policy's codes (`robots_disallowed`, `crawl_delay_budget`, `host_not_allowed`, `redirect_refused` and
  the rest) are `policy_exclusion`.
- `blocked` with a status is `access_denied`. With no status, the request was never sent because the host refused
  earlier in the run: `policy_exclusion` with the flag `host_blocked_this_run`.
- A 429 is a busy publisher, never a refusal: `fetch_failed` with the flag `rate_limited`.
- A row with no code (logged before codes were kept, a non-200 answer, a redirect not followed) is read by its
  status only, with the flag `no_code`: 401 or 403 is `access_denied`, anything else `fetch_failed`.

A snapshot manifest becomes an automated attempt for each of its source addresses that matches a resource, by the
same address rule, and it counts for tasks as a fetch-log row does. The snapshot was built, so the address was
reached and read into rows. Whether the rows answer a task is not judged there, so its outcome is `downloaded`,
flagged `snapshot_built`, and also `partial_snapshot` for a snapshot cut short with `--max-rows`.

- One attempt per address per snapshot, however many requests went to it, and one per snapshot even when the lake
  holds it under both of its folder layouts.
- It is dated by that address's own fetch, from the raw load's metadata beside its records
  (`raw_records/<id>/<snapshot>.meta.json`). Without that (a partial load, or metadata that can't be read) it is
  dated by the snapshot's last fetch and flagged `dated_by_snapshot`.
- It is counted beside the fetch log's row for the same fetch, not instead of it: the row says the bytes arrived,
  and the manifest says they were read into a snapshot.
- A manifest that can't be read (damaged, or a field of the wrong kind) is left out, named under
  `unreadable_manifests` in the export, and reported once on standard error; the rest of the audit runs. A key the
  store no longer writes is ignored.

An attempt that ends a fetch carries the ending refusal's code on its own row, so there is one row per attempt:
`blocked` for the last of repeated 429s, `rate_limited` when the publisher asks for too long a wait, and `timeout`
when the call runs out of time (also a row of its own when nothing could be sent).

## Policy conflicts

The export lists first, under `policy_conflicts`, every resource whose four reuse fields disagree. The audit
settles none of them and changes no field: they are for the maintainer.

| Conflict | When |
|---|---|
| `held_beyond_policy` | `actual_storage` goes further than `application_policy` allows. From least to most: `none` or `not_fetched`, then `metadata_only`, then `live_only`, then `snapshot`. A live read keeps nothing, but it uses more than metadata, so it counts as going beyond a metadata-only policy. A policy still `maintainer_decision_pending` allows only metadata. |
| `policy_beyond_reuse_terms` | `application_policy` is `snapshot` while `publisher_terms` is `restricts_reuse` or `institutional_interpretation` is `reuse_not_allowed`: either alone raises it. |
| `stored_beyond_reuse_terms` | The same, for `actual_storage`. |
| `interpretation_opposes_terms` | The institution's reading points the other way from the publisher's words (`permits_reuse` read as `reuse_not_allowed`, or `restricts_reuse` as `reuse_allowed`). |
| `snapshot_with_reuse_unknown` | A snapshot is allowed or kept while whether reuse is allowed is still unknown: `publisher_terms` is `not_checked` or `no_language_located` (checked and found silent), and `institutional_interpretation` is `not_reviewed` or `unclear` (reviewed without a verdict). Unknown terms are not a prohibition; this only marks a question still open. |

## Report

| Field | What it counts |
|---|---|
| `eligible_agencies` | Distinct eligible agencies. Two websites, or a dashboard, never add one. |
| `resources_of_eligible_agencies` | Their resources, by type. |
| `service_area_exclusions` | Coverage rows marked `excluded`. |
| `tasks_in_part_served_places` | Tasks whose agency serves only part of the place. |
| `tasks`, `attempted_tasks` | The eligible agencies' tasks, and those with at least one attempt. |
| `manual_success` | Tasks a reviewer answered for the whole place. |
| `machine_given_verified_manual` | For those tasks only, what the program got: `answered`, another status, or `not_attempted`. |
| `full_cohort`, `full_cohort_yield` | Every eligible task by status, untried ones included, and the share answered. |
| `recovery_among_rechecked` | Resources of eligible agencies whose first observation (per method, across their tasks) did not reach them, and that were observed again later: how many a later observation reached. |
| `full_cohort_transition` | The same recoveries over every such resource; `not_rechecked` stays an unknown. |
| `reached_after_policy_exclusion` | Recoveries whose first observation was a policy exclusion. |
| `per_task` | Each task's `status`, `manual` and `machine` standing. |

Recovery is about reaching a resource. Not reaching it means `policy_exclusion`, `timeout`, `access_denied`,
`browser_only`, `parse_failed` or `fetch_failed`. Every other outcome, a download included, reached it: a
suppressed figure or a wrong place is the publisher's answer, not a failure to get there. Recovery counts the
resources eligible agencies publish. Task status counts any resource that answers an eligible task, so a referral
to an ineligible agency's table can answer a task without entering recovery.

A task's status comes from the latest judgement about each resource for it (a success, a suppression, a wrong
place, nothing found or a retirement), by either method. A retirement after a success ends that success, whoever
recorded either. A program that was refused or timed out says nothing about what a reviewer found, so it never
hides a judgement. `manual` and `machine` each take the latest observation by that method alone, where only a
download or a policy exclusion is passed over. In order:

1. `answered`: a success for the whole place.
2. `partial_only`: a success for part of it. A report that leaves out a city never stands for the whole county.
3. `suppressed`.
4. `not_found`: a reviewer found nothing that answers it, or only another place.
5. `unknown`: anything else. A refused or excluded program alone leaves manual availability unknown.

A later success is a new observation beside the earlier one. It says nothing about a change in the publisher's
policy, and the report never infers one.

## Reviewer worksheet

Reviewers fill in `attempts.csv` in the approved workspace, outside this repository and the MCP server, with the
columns above. Start from this header; the row under it is a made-up example:

```csv
attempt_id,resource_id,task_id,method,attempted_at,locator,discovery_path,outcome,format,period,scope,flags,evidence_locator,resource_state
m001,r_example_report,t_example,manual,2026-01-20,https://county.example/reports/2023.pdf,search,success,pdf,2023,partial,excludes_city,https://county.example/terms,current
```

- Record what you saw, not what you think the rule is. Terms and policy decisions belong to the maintainer.
- One row per look. If you look again later, add a row; never edit the old one.
- No patient data, no copied data rows, and no passwords or keys. Your name stays in the workspace's own log, not
  in the table.
