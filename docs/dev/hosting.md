# Hosting: the read-only connector on a Hugging Face Space

The hosted server is the connector clinicians add in Claude (claude.ai, Claude Projects, the desktop app) by URL,
with no sign-in. It is the same MCP server as `health-data-registry serve` (same tools, same plain-words
refusals), served over Streamable HTTP by `health-data-registry serve --http`, with the hosting rules below in
[`hosted.py`](../../src/health_data_registry/hosted.py) and [`deadline.py`](../../src/health_data_registry/deadline.py).

## How it runs

```text
Claude (Anthropic's servers) --HTTPS 443--> <owner>-<space>.hf.space (Hugging Face proxy)
    --> container: uvicorn on 0.0.0.0:7860 --> /mcp (Streamable HTTP, stateless), /healthz, /
        --> hub releases (hf://datasets/jtouley/health-data-registry@release-<date>), cached on disk
        --> restricted sources (WHO GHO): privately saved tables, else read live (live.py)
```

- **Transport:** Streamable HTTP at `/mcp`, the MCP Python SDK's (2.3) `stateless_http` mode. No session state
  lives on the server, so a restart or a Space waking from sleep never breaks a client. The 2026-07-28 protocol
  is sessionless in the SDK anyway.
- **Data:** only an immutable release of the open data hub: `HDR_HUB`, default `hf://datasets/jtouley/health-data-registry`,
  resolved once to a `release-<date>` tag (**Which release**, below, says which; or pinned with `@release-<date>`, or with a full commit id),
  checked against the release manifest's sha256 and contract versions
  ([hub.py](../../src/health_data_registry/hub.py)). A Hugging Face tag can be moved, so the tag is resolved
  once to the commit it names, every file is downloaded at that commit into a cache folder named by the commit,
  and provenance records both (`release_ref`, `release_commit`); a tag that doesn't resolve is refused. The
  release's `build.json` is downloaded once and checked (its sha256, layout, and that its build id is the hash of
  its pinned part) before provenance names its build. Never a
  local lake. Restricted sources are read live by their rules, or from their private store with
  `HDR_PRIVATE_HF_TOKEN`, a Space secret read only from the environment.
- **Which release.** The newest tag, unless it was built from contracts newer than the server's (a data merge
  published before the new version is deployed). Then the server takes the newest earlier release in which it can
  read every source the newest one holds, and logs both tags and the source ids. Every source's data can then be
  older than the newest release until the new version is deployed. A source the newest release no longer holds
  isn't read from the earlier one.
  - If no earlier release fits, it reads the newest and refuses only the sources whose contracts differ. That
    includes a server newer than the data: publish a new release.
  - A damaged earlier release is skipped. If the newest one's manifest is damaged, it is chosen unchecked, with a
    warning in the log.
  - It chooses once. If the hub's tags can't be listed, it reads the newest release already chosen in its cache,
    if there is one, and keeps it until restart; otherwise the next question tries again
    ([hub.py](../../src/health_data_registry/hub.py), `_readable_release`).
- **Every source is served** ([ADR 0027](../adr/0027-every-source-served-off-switch-per-source.md)). To switch
  some off, set `HDR_SOURCES_OFF` to their ids, separated by commas (for example
  `HDR_SOURCES_OFF=mdhhs_measles_county`), and restart. The start-up log names what is off. An
  id that names no source stops the start, and the message says which.
