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
from tests.real_contracts_helpers import nndss

ROOT = Path(__file__).resolve().parents[1]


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
        "flagged '-' (no reported cases, in the publisher's codebook) is read as not reported"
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
    # The two Totals that are not of case statuses are named as such (Q fever's subtypes; CPO's parts).
    assert "totals subtypes, not case statuses" in caveat and "it is the sum of" in caveat, caveat
    assert "CDC doesn't say it equals their sum" in caveat and "may count the same cases twice" in caveat, (
        caveat
    )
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


PRE_226_NOT_INCIDENCE = (
    "people found to carry C. auris on screening swabs (colonisation), not new cases of disease in the population; "
    "for C. auris, the clinical cases take a rate"
)


# 0.1.3's metadata edits, each as (0.1.3 text, 0.1.0 text, times it occurs): the end of two quality-rule
# descriptions, and the spelling of colonisation in one open question.
PRE_0_1_3 = [
    (
        ". The marts keep every row too, and each mart has its own row-count test against the intermediate model.",
        "; it becomes a reconciliation of the data once a mart can change the grain (#131).",
        2,
    ),
    ("screening (colonisation) to GBD", "screening (colonization) to GBD", 1),
    ("coarse pairing; colonisation is not disease", "coarse pairing; colonization is not disease", 1),
]


def _pre_174(text: str) -> str:
    """The 0.1.0 contract rebuilt from the current text: the version and every #174 edit put back, so `decide`
    classifies the real change rather than a version line alone. 0.1.3's edits are put back too, so `decide` also
    classifies those paths."""
    for new, old, times in PRE_0_1_3:
        assert text.count(new) == times, new
        text = text.replace(new, old)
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


def _at_0_1_3(text: str) -> str:
    """The 0.1.3 contract, rebuilt from the current text: #462's printedUnder (a later change, bumped to 0.2.0), the
    label crosswalk (0.3.0 on main, a schema change of its own that no decision can make compatible), #226's schema
    properties (0.3.0 on its branch; the two together were 0.4.0) and #223's coverage declaration (0.4.0 on main, a
    schema change too; all three together are 0.5.0) and #299's caseStatusByCondition, caseDefinitions, licence
    description and geographyBasis (0.6.0: schema, terms and rules changes) and #471's countsDeaths with its open
    question (0.7.0) taken out, so this test still checks the metadata changes from 0.1.0 to 0.1.3 alone. #913's
    gbdScope (0.6.1) is metadata (#950) and is taken out too, as it isn't part of 0.1.3, and so is #1019's sentence on
    the count columns (0.7.1). The flag codes' move to enum (0.8.0, #1152) stays in: both texts compared here have it,
    so it changes nothing between them. printedUnder's outOfOrder (0.9.0, #1151) goes with printedUnder."""
    doc = yaml.safe_load(text)
    assert doc["version"] == "0.9.1"  # 0.9.1: what CDC's own pages say, metadata only
    for column in doc["schema"][0]["properties"]:
        if column["name"] in ("m1", "m2", "m3", "m4"):
            column["description"], said, _ = column["description"].partition(" Under COVID-19-associated ")
            assert said
    top = [
        p
        for p in doc["customProperties"]
        if p["property"] not in ("caseStatusByCondition", "caseDefinitions", "gbdScope")
    ]
    assert len(top) == len(doc["customProperties"]) - 3
    for p in top:
        if p["property"] == "licence":
            p.pop("description")
        if p["property"] == "geographyBasis":
            p.pop("description")
            p["value"] = (
                "patient residence: cases are assigned to the jurisdiction where the patient usually lives (dataset notes)"
            )
    doc["customProperties"] = top
    doc["version"] = "0.1.3"
    (states,) = [c for c in doc["schema"][0]["properties"] if c["name"] == "states"]
    states["customProperties"] = [p for p in states["customProperties"] if p["property"] != "printedUnder"]
    # #226's schema changes (notIncidenceLabel, incidenceCounterpart and the notIncidence value) and the label
    # crosswalk undone; #226's descriptions are kept (metadata only).
    (label,) = [c for c in doc["schema"][0]["properties"] if c["name"] == "label"]
    later = (
        "notIncidenceLabel",
        "incidenceCounterpart",
        "countsDeaths",
        "countsDeathsAges",
        "labelCrosswalk",
    )
    kept = [p for p in label["customProperties"] if p["property"] not in later]
    assert len(kept) == len(label["customProperties"]) - len(later)
    label["customProperties"] = kept
    (ni,) = [p for p in label["customProperties"] if p["property"] == "notIncidence"]
    ni["value"] = {"Candida auris, screening": PRE_226_NOT_INCIDENCE}
    doc["customProperties"] = [p for p in doc["customProperties"] if p["property"] != "coverage"]
    (questions,) = [p for p in doc["customProperties"] if p["property"] == "openQuestions"]
    questions["value"] = [q for q in questions["value"] if not q.startswith("countsDeaths ")]
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=10**6)


