# 0025. Dataset discovery: list what publishers offer, screen it, never load it

- **Status:** Proposed (the maintainer accepts or changes it)
- **Date:** 2026-12-17
- **Spec:** the maintainer, 17 Dec 2026: "Add the Gemini decision work and push that whole feature to PR … Let's
  rerun this weekly. … we need to have a source in the MCP that knows what external data may be available and has
  descriptions of its use, up-to-datedness etc."
- **Related:**
  - [ADR 0002](0002-primary-sources-only.md): primary sources only
  - [ADR 0006](0006-no-llm-extraction.md): no LLM extraction into stored data (hard rule 9)
  - [ADR 0018](0018-show-everything-qualify-dont-decide.md): show everything; qualify, don't decide
  - [ADR 0022](0022-data-currency-declared-observed-derived.md): data currency, declared, observed and derived
  - the discovery settings (`discovery.yaml`), kept in a private dataset by the maintainer's decision of 23 Dec
    2026 ([automation.md](../dev/automation.md#private-settings)); government portals only, fixed in code

## Context

The registry answers from the datasets in its catalog, each added by hand with a reviewed contract. A physician
can't ask it what else exists: data.cdc.gov alone lists about 1,100 datasets (17 Dec 2026), of which the catalog
held 40. A first run that day listed them all and asked an automated screen about each new one. Its usefulness and
person-level answers were good; its "is this discontinued?" answer was not (old NNDSS tables from 2015 to 2020 were
scored as current), so how current a dataset is has to come from the publisher's own date, not from a model.

## Decision

1. **A weekly job lists, and only lists.** `health-data-registry discover` (`discovery.py`), run by
   `.github/workflows/discovery.yml` each Monday and on demand, reads each portal in the config through the
   portal's own catalog API, on the publisher's own host (`https://data.cdc.gov/api/catalog/v1`, GET only, no key).
   It keeps only the portal's own official datasets (the endpoint also returns other portals' assets, community
   uploads, views, charts and maps), records each dataset's own metadata (name, description, column names, the
   data's last-updated date, category, licence, link, and the update frequency the publisher states) and marks the
   ones the catalog already holds. Matching by dataset id misses twins (NHSN's preliminary hospital respiratory
   data has the same 322 columns as the catalogued `cdc_nhsn_hrd`), so a dataset whose API field names hold every
   source field of a catalogued source's contract is also marked "possibly the same data as" that source, with the
   counts; its values are never compared here, and the mark says so. Whether a dataset's linked documentation still
   answers is not checked: it would mean fetching hosts that are neither catalogued nor in the config, a hard rule 6
   question left to [#923](https://github.com/jtouley/health-data-registry/issues/923). It never reads a data row
   and never loads a dataset: adding one is still a reviewed catalog entry and contract.
2. **One new host, the screen's, named in the config and reached only through the shared fetch core** (hard
   rule 6). The listing comes from the publisher's own host, so it needs no exception. Which hosts are listed is
   the config's `portals`, and nothing in code checks them against the catalog's publisher hosts, only that each is a
   government host: adding a portal is itself the rule-6 decision, the maintainer's, made in the settings, and fetch.py's
   checks (HTTPS, a public address, that one host) still apply to it. The screen,
   `generativelanguage.googleapis.com`, is not a publisher and receives no data row: this ADR makes it the one
   exception to "catalogued publisher hosts only", limited to what follows. POST only, one request per dataset, to
   the config's `screen.url` host alone (fetch.py's `allowed_hosts`), over HTTPS, with no redirect followed, the key
   in its request header only. The host is also pinned in code (`discovery.SCREEN_HOSTS`): a config naming any other
   host is refused, so an edit to `screen.url` can't send the key elsewhere, and another host needs a change to this
   ADR first. Only the weekly job reaches it, never the MCP server; ADR 0002 holds, since no figure ever comes from
   it.
