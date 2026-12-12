### Changed

- The hosted server answers from every public source, not only the five served before. A source that hasn't yet
  passed the registry's automated checks with physicians' questions is answered all the same, with one short note
  saying those checks haven't finished. Before, it was refused as "not yet live" (ADR 0023, amending hard rule 17).
- `list_sources` shows `automated_checks` ("passed" or "not finished yet") in place of `live`.
