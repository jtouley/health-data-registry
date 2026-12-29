"""Condition vocabulary, generic series, structured declines, provenance on discovery (task 84).

Synthetic data only. The toy registry is extended with a `conditions:` vocabulary and a generic series; the real
registry is loaded with hand-written NNDSS-shaped rows to check that any catalogued label reads through the same
aggregation rules as a named series (a running total read at one week, never weeks added up).
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from health_data_registry import cli, data_findings, geo, tools
from health_data_registry.query import DEFAULT_NEXT_STEP, Engine, QueryRefused, compile_metric, next_step_for
from health_data_registry.registry import Dataset, Registry, RegistryError, Series, load_registry, norm_label
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import CATALOG, CONTRACT, RECORDS, SEMANTIC, raw_fetch, write_registry

ROOT = Path(__file__).resolve().parents[1]

# Made-up labels, shaped like a publisher's: a comma-qualified pair that share a word, and one plain label.
LABELS = ["Legionellosis", "Syphilis", "Tularemia", "Q fever, Acute", "Q fever, Chronic", "Brucellosis"]
VOCAB = """\
conditions:
  dimension: condition
  source: "toy codebook (synthetic)"
  labels: [{labels}]
""".format(labels=", ".join(f'"{x}"' for x in LABELS))
# Another name for a label, declared in the semantic model with the (synthetic) codebook page and its words.
SYNONYMS = """\
condition_synonyms:
  - {synonym: "rabbit fever", labels: [Tularemia], kind: other_name, source: "https://codebook.test/p2",
     quote: "toy codebook p.2 (synthetic)", note: "Another name for tularemia (synthetic)."}
"""
GENERIC = """\
generic_series:
  - metric: case_count
    measure: cases
    location_dimension: state
    time_dimension: year
