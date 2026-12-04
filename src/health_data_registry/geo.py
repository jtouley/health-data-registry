"""Place names to dim_place keys: one place, whatever the publisher or the clinician calls it ("Michigan", "MI",
"MICHIGAN", FIPS 26; "Swaziland", "SWZ"; "Africa", "WHO-AFR"; "HHS Region 5").

A thin resolver: every name, code, alias, region and member is declared in dim_place's contract
(contracts/models/dim_place.odcs.yaml) and read on first use; nothing about a place is written here. GBD location
names for US states, territories and the nation are their names in that list (the names the IHME GBD connector
accepts in `locations=[...]`).
"""

from __future__ import annotations

import difflib
import functools
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import yaml


@dataclass(frozen=True)
class Place:
    name: str  # also the GBD location name
    postal: str
    fips: str
    level: str  # nation | state (a state, DC or Puerto Rico) | territory (the other territories)


PLACE_CONTRACT = Path("contracts") / "models" / "dim_place.odcs.yaml"


def _place_contract() -> Path:
    """dim_place's contract: under HDR_REGISTRY when it has one, else the repo checkout, else the copy the wheel
    carries (pyproject force-includes contracts/ as health_data_registry/_registry/contracts, the same place
    registry.default_root reads every other contract from)."""
    here = Path(__file__).resolve()
    env = os.environ.get("HDR_REGISTRY")
    roots = ([Path(env)] if env else []) + [here.parents[2], here.parent / "_registry"]
    for root in roots:
        if (root / PLACE_CONTRACT).is_file():
            return root / PLACE_CONTRACT
    raise RuntimeError(
        f"no {PLACE_CONTRACT} found: the place keys are defined there, and the package carries it under _registry/"
    )


def _declared_places() -> Mapping[str, Any]:
    """The `places` property of contracts/models/dim_place.odcs.yaml: the one list of fixed place keys."""
    doc = yaml.safe_load(_place_contract().read_text(encoding="utf-8"))
    for cp in doc.get("customProperties") or []:
        if cp.get("property") == "places":
            return cast(Mapping[str, Any], cp["value"])
    raise RuntimeError(f"{PLACE_CONTRACT} declares no places")


def place(text: str) -> Place | None:
    """The place a publisher's or a clinician's label means, or None if it isn't a US state or the nation."""
    key = " ".join(str(text).strip().lower().replace("_", " ").split())
    loaded = _load()
    if key in loaded.label_aliases:
        return loaded.by_place_key.get(loaded.label_aliases[key])
    return loaded.by_key.get(key)


def containing_state(text: str) -> Place | None:
    """The state a smaller place is written in ("Travis County, Texas", "Travis County TX"), or None.

    Read only from the words given: the last comma-separated part, else the last one or two words, must name a
    state. A bare county or city name is never guessed into a state, and a state name alone is not "contained".
    """
    raw = str(text).strip()
    if place(raw) is not None:
        return None
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    candidates = [parts[-1]] if len(parts) > 1 else []
    words = raw.replace(",", " ").split()
    candidates += [" ".join(words[-n:]) for n in (3, 2, 1) if len(words) > n]
    for c in candidates:
        p = place(c)
        if p is not None and p.level == "state":
            return p
    return None


# --------------------------------------------------------------------------------------------- place keys

# Conformed place keys: USA for the nation, US-<state FIPS> for a state, US-<state FIPS><county FIPS> for a county,
# <bigger place's key>/<name> for a declared part of one, an ISO 3166-1 alpha-3 code for any other country, and
# WHO-<region code> for a WHO region. The fixed keys are declared once, in dim_place's contract, read on first use
# (never at import, so a module that imports this one runs without the contract until it asks for a place); county
# keys follow the grammar, and dim_place lists the ones the Census file has. The nation's key is the grammar's own
# USA, and the contract must say the same.
NATION_KEY = "USA"
KEY_GRAMMAR = re.compile(
    r"^(?:USA|US-\d{2}(?:\d{3})?(?:/[a-z0-9-]+)?|[A-Z]{3}|WHO-(?:[A-Z]{3,4}|GLOBAL)|HHS-(?:[1-9]|10))$"
)


