### Added

- The `metastore_url` extension (hook `resolve`, ADR 0016) for `https_file`: for a publisher that serves a dataset
  by a stable id while its file's link changes each release, the catalog's `api_url` is the dataset's metadata
  record, and the file read is the one download link it names for the declared dataset id, media type and file name
  (each matched exactly). The metadata is fetched by the core and kept in the raw store; metadata past `max_bytes`
  is refused once read (the download itself is under the fetcher's usual cap). The link, and every redirect from
  it, must be on the entry's own hosts and match one of its `scope_paths` whole, checked before each request. A
  resolver without `scope_paths`, beside a declared request (ADR 0021) or on a json source is refused when the
  catalog loads. The manifest, stored or live, names the metadata (`resolved_from`, its sha256) after the file the
  rows came from.