"""
EXTRA = [
    {"states": "MICHIGAN", "year": "2023", "label": "Tularemia", "m1": "7", "m2": ""},
    {"states": "OHIO", "year": "2023", "label": "Tularemia", "m1": "5", "m2": ""},
    {"states": "US RESIDENTS", "year": "2023", "label": "Tularemia", "m1": "40", "m2": ""},
    {"states": "OHIO", "year": "2022", "label": "Q fever, Acute", "m1": "2", "m2": ""},
    {"states": "OHIO", "year": "2022", "label": "Q fever, Chronic", "m1": "1", "m2": ""},
    {"states": "MICHIGAN", "year": "2024", "label": "Brucellosis", "m1": "N", "m2": ""},
]


def vocab_catalog(vocab: str = VOCAB) -> str:
    return CATALOG.replace("contract: contracts/", textwrap.dedent(vocab) + "contract: contracts/")


def build(
    tmp: Path, records: list[dict[str, Any]], *, vocab: str = VOCAB, contract: str = CONTRACT
) -> tuple[Registry, Engine]:
    reg = load_registry(
        write_registry(
            tmp / "reg",
            catalog=vocab_catalog(vocab),
            contract=contract,
            semantic=SEMANTIC + GENERIC + SYNONYMS,
        )
    )
    lake = tmp / "lake"
    lake.mkdir(exist_ok=True)
    f = tmp / "p.ndjson"
    write_ndjson(f, records)
    build_snapshot(
        lake, reg.get("toy_cases"), [raw_fetch("https://data.cdc.gov/resource/t.json", records)], [f]
    )
    return reg, Engine(registry=reg, lake=lake)


@pytest.fixture
def vocab(tmp_path: Path) -> tuple[Registry, Engine]:
    return build(tmp_path, RECORDS + EXTRA)


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict)
    return out


# ------------------------------------------------------------------------------------------ registry


def test_catalog_vocabulary_loads_and_binds(vocab: tuple[Registry, Engine]) -> None:
    reg, _ = vocab
    ds = reg.get("toy_cases")
    assert ds.condition_labels == LABELS
    assert reg.conditions.exact(ds.id, "Tularemia")[0] == ["Tularemia"]
    assert reg.conditions.exact(ds.id, "q  FEVER acute")[0] == ["Q fever, Acute"]
    assert reg.conditions.exact(ds.id, "Rabbit fever")[0] == [
        "Tularemia"
    ]  # a synonym from the (synthetic) codebook
    assert reg.conditions.exact(ds.id, "rabbit")[0] == []
    [s] = ds.condition_series("Tularemia")
    assert (s.condition, s.label, s.metric, s.filters) == ("Tularemia", "Tularemia", "case_count",
                                                            {"condition": "Tularemia"})  # fmt: skip
    with pytest.raises(KeyError):
        ds.condition_series("Anthrax")
    assert norm_label("Jamestown Canyon  virus disease") == "jamestown canyon virus disease"


@pytest.mark.parametrize(
    ("vocab", "semantic", "expect"),
    [
        ('conditions: {dimension: condition, source: s, labels: [A, A]}\n', SEMANTIC, "twice"),
        ('conditions: {dimension: condition, source: s, labels: [A, " "]}\n', SEMANTIC, "empty label"),
        ("conditions: {dimension: condition, labels: [A]}\n", SEMANTIC, "where the labels come from"),
        ("conditions: {dimension: condition, source: s}\n", SEMANTIC, "no labels"),
        ("conditions: {dimension: year, source: s, labels: [A]}\n", SEMANTIC, "not a categorical dimension"),
        ("conditions: {dimension: nope, source: s, labels: [A]}\n", SEMANTIC, "not a categorical dimension"),
        ("conditions: {source: s, labels: [A]}\n", SEMANTIC + GENERIC, "needs conditions.dimension"),
        ("conditions: {dimension: condition, source: s, labels: [A]}\n",
         SEMANTIC + GENERIC.replace("    time_dimension: year", "    time_dimension: year\n    filters: {condition: A}"),
         "may not fix condition"),
        ("conditions: {dimension: condition, source: s, labels: [A]}\n",
         SEMANTIC + GENERIC.replace("metric: case_count", "metric: nope"), "unknown metric"),
        ("conditions: {dimension: condition, source: s, labels: [A]}\n",
         SEMANTIC + GENERIC.replace("measure: cases", "measure: rate"), "reads a count"),
    ],
)  # fmt: skip
def test_vocabulary_is_strict(tmp_path: Path, vocab: str, semantic: str, expect: str) -> None:
    with pytest.raises((RegistryError, ValueError), match=expect):
        load_registry(write_registry(tmp_path / "r", catalog=vocab_catalog(vocab), semantic=semantic))


def _bare_label_series(ds: Dataset) -> list[Series]:
    """The series a bare disease label reaches: not ones that answer only to their own words or phrases."""
    return [s for s in ds.semantic.series if not (s.asked_with or s.named_by)]


def test_real_catalogs_list_every_named_series_condition() -> None:
    reg = load_registry(ROOT)
    for ds in reg:
        if ds.entry.conditions.dimension is None:
            continue
        assert ds.entry.conditions.source.strip()
        # A series that answers only when asked with its words (asked_with: vaccination coverage, a percent of
        # deaths) is reached by its own condition and label, never by the bare disease label, so it names itself;
        # one named only by its own phrases (named_by: born in or outside the U.S.) likewise.
        plain = _bare_label_series(ds)
        missing = {s.condition for s in plain} - set(ds.condition_labels)
        assert not missing, (ds.id, missing)
        assert ds.semantic.generic_series or not plain, ds.id
        for s in ds.semantic.series:
            if s.asked_with:
                words = set(norm_label(s.condition).split())
                assert any(set(norm_label(w).split()) <= words for w in s.asked_with), (ds.id, s.condition)


def _with_series(reg: Registry) -> list[Dataset]:
    """Every dataset but one read with query_sql only (tools.table_only_sources names it): no metric to compile."""
    return [ds for ds in reg if ds.semantic.series or ds.semantic.generic_series]


def test_every_real_catalogued_label_compiles_with_its_aggregation_rule() -> None:
    """Regression: any catalogued label reads through get_series' series lookup and compiles; a running total is
    read at the last week of each year (never weeks added), a rate or percent is never summed."""
    reg = load_registry(ROOT)
    checked = 0
    for ds in _with_series(reg):
        gated = [s for s in ds.semantic.series if s.asked_with]
        for label in ds.condition_labels:
            found = tools.series_for(reg, label, source_id=ds.id)
            if not found and gated and not ds.semantic.generic_series:
                # Only gated series: the bare label gets nothing (by design); each series' own condition does.
                found = [x for s in gated for x in tools.series_for(reg, s.condition, source_id=ds.id)]
            assert found, (ds.id, label)
            for _, s in found:
                metric = ds.semantic.metric(s.metric)
                filters = dict(s.filters)
                group = [s.time_dimension] + ([s.location_dimension] if s.location_dimension else [])
                cm = compile_metric(ds, s.metric, filters=filters, group_by=group)
                kind = ds.semantic.measure(metric.measure).kind
                if metric.aggregation == "cumulative_latest":
                    # A running count reads the running total; a cumulative rate, the publisher's own rate.
                    words = "weekly rates" if kind == "running_rate" else "weekly counts"
                    assert f"rather than adding up {words}" in cm.method and "sum(" not in cm.sql
                elif kind in ("rate", "percent", "estimate"):
                    assert "not summed" in cm.method and "sum(" not in cm.sql
                checked += 1
    assert checked > 150


# ------------------------------------------------------------------------------------------ get_series


def _oracle(records: list[dict[str, Any]], label: str) -> dict[tuple[str, int], int | None]:
    acc: dict[tuple[str, int], int | None] = {}
    for r in records:
        if r["label"] != label or r["states"] == "US RESIDENTS":
            continue
        place = geo.place(r["states"])
        key = (place.name if place else r["states"], int(r["year"]))
        v = int(r["m1"]) if r["m1"].isdigit() else None
        acc[key] = None if v is None or acc.get(key, 0) is None else acc.get(key, 0) + v  # type: ignore[operator]
    return acc


@settings(max_examples=12, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(label=st.sampled_from([x for x in LABELS if x not in ("Legionellosis", "Syphilis")]))
def test_any_catalogued_label_works_through_get_series(tmp_path: Path, label: str) -> None:
    reg, eng = build(tmp_path, RECORDS + EXTRA)
    out = _json(tools.get_series(reg, eng, condition=label, fmt="json"))
    want = _oracle(RECORDS + EXTRA, label)
    if not want:  # pragma: no cover - every synthetic label has rows
        return
    at = {c: i for i, c in enumerate(out["columns"])}
    got = {(r[at["location"]], r[at["year"]]): r[at["value"]] for r in out["rows"]}
    assert got == want
    assert {r[at["condition"]] for r in out["rows"]} == {label}
    assert {r[at["source_id"]] for r in out["rows"]} == {"toy_cases"}


def test_generic_series_keeps_the_rules(vocab: tuple[Registry, Engine]) -> None:
    reg, eng = vocab
    tul = _json(tools.get_series(reg, eng, condition="rabbit fever", fmt="json"))
    # Total rows (US RESIDENTS) are excluded from the sum; places come back under their GBD names.
    assert sorted(r[:3] for r in tul["rows"]) == [["Michigan", 2023, 7], ["Ohio", 2023, 5]]
    assert any("Provenance for toy_cases:" in n for n in tul["notes"])
    bru = _json(tools.get_series(reg, eng, condition="Brucellosis", fmt="json"))
    assert bru["rows"][0][2] is None and "has no number" in bru["rows"][0][6]  # never a zero
    # Subtypes of one condition (the publisher's "Q fever, Acute") are all shown, each labelled
    # (ADR 0018: show everything, qualify).
    q = _json(tools.get_series(reg, eng, condition="q fever", fmt="json"))
    assert {r[9] for r in q["rows"]} == {"Q fever, Acute", "Q fever, Chronic"}
    assert q["notes"][0].startswith("Rows cover 2 different condition labels")
    acute = _json(tools.get_series(reg, eng, condition="Q fever, Acute", fmt="json"))
    assert [(r[0], r[2], r[9]) for r in acute["rows"]] == [("Ohio", 2, "Q fever, Acute")]
    # A named series still wins over the generic one (it carries its case definition).
    leg = _json(tools.get_series(reg, eng, condition="Legionellosis", measure="cases", fmt="json"))
    assert leg["rows"][0][11] == "CSTE 2005 (09-ID-04)"
    assert tools.series_for(reg, "q", source_id="toy_cases") == []  # under 3 characters: exact labels only


def test_filter_matched_nothing_lists_what_exists(
    vocab: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    reg, eng = vocab
    county = _json(
        tools.get_series(reg, eng, condition="Tularemia", locations=["Lake County, Ohio"], fmt="json")
    )
    assert {row[0] for row in county["rows"]} == {"Ohio"} and "not the smaller place" in county["notes"][0]
    later = _json(tools.get_series(reg, eng, condition="Tularemia", year_start=2030, fmt="json"))
    assert later["rows"] and "years held, not the years asked" in later["notes"][0]
    # The decline left when nothing near is held either.
    monkeypatch.setattr(tools, "_nearest_series", lambda *a: None)
    out = _json(tools.get_series(reg, eng, condition="Tularemia", locations=["Travis County, Texas",
                                                                            "Lake County, Ohio"], fmt="json"))  # fmt: skip
    assert out == {
        "message": "'Tularemia' is served here, but no row matches 'Travis County, Texas', 'Lake County, Ohio'.",
        "refused": "filter_matched_nothing",
        "next_step": "Ask again with one of the values listed below.",
        "nearest_served": ["Ohio: the state's own rows of Toy notifiable condition cases by state and year, not "
                           "Lake County, Ohio"],
        # Only the places this series has rows for (the US RESIDENTS total row is not one of its places).
        "available": {"toy_cases places": "Michigan, Ohio", "toy_cases years": "2022-2024"},
    }  # fmt: skip
    late = _json(
        tools.get_series(reg, eng, condition="Tularemia", year_start=2030, year_end=2031, fmt="json")
    )
    assert late["served_elsewhere"] == [
        "Centers for Disease Control and Prevention: https://data.cdc.gov/d/toy0-toy0 (this copy covers 2022-2024 "
        "only)"
    ]
    text = tools.get_series(reg, eng, condition="Tularemia", year_start=2030)
    assert isinstance(text, str) and {
        "What to do next: Ask again with one of the values listed below.",
        "Where else to find it: Centers for Disease Control and Prevention: "
        "https://data.cdc.gov/d/toy0-toy0 (this copy covers 2022-2024 only)",
    } <= set(text.splitlines())
    # A served year with no row for this label: still a decline, with no publisher link.
    assert "served_elsewhere" not in _json(tools.get_series(reg, eng, condition="Tularemia", year_start=2024,
                                                            fmt="json"))  # fmt: skip


def test_real_nndss_generic_label_reads_running_total_at_one_week(tmp_path: Path) -> None:
    from tests.real_contracts_helpers import nndss

    rows = [
        nndss("KANSAS", "2", m3="9", week=51, label="Tularemia"),
        nndss("KANSAS", "1", m3="10", week=52, label="Tularemia"),
        nndss("US RESIDENTS", "1", summary=True, m3="10", week=52, label="Tularemia"),
        # A full load has flag codes; with none, the codebook rule would have nothing to judge and block LATEST.
        nndss("DISTRICT OF COLUMBIA", None, flag="-", week=52),
    ]
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "n.ndjson"
    write_ndjson(f, rows)
    build_snapshot(
        lake, reg.get("cdc_nndss_weekly"), [raw_fetch("https://data.cdc.gov/resource/x.json", rows)], [f]
    )
    eng = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    out = _json(tools.get_series(reg, eng, condition="Tularemia", locations=["Kansas", "United States"],
                                 source_id="cdc_nndss_weekly", fmt="json"))  # fmt: skip
    vals = sorted((r[0], r[2], r[5]) for r in out["rows"])
    # 10 at the year's last week: never 9 + 10, and never the weekly counts added (2 + 1).
    assert vals == [("Kansas", 10, "year_end_ytd"), ("United States", 10, "year_end_ytd")]


# ------------------------------------------------------------------------------------------ declines


def test_unknown_condition_declines_with_suggestions(vocab: tuple[Registry, Engine]) -> None:
    reg, eng = vocab
    out = _json(tools.get_series(reg, eng, condition="brucelosis", fmt="json"))
    assert out["refused"] == "unknown_condition" and out["did_you_mean"] == ["Brucellosis"]
    assert out["next_step"] == next_step_for("unknown_condition")
    near = _json(tools.get_series(reg, eng, condition="brucellosis abortus", fmt="json"))
    assert near["nearest_served"] == ["Brucellosis"] and "did_you_mean" not in near
    # A shared general word ("chronic", "virus", "infection") is never enough to offer a label as nearest.
    for words in ("chronic hepatitis", "Nipah virus infection"):
        assert "nearest_served" not in _json(tools.get_series(reg, eng, condition=words, fmt="json"))
    gbd = _json(tools.get_series(reg, eng, condition="Lower respiratory infections", fmt="json"))
    assert gbd["outside_registry"] == [
        "For modelled burden of Lower respiratory infections (GBD cause 'Lower respiratory infections'), ask the "
        "IHME GBD connector: get_cause_burden(cause_name='Lower respiratory infections', year=2023, "
        "measure='incidence', fmt='csv', language='en')"
    ]
    text = tools.get_aligned_with_gbd(reg, eng, condition="brucelosis")
    # CSV declines carry each part on its own line, after its plain heading, and never a field name or code.
    assert (
        isinstance(text, str)
        and ("Close spellings (check one means what you meant): Brucellosis") in text.splitlines()
    )
    assert "did_you_mean" not in text and "refused:" not in text
    miss = _json(tools.search_datasets(reg, topic="cancer", fmt="json"))
    assert miss["refused"] == "no_dataset_matched" and "outside_registry" not in miss


def test_message_and_refusal_shapes() -> None:
    assert tools.message("x", "json", refused="no_such_code") == {
        "message": "x", "refused": "no_such_code", "next_step": DEFAULT_NEXT_STEP,
    }  # fmt: skip
    assert tools.message("x", refused="r", next_step="Do y.", did_you_mean=[], available={"a": "1"}) == (
        "x\nWhat to do next: Do y.\nValues that exist: a: 1"
    )
    assert tools.message("x", refused="r", outside_registry=["g"], served_elsewhere=("p",)) == (
        f"x\nWhat to do next: {DEFAULT_NEXT_STEP}\nWhere else to find it: p"
        "\nOutside this registry (ask another connector): g"
    )
    e = QueryRefused("too_many_rows", "Too many.")
    assert e.next_step == "Ask again for fewer places or a shorter span of years."
    assert QueryRefused("too_many_rows", "x", next_step="Other.").next_step == "Other."
    assert tools.refusal(e, "json") == {"message": "Too many.", "refused": "too_many_rows",
                                        "next_step": e.next_step}  # fmt: skip
    assert tools.refusal(ValueError("x"), "json")["next_step"].startswith("Try again;")  # type: ignore[index]


def test_unknown_dataset_refusal_names_next_step(registry: Registry) -> None:
    out = _json(tools.describe_dataset(registry, "nope", fmt="json"))
    assert out["refused"] == "unknown_dataset"
    assert out["next_step"] == "Use search_datasets to find the source_id you want, then ask again with it."


@pytest.mark.parametrize(
    ("text", "state"),
    [
        ("Travis County, Texas", "Texas"),
        ("Lake County, OH", "Ohio"),
        ("Somewhere County New Mexico", "New Mexico"),
        ("A City, District of Columbia", "District of Columbia"),
        ("Ohio", None),
        ("Kansas City", None),
        ("New York City", None),
        ("United States", None),
        ("Springfield", None),
    ],
)
def test_containing_state(text: str, state: str | None) -> None:
    p = geo.containing_state(text)
    assert (p.name if p else None) == state


@given(st.sampled_from([p for p in geo.PLACES if p.level == "state"]), st.sampled_from([", ", " "]))
def test_containing_state_any_state(p: geo.Place, sep: str) -> None:
    assert geo.containing_state(f"Some County{sep}{p.name}") == p
    assert geo.containing_state(f"Some County, {p.postal}") == p


# ------------------------------------------------------------------------------------------ describe and discovery


def test_describe_returns_dimension_values_rules_and_provenance(vocab: tuple[Registry, Engine]) -> None:
    reg, eng = vocab
    d = _json(tools.describe_dataset(reg, "toy_cases", eng, fmt="json"))
    dv = d["dimension_values"]
    assert dv["condition"] == {"column": "condition", "values": LABELS,
                               "from": "the catalog's condition labels (the publisher's own)",
                               "never_added_up_because": "each is a different condition"}  # fmt: skip
    assert dv["state"] == {"column": "reporting_area", "values": ["MICHIGAN", "OHIO", "US RESIDENTS"],
                           "from": "the loaded copy of the data"}  # fmt: skip
    assert (dv["year"]["first"], dv["year"]["last"], dv["year"]["count"]) == (
        2022,
        2024,
        3,
    )  # never a cut list
    assert d["presentation_rules"] == tools.PRESENTATION_RULES
    assert d["condition_labels_from"] == "toy codebook (synthetic)"
    assert d["condition_synonyms"][0]["synonym"] == "rabbit fever"
    assert d["retrieved_at"] == "2026-11-24T12:00:00" and "contract_status" not in d
    assert d["source_url"] == "https://data.cdc.gov/d/toy0-toy0" and d["audit_snapshot_id"].startswith("2026")
    assert d["audit_contract_version"] == "0.1.0"  # the snapshot id is never called the version
    assert len(d["audit_raw_sha256"]) == 64 and d["citation"].startswith(
        "Centers for Disease Control and Prevention."
    )
    text = str(tools.describe_dataset(reg, "toy_cases", eng))
    assert "Legionellosis; Syphilis; Tularemia; Q fever, Acute; Q fever, Chronic; Brucellosis" in text
    assert (
        "- state (column reporting_area in query_sql) (the loaded copy of the data): MICHIGAN, OHIO, US RESIDENTS"
        in text
    )
    assert (
        "Provenance for toy_cases: (audit record, never quote it in a reply) source_url "
        "https://data.cdc.gov/d/toy0-toy0; retrieved_at 2026-11-24T12:00:00"
    ) in text
    assert all(f"- {r}" in text for r in tools.PRESENTATION_RULES)
    # With no copy loaded, the values fall back to the contract and say so.
    bare = _json(tools.describe_dataset(reg, "toy_cases", None, fmt="json"))
    assert bare["dimension_values"]["state"]["from"] == tools.NO_VALUES
    assert bare["retrieved_at"] == "not fetched yet" and bare["audit_raw_sha256"] == "not fetched yet"


def test_dimension_values_from_contract_and_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = load_registry(ROOT)
    resp = tools.dimension_values(reg.get("cdc_respnet"), None)
    assert resp["virus_network"]["values"] == ["COVID-NET", "FluSurv-NET", "RSV-NET", "Combined"]
    assert resp["sex"]["from"] in ("the values this server's record of the source lists", "examples from this server's record of the source, not the full list",
                                   tools.NO_VALUES)  # fmt: skip
    hai = tools.dimension_values(reg.get("cdc_nhsn_ar_hai"), None)
    assert "Methicillin-resistant Staphylococcus aureus" in hai["phenotype"]["values"]
    # Every value, never the first few (the maintainer's decision of 12 Dec 2026).
    nndss = tools.dimension_values(reg.get("cdc_nndss_weekly"), None)["condition"]
    assert len(nndss["values"]) == len(reg.get("cdc_nndss_weekly").condition_labels)
    assert "first" not in nndss["from"]


def test_contract_values_enum_then_examples_then_nothing() -> None:
    reg = load_registry(ROOT)
    resp = reg.get("cdc_respnet")
    assert tools._contract_values(resp, "data_type") == (
        ["Weekly Rate", "Cumulative Rate", "Admitted to Intensive Care Unit", "Invasive Mechanical Ventilation",
         "In-Hospital Death", "≥1 Underlying Condition"],
        "the values this server's record of the source lists",
    )  # fmt: skip
    assert tools._contract_values(resp, "state") == (
        ["Michigan", "Overall", "FluSurv-NET"],
        "examples from this server's record of the source, not the full list",
    )
    assert tools._contract_values(reg.get("cdc_nndss_weekly"), "states")[0] == [
        "MICHIGAN", "Michigan", "US RESIDENTS", "U.S. Residents", "TOTAL",
    ]  # fmt: skip
    assert tools._contract_values(resp, "nope") == ([], tools.NO_VALUES)
    nndss = tools.dimension_values(reg.get("cdc_nndss_weekly"), None)
    assert nndss["reporting_area"] == {
        "column": "states",
        "values": ["MICHIGAN", "Michigan", "US RESIDENTS", "U.S. Residents", "TOTAL"],
        "from": "examples from this server's record of the source, not the full list",
    }


def test_discovery_carries_provenance(vocab: tuple[Registry, Engine]) -> None:
    reg, eng = vocab
    s = _json(tools.search_datasets(reg, topic="tularemia", engine=eng, fmt="json"))
    row = dict(zip(s["columns"], s["rows"][0], strict=True))
    assert row["retrieved_at"] == "2026-11-24T12:00:00" and "contract_status" not in row
    sug = _json(tools.suggest_datasets(reg, "Q fever in Ohio 2022", engine=eng, fmt="json"))
    srow = dict(zip(sug["columns"], sug["rows"][0], strict=True))
    assert srow["can_answer"] == "unknown" and srow["what_it_supports"].startswith(
        "Q fever, Acute; Q fever, Chronic"
    )
    assert srow["source_url"] == "https://data.cdc.gov/d/toy0-toy0" and sug["presentation_rules"]
    csv = tools.suggest_datasets(reg, "Q fever in Ohio 2022", engine=eng)
    assert (
        isinstance(csv, str)
        and f"# How to present these figures:\n#   {tools.PRESENTATION_RULES[0]}\n" in csv
    )
    many = tools.provenance_fields(reg.get("toy_cases"), None)
    assert many["audit_contract_version"] == "0.1.0" and many["audit_snapshot_id"] == "not fetched yet"


def test_provenance_lists_two_hashes_then_says_more(vocab: tuple[Registry, Engine]) -> None:
    from dataclasses import replace

    reg, eng = vocab
    eng.connect()
    m = eng.manifests["toy_cases"]
    eng.manifests["toy_cases"] = replace(m, raw_sha256=["a" * 64, "b" * 64, "c" * 64])
    f = tools.provenance_fields(reg.get("toy_cases"), eng)
    assert f["audit_raw_sha256"] == f"{'a' * 64} {'b' * 64} (+1 more; get_provenance lists all)"
    # A stored copy with no hash is never called a live read (hard rule 8); only a live read has none by design.
    eng.manifests["toy_cases"] = replace(m, raw_sha256=[])
    assert tools.provenance_fields(reg.get("toy_cases"), eng)["audit_raw_sha256"].startswith(
        "missing: this stored copy"
    )
    note = tools.provenance_note(reg.get("toy_cases"), eng.manifests["toy_cases"])
    assert "raw file sha256 missing: this stored copy" in note and "read live" not in note
    eng.manifests["toy_cases"] = replace(m, raw_sha256=[], origin="publisher")
    assert tools.provenance_fields(reg.get("toy_cases"), eng)["audit_raw_sha256"] == "read live, not stored"
    assert "read live, not stored (no stored raw file)" in tools.provenance_note(
        reg.get("toy_cases"), eng.manifests["toy_cases"]
    )


# ------------------------------------------------------------------------------------------ validate


def test_validate_fails_on_an_uncatalogued_snapshot_label(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reg, eng = build(tmp_path, RECORDS + [{"states": "OHIO", "year": "2023", "label": "Anthrax", "m1": "1",
                                            "m2": ""}])  # fmt: skip
    assert tools.unlisted_condition_labels(reg, eng) == {"toy_cases": ["Anthrax"]}
    assert cli.validate(reg, eng.lake) == 1
    err = capsys.readouterr().err
    assert "FAIL toy_cases: the snapshot has condition labels the catalog doesn't list: 'Anthrax'" in err


def test_validate_passes_and_skips(vocab: tuple[Registry, Engine], tmp_path: Path,
                                   capsys: pytest.CaptureFixture[str]) -> None:  # fmt: skip
    reg, eng = vocab
    assert cli.validate(reg, eng.lake) == 0
    assert "ok   toy_cases: every condition label in the snapshot is catalogued" in capsys.readouterr().out
    assert cli.validate(reg, tmp_path / "empty") == 0
    assert "skip toy_cases: no local snapshot" in capsys.readouterr().out
    assert tools.unlisted_condition_labels(load_registry(write_registry(tmp_path / "plain")), eng) == {}


def test_validate_reports_an_unreadable_snapshot_and_goes_on(
    vocab: tuple[Registry, Engine], capsys: pytest.CaptureFixture[str]
) -> None:
    reg, eng = vocab
    for db in eng.lake.rglob("data.duckdb"):
        db.write_bytes(b"not a duckdb file")  # a truncated or half-written snapshot
    fresh = Engine(registry=reg, lake=eng.lake, hub=None, fetch_at_run_time=False)
    [(ds_id, why)] = tools.unlisted_condition_labels(reg, fresh).items()
    assert ds_id == "toy_cases" and isinstance(why, str) and "could not be read" in why
    assert cli.validate(reg, eng.lake) == 1
    assert "FAIL toy_cases: its local snapshot could not be read" in capsys.readouterr().err


# ------------------------------------------------------------------------------------------ review fixes


SPELLED = [
    "Hepatitis B, acute",
    "Hepatitis, B, acute",
    "Q fever, Acute",
    "Q fever, Chronic",
    "Q fever, Total",
]
SPELLED_ROWS = [
    {"states": "OHIO", "year": "2022", "label": "Hepatitis B, acute", "m1": "4", "m2": ""},
    {"states": "OHIO", "year": "2023", "label": "Hepatitis, B, acute", "m1": "6", "m2": ""},
    {"states": "OHIO", "year": "2022", "label": "Q fever, Acute", "m1": "2", "m2": ""},
    {"states": "OHIO", "year": "2022", "label": "Q fever, Chronic", "m1": "1", "m2": ""},
    {"states": "OHIO", "year": "2022", "label": "Q fever, Total", "m1": "3", "m2": ""},
]


@pytest.fixture
def spelled(tmp_path: Path) -> tuple[Registry, Engine]:
    vocab = VOCAB.replace(
        "labels: [{}]".format(", ".join(f'"{x}"' for x in LABELS)),
        "labels: [{}]".format(
            ", ".join(f'"{x}"' for x in ["Legionellosis", "Syphilis", "Tularemia", *SPELLED])
        ),
    )
    return build(tmp_path, RECORDS + SPELLED_ROWS, vocab=vocab)


@pytest.mark.parametrize("asked", ["Hepatitis B, acute", "Hepatitis, B, acute", "hepatitis b acute"])
def test_every_spelling_of_a_label_comes_back_apart(spelled: tuple[Registry, Engine], asked: str) -> None:
    """The publisher's two spellings of one condition: both come back, each under its own label, never added and
    never one dropped, with a note naming both."""
    reg, eng = spelled
    assert reg.conditions.exact("toy_cases", asked)[0] == ["Hepatitis B, acute", "Hepatitis, B, acute"]
    out = _json(tools.get_series(reg, eng, condition=asked, fmt="json"))
    assert sorted((r[1], r[2], r[9]) for r in out["rows"]) == [
        (2022, 4, "Hepatitis B, acute"), (2023, 6, "Hepatitis, B, acute"),
    ]  # fmt: skip
    assert out["notes"][0].startswith("The publisher spells this condition 2 ways ('Hepatitis B, acute'; ")
    assert not any(n.startswith("Rows cover") for n in out["notes"])  # one condition, not different things


def test_a_total_label_is_never_added_to_its_parts(spelled: tuple[Registry, Engine]) -> None:
    reg, eng = spelled
    out = _json(tools.get_series(reg, eng, condition="Q fever", fmt="json"))
    # The parts and the total are different labels: each shown as published, labelled, never added (ADR 0018).
    labels = {r[9] for r in out["rows"]}
    assert labels == {"Q fever, Acute", "Q fever, Chronic", "Q fever, Total"}
    assert out["notes"][0].startswith("Rows cover 3 different condition labels")
    got = {
        label: _json(tools.get_series(reg, eng, condition=label, fmt="json"))["rows"][0][2]
        for label in labels
    }
    assert got == {"Q fever, Acute": 2, "Q fever, Chronic": 1, "Q fever, Total": 3}  # each as published
    assert 6 not in got.values()  # never parts plus total


def test_spelling_notes_only_for_real_variants() -> None:
    assert tools.spelling_notes(["Q fever, Acute", "Q fever, Chronic"]) == []
    [note] = tools.spelling_notes(["SalmonellaParatyphi infection", "Salmonella Paratyphi infection", "x"])
    assert note.startswith("The publisher spells this condition 2 ways ('SalmonellaParatyphi infection'; ")


def test_general_words_never_pick_a_label() -> None:
    """A word like "population", "acute" or "virus" names no condition on its own; the specific word does."""
    reg = load_registry(ROOT)
    who, nndss = reg.get("who_gho_tb_incidence"), reg.get("cdc_nndss_weekly")
    assert tools.catalogued_labels(reg, who, "population") == []
    for word in ("acute", "confirmed", "virus", "infection", "total", "acute virus infection"):
        assert tools.catalogued_labels(reg, nndss, word) == [], word
    assert tools.catalogued_labels(reg, nndss, "Q fever") == [
        "Q fever, Acute",
        "Q fever, Chronic",
        "Q fever, Total",
    ]
    assert tools.catalogued_labels(reg, nndss, "Paratyphi infection") == [
        "Salmonella Paratyphi infection", "Salmonellosis (excluding Salmonella Typhi infection and Salmonella "
        "Paratyphi infection)",
    ]  # fmt: skip
    assert tools.catalogued_labels(reg, nndss, "SalmonellaParatyphi infection") == [
        "Salmonella Paratyphi infection", "SalmonellaParatyphi infection",
    ]  # fmt: skip
    assert tools.series_for(reg, "population", "cases") == []


def test_nearest_served_skips_a_state_row_that_leaves_out_part_of_the_state(tmp_path: Path) -> None:
    """NNDSS 'New York' leaves out New York City, so it is never offered for Brooklyn; Kansas is whole."""
    from tests.real_contracts_helpers import nndss

    rows = [
        nndss("NEW YORK", "2", m3="9", label="Tularemia"),
        nndss("KANSAS", "1", m3="5", label="Tularemia"),
        nndss(
            "DISTRICT OF COLUMBIA", None, flag="-"
        ),  # a flag code, so the codebook rule has a value to judge
    ]
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "n.ndjson"
    write_ndjson(f, rows)
    build_snapshot(
        lake, reg.get("cdc_nndss_weekly"), [raw_fetch("https://data.cdc.gov/resource/x.json", rows)], [f]
    )
    eng = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    out = _json(tools.get_series(reg, eng, condition="Tularemia", locations=["Brooklyn, New York",
                                 "Wichita, Kansas"], source_id="cdc_nndss_weekly", fmt="json"))  # fmt: skip
    assert {row[0] for row in out["rows"]} == {"Kansas"}
    assert "not the smaller place asked" in out["notes"][0]


class _Hub:
    url = "https://example.invalid/hub"

    def snapshot(self, ds: Any) -> Any:  # pragma: no cover - the test fails if describe_dataset downloads
        raise AssertionError(f"describe_dataset downloaded {ds.id}")


def test_describe_never_downloads_and_says_when_values_are_unavailable(tmp_path: Path) -> None:
    reg = load_registry(ROOT)
    eng = Engine(registry=reg, lake=tmp_path / "empty", hub=_Hub(), fetch_at_run_time=True)
    d = _json(tools.describe_dataset(reg, "who_gho_tb_incidence", eng, fmt="json"))
    assert all(v["from"] != "the loaded copy of the data" for v in d["dimension_values"].values())
    assert eng.loaded_values("cdc_nndss_weekly", "states") is None
    assert "cdc_nndss_weekly" not in eng.manifests and not eng._live


def test_loaded_values_reads_a_local_copy_and_gives_up_on_errors(vocab: tuple[Registry, Engine]) -> None:
    import duckdb

    reg, eng = vocab
    assert eng.loaded_values("toy_cases", "reporting_area") == ["MICHIGAN", "OHIO", "US RESIDENTS"]
    assert eng.loaded_values("toy_cases", "nope") is None

    class Slow:
        interrupted = False

        def execute(self, *_: Any) -> Any:
            raise duckdb.InterruptException("timed out")

        def interrupt(self) -> None:  # pragma: no cover - only called when the timer fires
            self.interrupted = True

    eng._con = Slow()  # type: ignore[assignment]
    assert eng.loaded_values("toy_cases", "reporting_area", timeout_s=0.01) is None


def test_respnet_names_say_which_virus() -> None:
    reg = load_registry(ROOT)
    src = reg.get("cdc_respnet").entry.conditions.source
    assert "COVID-NET is COVID-19" in src and "FluSurv-NET is influenza" in src and "RSV-NET is RSV" in src
    for ds in reg:  # clinicians see this text: no contract jargon
        assert "idDimensions" not in ds.entry.conditions.source
        assert "structural fact" not in ds.entry.conditions.source


def test_not_a_human_case_count_is_declared_and_checked(tmp_path: Path) -> None:
    reg = load_registry(ROOT)
    nndss = reg.get("cdc_nndss_weekly")
    assert nndss.not_a_human_case_count("Rabies, Animal") == "rabid animals, not people"
    assert nndss.not_a_human_case_count("Rabies, Human") is None
    bad = 'conditions: {dimension: condition, source: s, labels: [A], not_a_human_case_count: {B: "x"}}\n'
    with pytest.raises(ValueError, match="not in conditions.labels"):
        load_registry(write_registry(tmp_path / "r1", catalog=vocab_catalog(bad), semantic=SEMANTIC))
    blank = 'conditions: {dimension: condition, source: s, labels: [A], not_a_human_case_count: {A: " "}}\n'
    with pytest.raises(ValueError, match="needs a reason"):
        load_registry(write_registry(tmp_path / "r2", catalog=vocab_catalog(blank), semantic=SEMANTIC))


def test_real_rates_refuse_animal_counts(tmp_path: Path) -> None:
    from health_data_registry import analysis

    reg = load_registry(ROOT)
    eng = Engine(registry=reg, lake=tmp_path / "empty", hub=None, fetch_at_run_time=False)
    # A rate from animal counts is no longer refused (ADR 0018): it is labelled, citing the catalog's declaration.
    rate = _json(analysis.get_rate(reg, eng, condition="Rabies, Animal", year=2024, fmt="json"))
    assert rate.get("refused") != "not_a_human_count"
    nndss = reg.get("cdc_nndss_weekly")
    (series,) = [s for ds, s in analysis.series_for(reg, "Rabies, Animal", "cases") if ds.id == nndss.id][:1]
    assert analysis.not_incidence_note(nndss, series) == (
        "not a rate of disease in people: 'Rabies, Animal' counts rabid animals, not people (the catalog's "
        "not_a_human_case_count for cdc_nndss_weekly), so this is that count per 100,000 people"
    )


def test_header_counts_only_the_rows_returned(tmp_path: Path) -> None:
    """#112 item 1: three Q fever labels match, but only one has a row in 2023, so the header names no mix."""
    vocab = VOCAB.replace(
        "labels: [{}]".format(", ".join(f'"{x}"' for x in LABELS)),
        "labels: [{}]".format(
            ", ".join(f'"{x}"' for x in ["Legionellosis", "Syphilis", "Tularemia", *SPELLED])
        ),
    )
    later = {"states": "OHIO", "year": "2023", "label": "Q fever, Acute", "m1": "5", "m2": ""}
    reg, eng = build(tmp_path, [*RECORDS, *SPELLED_ROWS, later], vocab=vocab)
    out = _json(tools.get_series(reg, eng, condition="Q fever", year_start=2023, fmt="json"))
    assert [(r[1], r[2], r[9]) for r in out["rows"]] == [(2023, 5, "Q fever, Acute")]
    assert not any(n.startswith(("Rows cover", "Rows mix")) for n in out["notes"])
    both = _json(tools.get_series(reg, eng, condition="Q fever", fmt="json"))
    assert both["notes"][0].startswith("Rows cover 3 different condition labels")  # every label has rows


