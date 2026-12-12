### Added

- Adapter type `dashboard_export`, flavour `atlasplus` (ADR 0023): reads CDC NCHHSTP AtlasPlus's own data service, a
  declared POST whose body is one text of integer ids (`id_text`, built from integers when the catalog loads; at
  most 256 ids and 2,048 characters per value, 1 to 32 bodies). Each refresh reads AtlasPlus's codebook before and
  after the data and makes no new copy if CDC changed it in between. Rows are kept as sent, by position, suppression
  codes included, beside the codebook's own entries in the same snapshot. No catalog entry uses it yet.
- `source.read_timeout_s`: a source with a declared request may wait longer for an answer than the default, from
  30 seconds up to (not including) the 180 seconds any one attempt may take. A gateway timeout on a declared
  request is not re-sent, and says in plain words that the source keeps its last copy.
