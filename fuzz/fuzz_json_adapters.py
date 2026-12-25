# SPDX-License-Identifier: Apache-2.0
"""Fuzz the JSON adapters (Socrata pages, column metadata and many-dataset reads, WHO GHO OData pages) with
arbitrary bytes.

Each publisher response is untrusted. A fake fetcher answers every request with the fuzz input, so paging stops
at the adapters' own bounds (max_rows, MAX_PAGES). Property: the adapters yield pages of flat records, no more
than max_rows of them in all, or raise ValueError, their documented refusal (json.JSONDecodeError is one). Any
other exception is a finding. Time and memory are bounded by the libFuzzer options in
fuzz/fuzz_json_adapters.options.
"""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace

import atheris

with atheris.instrument_imports():
    from health_data_registry.adapters import guard_page, socrata, who_gho
    from health_data_registry.source_config import SocrataConfig, SocrataTable
    from health_data_registry.store import RawFetch

MAX_ROWS = 5


class StandIn(SimpleNamespace):
    """The parts of a catalog entry and its source the adapters read."""

    def model_copy(self, update: dict[str, object]) -> StandIn:
        return StandIn(**{**vars(self), **update})


ENTRY = StandIn(
    id="fuzz",
    source=StandIn(
        host="data.example.gov",
        dataset="abcd-1234",
        api_url="https://data.example.gov/resource/abcd-1234.json",
        config=lambda: SocrataConfig(),
    ),
)
TABLES = [SocrataTable(id="abcd-1234")]
# A column list the many-dataset read accepts, so that the fuzz input also reaches its rows.
COLUMNS = b'{"columns": [{"fieldName": "a", "name": "A", "dataTypeName": "text"}]}'
_WHEN = datetime(2026, 1, 1, tzinfo=UTC)


class Finding(AssertionError):
    """An adapter returned something outside its contract."""


class OverMaxRows(Finding):
    """An adapter yielded more records than max_rows."""


def _check(pages: object) -> None:
    total = 0
    for page in pages:  # type: ignore[attr-defined]
        for rec in page.records:
            if not isinstance(rec, dict) or any(isinstance(v, dict | list) for v in rec.values()):
                raise Finding(f"a record that is not flat: {rec!r}")
        total += len(page.records)
        if total > MAX_ROWS:
            raise OverMaxRows(f"{total} records yielded with max_rows={MAX_ROWS}")


def _guarded(pages: object) -> None:
    """A many-dataset read: every row record stays flat, no more than max_rows rows, and the person-level guard
    reads each page."""
    total = 0
    for page in pages:  # type: ignore[attr-defined]
        guard_page("fuzz", page)
        for rec in page.records:
            if not isinstance(rec, dict) or any(isinstance(v, dict | list) for v in rec.values()):
                raise Finding(f"a record that is not flat: {rec!r}")
        total += sum(rec.get("record_kind") == "row" for rec in page.records)
        if total > MAX_ROWS:
            raise OverMaxRows(f"{total} rows yielded with max_rows={MAX_ROWS}")


def TestOneInput(data: bytes) -> None:
    raw = RawFetch(url="https://data.example.gov/x", content=data, sha256=hashlib.sha256(data).hexdigest(),
                   retrieved_at=_WHEN)  # fmt: skip

    listed = RawFetch(url="https://data.example.gov/y", content=COLUMNS,
                      sha256=hashlib.sha256(COLUMNS).hexdigest(), retrieved_at=_WHEN)  # fmt: skip

    def fetch(_url: str) -> RawFetch:
        return raw

    def fetch_rows(url: str) -> RawFetch:
        return listed if "/api/views/" in url else raw

    runs: dict[str, Callable[[], object]] = {
        "socrata.pages": lambda: _check(socrata.pages(ENTRY, fetch, max_rows=MAX_ROWS)),  # type: ignore[arg-type]
        "socrata.publisher_fields": lambda: socrata.publisher_fields(ENTRY, fetch),  # type: ignore[arg-type]
        "socrata.table_fields": lambda: socrata.table_fields(ENTRY, fetch, TABLES),  # type: ignore[arg-type]
        "socrata.table_pages": lambda: _guarded(
            socrata.table_pages(ENTRY, fetch_rows, TABLES, max_rows=MAX_ROWS)
        ),  # type: ignore[arg-type]
        "who_gho.pages": lambda: _check(who_gho.pages(ENTRY, fetch, max_rows=MAX_ROWS)),  # type: ignore[arg-type]
        "who_gho.publisher_fields": lambda: who_gho.publisher_fields(ENTRY, fetch),  # type: ignore[arg-type]
    }
    for run in runs.values():
        try:
            run()
        except ValueError:
            continue


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
