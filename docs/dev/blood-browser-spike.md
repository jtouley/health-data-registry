# Spike: Blood Browser vs. our current scraping stack

Evaluated on 27 Dec 2026 against `main` at `84ad1ee`. No production code, workflow, or dependency was changed.
The spike ran inside isolated Docker containers with no secrets mounted and no write access to the repository.

- **Candidate:** [`context-dot-dev/blood-browser`](https://github.com/context-dot-dev/blood-browser) `v0.1.10`
  (MIT, image `ghcr.io/context-dot-dev/blood-browser@sha256:c350ee7dcf4ab943f9ea030df991d8e16610b0da112b3cbf8e86e525afde5f37`,
  first released 25 Dec 2026; 26.9 MB binary, 199 MB container image).
- **Current baselines:**
  - Plain HTTPS: `src/health_data_registry/fetch.py`, with `src/health_data_registry/adapters/html.py` for HTML pages
    (`fetch.py` is used by `socrata`, `odata`, `https_csv`, `https_file`, `html_table`, `pdf_table`,
    `dashboard_export` AtlasPlus, `doi`, `eutils`, `openalex`).
  - Browser fetcher: `src/health_data_registry/browser_fetch.py` on `playwright==1.66.0` / Chromium revision 1259 in
    `mcr.microsoft.com/playwright/python:v1.66.0-noble@sha256:3bf4f79ee1a783259b966e0b6f5ec2275c50090afdcb08b12bb4cc03d53396d0`
    (3.62 GB container image, used by 43 `browser: true` catalog sources and 11 jobs across 8 workflows).

## Verdict

**Do not adopt Blood Browser for production scraping today.** Keep `fetch.py` + `adapters/html.py` for static and
API sources, and keep pinned Playwright Chromium (`browser_fetch.py`) for browser-backed sources.

| Scraping workload in this repo | Sources / jobs | Blood Browser verdict | Primary reason |
|---|---|---|---|
| Static HTML, APIs, CSV/XLSX/PDF over plain HTTPS (`fetch.py`, `adapters/html.py`) | 140 catalog sources | **Worse** | `fetch.py` is 2.7× faster than Blood Browser's own CLI and about 60× faster than Blood Browser through `browser_fetch.py` (offline page), uses 0 MB browser RAM, enforces strict DNS pinning and clinical HTML rules (`10<sup>5</sup>` → `10^5`, body-span refusal). |
| Akamai-protected government sites (`www.michigan.gov`: PDFs, XLSX, sitemaps, dashboard scan, site crawl, document watch) | 7 catalog sources + `sitemaps.yml`, `dashboard-scan.yml`, `document-watch.yml`, `fill-private.yml` | **Broken (showstopper)** | On the one page tried, Akamai returned `403` (`blocked`) to Blood Browser with our honest User-Agent from the exact same container/IP where Chromium got `200 OK` (783 KB, 97 file links). Valid file downloads also time out (`Page.download*` missing). |
| Tableau Server dashboards (`mdhhstableau-public.michigan.gov`, `codtableau.detroitmi.gov`) | 36 catalog sources (`fill-dashboards.yml`, `keep-live.yml`, `drift-check.yml`) | **Reads the data, but unsafe under our guard** | Captures `/bootstrapSession/` with exact `layout_hash` and row parity, but failed **10/14** redirect-guard tests (sending disallowed requests over the wire), omitted county map dots on the MDHHS Measles picture, and has no security audit. Speed is unsettled: one load each, and two runs disagree. |
| Container footprint / cold pull time | 11 browser jobs across 8 workflows | **Much better (199 MB vs. 3.62 GB)** | Blood Browser's clearest advantage (~8 s vs. ~80 s cold pull). Trimming our Playwright image to Chromium only (dropping unused Firefox and WebKit) would save about 0.6 GB of the 3.6 GB. |

## Container test setup

To follow Blood Browser's own security warning ("don't run it on a machine with secrets you can't afford to lose"),
every test ran inside ephemeral Docker containers (`--rm --shm-size=1g`) built from the pinned Playwright image plus
`/usr/local/bin/blood-browser` (`v0.1.10`), Python `3.13.14`, Tesseract `5.3.4`, and the locked `health-data-registry`
package with `[browser]`:

- **Suite A (guards & CDP compatibility)** and **Suite B (benchmarks & fidelity)** ran offline (`--network=none`)
  against a local TLS 1.2+ server on `127.0.0.1:443`. Certificate verification remained enabled throughout.
  *Note:* `scripts/check_browser_guard.py` trusts a single self-signed leaf certificate via NSS (`certutil -t C,,`),
  which Chromium accepts but Blood Browser rejects with `net::ERR_CERT_AUTHORITY_INVALID`. Using a proper test CA
  (`basicConstraints=critical,CA:TRUE`, `keyCertSign`) signing a leaf server certificate trusted in both NSS and
  `/usr/local/share/ca-certificates/` allowed both engines to verify TLS cleanly.
- **Suite C (live catalogued targets)** ran in a secret-free container under [ADR 0013](../adr/0013-browser-fetcher-on-government-hosts.md):
  honest `fetch.USER_AGENT` (`health-data-registry/0.1.8 (+https://github.com/jtouley/health-data-registry)`),
  catalogued public URLs only, at least 12 seconds between same-host requests, and no evasion. One departure from
  that record: the `www.michigan.gov` page was asked for by three clients in turn, so it was asked again after a
  refusal. ADR 0013 rules that out for our jobs, and a later spike should stop at the first refusal. This report
  doesn't record whether each host's `robots.txt` was read first, which `browser_fetch` called directly doesn't do.

## Image and binary footprint

| Artifact | Size | Cold pull time (this VM) | Notes |
|---|---:|---:|---|
| `blood-browser` binary (`v0.1.10`, linux-x64) | 26.9 MB | — | 13.6 MB gzipped release asset; single static-like executable |
| `ghcr.io/context-dot-dev/blood-browser:latest` | 199 MB | ~8 s | Ubuntu 24.04 + fonts + `blood-browser` |
| `mcr.microsoft.com/playwright/python:v1.66.0-noble` | 3.62 GB | ~80 s | Includes unused Firefox (322 MB), WebKit (292 MB), ffmpeg (5.1 MB), plus Chromium (424 MB) and `chromium_headless_shell` (291 MB) |

## Suite A: `browser_fetch.py` security guards and CDP compatibility

Ran all 14 redirect/SSRF cases from `scripts/check_browser_guard.py` plus 12 extended `browser_fetch.py` invariant
tests against three modes:

1. `chromium` — Playwright `chromium.launch()` (current production path).
2. `blood_launch` — Playwright `chromium.launch(executable_path="/usr/local/bin/blood-browser")`.
3. `blood_cdp` — Playwright `chromium.connect_over_cdp("http://127.0.0.1:9222")` against `blood-browser serve --cdp`.

| Suite | `chromium` | `blood_launch` | `blood_cdp` |
|---|---:|---:|---:|
| `check_browser_guard.py` (14 cases) | **14 / 14** | **4 / 14** | **4 / 14** |
| Extended `browser_fetch.py` invariants (12 cases) | **12 / 12** | **10 / 12** | **10 / 12** |

### Confirmed failures and root causes

1. **Multi-session CDP `Fetch.enable` collision leaks 10 of 14 redirect guards (and breaks 307 HTTPS upgrades).**
   - Failed guard cases (both `blood_launch` and `blood_cdp`): `script redirected`, `module redirected`,
     `crossorigin script redirected`, `fetch redirected`, `no-cors fetch redirected`, `worker's fetch redirected`,
     `second data answer redirected`, `frame redirected`, `page redirected` (all sent requests to `bad.test/stray`
     over the wire), and `redirect to a closed path` (sent a request to `a.test/closed`, violating `robots.txt`).
   - Passing guard cases (4/14): `plain`, `first request off the hosts`, `frame of another allowed host`, and `popup
     by a scripted click` (`plain` has nothing to refuse; the other three are refused at the first request, with no
     redirect involved).
   - **Root cause verified directly:** `browser_fetch.py` registers both `context.route("**/*", route)` (Playwright's
     internal CDP session enables `Fetch`) and `_Redirects.watch()` on a second CDP session
     (`context.new_cdp_session(page)` calling `Fetch.enable`). On Chromium, each CDP session owns its own pause state.
     On Blood Browser `v0.1.10`, both sessions share one `InterceptionId`: Playwright's internal session immediately
     continues redirect hops (as Playwright's `route()` ignores redirects), releasing the request onto the network and
     invalidating the ID. When `_Redirects` calls `Fetch.failRequest`, Blood Browser answers
     `Protocol error (Fetch.failRequest): Invalid InterceptionId.` (which `browser_fetch.py:660` suppresses). Running
     the same test without `context.route()` confirmed that a single CDP `Fetch` session *does* block `bad.test/stray`
     before it hits the wire; the leak happens specifically when `context.route()` and a second `Fetch` session coexist.
   - `browser_fetch` still raised `redirect_refused` or `robots_disallowed` afterward, so a casual test that only
     checked the exception code would miss that **the disallowed host and `robots.txt`-closed path were actually
     requested on the network**.
   - The same interaction broke `ext/http_upgrade_307` (`keep_page_on_stray=True` upgrading a redirect to
     `http://a.test/upgraded-page` via `Fetch.fulfillRequest` 307): Playwright's route handler aborted the `http://`
     step before `_Redirects` could fulfill it.

2. **Valid file downloads hang until `timeout` (`ext/download_pdf_ok`).**
   - `browser_fetch.py:461-462` (`_DownloadProgress`) subscribes to `Page.downloadWillBegin` and
     `Page.downloadProgress`.
   - Blood Browser (`pkg/app/cdp_download.blood:149,156,172`) emits only `Browser.downloadWillBegin` and
     `Browser.downloadProgress`, never `Page.download*`.
   - Consequently, a 45-byte synthetic PDF (`Content-Disposition: attachment`) hung for the full 10 s test timeout
     (90 s in production) before raising `FetchRefused("timeout")`. This breaks browser-fetched PDFs and spreadsheets
     (`mdhhs_imm_report_cards`, `mdhhs_school_imm_status`, `mdhhs_hiv_trends`, `mdhhs_sti_trends`,
     `mdhhs_hiv_trends_2015_2024`, `mdhhs_sti_trends_2015_2024`, `mdhhs_vpd_annual`, and `link_trial.py`).
   - (`ext/download_oversized_abort` passed incidentally only because `_ByteCap`'s `Network.dataReceived` closed the
     page early; `ext/download_workbook_refused` passed because `_workbook_download` checked Playwright's download
     event before `_DownloadProgress.wait()`.)

3. **`--host-resolver-rules` does not special-case Chromium's `~NOTFOUND` sentinel.**
   - Blood Browser parses `--host-resolver-rules` in CDP/WebDriver mode (`pkg/app/cdp_cli.blood`,
     `pkg/netio/conn.blood:160-182`), but `mapped_host()` has no handling for `~NOTFOUND`: passing
     `MAP a.test 127.0.0.1,MAP * ~NOTFOUND` maps unmapped hosts to the literal hostname `"~NOTFOUND"` and sends it to
     system DNS (`io.dns_ask`) rather than failing closed locally without emitting a DNS query.
   - In addition, `blood-browser serve --cdp` fixes `--host-resolver-rules` at server startup, so a long-lived CDP
     daemon cannot apply `browser_fetch.py`'s per-load IP pinning (`_launch_options`) across different hosts.
   - The standalone CLI (`blood-browser html ...`) rejects `--host-resolver-rules` altogether.

4. **Conditional `304 Not Modified` works, with a 5-second stall (`ext/conditional_304`).**
   - Both engines raised `NotModified` via `Network.responseReceivedExtraInfo`, but Blood Browser took `6,241 ms` vs.
     Chromium's `909 ms` because the abandoned 304 load entered `_await_download`'s 5-second wait loop.

### What passed cleanly on Blood Browser in Suite A

Honest `fetch.USER_AGENT` on the wire, streaming `_ByteCap` via `Network.dataReceived` (cut off a 10 MiB chunked
stream after 262 KB vs. Chromium's 393 KB), 16 MiB `/bootstrapSession/` capture via `_LargeBodies` (exact sha256
match; Blood Browser retains up to `KEEP_BODIES = 256 MiB` in `pkg/app/cdp_net.blood:52`), `.twbx` workbook refusal
(`final=True`), WebSocket closing (`context.route_web_socket`), `rendered=True` JS DOM capture, Akamai challenge-page
detection, and synthetic dashboard 2× DPR screenshot + Tesseract OCR (canvas text and small footnotes read cleanly).

## Suite B: Offline performance, memory, and clinical HTML fidelity

All runs used `--network=none` against the local HTTPS server (`python_baseline_pss_mb = 103.7 MB` before launching a
browser). Index pages held ~40 KB HTML, 80 links, and a clinical table with `10<sup>5</sup>` and `<6` cells.

### Single-page cold fetch (median of 5 runs)

| Path | Median wall time | Peak total RSS | Peak total PSS | Incremental PSS above Python |
|---|---:|---:|---:|---:|
| `fetch.py` + `adapters/html.py` (current static path) | **20.7 ms** | 107.1 MB | **107.1 MB** | **~3 MB** |
| `blood-browser html` CLI (no Playwright, no guards) | 55.0 ms | 121.7 MB | 119.8 MB | ~16 MB |
| `browser_fetch.py` + Blood Browser (`launch`) | 1,251.2 ms | 269.9 MB | 256.3 MB | ~153 MB |
| `browser_fetch.py` + Chromium (`launch`, current browser path) | 1,430.8 ms | 671.9 MB | 418.4 MB | ~315 MB |

Through `browser_fetch.py`, Playwright's driver handshake and `wait_until="networkidle"` (500 ms quiet window) dominate
latency on light pages, shrinking Blood Browser's wall-time lead over Chromium to **12.6%**.

### 20-page sequential crawl (80 links/page, 1,600 links total)

| Path | Raw wall time (no sleep) | Peak PSS | At our pace (worked out: 19 × 10 s + one load) |
|---|---:|---:|---:|
| `fetch.py` + `adapters/html.py` | **0.40 s** | **107.1 MB** | 190.0 s |
| Blood Browser HTTP API (`POST /v1/links`, **no guards**) | 1.01 s | 168.3 MB | 190.1 s |
| `browser_fetch.py` + Blood Browser (`serve --cdp`) | 24.55 s | 296.7 MB | 191.2 s |
| `browser_fetch.py` + Blood Browser (`launch`) | 26.46 s | 264.5 MB | 191.3 s |
| `browser_fetch.py` + Chromium (`launch`, current) | 29.42 s | 425.0 MB | **191.5 s** |

Because [ADR 0013](../adr/0013-browser-fetcher-on-government-hosts.md) mandates at least 10 seconds between page loads
per host, counted from the start of one load to the start of the next, a load shorter than 10 seconds costs nothing
extra. Switching `browser_fetch.py` from Chromium to Blood Browser would save about **0.1%** of this crawl's time.

### Simulated JS dashboard (555 KB XHR JSON capture + 2× DPR screenshot)

| Path | Capture only (median / peak PSS) | Raw 2× DPR screenshot, no 8 s settle sleep (median / peak PSS) |
|---|---|---|
| Blood Browser (`launch`) | 1,288.7 ms / 270.1 MB | 1,374.2 ms / 310.0 MB (189 KB PNG) |
| Chromium (`launch`) | 1,465.5 ms / 430.2 MB | 1,819.2 ms / 544.0 MB (149 KB PNG) |

### Clinical HTML fidelity and Blood Browser's native CLI/HTTP API

- On our synthetic clinical page, `blood-browser markdown` preserved `10<sup>5</sup>` inline as HTML and kept `<6`
  and `-` intact, and `blood-browser tables` returned accurate JSON rows for a simple table.
- However, Blood Browser's native CLI and HTTP API (`/v1/html`, `/v1/links`, `/v1/markdown`, `/v1/tables`) **cannot**
  enforce our fetch rules: the HTTP API only accepts a `block_hosts` denylist (no `allowed_hosts` allowlist), offers
  no per-redirect `robots.txt` callback, cannot capture `/bootstrapSession/` XHR bodies, and has no streaming byte
  cap.
- For server-rendered HTML (`html_table`), `adapters/html.py` + `adapters/html_table.py` remain strictly better:
  zero external binary, deterministic exponent conversion (`10<sup>5</sup>` → `10^5` in plain cell text), explicit
  refusal of spanning body cells, nested-table isolation, and the speeds above.

## Suite C: Live catalogued public-health targets

One polite load per engine against representative catalogued URLs (honest `fetch.USER_AGENT`, ≥ 12 s between
same-host requests, secret-free container).

| Target | Engine | Outcome | Wall time | Peak PSS | Key observations |
|---|---|---|---:|---:|---|
| **`www.michigan.gov`** (`mdhhs_imm_report_cards`, Akamai) | `fetch.py` | **403 (`http_error`)** | — | — | Refused by Akamai (expected, ADR 0013). |
| | Blood Browser (`browser_fetch`) | **403 (`blocked`)** | — | — | **Refused by Akamai** with the same honest UA and container IP. |
| | Chromium (`browser_fetch`) | **200 OK** | 3.31 s | 480.6 MB | 783,610 bytes, 1,222 links, 97 file links. |
| **`mdhhstableau-public.michigan.gov`** (`mdhhs_measles_state`, Tableau + OCR) | Blood Browser (`browser_fetch`) | **200 OK** | 14.89 s | 640.6 MB | Captured 634 KB `/bootstrapSession/`, 10 worksheets, **all 3 catalog `layout_hash`es for its Summary view matched** (the catalog's fourth, on the Outbreaks view, isn't covered here). OCR: 1,306 chars (legible). **Omitted county case dots on the Michigan map panel.** |
| | Chromium (`browser_fetch`) | **200 OK** | 11.03 s | 791.9 MB | Captured 636 KB `/bootstrapSession/`, 10 worksheets, all 3 hashes matched, OCR 1,258 chars, full county map rendered. |
| **`codtableau.detroitmi.gov`** (`detroit_dhd_covid_archive_daily`, Tableau + OCR) | Blood Browser (`browser_fetch`) | **200 OK** | 16.49 s | 641.2 MB | Captured 2.30 MB `/bootstrapSession/`, 13 worksheets, **`layout_hash` matched**, the same rows and flags as Chromium. OCR: 1,187 chars; visual layout matched Chromium closely. |
| | Chromium (`browser_fetch`) | **200 OK** | 14.43 s | 905.4 MB | Captured 2.30 MB `/bootstrapSession/`, 13 worksheets, OCR 1,211 chars. |
| **`www.cdc.gov`** (`cdc_flu_vaccine_effectiveness`, static `html_table`) | `fetch.py` | **200 OK** | **0.08 s** | **114.9 MB** | 89.7 KB raw HTML, 2 tables, 25 rows. |
| | Blood Browser (`browser_fetch`) | **200 OK** | 2.93 s | 503.5 MB | 556 KB rendered HTML, 2 tables, 25 rows. |
| | Chromium (`browser_fetch`) | **200 OK** | 2.94 s | 602.9 MB | 553 KB rendered HTML, 2 tables, 25 rows. |

Two findings stand out on real publisher pages:

1. **Akamai blocks Blood Browser on `www.michigan.gov`.** The primary reason `browser_fetch.py` exists for non-Tableau
   pages ([ADR 0013](../adr/0013-browser-fetcher-on-government-hosts.md)) is that Akamai refuses plain HTTPS clients
   from cloud runners while serving public pages to a real browser. Blood Browser was refused on the one page tried.
   Its own TLS/HTTP2 stack (`pkg/netio/conn.blood`) is a likely cause, but the spike didn't isolate it; its docs say
   "Sites that block bots will block this one too". Under ADR 0013's no-evasion policy, switching would likely stop
   the 7 `www.michigan.gov` catalog sources and that host's sitemaps, dashboard scans, site crawls and document watch.
2. **On heavy real pages, Blood Browser's published advantages largely shrink.** Blood Browser's published 34× memory
   / 3.8× speed benchmarks come from light static crawls; on real Tableau dashboards it used **641 MB PSS** (19–29%
   below Chromium's 792–905 MB PSS). On `www.cdc.gov`, Blood Browser and Chromium tied at ~2.93 s, while `fetch.py`
   finished in 82 ms. Each live time is a single load, and the second run below found the opposite order on three of
   four dashboards, so neither run shows which engine is faster on Tableau.

## A second run, on v0.1.1

A separate spike the same day tested the older `v0.1.1` (release asset SHA-256
`0456b8a9be60a4f03fc6be2628e568885d238a7a9d7c631fa8f5a024e8e0bf03`) in a locked-down container with no secrets,
against Chromium 160.0.8195.19. It reached the same verdict: 4 of 14 guard cases, the same ten leaks, and
file downloads timing out. Its three download cases differ from Suite A's: a PDF as an attachment, a PDF shown in
place and a file over the size cap. All three timed out, where Suite A's oversized file was stopped. What it adds:

- **Reading.** On 10 local pages (script-built and lazy tables, a frame, 20,000 rows, broken HTML, links added by
  script, shadow DOM), text, links and table cells were identical to Chromium's on all 10. On four live Tableau
  views, two on each host, every record and figure was the same.
- **What our pace leaves to save.** The 10 seconds count from the start of one load to the start of the next, so only
  the part of a load beyond 10 seconds can be saved.

  | Tableau view, one load each | Chromium | Blood Browser `v0.1.1` |
  |---|---:|---:|
  | 1 | 13.2 s | 11.6 s |
  | 2 | 12.9 s | 11.4 s |
  | 3 (34 MB data answer) | 18.8 s | 21.8 s |
  | 4 | 16.7 s | 15.0 s |
  | All four at our pace | 61.7 s | 59.7 s |

- **Pictures.** One view's doughnut charts drew as full circles, over the labels in their centres. A check of the
  page's text wouldn't catch this; only looking at the image would.
- **One refusal.** During one of Blood Browser's Tableau loads, a request made while the picture was drawn was
  answered 401, after the data had arrived. Chromium's load of the same view drew none. Which request it was is not
  known, and that host was not asked again.

## Security, policy, and operational fit

Even setting Akamai aside (e.g., considering Blood Browser only for Tableau dashboards), four project constraints
argue against adoption:

1. **No security audit and no sandbox.** Blood Browser's HTML/CSS/JS engine, image/font decoders, and TLS
   implementation are brand-new code written in a pre-alpha language (`Blood 0.0.21`) and explicitly unaudited. Its
   own `SECURITY.md` warns: *"Worker processes are not a sandbox... don't run it on a machine with secrets you can't
   afford to lose."* In several scheduled workflows (for example `fill-private.yml` and `keep-live.yml`), the browser
   runs inside the same container and UID as the Python `ingest` step that holds `HF_TOKEN`. `browser_fetch.py` trims
   child env vars (`BROWSER_ENV`), which stops env inheritance but is not a security boundary against a compromised
   unsandboxed same-UID child process. Our Chromium has the same gap: `browser_fetch.py` doesn't pass Playwright's
   `chromium_sandbox`, which is off by default. The difference here is the engine's maturity and auditing, not a
   sandbox.
2. **Broken redirect guard violates Hard Rule 6 and ADR 0013.** Until Blood Browser multiplexes CDP `Fetch`
   interception per session (or `browser_fetch.py` is rewritten to remove `context.route()`), redirected requests to
   non-catalogued hosts and `robots.txt`-disallowed paths hit the network before being rejected.
3. **Pre-alpha stability and supply-chain churn.** The project published 10 releases (`v0.1.1` through `v0.1.10`) in
   its first 48 hours, has a single-org maintainer base, no long-term support branch, and no native full Windows CLI.
   Our workflows pin browsers by exact version and digest (`tests/test_playwright_image.py`,
   `tests/test_playwright_pin.py`), and `chromium` on GitHub Actions `ubuntu-latest` (16 GB RAM, public repo) is free
   and already well within memory and time budgets.
4. **Visual rendering gaps affect `page_pictures.py`.** Missing map overlay dots on MDHHS Measles confirm Blood
   Browser's `SUPPORT.md` caveat ("Many pages still differ from Chrome in layout or detail"). While text and KPIs
   OCR'd well on the two tested dashboards, `page_pictures.py` compares a picture's wording and printed totals, so it
   wouldn't notice the missing dots, and a person reviewing the saved picture would see an incomplete map.

## When to revisit — and better near-term options

- **Conditions to re-evaluate Blood Browser later:**
  1. Independent security audit and real OS-level sandboxing of page/network workers (or splitting workflows so
     browser fetch runs in a separate, secret-free job/container from Hugging Face upload steps).
  2. Multi-session CDP `Fetch` multiplexing fixed so `scripts/check_browser_guard.py` passes 14/14 with zero leaked
     requests, plus `Page.download*` (or migrating `_DownloadProgress` to `Browser.download*`) and `~NOTFOUND` support.
  3. Stable `1.x` release cadence and demonstrated speed/reliability parity on heavy Tableau VizQL bundles — scoped
     only to non-Akamai hosts (Tableau), since Akamai hosts still require Chromium unless Akamai accepts Blood
     Browser's TLS/HTTP2 stack without evasion.
- **If CI container size and pull latency are the real pain point:** build or adopt a **Chromium-only** Playwright
  image (dropping Firefox, 322 MB, and WebKit, 292 MB). That is about 0.6 GB of the 3.62 GB, and the project would
  have to build and maintain that image itself. Chromium, its Akamai compatibility and the 14/14 guard pass rate would
  stay as they are.
