"""export-public: publish the redistributable sources to the open health data hub, and list the rest.

Adapted from the author's earlier MIT-licensed work (see NOTICE): one commit per export with a
manifest.json beside the licence text, holding the release id and run date, the contract and data licence, and
each file's sha256 and row count; the commit is tagged release-<run date> so a study can pin the week it used.
A tag is never moved or deleted: a correction for the same run date is a new release
id under release-<run date>.2 (.3, ...), and CHANGELOG.md names the release it supersedes.

Destinations: hf://datasets/<org>/<name> (staged in build/hub, then one commit), or a local directory.

Layout of a release (the same in a directory and on the Hub):

    README.md                      the hub card: every source, hosted or listed, one config per hosted table
    manifest.json                  the release: id, run date, product, every source and every file's sha256
    CHANGELOG.md                   one entry per release, newest first; a correction names what it supersedes
    build.json                     the build manifest of the transform build that passed the release gate
                                   (build_manifest.py): every snapshot, raw sha256, contract, code commit and
                                   engine version it read, and the gate's verdict; manifest.json and each
                                   source's manifest name its build id and sha256 (hub uploads always carry one)
    <source>/README.md             the dataset card, in plain clinical words, with its YAML header
    <source>/manifest.json         this source's part of the release manifest, with a `quality` section: the
                                   weekly build's data tests (test, what it checks in plain words,
                                   pass/warn/fail, rows affected); empty until the dbt build lands
    <source>/LICENSE.md            the publisher's terms, as recorded in licenses/ (hosted sources only)
    <source>/data/<source>.parquet the snapshot's table, byte for byte (hosted sources only)
    <source>/contract.odcs.yaml    the exact contract text the release was built with, whose sha256 is the
                                   manifest's contract.sha256 (hosted sources only; hub.py reads it)
    publish-checklist.md           the manual check of sampled numbers (never uploaded)

Only sources whose catalog entry says `hosting: public` get data files (and `hosting: public` needs a licence
that allows redistribution). The rest are listed, not hosted: a card saying where the data live, their terms
and citation, and how the MCP server answers about them without publishing a copy
(share-alike terms would attach to anything derived). check_release refuses data files staged for any source
that isn't `hosting: public`.

Every `hosting: public` source gets data files, whether or not it has passed the go-live checks (golive.py, hard
rule 17; ADR 0024 made them a qualification, not a gate). Its manifest is stamped (`golive`) with whether it passed
and, if not, what it still needs. A source a maintainer kept until it passes (control_plane/golive.yaml,
`grandfathered`) is carried forward byte for byte from the release it was kept from: the same data file, card,
licence text and source manifest, with its old contract version, so every server that read it before reads it
still.

The weekly job fetches into an empty lake, so a publisher serving a cut-off table is noticed here: a hosted
source with far fewer rows than in the last published release says so in that release's snapshot notes, which
every answer shows (row_drop_since). It never stops a release, and the lake's own manifest is left as it was.

Every export runs the pre-publish checks first and writes nothing to the Hub if one fails.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import shutil
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import duckdb
import yaml

from health_data_registry import golive
from health_data_registry.adapters.doi_abstracts import plain
from health_data_registry.build_manifest import (
    MANIFEST_FILE as BUILD_FILE,
)
from health_data_registry.build_manifest import (
    BuildManifestError,
    build_dir,
    latest_build,
    read_manifest,
    snapshot_problems,
)
from health_data_registry.product import Port, load_ports
from health_data_registry.quality import blocked_message, expected_ids
from health_data_registry.registry import Dataset, Registry, load_yaml, standing_notes
from health_data_registry.sql_quoting import quote_ident
from health_data_registry.store import (
    SNAPSHOT_FILES,
    Manifest,
    judge_snapshot,
    latest_snapshot,
    row_drop_note,
    sha256_file,
)

HF_PREFIX = "hf://datasets/"
STAGING = Path("build") / "hub"
LICENCE_FILE = "LICENSE.md"
CONTRACT_FILE = "contract.odcs.yaml"
CHECKLIST = "publish-checklist.md"
# Written into every staging directory export-public creates: only a directory carrying it is ever emptied.
STAGING_MARK = ".health-data-registry-staging"
SAMPLE_ROWS = 5
_RUN_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# The Hub tag for each infectious-disease area (catalog id_areas), one collection per area.
AREA_TAGS = {
    "hiv": "hiv",
    "stis": "sexually-transmitted-infections",
    "hepatitis": "hepatitis",
    "tb": "tuberculosis",
    "hais_amr": "healthcare-associated-infections-and-amr",
    "respiratory": "respiratory-infections",
    "vaccine_preventable": "vaccine-preventable-diseases",
    "enteric": "enteric-infections",
    "vector_borne": "vector-borne-diseases",
}


class PublishCheckFailed(ValueError):
    """A pre-publish check failed; the message lists every problem in plain words."""


@dataclass
class Release:
    release_id: str
    run_date: str
    dest: str
    local: Path
    hosted: list[str] = field(default_factory=list)
    listed: list[str] = field(default_factory=list)
    # Hosted sources carried forward unchanged from an earlier release (kept until they pass the go-live checks).
    carried: list[str] = field(default_factory=list)
    # Hosted sources that haven't passed the go-live checks yet, with what each still needs (served all the same).
    pending: dict[str, list[str]] = field(default_factory=dict)
    # Sources that haven't passed and had no usable lake copy this week: listed, with why (unpublishable).
    not_published: dict[str, str] = field(default_factory=dict)
    tag: str | None = None
    unchanged: bool = False  # the identical release was already published under `tag`; nothing was uploaded

    def summary(self) -> list[str]:
        out = [f"release {self.release_id} (run {self.run_date}) written to {self.dest}"]
        out += [f"hosted {s}" + (" (carried forward unchanged; not yet passed the gate)" if s in self.carried else "")
                for s in self.hosted]  # fmt: skip
        out += [f"checks not passed yet {s}: {'; '.join(why)}" for s, why in self.pending.items()]
        out += [f"not published this week {s}: {why}" for s, why in self.not_published.items()]
        out += [f"listed {s} (no data files; read live from the publisher)" for s in self.listed]
        out.append(f"manual check before announcing: {self.local / CHECKLIST}")
        if self.unchanged:
            out.append(f"already published as {self.tag}; nothing uploaded")
        elif self.tag:
            out.append(f"tagged {self.tag}")
        return out


# ------------------------------------------------------------------------------------------------ helpers


def hf_repo_id(url: str) -> str:
    """`hf://datasets/<owner>/<name>[@rev][/path]` -> `<owner>/<name>`."""
    repo = "/".join(url.removeprefix(HF_PREFIX).split("@")[0].strip("/").split("/")[:2])
    if not url.startswith(HF_PREFIX) or repo.count("/") != 1 or not all(repo.split("/")):
        raise ValueError(f"{url!r} is not hf://datasets/<org>/<name>")
    return repo


def release_tag(run_date: str) -> str:
    return f"release-{run_date}"


def release_id(run_date: str, snapshot_ids: Iterable[str]) -> str:
    """The run date plus a short hash of the snapshots in it: the same inputs always give the same id."""
    digest = hashlib.sha256("\n".join(sorted(snapshot_ids)).encode()).hexdigest()[:12]
    return f"{run_date}-{digest}"


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def citation(ds: Dataset, manifest: Manifest | None) -> str:
    """The publisher's citation, with the access date filled in from the snapshot."""
    when = manifest.retrieved_at[:10] if manifest else "the date you downloaded it"
    return ds.entry.citation.replace("<retrieved_at>", when)


def tags(ds: Dataset) -> list[str]:
    """Card tags: ID area, condition, geography and publisher."""
    e = ds.entry
    out = [*(slug(r) for r in e.research_areas), *(AREA_TAGS[a] for a in e.id_areas)]
    out += [slug(s.label) for s in ds.semantic.series]
    out += [slug(c.cause) for c in e.gbd.causes]
    out += [f"geography-{slug(g)}" for g in e.geography]
    if e.country:
        out.append(f"country-{slug(e.country)}")
    out.append(f"publisher-{slug(e.agency)}")
    return list(dict.fromkeys(t for t in out if t))


def _front_matter(header: dict[str, Any]) -> str:
    return "---\n" + yaml.safe_dump(header, sort_keys=False, allow_unicode=True, width=100) + "---\n"


def read_front_matter(card: str) -> dict[str, Any]:
    if not card.startswith("---\n"):
        return {}
    end = card.index("\n---\n", 4)
    return dict(load_yaml(card[4:end]) or {})


def data_path(dataset_id: str) -> str:
    return f"{dataset_id}/data/{dataset_id}.parquet"


def _years(ds: Dataset) -> str:
    y = ds.entry.years
    return f"{y.start} to {y.end}" if y.end else f"{y.start} onward"


# ------------------------------------------------------------------------------------------------ cards


