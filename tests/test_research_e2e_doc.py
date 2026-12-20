"""The manual end-to-end test of the research workflow with authorized connectors (#907) is documented, linked, and
keeps a deployed run apart from the offline, synthetic pass in CI."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "dev" / "research-connectors-test.md"


def test_the_manual_test_is_documented_and_linked() -> None:
    assert DOC.is_file()
    assert "(research-connectors-test.md)" in (ROOT / "docs" / "dev" / "README.md").read_text(
        encoding="utf-8"
    )


def test_it_covers_what_907_asks_for() -> None:
    text = DOC.read_text(encoding="utf-8")
    for words in ("known positive", "covered year with no match", "year the index doesn't hold",
                  "not connected", "release", "deployed", "synthetic", "a mocked pass is not",
                  "search log", "no patient information", "#872", "#712"):  # fmt: skip
        assert words in text, words
