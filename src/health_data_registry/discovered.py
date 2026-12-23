"""What public data exists that the registry hasn't loaded yet: the read side of dataset discovery (ADR 0025).

The weekly discovery job writes its runs to the private ops dataset ``health-data-registry-ops-source-index``
(``discovery/latest/``); the same dataset holds the maintainer's hand-built index of Michigan sources
(``latest/sources.csv``) and the weekly Michigan dashboard scan (``dashboards/latest/dashboards.csv``).
This module reads them, from a local copy in the lake (``<lake>/ops/source-index/``) when
there is one, else from the private hub dataset with the server's read-only private token, through the private
stores' own swap-in (private.swap_in): a dataset that isn't private is never read, a refused token is reported as
that, and the download runs within the call's deadline. The hosted server never reads a local copy: it passes its
engine's lake, which only the hub read writes to.

What a physician is shown, per dataset not yet loaded:

- the publisher's own description and the dataset's link (both withheld, with the reason, for a dataset that may
  hold one row per person: it is listed by name and column names only, ADR 0025 and hard rule 4);
- the data's last-updated date and its currency in plain words, and the update frequency the publisher states;
- whether it may be the same data as a loaded source (column names only, values never compared);
- the automated screen's suggestion, labelled as such, never as a fact (hard rule 9).

Nothing here loads a dataset: adding one is still a reviewed catalog entry and contract.
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Final

from health_data_registry import deadline, discovery, naming, private

logger = logging.getLogger(__name__)

INDEX_JOB: Final = "source-index"
LOCAL_DIR: Final = Path("ops") / INDEX_JOB
HUB_CACHE: Final = Path("ops") / "_hub" / INDEX_JOB
SCORED: Final = "discovery/latest/scored.csv"
CANDIDATES: Final = "discovery/latest/candidates.json"
RUN: Final = "discovery/latest/run.json"
MICHIGAN: Final = "latest/sources.csv"
DASHBOARDS: Final = "dashboards/latest/dashboards.csv"
FILES: Final = (SCORED, CANDIDATES, RUN, MICHIGAN, DASHBOARDS)
TOKEN_ENV: Final = private.HF_TOKEN_ENV
HUB_TTL_S: Final = 3600.0
DESCRIPTION_CHARS: Final = 600
SHOWN_COLUMNS: Final = 40

# What a physician reads, in plain words (CSV and JSON alike): no codes, scores or engineering labels.
COLUMNS: Final = [
    "source",
    "published_by",
    "what_it_is",
    "how_current",
    "loaded_here",
    "one_row_per_person",
    "small_counts",
    "automated_suggestion",
    "link",
]
# The same row's raw values, added in fmt="json" only, for a program or a maintainer.
CODE_COLUMNS: Final = [
    "portal",
    "dataset_id",
    "last_updated",
    "first_seen",
    "stated_frequency",
    "currency",
    "overlap_source",
    "possibly_person_level",
    "usefulness",
    "role",
    "infectious",
    "suppression",
    "rated_by_current_screen",
]
NOT_REVIEWED: Final = "not yet reviewed by a person"
MICHIGAN_INDEX: Final = "the registry maintainer's list of Michigan sources"
DASHBOARD_SCAN: Final = "the weekly dashboard scan"
CHECK_PAGE: Final = "Check the publisher's page before using it."


@dataclass
class Index:
    """The discovery run and the Michigan index, as read; where from, for the answer's notes."""

    scored: list[dict[str, str]] = field(default_factory=list)
    candidates: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    run: dict[str, Any] = field(default_factory=dict)
    michigan: list[dict[str, str]] = field(default_factory=list)
    dashboards: list[dict[str, str]] = field(default_factory=list)
    where: str = "local"


Downloader = private.Downloader


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return [dict(r) for r in csv.DictReader(f)]


def _read_folder(folder: Path, where: str) -> Index | None:
    if not any((folder / f).is_file() for f in FILES):
        return None
    index = Index(
        scored=_read_csv(folder / SCORED),
        michigan=_read_csv(folder / MICHIGAN),
        dashboards=_read_csv(folder / DASHBOARDS),
        where=where,
    )
    cands = folder / CANDIDATES
    if cands.is_file():
        for c in json.loads(cands.read_text(encoding="utf-8")):
            if isinstance(c, Mapping):
                index.candidates[(str(c.get("domain", "")), str(c.get("id", "")))] = dict(c)
    run = folder / RUN
    if run.is_file():
        doc = json.loads(run.read_text(encoding="utf-8"))
        index.run = doc if isinstance(doc, dict) else {}
    return index