def _case_definitions(ds: Dataset) -> list[str]:
    out = []
    for s in ds.semantic.series:
        status = f"; case status: {s.case_status}" if s.case_status else ""
        definition = s.case_definition or "not yet recorded in the contract; see the publisher's codebook"
        out.append(f"- **{s.label}** ({s.measure}): {definition}{status}")
    if not out:
        out.append(
            f"- Not recorded in the contract yet; see the publisher's codebook: {ds.entry.codebook_url}"
        )
    return out


def _suppression(ds: Dataset) -> list[str]:
    lines = [
        "Cells the publisher suppressed or marked missing are empty (null) here, exactly as published. They are "
        "never filled in, back-calculated or set to zero, so an empty cell is not a zero."
    ]
    coded = [c for c in ds.contract.columns if c.missing_codes]
    if coded:
        lines.append("")
        lines += [
            f"- `{c.name}`: the publisher's codes {', '.join(repr(m) for m in c.missing_codes)} read as empty"
            for c in coded
        ]
    flags = [c for c in ds.contract.columns if c.flag_for]
    if flags:
        lines.append("")
        lines += [
            f"- `{c.name}` keeps the publisher's flag for `{c.flag_for}` (why a value is missing)"
            for c in flags
        ]
    return lines


def _caveats(ds: Dataset) -> list[str]:
    out = [f"- {c}" for c in ds.entry.labelled_caveats()]
    out += [f"- {n}" for n in standing_notes(ds)]
    out += [f"- Not yet confirmed: {q}" for q in ds.contract.open_questions]
    return out


# Claude's per-file upload limit for project knowledge, as we understand it; not verified against current
# Claude documentation, so the card says so.
CLAUDE_FILE_LIMIT_NOTE = (
    "Claude limits the size of each file you attach (about 30 MB per file when this was written; unverified, "
    "so check Claude's help pages for the current limit)."
)


def not_hosted_reason(ds: Dataset, *, skipped: bool = False) -> str:
    """Why a listed source has no data files in the open release, in plain words."""
    if skipped:
        return "this release has no checked copy of it to publish; it is published again once it has one"
    if not ds.entry.licence.redistribution:
        return f"{ds.entry.publisher}'s terms don't allow us to share a copy"
    return "it stays private until a maintainer's reviewed catalog change makes it public"


def _server_answers(ds: Dataset, *, skipped: bool) -> str:
    """How the MCP server answers about a source the open release holds no data for (ADR 0009's note)."""
    server = "The health-data-registry MCP server"
    if skipped:
        return (
            f"{server} can't answer from this release, because it holds no data for this source. It can again once "
            "a release includes it."
        )
    if ds.entry.tier == "live":
        return (
            f"{server} answers from the registry's private saved copy where there is one, and otherwise reads it "
            "live from the publisher. Each answer says when the data was read. It keeps no raw file from the "
            "publisher and publishes no copy."
        )
    if ds.entry.models_in_memory:
        return (
            f"{server} answers from the project's private copy of it; where that copy can't answer, it may read "
            "the publisher instead. It publishes no copy."
        )
    return f"{server} answers only from the project's private copy of it, and publishes no copy."


def add_to_claude(
    ds: Dataset, *, hub_url: str | None, tag: str | None, size_bytes: int | None = None, skipped: bool = False
) -> list[str]:
    """Plain-words routes for adding a source to a Claude project: plugin, MCP server, or a file by hand."""
    if skipped or not ds.entry.hosted:
        server = (
            "- MCP server: this release has no data for this source, so a server reading it can't answer until a "
            "release includes it."
            if skipped
            else "- MCP server: add health-data-registry to Claude and ask about this source. Every answer carries "
            "the publisher's terms."
        )
        return [
            f"This source is listed, not hosted: {not_hosted_reason(ds, skipped=skipped)}.",
            server,
            f"- By hand: download it from the publisher ({ds.entry.source.landing_url}) and attach it to your "
            "Claude project, following the publisher's terms. " + CLAUDE_FILE_LIMIT_NOTE,
        ]
    pinned = f"{hub_url}@{tag}" if hub_url and tag else (hub_url or "the open data hub")
    path = data_path(ds.id)
    size = f" The file is {size_bytes / 1024**2:.1f} MB." if size_bytes is not None else ""
    to_csv = f"`COPY (SELECT * FROM '{path.rsplit('/', 1)[1]}') TO '{ds.id}.csv';`"  # noqa: S608 - instructions
    return [
        "- Plugin (coming): the clinician template will ship as a Claude Code plugin from a marketplace; "
        "installing it adds this server and its helpers in one step.",
        f"- MCP server: add health-data-registry to Claude. It reads this dataset from {pinned}, so nothing "
        "needs downloading by you, and every answer names the release it came from.",
        f"- By hand: download `{path}` from that release and attach it to your Claude project as a file. Claude "
        "reads CSV more easily than Parquet; to make one, run in DuckDB: "
        f"{to_csv}.{size} "
        + CLAUDE_FILE_LIMIT_NOTE
        + " A file too large to attach is a sign to use the MCP server instead.",
    ]


def _hosted_copy(ds: Dataset) -> str:
    """What a hosted table is a copy of: the publisher's table, or (catalog copy_of) another body's copy of it."""
    c = ds.entry.copy_of
    return (
        f"Hosted copy of the publisher's table as {c.holder} holds it"
        if c
        else "Hosted copy of the publisher's table"
    )


def _copy_statement(ds: Dataset) -> list[str]:
    """For a source read from another body's copy (ADR 0002's exception): the card says so, as every answer does,
    since someone who downloads the files gets no server note."""
    c = ds.entry.copy_of
    return [f"**Read from a copy:** {c.statement(ds.entry.agency)}", ""] if c else []


def hosted_card(
    ds: Dataset,
    manifest: Manifest,
    *,
    release: str,
    run_date: str,
    rows: int,
    sha: str,
    repo: str | None,
    tag: str | None = None,
    size: int | None = None,
) -> str:
    e = ds.entry
    path = data_path(ds.id)
    header = {
        "pretty_name": e.title,
        "license": "other",
        "license_name": e.licence.id,
        "license_link": e.licence.terms_url,
        "tags": tags(ds),
        "configs": [{"config_name": ds.id, "data_files": [{"split": "train", "path": path}]}],
    }
    where = f"hf://datasets/{repo}/{path}" if repo else path
    cols = ["| Column | What it means | Unit |", "|---|---|---|"]
    cols += [f"| `{c.name}` | {c.description} | {c.unit or ''} |" for c in ds.contract.columns]
    body = [
        f"# {e.title}",
        "",
        f"{e.publisher}. {_hosted_copy(ds)}, release `{release}` (run {run_date}), fetched "
        f"{manifest.retrieved_at[:10]} from [{e.source.landing_url}]({e.source.landing_url}).",
        "",
        *_copy_statement(ds),
        "## What one row is",
        "",
        e.grain,
        "",
        "## Case definition",
        "",
        *_case_definitions(ds),
        "",
        "## Years and geography",
        "",
        f"Years {_years(ds)}. Geography: {', '.join(e.geography)}"
        + (f" ({e.country})." if e.country else "."),
        "",
        "## Suppression and missing values",
        "",
        *_suppression(ds),
        "",
        "## Caveats",
        "",
        *_caveats(ds),
        "",
        "## Columns",
        "",
        *cols,
        "",
        "## Licence and how to cite",
        "",
        f"Licence: {e.licence.id} ([terms]({e.licence.terms_url})); the text is in `{LICENCE_FILE}` beside the data.",
        "",
        f"Cite as: {citation(ds, manifest)}",
        "",
        "## Files",
        "",
        "| File | Rows | sha256 |",
        "|---|---|---|",
        f"| `{path}` | {rows} | `{sha}` |",
        "",
        "## Use it",
        "",
        "```sql",
        "-- DuckDB, no download step",
        f"select * from '{where}' limit 10;",  # noqa: S608 - documentation text, never run
        "```",
        "",
        f"Pin this release with `@{tag or release_tag(run_date)}` after the dataset id. Contract `{ds.contract.id}` "
        f"version {ds.contract.version}; the codebook is at {e.codebook_url}.",
        "",
        "## Add it to a Claude project",
        "",
        *add_to_claude(
            ds,
            hub_url=f"hf://datasets/{repo}" if repo else None,
            tag=tag or release_tag(run_date),
            size_bytes=size,
        ),
        "",
    ]
    return _front_matter(header) + "\n" + "\n".join(body)


