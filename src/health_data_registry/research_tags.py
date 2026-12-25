"""Our own rule-based tags for conference abstracts in the research index: fixed word rules, never a model.

The research index (CROI and the DOI-published conferences: IDWeek, SHEA Spring, APIC, ICID) tags every
abstract the same way, from its title and, where we hold it, its text. A tag is a hint for finding prior work,
not a fact about the study: a missing tag doesn't mean the topic is absent (ADR 0006: no model output is stored).

The rules themselves are control-plane config, control_plane/research_tags.yaml (hard rule 16, #723): this module
reads it strictly the first time a rule is needed, and a file it can't use stops with a plain message rather than tagging
with a guess. A rule changes in a pull request that changes only that file (contract_check.isolation), for the
maintainer to approve. The condition, design, data-source and geography rules began as the CROI adapter's, with
conditions for healthcare-associated infection and stewardship added for the infection-prevention meetings.

Rules match in any case, except the short acronyms that are everyday words in lower case ("state of the art",
"bowel prep", "a pep talk"): those are written `(?-i:...)`, so only ART, PrEP, PEP, TB and STI(s) in capitals tag an
abstract, and TB right after a number ("40 TB of data") doesn't. A line with no lower-case letter (a title set in
capitals) can't tell them apart, so these rules skip it. An abstract that writes "art" or "prep" in lower case for
the drugs loses those tags unless another rule (hiv, antiretroviral, pre-exposure prophylaxis) finds it. A fellow's
own search words still name them in any case (rules_for).
"""

from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Any

# The rule tables are control-plane config (hard rule 16, #723): this module reads them, strictly, and holds none.
CONFIG_PATH = Path("control_plane/research_tags.yaml")
TAG_COLUMNS = ("condition_tags", "design_tags", "data_source_tags")
_KEYS = {"version", "prior_work_area", "tag_rules", "geography", "named_data_sets"}


class ResearchTagsError(ValueError):
    """control_plane/research_tags.yaml can't be used. The message is in plain words for whoever asked; `detail`
    says what to fix in the file, for `validate` and the maintainer."""

    code = "tag_rules_unavailable"
    next_step = (
        "Prior-work search needs the maintainer's attention; every other tool still works. Run the Something's "
        "wrong helper and mention this message."
    )

    def __init__(self, detail: str) -> None:
        super().__init__(
            "The word rules that prior-work search uses to tag and find conference abstracts can't be used right "
            "now, so it can't search."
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


@functools.cache
def _config(root: Path) -> dict[str, Any]:
    import yaml

    from health_data_registry.registry import load_yaml  # registry imports widely; read it only when needed

    try:
        doc = load_yaml((root / CONFIG_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as e:
        raise ResearchTagsError(
            f"{CONFIG_PATH} can't be read ({type(e).__name__}); restore it from main."
        ) from e
    version = doc.get("version") if isinstance(doc, dict) else None
    if not isinstance(doc, dict) or type(version) is not int or version != 1 or set(doc) != _KEYS:
        raise ResearchTagsError(
            f"{CONFIG_PATH} must be a version 1 file with exactly {', '.join(sorted(_KEYS))}; restore it from main."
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


def _root(root: Path | None) -> Path:
    """The registry root to read from, resolved on every call (registry.default_root: HDR_REGISTRY, else the
    checkout), so the caches below are keyed by the root actually in use, never by the first caller's."""
    from health_data_registry.registry import default_root

    return (root or default_root()).resolve()


def load(root: Path | None = None) -> dict[str, Any]:
    """The rule tables, read from the registry root's control_plane/research_tags.yaml."""
    return _config(_root(root))


def tables(root: Path | None = None) -> dict[str, Any]:
    """Every rule table, built from the config the first time one is asked for (so importing this module reads no
    file): the names in TABLE_NAMES, also readable as this module's attributes (research_tags.CONDITION_RULES).
    Read once per registry root and process: a changed file takes effect when the server restarts."""
    return _tables(_root(root))


@functools.cache
def _tables(root: Path) -> dict[str, Any]:
    got = _config(root)
    places: tuple[str, ...] = got["places"]
    geography = {place_tag(p): (rf"\b{re.escape(p)}\b",) for p in places}
    return {
        # The catalog research area of every abstract source in the research index (find_prior_work).
        "PRIOR_WORK_AREA": got["prior_work_area"],
        "CONDITION_RULES": got["condition_tags"],
        "DESIGN_RULES": got["design_tags"],
        "DATA_SOURCE_RULES": got["data_source_tags"],
        # The places, the United States among them, a question or an abstract can name (suggest_datasets too).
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
    """The lines of the text with a lower-case letter: the only ones where a capitalised acronym means one. Each
    still ends in its line break."""
    return "".join(line + "\n" for line in text.splitlines() if any(c.islower() for c in line))


# A rule anchored to the start of what it reads: it is about the title, which comes first.
_TITLE_ONLY = re.compile(r"(?:\(\?-?[a-z]+:)?\^")


def title_only(pattern: str) -> bool:
    """Whether a rule reads the title alone (written `^[^\n]*...`), so it has nothing to say over text with no title."""
    return _TITLE_ONLY.match(pattern) is not None


def words_read(title: str, text: str | None) -> str:
    """What the rules read for one abstract: the title and the text on their own lines, each ended by a line break, so
    a rule that ends in `[^a-z]` still matches the last word."""
    return f"{title}\n{text or ''}\n"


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
    # The title alone, for a title-only rule: a title set in capitals must not hand it the text's first line.
    cased_title = _cased_lines(text.split("\n", 1)[0])
    for tag, patterns in rules.items():
        flags = 0 if tag in case_sensitive else re.I
        if any(
            re.search(p, (cased_title if title_only(p) else cased) if _CASE_ONLY in p else text, flags)
            for p in patterns
        ):
            hits.append(tag)
    return "; ".join(sorted(hits))


def tag_record(title: str, text: str | None) -> dict[str, str]:
    """The four tag columns of the research index for one abstract."""
    words = words_read(title, text)
    t = tables()
    return {
        "condition_tags": tags(t["CONDITION_RULES"], words),
        "design_tags": tags(t["DESIGN_RULES"], words),
        "data_source_tags": tags(t["DATA_SOURCE_RULES"], words),
        "geography_tags": tags(t["GEOGRAPHY_RULES"], words, case_sensitive=t["_CASE_SENSITIVE_PLACES"]),
    }
