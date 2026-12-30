"""A draft catalog entry, contract and semantic model from what a trial pull saw (#1293).

Written only for a file the row guard read as population-level, loaded through the registry's own ``load_dataset``
before it is kept, status draft and private. Everything in it is what the file itself shows (labels, types, rows,
periods, places, marks) or a placeholder a reviewer replaces; whatever only the publisher can say is an open
question. No model writes any of it. A draft is a start for /add-source, never a loaded source: that still takes a
pull request and its review.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Final
from urllib.parse import urlsplit

import yaml

from health_data_registry.adapters import TYPES
from health_data_registry.link_profile import Table, describe
from health_data_registry.registry import RegistryError, load_dataset

UNKNOWN: Final = "Not known yet: see the contract's openQuestions."
_UNSAFE: Final = re.compile(r'[{}"`\\\x00-\x1f]')
_SOCRATA: Final = re.compile(r"/resource/([a-z0-9]{4}-[a-z0-9]{4})\.json")
_TYPES: Final = {
    "integer": ("BIGINT", "integer"),
    "decimal": ("DOUBLE", "number"),
    "text": ("VARCHAR", "string"),
}


def _slug(text: str, limit: int) -> str:
    return "_".join(w for w in re.split(r"[^a-z0-9]+", text.lower()) if w)[:limit].strip("_")


def draft_id(url: str, sha256: str) -> str:
    host = (urlsplit(url).hostname or "").removeprefix("www.").split(".")[0]
    stem = PurePosixPath(urlsplit(url).path).stem
    return f"found_{_slug(host, 16)}_{_slug(stem, 30) or 'file'}_{sha256[:6]}"


def _source(fmt: str, encoding: str, table: Table, url: str, page_url: str) -> dict[str, Any] | None:
    """The source block of the adapter type that reads this file, or None when no type reads it without more."""
    if fmt in ("csv", "tsv", "html") and table.header_row != 1:
        return None  # these readers take the first row as the header: the draft would name the title's cells
    parts = urlsplit(url)
    host = parts.hostname or ""
    name = PurePosixPath(parts.path).name or "file"
    source: dict[str, Any] = {
        "host": host, "dataset": name, "landing_url": page_url, "api_url": url, "browser": True,
    }  # fmt: skip
    if fmt == "csv":
        return source | {"type": "https_csv", "encoding": encoding}
    if fmt == "tsv":
        return source | {
            "type": "https_file",
            "https_file": {"format": "csv", "delimiter": "\t", "encoding": encoding},
        }
    if fmt == "xlsx":
        block = {"format": "xlsx", "sheet": table.name, "header_row": table.header_row}
        return source | {"type": "https_file", "https_file": block}
    if fmt == "html":
        return source | {"type": "html_table", "html_table": {"shape": "table", "table_selector": "table"}}
    if fmt == "pdf" and urlsplit(page_url).hostname == host:
        block = {"index_link_pattern": re.escape(parts.path)}
        return source | {"type": "pdf_table", "api_url": page_url, "pdf_table": block}
    if fmt == "json" and (found := _SOCRATA.fullmatch(parts.path)):
        return source | {"type": "socrata", "dataset": found.group(1), "browser": False}
    return None


def _columns(table: Table) -> tuple[list[dict[str, Any]], list[str]]:
    """The contract's properties for the table, and the questions its columns raise."""
    seen = describe(table)
    out: list[dict[str, Any]] = []
    questions: list[str] = []
    names: set[str] = set()
    for i, label in enumerate(table.columns):
        if _UNSAFE.search(label):
            questions.append(
                f"Column {i + 1}'s label has a character a contract can't carry: how should it be read?"
            )
            continue
        name = _name(label, i, names)
        if flags := seen["flags"].get(label):
            marks = ", ".join(repr(m) for m in sorted(flags)[:10])
            questions.append(
                f"Column {label!r} is mostly numbers and also holds {marks}: what does each mean?"
            )
        out.append(_column(name, label, seen, commas=any("," in r[i] for r in table.rows)))
    return out, questions


def _name(label: str, i: int, names: set[str]) -> str:
    name = _slug(label, 50) or f"column_{i + 1}"
    name = name if name[0].isalpha() else f"c_{name}"
    name = f"{name}_{i + 1}" if name in names else name
    names.add(name)
    return name


def _column(name: str, label: str, seen: Mapping[str, Any], *, commas: bool) -> dict[str, Any]:
    """One property. A column with marks among its numbers is kept as text: no meaning is guessed."""
    flags = label in seen["flags"]
    kind = "text" if flags else seen["types"][label]
    role = "attribute" if flags else "dimension"
    if kind != "text" and label not in seen["periods"] and label not in seen["places"]:
        role = "measure"
    custom = [{"property": "role", "value": role}, {"property": "sourceField", "value": label}]
    if commas and kind != "text":
        custom.append({"property": "thousandsSeparator", "value": ","})
    physical, logical = _TYPES[kind]
    return {
        "name": name, "physicalType": physical, "logicalType": logical, "required": False,
        "description": f"The column the file heads {label!r}. What it holds is an open question.",
        "customProperties": custom,
    }  # fmt: skip


def _questions(properties: Sequence[Mapping[str, Any]], tables: int) -> list[str]:
    measures = [p["name"] for p in properties if p["customProperties"][0]["value"] == "measure"]
    out = [
        "Licence: what terms does the publisher state for this file?",
        "What does one row count, for which condition, and by what case definition?",
        "What does each column mean, in the publisher's own words?",
        "Are any rows totals of other rows?",
        "Does the publisher state a rule for unreliable or suppressed figures?",
        "How often does the publisher update the file?",
        "Title, agency, level, shape, years and geography were filled from the link and the file: check each.",
    ]
    if measures:
        out.append(f"Is each of {', '.join(measures)} a count, a rate or a percent, and of what denominator?")
    if tables > 1:
        out.append(
            f"The file has {tables} tables and only the largest is drafted: which does the source need?"
        )
    return out


