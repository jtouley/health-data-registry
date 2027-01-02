"""US place names: one place, whatever the publisher calls it ("Michigan", "MI", "MICHIGAN", FIPS 26).

GBD location names for US states are the plain state names, and "United States" for the nation
(the names the IHME GBD connector accepts in `locations=[...]`).
"""

from __future__ import annotations

import functools
import os
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple, cast

import yaml


@dataclass(frozen=True)
class Place:
    name: str  # also the GBD location name
    postal: str
    fips: str
    level: str  # nation | state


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


def names_of(p: Place) -> list[str]:
    """Every way a question may name this place: its name, and the aliases dim_place declares are read in questions."""
    key, own = key_of(p), p.name.lower()
    return [p.name, *(a for a, _name, k in _load().named if k == key and a != own)]


def place(text: str) -> Place | None:
    """The place a publisher's or a clinician's label means, or None if it isn't a US state or the nation."""
    key = " ".join(str(text).strip().lower().replace("_", " ").split())
    loaded = _load()
    if key in loaded.label_aliases:
        return loaded.by_place_key.get(loaded.label_aliases[key])
    return loaded.by_key.get(key)


# A district named by its kind and number at the end of the words ("Senate District 23", "House District #12",
# "HD 23"). Its number is the district's own, never a state's FIPS code (23 is also Maine's). "SD 23" is read as a
# Senate district, never as South Dakota's or any state's code; "X County SD 46" stays South Dakota's.
_DISTRICT_NUMBER = re.compile(
    r"\b(?:(?:senate|house|legislative|congressional)\s+district|(?<!county )(?<!parish )[hs]d(?=[\s#\d]))"
    r"\s*(?:(?:no\.?|number)\s*)?#?\s*\d+\W*$",
    re.IGNORECASE,
)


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
    if district := _DISTRICT_NUMBER.search(raw):
        words = _words_before_district(raw[: district.start()])
        candidates += [" ".join(words[-n:]) for n in (3, 2, 1) if len(words) >= n]
    else:
        candidates += [" ".join(words[-n:]) for n in (3, 2, 1) if len(words) > n]
    for c in candidates:
        p = place(c)
        if p is not None and p.level == "state":
            return p
    return None


def _words_before_district(text: str) -> list[str]:
    """The words written before a district's name, where its state is ("Ohio's State Senate District 3"), without
    a possessive or a closing "state"."""
    words = re.sub(r"['\u2019]s\b", "", text).replace(",", " ").split()
    while words and words[-1].lower() == "state":
        words.pop()
    return words


def is_district(text: str) -> bool:
    """Whether the words end in a district's number."""
    return _DISTRICT_NUMBER.search(str(text).strip()) is not None


class HhsMember(NamedTuple):
    """A state or territory's HHS region, with the other states and territories in it (dim_place's hhsRegions)."""

    name: str
    region: int
    others: tuple[str, ...]
    spellings: frozenset[
        str
    ]  # how a table may write this one (its name, postal code, other names), casefolded


@functools.cache
def _hhs_declared() -> Mapping[str, Any]:
    return _declared_places()


def hhs_region(asked: str) -> HhsMember | None:
    """The HHS region of the state, DC or territory asked for, or None for any other words (a county or city is
    never read as its state, and a number is never read as a state's FIPS code: "10" is a region's number)."""
    text = " ".join(str(asked).split()).casefold()
    if not text or text.isdigit():
        return None
    declared = _hhs_declared()
    other = {str(k).casefold(): str(v) for k, v in declared["hhsRegions"]["otherNames"].items()}
    state = place(text)
    named = {t[0]: t[1] for t in _load().named}
    postal = {str(n).casefold(): str(c) for n, c, _f in [*declared["states"], *declared["territories"]]}
    if text in declared["hhsRegions"]["labelOnly"]:
        return None
    name = state.name if state and state.level == "state" else other.get(text) or named.get(text, text)
    for row in declared["hhsRegions"]["regions"]:
        number, members = row["region"], row["members"]
        for member in members:
            if member.casefold() != name.casefold() and postal.get(member.casefold(), "").casefold() != text:
                continue
            own = {member, postal[member.casefold()], *(k for k, v in other.items() if v == member)}
            rest = tuple(str(m) for m in members if m != member)
            return HhsMember(str(member), int(number), rest, frozenset(s.casefold() for s in own))
    return None


