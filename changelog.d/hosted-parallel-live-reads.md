### Changed

- A question that matches several sources read live from their publishers reads them at the same time (one
  publisher host at a time each, and one browser read at a time), so one slow publisher costs one read's time, not
  the sum of all of them. There is no new limit: each read still runs within the answer's own time, and a source
  that can't be read is reported beside the others' rows.
