### Security

- The whole `resolve` step (ADR 0016 section 4) moved out of `https_file` into the shared adapter core:
  `adapters.resolve_file` fetches the metadata at `api_url`, runs the extension and fetches the link it names, so a
  type that takes `resolve` never holds the link and has no switch that widens its check. The link is held to the
  entry's own hosts and `scope_paths` alone (`access.in_declared_scope`, which replaces `https_file`'s own copy of
  that check), every hop is checked before it is asked for, the normalised URL that was checked is the one asked
  for, and the address each answer came from is checked again. A test reads through every type that takes
  `resolve` and fails if it reaches a link outside `scope_paths`. No source reads differently (#640).
