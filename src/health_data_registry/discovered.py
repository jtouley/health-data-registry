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

COLUMNS: Final = [
    "found_in",
    "name",
    "publisher",
    "what_it_is",
    "columns",
    "last_updated",
    "currency",
    "stated_frequency",
    "already_loaded",
    "person_level",
    "suppression",
    "automated_screen",
    "link",
]
SCREEN_LABEL: Final = "automated screen, a suggestion not checked by a person"
PERSON_LEVEL: Final = (
    "may hold one row per person: listed by name and column names only, and never loaded (the publisher's own "
    "description is withheld here; the link has it)"
)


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


def _screen_words(row: Mapping[str, str], config: discovery.Config) -> str:
    """The screen's answers in plain words, labelled; or why there are none from this screen."""
    if row.get("screen_version") != config.screen_version:
        return f"not screened by the current screen yet ({SCREEN_LABEL} when it is)"
    parts = []
    useful = _float(row.get("usefulness"))
    if useful is not None:
        parts.append(f"usefulness {useful:.1f} on a 0 to 4 scale")
    if row.get("role"):
        parts.append(f"role: {row['role']}")
    infectious = _float(row.get("infectious"))
    if infectious is not None:
        parts.append(f"about infectious disease: {round(infectious * 100)}% likely")
    return f"{SCREEN_LABEL}: " + "; ".join(parts) if parts else f"{SCREEN_LABEL}: no answer"


def _suppression_words(row: Mapping[str, str], config: discovery.Config) -> str:
    if row.get("screen_version") != config.screen_version:
        return ""
    p = _float(row.get("suppression"))
    if p is None:
        return ""
    said = "may say" if p >= 0.5 else "doesn't seem to say"
    cut = " (only the start of the description was read)" if row.get("description_cut") == "true" else ""
    return f"the publisher's description {said} that small counts are suppressed ({SCREEN_LABEL}){cut}"


def _loaded_words(row: Mapping[str, str]) -> str:
    source = row.get("overlap_source", "")
    if not source:
        return "no"
    shared = row.get("overlap_shared", "")
    return (
        f"possibly the same data as {source}: its columns include all {shared} that {source}'s contract reads "
        "(column names only; the values were not compared)"
    )


def discovered_rows(
    index: Index, config: discovery.Config, *, topic: str | None, today: date
) -> list[tuple[int, float, list[Any]]]:
    """(topic hits, rank, row) for each listed dataset not already loaded."""
    words = _words(topic or "")
    out: list[tuple[int, float, list[Any]]] = []
    for row in index.scored:
        if row.get("known") == "true":
            continue  # already loaded: list_sources has it
        cand = index.candidates.get((row.get("domain", ""), row.get("id", "")), {})
        candidate = discovery.Candidate(
            domain=str(cand.get("domain") or row.get("domain", "")),
            id=str(cand.get("id") or row.get("id", "")),
            name=str(cand.get("name") or row.get("name", "")),
            description=str(cand.get("description") or ""),
            columns=tuple(str(c) for c in cand.get("columns") or ()),
            updated=str(cand.get("updated") or row.get("updated", "")),
            category=str(cand.get("category") or ""),
            license=str(cand.get("license") or ""),
            link=str(cand.get("link") or row.get("link", "")),
        )
        hits = (
            _hits(words, " ".join([candidate.name, candidate.description, candidate.category]))
            if words
            else 0
        )
        if words and not hits:
            continue
        person = discovery.possibly_person_level(row, config, candidate)
        _, currency = discovery.currency(candidate.updated, today, config)
        shown = candidate.description[:DESCRIPTION_CHARS] + (
            "…" if len(candidate.description) > DESCRIPTION_CHARS else ""
        )
        out.append((
            hits,
            _float(row.get("usefulness")) or -1.0,
            [
                f"the {candidate.domain} catalog",
                candidate.name,
                candidate.category or candidate.domain,
                "" if person else shown,
                "; ".join(candidate.columns[:SHOWN_COLUMNS]) + (" …" if len(candidate.columns) > SHOWN_COLUMNS else ""),
                candidate.updated[:10],
                currency,
                row.get("stated_frequency", ""),
                _loaded_words(row),
                PERSON_LEVEL if person else "",
                "" if person else _suppression_words(row, config),
                _screen_words(row, config),
                candidate.link,
            ],
        ))  # fmt: skip
    return out


def michigan_rows(index: Index, *, topic: str | None) -> list[tuple[int, float, list[Any]]]:
    """(topic hits, rank, row) for each source in the maintainer's Michigan index, as the maintainer wrote it."""
    words = _words(topic or "")
    out: list[tuple[int, float, list[Any]]] = []
    for r in index.michigan:
        text = " ".join(r.get(k, "") for k in ("name", "publisher", "topics", "geography", "jurisdiction"))
        hits = _hits(words, text) if words else 0
        if words and not hits:
            continue
        what = "; ".join(
            f"{label}: {r[k]}" for k, label in (("topics", "topics"), ("geography", "places"), ("years", "years"))
            if r.get(k)
        )  # fmt: skip
        priority = _float(r.get("priority"))
        out.append((
            hits,
            -(priority if priority is not None else 9.0),
            [
                "the maintainer's index of Michigan sources",
                r.get("name", ""),
                r.get("publisher", ""),
                what,
                "",
                "",
                f"as the index states it: {r['update_cadence']}" if r.get("update_cadence") else "",
                "",
                "not checked against the loaded sources",
                "",
                r.get("suppression_notes", ""),
                f"how it can be read: {r['access']}" if r.get("access") else "",
                r.get("url", ""),
            ],
        ))  # fmt: skip
    return out


def ranked(rows: Iterable[tuple[int, float, list[Any]]]) -> list[list[Any]]:
    """Most topic words first, then the highest rank (usefulness, or the index's priority)."""
    return [r for _, _, r in sorted(rows, key=lambda x: (-x[0], -x[1], str(x[2][1])))]
