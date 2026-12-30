"""OpenAlex works, asked for by id (ADR 0032): the request addresses and what an answer holds.

OpenAlex (openalex.org) is an open index of scholarly works; a meeting abstract and the paper that followed it are
separate works there. Read on 26 Dec 2026:

- "Every record is released under a CC0 public-domain license" (help.openalex.org/access/pricing). The same site
  says it "does not ship plaintext abstracts for legal reasons" (help.openalex.org/data/works/attributes), so no
  abstract is ever asked for.
- A filter request takes up to 100 values joined by ``|`` and costs $0.0001; a single record is free; a free key has
  $1 of use a day (help.openalex.org/api/authentication, /access/example-costs). Each answer says what it cost
  (``meta.cost_usd``).
- Retracted and withdrawn works are left out of lists unless ``include_pulled=true``
  (help.openalex.org/data/works/pulled).

Values are kept as sent, a nested or repeated one as JSON. One exception, as the PubMed records keep only an
author's names: of each authorship this keeps the position, the printed name and the author's id, name and ORCID,
and leaves affiliations and institutions in the raw answer, which is kept whole.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from health_data_registry.adapters import LayoutError
from health_data_registry.adapters.doi_abstracts import normalize_doi

HOST = "api.openalex.org"
# Under fetch.MAX_URL_LENGTH (4096), with room for the fields asked for.
MAX_FILTER_CHARS = 3200
_AUTHORSHIP = ("author_position", "raw_author_name")
_AUTHOR = ("id", "display_name", "orcid")


class OpenAlexLayoutError(LayoutError):
    """OpenAlex answered in a shape this adapter doesn't read; nothing from that answer is kept."""

    def __init__(self, what: str) -> None:
        self.what = what  # never a value of the answer's
        super().__init__(
            f"OpenAlex answered in a shape the harvester doesn't read ({what}), so nothing from that answer was kept."
        )


def askable(kind: str, value: object) -> str | None:
    """The id as it is asked for and matched: a bare lower-case DOI, or a PMID's digits. None for a value that
    can't be asked for in a filter (a DOI holding ``|`` or a comma, which the filter reads as OR and AND)."""
    if kind == "pmid":
        text = str(value or "").strip()
        return text if text.isdigit() else None
    doi = normalize_doi(value)
    return None if doi is None or "|" in doi or "," in doi else doi


def batches(values: Sequence[str], size: int) -> list[list[str]]:
    """``values`` in order, at most ``size`` to a request and no request longer than the fetcher takes."""
    out: list[list[str]] = []
    length = 0
    for value in values:
        added = len(quote(value, safe="/:")) + 1
        if not out or len(out[-1]) >= size or length + added > MAX_FILTER_CHARS:
            out.append([])
            length = 0
        out[-1].append(value)
        length += added
    return out


def works_url(base: str, kind: str, values: Sequence[str], select: Sequence[str]) -> str:
    query = urlencode(
        {
            "filter": f"{kind}:{'|'.join(values)}",
            "per_page": "100",
            "include_pulled": "true",
            "select": ",".join(select),
        },
        safe=":|/,",
    )
    return f"{base.rstrip('/')}/works?{query}"


def author_works_url(
    base: str, authors: Sequence[str], first: str, last: str, select: Sequence[str], cursor: str
) -> str:
    """The works any of ``authors`` is on, published from ``first`` to ``last``, a page at a time."""
    query = urlencode(
        {
            "filter": f"authorships.author.id:{'|'.join(authors)},from_publication_date:{first},"
            f"to_publication_date:{last}",
            "per_page": "100",
            "include_pulled": "true",
            "select": ",".join(select),
            "cursor": cursor,
        },
        safe=":|/,*",
    )
    return f"{base.rstrip('/')}/works?{query}"


def work_ids(held: Any) -> list[str]:
    """A lookup row's ``work_ids`` as a list."""
    return list(json.loads(held or "[]"))


def walk_of(url: str) -> tuple[int, tuple[str, ...]]:
    """(the abstracts' year, the authors) of one page address ``author_works_url`` made."""
    authors, first, _last = parse_qs(urlsplit(url).query)["filter"][0].split(",")
    return int(first.partition(":")[2][:4]) + 1, tuple(authors.partition(":")[2].split("|"))


def next_cursor(content: bytes) -> str | None:
    """Where the next page starts; None after the last."""
    body = _json(content, "not JSON")
    meta = body.get("meta") if isinstance(body, Mapping) else None
    if not isinstance(meta, Mapping) or "next_cursor" not in meta:
        raise OpenAlexLayoutError("a page that doesn't say where the next one starts")
    cursor = meta["next_cursor"]
    return None if cursor is None else str(cursor)


def author_key(author_id: Any) -> str | None:
    """``https://openalex.org/A123`` as ``A123``; None for anything else."""
    key = str(author_id or "").rsplit("/", 1)[-1]
    return key if key.startswith("A") and key[1:].isdigit() else None


