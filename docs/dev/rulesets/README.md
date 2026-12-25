# Rulesets

The repository's GitHub rulesets as files, in the form the API accepts on write (`name`, `target`, `enforcement`,
`bypass_actors`, `conditions`, `rules`). GitHub doesn't read these files: the maintainer applies them by hand, and
whoever changes a ruleset updates its file.

| File | Ruleset | State |
|---|---|---|
| [main.json](main.json) | `main` (id 28101621): the default branch | Live since 25 Nov 2026 |
| [archive-tags.json](archive-tags.json) | `archive tags` (id 28537710): `refs/tags/archive/**` can't be moved or deleted | Live since 2 Dec 2026 |
| [release-tags.json](release-tags.json) | `release tags`: `refs/tags/v*.*.*` can't be moved or deleted; creating one stays open to `release.yml`; no bypass ([#975](https://github.com/jtouley/health-data-registry/issues/975)) | **Proposed, not applied** until the maintainer applies it |

## Commands (maintainer)

Run from a checkout of `main`. The first example of each is for `main`; for `archive tags`, use its id and file.

Compare a live ruleset with its file (no output: they match):

```bash
diff <(gh api repos/jtouley/health-data-registry/rulesets/28101621 \
         --jq '{name,target,enforcement,bypass_actors,conditions,rules}' | jq -S .) \
     <(jq -S . docs/dev/rulesets/main.json)
```

Apply a changed file to a live ruleset:

```bash
gh api -X PUT repos/jtouley/health-data-registry/rulesets/28101621 --input docs/dev/rulesets/main.json
```

Roll back, from the file as it was at an earlier commit:

```bash
git show <commit>:docs/dev/rulesets/main.json |
  gh api -X PUT repos/jtouley/health-data-registry/rulesets/28101621 --input -
```

Apply `release tags` for the first time, then add its id and date to the table:

```bash
gh api -X POST repos/jtouley/health-data-registry/rulesets --input docs/dev/rulesets/release-tags.json
```

Roll it back (the id is in the answer above, or in `gh api repos/jtouley/health-data-registry/rulesets`):

```bash
gh api -X DELETE repos/jtouley/health-data-registry/rulesets/<id>
```
