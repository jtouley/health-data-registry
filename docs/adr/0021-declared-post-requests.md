# 0021. Declared POST requests: a fixed request body in the catalog, sent through the shared fetch core

- **Status:** Accepted (the maintainer's decision of 11 Dec 2026 on issue
  [#542](https://github.com/jtouley/health-data-registry/issues/542), option 1). The limits in sections 2 and 3
  are set by this record and bind the fetcher PR; a different limit is a new record.
- **Date:** 2026-12-11
- **Number:** 0021, because 0020 is held by the open pull request
  [#397](https://github.com/jtouley/health-data-registry/pull/397) (one read path).
- **Supersedes in part:** [ADR 0016](0016-crawler-factory.md), section 2 (the `https_file` config) and section 4
  (the shared fetch core): the core, which sends only GET, may also send a POST a catalog entry declares
- **Related:**
  - [ADR 0002](0002-primary-sources-only.md): primary sources only
  - [ADR 0003](0003-provenance-on-every-result.md): provenance on every result
  - [ADR 0005](0005-raw-fetches-hash-addressed.md): raw fetches kept, hash-addressed
  - [ADR 0013](0013-browser-fetcher-on-government-hosts.md): no evasion
  - [ADR 0015](0015-elt-raw-data-stored-as-sent.md): ELT, raw data stored as sent
  - [ADR 0017](0017-immutable-raw-reproducible-builds.md): immutable raw, reproducible builds
  - hard rules 6 (fetches), 8 (provenance), 15 (ELT) and 16 (nothing hard-coded) in
    [CLAUDE.md](../../CLAUDE.md#hard-rules)

## Context

CDC's outpatient influenza-like illness surveillance (ILINet) publishes weekly percent ILI by nation, HHS region
and state. No current source has it: NREVSS is laboratory positivity, NSSP is emergency department visits and
RESP-NET is hospitalisations. FluView Interactive, CDC's own page, downloads it from
`https://gis.cdc.gov/flu2/PostPhase02DataDownload`, which answers only a POST with a JSON body that names the data
source, the region type, the regions and the seasons. A GET answers 405. The answer is a zip holding one
`ILINet.csv`. No other current CDC route serves the percents (issue #542 has the details).

ADR 0016 sends every fetch through the shared fetch core: `crawl.fetcher` builds one getter per source, typed
`Callable[[str], RawFetch]`, one URL in and one GET out. Extensions can't fetch (ADR 0016 section 3), so a source
can't work around it. The maintainer chose, on 11 Dec 2026, to support a POST as a declared, fixed request body on
the generic fetch path rather than ask CDC for a Socrata copy or leave ILINet out.

A POST is a sharper tool than a GET, in five ways:

1. **A body can carry anything.** If its content could come from a question, a tool argument or the environment,
   the fetcher would become a way to send chosen bytes to a government server.
2. **The URL no longer says what was fetched.** Two POSTs to the same URL with different bodies return different
   data, so the URL, `retrieved_at` and the response's sha256 no longer identify the request (hard rule 8).
3. **Redirects change meaning.** By HTTP's rules a 301, 302 or 303 after a POST is usually followed as a GET
   without the body, and a 307 or 308 re-sends the body, possibly to another host.
4. **Retries repeat the request.** A POST is not assumed idempotent, so a retry is safe only when the endpoint is
   a read.
5. **Headers invite imitation.** Endpoints built for a browser page often check `Origin`, `Referer`,
   `X-Requested-With` or cookies. Copying them would be imitating a browser.

## Decision

A catalog entry may declare a POST request. The core sends it under every rule a GET follows, plus the limits
below. Nothing else may make a POST.

### 1. When a POST is allowed

All of these, checked in the catalog review:

- **The publisher serves the data only to a POST.** A GET to the same endpoint answers 405 or serves no data, and
  no other route of the same publisher serves the same data by GET. The catalog entry's review notes say so, with
  the evidence (for ILINet, issue #542).
- **The endpoint is a read.** It is the publisher's own public download or query endpoint, called by its own
  public page with no sign-in, and a request changes nothing on the publisher's side. Form submissions, sign-ups,
  searches that are logged against an account, and anything that creates or changes a record are never declared.
- **The type declares that it takes a request.** For now that is `https_file` only, as a capability on its
  `adapters.TYPES` registration. Giving it to another type changes this ADR.
- **The source is refreshed, not read live.** A declared request on a source whose licence forbids redistribution
  (one `live.is_live` reads per question) is refused when the catalog loads, so no clinician's question ever
  causes a POST. Allowing it is a new record.
- **The source is not read by the browser fetcher.** A declared request on a `browser: true` source is refused
  when the catalog loads, since the browser fetcher sends no body.

### 2. What a request may carry

The request is a block of the type's config, validated by `source_config.py`'s strict per-type model like every
other key (`extra="forbid"`, frozen). For ILINet it looks like this; the exact body comes from FluView
Interactive's own page and is checked in the source PR's catalog review:

```yaml
https_file:
  format: csv
  zip_member: ILINet.csv
  request:
    method: POST          # the only method; anything else is refused at catalog load
    encoding: json        # json | form
    bodies:               # 1 to 8; each is one fetch, read in this order
      - {AppVersion: Public, DatasourceDT: [{ID: 1, Name: ILINet}], RegionTypeId: 3, SubRegionsDT: [], SeasonsDT: []}
      - {AppVersion: Public, DatasourceDT: [{ID: 1, Name: ILINet}], RegionTypeId: 1, SubRegionsDT: [], SeasonsDT: []}
      - {AppVersion: Public, DatasourceDT: [{ID: 1, Name: ILINet}], RegionTypeId: 5, SubRegionsDT: [], SeasonsDT: []}
    params:               # optional, at most 4; each fills one list in every body
      - at: /SeasonsDT    # a top-level key whose declared value is [] in every body
        first: 30         # CDC's own season ids, not years
        last: 65
        each: {ID: number, Name: text}   # one list element per value: {"ID": 30, "Name": "30"}, ...
```

After expansion the first body is
`{"AppVersion":"Public","DatasourceDT":[{"ID":1,"Name":"ILINet"}],"RegionTypeId":3,"SubRegionsDT":[],"SeasonsDT":[{"ID":30,"Name":"30"},...,{"ID":65,"Name":"65"}]}`.

- **Method.** `POST` only. `PUT`, `PATCH`, `DELETE` and any other method are refused when the catalog loads.
- **Bodies.** For `json`, each body is an object. For `form`, a flat map of text to text. The core serialises a
  body the same way every time: compact JSON with sorted keys, UTF-8, or `application/x-www-form-urlencoded` with
  sorted keys. Each serialised body is capped at 16 KiB, a JSON body's nesting depth at 8, and any one text value
  at 512 characters. An empty body is refused (a POST with no body is a GET the endpoint should have allowed).
  A body key whose name is a credential's (the names `access.py` already strips from URLs, such as `key`,
  `apikey`, `token`, `secret`, `password` and `auth`, compared the same way) is refused at catalog load, at any
  depth.
- **Requests per source.** A source declares 1 to 8 bodies, all for its one `api_url` (for ILINet, one per region
  type). Each body is one fetch with its own provenance, read in declared order. That count is the only number of
  requests: parameters never add one.
- **Parameters.** A body may vary only by a declared parameter, and only by whole JSON values, never by text
  inside a string:
  - `at` names a top-level key of the body, as a JSON pointer of one step. Its declared value must be `[]` in
    every body; the parameter fills that list, the same in every body.
  - `first` and `last` are integers from 0 to 100,000, with `first` no greater than `last` and at most 64 values.
  - `each` is the shape of one list element: `number` (the value as a JSON number), `text` (the value as a
    decimal string), or a map of at most 8 keys, each `number` or `text`.
  - A body has at most 4 parameters, each at a different key. They fill lists side by side; they never multiply
    into more bodies.
  - The model expands them when the catalog loads, so every body is a fixed value before anything is fetched.
    There is no placeholder syntax: parameters never come from a clinician's question, a tool argument, an
    environment variable, the clock or a response. A new season is a catalog change, reviewed like any other.
- **Where it goes.** A request has no URL of its own. It goes to the entry's `source.api_url`, which is already
  checked against the source's own hosts.
- **Headers.** None can be declared. The core sends the same headers it sends for a GET, plus `Content-Type` and
  `Content-Length`. Never cookies, `Authorization`, `Origin`, `Referer`, `X-Requested-With` or another user agent.
  A publisher that refuses a POST without them is refused, and that is recorded, not worked around (ADR 0013's
  no-evasion rule).
- **Where the limits live.** The ceilings above (16 KiB, depth 8, 512 characters, 64 values, 8 bodies, 4
  parameters, 8 element keys) are bounds of `source_config.py`'s schema, like the bounded caps ADR 0016 section 2
  already sets there. They limit what a catalog entry may ask the core to send; they are not thresholds that
  decide a result, which hard rule 16 puts in control-plane config. Making them config would let a config change
  widen what the fetcher sends, so raising one is a change to this record.

### 3. How the core sends it

Only through the getter `crawl.fetcher` binds to the source (`for_source`), so every rule in ADR 0016 section 4
applies unchanged: the source's own catalogued hosts, HTTPS on 443 to public addresses, robots.txt, pace,
persisted pace and per-host locks, blocks on 401 and 403, back-off on 429 and 503, the 8-week stop rule, the hosted
call deadline, and `fetch.py`'s byte, time and decompression caps on the response.

The adapter never holds a body and never chooses one:

- **One call, one fetch per body.** For a source with a declared request, the bound getter offers one typed call,
  `declared()`, that sends each body in declared order and returns one `RawFetch` per body, each carrying its
  body's index and `request_sha256`. The `https_file` adapter reads each answer as it reads a GET's and keeps
  their rows in that order.
- **No other route to the endpoint.** On a source with a declared request, a plain URL call to `api_url` is refused
  before any request, so the endpoint is never sent a GET without the body. A body is sent only by the bound
  getter and only to the URL that equals `api_url` after `access.normalise`. An unbound getter, a URL that merely
  starts with `api_url`, or any other URL under the source's scope never carries a body.

Four rules are stricter for a POST:

- **No redirects.** The core calls `fetch()` with `max_redirects=0` for a POST, whatever the type's
  `follows_redirects`, and `fetch.fetch` itself raises `ValueError` for any method but GET with `max_redirects`
  above 0, as it already does for an out-of-range `max_redirects`. Any 3xx answer stops the fetch: it is never
  followed, never turned into a GET and never re-sent to another URL.
- **Retries re-send the same bytes.** A 429, a 503 or a timeout is retried under the same bounded rules as a GET,
  with the identical body. That is safe only because section 1 admits read endpoints alone.
- **robots.txt is never overridden.** The government-host policy that lets a disallowed GET path be read anyway
  (ADR 0016 section 4) does not cover a POST: a POST to a path robots.txt disallows is refused.
- **Refusals name the next step.** A 3xx, a missing-header refusal or a robots.txt disallow on a POST says, in
  plain words, that the publisher's download has changed, that the source keeps serving its last snapshot, and
  that the catalog entry needs a maintainer's review. It never shows an HTTP code alone (hard rule 12).

### 4. Provenance and the raw layer

- **Provenance names the request (hard rule 8).** Each fetch records `method: POST`, the body's index and
  `request_sha256` (the sha256 of the exact body bytes sent) next to the URL, `retrieved_at` and the response's
  sha256: in the fetch log, the snapshot manifest and `get_provenance`. Up to 8 fetches share one URL, so each is
  told apart by its `request_sha256`, not its URL. The body itself is in the catalog, which is public and holds no
  secrets (section 2 refuses credential names), so anyone can rebuild the request from the catalog and check its
  hash.
- **A GET records nothing new.** The method, index and request hash are absent for a GET, so GET manifests,
  snapshot ids and provenance stay byte for byte as they were.
- **GET snapshot ids don't change.** `adapters.method_digest` hashes the type's config block. The `request` key is
  left out of that hash when it is absent, so adding the field to the `https_file` model leaves the digest, and so
  the snapshot id, of every existing `https_file` source exactly as it was.
- **Raw bytes are kept as sent (hard rule 15).** Each response is stored hash-addressed like any other: for a zip,
  the zip itself, with the member's own sha256 in the manifest (ADR 0016 step 2).
- **The request is part of a snapshot's identity.** When present, it sits in the config block that
  `method_digest` hashes (ADR 0016 section 5), so a changed body or season range gives a new snapshot, never a
  rewrite. Because bodies are serialised with sorted keys, reordering a body's keys changes neither the digest nor
  the bytes sent.
- **Answers to physicians** name the source in plain words. The method and hashes appear only in `get_provenance`,
  as hashes already do (hard rule 17's rubric).

### 5. Tests

The fetcher PR adds, beside the existing fetch tests:

- an undeclared body or method refused at catalog load, and an adapter unable to pass one;
- a body or parameter out of bounds (size, depth, text length, range length, `first` above `last`, a negative or
  too-large value, an `at` key missing or not `[]`, too many parameters or element keys, an empty body, an unknown
  key, a credential-named key at any depth) refused;
- a declared request on a live (non-redistributable) or `browser: true` source refused at catalog load;
- an off-host or non-HTTPS `api_url` refused, as for a GET;
- a plain URL call to `api_url` on a source with a declared request refused before any request; an unbound
  getter, and a URL under `api_url` but not equal to it, never sending a body;
- `declared()` returning one fetch per body, in declared order, each with its index and `request_sha256`;
- the expanded body equal to the declared body with only the `at` lists filled, as whole JSON values;
- `fetch.fetch` raising `ValueError` for a POST with `max_redirects` above 0, and every 3xx answer to a POST
  refused, with nothing sent to the `Location`;
- a robots.txt disallow refusing a POST on a government host;
- the 3xx, header and robots.txt refusals naming the next step in plain words;
- retries re-sending the identical bytes, under the existing caps;
- the headers sent: a GET's plus `Content-Type` and `Content-Length`, and nothing a catalog entry could add;
- provenance carrying the method, index and body sha256 into the fetch log and the manifest;
- every GET source unchanged: for each catalog entry today, the same `method_digest`, the same request, the same
  manifest and the same snapshot id;
- property tests over generated bodies and parameters wherever the fetch tests already have them.

## Consequences

- ILINet, and any later publisher whose public download needs a POST, is a catalog entry on `https_file` plus the
  usual contract and models. No new type, no source-specific code.
- The core gains one request kind, still in one place, and the catalog review gains one question: is this
  endpoint a read that serves its data only to a POST?
- Provenance grows by three fields for POST sources only.
- A new season, or any other change to a body, is a reviewed catalog change, not something the fetcher works
  out from the date. The freshness check shows a source that stops updating because its declared range has ended.
- FluView's ILI activity levels, which CDC serves by GET from a different route (a JSON string wrapping JSON, which
  no type reads), are not covered here. Reading them is a separate decision.

## Open questions

1. Should a parameter range be allowed to end at "the season that contains the fetch date", so a new season needs
   no catalog change? This ADR says no: the clock is runtime input, and a reviewed change is cheap once a year.
2. Should another type (`odata`, `socrata`) take a request? Not until a source needs it; then it changes this ADR.
3. Should a live (non-redistributable) source take a request? Not until one needs it; then it changes this ADR.