# --------------------------------------------------------------------------------------------- place keys

# Conformed place keys: USA for the nation, US-<state FIPS> for a state, US-<state FIPS><county FIPS> for a county,
# <bigger place's key>/<name> for a declared part of one, an ISO 3166-1 alpha-3 code for any other country, and
# WHO-<region code> for a WHO region. The fixed keys are declared once, in dim_place's contract, read on first use
# (never at import, so a module that imports this one runs without the contract until it asks for a place); county
# keys follow the grammar, and dim_place lists the ones the Census file has. The nation's key is the grammar's own
# USA, and the contract must say the same.
NATION_KEY = "USA"
KEY_GRAMMAR = re.compile(r"^(?:USA|US-\d{2}(?:\d{3})?(?:/[a-z0-9-]+)?|[A-Z]{3}|WHO-[A-Z]{3,4})$")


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
    # Only the cities a catalogued source reports apart from its state (the contract says why each key is so).
    cities = tuple(
        City(str(c["name"]), str(c["key"]), tuple(str(a) for a in c.get("aliases") or ()))
        for c in d["cities"]
    )
    who = tuple((str(r["key"]), str(r["name"])) for r in d["whoRegions"])
    countries = tuple((str(k), str(v)) for k, v in d["countries"])
    # Territories other than Puerto Rico: keys only, never read from a question's words (GBD names unconfirmed).
    territories = tuple((f"US-{f}", str(v)) for v, _p, f in d["territories"])
    by_key = {k.lower(): p for p in places for k in (p.name, p.postal, p.fips)}
    by_place_key = {key_of(p): p for p in places}
    # Other names for a place (dim_place's `aliases`), each read in publishers' labels, questions or both.
    aliases = [
        (str(a["alias"]).lower(), str(a["key"]), frozenset(str(r) for r in a["readIn"])) for a in d["aliases"]
    ]
    # A territory's other name is declared for publishers' labels only. territory_name also reads a place asked
    # for through it, to match a source's own label; it is never picked out of a question's words.
    label_only = {k for k, _ in territories}
    unknown = sorted(
        {
            k
            for _, k, read in aliases
            if k not in by_place_key and not (k in label_only and read == frozenset({"labels"}))
        }
    )
    if unknown:
        raise RuntimeError(
            f"{PLACE_CONTRACT}: aliases name keys that aren't a nation, state, DC or Puerto Rico, or, for labels "
            f"only, another territory: {unknown}"
        )
    label_aliases = {a: k for a, k, read in aliases if "labels" in read}
    # Names written out in full, matched as whole words in any case; postal codes only as written ("US", "U.S.").
    named = tuple(
        sorted(
            [(p.name.lower(), p.name, key_of(p)) for p in places]
            + [(a, by_place_key[k].name, k) for a, k, read in aliases if "questions" in read]
            + [(x.lower(), c.name, c.key) for c in cities for x in (c.name, *c.aliases)],
            key=lambda t: -len(t[0]),
        )
    )
    names = {
        **{key_of(p): p.name for p in places},
        **{c.key: c.name for c in cities},
        **dict(who),
        **dict(countries),
        **dict(territories),
    }
    return _Places(
        places, cities, who, countries, territories, by_key, by_place_key, label_aliases, named, names
    )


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


def _plain(text: str) -> str:
    """A country's name as compared: no accents, punctuation or case, and no leading "the"."""
    letters = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", letters.lower().replace("'", "")).split()).removeprefix("the ")


