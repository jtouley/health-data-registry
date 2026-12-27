# Spike: Blood Browser in place of headless Chromium

Tested on 27 December 2026: [Blood Browser](https://github.com/context-dot-dev/blood-browser) v0.1.1 (commit
`5be02c69`) against the Chromium that our pinned Playwright 1.66.0 image carries (160.0.8195.19).

## Answer: don't use it, for any job

1. **It breaks the request guard.** In 10 of the 14 cases of `scripts/check_browser_guard.py`, the refused address
   received the request. Chromium passed all 14. The fetch still ended in a refusal, so reading the result alone would
   not show that anything had gone out.
2. **It can't fetch files through our fetcher.** All three download cases (a PDF as an attachment, a PDF shown in
   place, a file over the size cap) ended in `timeout` after 30 s, and the size cap did not stop the transfer.
3. **The speed it saves hardly counts for us.** The data read from four live Tableau views was the same in both
   browsers. Page loads were a little faster in Blood on most pages, but our 10 s pace between loads on a host absorbs
   nearly all of it.

The project itself calls it pre-alpha with no security audit.

## How it was tested

- Binary: the release asset `blood-browser-linux-x64.gz`, SHA-256
  `0456b8a9be60a4f03fc6be2628e568885d238a7a9d7c631fa8f5a024e8e0bf03`, matching the release's `SHA256SUMS`
  (unpacked: `6cd83be6e387386ed6bb9106ce8cf79604e10cb27baed76771a5b1b610de897b`). The `ghcr.io` image `0.1.1`
  (`sha256:47766d68c90cbbe7d8dd95dc5e9c764e66df00ca195bf46d60869b2188891888`) holds the same file.