@dataclass(frozen=True)
class Group:
    """A group of places a publisher reports as one row: a WHO region, WHO's global figure, or an HHS region.
    Its figure is the publisher's own for the group, never the sum of its members'."""

    key: str  # WHO-AFR, WHO-GLOBAL, HHS-5
    name: str
    members: tuple[str, ...] = ()  # member keys: ISO3 countries (USA for the nation), or US-<fips> states


@dataclass(frozen=True)
class City:
    name: str
    key: str  # its conformed key: the part of a bigger place it is
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Places:
    places: tuple[Place, ...]
    cities: tuple[City, ...]
    who_regions: tuple[tuple[str, str], ...]
    countries: tuple[tuple[str, str], ...]
    territories: tuple[tuple[str, str], ...]
    by_key: Mapping[str, Place]
    by_place_key: Mapping[str, Place]
    label_aliases: Mapping[str, str]  # a publisher's label for a place -> its conformed key
    named: tuple[tuple[str, str, str], ...]
    names: Mapping[str, str]
    groups: tuple[Group, ...]
    words: Mapping[str, tuple[str, ...]]  # any name, code or alias, lower case -> every key it can mean
    iso3: Mapping[str, str]  # a US territory's key -> the ISO 3166-1 alpha-3 code it also has (US-66 -> GUM)


