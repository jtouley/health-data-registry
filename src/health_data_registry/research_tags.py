"""Our own rule-based tags for conference abstracts in the research index: fixed word rules, never a model.

The research index (every private-tier abstract source) tags each abstract the same way, from its title and, where
we hold it, its text. A tag is a hint for finding prior work, not a fact about the study: a missing tag doesn't mean
the topic is absent (ADR 0006: no model output is stored).

No rule and no column name is in Python: the tags, their patterns, the places and the part each column plays are
declared in contracts/_research_index.yaml (its header gives their source), read from the registry root and checked
strictly when first used.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

CONFIG = Path("contracts/_research_index.yaml")
_TAG = re.compile(r"^[a-z0-9_]+$")
_RULE_KINDS = ("conditions", "designs", "data_sources")
Rules = dict[str, tuple[str, ...]]


class TagRulesError(ValueError):
    """contracts/_research_index.yaml is missing or malformed; nothing is tagged or searched (fail closed)."""


_TAG_KINDS = (*_RULE_KINDS, "places")
_PARTS = ("tag_text", "key", "title", "text", "authors", "session", "link", "poster")
_PROVENANCE = ("retrieved_at", "read_from", "sha256")


@dataclass(frozen=True)
class IndexColumns:
    """The part each research-index column plays (contracts/_research_index.yaml, `columns`)."""

    tags: dict[str, str]  # rule kind (conditions, designs, data_sources, places) -> its tag column
    partition: str
    parts: dict[str, tuple[str, ...]]  # part -> its columns, the first that holds a value read
    provenance: tuple[dict[str, str], ...]

    def first(self, row: Any, part: str) -> Any:
        """The first of a part's columns that holds a value in the row, or None."""
        for c in self.parts[part]:
            if row.get(c) not in (None, ""):
                return row.get(c)
        return None

    def read_from(self, row: Any) -> tuple[str, str, str]:
        """(retrieved_at, read_from, sha256) from the first provenance set whose sha256 holds a value."""
        for p in self.provenance:
            if row.get(p["sha256"]):
                return (
                    str(row.get(p["retrieved_at"]) or ""),
                    str(row.get(p["read_from"]) or ""),
                    str(row.get(p["sha256"]) or ""),
                )
        return ("", "", "")


@dataclass(frozen=True)
class TagRules:
    version: str
    columns: IndexColumns
    conditions: Rules
    designs: Rules
    data_sources: Rules
    places: Rules
    case_sensitive_places: frozenset[str]


def place_tag(place: str) -> str:
    """A place's tag: lower case, spaces to underscores, apostrophes dropped."""
    return place.lower().replace(" ", "_").replace("'", "")


def _rules(doc: dict[str, Any], kind: str) -> Rules:
    block = doc.get(kind)
    if not isinstance(block, dict) or not block:
        raise TagRulesError(f"{CONFIG}: `{kind}` must map each tag to its patterns")
    out: Rules = {}
    for tag, patterns in block.items():
        if not isinstance(tag, str) or not _TAG.fullmatch(tag):
            raise TagRulesError(
                f"{CONFIG}: {kind} tag {tag!r} must be lower case letters, digits and underscores"
            )
        if (
            not isinstance(patterns, list)
            or not patterns
            or not all(isinstance(p, str) and p for p in patterns)
        ):
            raise TagRulesError(f"{CONFIG}: {kind}.{tag} must list at least one pattern")
        for p in patterns:
            try:
                re.compile(p)
            except re.error as e:
                raise TagRulesError(
                    f"{CONFIG}: {kind}.{tag}: pattern {p!r} is not a regular expression ({e})"
                ) from e
        out[tag] = tuple(patterns)
    return out


def _names(value: Any, where: str) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value or not all(isinstance(c, str) and c for c in value):
        raise TagRulesError(f"{CONFIG}: columns.{where} must name one or more columns")
    return tuple(value)