def listed_card(ds: Dataset, *, release: str, run_date: str, skipped: bool = False) -> str:
    e = ds.entry
    header = {
        "pretty_name": f"{e.title} (listed, not hosted)",
        "license": "other",
        "license_name": e.licence.id,
        "license_link": e.licence.terms_url,
        "tags": [*tags(ds), "listed-not-hosted"],
    }
    body = [
        f"# {e.title} (listed, not hosted)",
        "",
        f"{e.publisher}. This dataset is listed in release `{release}` (run {run_date}) but its data are not "
        f"hosted here: {not_hosted_reason(ds, skipped=skipped)}.",
        "",
        *_copy_statement(ds),
        "## Where the data live",
        "",
        f"- Publisher's page: {e.source.landing_url}",
        f"- Data service: {e.source.api_url}",
        f"- Codebook: {e.codebook_url}",
        "",
        "## Terms",
        "",
        f"{e.licence.id}: {e.licence.terms_url}. Follow these terms whenever you use or share the numbers.",
        "",
        "## How to get the data",
        "",
        f"{_server_answers(ds, skipped=skipped)} Nothing is downloaded from this hub.",
        "",
        "## Add it to a Claude project",
        "",
        *add_to_claude(ds, hub_url=None, tag=None, skipped=skipped),
        "",
        "## What one row is",
        "",
        e.grain,
        "",
        "## Case definition",
        "",
        *_case_definitions(ds),
        "",
        "## Years and geography",
        "",
        f"Years {_years(ds)}. Geography: {', '.join(e.geography)}.",
        "",
        "## Caveats",
        "",
        *_caveats(ds),
        "",
        "## How to cite",
        "",
        f"Cite as: {citation(ds, None)}",
        "",
    ]
    return _front_matter(header) + "\n" + "\n".join(body)


def _build_problems(release: Mapping[str, Any], out: Path) -> list[str]:
    """The staged build.json is the one manifest.json names, intact, and it passed the gate."""
    ref = release["build"]
    path = out / BUILD_FILE
    if not path.is_file() or sha256_file(path) != ref["sha256"]:
        return ["build.json does not match its sha256 in manifest.json"]
    try:
        manifest = read_manifest(path)
    except BuildManifestError as e:
        return [str(e)]
    problems = []
    if manifest["build_id"] != ref["build_id"]:
        problems.append(
            f"build.json is build {manifest['build_id']}, not {ref['build_id']} as manifest.json says"
        )
    if manifest["verdict"]["status"] != "pass":
        problems.append(f"build {manifest['build_id']} did not pass the release gate")
    return problems


def build_for(registry: Registry, lake: Path, build: str | None, *, required: bool) -> Path | None:
    """The build manifest a release carries: `build` (a build id), else for a hub upload (`required`) builds/LATEST,
    the last build that passed the gate; a hub upload without one is refused. Refused unless it passed and read
    exactly the snapshots the release publishes. Returns its path, or None for a local export not given one."""
    try:
        if build is not None:
            path = build_dir(lake, build) / BUILD_FILE
            manifest = read_manifest(path)
        elif not required:
            return None
        else:
            found = latest_build(lake)
            if found is None:
                raise PublishCheckFailed(
                    "no build has passed the release gate in this lake, so nothing ties the release to a checked "
                    "build; run `health-data-registry pin-build`, `dbt build` and `health-data-registry gate` first"
                )
            path, manifest = found
    except BuildManifestError as e:
        raise PublishCheckFailed(f"the build manifest can't be used: {e}") from e
    if manifest["verdict"]["status"] != "pass":
        raise PublishCheckFailed(
            f"build {manifest['build_id']} did not pass the release gate ({manifest['verdict']['reason']})"
        )
    snaps = {ds_id: m for ds_id, (_, m) in lake_snapshots(registry, lake).items()}
    problems = snapshot_problems(manifest, snaps)
    if problems:
        raise PublishCheckFailed(
            "the release would not publish what the build that passed the gate read: "
            + "; ".join(problems)
            + ". Run the transform and the gate again on this lake."
        )
    return path


def hub_card(registry: Registry, release: dict[str, Any], repo: str | None) -> str:
    hosted = [registry.get(s) for s, v in release["sources"].items() if v["hosted"]]
    listed = [registry.get(s) for s, v in release["sources"].items() if not v["hosted"]]
    all_tags: list[str] = []
    for ds in [*hosted, *listed]:
        all_tags += tags(ds)
    header = {
        "pretty_name": "Open health data hub",
        "license": "other",
        "license_name": "per-source",
        "license_link": "https://github.com/jtouley/health-data-registry/blob/main/licenses/README.md",
        "tags": list(dict.fromkeys(all_tags)),
        "configs": [
            {"config_name": ds.id, "data_files": [{"split": "train", "path": data_path(ds.id)}]}
            for ds in hosted
        ],
    }
    rows = ["| Source | Publisher | Years | Here |", "|---|---|---|---|"]
    rows += [
        f"| [{d.entry.title}]({d.id}/README.md) | {d.entry.agency} | {_years(d)} | hosted |" for d in hosted
    ]
    rows += [
        f"| [{d.entry.title}]({d.id}/README.md) | {d.entry.agency} | {_years(d)} | listed, not hosted |"
        for d in listed
    ]
    body = [
        "# Open health data hub",
        "",
        "Public, population-level infectious disease data from CDC, WHO and other publishers, each table with its "
        "publisher's citation, terms and a plain-words card. Built by "
        "[health-data-registry](https://github.com/jtouley/health-data-registry).",
        "",
        f"Release `{release['release_id']}` (run {release['run_date']}). Pin it with "
        f"`@{release['tag']}`. `manifest.json` lists every file's sha256 and row count."
        + (
            f" Built by `{release['build']['build_id']}`: `build.json` names every snapshot, contract, code "
            "commit and engine version the build read, and the quality gate's verdict."
            if release.get("build")
            else ""
        ),
        "",
        *rows,
        "",
        "Listed sources have a card but no data files: either their terms do not allow redistribution, so the "
        "project publishes no copy of them, or a maintainer has not yet made them public. Each source's card says "
        "how the MCP server answers questions about that source.",
        "",
        "Empty cells are suppressed or missing as the publisher published them; they are never zeros.",
        "",
    ]
    return _front_matter(header) + "\n" + "\n".join(body)


# ------------------------------------------------------------------------------------------------ releases


@dataclass(frozen=True)
class ReleasePlan:
    """The immutable tag a new release gets, and the release it corrects (if any).

    Published tags are never moved or deleted. The first release of a run date is tagged release-<run date>; a
    correction of the same run date gets release-<run date>.2, .3 and so on, and names the release it supersedes.
    """

    tag: str
    supersedes: str | None = None  # the release id corrected
    supersedes_tag: str | None = None
    already_published: str | None = None  # the tag of an identical, already published release
    changelog: str = ""  # the hub's CHANGELOG.md so far


def tag_order(tag: str) -> int:
    return int(tag.rpartition(".")[2]) if "." in tag.removeprefix("release-") else 1


def plan_release(
    run_date: str, rid: str, published: dict[str, str | None], changelog: str = ""
) -> ReleasePlan:
    """Pick the tag for release `rid` given the tags already published for this run date (tag -> release id)."""
    base = release_tag(run_date)
    same_day = {
        t: r for t, r in published.items() if t == base or re.fullmatch(re.escape(base) + r"\.\d+", t)
    }
    for t, r in same_day.items():
        if r == rid:
            return ReleasePlan(tag=t, already_published=t, changelog=changelog)
    if not same_day:
        return ReleasePlan(tag=base, changelog=changelog)
    newest = max(same_day, key=tag_order)
    return ReleasePlan(
        tag=f"{base}.{tag_order(newest) + 1}",
        supersedes=same_day[newest],
        supersedes_tag=newest,
        changelog=changelog,
    )


def changelog_entry(release: dict[str, Any]) -> str:
    hosted = [s for s, v in release["sources"].items() if v["hosted"]]
    listed = [s for s, v in release["sources"].items() if not v["hosted"]]
    lines = [f"## {release['tag']}: release {release['release_id']} (run {release['run_date']})", ""]
    if release.get("supersedes"):
        lines.append(
            f"- Correction: supersedes release {release['supersedes']} ({release['supersedes_tag']}), which "
            "stays published unchanged."
        )
    lines += [
        f"- Hosted: {', '.join(hosted) or 'none'}",
        f"- Listed, not hosted: {', '.join(listed) or 'none'}",
    ]
    return "\n".join(lines) + "\n"


def published_releases(api: Any, repo_id: str) -> tuple[dict[str, str | None], str]:
    """The hub's release tags with the release id each points at, and its CHANGELOG.md (empty for a new hub)."""
    from huggingface_hub.errors import EntryNotFoundError, RepositoryNotFoundError

    try:
        tags = [t.name for t in api.list_repo_refs(repo_id, repo_type="dataset").tags]
    except RepositoryNotFoundError:
        return {}, ""
    found = {t: _tagged_release(api, repo_id, t) for t in tags if t.startswith("release-")}
    try:
        path = api.hf_hub_download(repo_id, "CHANGELOG.md", repo_type="dataset")
        changelog = Path(path).read_text(encoding="utf-8")
    except EntryNotFoundError:
        changelog = ""
    return found, changelog


def last_release(api: Any, repo_id: str, published: Mapping[str, Any]) -> dict[str, Any] | None:
    """The newest published release's manifest.json, or None (logged) when there is none or it can't be read."""
    from huggingface_hub.errors import EntryNotFoundError

    from health_data_registry.hub import newest_release  # hub imports this module

    tag = newest_release(list(published))
    if tag is not None:
        try:
            return dict(_tagged_manifest(api, repo_id, tag))
        except (EntryNotFoundError, OSError, TypeError, ValueError) as e:
            _log.warning("release %s can't be read (%s)", tag, type(e).__name__)
    _log.warning("No earlier published release was read, so row counts were not compared with it.")
    return None


