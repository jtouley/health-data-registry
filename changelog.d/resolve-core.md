### Security

- The stricter scope check for a link that publisher metadata names (`resolve` extensions, ADR 0016 section 4)
  moved out of `https_file` into the shared adapter core: `adapters.fetch_resolved` checks every hop before it is
  asked for, against the entry's own hosts and `scope_paths` alone (`access.in_scope(..., declared_only=True)`, which
  replaces `https_file`'s own copy of that check). It then asks for the normalised URL it checked, not the
  string as given. A test fails if a type that takes `resolve` fetches around it. No source reads differently (#640).
