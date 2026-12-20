# Study manifest

A study manifest lets a second researcher recreate a study's table in a fresh session and check that every input is
the same, without SQL or the original conversation (#905). This page covers the first slice: the schema, its
canonical form and its checks, in `src/health_data_registry/study_manifest.py`. How a client builds a manifest, the
replay that verifies one and the physician-readable replay result come in later slices of #905.

## Where it lives

A manifest is composed in the client's own workspace, from answers the read-only tools already give. The MCP
server never stores one. Nothing in a manifest is uploaded to the server, and it holds no transcript, credential,
private URL or user code.

## What it holds

| Field | What it records |
|---|---|
| `schema`, `schema_version` | `hdr.study-manifest` and the schema version, such as `0.1.0` |
| `protocol` | What the study is: `title`, `version`, `population` and `inclusion`, each length-bounded (each field at most 200 characters, at most 50 criteria) to keep free prose and pasted records out |
| `steps` | The tool calls, in the order they ran: each a tool the server registers and only that tool's own arguments (`step_problems` checks them against the server's list) |
| `inputs` | One per source read: `source_id`, `publisher`, `retrieved_at`, `snapshot_id`, `release_ref` and `release_commit` (#6), `raw_sha256`, `contract_version`, `semantic_version`, `app_revision`, `dependency_ref` (`uv.lock:` followed by the lock file's sha256), `replay`, `redistribution` and `licence` |
| `result` | The answer: typed `columns`, `row_keys`, `row_count`, `rows` in key order, `caveats` (at most 50, each at most 400 characters) and `output_sha256`. A text cell is at most 2,000 characters. There are no rows when an input is restricted (below) |

A step never holds `query_sql`, because unreviewed SQL is no part of a portable study. It also never holds a
transport argument: `page`, `pin` or `fmt`. A paging pin is a temporary signature from one server process, not a
long-term identifier. The result is assembled across pages instead.

`replay` says how an input can be had again: `exact_replay` (the same copy, the same snapshot or hub release, can
be read again), `re_query_required` (it has to be asked of the publisher again, and may differ) or `unavailable`.
It is kept apart from `redistribution` and `licence`, which say what may be passed on. An input whose licence
doesn't allow redistribution can't be replayed exactly, because no copy of it is published: its `replay` is
`re_query_required` or `unavailable`, and the result carries no rows, only `row_count` and `output_sha256`. A
result with every input shareable always carries its rows.

## Canonical form

`canonical` is the build manifest's form (`build_manifest.canonical`): keys sorted, no spaces, ASCII. `digest` is
`sha256:` followed by the hex sha256 of a checked manifest's canonical bytes; `output_sha256` is bare hex.

`assemble_result` builds the result from an answer's pages, in any page size or order. It puts the rows in key
order, refuses a missing page (fewer rows than the answer's own count) and a duplicated page (a key twice), and
computes `output_sha256` over the columns, keys, count, rows and caveats. So the same study always gives the same
bytes. A number is an exact decimal written as text at its column's declared `scale`, never a float. A figure the
publisher left out is `null`, never zero.

## Replay and verification

`verify(recorded, replayed)` checks a replay against the recorded study. Its `verdict` is one of:

- `same`: the same table, from the same inputs;
- `same_table`: the same table, though something it was made from changed;
- `different`: a different table;
- `cannot_check`: the study can't be checked, because a recorded source wasn't read or its copy is gone.

`findings` lists each reason as a code with its detail, for programs. `said` gives the same reasons as plain
sentences a physician can read. It names sources by their plain names (from `names`, else the publisher, told apart
when two share one) and column names as words, never as a code or an id. Each sentence claims only what was
compared.

| Code | What changed | What the physician reads (example) |
|---|---|---|
| `source_not_read` | A recorded source isn't among the replay's inputs | "The replay didn't read CDC NNDSS Weekly Data, which the recorded study used, so this table can't be checked against the recorded one. Check the replay's steps." |
| `release_missing` | A recorded copy couldn't be read in the replay: its release is gone, or the paging pin that read it expired | "The copy of CDC NNDSS Weekly Data that the study recorded can't be read any more…; a newer copy was not used in its place. To use the current copy, rerun the study and save it as a new revision; the recorded study stays as it was." |
| `source_added` | The replay read a source the recorded study didn't | "The replay also read US Census Bureau, which the recorded study didn't." |
| `source_changed` | A source was read from another copy | "CDC NNDSS Weekly Data was read from a newer copy (fetched 2026-12-10 instead of 2026-12-01)." |
| `definitions_changed` | A contract or semantic version changed | "Since the study was recorded, CDC NNDSS Weekly Data's definitions (how its figures are read) were updated, so a difference can come from that." |
| `population_changed` | The protocol's population or inclusion criteria, or a step's places or subgroup (sex, age group, race and ethnicity, the groups compared), changed; a period is not a population | "The replay asked about a different population than the recorded study (the places and the age group changed), so a difference can come from that." |
| `analysis_changed` | The steps, the app revision or its dependencies changed | "The replay ran a different version of the analysis (its steps or the software changed), so a difference can come from that." |
| `formatting_only` | The layout or notes changed, the rows didn't (rows are matched by column name, so a reorder is no change) | "Only the layout or notes of the table changed; the numbers are the same." |
| `values_changed` | The rows changed, with one of the reasons above | "The numbers changed: 1 row changed (for example Michigan, 2024: cases 41 → 44; rate per 100k 0.41 → 0.44)." |
| `values_changed_same_inputs` | The rows changed though nothing above did | "…so one of the two study files may have been changed after it was made. Compare each with the copy you saved or were sent, or ask the person who shared it." |
| `rows_not_compared` | The tables differ, but their rows can't be compared one by one: kept out for a restricted input, or other columns or keys | "The table differs from the recorded one. Its rows aren't kept in the study (the source's licence doesn't allow it), so only their number (5 rows then, 4 now) and a fingerprint could be compared." |

When the table is the same but something it was made from changed, `said` ends "The numbers are the same as in the
recorded table." When a recorded source isn't read or its copy is gone, nothing else is compared, and a newer copy
is never used in its place.

`new_revision(original, replayed)` records a refresh as a new revision: the replay with `revision_of` set to the
original's digest. The original is never changed, so both stay citable.

## Versions

The version is major.minor.patch. Within one major version, a reader accepts any manifest whose fields it knows. A
newer minor version can add optional fields: an older reader refuses a manifest that uses one, names the field and
asks for a newer server. A reader refuses a manifest with a newer major version outright. Version 0.2.0 added the
optional `revision_of`, so a 0.1.0 manifest still loads. A later slice of #905 adds the migration steps between
major versions, before the first one changes.

Tests: `tests/test_study_manifest.py`, on one hand-written synthetic study (hard rule 5).