ROWS_BEFORE = (
    "rows_before_drop"  # in a source's release manifest: the row count its row-drop note compares with
)


def row_drop_since(ds: Dataset, snap: Manifest, last: Mapping[str, Any]) -> tuple[str, int | None] | None:
    """The note for a snapshot with far fewer rows than `last` (the last release's manifest.json) hosted for
    this source and the row count it was compared with, else None. When that release was itself noted as short, the
    comparison is with the count before the drop (ROWS_BEFORE), so the note stays until the rows come back. Compared only when that release was built with a contract that reads the source as the
    installed one does (hub.contract_compatible): after any other change the source may read another table, so the
    two counts don't say rows are missing. The same snapshot published again is
    never compared, nor is one read again from the same files with as many rows: it keeps the note it had."""
    from health_data_registry.hub import contract_compatible  # hub imports this module

    sources = last.get("sources")
    old = sources.get(ds.id) if isinstance(sources, Mapping) else None
    if not isinstance(old, Mapping) or not old.get("hosted"):
        return None
    before, contract = old.get("snapshot"), old.get("contract")
    if not isinstance(before, Mapping) or not isinstance(contract, Mapping):
        return None
    noted = old.get(ROWS_BEFORE)
    noted = noted if isinstance(noted, int) else None
    if _same_copy(snap, before):
        said = f"This copy has {snap.row_count:,} rows;"
        note = next((str(n) for n in before.get("notes") or [] if str(n).startswith(said)), None)
        return None if note is None else (note, noted)
    rows = before.get("row_count") if noted is None else noted
    if not isinstance(rows, int):
        return None
    sha = contract.get("sha256")
    if not contract_compatible(ds, str(contract.get("version", "")), str(sha) if sha else None):
        _log.info("%s: its contract changed since the last release, so row counts were not compared", ds.id)
        return None
    note = row_drop_note(ds, snap.row_count, rows, earlier=noted is not None)
    return None if note is None else (note, rows)


def _same_copy(snap: Manifest, before: Mapping[str, Any]) -> bool:
    """Whether the last release's snapshot is this one, or was read from the same files with as many rows."""
    if before.get("snapshot_id") == snap.snapshot_id:
        return True
    return before.get("raw_sha256") == snap.raw_sha256 and before.get("row_count") == snap.row_count


def _note_row_drop(
    sm: dict[str, Any], ds: Dataset, snap: Manifest | None, last: Mapping[str, Any] | None
) -> None:
    """Add row_drop_since's note to the release's copy of the snapshot (asdict), never the lake's manifest, and
    never beside a note that already counts this copy's rows; and the count it compares with, for the next release."""
    if last is None or snap is None or not (found := row_drop_since(ds, snap, last)):
        return
    note, before = found
    if before is not None:
        sm[ROWS_BEFORE] = before
    notes = sm["snapshot"]["notes"]
    if not any(n.startswith(note.partition(";")[0]) for n in notes):
        notes.append(note)
        _log.warning("%s: %s", ds.id, note)


# ------------------------------------------------------------------------------------------------ export


def _licence_text(registry: Registry, licence_id: str) -> Path | None:
    p = registry.root / "licenses" / f"{licence_id}.md"
    return p if p.is_file() else None


QUALITY_STATUSES = frozenset({"pass", "warn", "fail"})


def quality_section(results: Iterable[Mapping[str, Any]] | None) -> dict[str, Any]:
    """The manifest's `quality` section for one source: the weekly build's data tests (dbt), empty-safe.

    Shape: {"tool": "dbt" | None, "results": [{"test": str, "checks": str (plain words), "status": "pass" |
    "warn" | "fail", "rows_affected": int | None}]}. An empty list means no tests ran for this release yet.
    """
    out: list[dict[str, Any]] = []
    for r in results or []:
        status = str(r.get("status", ""))
        if status not in QUALITY_STATUSES:
            raise PublishCheckFailed(
                f"quality result {r.get('test')!r} has status {status!r}, not pass/warn/fail"
            )
        rows = r.get("rows_affected")
        out.append(
            {
                "test": str(r["test"]),
                "checks": str(r.get("checks", "")),
                "status": status,
                "rows_affected": None if rows is None else int(rows),
            }
        )
    return {"tool": "dbt" if out else None, "results": out}


def _source_manifest(
    ds: Dataset,
    *,
    release: str,
    run_date: str,
    port: Port | None,
    snap: Manifest | None,
    hosted: bool,
    quality: Iterable[Mapping[str, Any]] | None = None,
    build: Mapping[str, Any] | None = None,
    ready: golive.GoLive | None = None,
) -> dict[str, Any]:
    out = {
        "release_id": release,
        "run_date": run_date,
        "source": ds.id,
        "hosted": hosted,
        "contract": {
            "id": ds.contract.id,
            "version": ds.contract.version,
            "status": ds.entry.status,  # the maintainer's recorded review (decisions.py), not the file's own field
            "sha256": ds.contract_sha256,
        },
        "data_product": {"id": port.product_id, "port": port.name, "version": port.version} if port else None,
        "licence": {
            "id": ds.entry.licence.id,
            "terms_url": ds.entry.licence.terms_url,
            "redistribution": ds.entry.licence.redistribution,
        },
        "citation": citation(ds, snap),
        "snapshot": asdict(snap) if snap and hosted else None,
        "quality": quality_section(quality),
        "build": dict(build) if build else None,
        "files": {},
    }
    if ready is not None:
        out[golive.STAMP_KEY] = golive.stamp(ds, ready)
    return out


def _parquet_rows(path: Path) -> int:
    con = duckdb.connect(":memory:")
    try:
        row = con.execute("SELECT count(*) FROM read_parquet(?)", [str(path)]).fetchone()
    finally:
        con.close()
    return int(row[0]) if row else 0


def public_sources(registry: Registry) -> list[Dataset]:
    """Every source the public hub carries, hosted or listed. Private-store sources (``private_store`` set) are
    left out entirely: not even a card, since their rows live only in their own private stores (private.py)."""
    return [ds for ds in registry if ds.entry.tier != "private"]


def golive_plan(registry: Registry) -> dict[str, golive.GoLive]:
    """Each `hosting: public` source's readiness as this release judges it (golive.at_release). Grandfathered ones
    that haven't passed are carried forward; every other one is published from the lake (ADR 0024).

    Unreadable go-live records stop the export: they would drop the grandfathered entries, and the kept sources
    would be rebuilt from the lake under their current contracts, which only a config change of its own may do
    (hard rule 16)."""
    if registry.golive_problems:  # the config or the run export (golive.load_state)
        raise PublishCheckFailed(
            "the go-live records can't be read, so nothing was published: "
            + "; ".join(registry.golive_problems)
        )
    return {ds.id: golive.at_release(ds, registry.root) for ds in registry if ds.entry.hosted}


def unpublishable(registry: Registry, ds: Dataset, lake: Path) -> str | None:
    """Why a source that hasn't passed the go-live checks has no copy this release can publish, or None. Such a
    source is listed this week instead of stopping the whole export (one newly hosted source with a failed fetch
    never holds back every other source's new data); a source that passed still stops it, as before."""
    try:
        snap_dir, snap = lake_snapshots(registry, lake, only=[ds.id])[ds.id]
    except PublishCheckFailed as e:
        return str(e)
    if snap.licence != ds.entry.licence.id or not snap.redistribution:
        return f"{ds.id}: the snapshot was taken under licence {snap.licence}, not the catalog's {ds.entry.licence.id}"
    if snap.partial:
        return f"{ds.id}: the snapshot is a partial development sample, not the full table"
    if blocked := blocked_message(ds.id, judge_snapshot(snap_dir, ds), expected=expected_ids(ds.contract)):
        return blocked
    if snap.row_count <= 0:
        return f"{ds.id}: the snapshot has no rows"
    return None


def lake_snapshots(
    registry: Registry, lake: Path, only: Iterable[str] | None = None
) -> dict[str, tuple[Path, Manifest]]:
    """The latest snapshot of every `hosting: public` source the release publishes from the lake (`only`, default
    all); stops the export if one is missing or fails the lake checks (hub.verify_lake_snapshot on data.duckdb and
    data.parquet), so a file changed after refresh is never published under a new sha256."""
    from health_data_registry.hub import HubError, verify_lake_snapshot  # hub imports this module

    snaps: dict[str, tuple[Path, Manifest]] = {}
    problems: list[str] = []
    wanted = None if only is None else set(only)
    for ds in registry:
        if not ds.entry.hosted or (wanted is not None and ds.id not in wanted):
            continue
        found = latest_snapshot(lake, ds.id)
        if found is None:
            problems.append(
                f"{ds.id}: there is no snapshot in the lake to publish; run `health-data-registry fetch {ds.id}`"
            )
            continue
        try:
            verify_lake_snapshot(ds, *found, files=SNAPSHOT_FILES)
        except HubError as e:
            problems.append(f"{ds.id}: {e} Rebuild it with `health-data-registry refresh {ds.id}`.")
            continue
        snaps[ds.id] = found
    if problems:
        raise PublishCheckFailed("; ".join(problems))
    return snaps


