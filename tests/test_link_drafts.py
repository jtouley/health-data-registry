"""Drafts from a trial pull's profile (link_drafts.py): they load through the registry's own models."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from health_data_registry import link_drafts
from health_data_registry.link_profile import Table, profile
from health_data_registry.registry import load_dataset

LINK = {
    "url": "https://www.example.gov/health/files/toy.csv",
    "page_url": "https://www.example.gov/health/one",
    "text": "Toy fever counts",
}
CSV = b'Year,County,Cases,Rate,2024 note\n2024,Alpha,"1,204",3.5,a\n2025,Beta,*,4.0,b\n2025,Alpha,9,1.5,c\n'
SHA = "a" * 64


def _documents(content: bytes, url: str = LINK["url"]) -> dict[str, dict[str, object]] | None:
    found, encoding, tables = profile(content, "toy")
    return link_drafts.documents(
        found.format, encoding, tables, link=LINK | {"url": url}, publisher="Example department", sha256=SHA,
        today="2026-12-26",
    )  # fmt: skip


def test_a_draft_loads_as_a_private_draft_with_open_questions(tmp_path: Path) -> None:
    docs = _documents(CSV)
    assert docs is not None
    ident = link_drafts.write_draft(tmp_path, docs)
    assert ident == "found_example_toy_aaaaaa"
    got = load_dataset(tmp_path, tmp_path / "catalog" / f"{ident}.yaml")
    assert (got.entry.status, got.entry.hosting, got.entry.source.kind) == ("draft", "private", "https_csv")
    assert got.entry.years.start == 2024 and got.entry.years.end == 2025
    columns = {c.name: c.physical_type for c in got.contract.columns}
    assert columns == {
        "year": "BIGINT", "county": "VARCHAR", "cases": "VARCHAR", "rate": "DOUBLE", "c_2024_note": "VARCHAR",
    }  # fmt: skip
    questions = yaml.safe_load((tmp_path / "contracts" / f"{ident}.odcs.yaml").read_text())
    text = " ".join(questions["customProperties"][-1]["value"])
    assert "Licence" in text and "'*'" in text


@pytest.mark.parametrize(
    "content, url, kind",
    [
        (b"a\tb\n1\t2\n", "https://www.example.gov/health/t.tsv", "https_file"),
        (
            b"<table><tr><th>State</th><th>Cases</th></tr><tr><td>Ohio</td><td>3</td></tr></table>",
            "https://www.example.gov/health/page",
            "html_table",
        ),
        (b'[{"state": "Ohio", "cases": "3"}]', "https://data.example.gov/resource/ab12-cd34.json", "socrata"),
    ],
)
def test_each_readable_shape_names_its_adapter_type(
    tmp_path: Path, content: bytes, url: str, kind: str
) -> None:
    docs = _documents(content, url)
    assert docs is not None
    ident = link_drafts.write_draft(tmp_path, docs)
    assert load_dataset(tmp_path, tmp_path / "catalog" / f"{ident}.yaml").entry.source.kind == kind


@pytest.mark.parametrize(
    "fmt, url", [("xlsx", "https://www.example.gov/h/t.xlsx"), ("pdf", "https://www.example.gov/h/t.pdf")]
)
def test_workbooks_and_reports_draft_too(tmp_path: Path, fmt: str, url: str) -> None:
    table = Table("Data", ["State", "Cases"], [["Ohio", "3"]], 2)
    docs = link_drafts.documents(
        fmt, "", [table, table], link=LINK | {"url": url}, publisher="Example", sha256=SHA, today="2026-12-26"
    )  # fmt: skip
    assert docs is not None and link_drafts.write_draft(tmp_path, docs)


def test_nothing_is_drafted_when_no_type_reads_the_file(tmp_path: Path) -> None:
    assert _documents(b'[{"state": "Ohio", "cases": "3"}]', "https://www.example.gov/api/data") is None
    docs = _documents(CSV)
    assert docs is not None
    docs[next(n for n in docs if n.startswith("semantic/"))]["dataset"] = "another"
    assert link_drafts.write_draft(tmp_path, docs) == ""
    assert not list(tmp_path.rglob("*.yaml"))
