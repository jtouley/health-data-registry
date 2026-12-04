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

import difflib
import functools
import os
import re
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
class City:
    name: str
    key: str  # its conformed key: the part of a bigger place it is
    aliases: tuple[str, ...] = ()  # lower case


@dataclass(frozen=True)
class Region:
    """A group of places a publisher reports as one row: a WHO region, WHO's global figure, or an HHS region."""

    code: str  # WHO's code (AFR, GLOBAL) or the HHS region's number
    name: str  # "African Region", "Global", "HHS Region 5"
    kind: str  # who_region | global | hhs_region
    members: tuple[
        str, ...
    ] = ()  # ISO3 codes (a WHO region) or postal codes (an HHS region); none for global


@dataclass(frozen=True)
class _Index:
    nation: Place
    places: tuple[Place, ...]
    by_key: dict[str, Place]
    countries: dict[str, Country | None]
    cities: dict[
        str, tuple[str, str]
    ]  # any name of a city, lower case -> (its name, the postal code of its state)
    city_list: tuple[City, ...]
    aliases: dict[str, Place]  # the reference contract's aliases for the nation, a state or a territory
    label_only: frozenset[str]  # aliases that are whole-cell labels only, never read in a question's words
    who_areas: dict[str, Region]  # any code or name of a WHO region or of the globe, lower case -> the region
    hhs: dict[str, Region]  # "region 5", "hhs region 5" -> the HHS region


def _key(text: str) -> str:
    return " ".join(str(text).strip().lower().replace("_", " ").split())


# How a clinician says which of two places with one name is meant: "Georgia (country)", "Georgia (US state)".
_QUALIFIERS = {"(country)": "country", "(the country)": "country", "(us state)": "state", "(state)": "state"}


def _qualified(text: str) -> tuple[str, str | None]:
    """The lookup key of a place label and the kind of place it says it is ('country' or 'state'), if it says."""
    k = _key(text)
    for tail, kind in _QUALIFIERS.items():
        if k.endswith(" " + tail):
            return k[: -len(tail) - 1].strip(), kind
    return k, None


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
    aliases: dict[str, Place] = {}
    for words, code in (value.get("aliases") or {}).items():
        if _key(code) in by_key:
            by_key[_key(words)] = aliases[_key(words)] = by_key[_key(code)]
        else:
            countries[_key(words)] = countries[_key(code)]
    declared = value.get("cities") or []
    cities = {
        _key(n): (str(c["name"]), str(c["state"]))
        for c in declared
        for n in [c["name"], *c.get("aliases", [])]
    }
    city_list = tuple(
        City(str(c["name"]), str(c["key"]), tuple(_key(a) for a in c.get("aliases", []))) for c in declared
    )
    label_only = frozenset(_key(w) for w in value.get("labelOnlyAliases") or [])
    who_areas: dict[str, Region] = {}
    for r in value.get("whoRegions") or []:
        region = Region(
            str(r["code"]), str(r["name"]), "who_region", tuple(str(m) for m in r.get("members") or [])
        )
        for w in [r["code"], r["name"], *(r.get("aliases") or [])]:
            who_areas[_key(w)] = region
    if g := value.get("global"):
        region = Region(str(g["code"]), str(g["name"]), "global")
        for w in [g["code"], g["name"], *(g.get("aliases") or [])]:
            who_areas[_key(w)] = region
    hhs: dict[str, Region] = {}
    for r in value.get("hhsRegions") or []:
        n = str(r["number"])
        region = Region(n, f"HHS Region {n}", "hhs_region", tuple(str(m) for m in r["members"]))
        for w in (f"region {n}", f"hhs region {n}", f"hhs region {n.zfill(2)}", f"region {n.zfill(2)}"):
            hhs[w] = region
    return _Index(nation, places, by_key, countries, cities, city_list, aliases, label_only, who_areas, hhs)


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
    k, kind = _qualified(text)
    return None if kind == "country" else _load().by_key.get(k)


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
    k, kind = _qualified(text)
    return None if kind == "state" else _load().countries.get(k)