- Both browsers ran in the same container image (Playwright's, plus `libnss3-tools`): non-root, all capabilities
  dropped, no new privileges, 2 GiB and 512 processes at most, no host environment. Local tests had no network. Live
  loads went through an internal Docker network whose only way out was a proxy allowing four named hosts.
- Playwright launched Blood in place of Chromium (`executable_path`). Our fetcher drives it; `connect_over_cdp`
  was not needed and was not tried.
- Changes needed to run the guard check: Blood reads the system certificate file, not the browser's certificate
  store, and refused a self-signed certificate that Chromium accepts. A wrapper made a test certificate authority and
  a certificate signed by it. The 14 cases were unchanged.

## Safety: what our fetcher relies on

| What | Blood | Evidence |
|---|---|---|
| Pause and refuse each redirect step | **doesn't** | 10 of 14 guard cases, below |
| `context.route` (first requests) | works | refused requests never reached the server |
| Blocking images | works | no image request reached the server |
| Workers | partly | requests are seen and first requests refused; a redirect inside one got out |
| `SharedWorker` removal, service workers blocked | works | same as Chromium |
| Popups | works | our script and route stopped them, as in Chromium |
| Cross-site frames | partly | a direct one is refused; a redirected one got out |
| WebSockets closed | works | the upgrade never reached the server |
| `--host-resolver-rules` pinning | works | unmapped names did not resolve |
| HTTPS through a proxy with its CA | works | only with the CA in the system certificate file |
| Our own user agent | works | sent on page, script and worker requests, and in `navigator.userAgent` |
| Byte counting as data arrives | works | closing the page at the cap stopped the transfer |
| Downloads caught and capped | **doesn't** | no `Page.downloadWillBegin` or `downloadProgress` events |
| Bodies of named data answers | works | 30 MB answer read whole |
| Refusals (403), 304 answers | works | 304 took 5.9 s against 0.5 s |
| Full-page screenshot | partly | works; see the picture difference below |

The guard cases that failed: a redirected script, module script, cross-origin script, `fetch`, no-cors `fetch`,
worker's `fetch`, second data answer, frame and page, and a redirect to a path the caller closes. The four that
passed: a plain page, a first request off the hosts, a frame of another allowed host, and a popup.

The cause, from a smaller probe: our fetcher holds requests twice (Playwright's `context.route` and its own DevTools
session). In Chromium a refusal by either wins. In Blood, when the session that registered first lets a request go, a
later session's refusal has no effect. Playwright's session lets redirect steps go on its own, so our refusal of a
redirect step is ignored. Blood also sends no `redirectedRequestId`; our fetcher's second test (a repeated network id)
still recognises the step.

## Reading quality

On 10 local pages (a table built by script, a table loaded on scroll, a table loaded when idle, a same-origin frame,
a 20,000-row table, broken HTML, links added by script, hidden and styled text, shadow DOM, a module script with
number and date formatting), rendered text, link addresses and text, and table cells were **identical on 10 of 10**.
Neither browser loaded the on-scroll rows, because neither scrolled. The PDF download is in the safety results above.

## Live pages

Eight pages, one load per browser, Chromium first, at least 12 s apart.

| Page | Result |
|---|---|
| 4 Tableau views, two on each of two government Tableau hosts | bootstrap answer captured by both; same worksheets and layouts; all records and all figures the same on all four; the same picture text |
| 3 `www.cdc.gov` pages | same table cells, links and visible text |
| 1 `data.cdc.gov` JSON address, which plain HTTPS handles | same visible text |

- **One refusal, Blood only.** During its load of one Tableau view, a request made while the picture was being drawn
  was answered 401. Chromium's load of the same view drew none. The data had already arrived; our rules then stop
  asking that host. Which request it was is not known, and the page was not loaded again.
- **One picture difference.** On one view Blood drew the doughnut charts as full circles, over the labels in their
  centres. A check of the picture's own page text would not see this; reading the image would. The other three
  pictures looked the same by eye, apart from a broken-image mark that Chromium draws where an image was refused.
- Neither browser tried to reach a host outside the four.

## Cost

Local pages, 5 runs each after a warm-up, median (range). Peak memory is the whole container, Python and Playwright's
driver included. "Page" is from the load to the text read or the picture taken, with a wait for a quiet network, which
is why small pages sit near 500 ms.

| Page | Start, ms (C / B) | Page, ms (C / B) | CPU, s (C / B) | Peak, MiB (C / B) |
|---|---|---|---|---|
| no page | 95 (87–100) / 31 (27–33) | none | 0.28 / 0.09 | 171 / 120 |
| script table | 95 / 34 | 545 (543–546) / 529 (529–533) | 0.39 / 0.13 | 184 / 127 |
| on-scroll table | 92 / 33 | 545 (540–548) / 527 (526–531) | 0.38 / 0.25 | 180 / **284** |
| frame | 97 / 32 | 556 (552–558) / 528 (527–532) | 0.40 / 0.25 | 183 / **281** |
| script links | 94 / 35 | 546 (543–549) / 528 (526–532) | 0.36 / 0.13 | 180 / 126 |
| 20,000 rows | 95 / 33 | 837 (824–842) / 678 (672–684) | 1.33 / 0.32 | 364 / 168 |
| screenshot | 94 / 32 | 704 (693–707) / 624 (621–628) | 0.55 / 0.27 | 252 / **283** |

Live, one load each (so no range):

| Load | Wall, s (C / B) | CPU, s (C / B) | Peak, MiB (C / B) |
|---|---|---|---|
| Tableau 1 | 13.2 / 11.6 | 4.2 / 2.8 | 540 / 444 |
| Tableau 2 | 12.9 / 11.4 | 3.9 / 2.8 | 567 / 491 |
| Tableau 3 (34 MB data answer) | 18.8 / **21.8** | 10.9 / **17.3** | 1068 / 962 |
| Tableau 4 | 16.7 / 15.0 | 4.7 / 3.4 | 633 / 532 |
| CDC pages (three) | 3.0–3.1 / 1.7–2.1 | 1.9–2.4 / 1.3–1.8 | 263–336 / 321–418 |
| JSON address | 1.7 / 1.4 | 0.9 / 0.6 | 184 / 130 |

**How much of a job's time could be saved.** The pace counts 10 s from the start of one load on a host to the start of
the next, so a load shorter than 10 s costs a one-host job nothing extra. Only the time above 10 s can be saved. For
the four Tableau loads, the paced total is 61.7 s with Chromium and 59.7 s with Blood: about 2 s, or 3%. For the CDC
pages it is nothing. Much of a Tableau load is our own wait for the charts to draw before the picture.

## Not tested

- The project's own claims: the 933-page crawl figures, conformance rates, MCP, Selenium, Puppeteer, the HTTP API,
  PDF printing, Arm64 and macOS.
- `connect_over_cdp` against a running `blood-browser serve`. Its source suggests that a server with a token refuses
  private network addresses and one without does not; this was not run.
- Its memory safety and TLS code. Nobody has audited either, and this spike did not.
- Long runs, many pages in one process, crashes and leaks.
- Whether a change in our fetcher could close the redirect gap. A guard that depends on one browser's undocumented
  behaviour would need its own proof, so none was tried.

## What would have to change for a yes

1. A refusal by any session holding a request wins, redirect steps included, and all 14 guard cases pass unchanged.
2. Download events and byte counts arrive, so PDFs are fetched and capped.
3. The 401 is explained, and pictures draw as Chromium's do.
4. An independent security audit.
5. A job where browser time, not our pace, sets how long it takes. There is none today.
