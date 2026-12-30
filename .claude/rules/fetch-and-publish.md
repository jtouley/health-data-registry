---
paths:
  - "src/health_data_registry/adapters/**"
  - "src/health_data_registry/{fetch,access,crawl,crawl_jobs,publish,hub,hosted,live,kept_live,discovery,discovered,sitemaps,site_crawl,link_finder,link_trial,browser_fetch,dashboard_scan,document_watch,source_notes,private_settings,page_pictures,tools,analysis,gbd_relation,gbd_scope}.py"
  - "catalog/**"
  - "licenses/**"
---

# Fetches, GBD and licences

Full text of these hard rules; CLAUDE.md, "Hard rules", has the short forms.

## Rule 6

6. **Fetches.** Only to catalogued publisher hosts, only over HTTPS. Primary sources only; news and aggregator
   sites are never a source ([ADR 0002](../../docs/adr/0002-primary-sources-only.md), which records the one exception, a copy
   of HHS's hospital data). No telemetry.
   - "No telemetry" means nothing is sent off the server. Content-free counters kept on the hosted server are
     allowed: tool, outcome, latency, the catalogued source id, and row-count and answer-size bands only, never a
     question's text or a parameter's value (the maintainer's decisions of 9 and 12 Dec 2026; #804).
   - One narrow exception (the maintainer's decision of 23 Dec 2026): the crawl list (the sitemap list and the
     discovery portals) is a private setting changed without a PR, so the hosts it names aren't catalogued. It
     covers only finding data (sitemaps and portal catalog listings) on government hosts that pass
     `registry.is_government_host`. Any data loaded, stored or used in an answer still needs a catalogued host and a
     reviewed contract ([ADR 0013](../../docs/adr/0013-browser-fetcher-on-government-hosts.md)).

## Rule 7

7. **GBD is never fetched or mirrored.** Fellows reach GBD through the IHME connector. This server returns aligned
   observed data and never a "GBD vs local" verdict ([ADR 0004](../../docs/adr/0004-aligned-data-no-gbd-verdicts.md)).

## Rule 10

10. **Licences decide what is mirrored.** Public-domain US federal data may be snapshotted and published;
    restricted terms (e.g. WHO, non-commercial) are never published and their terms show with every result
    ([ADR 0009](../../docs/adr/0009-licences-decide-mirroring.md)). Of a source read live, no raw response, raw record or
    staging row is saved; its intermediate and mart tables are saved privately (the maintainer's decision of
    25 Dec 2026; ADR 0009's note).
