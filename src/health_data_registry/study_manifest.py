"""The study manifest (#905): a versioned record of a small study, composed in the client's workspace. Stub: the
schema, canonical serialization and checks land in the next commit of this branch; the tests are pushed first."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

SCHEMA = "hdr.study-manifest"
SCHEMA_VERSION = "0.1.0"


class StudyManifestError(ValueError):
    """A manifest that doesn't meet the schema, in plain words."""


TODO = "study manifest: not built yet (#905)"


def load(doc: Mapping[str, Any]) -> dict[str, Any]:
    raise NotImplementedError(TODO)


def loads(data: bytes) -> dict[str, Any]:
    raise NotImplementedError(TODO)


def dumps(manifest: Mapping[str, Any]) -> bytes:
    raise NotImplementedError(TODO)


def canonical(doc: Any) -> bytes:
    raise NotImplementedError(TODO)


def digest(manifest: Mapping[str, Any]) -> str:
    raise NotImplementedError(TODO)


def assemble_result(
    *, columns: Sequence[Mapping[str, Any]], row_keys: Sequence[str], pages: Sequence[Sequence[Sequence[Any]]],
    row_count: int,
) -> dict[str, Any]:  # fmt: skip
    raise NotImplementedError(TODO)


def step_problems(manifest: Mapping[str, Any], registered: Mapping[str, set[str]]) -> list[str]:
    raise NotImplementedError(TODO)
