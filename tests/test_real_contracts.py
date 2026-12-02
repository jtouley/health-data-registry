"""The real contracts' structural facts, checked offline on tiny synthetic tables shaped like the publisher's.

dbt review 4: the NNDSS totalRows predicate decides which rows every sum drops. These unit tests load the real
registry (catalog/, contracts/, semantic/) and assert, on hand-written rows, the structure the contract states:
states, DC and New York City add up to US RESIDENTS; adding territories and non-US residents gives TOTAL; census
divisions are summary rows. The numbers are made up; only the layout follows the publisher's.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]


def nndss(area: str, m1: Any, *, summary: bool = False, flag: str | None = None, week: int = 52,
          m3: Any = None, year: int = 2024, label: str = "Legionellosis") -> dict[str, Any]:  # fmt: skip
    return {
        "states": area, "year": str(year), "week": str(week), "label": label, "m1": m1, "m1_flag": flag,
        "m2": None, "m2_flag": None, "m3": m3, "m3_flag": flag if m3 is None else None, "m4": None,
        "m4_flag": None, "location1": None if summary else area, "location2": area if summary else None,
        "sort_order": None,
    }  # fmt: skip


ROWS = [
    nndss("MICHIGAN", "3", m3="30"),
    nndss("NEW YORK", "2", m3="20"),
    nndss("NEW YORK CITY", "4", m3="40"),
    nndss("DISTRICT OF COLUMBIA", None, flag="-"),  # no reported cases: stays empty, never read as 0 (#173)
    nndss("PUERTO RICO", "1", m3="10"),
    nndss("Non-U.S. Residents", "1", summary=True, m3="10"),  # its own bucket, title case as from 2025
    nndss("EAST NORTH CENTRAL", "3", summary=True, m3="30"),  # a census division: a summary row
    nndss("US RESIDENTS", "9", summary=True, m3="90"),
    nndss("US TERRITORIES", "1", summary=True, m3="10"),
    nndss("TOTAL", "11", summary=True, m3="110"),
]


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    f = tmp_path / "nndss.ndjson"
    write_ndjson(f, ROWS)
    lake.mkdir()
    build_snapshot(
        lake,
        reg.get("cdc_nndss_weekly"),
        [raw_fetch("https://data.cdc.gov/resource/x9gk-5huc.json", ROWS)],
        [f],
    )
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def one(eng: Engine, metric: str, **kw: Any) -> Any:
    out = eng.query_metric("cdc_nndss_weekly", metric, **kw)
    assert len(out["rows"]) == 1, out["rows"]
    return out["rows"][0][0]


WEEK = {"condition": "Legionellosis", "mmwr_year": 2024, "mmwr_week": 52}


def test_nndss_sum_of_non_total_rows_equals_the_total_row(real: tuple[Registry, Engine]) -> None:
    _, eng = real
    # Every area with a number (DC's '-' is empty: a sum that includes it adds the others and counts it apart).
    areas = {
        **WEEK,
        "reporting_area": ["MICHIGAN", "NEW YORK", "NEW YORK CITY", "PUERTO RICO", "Non-U.S. Residents"],
    }
    assert one(eng, "weekly_cases", filters=areas) == 11  # = TOTAL: states, NYC, territories, non-US
    assert one(eng, "us_resident_weekly_cases", filters=WEEK) == 9  # the published US RESIDENTS row
    assert one(eng, "year_to_date_cases", filters=areas) == 110
    # With DC's empty '-' value in the sum: the sum of the reported values, and DC counted apart with its flag,
    # never read as 0 (ADR 0018; #186 had given no total at all).
    assert eng.query_metric("cdc_nndss_weekly", "weekly_cases", filters=WEEK)["rows"] == [[11, 1, "-"]]


def test_nndss_year_to_date_is_read_at_one_week(real: tuple[Registry, Engine]) -> None:
    _, eng = real
    # Not read at one week: added up across weeks with the note, and the running total at the last week beside
    # it (was refused; ADR 0018). Here every row is week 52, so the two agree; DC's '-' has no year-to-date
    # number at any week, so it is the one series counted apart from the figure beside the sum.
    out = eng.query_metric("cdc_nndss_weekly", "year_to_date_cases", filters={"condition": "Legionellosis"})
    assert (
        out["rows"] == [[110, 1, "-", 110, "52", 1]] and "counted again in every later week" in out["method"]
    )


def test_nndss_no_reported_cases_stays_empty_with_its_flag(real: tuple[Registry, Engine]) -> None:
    _, eng = real
    out = eng.query_metric(
        "cdc_nndss_weekly", "weekly_cases", filters={**WEEK, "reporting_area": "DISTRICT OF COLUMBIA"}
    )
    assert out["rows"] == [[None, 1, "-"]]  # no number, one empty value, its flag: never read as 0 (#173)
    assert (
        "flagged '-' (no reported cases, in the publisher's codebook) is read as not reported (the maintainer's "
        "declaration in the contract, noCasesCode)"
        in out["method"]
        and "never counted as 0" in out["method"]
    )


STATUSES = ("Confirmed", "Probable", "Total")


def _status_counts(labels: list[str]) -> dict[str, int]:
    """How many condition labels end in each status word (', Total' in either case). The labels are the catalog's
    list of the publisher's own labels, not loaded data; dbt's flag_unmapped_labels queues any published label
    missing from that list, so drift in CDC's labels surfaces there."""
    return {s: sum(x.casefold().endswith(f", {s.casefold()}") for x in labels) for s in STATUSES}