- **Browser:** the image holds headless Chromium (about 290 MB) for the sources whose catalog entry says
  `browser: true`, the Detroit and Michigan dashboards. It starts only for a question that reads one.
  It gets none of the server's secrets in its environment. Chromium's own sandbox is off (Playwright's default): it
  needs kernel rights a Space's container doesn't promise, so the container is the boundary. Detroit's yearly
  dashboard, the slowest, took 63 seconds to read on 22 Dec 2026, inside the 200-second limit of a call; other
  questions wait while it is read.
- **Every tool is read-only** (`readOnlyHint`), as on stdio.
- **Warm start:** at start-up a background thread resolves the release, reads its manifest and opens the
  engine, so the first question doesn't wait for that. `/healthz` answers at once with
  `{"status": "ok", "poisoned": false, "poisoned_since": null, "poisoned_for_s": null, "poisoned_reasons": [],
  "restarts_after_s": 900, "warm": true|false, "release": "release-<date>", "query_isolation": {...}}`;
  while the engine is poisoned (see Query isolation) it answers HTTP 503 with `"status": "poisoned"`, the cause
  and since when, so the image's `HEALTHCHECK` reports the Space unhealthy.
- **Cache:** `HDR_CACHE_DIR`; else `/data/health-data-registry` when storage is attached at `/data` and
  writable; else `/tmp/health-data-registry` (lost on restart). Bounded by `HDR_CACHE_MAX_GB` (default 5),
  least recently used files evicted first.

## Limits

There is no rate limit and no answer is ever cut (the maintainer's decisions of 12 Dec 2026: "I'd
prefer the tool, through our validation always give an answer versus all these hard limits", and "Why are we adding
limits and thresholds unless they're in data quality checks?"). What stays is a deadline, so an answer always comes
back rather than hanging, and the bounds that keep one question from crashing the server or reaching past the
catalog. `HDR_QUERY_REPLY_MB` is one such bound, and the only one that declines an answer for its size, so it
narrows the 12 Dec 2026 "never refused" decision. The maintainer approved it, at 256 MB, on 25 Dec 2026.

| Limit | Setting (default) | Why |
|---|---|---|
| One tool call | `HDR_TOOL_TIMEOUT_S` (200 s), plus a 10 s grace | claude.ai waits 240 s per tool call |
| One page of an answer | `HDR_PAGE_CHARS` (120,000) | keeps a page, both copies counted, under what claude.ai takes per result |
| A large answer, sent whole | `HDR_MAX_RESULT_CHARS` (140,000) | claude.ai takes about 150,000 characters per result; a larger answer is served whole and counted as `very_large` |
| Request body | 1 MiB | a tool call is a few KB |
| Memory of one query | `HDR_QUERY_MEMORY_MB` (4,096 MiB of address space, at least 1,024) | DuckDB's 2 GB `memory_limit` doesn't count every allocation |
| One query's reply | `HDR_QUERY_REPLY_MB` (256 MiB, at least 1) | the server holds several times a reply's size; a larger one is refused, whole, with how to narrow the question |
| Tools that need no engine, at once | `HDR_ENGINE_FREE_CALLS` (2, at least 1) | `choose_output_format` and `get_publication_outlook` run beside the engine; one more is told the server is busy |
| Poisoned before the server restarts itself | `HDR_POISONED_EXIT_S` (900 s) | only a restart clears work that never ends |

Every setting must be a positive number: `0`, a negative number, `inf`, `nan` or text never means "no deadline",
and the server refuses to start with it (unset the variable to use the default). `HDR_PAGE_CHARS` is a whole number
of at least 2,000, and the server also refuses to start when it is above `HDR_MAX_RESULT_CHARS`, since every page
of a long answer would then be larger than claude.ai takes per result. That refuses a setting, never an answer.
The old `HDR_RATE_PER_SESSION`, `HDR_RATE_SESSIONLESS`, `HDR_RATE_GLOBAL`, `HDR_RATE_KEYS` and
`HDR_QUERY_RESULT_MB` are no longer read; the server logs a warning naming any that is still set.

- **Deadline:** one budget per call caps every fetch, retry and hub download inside it. It counts from when the
  request arrives, so waiting for a worker thread or the engine uses it up too. Without it a live WHO
  read could retry 4 times at up to 180 s each (`crawl.RETRIES`, `crawl.FETCH_TIMEOUT_S`), per page. Each
  attempt is shortened to what is left, no retry starts once its back-off would pass the deadline, and the
  clinician gets "This question needed more time than the hosted server allows…" with a next step. If a library
  call ignores the deadline, the guard answers anyway after the grace, and the engine is poisoned until that
  call ends (see Query isolation).
- **Reads in parallel:** when a `get_series` or `get_aligned_with_gbd` question matches two or more sources that must be read afresh (a private store, or a
  publisher live), they are read at the same time first (`Engine.prefetched_live`), with no limit of their own: each
  read runs within the call's deadline, as one read alone would. Private stores and publishers are read together;
  if a store can't answer and its source must be read live instead, that read comes after. One host's sources are read one after another by one
  worker, so its pace holds, and every source read with the browser shares one worker, so the server runs one browser
  at a time. A failure of one read is that source's alone, reported beside the others' rows, and is forgotten when
  the answer ends. The call's own deadline running out still stops the whole answer.
- **A stop lets calls finish:** on a redeploy or restart, the server waits for calls in flight before it exits,
  up to the tool-call limit plus its grace (210 s by default; `uvicorn_config`). Without this, the reply stream
  closed at once and the client got a `200` with an empty body. A platform that kills the process sooner still cuts
  a call off, and the exit after `HDR_POISONED_EXIT_S` doesn't wait. A `GET` of `/mcp` is answered `405` and
  `subscriptions/listen` isn't served: the server never sends anything on either, and an open stream would hold up
  the stop.
- **Query isolation** ([isolation.py](../../src/health_data_registry/isolation.py), issue #64). Every query,
  `query_sql` and compiled metric SQL alike, runs in a child process forked from a preloaded forkserver: 40 to
  80 ms more per query than in-process (measured on the synthetic lake, Linux; 78 ms on a 4-vCPU container). The child gets only the tables
  its query reads. A private or restricted source's table is the one the server already built and checked in its
  own memory: the child is handed its column names, exact types and values, and only creates and inserts it (no
  model or check runs again, and nothing is written to disk); a column holding one value on every row, such as the
  list of page hashes a read's rows carry, is sent and held once. The child clears its environment (no Space secret reaches it), sends its stdout and stderr to
  `/dev/null`, attaches the snapshot files read-only, sets `RLIMIT_AS` and `RLIMIT_DATA` to the same bound
  (`HDR_QUERY_MEMORY_MB`), `RLIMIT_FSIZE` 0 and `RLIMIT_CORE` 0, opens DuckDB with 2 threads, and sends one JSON
  reply (never pickle) over a pipe, with every row and two content-free numbers it read from `/proc/self/status`
  after the query, its `VmSize` and `VmPeak` (logged at debug level; issue #93), so the address space a query
  took on a many-core host is measured, not assumed. The server holds 4 to 12 times a reply's size once it has
  decoded and paged it, so the child sends none over `HDR_QUERY_REPLY_MB`: it answers with a plain refusal that says
  how to narrow the question, and the server reads at most that much (a reply over it is an engine fault). No answer
  is ever cut. `RLIMIT_FSIZE` 0 stops a file growing, not
  being opened, so verified hub files are also made read-only in the cache. Root ignores those modes, and the
  child can't be handed read-only descriptors instead (DuckDB opens each file by its path), so a server running
  as root logs one warning and `/healthz` shows `query_isolation.runs_as_root`; the Space image runs as uid 1000. At the deadline the child is
  SIGKILLed (through a pidfd on Linux), whatever it is doing: one long `lpad` or `repeat` call that
  `con.interrupt()` can't stop is killed too. A wait that runs out is reported as too slow; a SIGKILL or SIGABRT
  the server didn't send as needing more memory than one question may use; any other death (a crash) as the
  engine stopping; a reply that can't be decoded, or a child that can't be started, in plain words too. The
  server itself is untouched.
- **Private stores of rows** (the abstract indexes and the case reports) are built and checked once, written as a
  Parquet file under `lake/private/.built/` (readable by the server's user only; [built_files.py](../../src/health_data_registry/built_files.py))
  and dropped from memory. A child opens that file and reads only the columns its query names, so it is not handed
  every row again. The server builds the stores `find_prior_work` searches when it starts, one at a time, so a first
  question doesn't wait for them unless it arrives during the build. Measured on 2 cores with 80,000 case-report
  rows (copies of a sample): about 14 s to build, and 0.7 s an answer after that (8.5 s before).
  The harvest job builds the same file (`built_files.save_for_server`), runs the store's data checks on it, and keeps
  it in the store's private dataset with a record of the rows, contract text and code it was built from. The server
  uses it only when all three match what it would build itself and every check ran; otherwise it builds as above.
- **Live PDF reads** (`adapters/pdf_table.py`, issue #160). A private source's PDF tables are read from the
  publisher when its private store can't be reached, and one page can hold a content stream that expands hugely.
  Each report of a live read is parsed in the same kind of child: the same memory limit
  (`HDR_QUERY_MEMORY_MB`), 30 s (`pdf_tables.MAX_PARSE_S`) of CPU and a kill after 30 s or at the call's
  deadline, whichever comes first. The read is refused; the server is untouched. Stored loads parse in process.
- **Poisoned engine.** Anything that outlives its call (a child that SIGKILL didn't reap, a tool body stuck in a
  library call, a hub download still running after its call gave up) poisons the engine until it ends: every
  new call gets "The hosted server is still stopping an earlier question…" at once, before it touches the
  engine, and `/healthz` answers 503. So nothing a timed-out worker does can change shared state after the next
  call starts. The onset is logged once with its cause, and `/healthz` shows the cause and since when. It
  clears itself when the stuck work ends. Work that never ends (a thread stuck for good, a child in the kernel)
  only a restart clears: after `HDR_POISONED_EXIT_S` (900 s) still poisoned the server exits (code 70), so a
  platform that restarts exited containers starts a fresh one. Whether a Hugging Face Space does that on its own
  isn't verified yet (issue #93, item 1; only the maintainer can check it, on the live Space). Until it is, an
  operator who sees `poisoned_for_s` growing on `/healthz` restarts the Space from its Settings page.
  - **The check.** On a test copy of the Space (never the live one while clinicians use it), set the Space
    variable `HDR_POISONED_EXIT_S` to a short time, such as `60`, and poison the engine with a query that
    outlives its call. Confirm in the container logs that the old process actually exited with code 70, then
    watch the Space's status and its container logs for the next 10 minutes and note which happens: the status
    goes back to "Running" with a new container's start-up lines in the logs (the Space restarts exited
    containers), or it stays at "Runtime error" until someone presses Restart. Then set `HDR_POISONED_EXIT_S`
    back (unset it for the 900 s default) and write the result here, with the date.
  - **If it restarts on its own,** replace this paragraph with that fact; nothing else changes.
  - **If it doesn't,** the exit leaves the Space down until a person restarts it, which is worse than staying
    up and refusing. Two fixes, in the order to try: first, check whether the Space acts on the image's
    `HEALTHCHECK` at all (an unhealthy container restarted while it is still running): `/healthz` already
    answers 503 while poisoned, so if it does, keep the exit and nothing else changes. If it ignores the
    `HEALTHCHECK` too, make the process restart itself inside the container via a small entrypoint script that
    restarts the server only on exit code 70, returns the server's actual exit status on any other exit (so a
    refused start never looks like exit 0), and forwards `SIGTERM` to the child. Either way, test it on the test
    copy first, and add a check of the new `CMD` to `tests/test_space_image.py`.
- **Platforms.** Linux (the Space) gets all of the above. macOS doesn't enforce `RLIMIT_AS`, and Windows has no
  `resource` module and spawns each child (slower); there the kill and the reply cap still hold, but memory is
  bounded only by DuckDB's `memory_limit` (`query_isolation.memory_limit_enforced` is false on `/healthz`: each
  child checks the limit took effect and says so, and a warm-start query measures it first). The
  local stdio server keeps running queries in-process: one clinician on their own computer, where a runaway query
  costs only their own session, and where the child would mostly add time without the memory limit.
- **One engine user at a time:** `query.Engine` holds one DuckDB connection and isn't thread safe, so calls
  queue; a call that can't start within its budget gets a plain "busy, try again in a minute". A call declined
  before any tool runs (an unknown tool, a bad argument) reads no data and is answered at once.
- **Result size: pages, not refusals.** Measured as the text block plus the SDK's structured copy of it (the SDK
  sends both). Paging is in the tools layer (`paging.py`), so stdio, HTTP and the CLI page alike: an answer over
  `HDR_PAGE_CHARS` comes back as page 1 with real rows, a `Page 1 of N: rows 1–k of T` header, a Next line with
  the exact call for page 2 (same arguments plus `page` and `pin`), the guidance to fetch every page and save
  the rows to a CSV file or artifact, and provenance on every page. Pages are cut from estimated row sizes, then
  every page is measured and re-cut when one is over, so no page of two or more rows goes over `HDR_PAGE_CHARS`;
  a single row too long for any page comes whole, on a page of its own. Paging refuses nothing.
- **Large answers are served whole** (the maintainer's decision on #780). The hosted server never refuses an answer
  for its length: one over `HDR_MAX_RESULT_CHARS` is sent with its notes (licence, provenance, caveats) moved before
  its rows, so a client that cuts a long result keeps them, and its call is counted with its own outcome like any
  other. `HDR_MAX_RESULT_CHARS` is a whole number of at least 2,000. Whether claude.ai cuts, drops or shows such an
  answer is not yet checked end to end (#835).
- **The accepted bound on one answer.** No size cap: how long one reply can be is bounded by what it reads. The
  paged tools (`get_series`, `get_aligned_with_gbd`, `get_provenance`, `list_caveats`, `find_prior_work`,
  `query_sql` and the five analysis tools) send at most `HDR_PAGE_CHARS` per call, with every row on later pages. The other tools
  (`list_sources`, `describe_dataset`, `search_datasets`, `suggest_datasets` and the rest) answer
  from the catalog, so their length grows with what is catalogued, not with what a caller asks. `list_sources` is not
  paged yet: its fetch times and hashes fill in as the server reads sources, so its pages would not fit together. A query's reply from its engine process is read whole, up to `HDR_QUERY_REPLY_MB`; a query that would return
  more is refused before any page. There is no rate limit.
- **Consistent pages across releases.** The pin names each source's snapshot id and, from the hub, its release
  tag, then the whole answer's row count and a hash of its row keys, then an HMAC-SHA256 signature
  (`toy_cases:<snapshot>@release-<date>~<rows>~<hash>~<signature>`). The key is derived from the Space secret
  `HDR_SIGNING_KEY`, else Hugging Face's own `SPACE_SIGNING_SECRET`, else a random per-process key (pins then stop
  working after a restart, and the clinician is told to start again from page 1). A pin the server didn't sign is refused, so a forged pin can't point the
  server at another hub commit; a pin may name only a `release-<date>` tag, never a bare commit. A later page
  whose rows differ from page 1's in number or keys is refused, never mixed; a call that runs out of time is
  refused whole, never answered with the sources it managed to read. The hosted server resolves its release once per process,
  so a restart can move it to a newer release between two pages; a page whose pin names the older tag is then
  read from that tag (a second engine on `…@release-<date>`, at most two kept, in the same bounded cache). If
  the tag is gone, or a restricted source's in-memory read has expired (those are never kept), the page is
  refused in plain words with "start again from page 1". Page boundaries depend only on the rows and the notes,
  so the same pinned data always cuts into the same pages. A `query_sql` query with its own `ORDER BY` gets
  every output column added after its keys (or `COLUMNS(*)` for a star), so ties never reorder between pages.
- **Download links.** A long answer from a public-domain source read from a hub release also carries
  `https://huggingface.co/datasets/<org>/<name>/resolve/<tag>/<source>/data/<source>.parquet` and the `hf://`
  form, with the file's sha256, licence and citation. Links are built only from the hub URL, the release tag and
  the source id: never from a question or an argument, and never for a source with `redistribution: false`.
- **No rate limit and no session id.** Every tool call is run, however many arrive (the maintainer's decision of
  12 Dec 2026). With nothing to key a limit on, the server hands out no `MCP-Session-Id` (the SDK's
  `stateless_http` issues none), and a session id a client sends is ignored. A call that can't get the engine
  before its deadline gets a plain BUSY answer; there is no cap on how many wait.
- **Request bodies** over 1 MiB are refused with HTTP 413 and a plain JSON-RPC error, from `Content-Length`
  when it is sent and otherwise as soon as the bytes read pass the cap; nothing past it is held in memory.
- **The engine is never held past a deadline.** Hub downloads and the release lookup run within what is left of
  the call's budget. A query is stopped by its child's own kill at the deadline. When a call overruns anyway
  (stuck outside a query), the guard interrupts the engine connections, which stops only work in the server's
  own process, takes the engine lock back, answers, and keeps the engine poisoned until the overrunning call ends.
- **Tools that need no engine run beside it.** `choose_output_format` and `get_publication_outlook` read only the
  package's own files (`hosted.ENGINE_FREE_TOOLS`), so they run outside the engine lock, under the same deadline
  and counters, and a slow one never holds up a data question. At most `HDR_ENGINE_FREE_CALLS` (default 2) run at
  once; one more is told the server is busy at once. One that overruns its deadline is answered as out of time
  and keeps its place until it ends, but poisons nothing, since it holds no engine.
- **Host checks.** `serve --http` binds to 127.0.0.1 unless `--host` says otherwise, and the Host and Origin
  headers are checked (the SDK's DNS-rebinding protection) whenever the address isn't the explicitly public
  `0.0.0.0` or `::`. The Space passes `--host 0.0.0.0` behind Hugging Face's proxy.
- **No egress proxy unless it enforces the publisher allowlist.** `HDR_HTTPS_PROXY` sends every fetch through an
  HTTP CONNECT proxy, which looks up the publisher's address itself, so the fetcher's refusal of private or
  loopback addresses becomes advisory (`fetch.py`). `serve --http` therefore refuses to start while
  `HDR_HTTPS_PROXY` is set, with a plain message that names the next step. The opt-in is
  `HDR_PROXY_ENFORCES_ALLOWLIST=<host:port>`, the host and port of the proxy `HDR_HTTPS_PROXY` names (for
  `HDR_HTTPS_PROXY=http://proxy.internal:3128`, set `HDR_PROXY_ENFORCES_ALLOWLIST=proxy.internal:3128`; a proxy
  URL with no port is port 80). Set it only when that proxy itself allows nothing but the catalogued publisher
  hosts on public addresses. The declaration vouches for that one proxy: when it names a different host or port,
  it is void, the server logs a warning that says so and doesn't start, so pointing `HDR_HTTPS_PROXY` at a new
  proxy never inherits the old declaration. A value that isn't `host:port` (the old `1`, `true`, a URL) is read as
  not set, with a warning that names the expected form, so the server doesn't start and a typo never turns the
  check off. With no proxy the opt-in is ignored, and the server logs a warning that it has nothing to vouch for,
  so a stale one can be removed before a proxy is added later. With a matching opt-in, the proxy address must
  look like `http://host:port` with no credentials, or the server doesn't start; it then logs one warning that
  names the proxy's host and port. The opt-in also means `HDR_EXTRA_CA_FILE`, if set, is trusted for every
  publisher, as it is in any proxy mode, so set that file only for a proxy that re-terminates TLS and that you
  control. Local use (`serve` on stdio, `refresh`, `fetch`) is unchanged: it still fetches through the proxy and
  warns. The Space sets no proxy.
- **TLS.** Every fetch by `fetch.py` verifies the publisher's certificate chain and host name, needs TLS 1.2 or
  newer, and applies OpenSSL's strict X.509 checks (`VERIFY_X509_STRICT`, RFC 5280): Python 3.13's default, set
  explicitly too (`fetch._tls_context`; `tests/test_fetch.py` pins each setting). The browser fetcher
  (`browser_fetch.py`) uses Chromium's own certificate checks, and the hub reads use `huggingface_hub`'s, so neither
  goes through these settings. A certificate that fails them ends the fetch as `tls_error` and nothing is fetched.
  That is the right outcome: report it to the publisher. `HDR_EXTRA_CA_FILE` only adds a CA to trust, with the
  strict checks still on, so for a re-terminating proxy you control whose certificate fails them, reissue that
  certificate. Never clear the flag or lower the checks to get a fetch through.

## Privacy

From day one, and tested (`tests/test_hosted.py`):

- No request body, tool argument, query string, prompt, session id or IP address is ever logged. uvicorn's
  access log is off and uvicorn doesn't set up logging of its own (`log_config=None`).
- Every library log record (the MCP SDK, uvicorn, httpx2, huggingface_hub) is cut to its logger name, level and
  exception type, because a library message or exception can quote its input (a validation error does).
  Records below WARNING are dropped.
- Every log line is timed to the hour, in UTC (`2026-12-09T14:00Z`), never to the minute or second. That is
  our own stamp only: the Space's log collector stamps each line with the time it arrives, and a few lines are
  still written at the moment of a call (the `engine poisoned` warnings, and library warnings cut down by the
  privacy filter). None of them names a tool or an argument.
- **Usage counters** (the maintainer's decision of 9 Dec 2026), so we can see where the tools fail real users.
  `Metrics` in `hosted.py` keeps them in memory and writes one summary line to the server's own log at the top of
  every hour, then starts again from zero. The line is `tool calls in the hour from <hour>: {...}`, a JSON object
  whose keys are `tool|outcome|latency` and whose values are counts, for example
  `tool calls in the hour from 2026-12-09T07:00Z: {"get_rate|refused:no_denominator|<1s": 3, "get_series|answered|1-5s": 12}`.
  The counts so far are also written when the server shuts down or restarts itself after being poisoned, so the
  hour before a restart isn't lost; a crash that kills the process outright still loses them. What is counted:
  - **Tool:** a name from the server's own tool list; any other name counts as `other`.
  - **Outcome:** `answered`; `answered:nearest`, an answer with the nearest figures held in place of the ones asked
    for, so a gap in the sources still shows; `refused:<kind>`, the decline's code (`no_denominator`, `unknown_condition`,
    `busy` and the rest of `REFUSAL_KINDS`), or `refused:other` for a code not on
    that list; or `failed:error` (a fault: an exception from a tool, or the query engine not starting, crashing
    or giving an unreadable reply, code `engine_failed`) or `failed:timeout` (out of time, including a query the
    engine stopped at its deadline, code `too_slow`).
  - **Latency:** one of `<1s`, `1-5s`, `5-30s`, `30-120s`, `>120s`.

  A second line, `answer shapes in the hour from <hour>: {...}`, counts what each call's answer looked like (the
  maintainer's decisions of 12 Dec 2026: "If we're hitting 5000 rows, that means our marts need aggregating more
  and deeper cuts", and "if we need to give 5000 rows to give an answer then we need to optimize"). No row limit
  stops an answer: `query_metric` and `query_sql` return every row (a `LIMIT` the clinician wrote is kept as
  written). A read of 5,000 rows or more, or a very large answer, is counted instead, as the signal that a
  source's marts need more aggregation. The keys are `tool|source_id|rows|size`, one count per source a call
  read, for example
  `answer shapes in the hour from 2026-12-12T07:00Z: {"get_series|cdc_nndss_weekly|51-500|10k-50k": 9}`.
  - **Tool:** as above.
  - **source_id:** the catalog id of a source whose rows the call read for its answer, only from the registry's
    own list. A call's arguments can name a source, but only an id the registry resolved is noted, and any other
    id counts as `(other)`. `(none)` means the call read no source's rows for its answer (`list_sources`,
    `search_datasets`, a decline before any read, or only lookups of a column's values that finished). The brackets mean no
    catalog id can be spelled the same. A query across two sources counts once for each.
  - **Rows:** the rows the call read from that source (`query.Read`, noted by `Engine.query_metric`,
    `Engine.select` and `Engine.query_sql`; a lookup of a column's values is noted only when it doesn't finish),
    added up over its reads: one of `0`, `1-50`, `51-500`, `501-4999` or `5000+`. A read is noted before it runs,
    so when any read of a source in the call didn't finish (it timed out, ran out of memory or the engine refused
    it), the bucket is `failed` instead. A source that couldn't be loaded was never read, so it isn't noted.
  - **Size:** the answer's size on the wire (`paging.wire_size`, the text and its structured copy): one of `<1k`,
    `1k-10k`, `10k-50k`, `50k+`, or `very_large` for an answer over `HDR_MAX_RESULT_CHARS`.

  The source_id, rows and size are what the counters keep beyond tool, outcome and latency. A source_id is the
  catalog's id, never the clinician's words, but it can say what was asked about: a source that covers one
  condition or one place (`cdc_lyme_county`, `mdhhs_measles_county`) names that condition or place, and for
  `describe_dataset` or `get_provenance` the source read is the source asked about. In an hour with one or two
  calls, the line shows which source those calls used.

  `health-data-registry caps-report <log file>` (or the log on standard input) reads a saved copy of the Space's
  log. It lists, per tool and source_id, the calls, how many read 5,000 rows or more, how many answers were
  `very_large` and how many had a read that failed, most first. A source near the top needs its marts aggregated
  further.

  Never counted or logged: argument values (conditions, places, years, SQL), question text, the values in an
  answer, session ids a client sends, IP addresses, user agents and tokens; the counters time nothing finer than the hour. Every
  label comes from a fixed list in the code, so no argument can become a label. The number of keys is bounded by
  tools × outcomes × latency buckets on the first line and tools × sources × rows × size buckets on the second,
  and a line holds only the keys that hour saw. The hourly summary is written on a timer, never by a call, so its
  time says nothing about when a question came, and it names the hour it covers. A test calls every tool with
  marked arguments and checks that no mark reaches the counters or the log, and another does the same for the
  answer shapes, with calls that read a source and values from their answers as marks too
  (`tests/test_hosted.py`). The counters stay on the server; a call the MCP SDK rejects before the tool runs (an
  argument of the wrong type) is not counted.
- No analytics or telemetry: nothing is sent off the server. `HF_HUB_DISABLE_TELEMETRY=1` and `DO_NOT_TRACK=1`
  in the image.
- Hugging Face, which runs the proxy in front of the Space, records visit information such as IP addresses (its
  [privacy policy](https://huggingface.co/privacy)); for claude.ai traffic the address is Anthropic's. The plain
  note for clinicians is [space/PRIVACY.md](../../space/PRIVACY.md).

## Run it locally

```bash
uv run health-data-registry serve --http --host 127.0.0.1 --port 7860
curl -s http://127.0.0.1:7860/healthz
```

Point `HDR_HUB` at a release (`hf://datasets/<org>/<name>@release-<date>`) or a local release directory made by
`export-public`. Until the hub has a tagged release, every data tool answers that the hub has no release yet.

## What the maintainer does

Deploys come from `.github/workflows/deploy-space.yml` on a release tag ([automation.md](automation.md)). Once:

1. Create a Space (Docker SDK, CPU Basic). Hugging Face's docs say creating a Docker Space now needs a paid plan
   (PRO for a personal account), though CPU Basic hardware has no hourly cost.
2. Upload `space/` as the Space repo's root, and nothing else (`Dockerfile`, `README.md`, `PRIVACY.md`; the
   README's front matter sets `sdk: docker` and `app_port: 7860`). The Dockerfile builds only from a release:
   `HDR_TAG` is a `vX.Y.Z` tag that `release.yml` built from a commit on main, and `HDR_COMMIT` is the commit that
   tag names, checked at build time, so a deploy is reproducible and a moved tag fails the build. Both are empty
   in git and a build without them stops. `deploy-space.yml` fills in both from the release it deploys and
   uploads `space/`. To deploy newer code, cut a release; never point them at a branch.
3. Optional: attach a Storage Bucket as a volume at `/data`, so the cache survives restarts.
4. Settings, Variables and secrets. Nothing to set for signing: a Space has
   [`SPACE_SIGNING_SECRET`](https://huggingface.co/docs/hub/spaces-overview), unique to it and the same across
   restarts, rebuilds and replicas, so pins survive them. To use your own key instead, or rotate it, set the secret
   `HDR_SIGNING_KEY` (32 or more random characters, for example
   `python -c "import secrets; print(secrets.token_hex(32))"`). With neither, `serve --http` on any address but
   loopback logs a warning at start. Set by hand:
   `HDR_HUB` only to pin a release; the variable `HDR_PRIVATE_HF_OWNER` and the secret `HDR_PRIVATE_HF_TOKEN`
   (read-only) for the private stores and the
   [private settings](automation.md#private-settings); `HDR_SOURCES_OFF` to switch sources off. Never put a token or
   key in a file.

   When the server serves a private store, the warm start logs one line after it is done:
   `private stores at start-up: {"<source id>": "<state>", ...}`. It is info when every store is `visible`, and a
   warning otherwise. The server serves either way. What a question gets, and the fix, for each state:

   | State | What a question gets | Fix |
   |---|---|---|
   | `visible` | The store | Nothing |
   | `token_refused` | A refusal; nothing is read | Renew `HDR_PRIVATE_HF_TOKEN`, or give it read access |
   | `not_private` | A refusal; nothing is read | Make the dataset private on the hub |
   | `not_visible` | A live read from the publisher: for a dashboard's dated store any question (unless the catalog marks it blocked), for a store of pages one that names places; a refusal otherwise | Create the dataset, or give the token access to it; check `HDR_PRIVATE_HF_OWNER` for a typo |
   | `disabled` | As `not_visible` | Re-enable the dataset on the hub |
   | `not_configured` | As `not_visible` | Set both `HDR_PRIVATE_HF_OWNER` (a valid owner name) and `HDR_PRIVATE_HF_TOKEN` |
   | `not_reached` | As `not_visible`, or the store once the hub answers | The hub didn't answer in time; restart the Space to check again. Every store `not_reached` means the hub, not the stores |

   If the check itself fails, the line says it did not run and the states are unknown; restart to check again.
5. Add `https://jtouley-health-data-registry-mcp.hf.space/mcp` as a custom connector in Claude and run one real
   call. `HDR_PUBLIC_URL` in `pyproject.toml` already names it, so the plugin points at it; if the Space moves,
   change it there and run `make docs`.

Ongoing: publish a new hub release with `export-public`; restart the Space (or pin `HDR_HUB`) to move to it, since a
running server keeps the release it resolved at start. If the new release was built from contracts the server
can't read, a restart reads an earlier one if one fits (**Which release**, above), and otherwise refuses those sources:
deploy the new version first. Read the hourly counters in the Space's logs (Logs, then
Container; search for `tool calls in the hour from`) for refusals, failures and timeouts; save the log
and run `health-data-registry caps-report` on it to see which sources gave 5,000 rows or more or very large
answers, or had reads that failed. A free Space
sleeps after 48 hours without traffic and wakes on the next request; the first request after waking waits for the
container to start.

## Facts checked, with sources (24 Nov 2026)

- Claude connectors: Streamable HTTP; no authentication is supported by default; about 150,000 characters per
  tool result and 240 s per tool call on claude.ai and Desktop ([building](https://claude.com/docs/connectors/building.md),
  [authentication](https://claude.com/docs/connectors/building/authentication.md)). Claude reaches the server over
  the public internet from Anthropic's outbound range, IPv4 only, and every resolved address must be globally
  routable ([troubleshooting](https://claude.com/docs/connectors/building/troubleshooting.md),
  [IP addresses](https://platform.claude.com/docs/en/api/ip-addresses)).
- MCP sessions: a server MAY assign `MCP-Session-Id` on initialize, clients MUST send it back, and a server MAY
  answer DELETE with 405 ([transports, 2025-11-25](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)).
- MCP Python SDK 2.3.0, read from the installed source: `stateless_http` gives each request a fresh transport and
  issues no session id; sync tools run on worker threads (`anyio.to_thread`); results carry text plus
  `structuredContent`.
- Hugging Face: Docker Spaces listen on 7860 unless `app_port` says otherwise; the container runs as uid 1000;
  secrets reach the container as environment variables; disk is lost on restart unless a Storage Bucket is
  attached as a volume; CPU Basic is 2 vCPU, 16 GB RAM, 50 GB ephemeral disk, and sleeps after 48 h idle
  ([Docker Spaces](https://huggingface.co/docs/hub/spaces-sdks-docker),
  [storage](https://huggingface.co/docs/hub/spaces-storage),
  [hardware and sleep](https://huggingface.co/docs/hub/spaces-gpus),
  [overview](https://huggingface.co/docs/hub/spaces-overview),
  [config reference](https://huggingface.co/docs/hub/spaces-config-reference)).

## Open items

- Not documented by Hugging Face: whether its proxy logs request paths or bodies, and its proxy's idle timeout
  for a long tool call.
- Not documented by Anthropic: whether the ~150,000-character limit counts the text block, the structured copy
  or both; the cap and the page budget assume both.
- `license` in the Space front matter is the Hub's general card field; the Spaces config reference doesn't list it.
- The private-tier reader (`private.py`) is on another branch; when it lands, the hosted server must read its
  hub copies under the cache, never a local lake.