def _hf_download(
    repo: str, token: str, local_dir: Path
) -> str | None:  # the network: tests pass a downloader
    from huggingface_hub import HfApi, snapshot_download

    revision = private.require_private_repo(repo, HfApi(token=token))
    snapshot_download(
        repo,
        repo_type="dataset",
        token=token,
        local_dir=str(local_dir),
        revision=revision,
        allow_patterns=list(FILES),
    )
    return revision


# One refresh at a time (two calls after the cache's hour share one fixed fresh folder), and no read of the cache
# while it is being swapped.
_lock = threading.Lock()
# When each hub dataset was last tried, success or not, so a hub that fails isn't asked again on every question.
_read_at: dict[str, float] = {}
# A dataset or token the hub refused, kept for HUB_TTL_S. Keyed by the dataset and a digest of the token (never the
# token), so a renewed token is tried at once.
_refused: dict[tuple[str, str], tuple[float, private.PrivateRefused]] = {}


def read_index(lake: Path, *, hosted: bool = False, downloader: Downloader | None = None) -> Index | None:
    """The index: a local copy first (never on the hosted server), then the private hub dataset (cached for
    HUB_TTL_S); None when neither. A hub dataset that isn't private, or a token the hub refuses, raises
    private.PrivateRefused; the hub read runs within the call's deadline (deadline.DeadlineExceeded)."""
    if not hosted:
        local = _read_folder(lake / LOCAL_DIR, "local")
        if local is not None:
            return local
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        return None
    repo = naming.ops_dataset(INDEX_JOB, naming.private_owner())
    get = downloader or _hf_download
    return deadline.bounded(lambda: _hub_index(lake, repo, token, get))


def _hub_index(lake: Path, repo: str, token: str, downloader: Downloader) -> Index | None:
    """The hub copy, refreshed once HUB_TTL_S has passed since the last try. A refresh that fails keeps the last good
    copy; a refusal is held for HUB_TTL_S and raised on every call."""
    cache = lake / HUB_CACHE
    key = (repo, hashlib.sha256(token.encode()).hexdigest())
    with _lock:
        held = _refused.get(key)
        if held is not None and time.monotonic() - held[0] < HUB_TTL_S:
            raise held[1]
        if time.monotonic() - _read_at.get(repo, -HUB_TTL_S) >= HUB_TTL_S:
            _read_at[repo] = time.monotonic()
            try:
                private.swap_in(cache, lake / "ops", repo, token, downloader)
            except private.PrivateRefused as e:
                _refused[key] = (time.monotonic(), e)
                raise
            except deadline.DeadlineExceeded:
                raise
            except Exception:  # not created, not visible or not reached: keep the last copy, and say so
                if private._token_refused(sys.exc_info()[1]):
                    refusal = private.PrivateRefused(
                        "hub_token_refused",
                        f"the private hub dataset {repo} refused this server's read token, so nothing was read "
                        f"from it; the maintainer needs to renew or fix {TOKEN_ENV}",
                    )
                    _refused[key] = (time.monotonic(), refusal)
                    raise refusal from sys.exc_info()[1]
                logger.warning(
                    "the discovery index %s couldn't be read: not created, not visible to the read token, or the "
                    "hub not reached; %s",
                    repo,
                    "the last copy read is kept" if cache.is_dir() else "there is no earlier copy",
                )
        return _read_folder(cache, "hub") if cache.is_dir() else None


# ------------------------------------------------------------------------------------------------- the answer


@dataclass
class Row:
    """One source in plain words, with its raw values beside them for fmt="json"."""

    hits: int
    rank: float
    plain: dict[str, str]
    codes: dict[str, Any]


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def topic_words(topic: str | None) -> list[str]:
    """The topic's words that narrow the list: those of three letters or more, or every word when none is that long
    (so "TB" still narrows it, and "C. auris" narrows by "auris")."""
    found = _words(topic or "")
    return [w for w in found if len(w) > 2] or found


def _hits(words: Sequence[str], haystack: str) -> int:
    hay = " ".join(_words(haystack))
    return sum(1 for w in words if re.search(rf"\b{re.escape(w)}", hay))


def _float(value: object) -> float | None:
    try:
        return float(str(value))
    except ValueError:
        return None


def _month(updated: str) -> str:
    try:
        return date.fromisoformat(updated[:10]).strftime("%B %Y")
    except ValueError:
        return ""