def test_nndss_reads_the_release_built_with_0_1_0_once_the_owner_decides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#174: the case-status text is a metadata-only change, so the contract is bumped (0.1.0 -> 0.1.2), and 0.1.3
    rewords two quality-rule descriptions and an open question, metadata too. The hosted server reads the NNDSS
    release built with 0.1.0 only once the maintainer records that with `decide`, in a pull request of its own. The
    decision here is a synthetic fixture in a copy of the registry, and the 0.1.0 text is the pre-#174 contract with
    0.1.3's wording put back, so `decide` classifies every path from 0.1.0 to 0.1.3."""
    import hashlib

    from health_data_registry.hub import Hub, HubError
    from tests.contract_compatibility_helpers import _commit, _decide, _release, _repo

    root, _ = _repo(tmp_path, "cdc_nndss_weekly")
    contract = root / "contracts" / "cdc_nndss_weekly.odcs.yaml"
    text = _at_0_1_3(contract.read_text(encoding="utf-8"))
    assert "\nversion: 0.1.3\n" in text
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
    reason = (
        "Case-status wording, open questions (#174) and quality-rule wording; the stored rows are the same."
    )
    args = ["compatibility", "cdc_nndss_weekly", "--from", "0.1.0", "--to", "0.1.3", "--class", "metadata"]
    assert _decide(root, monkeypatch, *args, "--by", "maintainer", "--reason", reason) == 0
    _, m = Hub(url=str(released), cache=tmp_path / "c2").snapshot(load_registry(root).get("cdc_nndss_weekly"))
    assert m.release_contract_version == "0.1.0"


def test_cauris_2022_restatement_is_qualified_beside_the_figures(real: tuple[Registry, Engine]) -> None:
    """A physician read the 2023 table's C. auris figure for 2022 (US 1,001) against 2022's own year-end figure (1,319)
    as an unexplained restatement. get_series must carry, beside the figures, that CDC doesn't say whether the two count
    the same cases, and must state neither the cause nor the definition's effective year as fact (hard rules 1, 2)."""
    from health_data_registry import tools

    reg, eng = real
    entry = reg.get("cdc_nndss_weekly").entry
    said = [
        c
        for c in entry.condition_caveats["Candida auris, clinical"]
        if "doesn't say whether the two figures" in c
    ]
    assert len(said) == 1
    caveat = said[0]
    assert "doesn't say whether the two figures count the same cases" in caveat
    assert (
        "late reports, a change in how cases are counted, or something else" in caveat
    )  # no cause ruled out
    assert (
        "CDC doesn't say which case status it counts" in caveat
        and "changed for 2023" not in caveat
        and "Don't read" not in caveat
    )
    assert caveat in entry.caveats_for(["Candida auris, clinical"]) and caveat in entry.caveats_for()
    # #727: it is about C. auris, so a legionellosis answer no longer carries it; the general caveats still come.
    out = tools.get_series(reg, eng, condition="Legionellosis", locations=["Michigan"], fmt="json")
    scoped = {c for cs in entry.condition_caveats.values() for c in cs}
    assert isinstance(out, dict) and not any(c in n for n in out["notes"] for c in scoped)
    assert any("Year-to-date counts are cumulative" in n for n in out["notes"])
    listed = tools.list_caveats(reg, source_id="cdc_nndss_weekly", fmt="json")
    assert isinstance(listed, dict) and any(
        caveat in str(r) for r in listed["rows"]
    )  # list_caveats lists every one
    from health_data_registry import analysis

    for text in [caveat, *analysis._restatement_notes(["year_end_ytd", "subsequent_year_restatement"])]:
        assert "likely late reports" not in text and "takes in reports that arrived later" not in text


