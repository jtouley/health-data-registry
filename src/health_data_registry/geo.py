"""Place names: one place, whatever the publisher calls it ("Michigan", "MI", "MICHIGAN", FIPS 26; "Brazil", "BRA").

GBD location names for US states are the plain state names, "United States" for the nation, and the territories'
own GBD names (the names the IHME GBD connector accepts in `locations=[...]`, checked with its lookup_term on
2 Dec 2026). The territories are places of their own, never part of "United States": what a publisher's national
row includes is that publisher's own scope, declared in its contract (nationalLabels) or semantic model
(national_scope), never assumed here.

The names, codes, aliases and cities are declared in contracts/reference/places.odcs.yaml and read at run time;
none is written here. Which list a source's place column uses, and which of its labels is its national figure, is
declared per source, never written here.
"""

from __future__ import annotations

import functools
import os
from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Place:
    name: str  # also the GBD location name
    postal: str
    fips: str
    level: str  # nation | state (a state or DC) | territory


@dataclass(frozen=True)
class Country:
    name: str
    iso3: str


REFERENCE = Path("contracts") / "reference" / "places.odcs.yaml"


def _reference_path() -> Path:
    """The place reference contract: under HDR_REGISTRY when set, else the repo checkout, else the wheel's copy
    (pyproject packs contracts/ as health_data_registry/_registry/contracts, as registry.default_root reads)."""
    here = Path(__file__).resolve()
    env = os.environ.get("HDR_REGISTRY")
    for root in ([Path(env)] if env else []) + [here.parents[2], here.parent / "_registry"]:
        if (root / REFERENCE).is_file():
            return root / REFERENCE
    raise RuntimeError(f"no {REFERENCE} found: the place names are declared there")


@dataclass(frozen=True)
class _Index:
    nation: Place
    places: tuple[Place, ...]
    by_key: dict[str, Place]
    countries: dict[str, Country | None]
    cities: dict[
        str, tuple[str, str]
    ]  # any name of a city, lower case -> (its name, the postal code of its state)


def _key(text: str) -> str:
    return " ".join(str(text).strip().lower().replace("_", " ").split())


@functools.cache
def _load() -> _Index:
    """The places property of contracts/reference/places.odcs.yaml, indexed once, on first use."""
    doc = yaml.safe_load(_reference_path().read_text(encoding="utf-8"))
    value = next(cp["value"] for cp in doc.get("customProperties") or [] if cp.get("property") == "places")
    n = value["nation"]
    nation = Place(str(n["name"]), str(n["postal"]), str(n["fips"]), "nation")
    places = (
        (nation,)
        + tuple(Place(str(a), str(b), str(c), "state") for a, b, c in value["states"])
        + tuple(Place(str(a), str(b), str(c), "territory") for a, b, c in value["territories"])
    )
    by_key = {_key(k): p for p in places for k in (p.name, p.postal, p.fips)}
    countries: dict[str, Country | None] = {}
    for code, name in value["countries"]:
        countries[_key(code)] = countries[_key(name)] = Country(str(name), str(code))
    # "Bolivia, Plurinational State of" is written "Bolivia"; a short name two countries share ("Korea") names
    # neither, and a short name never replaces another country's own name or code.
    short: dict[str, set[str]] = {}
    for code, name in value["countries"]:
        short.setdefault(_key(str(name).split(",")[0].split(" (")[0]), set()).add(_key(code))
    for words, codes in short.items():
        if words not in countries:
            countries[words] = countries[next(iter(codes))] if len(codes) == 1 else None
    for words, code in (value.get("aliases") or {}).items():
        if _key(code) in by_key:
            by_key[_key(words)] = by_key[_key(code)]
        else:
            countries[_key(words)] = countries[_key(code)]
    cities = {
        _key(n): (str(c["name"]), str(c["state"]))
        for c in value.get("cities") or []
        for n in [c["name"], *c.get("aliases", [])]
    }
    return _Index(nation, places, by_key, countries, cities)


def nation() -> str:
    """The nation's name (also its GBD location name), from the reference contract."""
    return _load().nation.name


def places() -> tuple[Place, ...]:
    """The nation, the states and DC, and the territories, from the reference contract."""
    return _load().places


def place_name(text: str) -> str | None:
    """The one name of any place the reference list knows, however it is written: the nation, a state or territory
    ("MI", "Michigan"), a declared city ("City of Detroit" -> "Detroit") or a country ("BRA" -> "Brazil"); None
    otherwise. Two labels name the same place exactly when their place_name is the same."""
    p = place(text)
    if p is not None:
        return p.name
    city = _load().cities.get(_key(text))
    if city is not None:
        return city[0]
    c = country(text)
    return c.name if c is not None else None


def place(text: str) -> Place | None:
    """The place a publisher's or a clinician's label means, or None if it isn't the nation, a state or a
    territory (names, postal codes, FIPS codes and the aliases the reference contract declares)."""
    return _load().by_key.get(_key(text))


def containing_state(text: str) -> Place | None:
    """The state or territory a smaller place is written in ("Travis County, Texas", "Travis County TX"), or the
    one a declared city is in ("Detroit"), else None.

    Read only from the words given and the declared cities: the last comma-separated part, else the last one or
    two words, must name a state. A bare county name is never guessed into a state, and a state name alone is not
    "contained".
    """
    raw = str(text).strip()
    if place(raw) is not None:
        return None
    city = _load().cities.get(_key(raw.replace(",", " ")))
    if city is not None:
        return place(city[1])
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    candidates = [parts[-1]] if len(parts) > 1 else []
    words = raw.replace(",", " ").split()
    candidates += [" ".join(words[-n:]) for n in (3, 2, 1) if len(words) > n]
    for c in candidates:
        p = place(c)
        if p is not None and p.level in ("state", "territory"):
            return p
    return None


def country(text: str) -> Country | None:
    """The country a name or ISO 3166-1 alpha-3 code means ("Brazil", "BRA", "Bolivia"), or None. The United
    States is the nation (place), not a country here."""
    return _load().countries.get(_key(text))
