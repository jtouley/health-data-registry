# Access audit: data dictionary and reviewer worksheet

When the crawler can't get a table, what does that tell us about whether a clinician can find and reuse it? A
robots.txt exclusion, a refused request, a browser-only dashboard, a PDF that won't parse, a suppressed count and a
county that publishes nothing are different findings, and a later success must not erase an earlier one. The
access audit ([#908](https://github.com/jtouley/health-data-registry/issues/908)) records them apart and counts
them without folding one into another.

This is the first slice: a data dictionary, synthetic fixtures (`tests/fixtures/access_audit/`) and an offline
report (`src/health_data_registry/access_audit.py`). It:

- fetches nothing and adds no crawler;
- changes no host permission or access rule;
- adds nothing to the MCP server or the hub.

It reads two inputs: a reviewer's tables, kept in an approved workspace outside this repository, and the fetch log
the registry already keeps (`fetch_log/` in the lake). Publisher permissions and policy decisions stay with the
maintainer: the audit records what was found, never what is allowed.

## Running it

```bash
uv run health-data-registry access-audit <folder> [--lake <lake>] [--as-of 2026-06-30]
```

`<folder>` holds the five CSV tables below. `--lake` adds the automated attempts in that lake's fetch log.
`--as-of` counts only the observations made by that date. The report and the records it was built from are
printed as JSON. Keep that output in the workspace too; don't commit it.

## Records

Five tables, one per record type, so changing one never rewrites another. Every table needs every column listed
for it; a blank cell is allowed only where a column says "optional". Any other column (a reviewer's name, notes,
copied data rows) is dropped when the table is read and never reaches the report. Every `locator` and
`evidence_locator` loses any user name, password or key in its query string (`access.redact_url`); never put a
credential in a path.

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
| `locator` | Its address when it was recorded (optional). |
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

| Column | Meaning |
|---|---|
| `attempt_id` | Its identity. |
| `resource_id` | The resource looked at. |
| `task_id` | The task it was for (optional: blank means the resource as a whole). |
| `method` | `manual` (a reviewer) or `automated` (the crawler). |
| `attempted_at` | When: an ISO date or time. A date, or a time without a zone, is read as UTC. |
| `locator` | The address used this time (optional). |
| `discovery_path` | How the address was reached (optional). |
| `outcome` | One of the outcomes below. |
| `format` | The machine-readable format found, such as `csv`, `xlsx`, `pdf` or `html` (optional). |
| `period` | The period the result covers (optional). |
| `scope` | `whole` or `partial`: how much of the task's place the result covers. Required on a success. |
| `flags` | Short codes separated by `;`, in lower case, digits and `_` only, such as `provisional;small_cell` (optional). |
| `evidence_locator` | Where the evidence is (optional). Exported only as an `https` address, and never for a resource whose terms restrict reuse or that is read live only. |
| `resource_state` | `current`, `relocated`, `retired` or `unknown` (optional). |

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
| `downloaded` | From the fetch log: bytes arrived, not judged yet. |
| `fetch_failed` | From the fetch log: any other failed request. |

A fetch-log row becomes an automated attempt when its address is a resource's `locator`, or an address an attempt
used. It counts for every task a reviewer already tried that resource for, and otherwise for the resource alone.
Its outcome comes from the row's refusal `code` (`robots_disallowed`, `timeout`, `blocked`), never from the
wording. Rows logged before codes were kept are read by status only: 401 or 403 is `access_denied`, anything else
`fetch_failed` with the flag `no_code`.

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
| `recovery_among_rechecked` | Resources whose first observation (per method) failed and that were observed again later: how many then succeeded. |
| `full_cohort_transition` | The same successes over every resource whose first observation failed; `not_rechecked` stays an unknown. |
| `success_after_policy_exclusion` | Recoveries whose first observation was a policy exclusion. |
| `per_task` | Each task's `status`, `manual` and `machine` standing. |

A task's status comes from the latest observation of each resource for it, so a retirement after a success ends
that success. A download and a policy exclusion say nothing about the resource, so neither hides an earlier
observation. In order:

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
