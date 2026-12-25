# SPDX-License-Identifier: Apache-2.0
"""Fuzz the JSON adapters (Socrata pages and column metadata, WHO GHO OData pages) with arbitrary bytes.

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
    from health_data_registry.adapters import socrata, who_gho
    from health_data_registry.store import RawFetch

MAX_ROWS = 5
ENTRY = SimpleNamespace(
    id="fuzz",
    source=SimpleNamespace(
        host="data.example.gov",
        dataset="abcd-1234",
        api_url="https://data.example.gov/resource/abcd-1234.json",
    ),
)
_WHEN = datetime(2026, 1, 1, tzinfo=UTC)

# A known finding, filed with a reproducer; skipped so the harness keeps finding new ones. The skip matches only
# its issue's exact failure; any other failure still crashes the run. Set it to False when its fix lands.
KNOWN_SOCRATA_OVER_MAX_ROWS = True  # issue #73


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


def known_adapter_error(adapter: str, e: Exception) -> bool:
    """Whether an exception escaping one adapter call is exactly the filed, unfixed finding (#73)."""
    return KNOWN_SOCRATA_OVER_MAX_ROWS and type(e) is OverMaxRows and adapter == "socrata.pages"


def TestOneInput(data: bytes) -> None:
    raw = RawFetch(url="https://data.example.gov/x", content=data, sha256=hashlib.sha256(data).hexdigest(),
                   retrieved_at=_WHEN)  # fmt: skip

    def fetch(_url: str) -> RawFetch:
        return raw

    runs: dict[str, Callable[[], object]] = {
        "socrata.pages": lambda: _check(socrata.pages(ENTRY, fetch, max_rows=MAX_ROWS)),  # type: ignore[arg-type]
        "socrata.publisher_fields": lambda: socrata.publisher_fields(ENTRY, fetch),  # type: ignore[arg-type]
        "who_gho.pages": lambda: _check(who_gho.pages(ENTRY, fetch, max_rows=MAX_ROWS)),  # type: ignore[arg-type]
        "who_gho.publisher_fields": lambda: who_gho.publisher_fields(ENTRY, fetch),  # type: ignore[arg-type]
    }
    for adapter, run in runs.items():
        try:
            run()
        except ValueError:
            continue
        except Exception as e:
            if known_adapter_error(adapter, e):
                continue
            raise


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
