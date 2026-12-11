### Security

- A snapshot's or live read's manifest no longer lets a page's provenance replace the method's own `type`, `digest`
  or `requests` (hard rule 8). Both the stored load and the live read now build the method with
  `store.method_record`, which refuses a page provenance key that names one of them instead of writing over it
  (#641). The crawl and the live read refuse a clashing page as it arrives, before its bytes are written or later
  pages are requested, and a live read gives its own refusal (`method_provenance_clash`) that asks for a
  maintainer's fix rather than saying the publisher could not be reached. No adapter sends such a key today, so no
  manifest changes.