def _years(profile: Mapping[str, Any], today: str) -> dict[str, int]:
    found = [
        int(y) for pair in profile["periods"].values() for v in pair for y in re.findall(r"(?:19|20)\d\d", v)
    ]
    return {"start": min(found), "end": max(found)} if found else {"start": int(today[:4])}


def _semantic(
    ident: str, properties: Sequence[Mapping[str, Any]], profile: Mapping[str, Any]
) -> dict[str, Any]:
    periods = {str(label) for label in profile["periods"]}
    dimensions, measures, metrics = [], [], []
    for p in properties:
        name, custom = p["name"], {c["property"]: c["value"] for c in p["customProperties"]}
        if custom["role"] == "dimension":
            kind = "time" if custom["sourceField"] in periods else "categorical"
            dimensions.append({"name": name, "column": name, "type": kind})
        elif custom["role"] == "measure":
            kind = "count" if p["physicalType"] == "BIGINT" else "rate"
            measures.append({"name": name, "column": name, "kind": kind})
            metrics.append({
                "name": name, "description": UNKNOWN, "measure": name, "aggregation": "none",
                "exclude_total_rows": False, "uncertainty": "none", "uncertainty_reason": UNKNOWN,
            })  # fmt: skip
    return {
        "dataset": ident, "version": "0.1.0", "dimensions": dimensions, "measures": measures, "metrics": metrics,
    }  # fmt: skip


def _added(kind: str) -> list[dict[str, Any]]:
    """The columns the adapter type itself adds to every row, which a contract declares."""
    return [
        {
            "name": f,
            "physicalType": "TIMESTAMP" if f.endswith("_at") else "VARCHAR",
            "logicalType": "timestamp" if f.endswith("_at") else "string",
            "required": True,
            "description": f"Added by the adapter, not by the publisher: {f.replace('_', ' ')}.",
            "customProperties": [
                {"property": "role", "value": "attribute"},
                {"property": "sourceField", "value": f},
            ],
        }
        for f in TYPES[kind].adds_fields
    ]


def documents(
    fmt: str,
    encoding: str,
    tables: Sequence[Table],
    *,
    link: Mapping[str, str],
    publisher: str,
    sha256: str,
    today: str,
) -> dict[str, dict[str, Any]] | None:
    """The three documents by their path under a root, or None when no adapter type reads the file as it is."""
    table = max(tables, key=lambda t: len(t.rows))
    if fmt == "html" and len(tables) > 1:
        return None  # html_table reads exactly one table matching its selector
    url, page_url = link["url"], link.get("page_url") or link["url"]
    source = _source(fmt, encoding, table, url, page_url)
    properties, column_questions = _columns(table)
    if source is None or not properties:
        return None
    ident = draft_id(url, sha256)
    paged = (
        [
            "The trial read one answer of this API, which may be its first page: how many rows are there in all?"
        ]
        if source["type"] == "socrata"
        else []
    )
    profile = describe(table)
    title = link.get("text") or PurePosixPath(urlsplit(url).path).name
    places = "county" if any("county" in c.lower() for c in profile["places"]) else "state"
    entry = {
        "id": ident, "title": f"DRAFT: {title}", "agency": publisher, "publisher": publisher, "level": "state",
        "research_areas": [], "years": _years(profile, today),
        "geography": [places], "shape": "surveillance_series", "grain": UNKNOWN, "refresh": "irregular",
        "licence": {"id": "unknown", "redistribution": False, "terms_url": page_url, "name": "not read yet"},
        "citation": "Not written yet.", "source": source, "codebook_url": page_url,
        "conditions": {"dimension": None, "source": UNKNOWN, "labels": []},
        "contract": f"contracts/{ident}.odcs.yaml", "semantic_model": f"semantic/{ident}.yaml",
        "status": "draft", "hosting": "private",
    }  # fmt: skip
    contract = {
        "apiVersion": "v3.2.0", "kind": "DataContract", "id": ident, "name": f"DRAFT: {title}",
        "version": "0.1.0", "status": "draft",
        "description": {"purpose": f"A draft from one trial pull on {today}; nothing in it is reviewed."},
        "schema": [{
            "name": ident, "physicalName": ident, "physicalType": "table", "logicalType": "object",
            "description": f"One row of the file's table ({len(table.rows)} rows on {today}).",
            "customProperties": [{"property": "totalRows", "value": "none"}],
            "properties": [*properties, *_added(source["type"])],
        }],
        "customProperties": [
            {"property": "unreliableRule", "value": {"kind": "none", "description": UNKNOWN}},
            {"property": "openQuestions", "value": [*_questions(properties, len(tables)), *column_questions, *paged]}
        ],
    }  # fmt: skip
    return {
        f"catalog/{ident}.yaml": entry,
        f"contracts/{ident}.odcs.yaml": contract,
        f"semantic/{ident}.yaml": _semantic(ident, properties, profile),
    }


def write_draft(root: Path, docs: Mapping[str, Mapping[str, Any]]) -> str:
    """Write the documents under ``root`` and load them through the registry's own models; the dataset id, or
    empty when they don't load (the files are then removed, so no broken draft is kept)."""
    for name, doc in docs.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            yaml.safe_dump(dict(doc), sort_keys=False, allow_unicode=True, width=110), encoding="utf-8"
        )
    entry = next(n for n in docs if n.startswith("catalog/"))
    try:
        return load_dataset(root, root / entry).id
    except (RegistryError, ValueError, TypeError, LookupError, AttributeError):
        for name in docs:
            (root / name).unlink()
        return ""
