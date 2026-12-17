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
| `protocol` | What the study is: `title`, `version`, `population` and `inclusion`, each short (at most 200 characters, at most 50 criteria), so a manifest can't carry free prose or a pasted record |
| `steps` | The tool calls, in the order they ran: each a tool the server registers and only that tool's own arguments (`step_problems` checks them against the server's list) |
| `inputs` | One per source read: `source_id`, `publisher`, `retrieved_at`, `snapshot_id`, `release_ref` and `release_commit` (#6), `raw_sha256`, `contract_version`, `semantic_version`, `app_revision`, `dependency_ref` (the `uv.lock` sha256), `replay`, `redistribution` and `licence` |
| `result` | The complete answer: typed `columns`, `row_keys`, `row_count`, `rows` in key order, `caveats` and `output_sha256` |

A step never holds `query_sql`, because unreviewed SQL is no part of a portable study. It also never holds a
transport argument: `page`, `pin` or `fmt`. A paging pin is a temporary signature from one server process, not a
long-term identifier. The result is assembled across pages instead.

`replay` says how an input can be had again: `exact_replay` (the same copy can be read again),
`re_query_required` (ask the publisher again) or `unavailable`. It is kept apart from `redistribution` and
`licence`, which say what may be passed on. An input whose licence doesn't allow redistribution is never
`exact_replay`, and the result then carries no rows, only `row_count` and `output_sha256`.

## Canonical form

`canonical` is the build manifest's form (`build_manifest.canonical`): keys sorted, no spaces, ASCII. `digest` is
the sha256 of a checked manifest's canonical bytes.

`assemble_result` builds the result from an answer's pages, in any page size or order. It puts the rows in key
order, refuses a missing page (fewer rows than the answer's own count) and a duplicated page (a key twice), and
computes `output_sha256` over the columns, keys, count, rows and caveats. So the same study always gives the same
bytes. A number is an exact decimal written as text at its column's declared `scale`, never a float. A figure the
publisher left out is `null`, never zero.

## Versions

The version is major.minor.patch. A reader refuses a manifest with a newer major version and asks for a newer
server. A newer minor version may add optional fields; an older reader names the field it doesn't know and
refuses the manifest, so update the server to read it. A manifest stays valid for every reader of its major version
that knows its fields. A later slice of #905 adds the migration steps between major versions, before the first one
changes.

Tests: `tests/test_study_manifest.py`, on one hand-written synthetic study (hard rule 5).
