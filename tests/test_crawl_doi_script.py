"""scripts/crawl_doi.py: the step the crawl-doi.yml workflow runs. The harvest itself is faked."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import doi_harvest
from health_data_registry.fetch import FetchRefused

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "crawl_doi.py"


def load() -> Any:
    spec = importlib.util.spec_from_file_location("crawl_doi", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_writes_the_workflow_outputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = load()
    seen: dict[str, Any] = {}

    def fake(registry: Any, lake: Path, conference: str, **kw: Any) -> doi_harvest.HarvestSummary:
        seen.update(kw, conference=conference, lake=lake)
        return doi_harvest.HarvestSummary(source="icid_abstracts", year=2022, listed=4, rows=4, complete=True)

    out = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("HDR_LAKE", str(tmp_path / "lake"))
    monkeypatch.setenv("HDR_PRIVATE_HF_OWNER", "example-org")
    monkeypatch.setattr(doi_harvest, "harvest", fake)
    assert mod.main(["icid", "--year", "2022", "--max-records", "4", "--no-enrich"]) == 0
    assert seen == {
        "conference": "icid", "lake": tmp_path / "lake", "year": 2022, "max_records": 4, "enrich": False,
    }  # fmt: skip
    assert out.read_text().splitlines() == [
        "source=icid_abstracts",
        f"folder={tmp_path / 'lake' / 'private' / 'icid_abstracts'}",
        "private_repo=example-org/health-data-registry-private-icid-abstracts",
        "complete=true",
        "rows=4",
    ]
    assert "icid_abstracts 2022: 4 DOIs listed" in capsys.readouterr().out
    monkeypatch.delenv("HDR_PRIVATE_HF_OWNER")
    monkeypatch.setattr(
        doi_harvest, "harvest", lambda *a, **k: doi_harvest.HarvestSummary(source="icid_abstracts", year=2022)
    )
    assert mod.main(["icid"]) == 0
    tail = out.read_text().splitlines()[-3:]
    assert tail == [
        "private_repo=jtouley/health-data-registry-private-icid-abstracts",
        "complete=false",
        "rows=0",
    ]
    monkeypatch.delenv("GITHUB_OUTPUT")
    assert mod.main(["icid"]) == 0


def test_stops_in_plain_words(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mod = load()
    assert mod.main(["croi"]) == 1
    assert "::error::harvest stopped: 'croi' is not a DOI-harvested conference" in capsys.readouterr().err

    def busy(*a: Any, **k: Any) -> Any:
        raise FetchRefused("rate_limited", "Run it again later.")

    monkeypatch.setattr(doi_harvest, "harvest", busy)
    assert mod.main(["apic"]) == 1
    assert "::error::harvest stopped: Run it again later." in capsys.readouterr().err


def test_all_years_harvests_every_catalogued_year_and_writes_the_job_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = load()
    asked: list[int | None] = []

    def fake(registry: Any, lake: Path, conference: str, **kw: Any) -> doi_harvest.HarvestSummary:
        asked.append(kw["year"])
        return doi_harvest.HarvestSummary(
            source="shea_abstracts", year=kw["year"], listed=2, rows=2, complete=True
        )

    out, summary = tmp_path / "out.txt", tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("HDR_LAKE", str(tmp_path / "lake"))
    monkeypatch.setattr(doi_harvest, "harvest", fake)
    assert mod.main(["shea", "--year", "all"]) == 0
    from health_data_registry.registry import load_registry

    ds = doi_harvest.conference_dataset(load_registry(), "shea")
    years = sorted({s.year for s in ds.entry.source.supplements})
    assert asked == years and len(years) > 1  # every year the catalog lists, oldest first
    lines = out.read_text().splitlines()
    assert "complete=true" in lines and f"rows={2 * len(years)}" in lines
    assert summary.read_text().count("- shea_abstracts ") == len(years)

    # A stop names itself in the job summary; one year not read to the end makes the run incomplete.
    def stops(*a: Any, **k: Any) -> Any:
        raise FetchRefused("rate_limited", "Run it again later.")

    monkeypatch.setattr(doi_harvest, "harvest", stops)
    assert mod.main(["shea", "--year", "all"]) == 1
    assert "**Harvest stopped:** Run it again later." in summary.read_text()
    monkeypatch.setattr(
        doi_harvest,
        "harvest",
        lambda *a, **k: doi_harvest.HarvestSummary(
            source="shea_abstracts", year=k["year"], complete=k["year"] != years[0]
        ),
    )
    assert mod.main(["shea", "--year", "all"]) == 0
    assert out.read_text().splitlines()[-2] == "complete=false"


def test_a_year_must_be_a_number_or_all() -> None:
    with pytest.raises(SystemExit):
        load().main(["shea", "--year", "latest"])


def test_all_skips_unverified_routes_and_a_stop_still_names_where_the_kept_years_go(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from health_data_registry.registry import load_registry

    mod = load()
    sups = doi_harvest.conference_dataset(load_registry(), "icid").entry.source.supplements
    verified = sorted(s.year for s in sups if s.verified)
    unverified = sorted(s.year for s in sups if not s.verified)
    assert verified and unverified  # ICID has both today; the test needs both
    asked: list[int] = []

    def fake(registry: Any, lake: Path, conference: str, **kw: Any) -> doi_harvest.HarvestSummary:
        asked.append(kw["year"])
        if len(asked) == 2:
            raise FetchRefused("rate_limited", "Run it again later.")
        return doi_harvest.HarvestSummary(source="icid_abstracts", year=kw["year"], rows=3, complete=True)

    out, summary = tmp_path / "out.txt", tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("HDR_LAKE", str(tmp_path / "lake"))
    monkeypatch.setattr(doi_harvest, "harvest", fake)
    assert mod.main(["icid", "--year", "all"]) == 1
    assert asked == verified[:2]  # unverified years are never harvested by `all`
    for year in unverified:
        assert f"icid_abstracts {year}: skipped, its route isn't verified" in summary.read_text()
    lines = out.read_text().splitlines()
    # The stop still tells the upload step where the first year went, and that the run isn't complete.
    assert lines[0] == "source=icid_abstracts" and lines[1].startswith("folder=")
    assert lines[2].endswith("/health-data-registry-private-icid-abstracts")
    assert lines[3:] == ["complete=false", "rows=3"]


def test_a_year_the_conference_does_not_list_is_skipped_not_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = load()
    out = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("HDR_LAKE", str(tmp_path / "lake"))
    monkeypatch.setattr(doi_harvest, "harvest", lambda *a, **k: pytest.fail("nothing is harvested"))
    assert mod.main(["icid", "--year", "1999"]) == 0
    assert out.read_text().splitlines()[-2:] == ["complete=true", "rows=0"]