@functools.cache
def _load() -> _Places:
    """Read dim_place's contract once, on first use."""
    d = _declared_places()
    n = d["nation"]
    if str(n["key"]) != NATION_KEY:
        raise RuntimeError(f"{PLACE_CONTRACT}: the nation's key must be {NATION_KEY}")
    places = (
        Place(str(n["name"]), str(n["postal"]), str(n["fips"]), "nation"),
        *(Place(str(a), str(b), str(c), "state") for a, b, c in d["states"]),
    )
    # The other territories: places of their own, named by their GBD 2023 names (the contract says where checked).
    terr_places = tuple(Place(str(a), str(b), str(c), "territory") for a, b, c in d["territories"])
    # Only the cities a catalogued source reports apart from its state (the contract says why each key is so).
    cities = tuple(
        City(str(c["name"]), str(c["key"]), tuple(str(a) for a in c.get("aliases") or ()))
        for c in d["cities"]
    )
    who = tuple((str(r["key"]), str(r["name"])) for r in d["whoRegions"])
    countries = tuple((str(k), str(v)) for k, v in d["countries"])
    territories = tuple((key_of(p), p.name) for p in terr_places)
    by_key = {k.lower(): p for p in (*places, *terr_places) for k in (p.name, p.postal, p.fips)}
    by_place_key = {key_of(p): p for p in (*places, *terr_places)}
    groups = tuple(
        Group(str(r["key"]), str(r["name"]), tuple(str(m) for m in r.get("members") or ()))
        for r in d["whoRegions"]
    )
    if d.get("global"):
        groups += (Group(str(d["global"]["key"]), str(d["global"]["name"])),)
    groups += tuple(
        Group(str(r["key"]), str(r["name"]), tuple(str(m) for m in r["members"]))
        for r in d.get("hhsRegions") or ()
    )
    names = {
        **{key_of(p): p.name for p in places},
        **{c.key: c.name for c in cities},
        **dict(who),
        **dict(countries),
        **dict(territories),
        **{g.key: g.name for g in groups},
    }
    # Other names for a place (dim_place's `aliases`), each read in publishers' labels, questions or both. An alias
    # may name any key the contract lists (a country's former name, a territory's other name).
    aliases = [
        (str(a["alias"]).lower(), str(a["key"]), frozenset(str(r) for r in a["readIn"])) for a in d["aliases"]
    ]
    unknown = sorted({k for _, k, _ in aliases if k not in names})
    if unknown:
        raise RuntimeError(f"{PLACE_CONTRACT}: aliases name keys the contract doesn't list: {unknown}")
    label_aliases = {a: k for a, k, read in aliases if "labels" in read}
    # Names written out in full, matched as whole words in any case; postal codes only as written ("US", "U.S.").
    named = tuple(
        sorted(
            [(p.name.lower(), p.name, key_of(p)) for p in (*places, *terr_places)]
            + [(a, names[k], k) for a, k, read in aliases if "questions" in read and k in by_place_key]
            + [(x.lower(), c.name, c.key) for c in cities for x in (c.name, *c.aliases)],
            key=lambda t: -len(t[0]),
        )
    )
    # Every word that names a place, for resolve(): names, postal codes, FIPS, ISO3 codes, country short names
    # ("Bolivia" for "Bolivia, Plurinational State of"), aliases, WHO regions (code, name, aliases), HHS regions.
    words: dict[str, list[str]] = {}

    def add(word: str, key: str) -> None:
        w = _norm(word)
        if w and key not in words.setdefault(w, []):
            words[w].append(key)

    for p in (*places, *terr_places):
        for w in (p.name, p.postal, p.fips):
            add(w, key_of(p))
    for c in cities:
        for w in (c.name, *c.aliases):
            add(w, c.key)
    for k, v in countries:
        add(k, k)
        add(v, k)
    short: dict[str, set[str]] = {}
    for k, v in countries:
        short.setdefault(_norm(v.split(",")[0].split(" (")[0]), set()).add(k)
    for w, ks in short.items():
        if w not in words and len(ks) == 1:  # a short name two countries share ("Korea") names neither
            add(w, next(iter(ks)))
    for a, k, read in aliases:
        if "questions" in read or k not in by_place_key:
            add(a, k)
    for r in [*d["whoRegions"], *([d["global"]] if d.get("global") else [])]:
        for w in [r["name"], *(r.get("aliases") or [])] + ([r["code"]] if r.get("code") else []):
            add(str(w), str(r["key"]))
    for g in groups:
        if g.key.startswith("HHS-"):
            n = g.key.split("-", 1)[1]
            for w in (g.name, f"hhs region {n}", f"region {n} (hhs)"):
                add(w, g.key)
    return _Places(
        places, cities, who, countries, territories, by_key, by_place_key, label_aliases, named, names, groups,
        {w: tuple(ks) for w, ks in words.items()},
        {str(k): str(v) for k, v in (d.get("territoryIso3") or {}).items()},
    )  # fmt: skip


def _norm(text: str) -> str:
    return " ".join(str(text).strip().lower().replace("_", " ").split())


def places() -> tuple[Place, ...]:
    """The nation, then each state, DC and Puerto Rico (the places a question can name)."""
    return _load().places


def cities() -> tuple[City, ...]:
    """The cities a catalogued source reports apart from their states."""
    return _load().cities


_LAZY = {"PLACES": "places", "CITIES": "cities", "WHO_REGIONS": "who_regions", "COUNTRIES": "countries",
         "TERRITORIES": "territories"}  # fmt: skip


def __getattr__(name: str) -> Any:
    """PLACES, CITIES, WHO_REGIONS, COUNTRIES and TERRITORIES, read from dim_place's contract on first use."""
    if name in _LAZY:
        return getattr(_load(), _LAZY[name])
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def key_of(p: Place) -> str:
    """A US place's conformed place key."""
    return NATION_KEY if p.level == "nation" else f"US-{p.fips}"


def parent_key(key: str) -> str | None:
    """The place a conformed key is part of, read from the key itself; None for the nation or a country."""
    if "/" in key:
        return key.rsplit("/", 1)[0]
    if len(key) == 8 and key.startswith("US-"):  # a county: US-<2-digit state><3-digit county>
        return key[:5]
    if len(key) == 5 and key.startswith("US-"):  # a state, DC or a territory
        # A territory (FIPS above 56: Puerto Rico, Guam, ...) is its own place, related to USA (territory_of) but
        # never part of it here, so coverage never sums it into USA or takes it out of USA. USA itself is the
        # nation as each publisher reports it; what a source's national row includes is in its contract
        # (coverage.nationalScope), never assumed here.
        return None if is_territory(key) else NATION_KEY
    return None