def who_area(text: str) -> Region | None:
    """The WHO region ("African Region", "Africa", "AFR") or WHO's global figure ("Global", "world") a label
    means, or None."""
    return _load().who_areas.get(_key(text))


def who_region_of(iso3: str) -> Region | None:
    """The WHO region a country is in, by its ISO 3166-1 alpha-3 code (USA is in the Region of the Americas)."""
    code = str(iso3).upper()
    return next((r for r in _load().who_areas.values() if r.kind == "who_region" and code in r.members), None)


def world() -> Region | None:
    """WHO's global figure, as the reference contract declares it."""
    return next((r for r in _load().who_areas.values() if r.kind == "global"), None)


def iso3_of(text: str) -> str | None:
    """The ISO 3166-1 alpha-3 code of a country, or USA for the nation (the code WHO writes it with)."""
    c = country(text)
    if c is not None:
        return c.iso3
    p = place(text)
    return "USA" if p is not None and p.level == "nation" else None


def hhs_region(text: str) -> Region | None:
    """The HHS region a label means ("Region 5", "HHS Region 5"), or None. Read only for a source whose semantic
    model says its regions are HHS regions."""
    return _load().hhs.get(_key(text))


def hhs_region_of(p: Place) -> Region | None:
    """The HHS region a state or territory is in."""
    return next((r for r in _load().hhs.values() if p.postal in r.members), None)


def member_names(r: Region) -> list[str]:
    """The names of a region's members: states and territories by name, countries by name."""
    out = []
    for m in r.members:
        p = place(m) if r.kind == "hhs_region" else None
        c = country(m) if r.kind == "who_region" else None
        out.append(p.name if p else c.name if c else (nation() if m == "USA" else m))
    return out


def ambiguous(text: str) -> list[str]:
    """The places one name means when it names both a US state and a country ("Georgia"), each said in plain
    words with the way to ask for it; [] when the name means one place, or says which ("Georgia (country)", GA)."""
    k, kind = _qualified(text)
    p, c = _load().by_key.get(k), _load().countries.get(k)
    if kind or p is None or c is None or p.level != "state" or k in (_key(p.postal), _key(c.iso3)):
        return []
    return [f"{p.name}, the US state (ask for '{p.name} (US state)' or '{p.postal}')",
            f"{c.name}, the country (ask for '{c.name} (country)' or '{c.iso3}')"]  # fmt: skip


def known(text: str) -> bool:
    """Does the reference list know this label as any place: the nation, a state, a territory, a city, a country,
    a WHO region or the globe, an HHS region, or a place written inside a state ("Travis County, Texas")?"""
    return any(f(text) is not None for f in (place_name, who_area, hhs_region, containing_state))


@functools.cache
def _spellings() -> dict[str, str]:
    """Every name the reference list knows, lower case -> the place's one name, for reading a misspelt place."""
    idx = _load()
    out = {k: p.name for k, p in idx.by_key.items() if len(k) > 3}
    out |= {k: c.name for k, c in idx.countries.items() if c is not None and len(k) > 3}
    out |= {k: v[0] for k, v in idx.cities.items()}
    out |= {k: r.name for k, r in idx.who_areas.items() if len(k) > 3}
    return out


def misspelt(text: str) -> str | None:
    """The one place a label that names no place most likely means, when it is a close misspelling of exactly one
    known name ("Michgan" -> "Michigan", "Nigera" -> "Nigeria"); None when it is known as written, too short to
    read safely, or close to more than one place."""
    if known(text) or len(_key(text)) < 4:
        return None
    names = _spellings()
    k = _key(text)
    scored = sorted(
        (
            (difflib.SequenceMatcher(None, k, n).ratio(), names[n])
            for n in difflib.get_close_matches(k, names, 5, 0.9 if len(k) <= 6 else 0.84)
        ),
        reverse=True,
    )
    if not scored:
        return None
    best, meant = scored[0]
    # A short name needs a closer match (Lagos is not Laos). A second place almost as close ("Nigera": Nigeria or Niger) means the spelling can't be read safely.
    if any(other != meant and best - score < 0.05 for score, other in scored[1:]):
        return None
    return meant


