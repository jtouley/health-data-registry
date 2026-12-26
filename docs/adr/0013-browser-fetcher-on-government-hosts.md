# 0013. The browser fetcher may read government hosts, under stop conditions

- **Status:** Accepted (the maintainer's decision, 24 Nov 2026); superseded in part by
  [ADR 0016](0016-crawler-factory.md) (accepted 27 Nov 2026): the stop rule for a refused robots.txt on a reviewed
  government host, marked below
- **Date:** 2026-11-24
- **Spec:** "Crawling"; "Privacy and licences"
- **Related:** [ADR 0002](0002-primary-sources-only.md) (primary sources only), Hard rule 6 in `CLAUDE.md`
  (fetches only to catalogued publisher hosts, over HTTPS), review of PR #20

## Context

michigan.gov, like many state and county government sites, sits behind an edge network (Akamai). It refuses
plain HTTPS clients from cloud IP ranges, such as GitHub's runners, and serves the same public pages, including
its sitemaps, to a real browser. The weekly sitemap job (`sitemaps.yml`) and the Michigan adapters need those
public pages.

The PR #20 review asked whether switching to headless Chromium after a plain-HTTPS refusal works around the
publisher's bot-management decision. That would contradict the rule that a refusal is final, so it needs a
maintainer's decision, not a workflow comment.

Government publishers put these pages up for the public. The edge network's refusal of cloud HTTP clients is a
broad default against unidentified scrapers, not a decision about an honest, slow, identified reader of a public
sitemap. A real refusal looks different: a challenge page, a CAPTCHA, a 401, 403 or 429.

## Decision

The browser fetcher (`browser_fetch.py`, headless Chromium through Playwright) may be used on michigan.gov and,
in general, on government hosts that the edge network serves to browsers. It may be used only on these terms:

1. **Honest user agent.** Every request names the project and its repository
   (`health-data-registry/<version> (+repo URL)`). No browser impersonation, no rotated or spoofed agents.
2. **At least 10 s between requests to one host,** or the host's robots.txt `Crawl-delay` if that is longer
   (`sitemaps.PACE_S`).
3. **The government-host policy.** robots.txt is read first, by the same browser, and its rules are obeyed.
   Only a 404 or 410 for robots.txt means "no rules". Public pages only: no logins, no forms, no personal data.
4. **No evasion.** No proxies or IP rotation, no stealth plugins, no fingerprint changes, no CAPTCHA solving, no
   retry through another client, address or schedule after a refusal.

**Stop conditions.** Any of these stops the crawl of that host for the run and is recorded as blocked (the seed
is "not taken" and the job opens or updates the "Sitemap refresh blocked" issue):

- a challenge page or interstitial, or an "Access Denied" page (an HTML page where a sitemap was expected);
- a CAPTCHA;
- a 401, 403 or 429, for the page or for robots.txt;
- a robots.txt that disallows the path.

*Superseded in part by [ADR 0016](0016-crawler-factory.md):* on a reviewed government host, a robots.txt that
disallows the path, or a 401, 403 or 429 for robots.txt itself, no longer stops the crawl; it is overridden and
recorded. A 401, 403 or 429 for the page still stops it.

After a block, the only other route is a maintainer downloading the file in their own browser and uploading it
with `sitemaps snapshot --from-file`.

**Hosts.** By the maintainer's decision of 23 Dec 2026, the sitemap list is a private setting
([automation.md](../dev/automation.md#private-settings)), and the sitemap job fetches only government hosts,
whatever it names. Child sitemaps must be HTTPS on the seed's own host.

This is one narrow exception to hard rule 6 (the maintainer's decision of 23 Dec 2026): the crawl list is a private
setting changed without a pull request, so the hosts it names aren't catalogued. It covers only finding data
(sitemaps and portal catalog listings) on government hosts that pass `registry.is_government_host`. Any data
loaded, stored or used in an answer still needs a catalogued host and a reviewed contract.

## Consequences

- The sitemap job and the Michigan adapters can read michigan.gov from GitHub's runners. Until
  `browser_fetch.py` is on main, the sitemap job uses plain HTTPS and the Michigan seeds are refused, which
  opens the blocked issue.
- A crawl with 10 s spacing is slow. The sitemap job takes at most 10 seeds, stops asking after 90 minutes, inside
  its 120-minute timeout, and uploads what it has.
- If a government host starts showing challenge pages or 403s to the browser, the job stops for that host and
  says so; nothing changes client to get past it. The maintainer then asks the publisher, or uses
  `--from-file`.
- A non-government host is not covered by this record.

## Amendment note, 25 Dec 2026: what DNS pinning covers

A correction of fact, not a new decision ([#68](https://github.com/jtouley/health-data-registry/issues/68)).

Without an egress proxy, the browser fetcher pins only the page's own host to the address it checked. For every
other catalogued host the controls are the host allowlist and the public-address check made before the request;
Chromium then resolves the name again itself, so a DNS answer that changes between the two is not caught. Under an
egress proxy nothing is pinned, and the proxy's own policy is the control. The message of commit 4b41b2a ("DNS
pinning") said more than that.

## Amendment note, 26 Dec 2026: pictures of Tableau tabs are kept and scanned

The maintainer's decision, 26 Dec 2026
([#1274](https://github.com/jtouley/health-data-registry/issues/1274)): "I think for tableau, we need to store
screenshots and then scan them too". A dashboard's data don't carry its footnotes, definitions, tab names or printed
totals, so a change to them, or a miss when a source was written, went unseen.

- A **scheduled job** that reads a Tableau source also keeps a picture of each tab it reads, and of the notes tab
  where the catalog names one (`tableau.notes_view`), with address, time and sha256, in that source's private store
  (the sources read live: their own folder of the shared private dataset of saved tables). The picture is taken in
  the same page load as the data; the notes tab is one more load, at the same pace. A hosted answer never takes or
  stores a picture.
- **A picture never costs data.** The load's outcome is settled before the page is drawn; rows and saved tables are
  stored and uploaded before the notes tab is opened or anything is scanned, and pictures go up on their own. A
  refusal on any load still stops further requests to that host.
- For a pictured load, images and fonts are loaded too, but only where no name other than the page's own host
  resolves (no egress proxy), so one that redirects elsewhere is never requested. Text, height and size of a picture
  are bounded.
- A Tableau source's browser opens only the tabs its catalog entry lists; a test holds the list for every source.
- A new picture is kept only when its wording (times of day left out) or a printed-total check differs from the
  newest kept one, so a clock or a map tile adds nothing. Without text recognition the page's own text decides.
- The **scan** reads the page's own text, then what is only drawn with Tesseract, a fixed offline program the job
  installs at a pinned version. No language model or outside service sees a picture, and the server doesn't depend on
  Tesseract.
- New and changed lines are listed in the private record for a person; the job's log gets counts. A total printed on
  the page is compared with the same total in the data read, where the catalog declares it
  (`tableau.printed_totals`): a data check that is reported and blocks nothing. Nothing from a scan enters a contract,
  a stored value or an answer by itself (hard rule 9).
- An exposure-site tab is on no source's list, so it is never opened.
- A pull request that changes the fill workflow reads one source, not every publisher.

This adds the picture and its text to what is kept. It does not change the decision of 23 Dec 2026: a dashboard's raw
data response is still never stored.
