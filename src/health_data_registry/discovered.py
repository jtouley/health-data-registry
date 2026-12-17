"""What public data exists that the registry hasn't loaded yet: the read side of dataset discovery (ADR 0025).

The weekly discovery job writes its runs to the private ops dataset ``health-data-registry-ops-source-index``
(``discovery/latest/``); the same dataset holds the maintainer's hand-built index of Michigan sources
(``latest/sources.csv``). This module reads both, from a local copy in the lake (``<lake>/ops/source-index/``) when
there is one, else from the private hub dataset with the server's read-only private token, the way the private
stores are read (private.py): a dataset that isn't private is never read.

What a physician is shown, per dataset not yet loaded:

- the publisher's own description and the dataset's link (withheld, with the reason, for a dataset that may hold
  one row per person: it is listed by name and column names only, hard rule 4);
- the data's last-updated date and its currency in plain words, and the update frequency the publisher states;
- whether it may be the same data as a loaded source (column names only, values never compared);
- the automated screen's suggestion, labelled as such, never as a fact (hard rule 9).

Nothing here loads a dataset: adding one is still a reviewed catalog entry and contract.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import shutil
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Final

from health_data_registry import discovery, naming

logger = logging.getLogger(__name__)

INDEX_JOB: Final = "source-index"
LOCAL_DIR: Final = Path("ops") / INDEX_JOB
HUB_CACHE: Final = Path("ops") / "_hub" / INDEX_JOB
SCORED: Final = "discovery/latest/scored.csv"
CANDIDATES: Final = "discovery/latest/candidates.json"
RUN: Final = "discovery/latest/run.json"
MICHIGAN: Final = "latest/sources.csv"
FILES: Final = (SCORED, CANDIDATES, RUN, MICHIGAN)
TOKEN_ENV: Final = "HDR_PRIVATE_HF_TOKEN"  # noqa: S105 - the name of an environment variable, not a secret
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


@dataclass
class Index:
    """The discovery run and the Michigan index, as read; where from, for the answer's notes."""

    scored: list[dict[str, str]] = field(default_factory=list)
    candidates: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    run: dict[str, Any] = field(default_factory=dict)
    michigan: list[dict[str, str]] = field(default_factory=list)
    where: str = "local"


Downloader = Callable[[str, str, Path], None]


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return [dict(r) for r in csv.DictReader(f)]


def _read_folder(folder: Path, where: str) -> Index | None:
    if not any((folder / f).is_file() for f in FILES):
        return None
    index = Index(scored=_read_csv(folder / SCORED), michigan=_read_csv(folder / MICHIGAN), where=where)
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


def _hf_download(repo: str, token: str, local_dir: Path) -> None:  # pragma: no cover - network
    from huggingface_hub import HfApi, snapshot_download

    from health_data_registry.private import require_private_repo

    revision = require_private_repo(repo, HfApi(token=token))
    snapshot_download(
        repo,
        repo_type="dataset",
        token=token,
        local_dir=str(local_dir),
        revision=revision,
        allow_patterns=list(FILES),
    )


_read_at: dict[str, float] = {}


def read_index(lake: Path, *, downloader: Downloader | None = None) -> Index | None:
    """The index: a local copy first, then the private hub dataset (cached for HUB_TTL_S); None when neither."""
    local = _read_folder(lake / LOCAL_DIR, "local")
    if local is not None:
        return local
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        return None
    repo = naming.ops_dataset(INDEX_JOB, naming.private_owner())
    cache = lake / HUB_CACHE
    if time.monotonic() - _read_at.get(repo, -HUB_TTL_S) >= HUB_TTL_S or not cache.is_dir():
        fresh = cache.with_name(f".{cache.name}.new")
        shutil.rmtree(fresh, ignore_errors=True)
        fresh.mkdir(parents=True, mode=0o700)
        try:
            (downloader or _hf_download)(repo, token, fresh)
        except Exception as e:  # noqa: BLE001 - not created, not visible, not private or not reached: say so
            shutil.rmtree(fresh, ignore_errors=True)
            logger.warning("the discovery index %s couldn't be read (%s)", repo, type(e).__name__)
            return None
        shutil.rmtree(cache, ignore_errors=True)
        fresh.rename(cache)
        _read_at[repo] = time.monotonic()
    return _read_folder(cache, "hub")


# ------------------------------------------------------------------------------------------------- the answer


@dataclass
class Row:
    """One source in plain words, with its raw values beside them for fmt="json"."""

    hits: int
    rank: float
    plain: dict[str, str]
    codes: dict[str, Any]


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2]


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
    """'CDC says weekly; last updated in September 2026', from the publisher's own dates and words."""
    status, _ = discovery.currency(updated, today, config)
    month = _month(updated)
    parts = [f"{who} says {frequency.strip().lower()}"] if frequency.strip() else []
    if status == "unknown" or not month:
        parts.append(f"{who} doesn't say when it was last updated")
    elif status == "stale":
        parts.append(f"not updated since {month}")
    else:
        parts.append(f"last updated in {month}")
    text = "; ".join(parts)
    return text[:1].upper() + text[1:] + "."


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