# --------------------------------------------------------------------------------------------- place keys

# Conformed place keys: USA for the nation, US-<state FIPS> for a state, US-<state FIPS><county FIPS> for a county,
# and <bigger place's key>/<name> for a declared part of one (a city's key is declared with it in the reference
# contract). This module is their only definition for now: no dim_place model declares them yet, and when one does
# (#223) it becomes the one definition this module reads.
NATION_KEY = "USA"


def cities() -> tuple[City, ...]:
    """The cities a catalogued source reports apart from its state, from the reference contract."""
    return _load().city_list


def key_of(p: Place) -> str:
    """A US place's conformed place key."""
    return NATION_KEY if p.level == "nation" else f"US-{p.fips}"


def parent_key(key: str) -> str | None:
    """The place a conformed key is part of, read from the key itself; None for the nation or a country."""
    if "/" in key:
        return key.rsplit("/", 1)[0]
    if len(key) == 8 and key.startswith("US-"):  # a county: US-<2-digit state><3-digit county>
        return key[:5]
    if len(key) == 5 and key.startswith("US-"):  # a state
        return NATION_KEY
    return None


def is_city(key: str) -> bool:
    """Is the conformed key a city reported apart from its state (a declared part of a place, e.g. US-36/nyc)?"""
    return "/" in key


def within(outer: str, inner: str) -> bool:
    """Is the place `inner` the place `outer` or a part of it?"""
    k: str | None = inner
    while k is not None:
        if k == outer:
            return True
        k = parent_key(k)
    return False


@functools.cache
def _named() -> tuple[tuple[str, str, str], ...]:
    """Names written out in full, matched as whole words in any case, longest first: every place's name, every
    declared city name, and the reference contract's aliases, except those it declares as labels only (whole-cell
    labels such as "national", never read in a question's words)."""
    idx = _load()
    out = [(p.name.lower(), p.name, key_of(p)) for p in idx.places]
    out += [(w, p.name, key_of(p)) for w, p in idx.aliases.items() if w not in idx.label_only]
    out += [(n, c.name, c.key) for c in idx.city_list for n in (c.name.lower(), *c.aliases)]
    return tuple(sorted(set(out), key=lambda t: -len(t[0])))


_NATION_MARKS = re.compile(r"(?<![\w.])(?:US|U\.S\.|USA|U\.S\.A\.)(?![\w])")


def places_named(text: str) -> tuple[list[tuple[str, str]], str]:
    """The places a question names, as (name, conformed key), and the text left once they are taken out.

    Longest names first, so "New York City" is never read as New York State nor "West Virginia" as Virginia.
    """
    found: list[tuple[str, str]] = []
    rest = text
    for low, name, key in _named():
        pat = re.compile(rf"(?<![\w-]){re.escape(low)}(?![\w-])", re.IGNORECASE)
        if pat.search(rest):
            found.append((name, key))
            rest = pat.sub(" ", rest)
    if _NATION_MARKS.search(rest):
        found.append(("United States", NATION_KEY))
        rest = _NATION_MARKS.sub(" ", rest)
    return list(dict.fromkeys(found)), rest


def key_for(text: str) -> str | None:
    """The conformed key of one place label ("Ohio", "OH", "Detroit"), the state a smaller place is written in
    ("Travis County, Texas"), or None when the words name no place this module knows."""
    p = place(text)
    if p is not None:
        return key_of(p)
    low = _key(text)
    for c in cities():
        if low in (c.name.lower(), *c.aliases):
            return c.key
    st = containing_state(text)
    return key_of(st) if st is not None else None
