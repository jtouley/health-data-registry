<!-- Hand-off only: delete this folder before the pull request opens. Not part of the change.

Branch: claude/raw-as-sent (cbc5d338). Title: raw data stored as the publisher sent it, and pii tags for the person-level guard
Open as a draft, only when the lead says the second refresh of 25 December 2026 is done. Labels: type: data, area: refresh.

First merge main in; it was 22 commits behind at the hand-off:
- src conflicts to settle by hand: crawl.py, live.py, live_models.yml, private_listing.py, registry.py, source_config.py,
  store.py, transform_gen.py and tests/adapters/staging_extensions_helpers.py. #1167 changed crawl.py and store.py
  (the row count check, set_aside_bad, row_drop_note); keep both sides. crawl.py must keep _refuse_challenge (#1170).
- The branch holds #1183's commits, which main has as one squash: for the abstract files take main's side.
- transform/ and contracts/health-data-registry.odps.yaml are generated: take main's side, then `make contracts` and
  `make docs`.
- Commit the merge, then run `make contract-versions BASE=origin/main`: main may have bumped the same contracts.
- After a merge that git calls clean, run mypy and the affected tests: two renames got past git on 25 December.
-->

**What and why**

The stored raw layer now holds what the publisher sent (hard rule 15, #104). **Don't merge before the lead says so:** these contract changes need one refresh and then one server release, in that order.

- **Every column is kept.** Of 45 Socrata sources, six lost columns on load. All are kept now, along with every column of the Census and hospital capacity files.
- **Values keep the publisher's own writing.** `true` was stored as "True", nested values were reordered or dropped, and numbers could be rewritten.
- **The Census files are stored as published.** Years are set out one per row in staging, not on load (#162). The staged tables are identical to the old ones, compared both ways with no differences.
- **Two column tags for the person-level guard.** `not_pii` on a contract column means the guard ignores that column. `pii` means it treats the column as personal. An untagged column works as before. The source's contract is the only place a tag is set, and `make contracts` copies it to marts, views and products. ADR 0016 is amended: the maintainer's decision of 25 December 2026, passed on by the lead session.
- **The load's own fetch record is named as metadata** in ADR 0015 (#151).
- It includes the abstract exponent fix, which has its own PR (#1183) and merges first.

**Every `not_pii` in this PR**

| Contract | Column | What it is | Where the publisher says so |
|---|---|---|---|
| cdc_nwss_h5 | `record_id` | "A unique identifier for each row of data." | https://data.cdc.gov/api/views/mtpu-urpp.json |
| cdc_nwss_measles | `record_id` | the same | https://data.cdc.gov/api/views/akvg-8vrb.json |
| cdc_nwss_mpox | `record_id` | the same | https://data.cdc.gov/api/views/xpxn-rzgz.json |
| hhs_hospital_capacity_facility | `address` | "The address of the facility reporting." | HHS's text as republished: https://data.ct.gov/d/vvtn-9xef |
| hhs_hospital_capacity_facility | `geocoded_hospital_address` | the hospital's map point | not described under this name; an open question in the contract |

Without its tag, each of these four tables is flagged and would not be served. With it, they pass: checked on the live data, all 26,211 rows of the hospital table and samples of up to 8,000 rows of each wastewater table. No other guard rule changes.

**For the reviewers**

- `staging._population_rows` is new. The guard's staged check now sees the first 1,000 values of population-named columns, as the raw page check already does. Without it, `census_state_pop_age` is flagged as one row per person, because its pivot moved to staging. `check_grain` itself is unchanged.
- `private_fill.py` still writes a dashboard's true/false as Python does. Changing it would make an unchanged reading look new.

**Effect on users or on numbers**

No figure changes. Until the refresh and the server release have run, a new server can't read the old release of the sources with a minor version bump, the Census populations included. That is why the order matters.

**Known limits**

- Tableau dashboards: values blanked before storage are a known exception, unchanged and still open for the maintainer.
- The conference abstract stores still hold one merged row per abstract. The publishers' responses are kept beside them.

**Tested**

- Before the latest merges of main: the full offline suite, `make transform` and the smoke test. One test failed in the suite and was fixed (e07d13c2). Since then, only the tests these changes affect; this PR's CI is the full run.
- Fetched from the publishers on this branch: NHANES (340 rows, 20 columns), Census counties (19,170 rows, 99 columns), hospital capacity (26,211 rows, 113 columns), NCHS respiratory deaths (22,368 rows, 14 columns).

**Checklist**
- [x] New features and bug fixes add tests
- [x] No data, secrets or patient information committed
- [ ] New dataset: not applicable
- [x] A changelog fragment in `changelog.d/`
- [ ] Review round posted to this PR by fresh agents, unedited
- [ ] Area reviews posted for the paths touched
- [ ] One fix round by the builder, answering every posted finding
- [ ] "CI result" green on this PR's head commit before merge

**Owner steps**

After merge: a refresh on main, then a server release. No server release between the merge and the refresh.

Part of #104
Fixes #151
Fixes #162

🤖 Generated with [Claude Code](https://claude.com/claude-code)

https://claude.ai/code/session_01TipAHJsXUd9jWRMYfcfn7w
