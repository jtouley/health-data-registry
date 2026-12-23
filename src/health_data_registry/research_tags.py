"""Our own rule-based tags for conference abstracts in the research index: fixed word rules, never a model.

The research index (CROI and the DOI-published conferences: IDWeek, SHEA Spring, APIC, ICID) tags every
abstract the same way, from its title and, where we hold it, its text. A tag is a hint for finding prior work,
not a fact about the study: a missing tag doesn't mean the topic is absent (ADR 0006: no model output is stored).

The rules themselves are private settings (research_tags.yaml, read by private_settings.py), never part of
this repository: this module reads them strictly the first time a rule is needed, and settings it can't have or
use stop with a plain message rather than tagging with a guess.

A rule matches in any case unless it is written `(?-i:...)`: such a group matches only as written, a line with no
lower-case letter (a title set in capitals) can't tell it apart, so these rules skip it, and a fellow's own
search words still name it in any case (rules_for).
"""

from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Any

from health_data_registry import private_settings

# The rule tables are private settings (hard rule 16): this module reads them, strictly, and holds none.
CONFIG_PATH = Path(private_settings.TAG_RULES)
TAG_COLUMNS = ("condition_tags", "design_tags", "data_source_tags")
_KEYS = {"version", "prior_work_area", "tag_rules", "geography", "named_data_sets"}


class ResearchTagsError(ValueError):
    """The tag rules can't be had or used. The message is in plain words for whoever asked; `detail`
    says what to fix in the file, for `validate` and the maintainer."""

    code = "tag_rules_unavailable"
    next_step = (
        "Search PubMed for this instead; every other tool still works. To have prior-work search set up here, "
        "run the Something's wrong helper and mention this message."
    )

    def __init__(self, detail: str) -> None:
        super().__init__(
            "Conference abstract search isn't available here: the word rules it uses are kept privately and "
            "can't be used here right now."
        )
        self.detail = detail


def _rules(where: str, got: Any) -> dict[str, tuple[str, ...]]:
    """tag -> its patterns: each tag a snake_case name with at least one pattern, each pattern a regular expression
    that compiles."""
    if not isinstance(got, dict) or not got:
        raise ResearchTagsError(f"{CONFIG_PATH}: {where} must map each tag to its patterns.")
    out: dict[str, tuple[str, ...]] = {}
    for tag, patterns in got.items():
        if not (isinstance(tag, str) and re.fullmatch(r"[a-z0-9_]+", tag)):
            raise ResearchTagsError(
                f"{CONFIG_PATH}: {where} has a tag {tag!r} that is not a snake_case name."
            )
        if not (isinstance(patterns, list) and patterns and all(isinstance(x, str) and x for x in patterns)):
            raise ResearchTagsError(f"{CONFIG_PATH}: {where}.{tag} must be a list of one or more patterns.")
        for x in patterns:
            try:
                re.compile(x)
            except re.error as e:
                raise ResearchTagsError(
                    f"{CONFIG_PATH}: {where}.{tag} has a pattern that is not valid ({e})."
                ) from e
        out[tag] = tuple(patterns)
    return out


def place_tag(place: str) -> str:
    """A place's geography tag: its name in lower case, spaces as _ and apostrophes dropped."""
    return place.lower().replace(" ", "_").replace("'", "")