def test_validate_compares_a_renamed_label_as_answers_show_it(tmp_path: Path) -> None:
    contract = CONTRACT.replace(
        "{property: sourceField, value: label}",
        "{property: sourceField, value: label}, "
        "{property: renamedLabels, value: {Q_fever: 'Q fever, Acute'}}",
    )
    assert contract != CONTRACT
    records = RECORDS + [{"states": "OHIO", "year": "2023", "label": "Q_fever", "m1": "1", "m2": ""}]
    reg, eng = build(tmp_path, records, contract=contract)
    assert tools.unlisted_condition_labels(reg, eng) == {"toy_cases": []}
    assert cli.validate(reg, eng.lake) == 0
    assert not any(
        r["test"] == "condition_labels_listed" for r in eng.manifest("toy_cases").quality["results"]
    )


def test_the_real_catalogs_renamed_labels_count_as_listed() -> None:
    """Every contract that renames labels in its condition column: the publisher's spellings are all listed."""
    covered = []
    for ds in load_registry(ROOT):
        dim = ds.entry.conditions.dimension
        if dim is None:
            continue
        renamed = ds.contract.column(ds.semantic.dimension(dim).column).renamed_labels
        if renamed:
            covered.append(ds.id)
            assert ds.unlisted_labels([x for pair in renamed for x in pair]) == [], ds.id
    assert "cdc_nrevss_enteric_positivity" in covered


ANTHRAX = {"states": "OHIO", "year": "2023", "label": "Anthrax", "m1": "1", "m2": ""}


def test_release_build_warns_of_an_unlisted_label_and_answers_say_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HDR_CHECKS_QUALIFY", "1")
    reg, eng = build(tmp_path, RECORDS + [ANTHRAX])
    assert cli.validate(reg, eng.lake) == 0
    out = capsys.readouterr().out
    assert "warn toy_cases: the snapshot has condition labels the catalog doesn't list: 'Anthrax'" in out
    said = data_findings.said_of(reg.get("toy_cases"), eng.manifest("toy_cases"))
    assert (
        "The publisher sent rows under a condition name that is not one of the conditions listed for this source: "
        "'Anthrax'. Rows: 1."
    ) in said


def test_release_build_still_fails_on_a_snapshot_it_cannot_read(
    vocab: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HDR_CHECKS_QUALIFY", "1")
    reg, eng = vocab
    for db in eng.lake.rglob("data.duckdb"):
        db.write_bytes(b"not a duckdb file")
    assert cli.validate(reg, eng.lake) == 1