OLD_WORDING = (
    "case status (confirmed, probable) is not published",
    "without a confirmed/probable split",
    "does not publish confirmed and probable",
)


def test_case_status_text_agrees_with_the_publishers_labels() -> None:
    """#174 item 1: the NNDSS caveat said case status isn't published, but 28 of CDC's own labels carry Confirmed,
    Probable or a Total of those two. Wherever labels name a status, no caveat, contract text or the clinicians'
    data conventions may say it isn't published, and the caveat gives the counts the labels give (hard rule 1:
    from the publisher's own labels)."""
    reg = load_registry(ROOT)
    conventions = (ROOT / "docs" / "data-conventions.md").read_text(encoding="utf-8")
    for ds in reg:
        counts = _status_counts(list(ds.condition_labels))
        if not counts["Confirmed"] and not counts["Probable"]:
            continue
        for text in [*ds.entry.caveats, *ds.contract.open_questions, str(ds.contract.raw), conventions]:
            for old in OLD_WORDING:
                assert old not in text.casefold(), text
        said = [c for c in ds.entry.caveats if "case status" in c.casefold()]
        assert len(said) == 1, said
        # Hard rule 2 (ADR 0018): the caveat says what adding would do; it never tells the reader not to.
        assert "never add" not in said[0].casefold(), said[0]
        for status, n in counts.items():
            assert re.search(rf"\b{n} (names )?end in '{status}'", said[0]), (status, n, said[0])
    nndss_ds = reg.get("cdc_nndss_weekly")
    assert _status_counts(list(nndss_ds.condition_labels)) == {"Confirmed": 14, "Probable": 11, "Total": 5}
    (caveat,) = [c for c in nndss_ds.entry.caveats if "case status" in c.casefold()]
    # The two Totals that are not of case statuses are named as such (Q fever's subtypes; CPO's missing parts).
    assert "totals subtypes, not case statuses" in caveat and "no parts published" in caveat, caveat
    assert "not checked against the counts" in caveat and "not confirmed" in caveat, caveat
    (ids,) = [
        p for p in nndss_ds.contract.raw["schema"][0]["customProperties"] if p["property"] == "idDimensions"
    ]
    for said_in_contract in ("14 labels end in ', Confirmed'", "11 in ', Probable'", "5 end in ', Total'"):
        assert said_in_contract in ids["description"], said_in_contract


# The NNDSS contract text before #174, item 1: what the hub release built with 0.1.0 was built from.
PRE_174_ID_DIMENSIONS = (
    "Condition is the publisher label (no NNDSS event code or ICD-10 code is published in this dataset). Case "
    "definitions are not in the data (see openQuestions; https://ndc.services.cdc.gov/). Case status is not a "
    "column: counts are published per condition without a confirmed/probable split. Organism is part of the label "
    "for Candida auris only; no resistance field. Period is MMWR year and week. Provisional status is by reporting "
    "year per the dataset footnote, not a column."
)
PRE_174_LABEL = (
    "Notifiable condition as named in the NNDSS tables (for example Legionellosis, Candida auris, clinical; "
    "Syphilis, Primary and secondary). Case definitions: https://ndc.services.cdc.gov/."
)
PRE_174_CASE_STATUS_QUESTION = (
    "Case status: do these weekly counts include confirmed and probable cases together (per each condition's case "
    "definition)? The dataset does not say; until answered, counts must be described as 'reported cases' with "
    "status unspecified."
)


def _pre_174(text: str) -> str:
    """The 0.1.0 contract rebuilt from the current text: the version and every #174 edit put back, so `decide`
    classifies the real change rather than a version line alone."""
    doc = yaml.safe_load(text)
    doc["version"] = "0.1.0"
    table = doc["schema"][0]
    (ids,) = [p for p in table["customProperties"] if p["property"] == "idDimensions"]
    ids["description"] = PRE_174_ID_DIMENSIONS
    (label,) = [c for c in table["properties"] if c["name"] == "label"]
    label["description"] = PRE_174_LABEL
    (oq,) = [p for p in doc["customProperties"] if p["property"] == "openQuestions"]
    questions = [q for q in oq["value"] if not q.startswith("Labels without a case status beside")]
    oq["value"] = [
        PRE_174_CASE_STATUS_QUESTION if q.startswith("Case status for labels") else q for q in questions
    ]
    assert len(oq["value"]) == len(questions) and PRE_174_CASE_STATUS_QUESTION in oq["value"]
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=10**6)


PRE_288_NOT_INCIDENCE = (
    "people found to carry C. auris on screening swabs (colonisation), not new cases of disease in the population; "
    "for C. auris, the clinical cases take a rate"
)