def day_words(day: str) -> str:
    """'December 17, 2026' from '2026-12-17', or '' for anything else."""
    try:
        d = date.fromisoformat(day[:10])
    except ValueError:
        return ""
    return f"{d:%B} {d.day}, {d.year}"


def how_current(updated: str, frequency: str, who: str, today: date, config: discovery.Config) -> str:
    """'CDC says "Weekly"; last updated in September 2026', from the publisher's own dates and words, quoted as the
    publisher wrote them."""
    status, _ = discovery.currency(updated, today, config)
    month = _month(updated)
    parts = [f'{who} says "{frequency.strip()}"'] if frequency.strip() else []
    if status == "unknown" or not month:
        parts.append(f"{who} doesn't say when it was last updated")
    elif status == "stale":
        parts.append(f"not updated since {month}")
    else:
        parts.append(f"last updated in {month}")
    text = "; ".join(parts)
    # The publisher's name is kept as written (a domain stays lower-case); only our own words are capitalised.
    return (text if text.startswith(who) else text[:1].upper() + text[1:]) + "."


def _rating(row: Mapping[str, str], config: discovery.Config) -> str:
    """The usefulness level's own words from the config's question (e.g. 'clearly useful (a core infectious-disease
    series)'), or '' when there is no score."""
    question = next((q for q in config.questions if q.name == "usefulness" and q.type == "score"), None)
    score = _float(row.get("usefulness"))
    if question is None or score is None or not isinstance(question.criteria, Sequence):
        return ""
    levels = list(question.criteria)
    label = str(levels[max(0, min(len(levels) - 1, round(score)))]).strip().rstrip(".")
    head, _, tail = label.partition(":")
    words = head.strip()[:1].lower() + head.strip()[1:]
    return f"{words} ({tail.strip()})" if tail.strip() else words


def _suggestion(row: Mapping[str, str], config: discovery.Config) -> str:
    if row.get("screen_version") != config.screen_version:
        return "Not yet rated by the automated screen."
    rating = _rating(row, config)
    if not rating:
        return f"The automated screen gave no rating; {NOT_REVIEWED}."
    return f"An automated screen rated this {rating}; {NOT_REVIEWED}."


WITHHELD: Final = "Not described or linked here, as it may hold one row per person."


def _person_words(person: bool, row: Mapping[str, str], config: discovery.Config, by_words: bool,
                  described: bool) -> str:  # fmt: skip
    if not person:
        # Not flagged is never "confirmed population-level" (ADR 0025): it is the screen's reading, so it says so.
        return (
            "Probably not, by an automated reading: it seems to report totals for places or groups. "
            + CHECK_PAGE
        )
    if by_words:
        return (
            "Possibly: the publisher's own wording (its name, description or column names) suggests it. It isn't "
            "described or linked here and won't be loaded."
        )
    if not described:
        return (
            "Not fully checked: the publisher's description wasn't kept from an earlier check, so it's treated as "
            "possibly one row per person and won't be loaded."
        )
    if row.get("screen_version") != config.screen_version:
        return "Not yet checked, so it's treated as possibly one row per person and won't be loaded."
    return "Possibly, by an automated reading. It isn't described or linked here and won't be loaded."


def _small_counts(row: Mapping[str, str], config: discovery.Config) -> str:
    p = _float(row.get("suppression"))
    if row.get("screen_version") != config.screen_version or p is None or p < 0.5:
        return ""
    cut = " Only the start of its description was read." if row.get("description_cut") == "true" else ""
    return f"An automated reading of its description suggests small counts are hidden.{cut}"


def _loaded(row: Mapping[str, str], titles: Mapping[str, str]) -> str:
    source = row.get("overlap_source", "")
    if not source:
        return "No."
    return (
        f"Not under this name, but possibly the same data as {titles.get(source, source)}: their column names "
        "match. The figures themselves weren't compared."
    )