HubFactory = Callable[[str], Any]


def _default_hub_factory(url: str) -> Any:
    from health_data_registry.hub import Hub, cache_root

    return Hub(url=url, cache=cache_root())


@dataclass(frozen=True)
class Carried:
    """A grandfathered source as the release it was kept from holds it, every file checked against that release."""

    source_manifest: dict[str, Any]
    files: dict[str, Path]  # path inside the source folder -> the downloaded file


def carry_forward(ds: Dataset, ready: golive.GoLive, hub_factory: HubFactory) -> Carried:
    """Read a grandfathered source from the release it was kept from, and check it is exactly what the maintainer
    kept (contract version, snapshot, data sha256) and that every file matches that release's manifest."""
    from health_data_registry.hub import HubError  # hub imports this module

    gf, url = ready.grandfathered, ready.grandfathered_from
    if gf is None or url is None:
        raise PublishCheckFailed(f"{ds.id}: it is not kept from an earlier release")
    try:
        hub = hub_factory(url)
        rel = hub.release()
    except (HubError, OSError, ValueError) as e:  # any failure to read the earlier release stops the export
        raise PublishCheckFailed(f"{ds.id}: the release it is kept from ({url}) can't be read: {e}") from e
    sm = (rel.get("sources") or {}).get(ds.id)
    if (
        not isinstance(sm, dict)
        or not sm.get("hosted")
        or not golive.grandfathered_match(ds, sm, rel.get("files") or {})
    ):
        raise PublishCheckFailed(
            f"{ds.id}: {url} doesn't hold the contract version, snapshot and data file control_plane/golive.yaml "
            "keeps live; nothing was published"
        )
    files: dict[str, Path] = {}
    for name, meta in (sm.get("files") or {}).items():
        if not _carried_name_ok(name):
            raise PublishCheckFailed(
                f"{ds.id}: {url} lists a file named {name!r}, which is not a plain path inside the source's folder; "
                "nothing was published"
            )
        local = hub.fetch(f"{ds.id}/{name}")
        if sha256_file(local) != (rel.get("files") or {}).get(f"{ds.id}/{name}", {}).get(
            "sha256"
        ) or sha256_file(local) != meta.get("sha256"):
            raise PublishCheckFailed(f"{ds.id}: {name} from {url} doesn't match that release's sha256")
        files[name] = local
    return Carried(dict(sm), files)


def prepare_staging(out: Path) -> None:
    """Make `out` an empty staging directory, deleting only what an earlier export staged there.

    A missing or empty directory is used as is; one export-public staged before (it carries STAGING_MARK) is
    emptied; anything else, such as the checkout (`--to .`) or a home folder, is refused and left untouched.
    """
    if out.is_symlink() or (out.exists() and not out.is_dir()):
        raise PublishCheckFailed(f"{out} is not a directory export-public can write a release into")
    if out.is_dir() and any(out.iterdir()):
        if not (out / STAGING_MARK).is_file():
            raise PublishCheckFailed(
                f"{out} already has files that export-public didn't stage, so nothing was written or deleted. "
                "Give --to a new or empty directory."
            )
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / STAGING_MARK).write_text("Staged by health-data-registry export-public; safe to delete.\n")


def stage(
    registry: Registry,
    lake: Path,
    out: Path,
    *,
    run_date: str,
    repo: str | None,
    plan: ReleasePlan | None = None,
    quality: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
    build: Path | None = None,
    hub_factory: HubFactory | None = None,
    last: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Write the release into `out` (cards, licence texts, data files, manifests). Returns the release manifest.

    `quality` maps a source id to its data-test results from the weekly build (see quality_section). `build` is a
    checked build manifest (build_for), copied byte for byte to build.json and named in every manifest.
    `last` is the last published release's manifest.json, compared for a drop in rows (row_drop_since).
    """
    ports = load_ports(registry.root)
    golive_by_id = golive_plan(registry)
    carried = {
        k: carry_forward(registry.get(k), v, hub_factory or _default_hub_factory)
        for k, v in golive_by_id.items()
        if v.status == "grandfathered"
    }
    snaps = lake_snapshots(
        registry, lake, only=[k for k, v in golive_by_id.items() if k not in carried and v.ready]
    )
    skipped: dict[str, str] = {}
    for k, v in golive_by_id.items():
        if k in carried or v.ready:
            continue
        if why := unpublishable(registry, registry.get(k), lake):
            skipped[k] = why
        else:
            snaps[k] = lake_snapshots(registry, lake, only=[k])[k]
    rid = release_id(
        run_date,
        [m.snapshot_id for _, m in snaps.values()]
        + [str(c.source_manifest["snapshot"]["snapshot_id"]) for c in carried.values()],
    )
    plan = plan or ReleasePlan(tag=release_tag(run_date))
    prepare_staging(out)
    build_ref = None
    if build is not None:
        shutil.copyfile(build, out / BUILD_FILE)
        manifest = read_manifest(out / BUILD_FILE)
        build_ref = {
            "build_id": manifest["build_id"],
            "manifest": BUILD_FILE,
            "sha256": sha256_file(out / BUILD_FILE),
        }
    release: dict[str, Any] = {
        "release_id": rid,
        "run_date": run_date,
        "tag": plan.tag,
        "supersedes": plan.supersedes,
        "supersedes_tag": plan.supersedes_tag,
        "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "data_product": None,
        "build": build_ref,
        "sources": {},
        "files": {BUILD_FILE: {"sha256": build_ref["sha256"], "rows": None}} if build_ref else {},
    }
    for ds in public_sources(registry):
        port = ports.get(ds.contract.id)
        if port and release["data_product"] is None:
            release["data_product"] = {"id": port.product_id, "version": port.product_version}
        folder = out / ds.id
        folder.mkdir()
        ready = golive_by_id.get(ds.id)
        if ds.id in carried and ready is not None:
            sm = _carry(carried[ds.id], ds, ready, folder, release=rid, run_date=run_date)
            release["sources"][ds.id] = sm
            for name, meta in sm["files"].items():
                release["files"][f"{ds.id}/{name}"] = meta
            continue
        hosted = ds.entry.hosted and ds.id not in skipped
        snap = snaps[ds.id][1] if hosted else None
        sm = _source_manifest(
            ds,
            release=rid,
            run_date=run_date,
            port=port,
            snap=snap,
            hosted=hosted,
            quality=(quality or {}).get(ds.id),
            build=build_ref,
            ready=ready,
        )
        _note_row_drop(sm, ds, snap, last)
        if ds.id in skipped:
            sm["not_published"] = skipped[ds.id]  # for maintainers: why it has no data files this week
        if hosted and snap is not None:
            target = out / data_path(ds.id)
            target.parent.mkdir()
            shutil.copyfile(snaps[ds.id][0] / "data.parquet", target)
            rows, sha = _parquet_rows(target), sha256_file(target)
            if sha != snap.files.get("data.parquet"):  # changed between the check and the copy
                raise PublishCheckFailed(
                    f"{ds.id}: data.parquet changed while it was being exported; run export-public again"
                )
            sm["files"][f"data/{ds.id}.parquet"] = {"sha256": sha, "rows": rows}
            shutil.copyfile(registry.root / ds.entry.contract, folder / CONTRACT_FILE)
            sm["files"][CONTRACT_FILE] = {"sha256": sha256_file(folder / CONTRACT_FILE), "rows": None}
            lic = _licence_text(registry, ds.entry.licence.id)
            if lic is not None:
                shutil.copyfile(lic, folder / LICENCE_FILE)
                sm["files"][LICENCE_FILE] = {"sha256": sha256_file(folder / LICENCE_FILE), "rows": None}
            card = hosted_card(
                ds,
                snap,
                release=rid,
                run_date=run_date,
                rows=rows,
                sha=sha,
                repo=repo,
                tag=plan.tag,
                size=target.stat().st_size,
            )
        else:
            card = listed_card(ds, release=rid, run_date=run_date, skipped=ds.id in skipped)
        (folder / "README.md").write_text(card, encoding="utf-8")
        sm["files"]["README.md"] = {"sha256": sha256_file(folder / "README.md"), "rows": None}
        (folder / "manifest.json").write_text(json.dumps(sm, indent=1) + "\n", encoding="utf-8")
        release["sources"][ds.id] = sm
        for name, meta in sm["files"].items():
            release["files"][f"{ds.id}/{name}"] = meta
    (out / "README.md").write_text(hub_card(registry, release, repo), encoding="utf-8")
    (out / "manifest.json").write_text(json.dumps(release, indent=1) + "\n", encoding="utf-8")
    previous = plan.changelog.removeprefix("# Changelog\n").lstrip("\n")
    (out / "CHANGELOG.md").write_text(
        "# Changelog\n\n" + changelog_entry(release) + ("\n" + previous if previous else ""), encoding="utf-8"
    )
    return release


def _carried_name_ok(name: object) -> bool:
    """A carried file's name, taken from a downloaded manifest, stays inside the source's folder and never stands
    for the source manifest this release writes itself."""
    if not isinstance(name, str) or not name or "\\" in name:
        return False
    p = PurePosixPath(name)
    return (
        p.as_posix() == name
        and not p.is_absolute()
        and all(part not in (".", "..") for part in p.parts)
        and name != "manifest.json"
    )


def _carry(
    c: Carried, ds: Dataset, ready: golive.GoLive, folder: Path, *, release: str, run_date: str
) -> dict[str, Any]:
    """Write a grandfathered source exactly as the earlier release held it: its files byte for byte, its source
    manifest as it was (old contract version and snapshot, so a server of that time still reads it), with this
    release's id and run date and the go-live stamp saying it is kept, not passed."""
    for name, local in c.files.items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, target)
    sm: dict[str, Any] = json.loads(json.dumps(c.source_manifest))
    sm["release_id"] = release
    sm["run_date"] = run_date
    # The carried snapshot was not read by this release's build, so the source names no build (hub.release_build
    # reads that as "built before build manifests"); the earlier release's build is kept as a record only.
    if sm.get("build") is not None:
        sm["carried_build"] = sm["build"]
    sm["build"] = None
    sm[golive.STAMP_KEY] = golive.stamp(ds, ready)
    (folder / "manifest.json").write_text(json.dumps(sm, indent=1) + "\n", encoding="utf-8")
    return sm


