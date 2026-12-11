# 0021. Declared POST requests: a fixed request body in the catalog, sent through the one fetch core

- **Status:** Accepted (the maintainer's decision of 11 Dec 2026 on issue
  [#542](https://github.com/jtouley/health-data-registry/issues/542), option 1); the limits below are drafted for
  that decision
- **Date:** 2026-12-11
- **Amends:** [ADR 0016](0016-crawler-factory.md), section 2 (the `https_file` config) and section 4 (the shared
  fetch core): a getter that only sends GET becomes one that also sends a POST a catalog entry declares
- **Related:**
  - [ADR 0002](0002-primary-sources-only.md): primary sources only
  - [ADR 0003](0003-provenance-on-every-result.md): provenance on every result
  - [ADR 0005](0005-raw-fetches-hash-addressed.md): raw fetches kept, hash-addressed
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

ADR 0016 sends every fetch through one getter, `crawl.fetcher`, typed `Callable[[str], RawFetch]`: one URL, GET
only. Extensions can't fetch (ADR 0016 section 3), so a source can't work around it. The maintainer chose, on
11 Dec 2026, to support a POST as a declared, fixed request body on the generic fetch path rather than ask CDC for
a Socrata copy or leave ILINet out.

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

A catalog entry may declare a POST request. The core sends it through the one getter, under every rule a GET
follows, plus the limits below. Nothing else may make a POST.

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

### 2. What a request may carry

The request is a block of the type's config, validated by `source_config.py`'s strict per-type model like every
other key (`extra="forbid"`, frozen):

```yaml
https_file:
  format: csv
  zip_member: ILINet.csv
  request:
    method: POST                 # the only method; anything else is refused at catalog load
    encoding: json               # json | form
    body: {...}                  # the body, as data: a JSON object, or a flat map of text for a form
    params:                      # optional: declared, bounded parameters, expanded at catalog load
      season: {first: 30, last: 65}
```

- **Method.** `POST` only. `PUT`, `PATCH`, `DELETE` and any other method are refused when the catalog loads.
- **Body.** For `json`, an object. For `form`, a flat map of text to text. The core serialises it the same way
  every time: compact JSON in declared key order, UTF-8, or `application/x-www-form-urlencoded`. The serialised
  body is capped at 16 KiB, a JSON body's nesting depth at 8, and any one text value at 512 characters. An empty
  body is refused (a POST with no body is a GET the endpoint should have allowed).
- **Parameters.** A value may vary only by a declared parameter: an integer range with `first` and `last` and at
  most 64 values, such as a season list. The model expands it into the body when the catalog loads, so the body
  is a fixed value before anything is fetched. Parameters never come from a clinician's question, a tool argument,
  an environment variable, the clock or a response: there is no placeholder for any of them. A new season is a
  catalog change, reviewed like any other.
- **Requests per source.** A source may declare up to 8 bodies for its one `api_url` (for ILINet, one per region
  type). Each is its own fetch with its own provenance, read in declared order.
- **Where it goes.** A request has no URL of its own. It goes to the entry's `source.api_url`, which is already
  checked against the source's own hosts.
- **Headers.** None can be declared. The core sends the same headers it sends for a GET, plus `Content-Type` and
  `Content-Length`. Never cookies, `Authorization`, `Origin`, `Referer`, `X-Requested-With` or another user agent.
  A publisher that refuses a POST without them is refused, and that is recorded, not worked around (ADR 0013's
  no-evasion rule).

### 3. How the core sends it

Through `crawl.fetcher`'s getter, bound to the source (`for_source`), so every rule in ADR 0016 section 4 applies
unchanged: the source's own catalogued hosts, HTTPS on 443 to public addresses, robots.txt and the government-host
policy, pace, persisted pace and per-host locks, blocks on 401 and 403, back-off on 429 and 503, the 8-week stop
rule, the hosted call deadline, and `fetch.py`'s byte, time and decompression caps on the response. The adapter
asks for the source's URL as it does today. The core reads the declared request from the bound source and sends
it. An adapter can't pass a body.

Two rules are stricter for a POST:

- **No redirects.** Any 3xx answer to a POST stops the fetch in plain words. It is never followed, never turned
  into a GET and never re-sent to another URL.
- **Retries re-send the same bytes.** A 429, a 503 or a timeout is retried under the same bounded rules as a GET,
  with the identical body. That is safe only because section 1 admits read endpoints alone.

### 4. Provenance and the raw layer

- **Provenance names the request (hard rule 8).** Each fetch records `method: POST` and `request_sha256`, the
  sha256 of the exact body bytes sent, next to the URL, `retrieved_at` and the response's sha256: in the fetch log,
  the snapshot manifest and `get_provenance`. The body itself is in the catalog, which is public and holds no
  secrets, so anyone can rebuild the request from the catalog and check its hash.
- **A GET records nothing new.** The method and request hash are absent for a GET, so GET manifests, snapshot ids
  and provenance stay byte for byte as they were.
- **Raw bytes are kept as sent (hard rule 15).** The response is stored hash-addressed like any other: for a zip,
  the zip itself, with the member's own sha256 in the manifest (ADR 0016 step 2).
- **The request is part of a snapshot's identity.** It sits in the type's config block, whose digest already keys
  a snapshot (ADR 0016 section 5), so a changed body or season range gives a new snapshot, never a rewrite.
- **Answers to physicians** name the source in plain words. The method and hashes appear only in `get_provenance`,
  as hashes already do (hard rule 17's rubric).

### 5. Tests

The fetcher PR adds, beside the existing fetch tests:

- an undeclared body or method refused at catalog load, and an adapter unable to pass one;
- a body or parameter out of bounds (size, depth, text length, range length, empty body, unknown key) refused;
- an off-host or non-HTTPS `api_url` refused, as for a GET;
- every 3xx answer to a POST refused, with nothing sent to the `Location`;
- retries re-sending the identical bytes, under the existing caps;
- the headers sent: a GET's plus `Content-Type` and `Content-Length`, and nothing a catalog entry could add;
- provenance carrying the method and the body's sha256 into the fetch log and the manifest;
- every GET source unchanged: same request, same manifest, same snapshot id;
- property tests over generated bodies and parameters wherever the fetch tests already have them.

## Consequences

- ILINet, and any later publisher whose public download needs a POST, is a catalog entry on `https_file` plus the
  usual contract and models. No new type, no source-specific code.
- The fetch core gains one request kind, still in one place, and the catalog review gains one question: is this
  endpoint a read that serves its data only to a POST?
- Provenance grows by two fields for POST sources only.
- A new season, or any other change to the body, is a reviewed catalog change, not something the fetcher works
  out from the date. The freshness check shows a source that stops updating because its declared range has ended.
- The activity levels on FluView's GET route are not covered here: their body is a JSON string wrapping JSON,
  which no type reads. Reading them is a separate decision.

## Open questions

1. Should a parameter range be allowed to end at "the season that contains the fetch date", so a new season needs
   no catalog change? This ADR says no: the clock is runtime input, and a reviewed change is cheap once a year.
2. Should another type (`odata`, `socrata`) take a request? Not until a source needs it; then it changes this ADR.