def discovered_rows(
    index: Index,
    config: discovery.Config,
    *,
    topic: str | None,
    today: date,
    agencies: Mapping[str, str],
    titles: Mapping[str, str],
) -> list[Row]:
    """Each listed dataset not already loaded, in plain words (agencies: portal host -> publisher's short name;
    titles: loaded source id -> its title)."""
    words = topic_words(topic)
    out: list[Row] = []
    for row in index.scored:
        if row.get("known") == "true":
            continue  # already loaded: list_sources has it
        cand = index.candidates.get((row.get("domain", ""), row.get("id", "")))
        # A row kept from an earlier run, after its portal's listing failed, has no publisher's metadata this run.
        described = cand is not None
        cand = cand or {}
        c = discovery.Candidate(
            domain=str(cand.get("domain") or row.get("domain", "")),
            id=str(cand.get("id") or row.get("id", "")),
            name=str(cand.get("name") or row.get("name", "")),
            description=str(cand.get("description") or ""),
            columns=tuple(str(x) for x in cand.get("columns") or ()),
            updated=str(cand.get("updated") or row.get("updated", "")),
            category=str(cand.get("category") or ""),
            license=str(cand.get("license") or ""),
            link=str(cand.get("link") or row.get("link", "")),
        )
        hits = _hits(words, " ".join([c.name, c.description, c.category])) if words else 0
        if words and not hits:
            continue
        who = agencies.get(c.domain.lower(), c.domain)
        # The publisher's own wording marks it whatever the screen said (a current screen answering "aggregated").
        by_words = discovery.person_level_wording(c, config)
        # Fails closed: the mark the run stored (which saw the description) counts too, and a row with no
        # description this run is marked unless that stored mark cleared it.
        stored = str(row.get("possibly_person_level", ""))
        person = (
            discovery.possibly_person_level(row, config, c)
            or stored == "True"
            or (not described and stored != "False")
        )
        if person:
            shown_cols = ", ".join(c.columns[:SHOWN_COLUMNS]) + (
                ", …" if len(c.columns) > SHOWN_COLUMNS else ""
            )
            what = WITHHELD + (f" Its columns: {shown_cols}." if shown_cols else "")
        elif not described:
            what = "The publisher's description wasn't kept from an earlier check; its link has it."
        else:
            what = c.description[:DESCRIPTION_CHARS] + ("…" if len(c.description) > DESCRIPTION_CHARS else "")
        status, _ = discovery.currency(c.updated, today, config)
        usefulness = _float(row.get("usefulness"))
        out.append(Row(
            hits,
            usefulness if usefulness is not None else -1.0,
            {
                "source": c.name,
                "published_by": who + (f" ({c.category})" if c.category else ""),
                "what_it_is": what,
                "how_current": how_current(c.updated, row.get("stated_frequency", ""), who, today, config),
                "loaded_here": _loaded(row, titles),
                "one_row_per_person": _person_words(person, row, config, by_words, described),
                "small_counts": "" if person else _small_counts(row, config),
                "automated_suggestion": _suggestion(row, config),
                "link": "" if person else c.link,
            },
            {
                "portal": c.domain,
                "dataset_id": c.id,
                "last_updated": c.updated,
                "stated_frequency": row.get("stated_frequency", ""),
                "currency": status,
                "overlap_source": row.get("overlap_source", ""),
                "possibly_person_level": person,
                "usefulness": usefulness,
                "role": row.get("role", ""),
                "infectious": _float(row.get("infectious")),
                "suppression": _float(row.get("suppression")),
                "rated_by_current_screen": row.get("screen_version") == config.screen_version,
            },
        ))  # fmt: skip
    return out


def _michigan_what(r: Mapping[str, str]) -> str:
    parts = [
        f"{label} {r[k].strip().rstrip('.')}"
        for k, label in (("topics", "Covers"), ("geography", "Area:"), ("years", "Years:"))
        if r.get(k, "").strip().rstrip(".")
    ]
    return ". ".join(parts) + "." if parts else "The maintainer's list doesn't describe it."


def michigan_rows(index: Index, config: discovery.Config, *, topic: str | None) -> list[Row]:
    """Each source in the maintainer's Michigan list, in the maintainer's own words. The list doesn't say whether a
    source holds one row per person, so that is said as not checked (and null in JSON), unless the list's own
    wording uses one of the config's person_level_terms, which marks it."""
    words = topic_words(topic)
    out: list[Row] = []
    for r in index.michigan:
        text = " ".join(r.get(k, "") for k in ("name", "publisher", "topics", "geography", "jurisdiction"))
        hits = _hits(words, text) if words else 0
        if words and not hits:
            continue
        wording = discovery.Candidate(
            domain="", id="", name=r.get("name", ""), updated="", category="", license="", link="", columns=(),
            description=" ".join(r.get(k, "") for k in ("topics", "access", "export_route", "suppression_notes")),
        )  # fmt: skip
        person = discovery.person_level_wording(wording, config)
        priority = _float(r.get("priority"))
        cadence = r.get("update_cadence", "").strip().rstrip(".")
        notes = r.get("suppression_notes", "").strip().rstrip(".")
        out.append(Row(
            hits,
            -priority if priority is not None else float("-inf"),
            {
                "source": r.get("name", ""),
                "published_by": r.get("publisher", ""),
                "what_it_is": WITHHELD if person else _michigan_what(r),
                "how_current": f"The maintainer's list says: {cadence}." if cadence
                else "The maintainer's list doesn't say how often it's updated.",
                "loaded_here": "Not checked against what's loaded.",
                "one_row_per_person": "Possibly: the maintainer's list's wording suggests it. It isn't described or "
                "linked here." if person else f"Not checked: the maintainer's list doesn't say. {CHECK_PAGE}",
                "small_counts": f"The maintainer's list says: {notes}." if notes and not person else "",
                "automated_suggestion": f"From {MICHIGAN_INDEX}, not an automated screen.",
                "link": "" if person else r.get("url", ""),
            },
            {"portal": "michigan_index", "dataset_id": "", "priority": priority, "access": r.get("access", ""),
             "possibly_person_level": True if person else None},
        ))  # fmt: skip
    return out