# ------------------------------------------------------------------------------------------------ checks


def suppression_problems(snapshot_db: Path, table: str, exported: Path) -> list[str]:
    """Is the exported table exactly the snapshot? A suppressed or missing cell filled in is named by column."""
    con = duckdb.connect(":memory:")
    try:
        con.execute("ATTACH ? AS snap (READ_ONLY)", [str(snapshot_db)])
        q = quote_ident(table)
        con.execute(f"CREATE VIEW a AS SELECT * FROM snap.{q}")  # noqa: S608 - quoted catalog identifier
        con.execute(f"CREATE VIEW b AS SELECT * FROM read_parquet({_lit(str(exported))})")  # noqa: S608 - quoted path
        cols_a = [r[0] for r in con.execute("DESCRIBE a").fetchall()]
        cols_b = [r[0] for r in con.execute("DESCRIBE b").fetchall()]
        if cols_a != cols_b:
            return [f"{table}: the published columns differ from the snapshot's ({cols_b} vs {cols_a})"]
        out = []
        for c in cols_a:
            qc = quote_ident(c)
            na, nb = (
                int((con.execute(f"SELECT count(*) - count({qc}) FROM {v}").fetchone() or (0,))[0])  # noqa: S608 - quoted column names
                for v in ("a", "b")
            )
            if nb < na:
                out.append(
                    f"{table}.{c}: {na - nb} suppressed or missing cells were filled in; the hub must keep them "
                    "empty exactly as the publisher published them"
                )
            elif nb > na:
                out.append(f"{table}.{c}: {nb - na} published values were emptied")
        diff = (
            con.execute("SELECT count(*) FROM (SELECT * FROM a EXCEPT ALL SELECT * FROM b)").fetchone()
            or (0,)
        )[0]
        extra = (
            con.execute("SELECT count(*) FROM (SELECT * FROM b EXCEPT ALL SELECT * FROM a)").fetchone()
            or (0,)
        )[0]
        if not out and (diff or extra):
            out.append(f"{table}: {diff} snapshot rows are changed or missing in the published table")
        return out
    finally:
        con.close()


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _contract_text_problems(ds: Dataset, sm: Mapping[str, Any]) -> list[str]:
    """A hosted source carries the contract text its entry names by sha256. One carried forward from a release made
    before releases held the text has none."""
    if not sm["hosted"]:
        return []
    meta = sm["files"].get(CONTRACT_FILE)
    if meta is None and (sm.get(golive.STAMP_KEY) or {}).get("status") == "grandfathered":
        return []
    if meta is None or meta["sha256"] != (sm.get("contract") or {}).get("sha256"):
        return [f"{ds.id}: {CONTRACT_FILE} is not the contract text manifest.json names by its sha256"]
    return []


def check_release(registry: Registry, lake: Path, out: Path) -> list[str]:
    """The pre-publish checks. Each problem is one plain sentence; any problem stops the export."""
    release = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    hub = read_front_matter((out / "README.md").read_text(encoding="utf-8"))
    problems: list[str] = []
    if release.get("build"):
        problems += _build_problems(release, out)
    for ds in public_sources(registry):
        e = ds.entry
        folder = out / ds.id
        card_text = (folder / "README.md").read_text(encoding="utf-8")
        header = read_front_matter(card_text)
        sm = release["sources"][ds.id]
        problems += _contract_text_problems(ds, sm)
        stamp = sm.get(golive.STAMP_KEY) or {}
        if stamp.get("status") == "grandfathered":
            # Carried forward from the release it was kept from: every file must be that release's, unchanged.
            gf = ds.golive.grandfathered
            if gf is None or not golive.grandfathered_match(ds, sm, release["files"]):
                problems.append(
                    f"{ds.id}: it was carried forward, but isn't what control_plane/golive.yaml keeps live"
                )
            for name, meta in sm["files"].items():
                p = folder / name
                if not p.is_file() or sha256_file(p) != meta["sha256"]:
                    problems.append(f"{ds.id}: {name} does not match its sha256 in manifest.json")
            continue
        # The card carries the publisher's citation.
        if sm["citation"] not in card_text or not e.citation.strip():
            problems.append(f"{ds.id}: the card does not carry the publisher's citation")
        # The source shows up under its ID area tag, on its card and on the hub.
        if "infectious_disease" in e.research_areas and not e.id_areas:
            problems.append(f"{ds.id}: no ID area is recorded in its catalog entry (id_areas)")
        for area in e.id_areas:
            tag = AREA_TAGS[area]
            if tag not in header.get("tags", []) or tag not in hub.get("tags", []):
                problems.append(f"{ds.id}: the hub does not list it under its ID area tag {tag}")
        data_files = sorted(
            p for p in folder.rglob("*") if p.is_file() and p.suffix in (".parquet", ".duckdb")
        )
        if not e.licence.redistribution:
            if data_files:
                problems.append(f"{ds.id}: its terms forbid redistribution but data files were staged")
            continue
        if e.hosting != "public":
            if data_files:
                problems.append(
                    f"{ds.id}: it is not `hosting: public` in its catalog entry but data files were staged"
                )
            continue
        # Whether it passed the go-live checks doesn't decide this (ADR 0024): every `hosting: public` source is
        # hosted, its stamp saying what it still needs.
        if not sm["hosted"]:
            # Only a source that hasn't passed, with no usable copy this week, may be listed (unpublishable).
            if stamp.get("ready") is True or not sm.get("not_published"):
                problems.append(
                    f"{ds.id}: it is `hosting: public` but the release lists it without its data files"
                )
            if data_files:
                problems.append(f"{ds.id}: it is listed without a copy, but data files were staged")
            continue
        if not isinstance(stamp, Mapping) or "ready" not in stamp:
            problems.append(f"{ds.id}: its manifest doesn't say whether it passed the go-live checks")
        # Licence confirmed and recorded.
        snap_found = latest_snapshot(lake, ds.id)
        if _licence_text(registry, e.licence.id) is None or not (folder / LICENCE_FILE).is_file():
            problems.append(
                f"{ds.id}: licence {e.licence.id} has no recorded text in licenses/{e.licence.id}.md"
            )
        if not e.licence.terms_url.startswith("https://"):
            problems.append(f"{ds.id}: the licence's terms page is not recorded")
        if snap_found is None:
            problems.append(f"{ds.id}: its snapshot is gone from the lake")
            continue
        snap_dir, snap = snap_found
        if snap.licence != e.licence.id or not snap.redistribution:
            problems.append(
                f"{ds.id}: the snapshot was taken under licence {snap.licence}, not the catalog's {e.licence.id}; "
                "refresh it before publishing"
            )
        if snap.partial:
            problems.append(f"{ds.id}: the snapshot is a partial development sample, not the full table")
        # The contract's current rules, run again on the file: a LATEST from before the rules has no record,
        # and one from before a rule edit has a stale one.
        elif blocked := blocked_message(
            ds.id, judge_snapshot(snap_dir, ds), expected=expected_ids(ds.contract)
        ):
            problems.append(blocked)
        if snap.row_count <= 0:
            problems.append(f"{ds.id}: the snapshot has no rows; an empty table is never published")
        # Every file the manifest names is there with its hash.
        for name, meta in sm["files"].items():
            p = folder / name
            if not p.is_file() or sha256_file(p) != meta["sha256"]:
                problems.append(f"{ds.id}: {name} does not match its sha256 in manifest.json")
        # Suppression kept exactly as published.
        exported = out / data_path(ds.id)
        if exported.is_file():
            rows = _parquet_rows(exported)
            if rows != snap.row_count:
                problems.append(
                    f"{ds.id}: the data file has {rows} rows but its snapshot's manifest says {snap.row_count}"
                )
            problems += suppression_problems(snap_dir / "data.duckdb", ds.id, exported)
        else:
            problems.append(f"{ds.id}: the data file is missing")
    problems += private_leaks(registry, lake, out)
    return problems


