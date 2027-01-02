"""The pictures of Tableau tabs a scheduled job keeps and scans (page_pictures.py). Every page here is made up."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import crawl, ingest, kept_live, page_pictures
from health_data_registry.browser_fetch import BrowserResult, PagePicture
from health_data_registry.fetch import FetchRefused, FetchResult
from health_data_registry.registry import Dataset, PrintedTotal, Tableau, load_registry
from health_data_registry.tools import series_for
from tests.tableau_helpers import boot, col, pane

SOURCE = "detroit_dhd_epi_annual"
URL = "https://codtableau.detroitmi.gov/t/DHD/views/EpidemiologyDashboard_17430955327340/TB?:embed=y"
RULE = PrintedTotal(
    view="TB",
    worksheet="Yearly",
    field="SUM(Cases)",
    where={"Location": "State"},
    label="cases across the state",
    number="before",
)


def data(*, flagged: bool = False) -> bytes:
    """Two State rows (10 and 20 cases) and one Town row, the counts as display text only."""
    values = {"cstring": ["Town", "State", "<6"], "integer": [10, 20, 7]}
    cases = [-3 if flagged else 0, 1, 2]
    sheet = {
        "vizDataColumns": [col("Location", "cstring", [0], [0]), col("SUM(Cases)", "integer", [0], [1])],
        "paneColumnsList": [pane(([1, 1, 0], []), ([], cases))],
    }
    return boot({"Yearly": sheet}, values)


def picture(text: str, png: bytes = b"one", minute: int = 0) -> PagePicture:
    return PagePicture(png, text, datetime(2026, 1, 2, 3, minute, tzinfo=UTC).isoformat())


@pytest.fixture
def epi() -> Dataset:
    return load_registry().get(SOURCE)


def keeper(lake: Path, ds: Dataset, read: str | None = "1,234\nat 10:15 AM") -> page_pictures.PageKeeper:
    return page_pictures.PageKeeper(lake, ds, ocr=lambda _path: read)


def show(kept: page_pictures.PageKeeper, url: str, shot: PagePicture, body: bytes | None) -> None:
    """One tab as a run sees it: handed over by the getter, scanned and stored after."""
    kept(url, shot, body)
    kept.keep()


def records(kept: page_pictures.PageKeeper) -> list[dict[str, Any]]:
    found = sorted(kept.folder.glob("*/*.page.json"))
    return [json.loads(p.read_text(encoding="utf-8")) for p in found]


def test_the_same_page_is_kept_once_and_a_clock_or_a_tile_does_not_count(
    tmp_path: Path, epi: Dataset
) -> None:
    kept = keeper(tmp_path, epi)
    show(kept, URL, picture("Footnote one. 9:00"), data())
    show(kept, URL, picture("Footnote one. 9:00", minute=1), data())  # the very same picture
    show(kept, URL, picture("Footnote one. 17:45:02", png=b"a tile moved", minute=2), data())
    assert (kept.taken, kept.stored, kept.changed) == (3, 1, {})
    assert len(list(kept.folder.glob("TB/*.png"))) == 1
    (first,) = records(kept)
    assert first["url"] == URL and len(first["sha256"]) == 64 and first["picture_text"].startswith("1,234")


def test_changed_wording_is_listed_privately_and_only_counted_in_the_log(
    tmp_path: Path, epi: Dataset
) -> None:
    show(keeper(tmp_path, epi), URL, picture("Footnote one."), data())
    later = keeper(tmp_path, epi)
    show(later, URL, picture("Footnote two.\nA new tab", png=b"two", minute=1), data())
    record = records(later)[-1]
    assert record["new_lines"] == ["A new tab", "Footnote two."] and record["gone_lines"] == ["Footnote one."]
    said = "\n".join(later.lines())
    assert "TB changed (2 lines new, 1 gone)" in said
    assert "Footnote" not in said and "1,234" not in said
    assert records(later)[0]["new_lines"]  # the first read: everything is new, and nothing was rewritten
    unsaid = record["we_say_unstated"]  # what we say the publisher leaves unsaid, to read beside the page
    assert unsaid and set(unsaid) < set(epi.entry.caveats)


def test_without_text_recognition_only_the_pages_own_words_count(tmp_path: Path, epi: Dataset) -> None:
    kept = keeper(tmp_path, epi, read=None)
    show(kept, URL, picture("Same words"), data())
    show(kept, URL, picture("Same words", png=b"drawn differently", minute=1), data())
    assert kept.stored == 1 and "2 pictures had no text recognition" in "\n".join(kept.lines())
    show(kept, URL, picture("Other words", png=b"three", minute=2), data())
    assert kept.stored == 2 and records(kept)[-1]["gone_lines"] == ["Same words"]


def test_a_picture_first_stored_unread_is_read_when_recognition_is_back(tmp_path: Path, epi: Dataset) -> None:
    show(keeper(tmp_path, epi, read=None), URL, picture("Words"), data())
    later = keeper(tmp_path, epi, read="drawn words")
    show(later, URL, picture("Words", minute=1), data())
    assert later.stored == 1 and records(later)[-1]["picture_text"] == "drawn words" and not later.changed


def test_the_totals_add_the_column_answers_read() -> None:
    sheet = {
        "vizDataColumns": [col("SUM(Cases)", "integer", [0], [0])],
        "paneColumnsList": [pane(([0], [1]))],
    }
    rule = RULE.model_copy(update={"where": {}})
    assert page_pictures.data_total(rule, boot({"Yearly": sheet}, {"integer": [5, 8]})) == 8


@pytest.mark.parametrize(
    ("page", "flagged", "result"),
    [
        ("(12% of 30 cases across\n the state)", False, "matches"),
        ("31 cases across the state", False, "differs"),
        ("no total here", False, "not on the page"),
        ("30 cases across the state", True, "not in the data"),
    ],
)
def test_a_printed_total_is_compared_with_the_data_read(page: str, flagged: bool, result: str) -> None:
    assert page_pictures.check_total(RULE, data(flagged=flagged), page, None) == result
    assert page_pictures.check_total(RULE, data(flagged=flagged), None, page) == result  # only drawn


def test_a_total_reads_the_label_on_either_side_and_needs_its_data() -> None:
    after = RULE.model_copy(update={"number": "after", "label": "Total"})
    assert page_pictures.printed_total(after, "Total: 1,030") == 1030
    for body in (None, b"not a dashboard answer"):
        assert page_pictures.check_total(RULE, body, "30 cases across the state") == "not in the data"
    other = RULE.model_copy(update={"worksheet": "Gone"})
    assert page_pictures.data_total(other, data()) is None
    nobody = RULE.model_copy(update={"where": {"Location": "Nowhere"}})
    assert page_pictures.data_total(nobody, data()) is None


def test_a_total_that_differs_is_a_data_check_that_holds_nothing_back(tmp_path: Path, epi: Dataset) -> None:
    spec = epi.entry.source.tableau
    assert spec is not None
    rules = spec.model_copy(update={"printed_totals": [RULE]})
    changed = epi.entry.source.model_copy(update={"tableau": rules})
    ds = Dataset(**{**vars(epi), "entry": epi.entry.model_copy(update={"source": changed})})
    kept = keeper(tmp_path, ds, read="")
    show(kept, URL, picture("30 cases across the state"), data())
    show(kept, URL, picture("31 cases across the state", png=b"two", minute=1), data())
    said = "\n".join(kept.lines())
    assert "1 differs, 1 matches" in said and "nothing is held back" in said and "31" not in said
    assert records(kept)[-1]["totals"] == [{"label": RULE.label, "result": "differs"}]


def test_the_catalogued_totals_find_the_figure_each_tab_prints(epi: Dataset) -> None:
    spec = epi.entry.source.tableau
    assert spec is not None and spec.notes_view == "NotesResources"
    assert sorted(r.view for r in spec.printed_totals) == sorted(v.view for v in spec.views)
    for rule in spec.printed_totals:
        assert page_pictures.printed_total(rule, "(1.0% of 2,345 cases\nacross Michigan)") == 2345


# Every tab each Tableau source's browser may open. A new one is a change here, seen in review: the measles
# dashboard's exposure-site tab is on no list.
OPENED = {
    "detroit_dhd_epi_annual": {
        "TB", "Chlamydia",
        "Gonorrhea",
        "HepB", "HepC", "Syphilis-C", "Syphilis-L", "Syphilis-PS", "NotesResources"
    },
    "detroit_dhd_epi_demographics": {"TB", "Chlamydia", "Gonorrhea", "HepB", "HepC", "Syphilis-C", "Syphilis-L", "Syphilis-PS", "HIV"},
    "detroit_dhd_hiv_annual": {"HIV"},
    "detroit_dhd_covid_archive_daily": {"TimelineCasesDashboard"},
    "detroit_dhd_covid_deaths_daily": {"TimelineCasesDashboard"},
    "detroit_dhd_covid_demographics": {"DemographicCasesDashboard"},
    "detroit_dhd_covid_hospital": {"HospitalCapacityDashboard"},
    "detroit_dhd_covid_vax_age": {"CitywideStats"},
    "detroit_dhd_covid_vax_michigan": {"CitywideStats"},
    "detroit_dhd_covid_vax_places": {"CitywideStats"},
    "detroit_dhd_covid_vax_sex": {"CitywideStats"},
    "detroit_dhd_covid_zip": {"ZIPCodeCaseDashboard"},
    "detroit_dhd_ehe": {"EHEDashboard"},
    "detroit_dhd_measles_cases": {"Cases"},
    "detroit_dhd_measles_vaccination": {"Vaccinations"},
    "detroit_dhd_resp_ed_demographics": {"Illness"},
    "detroit_dhd_resp_ed_weekly": {"Illness"},
    "detroit_dhd_resp_immunization": {"Immunization"},
    "detroit_dhd_ryan_white": {"RyanWhitePartADashboard"},
    "mdhhs_house_district_immunization": {"Immunizations"},
    "mdhhs_hiv_causes_of_death": {"HOME"},
    "mdhhs_hiv_deaths_by_year": {"HOME"},
    "mdhhs_hiv_mortality_demographics": {"HOME"},
    "mdhhs_measles_breakdowns": {"Caseinformation"},
    "mdhhs_measles_county": {"Outbreaks"},
    "mdhhs_measles_county_status": {"Forproviders"},
    "mdhhs_measles_state": {"Outbreaks", "Summary"},
    "mdhhs_measles_weekly": {"Summary"},
    "mdhhs_resp_admissions": {"DashboardSummary"},
    "mdhhs_senate_district_immunization": {"Immunizations"},
    "mdhhs_resp_ed_overall": {"SOverall"},
    "mdhhs_resp_imm_covid_state_coverage": {"TrendStateCovg"},
    "mdhhs_resp_imm_covid_state_doses": {"TrendAdminState"},
    "mdhhs_resp_imm_flu_state_coverage": {"TrendStateCovg"},
    "mdhhs_resp_imm_flu_state_doses": {"TrendAdminState"},
    "mdhhs_resp_imm_rsv_infant": {"RSVmAb-Covg"},
    "mdhhs_resp_imm_rsv_older": {"RSVvax-Covg"},
    "mdhhs_resp_imm_state_age": {"DemographicState-Age"},
    "mdhhs_resp_imm_summary": {"Summary"},
    "mdhhs_resp_imm_summary_places": {"Summary"},
}  # fmt: skip


def test_the_tabs_each_source_may_open_are_the_listed_ones() -> None:
    listed = {
        ds.id: {v.view for v in spec.views} | ({spec.notes_view} - {None})
        for ds in load_registry()
        if (spec := ds.entry.source.tableau) is not None
    }
    assert listed == OPENED


@pytest.mark.parametrize("tab", ["ExposureMap", "MainMenu"])
def test_a_tab_the_source_does_not_list_is_never_opened(tab: str) -> None:
    asked: list[str] = []

    def browser(url: str, **_kw: Any) -> BrowserResult:
        asked.append(url)
        raise AssertionError("not reached")

    reg = load_registry()
    ds = reg.get("mdhhs_measles_county")
    getter = crawl.fetcher(reg, robots=False, browser=browser)
    with pytest.raises(FetchRefused, match="isn't listed"):
        getter.for_source(ds.entry.source)(f"{ds.entry.source.api_url}/{tab}?:embed=y")
    assert asked == []


def test_a_total_names_a_view_that_is_read() -> None:
    with pytest.raises(ValueError, match="aren't read"):
        Tableau.model_validate({"views": [], "printed_totals": [RULE.model_dump()]})


def test_a_picture_that_cannot_be_kept_never_fails_the_read(tmp_path: Path, epi: Dataset) -> None:
    def broken(_path: Path) -> str:
        raise RuntimeError("no")

    kept = page_pictures.PageKeeper(tmp_path, epi, ocr=broken)
    show(kept, URL, picture("x"), None)
    assert kept.failed == 1 and "could not be taken or kept" in "\n".join(kept.lines())


def test_the_notes_tab_is_opened_once_through_the_given_getter(tmp_path: Path, epi: Dataset) -> None:
    asked: list[str] = []
    kept = keeper(tmp_path, epi)
    kept.read_notes(asked.append)
    assert asked == []  # no tab was pictured, so no extra visit

    def get(url: str) -> None:
        asked.append(url)
        kept(url, picture("Notes"), None)

    show(kept, URL, picture("x"), None)
    kept.read_notes(get)
    assert [u.split("/")[-1].split("?")[0] for u in asked] == ["NotesResources"] and kept.failed == 0

    def refused(_url: str) -> None:
        raise FetchRefused("blocked", "refused")

    kept.read_notes(refused)
    assert kept.failed == 1


@pytest.mark.parametrize(
    ("program", "outcome", "read"),
    [(None, None, None), ("/usr/bin/t", "words", "words"), ("/usr/bin/t", OSError("x"), None)],
)
def test_text_recognition_is_the_installed_program_or_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, program: str | None, outcome: Any, read: str | None
) -> None:
    def run(args: list[str], **_kw: Any) -> Any:
        assert args[0] == program
        if isinstance(outcome, Exception):
            raise outcome
        return subprocess.CompletedProcess(args, 0, stdout=outcome)

    monkeypatch.setattr(page_pictures.shutil, "which", lambda _name: program)
    monkeypatch.setattr(page_pictures.subprocess, "run", run)
    assert page_pictures.tesseract(tmp_path / "p.png") == read


def test_only_a_job_that_asks_for_pictures_gets_them() -> None:
    reg = load_registry()
    seen: list[dict[str, Any]] = []
    got: list[tuple[str, PagePicture, bytes | None]] = []

    def answer(url: str) -> FetchResult:
        return FetchResult(url, url, 200, b"2;{}", "text/plain", "0" * 64, datetime.now(UTC))

    def browser(url: str, **kw: Any) -> BrowserResult:
        seen.append(kw)
        shot = picture("x") if kw.get("picture") else None
        return BrowserResult(page=answer(url), captured=(answer(url),), picture=shot)

    crawl.fetcher(reg, robots=False, browser=browser)(URL)  # the server's live read
    assert "picture" not in seen[0]
    crawl.fetcher(reg, robots=False, browser=browser, pictures=lambda *a: got.append(a))(URL)
    assert seen[1]["picture"] is True and got == [(URL, picture("x"), b"2;{}")]


def test_the_stores_carry_their_pages_and_the_server_never_downloads_them() -> None:
    from fnmatch import fnmatch

    assert (ingest.PAGE_UPLOADS, ingest.PAGE_RECORDS) == (page_pictures.UPLOADED, page_pictures.RESTORED)
    for name in ("pages/TB/a.png", "pages/TB/a.page.json"):
        assert not any(fnmatch(name, p) for p in ingest.STORE_FILES)


def test_a_live_source_sends_its_pages_into_its_own_folder(
    tmp_path: Path, epi: Dataset, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    api = type("Api", (), {"upload_folder": lambda self, **kw: sent.append(kw)})()
    monkeypatch.setattr(kept_live, "_repo", lambda _api: "owner/saved")
    kept_live.upload_pages(api, tmp_path, epi)
    assert sent == []
    show(keeper(tmp_path, epi), URL, picture("x"), None)
    kept_live.upload_pages(api, tmp_path, epi)
    assert sent[0]["path_in_repo"] == SOURCE and sent[0]["allow_patterns"] == ["pages/*"]


@pytest.mark.parametrize("broken", ["upload", "folder"])
def test_a_page_upload_that_fails_never_fails_the_run(
    tmp_path: Path,
    epi: Dataset,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    broken: str,
) -> None:
    def fail(*_a: Any, **_kw: Any) -> None:
        raise OSError(broken)

    kept = keeper(tmp_path, epi)
    kept(URL, picture("x"), None)
    job = ingest.Job(load_registry(), tmp_path, epi, None, pages=(kept, None))  # type: ignore[arg-type]
    ingest._pages(job, type("Held", (), {"save_pages": fail})(), ingest.HostState.of(tmp_path, epi))
    monkeypatch.setattr(kept_live, "upload_pages", fail)
    kept_live._keep_pages(kept, None, False, object(), tmp_path, epi)
    assert capsys.readouterr().out.count("weren't uploaded (OSError)") == 2 and kept.stored == 1


def test_pages_go_up_after_the_rows_in_their_own_commit(tmp_path: Path, epi: Dataset) -> None:
    sent: list[dict[str, Any]] = []
    api = type("Api", (), {"create_commit": lambda self, **kw: sent.append(kw)})()
    held = ingest.Storage(api, tmp_path, [epi.id], "owner/state")
    held._store_repo = lambda _s: "owner/store"  # type: ignore[method-assign]
    held.save_pages()
    assert sent == []
    show(keeper(tmp_path, epi), URL, picture("x"), None)
    held.save_pages()
    [commit] = sent
    assert {op.path_in_repo.split("/")[0] for op in commit["operations"]} == {"pages"}


def test_the_older_name_still_finds_detroits_latent_syphilis() -> None:
    found = series_for(load_registry(), "late syphilis", source_id=SOURCE)
    assert {s.condition for _ds, s in found} == {"SyphilisLyear"}


@pytest.mark.parametrize("stopped", [True, False])
def test_a_refusal_met_after_the_read_is_said_on_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stopped: bool
) -> None:
    monkeypatch.setattr(ingest, "stopped_until", lambda _host, root: "tomorrow" if stopped else None)
    ingest._say_if_stopped("dash.example.gov", tmp_path)
    assert ("a refusal" in capsys.readouterr().out) is stopped