@functools.cache
def _country_codes() -> Mapping[str, str]:
    """Every plain name of a country or WHO region -> the code WHO publishes it under.

    A list name written backwards ("Iran, Islamic Republic of") is also read forwards and by its first part, unless
    two countries share that first part ("Korea"); dim_place's countryAliases add the everyday names."""
    out: dict[str, str] = {}
    short: dict[str, set[str]] = {}
    for code, name in _load().countries:
        out[_plain(name)] = out[code.lower()] = code
        first, _, rest = name.partition(", ")
        if rest:
            out.setdefault(_plain(f"{rest} {first}"), code)
        short.setdefault(_plain(first), set()).add(code)
    for name, codes in short.items():
        if len(codes) == 1:
            out.setdefault(name, *codes)
    for key, name in _load().who_regions:
        code = key.removeprefix("WHO-")
        out[_plain(name)] = out[code.lower()] = code
    known = {code for code, _ in _load().countries}
    for a in _declared_places()["countryAliases"]:
        alias, code = _plain(str(a["alias"])), str(a["key"])
        if code not in known or out.get(alias, code) != code:
            raise RuntimeError(
                f"{PLACE_CONTRACT}: the country alias {a['alias']!r} names {code}, which is no country listed there "
                "or not the country that already has this name"
            )
        out[alias] = code
    return out


def country_code(text: str) -> str | None:
    """The code WHO publishes a country or WHO region under ("Kenya" -> KEN, "African Region" -> AFR), or None. A name
    that is also a US state's ("Georgia") is never read as the country: "Georgia (country)" and "GEO" are."""
    return None if place(text) is not None else _country_codes().get(_plain(text))


def country_label(code: str) -> str | None:
    """How a row under a country's or WHO region's code is named to a clinician, or None for any other label. Only a
    country that shares its name with a different place, a US state, is marked: "Georgia (country)", never the United
    States or Puerto Rico, which are the same place on both lists."""
    name = _load().names.get(code) or _load().names.get(f"WHO-{code}")
    us = place(name) if name is not None else None
    state = us is not None and us.level == "state" and not is_territory(key_of(us))
    return f"{name} (country)" if state else name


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
    """The kind of place a conformed key names: nation, state, county, city, country or who_region."""
    if key == NATION_KEY:
        return "nation"
    if "/" in key:
        return "city"
    if key.startswith("WHO-"):
        return "who_region"
    if key.startswith("US-"):
        return "county" if len(key) == 8 else "state"
    return "country"


def name_of(key: str) -> str:
    """A conformed key's place name, or the key itself when it names no listed place (a county)."""
    return _load().names.get(key, key)


def territory_name(text: str) -> str | None:
    """The one name dim_place gives a US territory that a label or a question writes in any of the ways its contract
    declares (its name, or another official name: "Commonwealth of the Northern Mariana Islands"), or
    None. place() doesn't know territories: this only says that two names are the same place."""
    loaded = _load()
    names = dict(loaded.territories)
    key = " ".join(str(text).replace(".", "").lower().split())
    known = {a.replace(".", ""): k for a, k in loaded.label_aliases.items() if k in names}
    known |= {name.lower(): k for k, name in loaded.territories}
    return names.get(known.get(key, ""))


def label_aliases() -> Mapping[str, str]:
    """The other names dim_place declares for a place in publishers' labels ("US RESIDENTS"): alias -> its key."""
    return _load().label_aliases


_NATION_MARKS = re.compile(r"(?<![\w.])(?:US|U\.S\.|USA|U\.S\.A\.)(?![\w])")


def _territories_named(text: str) -> tuple[list[tuple[str, str]], str]:
    """The U.S. Virgin Islands a question names, and the text left once a U.S. territory's "U.S." is taken off, so
    that mark is never read as the United States. Other territories keep their name in the text, read as before."""
    found: list[tuple[str, str]] = []
    rest = text
    mark = r"(?:united states|u\.s\.a\.|usa|u\.s\.|us)"
    before = rf"(?<![\w-]){mark}(?:\s+territory\s+of)?[\s-]+"
    after = rf"(?:\s*,\s*{mark}|\s*\(\s*{mark}\s*\))(?![\w-])"
    for key, name in _load().territories:
        virgin = name.startswith("United States ")
        own = re.escape(name.removeprefix("United States "))
        pat = re.compile(rf"(?:{before}{own}(?![\w-])|(?<![\w-]){own}{after})", re.IGNORECASE)
        if pat.search(rest):
            # "Virgin Islands" alone may be the British ones, so it is taken out whole once read as the U.S. ones.
            if virgin:
                found.append((name, key))
            rest = pat.sub(" " if virgin else name, rest)
    return found, rest