_log = logging.getLogger(__name__)

# The leak check's sizes, from #300 (#30's fix round): a private text shorter than MIN_LEAK_CHARS is too common to
# search for; a staged file holding any LEAK_WINDOW characters of a longer one, from a word start, holds an excerpt of
# it. Moving them to control-plane config with the other code-held limits is a follow-up (hard rule 16).
MIN_LEAK_CHARS = 24
CASEFOLD_GROWS = (
    3  # one character is at most this many once casefolded, so a cell this much shorter can't match
)
LEAK_WINDOW = 64
# Private windows are indexed only where they start at every ANCHOR_WORDS-th word (by hash), so memory stays bounded
# for tens of thousands of abstracts; every word-start window of a staged file is looked up, so an excerpt is caught
# once it runs LEAK_WINDOW characters past its first ANCHOR_WORDS - 1 words.
ANCHOR_WORDS = 4
PARQUET_BATCH = 10_000  # staged Parquet rows read at a time, so a large public file is never held whole


@dataclass
class PrivateText:
    """What the leak check searches for: each held private text's word windows and its shorter texts, with the
    source each came from, and the stores that couldn't be read (named as problems, never skipped quietly)."""

    windows: dict[int, str] = field(default_factory=dict)  # hash of a normalised anchor window -> source id
    short: dict[str, str] = field(default_factory=dict)  # normalised text under LEAK_WINDOW -> source id
    unreadable: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.windows or self.short)

    def found_in(self, text: str) -> str | None:
        """The source whose private text ``text`` holds (whole, or any window of it from a word start), or None."""
        norm = _normalise(text)
        if len(norm) < MIN_LEAK_CHARS:  # shorter than any text searched for
            return None
        padded = f" {norm} "
        for value, source in self.short.items():
            if f" {value} " in padded:
                return source
        return next((found for w in _windows(norm) if (found := self.windows.get(hash(w))) is not None), None)


def _normalise(text: str) -> str:
    """Lower case, every run of characters that isn't a letter or a digit one space: so punctuation, quotes, line
    breaks and JSON escapes on either side never hide a match."""
    return " ".join(re.sub(r"[\W_]+", " ", text.casefold()).split())


def _windows(norm: str, every: int = 1) -> Iterator[str]:
    """Every LEAK_WINDOW-character slice of a normalised text that starts at a word (at every ``every``-th word)."""
    starts = ([0] + [i + 1 for i, c in enumerate(norm) if c == " "])[::every]
    return (norm[i : i + LEAK_WINDOW] for i in starts if len(norm) - i >= LEAK_WINDOW)


def _strings(value: Any) -> Iterator[str]:
    """Every string a value holds, nested lists and objects included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list | tuple):
        for v in value:
            yield from _strings(v)


def _private_strings(row: Mapping[str, Any], column: str, stored: str | None) -> Iterator[str]:
    """A stored row's private text: its text column, as stored and as a reader sees it (a store may keep the
    publisher's markup, and a public copy may not), and where the store keeps the text's parts instead, each string in
    them."""
    for text in _strings(row.get(column)):
        yield text
        if "<" in text or "&" in text:
            yield plain(text) or ""
    if stored and (parts := row.get(stored)):
        for text in _strings(json.loads(parts)):
            # As a reader sees it, which is how it would appear in a public file: no markup, escapes read.
            yield html.unescape(re.sub(r"<[^>]*>", "", text))


def private_text(registry: Registry, lake: Path) -> PrivateText:
    """The private text held on this machine: each private-tier store's text column (its catalog entry's
    research_columns.text, #1066), in its local area and its hub cache, read as files. Nothing is downloaded. Only
    that column is searched: a store's other columns (titles, licence links, journal names, DOIs, dates) are
    metadata public cards may print. The raw publisher responses beside a store are not read: they also hold
    public metadata, and a store's text is what its rows keep."""
    from health_data_registry import private

    held = PrivateText()
    for ds in registry:
        column = private.text_column(ds)
        columns = ds.entry.research_columns
        if column is None or columns is None:
            continue
        try:
            rows = private.held_rows(lake, ds)
        except (OSError, ValueError) as e:
            held.unreadable.append(
                f"{ds.id}: its private store on this machine couldn't be read ({type(e).__name__}), so the release "
                "couldn't be checked against its text. Repair or remove that store's files, then run export-public "
                "again"
            )
            continue
        stored = columns.text_stored
        for row in rows:
            for text in _private_strings(row, column, stored):
                norm = _normalise(text)
                if len(norm) < MIN_LEAK_CHARS:
                    continue
                if len(norm) < LEAK_WINDOW:
                    held.short.setdefault(norm, ds.id)
                for w in _windows(norm, ANCHOR_WORDS):
                    held.windows.setdefault(hash(w), ds.id)
    return held


def _staged_texts(path: Path) -> Iterator[str]:
    """A staged file's text as a reader would get it, a piece at a time: a Parquet file's cells as text, nested
    values included, each column's distinct values once and only those long enough to hold a searched text (a release
    has some 17 million rows, so reading every cell would outlast the job); a JSON file's decoded strings; any other
    file's bytes as UTF-8."""
    if path.suffix == ".parquet":
        con = duckdb.connect(":memory:")
        try:
            table = con.read_parquet(str(path))
            for name in table.columns:
                cell = duckdb.ColumnExpression(name).cast("VARCHAR").alias("cell")
                cells = table.select(cell).filter(f"length(cell) >= {MIN_LEAK_CHARS // CASEFOLD_GROWS}")
                cur = con.execute(cells.distinct().sql_query())
                while batch := cur.fetchmany(PARQUET_BATCH):
                    yield from (value for (value,) in batch)
        finally:
            con.close()
        return
    raw = path.read_bytes().decode("utf-8", errors="ignore")
    if path.suffix == ".json":
        try:
            yield from _strings(json.loads(raw))
        except ValueError:
            pass  # not JSON after all: read as text below
        else:
            return
    yield raw


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def private_leaks(registry: Registry, lake: Path, out: Path) -> list[str]:
    """No link into the private area, and no private abstract text held on this machine, is in the staged release:
    neither a whole text nor an excerpt of one, with case, punctuation and whitespace ignored. An excerpt is caught
    once it runs LEAK_WINDOW characters past its first ANCHOR_WORDS - 1 words; texts under MIN_LEAK_CHARS aren't
    searched, and a shorter excerpt of a longer text isn't caught. With no private text held, only links
    are checked, and the log says so: the weekly publish job holds none here, and counts possible matches apart,
    stopping nothing (private_text_matches)."""
    from health_data_registry import private

    held = private_text(registry, lake)
    problems = list(held.unreadable)
    if not held and any(ds.entry.tier == "private" for ds in registry):
        _log.warning(
            "No private abstract text is on this machine, so the staged release was checked only for links into the "
            "private area, not for private text. To check the text too, run export-public where the private stores "
            "or their hub cache are held."
        )
    for p in sorted(out.rglob("*")):
        if p.is_symlink() and _inside(p, private.private_root(lake)):
            problems.append(
                f"{p.relative_to(out)} links into the private area of the lake ({p.resolve()}). Stage a copy of the "
                "public file instead, then run export-public again"
            )
            continue
        if not p.is_file() or not held:
            continue
        source = next((sid for text in _staged_texts(p) if (sid := held.found_in(text))), None)
        if source is not None:
            problems.append(
                f"{p.relative_to(out)} holds abstract text from {source}, a private-tier source, so the release was "
                "stopped. Find the step that wrote it into the staged file, then run export-public again"
            )
    return problems


def private_text_matches(registry: Registry, held_lake: Path, out: Path) -> dict[tuple[str, str], int]:
    """How many of each release file's strings hold text of a private store copied under ``held_lake``, by (file,
    source): counts for a report, never the text, and it stops nothing. A phrase the registry's own catalog or
    contracts hold isn't counted: they are public already, and agencies' and systems' names are in both."""
    held = private_text(registry, held_lake)
    root = registry.root
    own = [
        f" {_normalise(p.read_text(encoding='utf-8'))} "
        for folder in ("catalog", "contracts")
        for p in sorted((root / folder).rglob("*.yaml"))
    ]
    for text in own:
        for w in _windows(text.strip()):
            held.windows.pop(hash(w), None)
    held.short = {v: s for v, s in held.short.items() if not any(f" {v} " in text for text in own)}
    found: Counter[tuple[str, str]] = Counter()
    for p in sorted(out.rglob("*")) if held else ():
        if p.is_file():
            hits = (held.found_in(text) for text in _staged_texts(p))
            found.update((str(p.relative_to(out)), source) for source in hits if source is not None)
    return dict(found)