3. **The screen's answers are a suggestion for a reviewer, never a fact** (hard rule 9, ADR 0006). They are stored
   in the ops dataset as the screen's answers (with its model and a fingerprint of the questions), and anything
   that shows them labels them as an automated screen. What the screen reads is the publisher's public metadata
   alone. Nothing it says changes a number, a catalog entry, a contract or what is loaded. When the model or the
   screen block changes (its URL, model, what is sent, or the questions and their criteria), every answer is asked
   again: each stored answer keeps a fingerprint of the block, and an answer with another fingerprint is never
   shown as this screen's.
4. **Currency is a plain check on the publisher's own `data_updated_at`** (when it last changed the data, not a
   metadata edit): updated recently, in the past year, or not for over a year, by the day counts in the config. No
   model is asked whether a dataset is discontinued. It is a plain measure for datasets the registry hasn't
   catalogued, which have no declared frequency to judge by; catalogued datasets keep ADR 0022's currency.
5. **Possibly person-level datasets are listed by name and columns only, marked, and never loaded** (hard rule 4).
   It fails closed: a dataset is marked unless the current screen (same fingerprint) answered population-level at or
   above the config's cut-off, so an unscreened, over-cap, failed or out-of-date answer leaves it marked. It does
   not rest on the model alone: the publisher's own name, description or column names using one of the config's
   `person_level_terms` ("public use", "line list", "microdata" and others) mark it whatever the screen said, which
   catches CDC's COVID-19 Case Surveillance Public Use Data. The mark is stored with each dataset. An unmarked
   dataset is "not flagged", never "confirmed population-level": the screen reads the publisher's own free text, which
   can steer its answer, so no tool or loader treats the absence of the mark as clearance, and a reviewed catalog
   entry stays the only way a dataset is loaded. A dataset already in the catalog is a reviewed entry, is not
   screened, and has the mark left empty (not assessed here).
6. **Suppression is recorded, never worked around.** The screen is asked whether the publisher's description says
   small counts are suppressed, and the answer is kept beside the dataset (with whether the description sent was
   cut, since such notes often come late in it). Nothing tries to recover a suppressed value.
7. **Config, not code** (hard rule 16). The portals, the catalog and screen URLs, the model, the questions, the
   per-run cap, the retries, the longest single wait and the run's minutes, the person-level cut-off and terms and
   the currency day counts are in `discovery.yaml` (#910), read strictly. Since 23 Dec 2026 it is a private setting that
   changes without a pull request, so the limits are fixed in code (`discovery.py`): the number of portals, the catalog
   API's path, the person-level cut-off's floor (0.5), its base terms and the wording of its question (the settings can
   only make the safeguard stricter). A wait longer than the config allows, or a run that reaches
   its minutes, stops the run's screening and says so; the rest wait for the next run. No wait runs past the run's
   minutes, and the workflow's job timeout leaves room beyond them for setup, the listing and the upload (a test
   checks it against the longest run the code allows), so a slow week is cut short and kept, never killed unsaved. A screen still busy
   after its last retry stops the screening the same way.