def _dashboard_row(records: Sequence[Mapping[str, str]], hits: int) -> Row:
    """One row for a dashboard: every view of one Tableau workbook together, with its tabs."""
    r = records[0]
    title = r.get("page_title", "").strip() or r.get("dashboard_url", "")
    platform = r.get("platform", "").strip() or "dashboard"
    page = r.get("page_url", "").strip()
    seen = min((v for x in records if (v := x.get("first_seen", "").strip())), default="")
    what = f"A {platform} dashboard found on a health page the weekly scan opened"
    what = f"{what} ({page})." if page else f"{what}."
    tabs = dict.fromkeys(t for x in records for t in x.get("tabs", "").split("; ") if t.strip())
    if tabs:
        what = f"{what} Its tabs: {'; '.join(tabs)}."
    if len(records) > 1:
        what = f"{what} The scan found {len(records)} views of it; the link is one of them."
    first = f" It first saw the link on {day_words(seen)}." if day_words(seen) else ""
    return Row(
        hits,
        0.0,
        {
            "source": title,
            "published_by": r.get("publisher", "").strip() or "The scan record doesn't name the publisher.",
            "what_it_is": what,
            "how_current": f"Not known: the scan doesn't read the publisher's own date.{first}",
            "loaded_here": "No.",
            "one_row_per_person": f"Not checked: the scan records the dashboard's address only. {CHECK_PAGE}",
            "small_counts": "",
            "automated_suggestion": f"From {DASHBOARD_SCAN}, not an automated screen.",
            "link": r.get("dashboard_url", ""),
        },
        {
            "portal": "dashboard_scan",
            "dataset_id": r.get("dashboard_url", ""),
            "first_seen": seen,
            "possibly_person_level": None,
        },
    )


def dashboard_rows(index: Index, *, topic: str | None) -> list[Row]:
    """Dashboards the weekly scan found that the catalog does not already hold, one row per Tableau workbook.
    Finding one never loads it. The publisher is the name the scan wrote on the record, and the scan states no
    publisher date, so none is given. Failures stay in the private index for the maintainer."""
    words = topic_words(topic)
    books: dict[str, list[Mapping[str, str]]] = {}
    for r in index.dashboards:
        if not r.get("held_by", "").strip():
            books.setdefault(r.get("workbook", "").strip() or r.get("dashboard_url", ""), []).append(r)
    out: list[Row] = []
    for records in books.values():
        fields = ("page_title", "dashboard_url", "page_url", "platform", "tabs")
        text = " ".join(r.get(k, "") for r in records for k in fields)
        hits = _hits(words, text) if words else 0
        if words and not hits:
            continue
        out.append(_dashboard_row(records, hits))
    return out


def ranked(*lists: Iterable[Row]) -> list[Row]:
    """Most topic words first; then each list (the discovery run by usefulness, the Michigan list by its priority,
    the dashboard scan as found) is ranked on its own scale and the lists are interleaved, best with best, so
    none sinks below the others."""
    placed: list[tuple[int, int, Row]] = []
    for which, rows in enumerate(lists):
        seen: dict[int, int] = {}  # place within the list among rows with as many topic words
        for r in sorted(rows, key=lambda r: (-r.hits, -r.rank, r.plain["source"])):
            seen[r.hits] = seen.get(r.hits, -1) + 1
            placed.append((seen[r.hits], which, r))
    return [r for _, _, r in sorted(placed, key=lambda p: (-p[2].hits, p[0], p[1]))]
