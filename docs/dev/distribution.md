# Distribution: PyPI, npm, Claude Desktop extension, MCP Registry

How a clinician gets the server, and how each channel is built. Researched 24 Nov 2026; sources at the end.

## The channels and how they relate

PyPI is the only place the server's code is published. Every other channel is a pointer to one exact PyPI release.

| Channel | What it is | What the clinician needs | Built from |
|---|---|---|---|
| PyPI `health-data-registry` | The Python package (`health-data-registry serve`) | uv | `release.yml` |
| npm `health-data-registry` | A dependency-free Node launcher: finds uv, runs `uvx --from health-data-registry==X.Y.Z health-data-registry serve` | Node.js and uv (or `--install-uv`) | `npm/`, `npm-publish.yml` |
| `health-data-registry-X.Y.Z.mcpb` | Claude Desktop extension: the same launcher, run by Claude Desktop's built-in Node.js | Claude Desktop; uv, or tick "Install uv if missing" | `packaging/mcpb/`, `npm-publish.yml` (attached to the GitHub release) |
| MCP Registry `io.github.jtouley/health-data-registry` | Metadata only: points to the PyPI and npm packages | nothing; clients and directories read it | `packaging/server.json`, published by hand |
| Hosted URL (custom connector) | The server on the web | nothing: paste a URL in Settings → Connectors | not built yet |

