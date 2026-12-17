"""The evidence table for one structured abstract (#906). Stub: the checks land in the next commit of this branch;
the tests come first."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

CHECK_CODES: tuple[str, ...] = ()
TODO = "evidence table: not built yet (#906)"


def check_results(table: Mapping[str, Any]) -> list[dict[str, str]]:
    raise NotImplementedError(TODO)


def review(table: Mapping[str, Any]) -> dict[str, Any]:
    raise NotImplementedError(TODO)


def affected(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, list[str]]:
    raise NotImplementedError(TODO)


def uncertainty_words(result: Mapping[str, Any]) -> str:
    raise NotImplementedError(TODO)
