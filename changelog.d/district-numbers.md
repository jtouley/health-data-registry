### Fixed

- Asking for a Michigan Senate or House district by number ("Senate District 23", "Michigan House District 12")
  no longer says the sources don't cover it. Many district numbers were being read as another state's code.
  Asking for several districts at once now returns each of them.
- A district written with another state ("Ohio Senate District 23") is declined as outside Michigan.