def _person_words(person: bool, row: Mapping[str, str], config: discovery.Config, by_words: bool) -> str:
    if not person:
        return "No: it reports totals for places or groups."
    if by_words:
        return "Possibly: the publisher's own description suggests it. It isn't described here and won't be loaded."
    if row.get("screen_version") != config.screen_version:
        return "Not yet checked, so it's treated as possibly one row per person and won't be loaded."
    return "Possibly, by an automated reading. It isn't described here and won't be loaded."


def _small_counts(row: Mapping[str, str], config: discovery.Config) -> str:
    p = _float(row.get("suppression"))
    if row.get("screen_version") != config.screen_version or p is None or p < 0.5:
        return ""
    cut = " Only the start of its description was read." if row.get("description_cut") == "true" else ""
    return f"Its description may say small counts are hidden (an automated reading).{cut}"


def _loaded(row: Mapping[str, str], titles: Mapping[str, str]) -> str:
    source = row.get("overlap_source", "")
    if not source:
        return "No."
    return (
        f"Not under this name, but possibly the same data as {titles.get(source, source)}: its columns match. The "
        "figures themselves weren't compared."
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
    words = _words(topic or "")
    out: list[Row] = []
    for row in index.scored:
        if row.get("known") == "true":
            continue  # already loaded: list_sources has it
        cand = index.candidates.get((row.get("domain", ""), row.get("id", "")), {})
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
        by_words = discovery.possibly_person_level(
            {"screen_version": config.screen_version, "population_level": "1"}, config, c
        )
        person = discovery.possibly_person_level(row, config, c)
        if person:
            shown_cols = ", ".join(c.columns[:SHOWN_COLUMNS]) + (
                ", …" if len(c.columns) > SHOWN_COLUMNS else ""
            )
            what = "Not described here, as it may hold one row per person." + (
                f" Its columns: {shown_cols}." if shown_cols else ""
            )
        else:
            what = c.description[:DESCRIPTION_CHARS] + ("…" if len(c.description) > DESCRIPTION_CHARS else "")
        status, _ = discovery.currency(c.updated, today, config)
        out.append(Row(
            hits,
            _float(row.get("usefulness")) or -1.0,
            {
                "source": c.name,
                "published_by": who + (f" ({c.category})" if c.category else ""),
                "what_it_is": what,
                "how_current": how_current(c.updated, row.get("stated_frequency", ""), who, today, config),
                "loaded_here": _loaded(row, titles),
                "one_row_per_person": _person_words(person, row, config, by_words),
                "small_counts": "" if person else _small_counts(row, config),
                "automated_suggestion": _suggestion(row, config),
                "link": c.link,
            },
            {
                "portal": c.domain,
                "dataset_id": c.id,
                "last_updated": c.updated,
                "stated_frequency": row.get("stated_frequency", ""),
                "currency": status,
                "overlap_source": row.get("overlap_source", ""),
                "possibly_person_level": person,
                "usefulness": _float(row.get("usefulness")),
                "role": row.get("role", ""),
                "infectious": _float(row.get("infectious")),
                "suppression": _float(row.get("suppression")),
                "rated_by_current_screen": row.get("screen_version") == config.screen_version,
            },
        ))  # fmt: skip
    return out


def michigan_rows(index: Index, *, topic: str | None) -> list[Row]:
    """Each source in the maintainer's Michigan list, in the maintainer's own words."""
    words = _words(topic or "")
    out: list[Row] = []
    for r in index.michigan:
        text = " ".join(r.get(k, "") for k in ("name", "publisher", "topics", "geography", "jurisdiction"))
        hits = _hits(words, text) if words else 0
        if words and not hits:
            continue
        what = ". ".join(
            f"{label} {r[k]}" for k, label in (("topics", "Covers"), ("geography", "For"), ("years", "Years:"))
            if r.get(k)
        ) + "."  # fmt: skip
        priority = _float(r.get("priority"))
        out.append(Row(
            hits,
            -(priority if priority is not None else 9.0),
            {
                "source": r.get("name", ""),
                "published_by": r.get("publisher", ""),
                "what_it_is": what,
                "how_current": f"The maintainer's list says: {r['update_cadence']}." if r.get("update_cadence") else "",
                "loaded_here": "Not checked against what's loaded.",
                "one_row_per_person": "",
                "small_counts": f"The maintainer's list says: {r['suppression_notes']}." if r.get("suppression_notes")
                else "",
                "automated_suggestion": f"From {MICHIGAN_INDEX}, not an automated screen.",
                "link": r.get("url", ""),
            },
            {"portal": "michigan_index", "dataset_id": "", "priority": priority, "access": r.get("access", "")},
        ))  # fmt: skip
    return out


def ranked(rows: Iterable[Row]) -> list[Row]:
    """Most topic words first, then the highest rank (usefulness, or the list's priority)."""
    return sorted(rows, key=lambda r: (-r.hits, -r.rank, r.plain["source"]))