@functools.lru_cache(maxsize=8)
def _config(data: bytes) -> dict[str, Any]:
    import yaml

    from health_data_registry.registry import load_yaml  # registry imports widely; read it only when needed

    try:
        doc = load_yaml(data.decode("utf-8"))
    except (ValueError, yaml.YAMLError) as e:
        raise ResearchTagsError(f"{CONFIG_PATH} can't be read ({type(e).__name__}).") from e
    version = doc.get("version") if isinstance(doc, dict) else None
    if not isinstance(doc, dict) or type(version) is not int or version != 1 or set(doc) != _KEYS:
        raise ResearchTagsError(
            f"{CONFIG_PATH} must be a version 1 file with exactly {', '.join(sorted(_KEYS))}; fix the settings file."
        )
    area = doc["prior_work_area"]
    if not (isinstance(area, str) and area.strip()):
        raise ResearchTagsError(f"{CONFIG_PATH}: prior_work_area must name a catalog research area.")
    tag_rules = doc["tag_rules"]
    if not isinstance(tag_rules, dict) or set(tag_rules) != set(TAG_COLUMNS):
        raise ResearchTagsError(f"{CONFIG_PATH}: tag_rules must have exactly {', '.join(TAG_COLUMNS)}.")
    geo = doc["geography"]
    if not isinstance(geo, dict) or set(geo) != {"places", "case_sensitive"}:
        raise ResearchTagsError(f"{CONFIG_PATH}: geography must have exactly places and case_sensitive.")
    places = geo["places"]
    if not (isinstance(places, list) and places and all(isinstance(x, str) and x.strip() for x in places)):
        raise ResearchTagsError(f"{CONFIG_PATH}: geography.places must be a list of place names.")
    tags = [place_tag(x) for x in places]
    if len(set(tags)) != len(tags):
        raise ResearchTagsError(f"{CONFIG_PATH}: geography.places names one place twice.")
    sensitive = geo["case_sensitive"]
    if not (
        isinstance(sensitive, list)
        and all(isinstance(x, str) for x in sensitive)
        and set(sensitive) <= set(tags)
    ):
        raise ResearchTagsError(
            f"{CONFIG_PATH}: geography.case_sensitive must list tags of geography.places."
        )
    return {
        "prior_work_area": area,
        **{col: _rules(f"tag_rules.{col}", tag_rules[col]) for col in TAG_COLUMNS},
        "places": tuple(places),
        "case_sensitive": frozenset(sensitive),
        "named_data_sets": _rules("named_data_sets", doc["named_data_sets"]),
    }


def _settings(folder: Path | None) -> private_settings.Settings:
    try:
        return private_settings.read(private_settings.TAG_RULES, folder=folder)
    except private_settings.SettingsUnavailable as e:
        raise ResearchTagsError(str(e)) from e


def settings_record(folder: Path | None = None) -> dict[str, str | None]:
    """The sha256 and dataset commit of the rules in use, for a run's output."""
    return _settings(folder).record()


def load(folder: Path | None = None) -> dict[str, Any]:
    """The rule tables, read from the private settings (or from `folder`)."""
    return _config(_settings(folder).data)


def tables(folder: Path | None = None) -> dict[str, Any]:
    """Every rule table, built from the settings the first time one is asked for (so importing this module reads no
    file): the names in TABLE_NAMES, also readable as this module's attributes (research_tags.CONDITION_RULES).
    Parsed once per file text."""
    return _tables(_settings(folder).data)


@functools.lru_cache(maxsize=8)
def _tables(data: bytes) -> dict[str, Any]:
    got = _config(data)
    places: tuple[str, ...] = got["places"]
    geography = {place_tag(p): (rf"\b{re.escape(p)}\b",) for p in places}
    return {
        # The catalog research area of every abstract source in the research index (find_prior_work).
        "PRIOR_WORK_AREA": got["prior_work_area"],
        "CONDITION_RULES": got["condition_tags"],
        "DESIGN_RULES": got["design_tags"],
        "DATA_SOURCE_RULES": got["data_source_tags"],
        # The places, the United States among them, an abstract can name.
        "PLACE_NAMES": places,
        "GEOGRAPHY_RULES": geography,
        "_CASE_SENSITIVE_PLACES": got["case_sensitive"],
        # Named data sets a question about prior work can ask for ("abstracts that used GBD data"). Read at search
        # time only (find_prior_work matches them in the title and held text); never stored as tags.
        "NAMED_DATA_RULES": got["named_data_sets"],
        # Which stored tag column each rule set fills (None: matched at search time only).
        "RULE_SETS": (
            ("condition_tags", got["condition_tags"]),
            ("design_tags", got["design_tags"]),
            ("data_source_tags", got["data_source_tags"]),
            ("geography_tags", geography),
            (None, got["named_data_sets"]),
        ),
    }