def write_checklist(registry: Registry, out: Path) -> Path:
    """The manual step: a sample of numbers to check against the publisher's own page before announcing."""
    release = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    lines = [
        f"# Publish checklist: release {release['release_id']} (run {release['run_date']})",
        "",
        "Before announcing the release, open each publisher's page and tick each row whose numbers match.",
        "",
    ]
    con = duckdb.connect(":memory:")
    try:
        for sid, sm in release["sources"].items():
            if not sm["hosted"]:
                continue
            ds = registry.get(sid)
            lines += [f"## {ds.entry.title}", "", f"Publisher's page: {ds.entry.source.landing_url}", ""]
            rows = con.execute(
                f"SELECT * FROM read_parquet({_lit(str(out / data_path(sid)))}) "  # noqa: S608 - staged path, quoted
                f"USING SAMPLE reservoir({SAMPLE_ROWS} ROWS) REPEATABLE (42)"
            )
            names = [d[0] for d in rows.description or []]
            for r in rows.fetchall():
                cells = ", ".join(
                    f"{n}={'(empty)' if v is None else v}" for n, v in zip(names, r, strict=True)
                )
                lines.append(f"- [ ] {cells}")
            lines.append("")
    finally:
        con.close()
    path = out / CHECKLIST
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ------------------------------------------------------------------------------------------------ upload

Uploader = Callable[[Path, str, dict[str, Any]], str | None]


def export_public(
    registry: Registry,
    lake: Path,
    dest: str,
    *,
    run_date: str | None = None,
    uploader: Uploader | None = None,
    staging: Path = STAGING,
    api: Any = None,
    quality: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
    build: str | None = None,
    hub_factory: HubFactory | None = None,
) -> Release:
    """Stage, check and (for hf://) upload one release. Raises PublishCheckFailed before any upload.

    A hub upload carries the build manifest of a build that passed the gate and read exactly the snapshots it
    publishes (`build`, else builds/LATEST); a local export carries one only when `build` is given.

    For the Hub, the published release tags are read first: an identical release is not published again, and a
    changed release for a run date that already has one is a correction under a new tag (never a moved tag).
    """
    run_date = run_date or datetime.now(UTC).strftime("%Y-%m-%d")
    if not _RUN_DATE.fullmatch(run_date):
        raise PublishCheckFailed(f"run date {run_date!r} is not YYYY-MM-DD")
    to_hub = dest.startswith(HF_PREFIX)
    repo = hf_repo_id(dest) if to_hub else None
    build_path = build_for(registry, lake, build, required=to_hub)  # before any call to the Hub
    plan = last = None
    if repo is not None:
        if api is None:
            if not os.environ.get("HF_TOKEN"):
                raise PublishCheckFailed(
                    "publishing to Hugging Face needs a write token in the HF_TOKEN environment variable"
                )
            from huggingface_hub import HfApi

            api = HfApi(token=os.environ.get("HF_TOKEN"))
        plan_ids = golive_plan(registry)
        rid = release_id(
            run_date,
            [
                m.snapshot_id
                for _, m in lake_snapshots(
                    registry, lake, only=[k for k, v in plan_ids.items() if v.ready]
                ).values()
            ]
            + [
                v.grandfathered.snapshot_id
                for v in plan_ids.values()
                if v.status == "grandfathered" and v.grandfathered
            ],
        )
        published, changelog = published_releases(api, repo)
        plan = plan_release(run_date, rid, published, changelog)
        last = last_release(api, repo, published)
    out = staging if to_hub else Path(dest)
    release = stage(
        registry,
        lake,
        out,
        run_date=run_date,
        repo=repo,
        plan=plan,
        quality=quality,
        build=build_path,
        hub_factory=hub_factory,
        last=last,
    )
    problems = check_release(registry, lake, out)
    if problems:
        raise PublishCheckFailed("pre-publish checks failed:\n  - " + "\n  - ".join(problems))
    write_checklist(registry, out)
    result = Release(
        release_id=release["release_id"],
        run_date=run_date,
        dest=dest,
        local=out,
        hosted=[s for s, v in release["sources"].items() if v["hosted"]],
        listed=[s for s, v in release["sources"].items() if not v["hosted"]],
        carried=[
            s
            for s, v in release["sources"].items()
            if (v.get(golive.STAMP_KEY) or {}).get("status") == "grandfathered"
        ],
        pending={
            s: list((v.get(golive.STAMP_KEY) or {}).get("missing") or [])
            for s, v in release["sources"].items()
            if v["hosted"] and (v.get(golive.STAMP_KEY) or {}).get("status") == "pending"
        },
        not_published={
            s: str(v["not_published"]) for s, v in release["sources"].items() if v.get("not_published")
        },
    )
    if plan is not None and plan.already_published:
        result.tag = plan.already_published
        result.unchanged = True
    elif to_hub:
        ids = [ds.id for ds in registry]
        result.tag = (
            uploader(out, dest, release)
            if uploader
            else upload_hf(out, dest, release, api=api, catalogued=ids)
        )
    return result


def upload_files(out: Path) -> list[Path]:
    """What goes to the Hub: everything staged but the manual checklist."""
    return sorted(p for p in out.rglob("*") if p.is_file() and p.name not in (CHECKLIST, STAGING_MARK))


def _tagged_release(api: Any, repo_id: str, tag: str) -> str | None:
    """The release_id in manifest.json at `tag`, or None when the tagged commit has none."""
    from huggingface_hub.errors import EntryNotFoundError

    try:
        manifest = _tagged_manifest(api, repo_id, tag)
    except EntryNotFoundError:
        return None
    rid = manifest.get("release_id")
    return None if rid is None else str(rid)


def _tagged_manifest(api: Any, repo_id: str, tag: str) -> Any:
    path = api.hf_hub_download(repo_id, "manifest.json", repo_type="dataset", revision=tag)
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _left_behind(api: Any, repo_id: str, release: Mapping[str, Any], catalogued: Iterable[str]) -> list[str]:
    """The hub's folders for ``catalogued`` sources this release doesn't carry, which an earlier release left: their
    cards would still describe how a source used to be served. A folder counts only when its own manifest.json is a
    release's entry for that source. One that can't be checked is left, with a warning, and never holds a release."""
    gone = set(catalogued) - set(release["sources"])
    try:
        there = {f.path for f in api.list_repo_tree(repo_id, repo_type="dataset")}
    except Exception as e:  # whatever the hub answers, the release itself goes out
        _log.warning("the hub's folders from earlier releases couldn't be listed (%s)", type(e).__name__)
        return []
    return [name for name in sorted(gone & there) if _is_release_folder(api, repo_id, name)]


def _is_release_folder(api: Any, repo_id: str, name: str) -> bool:
    """Whether the hub's folder ``name`` holds the manifest.json a release writes for the source of that name."""
    try:
        path = api.hf_hub_download(repo_id, f"{name}/manifest.json", repo_type="dataset")
        held = json.loads(Path(path).read_text(encoding="utf-8"))
        ours = isinstance(held, dict) and held.get("source") == name and bool(held.get("release_id"))
    except Exception as e:  # as above
        _log.warning(
            "%s: its folder on the hub couldn't be checked, so it is left (%s)", name, type(e).__name__
        )
        return False
    if not ours:
        _log.warning("%s: its folder on the hub isn't one a release wrote, so it is left", name)
    return ours


def upload_hf(
    out: Path, dest: str, release: dict[str, Any], api: Any = None, catalogued: Iterable[str] = ()
) -> str:
    """One commit with the release, then its new tag on that commit. The same commit deletes the folders earlier
    releases left for ``catalogued`` sources this one doesn't carry (_left_behind); their tags still hold them.

    The token is read only from HF_TOKEN at run time. Tags are immutable: this never deletes or moves one, and
    refuses if the release's tag already exists (export_public picks a new tag for a correction).
    """
    from huggingface_hub import CommitOperationAdd, CommitOperationDelete, HfApi

    repo_id = hf_repo_id(dest)
    api = api or HfApi(token=os.environ.get("HF_TOKEN"))
    tag = str(release["tag"])
    api.create_repo(repo_id, repo_type="dataset", private=False, exist_ok=True)
    if tag in {t.name for t in api.list_repo_refs(repo_id, repo_type="dataset").tags}:
        raise PublishCheckFailed(f"{repo_id} already has the tag {tag}; published releases are never moved")
    ops: list[CommitOperationAdd | CommitOperationDelete] = [
        CommitOperationAdd(path_in_repo=p.relative_to(out).as_posix(), path_or_fileobj=str(p))
        for p in upload_files(out)
    ]
    for name in _left_behind(api, repo_id, release, catalogued):
        _log.warning("%s isn't in this release, so its folder is deleted from the hub's main branch", name)
        ops.append(CommitOperationDelete(path_in_repo=f"{name}/", is_folder=True))
    rid = str(release["release_id"])
    corrects = f", supersedes {release['supersedes']}" if release.get("supersedes") else ""
    commit = api.create_commit(
        repo_id=repo_id,
        repo_type="dataset",
        operations=ops,
        commit_message=f"Weekly release {rid} (run {release['run_date']}{corrects})",
    )
    api.create_tag(
        repo_id,
        tag=tag,
        tag_message=f"release {rid}",
        revision=getattr(commit, "oid", None),
        repo_type="dataset",
        exist_ok=False,
    )
    return tag
