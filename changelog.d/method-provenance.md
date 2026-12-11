### Security

- A snapshot's or live read's manifest no longer lets a page's provenance replace the method's own `type`, `digest`
  or `requests` (hard rule 8). Both the stored load and the live read now build the method with
  `store.method_record`, which refuses a page provenance key that names one of them instead of writing over it
  (#641). No adapter sends such a key today, so no manifest changes.