def is_territory(key: str) -> bool:
    """Is the conformed key a US territory (state-level FIPS above 56)?"""
    return len(key) == 5 and key.startswith("US-") and key[3:].isdigit() and int(key[3:]) > 56


def territory_of(key: str) -> str | None:
    """The nation a territory belongs to (USA), or None: a relation, never containment."""
    return NATION_KEY if is_territory(key) else None


def is_city(key: str) -> bool:
    """Is the conformed key a city reported apart from its state (a declared part of a place, e.g. US-36/nyc)?"""
    return "/" in key


def container(key: str) -> str | None:
    """The next place up that contains `key`, for coverage: its parent key (a county's state, a state's nation),
    else for a country or the nation the WHO region whose declared members list it (USA is in WHO-AMR), else for a
    WHO region the globe. An HHS region is a group of states, never their container. None at the top."""
    up = parent_key(key)
    if up is not None:
        return up
    level = level_of(key)
    if level in ("country", "nation"):
        return region_of(key, "who_region")
    if level == "who_region":
        return world()
    return None


def within(outer: str, inner: str) -> bool:
    """Is the place `inner` the place `outer` or a part of it?"""
    k: str | None = inner
    while k is not None:
        if k == outer:
            return True
        k = parent_key(k)
    return False


def fixed_keys() -> frozenset[str]:
    """Every key dim_place's contract lists itself: the nation, states, cities, countries and WHO regions."""
    return frozenset(_load().names)


def is_place_key(key: str) -> bool:
    """Is `key` a conformed place key: one dim_place's contract lists, or a county key inside a listed state?

    A county's own existence is checked in dbt, against the Census file dim_place reads (its relationships test)."""
    fixed = _load().names
    if key in fixed:
        return True
    return bool(re.fullmatch(r"US-\d{5}", key)) and key[:5] in fixed


def level_of(key: str) -> str:
    """The kind of place a conformed key names: nation, state, county, city, country, who_region, global or
    hhs_region."""
    if key == NATION_KEY:
        return "nation"
    if "/" in key:
        return "city"
    if key == "WHO-GLOBAL":
        return "global"
    if key.startswith("WHO-"):
        return "who_region"
    if key.startswith("HHS-"):
        return "hhs_region"
    if key.startswith("US-"):
        return "county" if len(key) == 8 else "state"
    return "country"


def name_of(key: str) -> str:
    """A conformed key's place name, or the key itself when it names no listed place (a county)."""
    return _load().names.get(key, key)


def label_aliases() -> Mapping[str, str]:
    """The other names dim_place declares for a place in publishers' labels ("US RESIDENTS"): alias -> its key."""
    return _load().label_aliases


_NATION_MARKS = re.compile(r"(?<![\w.])(?:US|U\.S\.|USA|U\.S\.A\.)(?![\w])")


def places_named(text: str) -> tuple[list[tuple[str, str]], str]:
    """The places a question names, as (name, conformed key), and the text left once they are taken out.

    Longest names first, so "New York City" is never read as New York State nor "West Virginia" as Virginia.
    """
    found: list[tuple[str, str]] = []
    rest = text
    for low, name, key in _load().named:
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
    low = " ".join(str(text).strip().lower().split())
    for c in _load().cities:
        if low in (c.name.lower(), *c.aliases):
            return c.key
    st = containing_state(text)
    return key_of(st) if st is not None else None


# ------------------------------------------------------------------------------- resolving a clinician's words

# How a clinician says which of two places with one name is meant: "Georgia (country)", "Georgia (US state)".
_QUALIFIERS = {"(country)": "country", "(the country)": "country", "(us state)": "state", "(state)": "state"}