def test_condition_caveats_reach_their_own_answers_and_only_those(tmp_path: Path) -> None:
    """#727 and its reviews: a C. auris clinical answer carries its three caveats, a screening one the two filed under
    it (the restatement caveat is about the clinical figures), and the kit's dataset card lists every one."""
    import shutil

    from health_data_registry import distribution, tools
    from health_data_registry.registry import RegistryError
    from tests.smoke.fixtures import build_journey

    j = build_journey(tmp_path)
    entry = j.registry.get("cdc_nndss_weekly").entry
    clinical, screening = (
        entry.condition_caveats[k] for k in ("Candida auris, clinical", "Candida auris, screening")
    )
    assert set(screening) < set(clinical) and screening[0] == clinical[0]  # one text, by YAML alias
    for label, own in (
        ("C. auris (clinical cases)", clinical),
        ("C. auris (screening, colonisation)", screening),
    ):
        out = tools.get_series(j.registry, j.engine, condition=label, locations=["Michigan"], fmt="json")
        assert isinstance(out, dict) and out["rows"], out
        notes = " ".join(out["notes"])
        assert all(c in notes for c in own), label
        assert all(c not in notes for c in set(clinical) - set(own)), label
    raw = yaml.safe_load((ROOT / "catalog" / "cdc_nndss_weekly.yaml").read_text(encoding="utf-8"))
    card = distribution.dataset_card(raw)
    assert all(c in card for c in clinical)
    # A key no series answers would pass and reach no answer: the registry refuses it on load.
    root = tmp_path / "repo"
    for d in ("catalog", "contracts", "semantic", "control_plane", "transform"):
        shutil.copytree(ROOT / d, root / d, dirs_exist_ok=True)
    (root / "catalog" / "cdc_nndss_weekly.yaml").write_text(
        yaml.safe_dump({**raw, "condition_caveats": {"Candida aurus": ["x"]}}), encoding="utf-8"
    )
    with pytest.raises(RegistryError, match="which no series answers"):
        load_registry(root)


def test_caveats_for_gives_each_caveat_once() -> None:
    entry = load_registry(ROOT).get("cdc_nndss_weekly").entry
    assert entry.caveats_for([]) == entry.caveats  # an answer about no condition carries the general ones
    assert len(entry.caveats_for()) == len(set(entry.caveats_for()))  # a caveat under two keys is said once


