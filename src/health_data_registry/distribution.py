"""Package the workflows in helpers.py for claude.ai: the plugin, its marketplace, and the Claude Projects kit.

It also builds the tool list in README.md, docs/tools.md and CLAUDE.md (`tool_table`, `TOOL_LIST_FILES`): `make docs`
writes it between the tool-list markers, and a test checks it against the server's registry. The first install
steps in README.md and docs/setup.md (`install_steps`, `INSTALL_FILES`) are written the same way from
HDR_PUBLIC_URL, with Claude's one-click install links
(https://claude.com/docs/connectors/building/directory-vs-custom.md#custom-connector-install-link).

- plugin/ and .claude-plugin/marketplace.json are kept in git (`make docs` writes them; a test checks they match).
  The marketplace file sits at the repo root because a marketplace is the directory holding
  `.claude-plugin/marketplace.json`, and claude.ai adds a marketplace by its repository URL.
- dist/projects-kit/ is built by `make kit` (in CI, and attached to releases), never committed: the Project
  instructions to paste, the knowledge files to upload, and one upload zip per skill.

Formats follow Anthropic's docs: https://claude.com/docs/plugins/build.md (plugin folder, plugin.json, .mcp.json),
https://code.claude.com/docs/en/plugins/marketplace-reference.md (marketplace.json) and
https://claude.com/docs/skills/how-to.md (a skill zip holds the skill folder at its top level).
"""

from __future__ import annotations

import io
import json
import os
import posixpath
import re
import tomllib
import urllib.parse
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from health_data_registry import helpers
from health_data_registry.registry import labelled_caveats, load_yaml

NAME = "health-data-registry"
MARKETPLACE_PATH = ".claude-plugin/marketplace.json"
PLUGIN_DIR = "plugin"
CITATION_PATH = "CITATION.cff"
KIT_DIR = "dist/projects-kit"

# Project instructions: 16,000 characters is the documented limit for the new version of Projects
# (https://code.claude.com/docs/en/claude-projects.md, "Project instructions ... up to 16,000 characters").
# No limit is published for classic claude.ai chat Projects; this one is applied to both.
INSTRUCTIONS_LIMIT = 16_000

# 1980-01-01 is the earliest time a zip entry can hold; a fixed time keeps the zips byte-for-byte reproducible.
ZIP_TIME = (1980, 1, 1, 0, 0, 0)

DESCRIPTION = (
    "Observed public health data for infectious disease research (CDC, WHO), with source, version and method on "
    "every number, plus step-by-step research workflows for clinician-researchers."
)


@dataclass(frozen=True)
class Settings:
    version: str
    public_url: str
    repository: str
    owner: str


def settings(root: Path) -> Settings:
    """The values the plugin takes from pyproject.toml, so the version and the URL are each set in one place."""
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    return Settings(
        version=project["version"],
        public_url=data["tool"][NAME]["HDR_PUBLIC_URL"],
        repository=project["urls"]["Repository"],
        owner=project["authors"][0]["name"],
    )


def citation_file(root: Path) -> str:
    """CITATION.cff with the version being released (pyproject.toml) and its date (that version's CHANGELOG.md
    heading), which `make docs` writes so neither is set twice. A version with no heading yet keeps its date."""
    version = settings(root).version
    text = (root / CITATION_PATH).read_text(encoding="utf-8")
    text = re.sub(r"(?m)^version: .*$", f"version: {version}", text)
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    released = re.search(rf"(?m)^## \[{re.escape(version)}\] - (\d{{4}}-\d\d-\d\d)", changelog)
    return re.sub(r"(?m)^date-released: .*$", f'date-released: "{released[1]}"', text) if released else text