def _pre_288(text: str) -> str:
    """The 0.1.2 contract's classified paths rebuilt from the current text: #288's notIncidence value put back and
    its notIncidenceLabel and incidenceCounterpart removed. Its descriptions stay as they are: they are metadata, so
    they don't change how `decide` classifies the #174 change."""
    doc = yaml.safe_load(text)
    doc["version"] = "0.1.2"
    (label,) = [c for c in doc["schema"][0]["properties"] if c["name"] == "label"]
    props = [
        p
        for p in label["customProperties"]
        if p["property"] not in ("notIncidenceLabel", "incidenceCounterpart")
    ]
    (ni,) = [p for p in props if p["property"] == "notIncidence"]
    ni["value"] = {"Candida auris, screening": PRE_288_NOT_INCIDENCE}
    label["customProperties"] = props
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=10**6)


def test_nndss_reads_the_release_built_with_0_1_0_once_the_owner_decides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#174: the case-status text is a metadata-only change, so the contract is bumped (0.1.0 -> 0.1.2). The hosted
    server reads the NNDSS release built with 0.1.0 only once the maintainer records that with `decide`, in a pull
    request of its own after this one. The decision here is a synthetic fixture in a copy of the registry, and the
    0.1.0 text is the pre-#174 contract, so `decide` classifies every path this change touches. #288 (0.3.0) then
    changes how answers are read (notIncidenceLabel, incidenceCounterpart), which is never decided compatible: the
    0.1.0 release stops being read until a release built with 0.3.0 passes the gate."""
    import hashlib

    from health_data_registry.hub import Hub, HubError
    from tests.test_contract_compatibility import _commit, _decide, _release, _repo

    root, _ = _repo(tmp_path, "cdc_nndss_weekly")
    contract = root / "contracts" / "cdc_nndss_weekly.odcs.yaml"
    current = contract.read_text(encoding="utf-8")
    assert "\nversion: 0.3.0\n" in current
    text = _pre_288(current)
    # History as the decide command reads it: the text the hub release was built with, then this one.
    old_text = _pre_174(text)
    contract.write_text(old_text, encoding="utf-8")
    _commit(root, "the release's contract text")
    contract.write_text(text, encoding="utf-8")
    _commit(root, "#174")
    old_sha = hashlib.sha256(old_text.encode("utf-8")).hexdigest()
    released = _release(tmp_path / "release", "cdc_nndss_weekly", "0.1.0", old_sha)
    with pytest.raises(HubError) as refused:  # before the maintainer's decision: fail closed
        Hub(url=str(released), cache=tmp_path / "c1").snapshot(load_registry(root).get("cdc_nndss_weekly"))
    assert refused.value.code == "contract_mismatch"
    reason = "Case-status wording and open questions only (#174); the stored rows are the same."
    args = ["compatibility", "cdc_nndss_weekly", "--from", "0.1.0", "--to", "0.1.2", "--class", "metadata"]
    assert _decide(root, monkeypatch, *args, "--by", "maintainer", "--reason", reason) == 0
    _, m = Hub(url=str(released), cache=tmp_path / "c2").snapshot(load_registry(root).get("cdc_nndss_weekly"))
    assert m.release_contract_version == "0.1.0"
    # #288: a change in class rules (or schema) can't be decided compatible, so the 0.1.0 release stops being read.
    contract.write_text(current, encoding="utf-8")
    _commit(root, "#288")
    args = ["compatibility", "cdc_nndss_weekly", "--from", "0.1.2", "--to", "0.3.0", "--class", "metadata"]
    assert _decide(root, monkeypatch, *args, "--by", "maintainer", "--reason", reason) == 1
    with pytest.raises(HubError) as refused:
        Hub(url=str(released), cache=tmp_path / "c3").snapshot(load_registry(root).get("cdc_nndss_weekly"))
    assert refused.value.code == "contract_mismatch"


def test_list_caveats_reads_not_incidence_from_the_contract() -> None:
    """The not-incidence caveat is built from the NNDSS contract's declarations (notIncidence, notIncidenceLabel,
    incidenceCounterpart), not written into code: each declared label gets one row, in the contract's own words."""
    from health_data_registry import tools

    reg = load_registry(ROOT)
    ds = reg.get("cdc_nndss_weekly")
    labels = ds.not_incidence_labels()
    assert labels, "the NNDSS contract declares at least one notIncidence label"
    out = tools.list_caveats(reg, source_id="cdc_nndss_weekly", fmt="json")
    assert isinstance(out, dict)
    rows = [r[2] for r in out["rows"] if r[:2] == ["cdc_nndss_weekly", "not incidence"]]
    assert len(rows) == len(labels)
    for label, text in zip(labels, rows, strict=True):
        assert text.startswith(f"'{label}' counts {ds.not_incidence(label)}.")
        assert f"counts {ds.not_incidence_label(label)};" in text
        other = ds.incidence_counterpart(label)
        assert other is not None and f"with the '{other}' figure beside it" in text
    # No geography row restates a not-incidence declaration in code.
    assert not any("not incidence" in r[2] for r in out["rows"] if r[0] == "all")