Versions move together: `pyproject.toml`, `npm/package.json`, `packaging/server.json` (top level and each
package) and `packaging/mcpb/manifest.json`. `make docs` writes the same version into
`plugin/.claude-plugin/plugin.json` from `pyproject.toml`, and into `CITATION.cff` with `date-released` taken from that
version's CHANGELOG heading. `npm test` and the `test` job of `npm-publish.yml` fail
when they drift. Bump all four, run `make docs`, and put it all in the same PR as the CHANGELOG section, which `make changelog VERSION=X.Y.Z` writes from the
fragments in `changelog.d/` (and deletes them); `release.yml` reads that `## [X.Y.Z]` section for the release notes.
The same release PR says [what's new](#whats-new) for doctors.

### Releasing

A release is one version, `vX.Y.Z`, cut from a commit of main whose CI has passed.

1. **Land one release PR:** the version bump in all four files above, what `make docs` rewrites from it, the
   `## [X.Y.Z]` CHANGELOG section and [what's new](#whats-new). Merging it puts the "What's new" page online before
   the server has the new version, so cut the release as soon as main's CI passes.
2. **Cut the release,** one of two ways.
   - **Run it from GitHub (no git credentials needed).** Actions → Release → Run workflow, with "Use workflow
     from" set to `main` and `version` set to `vX.Y.Z`. This run only checks and tags. It checks that main's head
     commit passed CI on main (`verify-main-ci.yml`), that `version` looks like `v1.2.3` and equals
     `pyproject.toml`'s version, that CHANGELOG.md has its section, and that the tag doesn't exist yet. Only then
     does it create the annotated tag on that commit. A tag made with the run's own token starts no other workflow,
     so its last job starts `release.yml`, `deploy-space.yml` and `npm-publish.yml` on the new tag, and its summary
     links to each. From there everything runs exactly as for a pushed tag. A run started on any other ref fails at
     once and says so.
   - **Or push the tag yourself:** `git tag -a vX.Y.Z -m "Release vX.Y.Z" <main commit>` and
     `git push origin vX.Y.Z`. The push starts the same three workflows.
3. **After the release,** the same day. The server runs the new version once the tag's Deploy Space run has
   succeeded and [`/healthz`](https://jtouley-health-data-registry-mcp.hf.space/healthz) reports
   `"version": "X.Y.Z"`. Then ask every What's new question on the live tool, starting with the release PR's "check
   once live" list, and fix or remove what doesn't hold in a small PR.

A failed cut or release opens, or comments on, the one open issue "Release failed", and a failed Space deploy the
issue "Space deploy failed", each with a link to the run.

Either way, every release is built, signed and attested from its tag's ref. Its Sigstore identity and SLSA source
are `release.yml@refs/tags/vX.Y.Z`. No release job runs on main's ref, so the `pypi` environment can allow only
`v*.*.*` tags, as `space` and `npm` do (Settings → Environments → `pypi` → Deployment branches and tags). A cut
that fails before **create-tag** has tagged nothing, so you can fix the problem and run it again. Once the tag
exists, a failed release run is re-run from that run's own page (Re-run failed jobs), never by cutting again: a
new cut refuses an existing tag, and a release is never re-tagged.

### What's new

The website's "What's new" page lists `news` from [docs/site.yaml](../site.yaml), and the start page names the first
entry. Each release adds its entries, or a reason under `nothing_new`; `tests/test_site.py` fails without either.
Before the release PR opens:

1. **Draft.** Turn the version's changelog fragments (the `## [X.Y.Z]` section once `make changelog` has run) into
   two to six entries a doctor would notice, in plain words; leave out developer-only changes. The comment above
   `news` gives the fields. Run `make docs`.
2. **Check** every claim, and ask every `ask`, through the release branch's own server, which reads the public hub
   release when the lake is empty (no model or key; set no other `HDR_` variable). Give the tool and arguments Claude
   would pick. To list the tools and their arguments, replace `call` and everything after it with `tools`.

   ```bash
   uv sync
   T=$(mktemp -d)
   HDR_LAKE="$T/lake" HDR_CACHE="$T/cache" uv run python -m eval.mcp_harness --server-dir . --log "$T/calls.jsonl" \
     call get_series '{"condition": "CLABSI SIR", "locations": ["Michigan", "Ohio"], "year_start": 2024, "year_end": 2024}'
   ```

   Correct or drop a claim only when an answer contradicts it. The branch's server can't read a source with a
   `private_store` in the catalog (PubMed case reports, meeting abstracts, the Michigan and Detroit dashboards), or
   data no hub release holds yet. Check those claims against the source's contract and the publisher's own page or
   the present live tool, and list them under "check once live" in the release PR's body.
3. **Read.** Two fresh readers (people or subagents) who didn't write the entries look at the branch: one reads
   them cold, as a doctor; one judges the page's look by the
   [site-design](../../.claude/skills/site-design/SKILL.md) criteria. Their notes go to whoever drafts, not onto the
   PR, which keeps its one `/code-review`.
4. **Approval.** Whoever prepares the release asks the maintainer to merge the release PR, with each entry's final
   `title`, `text` and `ask` in the request. It merges only once the maintainer approves.

### The launcher (`npm/lib/launcher.js`)

- Looks for `uv` on `PATH`, then in `$UV_INSTALL_DIR`, `$XDG_BIN_HOME`, `~/.local/bin` (the official installer's
  default), `~/.cargo/bin`, Homebrew (`/opt/homebrew/bin`, `/usr/local/bin`) and, on Windows, the WinGet links
  folder. Claude Desktop starts servers with a short `PATH`, so the fixed folders matter.
- If uv is missing it prints plain-words steps to stderr and exits 1. Only with `--install-uv` or
  `HDR_INSTALL_UV=1` does it run Astral's installer: `https://astral.sh/uv/install.sh` (redirects are followed
  only within `astral.sh`) or `irm https://astral.sh/uv/install.ps1 | iex` on Windows.
- Runs `uvx --no-config --default-index https://pypi.org/simple --python 3.13 --from health-data-registry==X.Y.Z
  health-data-registry serve` (or `uv tool run ...` when only `uv` is found), with stdio inherited and the
  environment passed through, except uv settings that would change the package index or Python mirror
  (`UV_INDEX*`, `UV_EXTRA_INDEX_URL`, `UV_FIND_LINKS`, `UV_PYTHON_INSTALL_MIRROR`). `--no-config` ignores
  `uv.toml` for the same reason. Arguments after the launcher's own flags replace `serve` (for example
  `npx -y health-data-registry refresh --all`).
- Writes nothing to stdout itself: stdout is the MCP channel. Nothing runs at `npm install`.
- What uv itself downloads: the package and its dependencies from PyPI, and, when no Python 3.13 is on the
  computer, a managed Python build from Astral's python-build-standalone releases.

Run its tests with `cd npm && npm test`.

### The Claude Desktop extension (`packaging/mcpb/manifest.json`)

An `.mcpb` is a zip with a `manifest.json` that Claude Desktop installs on double-click. Ours is a `node` type
bundle: Claude Desktop ships its own Node.js, so the clinician installs no runtime for the launcher. Its settings
screen offers "Install uv if missing" (off by default; it sets `HDR_INSTALL_UV`) and a data folder (`HDR_LAKE`,
default `~/health-data`). The `npm-publish.yml` `mcpb` job stages the manifest with `npm/bin`, `npm/lib` and
`npm/package.json` under `server/` and packs it with `@anthropic-ai/mcpb@2.1.2`. To build one locally:

```bash
mkdir -p build/mcpb/server
cp packaging/mcpb/manifest.json LICENSE NOTICE build/mcpb/
cp -R npm/bin npm/lib npm/package.json build/mcpb/server/
npx --yes @anthropic-ai/mcpb@2.1.2 pack build/mcpb health-data-registry.mcpb
```

Why not the `uv` bundle type: manifest 0.4 adds `server.type: "uv"`, where the host installs Python and the
dependencies from a bundled `pyproject.toml`. It is marked experimental and Claude's own MCPB page still
recommends Node.js, so we use the Node launcher and revisit once `uv` bundles are documented as supported in
Claude Desktop. The Claude directory no longer accepts `.mcpb` submissions, so the file is distributed from the
GitHub release.

### The MCP Registry (`packaging/server.json`)

The registry holds metadata, not code. It checks ownership of each package it lists:

- npm: `mcpName` in `npm/package.json` must equal the `name` in `server.json` (`io.github.jtouley/health-data-registry`).
- PyPI: the package README (the PyPI description) must contain `mcp-name: io.github.jtouley/health-data-registry`,
  which may sit in an HTML comment. The root README.md has it, below the title, from 0.1.0 on:
  `<!-- mcp-name: io.github.jtouley/health-data-registry -->`.
- The `io.github.jtouley/` namespace is proved by logging in with GitHub as `jtouley`.

`description` is at most 100 characters (schema `2025-12-11`).

## The plugin and the Claude Projects kit

Both are generated from the workflow records in `src/health_data_registry/helpers.py` by
`src/health_data_registry/distribution.py`; edit the words in `helpers.py` only.

- **Plugin** (`plugin/`, kept in git, written by `make docs`). `plugin/.claude-plugin/plugin.json` takes its version
  from `pyproject.toml`; `plugin/skills/<name>/SKILL.md` holds one skill per workflow, with only the Agent Skills
  frontmatter fields (`name`, `description`) so it loads in chat; `plugin/.mcp.json` lists one `http` server, this
  one, at `HDR_PUBLIC_URL` under `[tool.health-data-registry]` in `pyproject.toml`. That URL is the hosted
  server, `https://jtouley-health-data-registry-mcp.hf.space/mcp`; if it moves, change it there and run `make docs`. The IHME GBD and PubMed
  connectors are the fellow's own and are not in the plugin.
- **Marketplace** (`.claude-plugin/marketplace.json` at the repo root). A marketplace is the directory that holds
  that file, and claude.ai adds one by repository URL (**Customize > Plugins > Add > Add marketplace**), so it has
  to sit at the root. Its one entry points at `./plugin`.
- **Projects kit** (`dist/projects-kit/`, never committed; `make kit` builds it, CI uploads it as the
  `projects-kit` artifact and each release attaches it as a zip). It holds `project-instructions.md` (to paste into
  the Project's instructions; checked against a 16,000-character limit), `knowledge/*.md` (data conventions, the
  publication-outlook method, the rubric, the case-report standard and one card per catalog entry: Markdown only,
  never data files) and `skills/<name>.zip` (one upload per skill, the skill folder at the top level, with fixed
  timestamps so the bytes are the same on every build).

`tests/test_distribution.py` fails when a generated file drifts, a manifest has a field Anthropic's docs don't
list, a zip's layout or bytes change, or the instructions grow past the limit. Formats follow
[Plugin structure and testing](https://claude.com/docs/plugins/build.md), the
[marketplace reference](https://code.claude.com/docs/en/plugins/marketplace-reference.md) and
[Create custom skills](https://claude.com/docs/skills/how-to.md#package-your-skill). The 16,000-character limit is
documented for the [new version of Projects](https://code.claude.com/docs/en/claude-projects.md); no limit is
published for classic chat Projects, so it is applied to both until one is.

## Owner steps

Do these in order. They are settings and accounts; the publishing itself is in the workflows.

1. **PyPI first.** Configure the PyPI trusted publisher for `release.yml` (environment `pypi`), then release `vX.Y.Z`
   ([Releasing](#releasing)). The
   npm job waits up to 40 minutes for that version on PyPI and fails rather than ship a launcher that cannot start.
2. **npm account.** Create an npm account for the GitHub owner (or an npm org) with two-factor authentication on.
   The unscoped name `health-data-registry` and the scope `@jtouley/health-data-registry` were both free on
   24 Nov 2026 (`https://registry.npmjs.org/<name>` returned 404); we use the unscoped name so the command is
   `npx -y health-data-registry`.
3. **Trusted publisher on npm.** npmjs.com → package → Settings → Trusted publishing → GitHub Actions: organisation or
   user `jtouley`, repository `health-data-registry`, workflow `npm-publish.yml`, environment `npm`. Under Publishing
   access, require two-factor authentication and disallow tokens. The `npm` environment allows only `v*` tags (a
   required reviewer can be added). Done: v0.1.2 published this way, and the workflow has no token path any more
   (#1036). The first publish used a short-lived token, since npm attaches a trusted publisher only to a package
   that exists; its secret is deleted.
4. **Later releases** go through `npm-publish.yml`: trusted publishing needs npm 11.5.1+ (Node 24 has it) and
   `id-token: write`, which only the `npm` job has. `--provenance` is explicit; npm adds it by default for
   trusted publishing from a public repository.
5. **MCP Registry.** After both packages are live: install `mcp-publisher` from the
   [registry releases](https://github.com/modelcontextprotocol/registry/releases), then from `packaging/`:
   `mcp-publisher login github` and `mcp-publisher publish`. Bump `server.json` with every release.
6. **Hosted URL.** When the hosted server exists, add a `remotes` entry (`streamable-http`, its URL) to
   `server.json` and make the custom connector the README's main path.

## Sources

- Claude: [Build a desktop extension with MCPB](https://claude.com/docs/connectors/building/mcpb.md),
  [Getting started with local MCP servers on Claude Desktop](https://support.claude.com/en/articles/10949351-getting-started-with-local-mcp-servers-on-claude-desktop),
  [Custom connectors using remote MCP](https://support.claude.com/en/articles/11175166-getting-started-with-custom-connectors-using-remote-mcp)
- MCPB: [MANIFEST.md](https://github.com/modelcontextprotocol/mcpb/blob/main/MANIFEST.md),
  [hello-world-uv example](https://github.com/modelcontextprotocol/mcpb/tree/main/examples/hello-world-uv)
- MCP Registry: [package types and verification](https://github.com/modelcontextprotocol/registry/blob/main/docs/modelcontextprotocol-io/package-types.mdx),
  [server.json reference](https://github.com/modelcontextprotocol/registry/blob/main/docs/reference/server-json/generic-server-json.md),
  [schema 2025-12-11](https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json)
- npm: [Trusted publishing](https://docs.npmjs.com/trusted-publishers), [npm trust](https://docs.npmjs.com/cli/v11/commands/npm-trust)
- uv: [installation](https://docs.astral.sh/uv/getting-started/installation/)
