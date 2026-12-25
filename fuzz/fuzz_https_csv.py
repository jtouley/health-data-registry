# SPDX-License-Identifier: Apache-2.0
"""Fuzz the https_csv adapter's file reader with arbitrary bytes.

Property: records() returns one dict per row, or raises ValueError, the
module's documented refusal (UnicodeDecodeError is one). Any other exception is a finding. Time and memory are
bounded by the libFuzzer options in fuzz/fuzz_https_csv.options.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import atheris

with atheris.instrument_imports():
    from health_data_registry.adapters import https_csv

ENTRIES = [
    SimpleNamespace(id="fuzz_utf8", source=SimpleNamespace(encoding="utf-8")),
    SimpleNamespace(id="fuzz_latin1", source=SimpleNamespace(encoding="latin-1")),
]


class Finding(AssertionError):
    """records() returned something outside its contract."""


def TestOneInput(data: bytes) -> None:
    for entry in ENTRIES:
        try:
            recs = https_csv.records(entry, data)  # type: ignore[arg-type]
        except ValueError:
            continue
        for rec in recs:
            if not isinstance(rec, dict) or not all(isinstance(v, str) for v in rec.values()):
                raise Finding(f"a record that is not text keyed by column: {rec!r}")


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
