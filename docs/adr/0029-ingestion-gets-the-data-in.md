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
   result stops or undoes it, except the person-level guard: a load it refuses has its saved responses removed
   (hard rule 4), before anything is handed on or archived. It stops for a refused page, an uncatalogued host, the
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
6. Every crawl and private fill runs one command, `ingest`, with its job list read from the catalog by kind, so a
   new source of a kind that exists needs no code and no workflow. They share one checkpoint: the unit is one saved
   response, the bytes are kept before the checkpoint names them, both go to private storage during the run, and a
   restart asks for nothing it holds. A listing crawl keeps its own walk (a changed total restarts it); the
   dashboard read is one unit and is never replayed.

## Not yet done

- Tags on columns, masking on read from them, and the person-level guard becoming a detector. Until then the guard
  still refuses, and a refused load's bytes are removed.
- What the guard never saw stays in private raw: a response that couldn't be parsed, and one saved by a run that
  was killed before the guard read it. Saving first makes both possible; masking on read is what will cover them.
- A private fill sends its saved responses to its private dataset during a long run. When the guard then refuses a
  place, those already sent are deleted from the dataset's latest commit; the dataset's git history still has them
  until it is squashed, which is the maintainer's to do.
- One workflow file. Four keep their own schedules and job names, which `control_plane/crawl_slo.yaml` names; that
  file changes in a pull request of its own, and merging the files goes with it.
- The DOI harvest writes its rows itself (`doi_harvest.py`), not through the paged adapters.
