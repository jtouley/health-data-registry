### Security

- The hosted server's egress-proxy opt-in now names the proxy it vouches for:
  `HDR_PROXY_ENFORCES_ALLOWLIST=<host:port>`, the host and port `HDR_HTTPS_PROXY` names. A declaration for another
  proxy is void, and the old `HDR_PROXY_ENFORCES_ALLOWLIST=1` (or any value that isn't `host:port`) is read as not
  set, with a warning that names the expected form, so a stale opt-in never vouches for a new proxy. An operator
  behind a proxy sets the new value before upgrading (docs/dev/hosting.md).

### Changed

- On the hosted server, `choose_output_format` and `get_publication_outlook`, which need no data engine, run
  beside it under the same deadline and counters, so a slow one never holds up a data question. At most
  `HDR_ENGINE_FREE_CALLS` (default 2) run at once; one more is told the server is busy.
