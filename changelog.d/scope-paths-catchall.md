### Security

- A catalog entry's `scope_paths` pattern must now start with a literal first path segment shared by every
  alternative in it (`/provider-data/`, `/view/`, or a whole literal path such as `/search`), or the catalog refuses
  to load. The check reads the pattern's structure, so a catch-all such as `/.*` or `/view/x|/[^a].*` is refused.
  These patterns are the whole limit on a link that publisher metadata names, so a catch-all would have put every
  path on the host in scope. A folder-wide pattern such as `/provider-data/.*` is still allowed and is the catalog
  reviewer's call. A pattern with a space, line break or control character is refused too. Every pattern in the
  catalog today passes (#560).