def authors_of(work: Any) -> list[tuple[str, str]]:
    """(position, author key) of each authorship of a work that names an author, as sent or as stored."""
    authorships = work.get("authorships") if isinstance(work, Mapping) else None
    if isinstance(authorships, str):
        authorships = _json(authorships.encode(), "authorships that are not JSON")
    out = []
    for entry in authorships if isinstance(authorships, list) else []:
        author = entry.get("author") if isinstance(entry, Mapping) else None
        key = author_key(author.get("id")) if isinstance(author, Mapping) else None
        if key:
            out.append((str(entry.get("author_position") or ""), key))
    return out


def asked_of(url: str) -> tuple[str, list[str]]:
    """(doi or pmid, the ids) a ``works_url`` asks for."""
    kind, _, values = parse_qs(urlsplit(url).query)["filter"][0].partition(":")
    return kind, values.split("|")


def rate_limit_url(base: str) -> str:
    return f"{base.rstrip('/')}/rate-limit"


def _json(content: bytes, what: str) -> Any:
    try:
        return json.loads(content)
    except ValueError as e:
        raise OpenAlexLayoutError(what) from e


def _money(value: Any) -> float:
    """A sum of US dollars as OpenAlex states one. NaN, infinity or a negative one is not a sum, so it is
    refused."""
    got = float(value)
    if not (math.isfinite(got) and got >= 0):
        raise OpenAlexLayoutError("a sum of money that is not a number of 0 or more")
    return got


def parse_works(content: bytes) -> tuple[int, float | None, list[Any]]:
    """(how many works match, what the request cost in US dollars, the works on this page). The cost is only
    counted (telemetry), so one that isn't stated, or isn't a sum, is None and the works are still read."""
    body = _json(content, "not JSON")
    try:
        meta, works = body["meta"], body["results"]
        count = int(meta["count"])
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise OpenAlexLayoutError("no results") from e
    if not isinstance(works, list):
        raise OpenAlexLayoutError("results that are not a list")
    try:
        cost: float | None = _money(meta["cost_usd"])
    except (KeyError, TypeError, ValueError):
        cost = None
    return count, cost, works


def work_url(base: str, key: str) -> str:
    """One work's own record, which is free and names every author (a list stops at 100)."""
    return f"{base.rstrip('/')}/works/{key}?select=authorships"


def author_count(content: bytes) -> int:
    body = _json(content, "not JSON")
    authors = body.get("authorships") if isinstance(body, Mapping) else None
    if not isinstance(authors, list):
        raise OpenAlexLayoutError("a work with no list of authors")
    return len(authors)


def account_remaining(content: bytes) -> float:
    """What is left of the account's free day, from ``/rate-limit``. That answer shows part of the key, so it is
    read and never kept."""
    body = _json(content, "not JSON from the rate-limit endpoint")
    try:
        return _money(body["rate_limit"]["daily_remaining_usd"])
    except (KeyError, TypeError, ValueError) as e:
        raise OpenAlexLayoutError("no remaining budget") from e


def work_key(work_id: Any) -> str:
    """``https://openalex.org/W123`` as ``W123``."""
    key = str(work_id).rsplit("/", 1)[-1]
    if not (key.startswith("W") and key[1:].isdigit()):
        raise OpenAlexLayoutError("a result whose id is not a work id")
    return key


def ids_of(work: Any) -> dict[str, str | None]:
    """The DOI and PMID a work is found by, each as ``askable`` writes it, to match an answer to what was asked."""
    work = work if isinstance(work, Mapping) else {}
    ids = work.get("ids")
    ids = ids if isinstance(ids, Mapping) else {}
    pmid = str(ids.get("pmid") or "").rstrip("/").rsplit("/", 1)[-1]
    return {"doi": normalize_doi(work.get("doi")), "pmid": pmid if pmid.isdigit() else None}


def _sent(value: Any) -> str | None:
    """A value as sent, as text; a list or object as JSON; None for a missing one."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _authorship(entry: Mapping[str, Any]) -> dict[str, Any]:
    author = entry.get("author") or {}
    return {
        **{k: entry.get(k) for k in _AUTHORSHIP},
        "author": {k: author.get(k) for k in _AUTHOR},
    }


def record(work: Mapping[str, Any], fields: Sequence[str]) -> dict[str, str | None]:
    """One work's asked fields, keyed by OpenAlex's own names."""
    out: dict[str, str | None] = {}
    for name in fields:
        value = work.get(name)
        if name == "authorships" and value is not None:
            if not isinstance(value, list) or not all(isinstance(a, Mapping) for a in value):
                raise OpenAlexLayoutError("authorships that are not a list")
            value = [_authorship(a) for a in value]
        out[name] = _sent(value)
    return out