@functools.cache
def _name_pattern(low: str) -> re.Pattern[str]:
    """One place name as a whole word, compiled once: every question reads every name."""
    return re.compile(rf"(?<![\w-]){re.escape(low)}(?![\w-])", re.IGNORECASE)


def places_named(text: str) -> tuple[list[tuple[str, str]], str]:
    """The places a question names, as (name, conformed key), and the text left once they are taken out.

    Longest names first, so "New York City" is never read as New York State nor "West Virginia" as Virginia.
    """
    # A territory first: "U.S. Virgin Islands" holds "U.S.", and must never be read as the United States.
    found, rest = _territories_named(text)
    for low, name, key in _load().named:
        pat = _name_pattern(low)
        if pat.search(rest):
            found.append((name, key))
            rest = pat.sub(" ", rest)
    if _NATION_MARKS.search(rest):
        found.append(("United States", NATION_KEY))
        rest = _NATION_MARKS.sub(" ", rest)
    return list(dict.fromkeys(found)), rest


def countries_named(text: str, words: Sequence[str]) -> tuple[list[tuple[str, str]], str]:
    """The countries and WHO regions a question names, as places_named gives US places. Only a name that holds one
    of `words`, written where a place goes, is read as a country ("in Chad"), never one inside another term ("Guinea
    worm"); and never a bare code ("PER")."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    asked = {w for word in words for w in _plain(word).split()}
    found: list[tuple[str, str]] = []
    for name, code in sorted(_country_codes().items(), key=lambda kv: -len(kv[0])):
        parts = name.split()
        if name == code.lower() or not asked.intersection(parts):
            continue
        pat = re.compile(rf"(?<![\w-]){r'[^a-z0-9]+'.join(parts)}(?![\w-])", re.IGNORECASE)
        if pat.search(plain):
            found.append((country_label(code) or code, code))
            plain = pat.sub(" ", plain)
    return list(dict.fromkeys(found)), plain if found else text


def same_place(asked: str, area: str) -> bool:
    """Whether a question's words name `area`, a place of dim_place: "Detroit", "City of Detroit" and "Detroit, MI"
    are all Detroit; "Michigan" and "Wayne County, Michigan" are not."""
    head, comma, tail = str(asked).partition(",")
    key = key_for(area)
    if key is None:
        return False
    if comma and is_city(key) and key_for(head) == key:
        state = key_for(tail)
        return state is not None and within(state, key)
    # A smaller place written in a state ("Washtenaw County, Michigan") is not that state: key_for reads it as the
    # state, to say what holds it, so it is never taken for the same place. A city's own name ("City of New York")
    # keys to the city, and words that name only the state ("State of Michigan") are the state.
    named = key_for(asked)
    held_by = containing_state(asked)
    if held_by is not None and named == key_of(held_by):
        return named == key and _names_only(asked, held_by)
    return named == key


# Words that can stand beside a state's name and still mean the whole state.
_WHOLE_STATE_WORDS = frozenset({"state", "of", "all", "the", "statewide"})


def _names_only(asked: str, state: Place) -> bool:
    """Whether the words name the state and no smaller place: "State of Michigan", "Michigan, MI", "Washington, DC"."""
    own = {*state.name.lower().split(), state.postal.lower()} | (
        {"washington"} if state.postal == "DC" else set()
    )
    return set(re.findall(r"[a-z]+", str(asked).lower().replace(".", ""))) <= own | _WHOLE_STATE_WORDS


def city_written_with_state(text: str) -> str | None:
    """The key of a city written with its own state ("Detroit, Michigan", "Detroit, MI"), or None. key_for reads
    such words as the state, to say what holds them; this says they may also name the city itself."""
    head, comma, tail = str(text).partition(",")
    city, state = key_for(head), key_for(tail)
    return city if comma and city and is_city(city) and state and within(state, city) else None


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
