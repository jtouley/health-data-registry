# 0023. AtlasPlus: a declared POST on `dashboard_export`, id-list text values, and a read timeout per source

- **Status:** Accepted (the maintainer's decision of 12 Dec 2026, given in chat: "accept ADR 0023"; recorded in
  [#794](https://github.com/jtouley/health-data-registry/pull/794))
- **Date:** 2026-12-12
- **Number:** 0023, the next free number on 12 Dec 2026
- **Amends:**
  - [ADR 0021](0021-declared-post-requests.md), sections 1 to 5: the `request` capability goes to a second type,
    a body value may be a comma-joined list of integer ids, the body ceilings differ for that type, and a source
    with a declared request may set its own read timeout
  - [ADR 0016](0016-crawler-factory.md), section 1 (the `dashboard_export` row) and section 2 (its config): the
    `atlasplus` flavour gets its config block
- **Related:**
  - [ADR 0003](0003-provenance-on-every-result.md): provenance on every result
  - [ADR 0007](0007-odcs-contracts-and-semantic-models.md): the contract facts rule
  - [ADR 0013](0013-browser-fetcher-on-government-hosts.md): no evasion
  - [ADR 0015](0015-elt-raw-data-stored-as-sent.md): ELT, raw data stored as sent
  - [ADR 0018](0018-show-everything-qualify-dont-decide.md): every row with its flag
  - hard rules 1 (facts that change a number), 6 (fetches), 8 (provenance), 15 (ELT) and 16 (nothing hard-coded)
    in [CLAUDE.md](../../CLAUDE.md#hard-rules)

## Context

CDC's NCHHSTP AtlasPlus (`https://gis.cdc.gov/grasp/nchhstpatlas/tables.html`) publishes HIV, viral hepatitis,
STI and tuberculosis counts, rates and populations by state and county, with race and ethnicity, sex, age group and
HIV transmission category. No current source gives these strata together. ADR 0016 named the `atlasplus` flavour of
`dashboard_export` and left it for later.

How the page gets its data, read on 12 Dec 2026 from CDC's own page script (`Scripts/2.bundle.js`):

- **The codebook.** `GET https://gis.cdc.gov/api/AtlasPlus/getInitData/0` answers JSON, about 2.6 MB, in under a
  second. Its `varvals` give every value of every dimension as `id`, `name` and `vtid` (the variable type: 1
  indicator, 2 year, 3 geography, 4 suppression, 5 race, 6 sex, 7 age group, 8 transmission category, 50 location
  level). It also lists the valid combinations for each disease.
- **The data.** `POST https://gis.cdc.gov/api/AtlasPlus/qtOutputData` with the JSON body
  `{"VariableIDs":"206,545,5023,551,601,651,801"}`. The value is one text string of integer ids joined by commas:
  indicator, year, geography, race, sex, age, transmission category. A GET serves no data. The answer is
  `{"sourcedata":[[indicator, year, geo, suppression, race, sex, age, transcat, rate, cases, population, ...]]}`,
  16 values per row (the last five are nullable interval fields), all dimensions as integer codes that only the
  codebook decodes.
- **The technical notes.** `GET https://gis.cdc.gov/api/AtlasPlus/getFootnotes`.
- **Access.** No sign-in, cookie, CAPTCHA, `Origin`, `Referer` or `X-Requested-With`. This program's honest user
  agent works. `gis.cdc.gov/robots.txt` answers 404. The data are public-domain US federal data.
- **Latency.** Every `qtOutputData` answer took 80 to 90 seconds, whether it held 1 row or 325. CDC's CDN (Akamai)
  answers 504 at 120 seconds. So one body with many ids costs about the same as one with few.
- **The export.** The page's Excel and CSV export (`tableExport.aspx`) only posts back what the browser already
  holds. It is not a data service, so it is not a route.

Three things in the code stop this today:

1. **The capability.** ADR 0021 gives `takes_request` to `https_file` only, and `source_config.HttpsFileConfig`
   refuses a request with `format: json` ("a json document is read with GET ... a declared POST request applies to
   csv and xlsx files only"). AtlasPlus answers JSON to a POST.
2. **The body.** ADR 0021 parameters fill a whole JSON list (`BodyParam`, an `at` key declared `[]`). They never
   write text inside a string. AtlasPlus needs a text string of ids. Any one text value is capped at 512 characters
   (`source_config.MAX_TEXT`), and a state-level id string is longer (section 3).
3. **The clock.** `fetch.READ_TIMEOUT_S` is 30 seconds. `fetch.fetch` sets it on the socket before
   `getresponse()` and before every read, as `min(READ_TIMEOUT_S, deadline.remaining())`. AtlasPlus sends nothing
   for 80 to 90 seconds, so every answer is cut at 30. The whole attempt is already allowed
   `crawl.FETCH_TIMEOUT_S` (180 seconds, through `deadline.cap(FETCH_TIMEOUT_S)`), so the per-read limit is the
   only one in the way.

The maintainer's direction, relayed by the lead session on 12 Dec 2026: support AtlasPlus at state level as a
declared request, keep ADR 0021's narrowness, and put the read timeout in the catalog rather than add a new limit to
the code. This record reads that as hard rule 16 (nothing hard-coded) applied to timeouts, and calls it that
below.

## Decision

### 1. The `request` capability on `dashboard_export`, flavour `atlasplus`

- `dashboard_export` registers with `takes_request=True`. Its config model accepts a `request` only inside its
  `atlasplus` block, so a `tableau` source can't declare one: that schema rule is the guard.
- **The nested request is the config's `request`.** Every ADR 0021 guard reads the request as
  `getattr(config, "request", None)` on the type's config (registry.py's browser, `api_url`, link and live-tier
  checks; crawl.py's `_is_endpoint`, plain-GET refusal and `_declared`). The `dashboard_export` config model
  therefore exposes the `atlasplus` block's request as its own read-only `request` attribute (`None` for
  `tableau`), so each of those guards sees it unchanged. The fetcher PR tests each guard on an atlasplus source.
- Every rule of ADR 0021 section 1 holds: the publisher serves the data only to a POST (the evidence above, in the
  catalog entry's review notes), the endpoint is a read, the source is refreshed and never read live, and it is not
  read by the browser fetcher.
- The `https_file` refusal of a request with `format: json` stays as it is. It is about `https_file`'s JSON reader,
  which reads GET documents (`json_records`, `query_years`). AtlasPlus has its own reader in the `dashboard_export`
  type (the `sourcedata` rows), so the two don't meet. Lifting that refusal is not needed and not proposed.
- The request goes to `source.api_url`, which is `https://gis.cdc.gov/api/AtlasPlus/qtOutputData`. A plain GET to
  that URL is refused before any request, as ADR 0021 section 3 already does for every source with a request.

The block, for one disease area, looks like this. The ids here are examples; the real ones come from the codebook
and are checked in the source PR's catalog review:

```yaml
type: dashboard_export
dashboard_export:
  flavour: atlasplus
  atlasplus:
    codebook_url: https://gis.cdc.gov/api/AtlasPlus/getInitData/0   # GET, the decode source (section 5)
    notes_url: https://gis.cdc.gov/api/AtlasPlus/getFootnotes        # GET, the technical notes
    request:
      method: POST
      encoding: json
      bodies:                       # 1 to 32 (section 3); each is one fetch, read in this order
        - VariableIDs:
            id_text:                # one text value: these ids, joined with ","
              - &indicators [202, 203, 204]
              - {first: 545, last: 548}            # four year ids
              - &states [5001, 5002, 5004, ...]    # the 56 state-level geography ids
              - &race [551, 552, 553, ...]
              - &sex [601, 602, 603]
              - &age [651, 652, ...]
              - &transcat [801, 802, ...]
        - VariableIDs:
            id_text: [*indicators, {first: 549, last: 552}, *states, *race, *sex, *age, *transcat]
source:
  api_url: https://gis.cdc.gov/api/AtlasPlus/qtOutputData
  read_timeout_s: 130               # section 4
```

`&name` and `*name` are plain YAML anchors and aliases, resolved by the safe loader (`registry._YAML_LOADER`)
before the schema sees the block. They are not placeholders and add no syntax of ours: the model sees the same
lists it would see written out, and `adapters.method_digest` hashes the same value either way.

### 2. An id-list text value

A body value may be `{id_text: [segment, ...]}`. The model turns it into one text value when the catalog loads.

- **A segment** is a list of integers, or a range `{first, last}` with `first` no greater than `last`. Nothing
  else: no text, no nested segment, no expression.
- **Integers only,** each from 0 to 100,000, the bound ADR 0021 already sets for a parameter value. The ids seen in
  the codebook have at most four digits.
- **Joined in declared order** with `,` and nothing else: no spaces, no sorting, no prefix or suffix. CDC's page
  sends the dimensions in a fixed order, so the order is part of the request. The result must match
  `^[0-9]+(,[0-9]+)*$`, checked after expansion.
- **No duplicates.** An id that appears twice in one value is refused, so a mistyped range is caught at load.
- **Fixed at catalog load.** As in ADR 0021, nothing comes from a question, a tool argument, an environment
  variable, the clock or a response. A new year is a reviewed catalog change.
- **Per body.** Unlike an ADR 0021 parameter, which fills the same list in every body, an `id_text` value belongs to
  its own body. That is what lets each body ask for a different year batch. A body may hold `id_text` values only
  at its top level, and at most one per key.
- **Only on `atlasplus`.** `https_file` requests keep ADR 0021's rules unchanged. Giving `id_text` to another type
  changes this record.

ADR 0021 section 2 says parameters fill "whole JSON values, never text inside a string". `id_text` keeps the spirit
of that rule: it never writes into a string someone else declared. It builds a whole text value from integers, with
one fixed separator, and nothing in the result can be anything but digits and commas.

### 3. Bodies and the text cap for state level

**One source per AtlasPlus disease area** (HIV, viral hepatitis, STI, tuberculosis), each with its own contract.
Each body of a source asks for that area's indicators, a batch of years, all 56 state-level geographies, and every
race, sex, age group and transmission category the codebook lists as valid for it.

**The length of one state-level id string,** counting each id with its comma (a four-digit id is 5 characters, a
three-digit id 4):

| Dimension | Ids | Characters |
|---|---|---|
| Geography (50 states, DC, territories) | 56 × 5 characters (4 digits and a comma) | 280 |
| Years (all of them in one body) | about 24 × 4 characters (3 digits and a comma) | 96 |
| Age group | about 20 × 4 to 5 characters | up to 100 |
| Race and ethnicity | 9 to 11 × 4 to 5 characters | up to 55 |
| Indicators (one disease area) | up to about 10 | up to 50 |
| Transmission category | up to about 10 | up to 50 |
| Sex | 3 | 15 |
| **Total** | **about 134 ids** | **about 650** |

So 512 characters is too small for one state body. This record sets, for an `id_text` value only:

- **at most 256 ids and 2,048 characters.** That is about twice the ids (256 against about 134) and three times the
  characters (2,048 against about 650) of the largest state body above, so the id cap is the one new years and
  categories reach first. Still small. Every other text value keeps ADR 0021's 512.
- The serialised body stays under ADR 0021's 16 KiB (`fetch.MAX_POST_BODY`) by a wide margin; that cap is
  unchanged.

**Bodies per source: at most 32** for `atlasplus` (ADR 0021's 8 stays for `https_file`). The arithmetic:

- AtlasPlus serves about 24 years. Since every answer costs 80 to 90 seconds whatever its size, the fewest bodies
  is best. The source PR starts with batches of 4 years: 6 bodies per source.
- The size of answer that stays under CDC's 120 seconds has been seen only up to 325 rows. A full state body can
  return far more. If a batch of 4 years turns out too slow, the fallback is one year per body: 24 bodies.
- 32 covers one year per body with room for 8 more annual releases.
- Cost, typical case: 32 × (about 90 seconds + the 10-second government-host pace) ≈ 53 minutes per source, at
  refresh only; with 6 bodies, about 10 minutes. The true worst case is longer: each body's own timeouts are
  retried up to `crawl.RETRIES` (4) times, each wait up to 130 seconds, with back-off of 10·2^k seconds on a paced
  host, plus the two codebook GETs, so a refresh in which every attempt times out could run for several hours. A
  504 stops the refresh at once (section 6), which bounds the usual failure.

**County level stays out.** About 3,200 county ids at 5 characters each is about 16,000 characters for the
geography alone. That is over 256 ids, over 2,048 characters, and close to the 16 KiB body cap by itself. Split
into bodies that fit (about 198 counties each, to leave room for the other ids, about 58 with a 4-year batch), it
is about 17 bodies for each year batch: with 6 year batches and 4 disease areas, about 410 requests of 90 seconds,
or about 11 hours of CDC's slow endpoint per refresh, for answers whose size nobody has measured. Suppression is
also densest in counties, where counts are small. A county source would need its own record, or a bulk file from
CDC, which is the better ask.

**Where these limits live.** As in ADR 0021, 256 ids, 2,048 characters and 32 bodies are bounds of
`source_config.py`'s schema for the `atlasplus` block. They limit what a catalog entry may ask the core to send.
They are new numbers in code. That is in tension with hard rule 16 (nothing hard-coded), and the last paragraph
of section 4 explains why this record still keeps request ceilings in the schema.

### 4. A read timeout per source, in the catalog

**The field.** `source.read_timeout_s`, beside `source.min_interval_s`. It is the longest the core waits for the
next bytes of an answer, in seconds, for this source only.

**How it fits the clocks that already exist:**

- `fetch.fetch` gains a `read_timeout` argument, default `READ_TIMEOUT_S`. Both places that call `settimeout` use
  `min(read_timeout, deadline.remaining())`. Every source without the field behaves exactly as today.
- The getter bound to the source (`crawl.fetcher`'s `one`) passes the source's value for each declared POST and
  for its `codebook_url` and `notes_url` GETs.
- `crawl.FETCH_TIMEOUT_S` (180 seconds) still bounds each whole attempt, connect and all reads together, through
  `deadline.cap`. The read timeout can't stretch an attempt past it, and a server that trickles bytes can't hold a
  connection longer than it. So the wait actually applied to a read is the smaller of `read_timeout_s` and the time
  left in the attempt (connect and TLS come out of the same 180 seconds).
- The hosted call deadline (`deadline.call_deadline`, `hosted.py`'s `tool_timeout_s`) still caps every read inside
  a hosted call. It never applies here in practice: an AtlasPlus source is refreshed, never read live, and the
  hosted server serves its hub release.
- `crawl.RETRIES` and the existing retry rules are unchanged (section 6 on what that means for a slow POST).

**The value for AtlasPlus: 130 seconds.** It is longer than CDC's 120-second CDN limit on purpose. If our timeout
came first, a slow answer and a dead one would look the same. With 130, CDC's own 504 arrives first, and it says
what happened. The value and its evidence sit in the catalog entry, reviewed like any other.

**The bound.** The schema accepts a value from `fetch.READ_TIMEOUT_S` (30) up to, but not including,
`crawl.FETCH_TIMEOUT_S` (180), so a value can never promise a wait the attempt's own budget would cut short. It can
only lengthen the wait, as `min_interval_s` can only slow a crawl. It is accepted only on a source with a declared
request. A live source can't declare one (`registry.CatalogEntry` already refuses a request when `entry.tier` is
`live`), so the field never reaches a live read; a `browser: true` source is refused too, at catalog load.

**The tension, and the options.** ADR 0021 says ceilings are schema bounds, not config, because a config change
must not widen what the fetcher does. The maintainer does not want hard limits in code. A timeout touches both.

1. **A catalog field bounded by the constants that already exist** (recommended). The field is in the catalog.
   Its bounds are `READ_TIMEOUT_S` and, exclusive, `FETCH_TIMEOUT_S`, which already govern every fetch. This record
   adds no new timeout number to the code. A source that needs more than 180 seconds needs a new record anyway,
   because that would change how long any one attempt may run. 2. **A catalog field with no upper bound.** Simpler to
   state, but a value above 180 would be cut by `FETCH_TIMEOUT_S` without a word. A reviewer would read a timeout
   that does not apply. Not recommended. 3. **Control-plane config** (a file like `control_plane/golive.yaml`). It
   fits hard rule 16's letter, but the value belongs to one source and its evidence, which the catalog review already
   holds. A config change would then widen what the fetcher does outside that review, which ADR 0021 rejects. Not
   recommended. 4. **A new constant for POSTs** (for example 130 seconds in `fetch.py`). A hard limit in code, the
   same for every POST source whatever its publisher. Against hard rule 16 and the maintainer's direction. Not
   recommended. 5. **Raise `READ_TIMEOUT_S` for everyone.** Every stalled publisher would then take longer to fail,
   on every refresh and every live read. Not recommended.

Option 1 still leaves numbers in code: the two existing timeouts, and section 3's request ceilings. The line this
record draws is that a catalog value may choose within limits the code already enforces, while a limit on what the
fetcher may send or how long it may hold a connection is changed only by a record.

### 5. The codebook as the decode source

- **Labels come from the publisher's codebook (hard rule 1).** Every integer in `sourcedata` is decoded only by
  the `varvals` of the `getInitData/0` answer fetched in the same refresh. No label map is written in the catalog,
  the contract, a seed or the code. An id the codebook doesn't list stays on its row as the code, never guessed,
  with a decoded label that says so in plain words ('not in CDC's codebook of <date>: code <n>'). A dbt test of
  warning severity counts such rows, and an answer that reads one cites that test in plain words (ADR 0018, hard
  rule 2): one new code never holds back the rest of the dataset. Only a decode check that never ran holds the
  build.
- **Column positions are a structural fact with a source.** `sourcedata` rows are lists, not objects. The contract
  names each of the 16 positions and cites CDC's page script as the evidence. Confirming the meaning of the five
  interval fields with CDC is an open question in the contract until done.
- **The codebook is fetched by GET,** once before the POSTs and once after. `codebook_url` and `notes_url` must be
  on the source's own hosts and are the type's `own_paths`, so the scope check admits them and nothing else on the
  host. If the two codebook answers differ by sha256, CDC changed the codebook during the refresh: no snapshot is
  built, the source keeps its last one, and the fetch log says in plain words that CDC changed its codebook while
  the refresh ran and that the refresh should be run again.
- **Raw as sent (hard rule 15).** The codebook, the notes and each POST answer are stored hash-addressed, as
  received. The raw records keep `sourcedata`'s values as sent, as text, keyed by position. The suppression code is
  kept on every row (ADR 0018; hard rule 4). The codebook's `varvals` go to the raw layer as their own records in
  the same snapshot, so staging decodes by a join and the build pins both together (ADR 0017).
- **Provenance names every fetch (hard rule 8).** The manifest and `get_provenance` list the codebook GETs and the
  notes GET (URL, `retrieved_at`, sha256) beside each POST (URL, `retrieved_at`, sha256, `method: POST`, body index
  and `request_sha256`, as ADR 0021 section 4). So anyone can tell which codebook decoded which data.
- **The drift check** (`publisher_fields`, `make check-contracts`) reads the codebook and confirms that every id
  the catalog declares still exists, with the variable type the catalog expects, and that `sourcedata` rows still
  hold 16 values. The source PR's review notes list each declared id with the codebook's label on the date it was
  read, so a reviewer can check the ids without running anything.

### 6. Sharp edges

- **Body injection.** The body is one text value. After expansion it can hold only digits and commas (section 2),
  under one key the catalog names. No question, argument, environment variable or response reaches it. Key names
  still pass ADR 0021's credential-name check.
- **Long-held connections.** Each POST holds a connection for 80 to 130 seconds. The per-host lock means one at a
  time on `gis.cdc.gov`, which FluView's ILINet download (ADR 0021) shares, so an AtlasPlus refresh delays an
  ILINet refresh on the same run. That is the polite outcome and is accepted. `FETCH_TIMEOUT_S` bounds every
  attempt, and the source is never read inside a clinician's question.
- **Retries re-send the body.** (Before the amendment below.) A timeout is retried up to `crawl.RETRIES` times with the identical bytes, as ADR
  0021 allows for a read. But a CDN timeout doesn't stop CDC's own server working on the request, so a retry can
  stack a second 90-second query on top of the first. With a read timeout above 120 seconds, CDC's 504 comes first.
- **CDN 504 versus our timeout.** The core does not retry a 504 today (only timeouts, connection failures and 503).
  That is right here: a 504 means this body is too big or CDC is slow, and re-sending it at once would not help. The
  refresh stops, the source keeps its last snapshot, and the message says, in plain words, that CDC's server took
  too long and that the catalog entry may need smaller year batches. The bodies already answered are stored hash-
  addressed as raw fetches but build no snapshot: a snapshot is the whole declared request or nothing. This cost is
  accepted: one late 504 can waste up to about 50 minutes of a one-year-per-body refresh, and the next refresh
  starts over. Reusing stored answers across refreshes is left out on purpose, because the codebook check (section
  5) needs every body decoded by the same codebook; a 504 that recurs is the signal to shrink the batches. A timeout
  of our own (no 504 by 130 seconds) was retried under the usual rules; see the amendment below.

  **Amended 25 Dec 2026 (#852).** Our own read timeout on a declared POST of a `dashboard_export` source is no longer
  re-sent; it ends the refresh like CDC's 504, with the same message. An entry may set `read_timeout_s` below CDC's
  120-second CDN limit, or CDC may answer later than 130 seconds, and every re-send then starts another long query on
  CDC's server (up to four for each body). This is a capability of the adapter type
  (`resends_timed_out_request`), not a number in code. A timeout while connecting, before the request was sent, is retried as before. Other sources
  and plain GETs keep their retries.
- **Codebook version versus data.** The data are integer codes, so a codebook from another day could decode them
  wrongly without any error. Section 5's before-and-after check, the shared snapshot and the build pin close this.
- **Answer size.** An answer is capped by `fetch.py`'s existing byte and decompression limits. A body whose answer
  is too large is refused like any other fetch, and the fix is smaller batches in the catalog.
- **Ids that drift.** CDC could renumber ids. Then a declared id asks for the wrong thing, or for nothing. The
  drift check (section 5) catches it before a refresh, and the warning-level decode test reports any row whose
  code the codebook no longer lists, while every other row is still served.
- **Anchors.** YAML aliases can repeat a list many times. The bounds apply after the loader resolves them, so a
  catalog entry can't use aliases to send more than the schema allows.

### 7. Tests the fetcher PR must add

Beside ADR 0021 section 5's tests, which all keep passing:

- a `request` on `dashboard_export` accepted only with flavour `atlasplus`, and refused inside or beside a
  `tableau` block;
- the config's `request` attribute returning the nested `atlasplus` request (and `None` for `tableau`), and on an
  atlasplus source each ADR 0021 guard firing: the browser refusal, the `api_url` checks, the live-tier refusal,
  the plain-GET refusal at `api_url`, and `_declared` sending the POST;
- `https_file` with `format: json` and a request still refused, and every `https_file` request rule unchanged;
- `id_text` expanding to the declared ids in declared order, joined by `,` only, as one text value, the same with
  YAML aliases as written out;
- `id_text` refused when it holds text, a float, a negative or too-large id, a range with `first` above `last`, a
  duplicate id, more than 256 ids, more than 2,048 characters, a nested segment, or is used on `https_file`;
- 1 to 32 bodies accepted on `atlasplus`, 33 refused, and `https_file` still refused at 9;
- `read_timeout_s` refused below `READ_TIMEOUT_S`, at or above `FETCH_TIMEOUT_S`, on a source with no declared request,
  on a live source and on a `browser: true` source;
- `fetch.fetch` using the given read timeout at both `settimeout` calls, still clamped by the hosted deadline, and
  every source without the field using `READ_TIMEOUT_S` exactly as today;
- a slow fake server: an answer after 90 seconds read under a 130-second timeout, and cut under the default;
- a 504 to a declared POST not retried, with a plain-words message, no snapshot built and the last one kept;
- a timeout to a declared POST retried with identical bytes, under the existing caps;
- the codebook fetched before and after the POSTs; differing sha256s build no snapshot, with the plain-words
  message and its next step;
- `codebook_url` and `notes_url` refused off the source's hosts, and no other path on the host admitted;
- provenance listing both codebook GETs, the notes GET and each POST with its index and `request_sha256`;
- raw records keeping `sourcedata` values as sent, keyed by position, suppression codes included;
- an id missing from the codebook kept as its code with the plain-words label, counted by the warning-level decode
  test, never decoded by a guess, and the rest of the dataset still built and served;
- the drift check reporting a declared id that the codebook no longer lists, or lists under another type;
- every existing source unchanged: the same `method_digest`, request, manifest and snapshot id.

## Consequences

- AtlasPlus at state level becomes four catalog entries on `dashboard_export` plus their contracts and models. No
  source-specific code: the `atlasplus` reader is generic over any `qtOutputData`-style answer.
- `dashboard_export` gains the `request` capability, and the catalog review gains two checks for it: each declared
  id against the codebook, and the year batches against CDC's 120-second limit.
- A refresh of one AtlasPlus source takes about 10 minutes with 4-year batches, up to about an hour at worst.
- `fetch.fetch` gains one argument with today's value as its default. Every other source is untouched.
- County-level AtlasPlus data stay unavailable. Each AtlasPlus entry's caveats (shown by `list_caveats`
  and `describe_dataset`) say that county figures are not loaded here and that AtlasPlus's own tables page has
  them.

## Alternatives

1. **Ask CDC for a bulk download** (a Socrata copy or a file). The best route, and worth asking. It does not
   replace this record, since no such route exists today.
2. **Read the page's export (`tableExport.aspx`).** It only posts back what a browser already holds, so it is not
   a data service. Not recommended.
3. **The browser fetcher.** It would drive CDC's page to send the same POST, with a slower, larger and more fragile
   path and no body we could review. Not recommended.
4. **ADR 0021 parameters filling a string by template** (for example `"{indicators},{years},..."`). That is the
   placeholder syntax ADR 0021 rules out. `id_text` builds the whole value from integers instead. Not recommended.
5. **One body per id combination** (one request per state, year and stratum). Thousands of 90-second requests.
   Not recommended: batching costs the same per request.
6. **Keep 8 bodies and add sources** (splitting each disease area across several catalog entries). It
   works for 4-year batches, but not for the one-year fallback without dozens of near-identical catalog entries.
   32 bodies per source is simpler to review. Not recommended.

## Open questions

1. Should `read_timeout_s` be allowed on any refreshed source, not only one with a declared request? This record
   says not yet: no other source needs it.
2. Should a range in `id_text` be allowed to end at "the newest year the codebook lists"? This record says no, as
   ADR 0021 says no to the clock: a response is runtime input, and a yearly catalog change is cheap.
3. Should the source PR ask CDC to confirm the five interval fields and the column order, before or after the
   contracts merge? The contract carries it as an open question either way.