TABLE_NAMES = frozenset({
    "PRIOR_WORK_AREA", "CONDITION_RULES", "DESIGN_RULES", "DATA_SOURCE_RULES", "PLACE_NAMES", "GEOGRAPHY_RULES",
    "_CASE_SENSITIVE_PLACES", "NAMED_DATA_RULES", "RULE_SETS",
})  # fmt: skip


def __getattr__(name: str) -> Any:
    # Any other name is not a table, and is refused without reading the file (hasattr, inspect and mock probe
    # modules for attributes they may lack).
    if name not in TABLE_NAMES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return tables()[name]


_CASE_ONLY = "(?-i:"


def any_case(pattern: str) -> str:
    """A rule with each case-sensitive group `(?-i:...)` made a plain group, for matching a fellow's own search
    words in any case."""
    return pattern.replace(_CASE_ONLY, "(?:")


def _cased_lines(text: str) -> str:
    """The lines of the text with a lower-case letter: the only ones where a capitalised acronym means one."""
    return "\n".join(line for line in text.splitlines() if any(c.islower() for c in line))


def rules_for(term: str) -> list[tuple[str | None, str, tuple[str, ...], bool]]:
    """The tags a search term names: the tag it is the name of, or whose word rule matches the whole term.

    A rule that matches only part of the term never counts, so a longer term narrows the search instead of
    widening it ("Candida auris bloodstream infection" is not every sepsis abstract). When a named data set's rule
    matches (NHSN, NHANES, MarketScan), the broader kind-of-data tags whose rules also match it (surveillance,
    national_survey, claims) are dropped, so "NHSN" is not every surveillance abstract. Each is (stored tag column
    or None, tag, patterns, case_sensitive), so a search finds an abstract by its stored tag and by the same fixed
    rules read over its title and text (ADR 0006: rules, never a model)."""
    words = term.strip()
    name = words.lower().replace(" ", "_").replace("-", "_")
    t = tables()
    out = []
    for column, rules in t["RULE_SETS"]:
        for tag, patterns in rules.items():
            sensitive = column == "geography_tags" and tag in t["_CASE_SENSITIVE_PLACES"]
            flags = 0 if sensitive else re.I
            # The search words themselves match in any case: "art" or "tb" in a question names the tag.
            if tag == name or any(re.fullmatch(any_case(p), words, flags) for p in patterns):
                out.append((column, tag, patterns, sensitive))
    if any(column is None for column, *_ in out):
        out = [t for t in out if t[0] is None or t[1] == name]
    return out


def tags(
    rules: dict[str, tuple[str, ...]], text: str, *, case_sensitive: frozenset[str] = frozenset()
) -> str:
    """Every tag whose rule matches the text, sorted and joined with '; '."""
    hits = []
    cased = _cased_lines(text)
    for tag, patterns in rules.items():
        flags = 0 if tag in case_sensitive else re.I
        if any(re.search(p, cased if _CASE_ONLY in p else text, flags) for p in patterns):
            hits.append(tag)
    return "; ".join(sorted(hits))


def tag_record(title: str, text: str | None) -> dict[str, str]:
    """The four tag columns of the research index for one abstract."""
    words = f"{title}\n{text or ''}"
    t = tables()
    return {
        "condition_tags": tags(t["CONDITION_RULES"], words),
        "design_tags": tags(t["DESIGN_RULES"], words),
        "data_source_tags": tags(t["DATA_SOURCE_RULES"], words),
        "geography_tags": tags(t["GEOGRAPHY_RULES"], words, case_sensitive=t["_CASE_SENSITIVE_PLACES"]),
    }
