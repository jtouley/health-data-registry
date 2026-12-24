# 0029. Ingestion gets the data in; checks come after

Status: Proposed. Date: 23 Dec 2026. Builds on 0015 (ELT), 0017 (immutable raw) and 0018 (qualify, don't decide).

## Context

A load could be lost before anything was saved, or refused whole over one value: a heading in a new format stopped a
crawl, a size cap stopped a file, one unreadable cell failed staging. The maintainer's decision of 23 Dec 2026:
ingestion's job is to get the data in; the layers after it check that it is what we needed, and it is fixed fast when
it isn't. Raw is never served and isn't downloadable.

## Decision

1. Raw is private everywhere. Refresh jobs hand the lake over through a private bucket, never a workflow artifact,
   and the bucket is checked to be private before every use.
2. Ingestion saves each response and lists it (`landing/<id>/`) before anything reads it. No parse, grain or format
   result stops or undoes it, a person-level table included. It stops for a refused page, an uncatalogued host, the
   pace, or the configured size ceilings (`control_plane/ingestion.yaml`): one for a type that parses from disk, a
   lower one for a type that holds its response in memory. Live reads keep their small limits.
3. Parsing reads saved bytes (`parse <id>`). A record that can't be read is listed with a reason and the sha256
   of its text; the text stays in the saved response only, because the guard can't judge a line with no columns.
4. Staging casts with `TRY_CAST`. A value it can't use leaves the row in with that cell empty, listed as sent in the
   review queue (a blank required text value too); a required column is a test, never an enforced constraint,
   which would fail the model on one value. A missing or new field and a sharp drop in rows are noted on answers. No code's meaning is guessed.
5. A data check that ran and failed qualifies answers and holds nothing (0018, #243): the copy is served and
   published with the failure on it, and an issue is opened the same day. What still blocks: a check that never ran
   (it errored, was not evaluated or has no result), a model that didn't build, a failed unit test, and a copy with
   no rows. In the release build a failed error check is reported as a warning (`transform/macros/qualify.sql`), so
   dbt skips nothing after it and one source never holds the others (#701). A check of what our own SQL built (rows
   kept, one row per key) is never downgraded and still holds: that is our error, not the publisher's. The setting
   is pinned with the build's inputs.
6. **Ingestion no longer refuses, deletes or stops on a person-level table** (the maintainer's decision of 23 Dec
   2026). The row guard still detects one (`adapters/row_guard.py`, unchanged in what it matches), and the finding is
   a flag on what was stored, the same way on every ingestion path: a snapshot's `manifest.json` (`person_level`) for
   a refresh, parse or rebuild; `crawl_state/person_level/<source>.json` for a private fill or listing. A flagged
   load, place or year is **not served or published**: a flagged snapshot never becomes `LATEST`, so the copy before
   it stays, and a flagged place or year is not written into the private store that answers are read from. Every
   other place and year goes on. A live read is not ingestion: it answers from the page it reads, so it is still
   refused.
7. Every crawl and private fill runs one command, `ingest`, with its job list read from the catalog by kind, so a
   new source of a kind that exists needs no code and no workflow. They share one checkpoint: the unit is one saved
   response, the bytes are kept before the checkpoint names them, both go to private storage during the run, and a
   restart asks for nothing it holds. A listing crawl keeps its own walk (a changed total restarts it); the
   dashboard read is one unit and is never replayed.

## Not yet done

- Tags on columns and masking on read from them (the plan's section 5). **Until it lands, private storage holds
  person-level rows unmasked**: the saved responses, raw records and snapshot of a flagged load, in the lake, the
  private hand-off and the private raw and ingest datasets. What keeps them from an answer is only that a flagged
  load is not served or published.
- Hard rule 4's wording in `CLAUDE.md` predates this decision and needs the maintainer's amendment.
- One workflow file. Four keep their own schedules and job names, which `control_plane/crawl_slo.yaml` names; that
  file changes in a pull request of its own, and merging the files goes with it.
- The DOI harvest writes its rows itself (`doi_harvest.py`), not through the paged adapters.
