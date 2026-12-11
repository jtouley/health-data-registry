### Security

- A catalog entry's `scope_paths` pattern must now start with a literal first path segment (`/provider-data/`,
  `/view/`, or a whole literal path) and match none of a few unrelated paths (`/`, `/admin`, `/x/y.csv`,
  `/index.html`, `/robots.txt`), or the catalog refuses to load. These patterns are the whole limit on a link that
  publisher metadata names, so a catch-all such as `/.*` would have put every path on the host in scope. Every
  pattern in the catalog today passes (#560).