def _json(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def marketplace_json(s: Settings) -> dict[str, Any]:
    return {
        "name": NAME,
        "description": "The health-data-registry plugin for Claude.",
        "owner": {"name": s.owner, "url": s.repository},
        "plugins": [{"name": NAME, "source": f"./{PLUGIN_DIR}", "description": DESCRIPTION}],
    }


def plugin_json(s: Settings) -> dict[str, Any]:
    return {
        "name": NAME,
        "displayName": "Health Data Registry",
        "version": s.version,
        "description": DESCRIPTION,
        "author": {"name": s.owner, "url": s.repository},
        "homepage": s.repository,
        "repository": s.repository,
        "license": "Apache-2.0",
        "keywords": ["public-health", "infectious-disease", "surveillance", "research"],
    }


def mcp_json(s: Settings) -> dict[str, Any]:
    """Only this server: the IHME GBD and PubMed connectors are the fellow's own, named in the instructions."""
    return {"mcpServers": {NAME: {"type": "http", "url": s.public_url}}}


def plugin_readme() -> str:
    skills = "\n".join(f"- `{w.name}`: {w.description}" for w in helpers.SKILLS)
    return "\n".join(
        [
            "# Health Data Registry plugin",
            "",
            "<!-- Generated from src/health_data_registry/helpers.py by `make docs`. Do not edit by hand. -->",
            "",
            "Adds the health-data-registry connector and its research workflows to Claude. The connector answers "
            "plain questions about infectious disease with observed, population-level public data (CDC, WHO), each "
            "number with its source, version and method. Use it beside your own IHME GBD and PubMed connectors.",
            "",
            "## Use it",
            "",
            "Add the plugin, connect the connector from the plugin's Connectors tab, then start with `start-here`. "
            "The skills:",
            "",
            skills,
            "",
            "## Data",
            "",
            "The connector is read-only and reads only catalogued public sources. It sends your questions to the "
            "hosted server and stores nothing about you. Never share patient information with it.",
            "",
        ]
    )


def plugin_files(root: Path) -> dict[str, str]:
    """Every file of the plugin and its marketplace, by path from the repo root."""
    s = settings(root)
    files = {
        MARKETPLACE_PATH: _json(marketplace_json(s)),
        f"{PLUGIN_DIR}/.claude-plugin/plugin.json": _json(plugin_json(s)),
        f"{PLUGIN_DIR}/.mcp.json": _json(mcp_json(s)),
        f"{PLUGIN_DIR}/README.md": plugin_readme(),
    }
    for w in helpers.SKILLS:
        files[f"{PLUGIN_DIR}/skills/{w.name}/SKILL.md"] = helpers.portable_skill_md(w)
    return files


def project_instructions() -> str:
    """project-instructions.md: pasted into the Project's instructions; must stay under INSTRUCTIONS_LIMIT."""
    text = "\n\n".join(
        [
            helpers.PROJECT_INSTRUCTIONS_INTRO,
            helpers.LANE_RULES,
            helpers.NO_PATIENT_DATA_RULE,
            helpers.CITATION_RULE,
            helpers.ARTIFACT_RULE,
            helpers.RULES,
        ]
    )
    if len(text) > INSTRUCTIONS_LIMIT:
        raise ValueError(
            f"project instructions are {len(text)} characters; the limit is {INSTRUCTIONS_LIMIT}"
        )
    return text + "\n"


_LINK = re.compile(r"\]\((?!https?://|#|mailto:)([^)\s]+)\)")


def _absolute_links(text: str, base: str, repository: str) -> str:
    """Relative links in a repo doc point at GitHub once the file is uploaded somewhere else."""

    def fix(m: re.Match[str]) -> str:
        path, _, anchor = m.group(1).partition("#")
        url = f"{repository}/blob/main/{posixpath.normpath(posixpath.join(base, path))}"
        return f"]({url}{'#' + anchor if anchor else ''})"

    return _LINK.sub(fix, text)


def dataset_card(entry: dict[str, Any]) -> str:
    """A plain-words card for one catalog entry: what it is, what it covers, how to cite it, what to watch for."""
    years = entry["years"]
    span = f"{years['start']} to {years['end'] or 'the latest published year'}"
    licence = entry["licence"]
    lines = [
        f"# Dataset: {entry['title']}",
        "",
        f"- **Id** (for this tool's describe_dataset and get_series): `{entry['id']}`",
        f"- **Publisher:** {entry['publisher']}",
        f"- **Years:** {span}; **places:** {', '.join(entry['geography'])}; **updated:** {entry['refresh']}",
        f"- **One row:** {entry['grain']}",
        f"- **Licence:** {licence['id']} ({licence['terms_url']})",
        f"- **Source:** {entry['source']['landing_url']}; **codebook:** {entry['codebook_url']}",
        "",
        "## How to cite it",
        "",
        entry["citation"],
        "",
        "## Caveats",
        "",
        # Every caveat, each condition's own named by its condition (CatalogEntry.labelled_caveats), each once.
        *[f"- {c}" for c in labelled_caveats(entry.get("caveats", []), entry.get("condition_caveats") or {})],
    ]
    causes = (entry.get("gbd") or {}).get("causes") or []
    if causes:
        lines += ["", "## Matching GBD causes", ""]
        for c in causes:
            pathogen = f" (pathogen: {c['pathogen']})" if c.get("pathogen") else ""
            lines.append(f"- {c['condition']}: {c['cause']}{pathogen}")
    return "\n".join(lines) + "\n"


def knowledge_files(root: Path) -> dict[str, str]:
    """knowledge/*.md: Markdown only, never data files."""
    s = settings(root)
    conventions = (root / "docs/data-conventions.md").read_text(encoding="utf-8")
    files = {
        "data-conventions.md": _absolute_links(conventions, "docs", s.repository),
        "publication-outlook.md": helpers.PUBLICATION_OUTLOOK,
        "rubric.md": helpers.RUBRIC,
        "case-study-standard.md": helpers.CASE_STUDY_STANDARD,
    }
    for path in sorted((root / "catalog").glob("*.yaml")):
        entry = load_yaml(path.read_text(encoding="utf-8"))
        files[f"dataset-{entry['id']}.md"] = dataset_card(entry)
    return files


def skill_zip(w: helpers.Workflow) -> bytes:
    """The upload zip for one skill: `<name>/SKILL.md` at the top level, fixed times and order, same bytes each time."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for arcname, data in ((f"{w.name}/", None), (f"{w.name}/SKILL.md", helpers.portable_skill_md(w))):
            info = zipfile.ZipInfo(arcname, date_time=ZIP_TIME)
            info.create_system = 3  # Unix, so the permissions below are read the same everywhere
            if data is None:
                info.external_attr = (0o40755 << 16) | 0x10
                z.writestr(info, b"")
            else:
                info.external_attr = 0o100644 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, data.encode("utf-8"), compresslevel=9)
    return buf.getvalue()


def kit_files(root: Path) -> dict[str, bytes]:
    """Every file of the Projects kit, by path inside the kit folder."""
    files = {"project-instructions.md": project_instructions().encode("utf-8")}
    for name, text in knowledge_files(root).items():
        files[f"knowledge/{name}"] = text.encode("utf-8")
    for w in helpers.SKILLS:
        files[f"skills/{w.name}.zip"] = skill_zip(w)
    return files


# ------------------------------------------------------------------------------- generated tool list

TOOLS_START = "<!-- tools:start (generated by `make docs` from the server's tool registry; don't edit) -->"
TOOLS_END = "<!-- tools:end -->"
TOOL_LIST_FILES = ("README.md", "docs/tools.md", "CLAUDE.md")


def tool_table() -> str:
    """The server's registered tools, one row each, with the first sentence of the description Claude reads.

    Built with HDR_HUB=off, as the drift test builds it, so `make docs` writes the same table whatever hub the
    developer has set.
    """
    import asyncio
    from unittest import mock

    from health_data_registry.query import Engine
    from health_data_registry.registry import load_registry
    from health_data_registry.server import build_server

    with mock.patch.dict(os.environ, {"HDR_HUB": "off"}):
        reg = load_registry()
        listed = asyncio.run(
            build_server(reg, Engine(registry=reg, lake=Path("lake"), hub=None)).list_tools()
        )
    rows = ["| Tool | What it gives you |", "|---|---|"]
    for t in listed:
        text = " ".join((t.description or "").split("\n\n")[0].split())
        first = re.split(r"(?<!e\.g)(?<!i\.e)(?<=\.)\s(?=[A-Z])", text, maxsplit=1)[0]
        rows.append(f"| `{t.name}` | {first.replace('|', '/')} |")
    return "\n".join(rows)


def with_tool_table(text: str, table: str) -> str:
    """`text` with the block between the tool-list markers replaced by `table` (unchanged if it has no markers)."""
    return with_block(text, TOOLS_START, TOOLS_END, table)


def with_block(text: str, start_marker: str, end_marker: str, body: str) -> str:
    """`text` with the block between two markers replaced by `body` (unchanged if it lacks either marker)."""
    start, end = text.find(start_marker), text.find(end_marker)
    if start < 0 or end < start:
        return text
    return text[: start + len(start_marker)] + "\n\n" + body + "\n\n" + text[end:]


# ------------------------------------------------------------------------------- one-click install links

INSTALL_START = (
    "<!-- install:start (generated by `make docs` from HDR_PUBLIC_URL in pyproject.toml; don't edit) -->"
)
INSTALL_END = "<!-- install:end -->"
INSTALL_FILES = ("README.md", "docs/setup.md")
# Claude's Add custom connector dialog, prefilled from the link: one for a person, one for an organization's Owner
# (https://claude.com/docs/connectors/building/directory-vs-custom.md#custom-connector-install-link).
CONNECTORS_PAGE = "https://claude.ai/customize/connectors"
OWNER_CONNECTORS_PAGE = "https://claude.ai/admin-settings/connectors"


def install_link(public_url: str, *, owner: bool = False) -> str:
    """The link that opens Claude's Add custom connector dialog with the name and the percent-encoded URL filled in."""
    query = urllib.parse.urlencode(
        {"modal": "add-custom-connector", "connectorName": NAME, "connectorUrl": public_url},
        quote_via=urllib.parse.quote,
        safe="",
    )
    return f"{OWNER_CONNECTORS_PAGE if owner else CONNECTORS_PAGE}?{query}"


def install_steps(s: Settings) -> str:
    """Steps 1 and 2 of adding the connector: the one-click link first, then adding it by hand."""
    link, owner_link, url = install_link(s.public_url), install_link(s.public_url, owner=True), s.public_url
    return f"""1. **Add it with one click.** Click **[Add health-data-registry to Claude]({link})**.
   Claude opens its **Add custom connector** window with the name and web address filled in, and a note that they
   came from a link. Check that the address is `{url}`
   and click **Add**. If Claude asks you to sign in first, sign in and click the link again.
   You'll see health-data-registry in your list of connectors.
   <!-- screenshot: the Add custom connector window, filled in from the link -->

   On a Team or Enterprise plan where you can't add connectors yourself, send your organization's Claude owner
   this page, or this link: [Add health-data-registry for your organization]({owner_link}).
   It opens the same window in the organization's settings. Before clicking **Add**, the owner checks that the
   address is `{url}`. It adds health-data-registry for everyone, and each member then switches it on in their own
   chats.
2. **If the link didn't work, add it by hand.** Skip this step if health-data-registry is already in your list of
   connectors. In Claude, open **Customize**, then **Connectors**. On some accounts it's under **Settings**, then
   **Connectors**. Click **Add custom connector**, type the name `health-data-registry`, paste this web address
   and click **Add**:

   ```text
   {url}
   ```

   You'll see health-data-registry in your list of connectors. If you see an error, check that you pasted the whole
   address, with nothing before or after it."""
