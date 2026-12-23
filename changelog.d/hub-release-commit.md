### Security

- A hub release is now read at the exact commit its release tag names when the server resolves it, and every file
  comes from that commit. `get_provenance` records the commit beside the tag, so a moved tag can't change what an
  answer read (#6).
- The server now downloads a hub release's `build.json` and checks it: its fingerprint, its layout, and that its
  build id matches what it says the build read. A damaged or mismatched file is refused in plain words instead of
  being named in provenance (#365).