def _columns(doc: Any) -> IndexColumns:
    if not isinstance(doc, dict):
        raise TagRulesError(f"{CONFIG}: `columns` must map each part to its columns")
    unknown = set(doc) - {"tags", "partition", "provenance", *_PARTS}
    missing = {"tags", "partition", "provenance", *_PARTS} - set(doc)
    if unknown or missing:
        raise TagRulesError(f"{CONFIG}: columns: unknown {sorted(unknown)}, missing {sorted(missing)}")
    tags = doc["tags"]
    if not isinstance(tags, dict) or set(tags) != set(_TAG_KINDS):
        raise TagRulesError(f"{CONFIG}: columns.tags must name the column of each of {list(_TAG_KINDS)}")
    prov = doc["provenance"]
    if (
        not isinstance(prov, list)
        or not prov
        or not all(isinstance(p, dict) and set(p) == set(_PROVENANCE) for p in prov)
    ):
        raise TagRulesError(f"{CONFIG}: columns.provenance must list sets of {list(_PROVENANCE)}")
    return IndexColumns(
        tags={k: _names(tags[k], f"tags.{k}")[0] for k in _TAG_KINDS},
        partition=_names(doc["partition"], "partition")[0],
        parts={p: _names(doc[p], p) for p in _PARTS},
        provenance=tuple({k: _names(p[k], f"provenance.{k}")[0] for k in _PROVENANCE} for p in prov),
    )


def parse_rules(doc: Any) -> TagRules:
    """The declaration, checked: every block present, every tag well formed, every pattern compiles."""
    if not isinstance(doc, dict) or not isinstance(doc.get("version"), str):
        raise TagRulesError(f"{CONFIG}: a mapping with a `version` is required")
    unknown = set(doc) - {"version", "columns", *_RULE_KINDS, "places", "case_sensitive_places"}
    if unknown:
        raise TagRulesError(f"{CONFIG}: unknown keys {sorted(unknown)}")
    places = doc.get("places")
    if not isinstance(places, list) or not places or not all(isinstance(p, str) and p for p in places):
        raise TagRulesError(f"{CONFIG}: `places` must list place names")
    geography: Rules = {place_tag(p): (rf"\b{re.escape(p)}\b",) for p in places}
    sensitive = doc.get("case_sensitive_places") or []
    if not isinstance(sensitive, list) or not set(sensitive) <= set(geography):
        raise TagRulesError(f"{CONFIG}: `case_sensitive_places` must name tags of listed places")
    return TagRules(
        version=doc["version"],
        columns=_columns(doc.get("columns")),
        conditions=_rules(doc, "conditions"),
        designs=_rules(doc, "designs"),
        data_sources=_rules(doc, "data_sources"),
        places=geography,
        case_sensitive_places=frozenset(sensitive),
    )


def load_rules(root: Path | None = None) -> TagRules:
    """contracts/_research_index.yaml under the registry root (registry.default_root when not given)."""
    from health_data_registry.registry import default_root

    return _load(root or default_root())


@lru_cache(maxsize=8)
def _load(root: Path) -> TagRules:
    path = root / CONFIG
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise TagRulesError(f"{CONFIG}: not readable ({e})") from e
    return parse_rules(doc)


def tags(rules: Rules, text: str, *, case_sensitive: frozenset[str] = frozenset()) -> str:
    """Every tag whose rule matches the text, sorted and joined with '; '."""
    hits = []
    for tag, patterns in rules.items():
        flags = 0 if tag in case_sensitive else re.I
        if any(re.search(p, text, flags) for p in patterns):
            hits.append(tag)
    return "; ".join(sorted(hits))


def tag_record(title: str, text: str | None, rules: TagRules | None = None) -> dict[str, str]:
    """The research index's tag columns for one abstract, named as the declaration's `columns.tags` names them."""
    r = rules or load_rules()
    words = f"{title}\n{text or ''}"
    col = r.columns.tags
    return {
        col["conditions"]: tags(r.conditions, words),
        col["designs"]: tags(r.designs, words),
        col["data_sources"]: tags(r.data_sources, words),
        col["places"]: tags(r.places, words, case_sensitive=r.case_sensitive_places),
    }


def query_tags(rules: Rules, text: str) -> list[str]:
    """The tags a clinician's own search words name, in any case: the capitals-only acronym rules (``(?-i:...)``)
    are read case-blind here, so "prep" or "tb" typed in a question still finds PrEP and TB abstracts."""
    hits = []
    for tag, patterns in rules.items():
        loose = [re.sub(r"^\(\?-i:(.*)\)$", r"\1", p) for p in patterns]
        if any(re.search(p, text, re.I) for p in loose):
            hits.append(tag)
    return sorted(hits)