def test_analysis_answers_carry_the_caveats_of_their_condition(tmp_path: Path, monkeypatch: Any) -> None:
    """#763: a C. auris rate, comparison, trend, age adjustment or signal check carries the caveats about C. auris
    beside its figures, as get_series does, and an answer about another condition doesn't."""
    from health_data_registry import analysis, published
    from tests.smoke.fixtures import build_journey

    j = build_journey(tmp_path)
    ds = j.registry.get("cdc_nndss_weekly")
    clinical, screening = (
        ds.entry.condition_caveats[k] for k in ("Candida auris, clinical", "Candida auris, screening")
    )
    out = analysis.get_rate(
        j.registry,
        j.engine,
        condition="C. auris (clinical cases)",
        locations=["Michigan"],
        year=2024,
        fmt="json",
    )
    assert isinstance(out, dict) and out["rows"], out
    assert all(f"cdc_nndss_weekly: {c}" in out["notes"] for c in clinical)
    # The notes every count-based tool shares (compare_rates, get_trend, age_adjust, check_signal) and those of
    # the publisher's own rates (published.py): each condition's own caveats, and none for no condition.
    only = set(clinical) - set(screening)
    for notes in (analysis._source_notes, published._source_notes):
        said = " ".join(notes(j.engine, [ds], {ds.id: ["Candida auris, screening"]}))
        assert all(c in said for c in screening) and not any(c in said for c in only), notes
        assert not any(c in " ".join(notes(j.engine, [ds])) for c in clinical), notes
        # Kept per source: another source's condition never brings this one's caveats.
        assert not any(
            c in " ".join(notes(j.engine, [ds], {"other": ["Candida auris, clinical"]})) for c in clinical
        )
    # published._Run keeps the condition of each series that answered, and only of those.
    s = next(x for x in ds.semantic.series if x.condition == "Candida auris, clinical")
    monkeypatch.setattr(published, "read", lambda *a, **k: ([object()], []))
    run = published._Run()
    run.read(j.engine, ds, s, ["Michigan"], 2024, 2024)
    monkeypatch.setattr(published, "read", lambda *a, **k: ([], []))
    run.read(
        j.engine,
        ds,
        next(x for x in ds.semantic.series if x.condition != s.condition),
        ["Michigan"],
        2024,
        2024,
    )
    assert run.conditions == {"cdc_nndss_weekly": {"Candida auris, clinical"}}


def test_condition_caveats_of_gives_only_the_conditions_own() -> None:
    entry = load_registry(ROOT).get("cdc_nndss_weekly").entry
    clinical = entry.condition_caveats["Candida auris, clinical"]
    assert entry.condition_caveats_of(["Candida auris, clinical"]) == clinical
    assert entry.condition_caveats_of([]) == [] and entry.condition_caveats_of(["Legionellosis"]) == []
    assert set(entry.condition_caveats_of()) == {c for cs in entry.condition_caveats.values() for c in cs}
    assert entry.caveats_for() == [*entry.caveats, *entry.condition_caveats_of()]
    # One filed both as general and under a condition: left out only where the answer already says it (#792).
    general = entry.model_copy(update={"caveats": [clinical[0]]})
    assert general.condition_caveats_of(["Candida auris, clinical"]) == clinical
    assert general.condition_caveats_of(["Candida auris, clinical"], said=[clinical[0]]) == clinical[1:]
    assert general.caveats_for(["Candida auris, clinical"]) == clinical


def test_full_lists_name_the_condition_a_caveat_is_about(tmp_path: Path) -> None:
    """#764: list_caveats, describe_dataset, query_sql's notes and the dataset cards put each condition's own caveat
    after "For '<condition>': " (one filed under two conditions names both, once), so it never reads as about the
    whole source; an answer about that condition carries it as written."""
    from health_data_registry import distribution, publish, tools
    from health_data_registry.registry import labelled_caveats
    from tests.smoke.fixtures import build_journey

    j = build_journey(tmp_path)
    ds = j.registry.get("cdc_nndss_weekly")
    entry = ds.entry
    clinical, screening = (
        entry.condition_caveats[k] for k in ("Candida auris, clinical", "Candida auris, screening")
    )
    both = "For 'Candida auris, clinical' and 'Candida auris, screening': "
    (syphilis,) = entry.condition_caveats["Syphilis, Congenital"]
    (gonorrhea,) = entry.condition_caveats["Gonorrhea"]
    want = [
        *entry.caveats,
        f"For 'Syphilis, Primary and secondary' and 'Syphilis, Congenital': {syphilis}",
        f"For 'Gonorrhea': {gonorrhea}",
        *(f"{both if c in screening else "For 'Candida auris, clinical': "}{c}" for c in clinical),
    ]  # in catalog order
    assert entry.labelled_caveats() == want
    listed = tools.list_caveats(j.registry, source_id="cdc_nndss_weekly", fmt="json")
    assert isinstance(listed, dict)
    assert [r[2] for r in listed["rows"] if r[1] == "caveat"] == want
    described = tools.describe_dataset(j.registry, "cdc_nndss_weekly", j.engine, fmt="json")
    assert isinstance(described, dict) and described["caveats"] == want
    raw = yaml.safe_load((ROOT / "catalog" / "cdc_nndss_weekly.yaml").read_text(encoding="utf-8"))
    assert all(f"- {c}" in distribution.dataset_card(raw) for c in want)
    assert all(f"- {c}" in publish._caveats(ds) for c in want)
    # query_sql's notes (query._caveats_not_in_notes, as the metric envelope uses): labelled, never also unlabelled.
    sql = j.engine.query_sql("SELECT COUNT(*) FROM cdc_nndss_weekly")["caveats"]
    assert all(c in sql for c in want) and not any(c in sql for c in clinical)
    # An answer about the condition carries its caveats as written, with no label.
    out = tools.get_series(
        j.registry, j.engine, condition="C. auris (clinical cases)", locations=["Michigan"], fmt="json"
    )
    assert isinstance(out, dict) and not any("For 'Candida auris" in n for n in out["notes"])
    # Three conditions are named as a list; one also said for the whole source is said once, as the general one.
    assert labelled_caveats(["g"], {"a": ["x"], "b": ["x", "g"], "c": ["x"]}) == [
        "g",
        "For 'a', 'b' and 'c': x",
    ]
    assert labelled_caveats([], {"a": ["x", "x"]}) == ["For 'a': x"]  # a repeat names its condition once


