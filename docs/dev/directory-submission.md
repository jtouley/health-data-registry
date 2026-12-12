# Submitting to Claude's Connectors Directory

A checklist for the maintainer, who alone submits the hosted server at
[claude.ai/directory/manage](https://claude.ai/directory/manage) and alone writes to Anthropic. Agents prepare this
page; they never submit, and never contact Anthropic. Everything below was checked against Anthropic's docs on
11 Dec 2026, cited where it is used.

A directory listing is what makes the connector findable inside Claude and eligible for Suggested Connectors; a
custom connector never is ([directory vs custom](https://claude.com/docs/connectors/building/directory-vs-custom.md)).
Until the listing is live, the README's one-click link (`make docs` writes it from `HDR_PUBLIC_URL`) opens Claude's
Add custom connector window already filled in.

## Before you open the portal

| Item | State | Where it comes from |
|---|---|---|
| Remote server over HTTPS | Ready: `https://jtouley-health-data-registry-mcp.hf.space/mcp` | [submission](https://claude.com/docs/connectors/building/submission.md#pre-submission-checklist-for-connectors) |
| Every tool has a `title` and `readOnlyHint: true`; names of 64 characters or fewer | In `server.py` (`TITLES`), tested by `test_every_tool_meets_the_directory_annotation_rules`. **The Space must be rebuilt from a release that has this change**: the portal's Tools step reads the live server | [review criteria](https://claude.com/docs/connectors/building/review-criteria.md#provide-tool-annotations) |
| No generic errors ("Internal Server Error", "Bad Request" with no detail) | Tool failures are worded by `server._safe` and `hosted.CallGuard`, and a failure elsewhere in the MCP app gets `hosted.UNEXPECTED_FAILURE`. Not yet covered: a failure in `HostedMiddleware`, and the SDK's own "Error handling POST request" (follow-up [#716](https://github.com/jtouley/health-data-registry/issues/716)) | [review criteria](https://claude.com/docs/connectors/building/review-criteria.md#functional-quality) |
| Custom query tool names its API | `query_sql` is one read-only SELECT over the loaded sources, never a pass-through to a publisher's API; its description names DuckDB's SQL dialect and links its docs | [review criteria](https://claude.com/docs/connectors/building/review-criteria.md#reference-api-docs-in-custom-query-tools) |
| Tested in Claude and in MCP Inspector | Maintainer: call every tool once both ways (the Test & launch step asks you to confirm it) | [testing](https://claude.com/docs/connectors/building/testing.md) |
| Privacy policy URL | Ready (see [below](#privacy-policy)) | [Software Directory Policy](https://support.claude.com/en/articles/13145358-anthropic-software-directory-policy), 3A |
| Documentation URL, support contact, icon | Maintainer chooses (see [below](#listing)) | [submission](https://claude.com/docs/connectors/building/submission.md#submit-through-the-developer-portal) |
| At least three working example prompts | Drafted (see [Use cases](#4-use-cases)); run each once in Claude | Software Directory Policy, 3E |
| A paid Claude plan on the submitting account | Maintainer | [who can submit](https://claude.com/docs/directory/publish.md#confirm-you-can-submit-to-the-directory) |
| Answers to the [open questions](#open-questions-for-anthropic) | Maintainer: email them first | |

## The portal's 10 steps

The steps and their fields are from [Submit a connector to the directory](https://claude.com/docs/connectors/building/submission.md#submit-through-the-developer-portal).
Progress saves in your browser as you go.

### 1. Connection

Paste `https://jtouley-health-data-registry-mcp.hf.space/mcp`. One URL for everyone: leave **Users connect to
different URLs** off (a listing with several URLs or a URL pattern can be published only once Verified).

### 2. Tools

The portal syncs the 17 tools and 10 helper prompts from the live server and groups them as read-only or write.
All 17 should show as read-only with a title. Every tool also says `openWorldHint: false`; settle whether the tools
that read the hub or WHO live should say `true` before you submit (follow-up [#717](https://github.com/jtouley/health-data-registry/issues/717)). If any is flagged, the Space is still on a release without
`TITLES`: rebuild it first ([hosting.md](hosting.md#what-the-maintainer-does)).

### 3. Listing

See [Listing](#listing) for the text. The slug is permanent once published
([after publishing](https://claude.com/docs/connectors/building/after-publishing.md#directory-listing-urls-are-permanent)).

### 4. Use cases

- Primary use cases: finding public datasets for an infectious-disease research question; observed yearly or
  weekly figures by place, sex and age group; rates, comparisons, trends, age adjustment and unusual-week checks,
  each with its method and 95% interval; provenance and citations; figures keyed to GBD names to read beside the
  IHME GBD connector.
- What users need first: a Claude account. No account, plan, key or install for this connector.
- Reads data, writes nothing.
- Three working prompts (Software Directory Policy, 3E); run each once in Claude before you submit:
  1. "Use health-data-registry: how many clinical C. auris cases did Michigan report each year from 2022 to 2025?"
  2. "Use health-data-registry: what was WHO's estimate of tuberculosis incidence in South Africa each year since
     2015?"
  3. "Use health-data-registry: which datasets could tell me whether legionellosis is rising in Ohio, and which
     can't?"

### 5. Company

Your name or organisation, a website (the GitHub repository works), and the contact for review updates.

### 6. Authentication

**Authentication requirement:** none. The server has no sign-in, and public data needs none
([authentication](https://claude.com/docs/connectors/building/authentication.md)). No OAuth client to enter.

### 7. Data handling

- Underlying API: not our own and not a partner's. The server reads public data that CDC, WHO, the Census Bureau
  and others publish, from a copy kept on the project's open data hub (US federal public-domain data) or live from
  the publisher (WHO, whose terms forbid mirroring). This is [open question 1](#open-questions-for-anthropic) below: answer it the way Anthropic
  tells you to.
- Personal health data: no. The tools take only populations (a condition, places, years); there is no upload or
  file tool, and public-use files are never joined to anything that could identify a person (hard rule 4).
- Sponsored content: no.

### 8. Test & launch

Confirm you ran every tool through [MCP Inspector](https://modelcontextprotocol.io/docs/tools/inspector) and as a
custom connector in Claude. Put no credentials in the portal; there are none.

### 9. Compliance

Seven acknowledgments, all required: directory guidelines, first-party API usage, financial transactions, AI media
generation, prompt injection, conversation data collection, and public documentation. Only first-party API usage
is in doubt; settle [open question 1](#open-questions-for-anthropic) before you tick it.

### 10. Review and submit

Read the quality warnings the portal shows; they go to the reviewers with the submission. Status and reviewer
feedback then appear in the portal ([submission status](https://claude.com/docs/directory/submission-status.md#mcp-connector-statuses)).

## Listing

The limits are the portal's: name up to 100 characters, one-liner up to 200, description up to 2,000, one to five
categories ([submission](https://claude.com/docs/connectors/building/submission.md#submit-through-the-developer-portal)).
The detail card description is yours alone; Anthropic can't edit it.

- **Name** (20 characters): `health-data-registry`. A working name; the listing never puts "GBD" in it.
- **Slug** (proposed, permanent): `health-data-registry`, giving
  `https://claude.ai/directory/connectors/health-data-registry`. You receive the slug on approval; propose this one.
- **One-liner** (139 characters):

  > Public CDC and WHO infectious disease data for clinician-researchers, with the source, date and method on every
  > number, keyed to GBD names.

- **Description** (1,542 characters):

  > health-data-registry gives Claude read-only access to public, population-level infectious disease data from
  > CDC, WHO and other public health publishers, for doctors doing research. Ask in plain words, such as "How many
  > clinical C. auris cases did Michigan report each year from 2022 to 2025?", and Claude answers with the
  > publisher's own figures, then names where each number came from, when it was fetched and the case definition
  > behind it.
  >
  > It can find the datasets that fit a question, explain a dataset in clinical words, return yearly or weekly
  > figures for places and groups, and compute crude rates per 100,000, rate ratios, trends, age-adjusted rates and
  > checks for an unusual week, each with its 95% interval and the method named. Answers keep the publisher's own
  > flags and suppression, and say plainly what the data can't tell you: provisional years, geography traps and
  > gaps.
  >
  > Figures are keyed to the location and cause names of the Global Burden of Disease study, so they sit beside the
  > IHME GBD connector's modelled estimates. This connector never fetches GBD and never judges one against the
  > other.
  >
  > There is no sign-in and nothing to install. It reads only catalogued public sources, takes no files and never
  > asks for patient information. It keeps no record of your questions; the hosted server counts only which tool
  > was used, how the call ended and roughly how long it took.
  >
  > It supports research and does not give advice or decisions about an individual patient. Every figure is for a
  > qualified clinician to check before using it.

  Paste it as plain text: the quote markers and line breaks inside a paragraph are this page's, not the listing's.
- **Categories:** the portal's list isn't published. Pick the closest to health or medicine, research, and data.
- **Documentation URL:** `https://github.com/jtouley/health-data-registry#readme`, which links the
  [setup guide](../setup.md) and the [tools reference](../tools.md). The directory needs public docs by the
  publish date ([review criteria](https://claude.com/docs/connectors/building/review-criteria.md#gather-what-to-include-with-your-submission)).
- **Support contact:** GitHub issues, `https://github.com/jtouley/health-data-registry/issues`, as the privacy
  policy already says. The policy asks for "verified contact information" (3B); if the portal wants an email, use
  an address you're happy to publish.
- **Icon:** none exists yet. `assets/` holds only the README's charts.

### Privacy policy

Use `https://huggingface.co/spaces/jtouley/health-data-registry-mcp/blob/main/PRIVACY.md`. It is the copy served
with the Space itself (`space/PRIVACY.md`, uploaded as the Space repo's root), and returned 200 on 11 Dec 2026. The
same file is public on GitHub at `https://github.com/jtouley/health-data-registry/blob/main/space/PRIVACY.md`.

The policy must explain data collection, usage and retention (Software Directory Policy, 3A). It covers collection
(nothing about the user; three content-free counters), usage, storage (public data files only), third parties
(Anthropic and Hugging Face) and contact (GitHub issues). One gap: it says the counts reset every hour and are
written to the server's log, but not how long that log is kept, which Hugging Face decides. Add a sentence on
retention before you submit.

### Human in the loop (healthcare)

The Software Directory Policy (1A, 1B) applies Anthropic's
[Usage Policy](https://www.anthropic.com/legal/aup) high-risk requirements to healthcare software: a qualified
human in the loop and disclosure that AI was involved, where the software gives a high-risk recommendation. The
Usage Policy excludes research and analysis that is not the recommendation delivered to an individual, and general
information that isn't applied to one person's circumstances. This connector is in that exclusion: it returns
public, population-level figures for research and never advises on or decides about a patient.

Suggested wording for the Use cases step, or wherever the portal asks:

> health-data-registry supports research by clinicians. It returns public, population-level surveillance figures
> (counts, rates, trends) with their source, and never advice or decisions about an individual patient. It takes no
> patient information. The clinician who asks is the qualified person who reviews every figure before using it in
> research or teaching, and knows it came from an AI assistant; every answer names the publisher, the date and the
> case definition behind its numbers, so it can be checked against the source.

## Open questions for Anthropic

Email these to `mcp-review@anthropic.com`, the address the submission page gives for escalations
([submission](https://claude.com/docs/connectors/building/submission.md#after-you-submit)), before you submit.

1. **First-party APIs and domain.** The review criteria say "Your server must call your own first-party APIs, or
   APIs you legitimately proxy. The MCP server domain should match your service"
   ([API ownership](https://claude.com/docs/connectors/building/review-criteria.md#api-ownership)); the policy adds
   that developers "must verify that they own or control any API endpoint, domain, or user interface their Software
   connects to" (3F). This server relays public CDC, Census and WHO data: US federal data from its own published
   copy, WHO's live under WHO's terms. Does a server that reads public government data it doesn't own count as a
   legitimate proxy, and how should the Data handling step and the first-party compliance acknowledgment be
   answered?
2. **A `*.hf.space` domain.** The server runs on a free Hugging Face Space at
   `jtouley-health-data-registry-mcp.hf.space`. Is a Space subdomain acceptable for a listing, or is a custom domain
   expected ("the MCP server domain should match your service")? Listing URLs are permanent, so this is worth
   settling before submitting.
3. **A test account for a server without sign-in.** The policy says developers "must provide a standard testing
   account with sample data" (3D); the testing page says Community listings need none, and that a reviewer asks
   only "if your connector needs sign-in"
   ([testing](https://claude.com/docs/connectors/building/testing.md#prepare-a-test-account-for-verified-review)).
   Confirm that an authless server needs no test account, at Community or Verified level.
4. **Cold start.** A free Space sleeps after 48 hours without traffic, and the first request then waits for the
   container to start (see [Cold start](#cold-start)). The testing page lists `initialize` timeouts among common
   connection failures
   ([debug](https://claude.com/docs/connectors/building/testing.md#debug-connection-failures)) without giving the
   timeout. What timeout does Claude apply to `initialize`, and is a server that is sometimes slow to wake
   acceptable in the directory?

## Cold start

Measured 11 Dec 2026 with an MCP `initialize` sent with `curl`, as Claude sends it:

- The Space was awake: three requests took 0.40 s, 0.37 s and 0.16 s.
- Hugging Face's API reports `cpu-basic` hardware with `gcTimeout` 172800 (the Space sleeps after 48 hours idle).
  It wasn't asleep, and an agent doesn't restart the production Space, so the after-idle time is not measured yet.
- The server's own start, from launching `serve --http` to its first `initialize` answer, was 3.0 s on a 4-core
  container. A woken Space adds Hugging Face's container start to that. The warm-up (the hub release, the query
  child) runs in the background and doesn't hold up `initialize`.

To measure it, wait until the Space shows as sleeping on its page, then run:

```bash
curl -sS -o /dev/null -w "%{http_code} %{time_total}s\n" --max-time 300 \
  -X POST https://jtouley-health-data-registry-mcp.hf.space/mcp \
  -H 'content-type: application/json' -H 'accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"coldstart-check","version":"0"}}}'
```

Keeping it warm within the rules: hard rule 6 forbids sending anything off the server; a request coming in is not
telemetry. Two ways, both the maintainer's decision:

- A scheduled GitHub Actions job that sends `GET /healthz` at least once every 48 hours. `/healthz` is not a tool
  call, so it doesn't change the hourly counters, and it carries no user content. It's a workflow change, so it
  goes through its own PR with the CI and security reviews.
- Paid Space hardware, whose sleep time can be set to never
  ([hardware and sleep](https://huggingface.co/docs/hub/spaces-gpus)).