8. **Where the runs go.** Each run is written to the private ops dataset `health-data-registry-ops-source-index`
   (`naming.ops_dataset`) as `discovery/<date>/` and `discovery/latest/`: `candidates.json` (the publisher's
   metadata), `scored.csv` (the screen's answers), `questions.json` (what was asked) and `run.json` (what the run did
   and didn't do: listings cut short or failed, datasets not yet screened, a screen that stopped). A portal whose
   listing fails keeps its rows from the last run, and the other portals go on. Only datasets new since the
   last run, or whose publisher's date changed, are screened; the rest keep their answers. The upload refuses a
   repository that isn't the owner's private ops dataset. The Michigan source index in the same dataset
   (`latest/sources.csv`) is never touched.
9. **The secrets live in a `discovery` GitHub environment** the maintainer creates: `DISCOVERY_SCREEN_KEY` (the
   screen's key, set only on the step that runs the screen) and `DISCOVERY_HF_TOKEN` (a write token for the ops
   dataset, set only on the download and upload steps). Their names are used nowhere else, so no repository or
   organization secret can stand in for them if the environment is missing or lacks one (GitHub creates a missing
   environment on a job's first run, with no rules). The job runs only on main's code. Without the key the run lists
   and uploads, and screens nothing. A refused key or a failed listing fails the run after its upload, and the
   workflow opens or comments on the issue "Dataset discovery needs attention".
10. **The MCP tool that shows this comes after** (a later pull request): per dataset, the publisher's own
    description and use, its last-updated date and currency, whether it may be person-level, whether it is already
    loaded, and the screen's suggestion labelled as such, in plain clinical words.

## Consequences

- A physician can learn what exists beyond the catalog, and the maintainer gets a ranked list of what to add next.
- Sending public metadata to a model provider is new. It is metadata the publisher already publishes, sent from
  the weekly job, never from the server, and never with a question a physician asked (hard rule 6's "no telemetry"
  is unchanged).
- The screen's API and model are named in the config; if either changes or goes away, the job still lists and
  uploads, records why nothing was screened, and the config changes in a pull request of its own.
- The first weekly run screens again every dataset of the 17 Dec 2026 initial load, whose answers have no question
  fingerprint and were asked other questions.

## Amendment note, 26 Dec 2026: links on health pages, and a trial pull

The maintainer asked, 26 Dec 2026
([#1293](https://github.com/jtouley/health-data-registry/issues/1293)): "links are buried, so I just want to
essentially grab every link they have, then run them through say the JEv or Gemini decision API for a probability of
having health data we care about, then automatically create configs for them and trial pull them". For that, #1295
allows two things this record didn't ([automation.md](../dev/automation.md#link-finder) has the job):

- **Links and their wording may be sent to the screen.** For a link found on a government health page: its text,
  the heading above it, the page's title and its address, with session, tracking and key parameters removed.
  Nothing from inside a linked file and no data row is sent: addresses a pulled file holds are kept in the private
  inventory and never sent. One request may ask about several links. The job is
  `dashboard-scan.yml`'s `score`, in the `discovery` environment, to the same host, with the same key. Never the MCP
  server. The score is a suggestion (hard rule 9).
- **A trial pull may fetch a found file from a government host before it is catalogued.** One fetch per link, ever,
  up to the settings' cap and size, with the scan's browser fetcher, robots.txt policy, pace, refusal stop and the
  jobs' shared record of refusals. The file, its profile and a draft catalog entry, contract and semantic model go
  to the private ops dataset only. A file read as one row per person is flagged and not drafted. Nothing is loaded,
  published or used in an answer: that still needs a catalogued host and a reviewed contract.

The same day the maintainer widened it, in their words: "I don't just want the Michigan Health Department data. I
want to go after every single county and every major city that has data in Michigan. This should be self-growing
from the links that it thinks might be valuable." How this is built is #1295's choice: the scan follows every page
of each site in its private settings, and a government site the screen rates as Michigan public health joins on its
own, with robots.txt obeyed. Health departments and cities whose own domain isn't under a government suffix are
added to `registry.GOVERNMENT_DOMAINS`, each named. Files on a vendor's host are not fetched: government hosts only
(changed on 30 Dec 2026, below).

This widens hard rule 6's narrow exception for finding data: a found file, on a government host, is fetched to see
what it is.

## Amendment note, 30 Dec 2026: a site's folder on its website vendor's host

The first real run could not open the sites of governments whose `robots.txt` is redirected to their website
vendor's host. The maintainer wants those public pages readable. A site in the private settings may now name the one
folder it owns there (`vendor_folder`: a host and a path prefix). Only that folder, and the host's `robots.txt`, may
be opened there, on a host under one of the vendor domains the private settings list, for that site only, in its crawl job and in the trial pull, at one 10-second pace shared with the
site, with `robots.txt` obeyed. The vendor's host is not a government host (`registry.is_government_host` doesn't
change), so nothing else opens on it, and a source on one still needs a catalogued host and a reviewed contract.