def test_list_caveats_for_a_condition_keeps_to_that_condition() -> None:
    """#811: list_caveats(condition=...) gives the general caveats and those of the conditions the question matched,
    never another condition's; a row says the others exist and how to list them (hard rule 2: nothing hidden)."""
    from health_data_registry import tools

    reg = load_registry(ROOT)
    entry = reg.get("cdc_nndss_weekly").entry
    clinical, screening = (
        entry.condition_caveats[k] for k in ("Candida auris, clinical", "Candida auris, screening")
    )

    def rows(condition: str) -> tuple[list[str], list[str]]:
        out = tools.list_caveats(reg, source_id="cdc_nndss_weekly", condition=condition, fmt="json")
        assert isinstance(out, dict)
        caveats = [r[2] for r in out["rows"] if r[1] == "caveat"]
        return caveats, [r[2] for r in out["rows"] if r[1] == "other conditions"]

    caveats, others = rows("Legionellosis")
    assert caveats == entry.caveats  # the general ones only
    assert len(others) == 1 and "'Candida auris, clinical' and 'Candida auris, screening'" in others[0]
    assert "without naming a condition" in others[0] and "list_caveats" not in others[0]  # plain words
    caveats, others = rows("C. auris (clinical cases)")
    assert caveats == [*entry.caveats, *(f"For 'Candida auris, clinical': {c}" for c in clinical)]
    # Every screening caveat is also a clinical one, so only the other diseases' caveats are left unshown.
    assert len(others) == 1 and "'Gonorrhea'" in others[0] and "Candida" not in others[0]
    caveats, others = rows("C. auris (screening, colonisation)")
    assert caveats == [*entry.caveats, *(f"For 'Candida auris, screening': {c}" for c in screening)]
    assert len(others) == 1 and "'Candida auris, clinical'" in others[0]
    # Without a condition, every caveat is listed, labelled (#764), and no row points elsewhere.
    out = tools.list_caveats(reg, source_id="cdc_nndss_weekly", fmt="json")
    assert isinstance(out, dict)
    assert [r[2] for r in out["rows"] if r[1] == "caveat"] == entry.labelled_caveats()
    assert not any(r[1] == "other conditions" for r in out["rows"])


def test_list_caveats_matches_a_condition_answered_only_by_age_group_series(tmp_path: Path) -> None:
    """#844 review: a condition whose only series is by age group (or weekly) still finds its source, so its
    caveats are never dropped (hard rule 2)."""
    from health_data_registry import tools
    from tests import analysis_helpers as toy

    reg, _ = toy.build(tmp_path)  # toy_age: salmonellosis has an age-group series and no yearly one
    out = tools.list_caveats(reg, condition="salmonellosis", fmt="json")
    assert isinstance(out, dict)
    assert "toy_age" in {r[0] for r in out["rows"] if r[1] == "caveat"}