def _qualified(text: str) -> tuple[str, str | None]:
    k = _norm(text)
    for tail, kind in _QUALIFIERS.items():
        if k.endswith(" " + tail):
            return k[: -len(tail) - 1].strip(), kind
    return k, None


def resolve(text: str) -> tuple[str, ...]:
    """Every dim_place key a label can mean, from the declared names, codes, aliases and regions: one key for most
    ("Swaziland" -> SWZ, "Africa" -> WHO-AFR, "HHS Region 5" -> HHS-5, "Guam" -> US-66), two for a name a US state
    and a country share ("Georgia" -> US-13, GEO), none for a name the contract doesn't know. "Georgia (country)"
    and "Georgia (US state)" say which. A bare "Region 5" is no key here: only a source that declares its regions
    are HHS regions reads it so."""
    k, kind = _qualified(text)
    keys = _load().words.get(k, ())
    if kind == "country":
        keys = tuple(x for x in keys if level_of(x) == "country")
    elif kind == "state":
        keys = tuple(x for x in keys if level_of(x) == "state")
    return keys


def ambiguous(text: str) -> list[str]:
    """The places one name means when it names more than one ("Georgia"), each in plain words with the way to ask
    for it; [] when it means one place, or none."""
    keys = resolve(text)
    same = {k for k in keys if (iso := _load().iso3.get(k)) is not None and iso in keys}
    if len(keys) - len(same) < 2:  # a territory and its own ISO code are one place (Guam is US-66 and GUM)
        return []
    out = []
    for key in keys:
        p = _load().by_place_key.get(key)
        if p is not None:
            out.append(f"{p.name}, the US state (ask for '{p.name} (US state)' or '{p.postal}')")
        else:
            out.append(f"{name_of(key)}, the country (ask for '{name_of(key)} (country)' or '{key}')")
    return out


def iso3_of(key: str) -> str | None:
    """The ISO 3166-1 alpha-3 code a US place also has: USA for the nation, GUM for Guam; None for a state."""
    return NATION_KEY if key == NATION_KEY else _load().iso3.get(key)


def members(key: str) -> tuple[str, ...]:
    """The member keys of a WHO or HHS region (none for the globe or any other place)."""
    return next((g.members for g in _load().groups if g.key == key), ())


def region_of(key: str, kind: str) -> str | None:
    """The key of the region (kind who_region or hhs_region) a place is in: USA -> WHO-AMR, US-26 -> HHS-5."""
    return next((g.key for g in _load().groups if level_of(g.key) == kind and key in g.members), None)


def world() -> str | None:
    """WHO's global figure's key, as dim_place's contract declares it."""
    return next((g.key for g in _load().groups if level_of(g.key) == "global"), None)


def known(text: str) -> bool:
    """Does any declared name, code or alias, or a place written inside a state ("Travis County, Texas"), match?"""
    return bool(resolve(text)) or containing_state(text) is not None


def misspelt(text: str) -> str | None:
    """The one place key a label that names no place most likely means, when it is a close misspelling of exactly
    one declared name ("Michgan" -> US-26, "Swazilnd" -> SWZ); None when it is known as written, too short to
    read safely, or close to two places ("Nigera": Nigeria or Niger). Short names need a closer match (Lagos is not
    Laos). The caller says in the answer how the label was read."""
    k = _norm(text)
    if known(text) or len(k) < 4:
        return None
    words = {w: ks for w, ks in _load().words.items() if len(w) > 3 and len(ks) == 1}
    close = difflib.get_close_matches(k, list(words), 5, 0.9 if len(k) <= 6 else 0.84)
    scored = sorted(((difflib.SequenceMatcher(None, k, w).ratio(), words[w][0]) for w in close), reverse=True)
    if not scored:
        return None
    best, key = scored[0]
    if any(other != key and best - score < 0.05 for score, other in scored[1:]):
        return None
    return key
