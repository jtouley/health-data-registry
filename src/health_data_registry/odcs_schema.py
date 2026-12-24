"""`validate`'s check of every contract against Bitol's official ODCS v3.2.0 JSON schema (#301).

The schema is kept in schemas/, byte for byte as Bitol tagged it, and refused unless its sha256 is the one below.
Nothing is fetched at run time. Only `validate` calls this: checking every contract takes a few seconds, so no server
imports it. The standard's documentation outranks its JSON schema where the two differ.

To move to a new version: download the schema from the new tag, then change URL, SHA256 and API_VERSION together.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft201909Validator
from jsonschema.exceptions import ValidationError, best_match
from jsonschema.validators import extend

from health_data_registry.registry import load_yaml

API_VERSION = "v3.2.0"
URL = (
    "https://raw.githubusercontent.com/bitol-io/open-data-contract-standard/v3.2.0/"
    "schema/odcs-json-schema-v3.2.0.json"
)
SHA256 = "edb41f33ec46e84780e99872ab2bd67f074959d2bf3e9c9fc54e61f8982b0d93"
SCHEMA = Path(__file__).resolve().parent / "schemas" / "odcs-json-schema-v3.2.0.json"


@dataclass(frozen=True)
class KnownException:
    """A contract that fails the schema for a recorded reason. It passes only while it fails in exactly these places,
    so a new fault is still caught, and a fixed contract must lose its entry."""

    issue: str
    places: frozenset[str]


KNOWN_EXCEPTIONS: Mapping[str, KnownException] = {
    # Its export's manifest names the contract's version, and only the maintainer's `decide export` writes that.
    "contracts/control_plane/owner_decisions.odcs.yaml": KnownException("#331", frozenset({"servers/0"})),
}


class SchemaUnusable(ValueError):
    """The vendored schema is missing or isn't the text Bitol published."""


def load_schema(path: Path = SCHEMA) -> dict[str, Any]:
    data = path.read_bytes() if path.is_file() else b""
    if (digest := hashlib.sha256(data).hexdigest()) != SHA256:
        raise SchemaUnusable(
            f"{path.name} is missing or has changed (sha256 {digest}, expected {SHA256}); restore it from {URL}"
        )
    schema: dict[str, Any] = json.loads(data)
    return schema


def validator(schema: Mapping[str, Any]) -> Any:
    """The schema's validator, remembering each part of a document already found valid against one definition.

    Contracts repeat the same few parts thousands of times (`{property: role, value: dimension}`), and a definition
    always gives the same part the same answer, so this halves the time and changes no result."""
    plain = Draft201909Validator.VALIDATORS["$ref"]
    valid: set[tuple[str, str]] = set()

    def ref(v: Any, target: str, part: Any, node: Any) -> Iterator[ValidationError]:
        key = (target, json.dumps(part, sort_keys=True))
        if key in valid:
            return
        errors = list(plain(v, target, part, node))
        if not errors:
            valid.add(key)
        yield from errors

    return extend(Draft201909Validator, {"$ref": ref})(schema)


def _problems(checker: Any, doc: Any) -> list[tuple[str, str]]:
    """(place, what is wrong) for everything in one contract the schema refuses."""
    # YAML reads an unquoted date as a date, which JSON has no type for: the schema sees it as its text.
    doc = json.loads(json.dumps(doc, default=str))
    out = []
    if isinstance(doc, dict) and doc.get("apiVersion") != API_VERSION:
        out.append(("apiVersion", f"must be {API_VERSION}, the version this check reads"))
    errors = list(checker.iter_errors(doc))
    # One wrong value also makes the schema call its neighbours "unevaluated", though they are fine: said only
    # where nothing else is wrong at that place or inside it.
    real = [list(e.absolute_path) for e in errors if e.validator != "unevaluatedProperties"]
    for error in errors:
        at = list(error.absolute_path)
        if error.validator == "unevaluatedProperties" and any(p[: len(at)] == at for p in real):
            continue
        # "Not valid under any of the given schemas" says nothing; its closest branch says what to change.
        inner = best_match(error.context) if error.context else None
        message = (inner or error).message
        place = "/".join(str(p) for p in (inner or error).absolute_path) or "top level"
        out.append((place, message if len(message) <= 300 else f"{message[:300]}..."))
    return sorted(set(out))


def check_contracts(root: Path) -> tuple[list[str], list[str], int]:
    """(problems, known exceptions, contracts checked) for every contracts/**/*.odcs.yaml under `root`."""
    checker = validator(load_schema())
    problems: list[str] = []
    excepted: list[str] = []
    paths = sorted((root / "contracts").rglob("*.odcs.yaml"))
    for path in paths:
        name = path.relative_to(root).as_posix()
        found = _problems(checker, load_yaml(path.read_text(encoding="utf-8")))
        known = KNOWN_EXCEPTIONS.get(name)
        if known is None:
            problems += [f"{name}: {place}: {what}" for place, what in found]
        elif {place for place, _ in found} == known.places:
            excepted.append(
                f"{name} doesn't fit the ODCS schema at {', '.join(sorted(known.places))} ({known.issue})"
            )
        elif not found:
            problems.append(f"{name}: now fits the ODCS schema; remove it from odcs_schema.KNOWN_EXCEPTIONS")
        else:
            problems += [f"{name}: {place}: {what}" for place, what in found if place not in known.places]
    return problems, excepted, len(paths)
