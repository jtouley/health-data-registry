"""Shared by tests/test_workflows.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

PATIENT_TERMS = re.compile(
    r"patient|\bmrn\b|medical record|date of birth|\bdob\b|\bchart\b|your case|the case\b", re.I
)


NEGATION = re.compile(r"\bnever\b|\bno\b|\bnot\b|n't\b|outside this chat|\bstop\b", re.I)


def asks_for_patient_details(text: str) -> list[str]:
    """Sentences that mention a patient or a case without saying it stays out of the chat."""
    sentences = re.split(r"(?<=[.!?])\s+|\n", text)
    return [s for s in sentences if PATIENT_TERMS.search(s) and not NEGATION.search(s)]


def frontmatter(text: str) -> tuple[dict[str, object], str]:
    assert text.startswith("---\n"), "frontmatter must open on the first line"
    head, sep, body = text[4:].partition("\n---\n")
    assert sep, "frontmatter is not closed"
    data = yaml.safe_load(head)
    assert isinstance(data, dict)
    return data, body


def workflow_jobs(name: str) -> dict[str, Any]:
    """The jobs of one of .github/workflows' files."""
    path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / name
    return dict(yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"])
