"""Topic data products (contracts/products/) and the data product views they serve (transform_gen.VIEW)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml

from health_data_registry import transform_gen as tg
from health_data_registry.product import Product, TopicPort, load_products, product_problems
from health_data_registry.registry import Contract, load_registry, parse_contract, visible_text_sql

REPO = Path(__file__).resolve().parents[1]
REGISTRY = load_registry(REPO)
MODELS = {c.id: c for _p, c in tg.model_contracts(REPO)}


def _doc(model: str) -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load(
        (REPO / tg.MODEL_CONTRACTS / f"{model}.odcs.yaml").read_text(encoding="utf-8")
    )
    return doc


def _contract(doc: dict[str, Any]) -> Contract:
    return parse_contract(doc, expected_id=str(doc["id"]))


def _custom(doc: dict[str, Any], name: str) -> dict[str, Any]:
    return next(p for p in doc["schema"][0]["customProperties"] if p["property"] == name)


def _prop(doc: dict[str, Any], name: str) -> dict[str, Any]:
    return next(p for p in doc["schema"][0]["properties"] if p["name"] == name)


def test_every_real_product_port_is_a_view_at_its_contract_version() -> None:
    products = load_products(REPO)
    assert "sti" in products
    models = {cid: (c.version, (tg.mart_view(c) or {}).get("model")) for cid, c in MODELS.items()}
    assert product_problems(products, models) == []
    sti = products["sti"]
    assert sti.question == "Syphilis, gonorrhea, chlamydia: US, Michigan, Detroit?"
    assert [p.contract_id for p in sti.outputs] == [
        "sti_nndss_weekly",
        "sti_us_annual",
        "sti_us_rates_by_sex",
        "sti_us_syphilis_stage_cases",
    ]
    tb = products["tuberculosis"]
    assert tb.question == "TB cases and rates, US to Detroit, and abroad?"
    assert [p.contract_id for p in tb.outputs] == ["tb_nndss_weekly", "tb_us_reporting_areas"]
    hep = products["viral_hepatitis"]
    assert hep.question == "Acute and chronic hepatitis A, B and C, and how many carry it?"
    # The first port by its declared firstPort property, not by its place in the list.
    doc = yaml.safe_load((REPO / "contracts/products/viral_hepatitis.odps.yaml").read_text(encoding="utf-8"))
    first = [
        p["contractId"]
        for p in doc["outputPorts"]
        if {"property": "firstPort", "value": True} in (p.get("customProperties") or [])
    ]
    assert first == ["us_hepatitis_cases"]
    # Deaths are not cases: the first port keeps HepTracker's case rows only.
    assert (tg.mart_view(MODELS["us_hepatitis_cases"]) or {})["where"] == {
        "column": "case_or_death",
        "in": ["Case"],
    }
    # The death rows are their own port, so every HepTracker row is reachable and no port mixes the two.
    assert [p.contract_id for p in hep.outputs][:2] == ["us_hepatitis_cases", "us_hepatitis_deaths"]
    assert (tg.mart_view(MODELS["us_hepatitis_deaths"]) or {})["where"] == {
        "column": "case_or_death",
        "in": ["Death"],
    }
    nndss = products["us_notifiable_diseases"]
    assert nndss.question == "Cases of a reportable disease this week and year, by state?"
    assert [p.contract_id for p in nndss.outputs] == ["nndss_weekly_cases", "nndss_annual_cases"]
    hai = products["hai_amr"]
    assert hai.question == "How common are C. diff, resistant organisms and C. auris?"
    assert hai.outputs[0].contract_id == "nhsn_percent_resistant"


def test_the_c_auris_ports_keep_the_four_counts_apart() -> None:
    # NNDSS clinical and screening cases are two labels in one port, each its own series; AR Lab Network isolates
    # are another port from another mart. No view sums, so none of the four counts is ever added to another.
    nndss = tg.mart_view(MODELS["cauris_nndss_weekly"]) or {}
    assert nndss["where"]["in"] == ["Candida auris, clinical", "Candida auris, screening"]
    assert (tg.mart_view(MODELS["cauris_arln_resistance"]) or {})["model"] == "fct_cdc_arln_cauris"
    for view in ("cauris_nndss_weekly", "cauris_arln_resistance"):
        mart, ds = tg.view_mart(MODELS[view], MODELS, REGISTRY)
        sql = tg.view_sql(MODELS[view], "x", mart, ds).lower()
        assert "sum(" not in sql and "group by" not in sql and "union" not in sql


def test_the_vector_borne_product_serves_lyme_county_cases_as_a_view_of_every_mart_row() -> None:
    vbz = load_products(REPO)["vector_borne_zoonotic"]
    assert vbz.question == "West Nile, Lyme, ehrlichiosis by place and season?"
    assert [p.contract_id for p in vbz.outputs] == ["lyme_county_cases", "west_nile_state_cases"]
    assert [p.contract_id for p in vbz.inputs] == ["fct_cdc_lyme_county", "fct_cdc_arbonet_wnv"]
    view = MODELS["lyme_county_cases"]
    mart, ds = tg.view_mart(view, MODELS, REGISTRY)
    assert (mart.id, ds.id) == ("fct_cdc_lyme_county", "cdc_lyme_county")
    sql = tg.view_sql(view, "x", mart, ds)
    assert "from {{ ref('fct_cdc_lyme_county') }}" in sql
    assert "where" not in sql.split("from")[-1]
    assert "'cdc_lyme_county' as \"source_id\"" in sql
    # Every mart column is selected under its own name, the snapshot and raw sha256 included.
    for column in mart.columns:
        assert f'"{column.name}" as "{column.name}"' in sql
    tests, columns = tg.view_tests(view, mart, ds)
    args = tests[0]["dbt_expectations.expect_table_row_count_to_equal_other_table"]["arguments"]
    assert args == {"compare_model": "ref('fct_cdc_lyme_county')"} and columns == {}


def test_the_vaccine_preventable_product_serves_coverage_and_abcs_each_as_its_own_port() -> None:
    vpd = load_products(REPO)["vaccine_preventable"]
    marts = {
        "vpd_kindergarten_coverage": "fct_cdc_schoolvaxview_kindergarten",
        "vpd_abcs_pneumococcal": "fct_cdc_abcs_pneumococcal",
        "vpd_abcs_haemophilus_influenzae": "fct_cdc_abcs_haemophilus_influenzae",
        "vpd_abcs_meningococcal": "fct_cdc_abcs_meningococcal",
    }
    assert [p.contract_id for p in vpd.outputs] == ["vpd_nndss_weekly", *marts]
    for view, mart in marts.items():
        # One mart each and every row of it, the NNDSS Total cases row CDC prints in its meningococcal table included.
        assert tg.mart_view(MODELS[view]) == {"model": mart}


def test_a_view_reads_its_mart_rows_by_its_declared_labels_and_passes_every_column_through() -> None:
    view = MODELS["sti_nndss_weekly"]
    mart, ds = tg.view_mart(view, MODELS, REGISTRY)
    assert (mart.id, ds.id) == ("fct_cdc_nndss_weekly", "cdc_nndss_weekly")
    sql = tg.view_sql(view, "contracts/models/sti_nndss_weekly.odcs.yaml", mart, ds)
    assert "from {{ ref('fct_cdc_nndss_weekly') }}" in sql
    assert "'cdc_nndss_weekly' as \"source_id\"" in sql
    assert "where \"condition\" in ('Chancroid', 'Chlamydia trachomatis infection', 'Gonorrhea'" in sql
    assert "-- A data product view: the rows of fct_cdc_nndss_weekly its where keeps, none changed" in sql
    # Every mart column is selected unchanged: no sum, no case, no cast.
    assert not any(word in sql.lower() for word in ("sum(", "case ", "cast(", "group by", "coalesce("))
    for name in ("week_cases_flag_meaning", "week_cases_status", "is_total_row", "snapshot_id", "raw_sha256"):
        assert f'"{name}" as "{name}"' in sql
    tests, columns = tg.view_tests(view, mart, ds)
    args = tests[0]["dbt_expectations.expect_table_row_count_to_equal_other_table"]["arguments"]
    assert args["compare_model"] == "ref('fct_cdc_nndss_weekly')"
    assert args["compare_row_condition"].startswith('"condition" in (')
    assert columns["condition"][0]["accepted_values"]["arguments"]["values"][0] == "'Chancroid'"
    # Warnings that a label the publisher dropped or respelt has left the port.
    present = columns["condition"][1]["dbt_expectations.expect_column_distinct_values_to_contain_set"]
    assert present["arguments"] == {
        "value_set": [tg._lit(v) for v in _custom(_doc("sti_nndss_weekly"), "view")["value"]["where"]["in"]],
        "quote_values": False,
    }
    assert present["config"] == {"severity": "warn"}
    respelt = tests[1]["dbt_expectations.expect_table_row_count_to_equal_other_table"]
    assert respelt["name"] == "sti_nndss_weekly_no_respelt_condition_left_out"
    assert respelt["arguments"]["compare_row_condition"].startswith(
        f"lower(trim({visible_text_sql('"condition"')})) in ('chancroid', 'chlamydia trachomatis infection'"
    )
    assert respelt["config"] == {"severity": "warn"}


def test_the_respelling_warning_passes_over_another_label_the_catalog_lists() -> None:
    # The catalog lists two Coccidioidomycosis totals that differ only in letter case, each its own series: a view
    # that keeps one must not count the other as a respelling, and must still count a real one.
    kept, other = "Coccidioidomycosis, Total", "Coccidioidomycosis, total"
    labels = REGISTRY.get("cdc_nndss_weekly").entry.conditions.labels
    assert kept in labels and other in labels
    doc = _doc("sti_nndss_weekly")
    _custom(doc, "view")["value"]["where"]["in"] = [kept]
    view = _contract(doc)
    mart, ds = tg.view_mart(view, MODELS, REGISTRY)
    tests, _columns = tg.view_tests(view, mart, ds)
    condition = tests[1]["dbt_expectations.expect_table_row_count_to_equal_other_table"]["arguments"][
        "compare_row_condition"
    ]
    db = duckdb.connect()

    def matched(*rows: str) -> int:
        db.execute("create or replace table mart (condition varchar)")
        db.executemany("insert into mart values (?)", [[r] for r in rows])
        found = db.execute("select count(*) from mart where " + condition).fetchone()
        assert found is not None
        return int(found[0])

    # The view holds the one kept row: the counts agree, so nothing warns.
    assert matched(kept, other) == 1
    # A respelt label matches too, so the counts differ and the test warns.
    assert matched(kept, other, "COCCIDIOIDOMYCOSIS, TOTAL ") == 2


def test_a_view_without_a_where_keeps_every_row_and_tests_the_whole_count() -> None:
    view = MODELS["nndss_annual_cases"]
    mart, ds = tg.view_mart(view, MODELS, REGISTRY)
    sql = tg.view_sql(view, "x", mart, ds)
    assert "where" not in sql.split("from")[-1]
    assert "-- A data product view: every row of fct_cdc_nndss_annual, none changed, added or summed" in sql
    tests, columns = tg.view_tests(view, mart, ds)
    args = tests[0]["dbt_expectations.expect_table_row_count_to_equal_other_table"]["arguments"]
    assert args == {"compare_model": "ref('fct_cdc_nndss_annual')"} and columns == {}
    # The mart's candidate key is carried onto the view, as a warning.
    assert tests[1] == {
        "one_row_per_key": {
            "name": "nndss_annual_cases_candidate_key_holds",
            "arguments": {"columns": ["place_label_key", "condition_key", "mmwr_year"]},
            "config": {"severity": "warn"},
        }
    }
    assert len(tests) == 2


def test_each_sti_national_port_keeps_one_grain_and_together_they_keep_every_spreadsheet() -> None:
    """#820: a plain SUM over sti_us_annual never adds stage counts to total syphilis, and no spreadsheet is lost."""
    read = {
        name: _custom(_doc(name), "view")["value"]["where"]["in"]
        for name in ("sti_us_annual", "sti_us_rates_by_sex", "sti_us_syphilis_stage_cases")
    }
    assert {name: [f.split("/")[1].split(" (")[0] for f in files] for name, files in read.items()} == {
        "sti_us_annual": ["STI - Cases by Year"],
        "sti_us_rates_by_sex": ["CT - Rates by Sex", "GC - Rates by Sex", "PS Syphilis - Rates by Sex"],
        "sti_us_syphilis_stage_cases": [
            "Syphilis - Cases Women by Stage and Year",
            "Syphilis - Cases Men by Stage and Year",
        ],
    }
    properties = REGISTRY.get("cdc_sti_annual").contract.raw["schema"][0]["properties"]
    declared = next(p["enum"] for p in properties if p["name"] == "data_file")
    assert sorted(f for files in read.values() for f in files) == sorted(e["value"] for e in declared)


def _refused(doc: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        tg.view_mart(_contract(doc), MODELS, REGISTRY)


def test_a_label_the_catalog_does_not_list_is_refused() -> None:
    doc = _doc("sti_nndss_weekly")
    _custom(doc, "view")["value"]["where"]["in"].append("gonorrhea")
    _refused(doc, "'gonorrhea' is not a condition label catalog/cdc_nndss_weekly lists")


def _where_view(mart_id: str, column: str, value: str) -> tuple[Contract, Contract, Any]:
    """A synthetic view of every column of a real mart, keeping one value of one column; its mart and source."""
    mart = MODELS[mart_id]
    schema = copy.deepcopy(mart.raw["schema"][0])
    for prop in schema["properties"]:
        custom = [c for c in prop.get("customProperties") or [] if c["property"] != "derivedBy"]
        prop["customProperties"] = [c for c in custom if c["property"] != "sourceField"]
    where = {"column": column, "in": [value]}
    kept = [
        c
        for c in schema["customProperties"]
        if c["property"] in ("layer", "totalRows", "conformedDimensions")
    ]
    schema["customProperties"] = [*kept, {"property": "view", "value": {"model": mart_id, "where": where}}]
    schema["name"] = schema["physicalName"] = "synthetic_view"
    doc = {**copy.deepcopy(mart.raw), "id": "synthetic_view", "schema": [schema]}
    view = _contract(doc)
    return view, mart, REGISTRY.get(str(tg.mart_source(mart)))


@pytest.mark.parametrize("column", ["condition", "condition_key"])
def test_a_misspelt_label_on_a_period_models_column_is_refused(column: str) -> None:
    # fct_cdc_nndss_annual's conformed condition column is condition_key; both columns hold the source's labels,
    # read through the period model.
    view, _mart, _ds = _where_view("fct_cdc_nndss_annual", column, "Mumps")
    tg.view_mart(view, MODELS, REGISTRY)
    view, _mart, _ds = _where_view("fct_cdc_nndss_annual", column, "Mumpz")
    with pytest.raises(ValueError, match="'Mumpz' is not a condition label catalog/cdc_nndss_weekly lists"):
        tg.view_mart(view, MODELS, REGISTRY)


def test_a_where_on_a_key_made_from_the_printed_label_is_refused() -> None:
    # #1169's review: no list holds condition_key's values here, so a misspelt one would pass unnoticed.
    printed = "Influenza-\u200bassociated pediatric mortality"
    view, _mart, _ds = _where_view("fct_cdc_nndss_annual_tables", "condition", printed)
    tg.view_mart(view, MODELS, REGISTRY)
    view, _mart, _ds = _where_view("fct_cdc_nndss_annual_tables", "condition_key", "Mumps")
    with pytest.raises(ValueError, match=r"reads the label as printed \(condition\), not condition_key"):
        tg.view_mart(view, MODELS, REGISTRY)


def test_a_respelling_by_an_invisible_character_alone_is_matched() -> None:
    _view, mart, ds = _where_view("fct_cdc_nndss_annual_tables", "condition", "Mumps")
    match = tg._left_out_match(mart, ds, "condition", ["Mumps"])
    rows = "(VALUES ('Mumps'), (' mum\u200bps'), ('Mumpz')) AS t(condition)"
    found = duckdb.connect().execute(f"SELECT count(*) FROM {rows} WHERE {match}").fetchone()
    assert found == (2,) and match.isascii()


def test_another_listed_spelling_of_an_enum_value_is_not_a_respelling() -> None:
    # cdc_abcs_group_b_strep's topic lists both 'Death Rates' and 'Death rates' (#1169's review).
    _view, mart, ds = _where_view("fct_cdc_abcs_group_b_strep", "topic", "Death Rates")
    match = tg._left_out_match(mart, ds, "topic", ["Death Rates"])
    rows = "(VALUES ('Death Rates'), ('Death rates'), ('DEATH RATES')) AS t(topic)"
    found = duckdb.connect().execute(f"SELECT count(*) FROM {rows} WHERE {match}").fetchone()
    assert found == (2,)


def test_a_misspelt_value_of_a_column_with_an_enum_is_refused() -> None:
    ds = REGISTRY.get("cdc_heptracker")
    column = next(c for c in ds.contract.columns if c.name == "count_flag")
    view, _mart, _ds = _where_view("fct_cdc_heptracker", "count_flag", column.enum[0])
    tg.view_mart(view, MODELS, REGISTRY)
    view, _mart, _ds = _where_view("fct_cdc_heptracker", "count_flag", "Z")
    with pytest.raises(ValueError, match="'Z' is not a count_flag value contracts/cdc_heptracker"):
        tg.view_mart(view, MODELS, REGISTRY)


def test_a_where_on_a_column_with_no_declared_list_is_left_unchecked() -> None:
    view, _mart, _ds = _where_view("fct_cdc_nndss_annual", "reporting_area", "Nowhere")
    tg.view_mart(view, MODELS, REGISTRY)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: _custom(d, "view").update(value={"model": "fct_nope"}), "is not a generated mart"),
        (lambda d: _custom(d, "view").update(value={"model": "mmwr_calendar"}), "is not a generated mart"),
        (lambda d: _custom(d, "view").update(value={"model": "sti_us_annual"}), "is not a generated mart"),
        (lambda d: _custom(d, "view")["value"].update(extra=1), "model and where only"),
        (lambda d: _custom(d, "view").update(value={"where": {}}), "names the mart it reads"),
        (lambda d: _custom(d, "view")["value"]["where"].update({"in": []}), "where is"),
        (
            lambda d: _custom(d, "view")["value"]["where"].update({"in": ["Gonorrhea", "Gonorrhea"]}),
            "where is",
        ),
        (lambda d: _custom(d, "view")["value"]["where"].update({"in": [1]}), "where is"),
        (lambda d: _custom(d, "view")["value"]["where"].update(also=1), "where is"),
        (lambda d: _custom(d, "view")["value"]["where"].update(column="nope"), "where reads nope"),
        (
            lambda d: _prop(d, "week_cases").update(physicalType="INTEGER"),
            "must have fct_cdc_nndss_weekly's week_cases type, BIGINT",
        ),
        (
            lambda d: next(
                c for c in _prop(d, "week_cases")["customProperties"] if c["property"] == "sourceField"
            ).update(value="m1"),
            "reads m1, which fct_cdc_nndss_weekly doesn't have",
        ),
        (
            lambda d: next(
                c for c in _prop(d, "source_id")["customProperties"] if c["property"] == "derivedBy"
            ).update(value={"concat": ["condition"]}),
            "derivedBy gives one literal value only",
        ),
        (
            lambda d: next(
                c for c in _prop(d, "source_id")["customProperties"] if c["property"] == "derivedBy"
            ).update(value={"value": {"concat": ["states"]}}),
            "derivedBy gives one literal value only",
        ),
        (
            lambda d: next(
                c for c in _prop(d, "source_id")["customProperties"] if c["property"] == "derivedBy"
            ).update(value={"value": True}),
            "derivedBy gives one literal value only",
        ),
        (
            lambda d: next(
                c for c in _prop(d, "source_id")["customProperties"] if c["property"] == "derivedBy"
            ).update(value={"value": "cdc_sti_annual"}),
            "source_id names 'cdc_sti_annual', but fct_cdc_nndss_weekly reads cdc_nndss_weekly",
        ),
        (
            lambda d: _prop(d, "week_cases").update(
                customProperties=[
                    {"property": "role", "value": "measure"},
                    {"property": "derivedBy", "value": {"value": 0}},
                ]
            ),
            "week_cases is a column of fct_cdc_nndss_weekly, so the view passes it through",
        ),
        (
            lambda d: d["schema"][0].update(
                properties=[p for p in d["schema"][0]["properties"] if p["name"] != "week_cases_flag_meaning"]
            ),
            "it leaves out week_cases_flag_meaning",
        ),
        (
            lambda d: d["schema"][0].update(
                properties=[
                    p for p in d["schema"][0]["properties"] if p["name"] not in ("snapshot_id", "raw_sha256")
                ]
            ),
            "it leaves out raw_sha256, snapshot_id",
        ),
        (
            lambda d: _prop(d, "week_cases").update(required=True),
            "week_cases must carry fct_cdc_nndss_weekly's week_cases required unchanged",
        ),
        (
            lambda d: _prop(d, "week_cases").update(description="Cases."),
            "week_cases must carry fct_cdc_nndss_weekly's week_cases description unchanged",
        ),
        (
            lambda d: _prop(d, "week_cases")["customProperties"].append(
                {"property": "unit", "value": "people"}
            ),
            "week_cases must carry fct_cdc_nndss_weekly's week_cases unit unchanged",
        ),
        (
            lambda d: _custom(d, "view")["value"]["where"].update(column=["condition"]),
            "where is",
        ),
        (lambda d: _custom(d, "view")["value"]["where"].update(column=" "), "where is"),
        (
            lambda d: d["schema"][0]["customProperties"].append(
                {"property": "source", "value": "cdc_nndss_weekly"}
            ),
            "a view or a source, not both",
        ),
        (
            lambda d: d["schema"][0].update(
                customProperties=[
                    p for p in d["schema"][0]["customProperties"] if p["property"] != "conformedDimensions"
                ]
            ),
            "declares its conformedDimensions",
        ),
        (
            lambda d: _custom(d, "conformedDimensions")["value"].update(
                condition={"column": "condition", "keyedBy": "key"}
            ),
            "declares fct_cdc_nndss_weekly's conformedDimensions",
        ),
        (
            lambda d: d["description"].update(limitations="Provisional counts."),
            "limitations carry fct_cdc_nndss_weekly's word for word",
        ),
        (
            lambda d: d["schema"][0]["customProperties"].append(
                {"property": "candidateKey", "value": ["nope"]}
            ),
            "candidateKey lists distinct columns of the view",
        ),
        (
            lambda d: _prop(d, "source_id").update(physicalType="BIGINT", logicalType="integer"),
            "source_id's value 'cdc_nndss_weekly' is VARCHAR, not BIGINT",
        ),
    ],
)
def test_a_view_that_does_not_match_its_mart_is_refused(change: Any, message: str) -> None:
    doc = _doc("sti_nndss_weekly")
    change(doc)
    _refused(doc, message)


def test_a_view_keyed_otherwise_than_its_mart_is_refused() -> None:
    doc = _doc("sti_nndss_weekly")
    _custom(doc, "conformedDimensions")["value"]["condition"] = {
        "column": "reporting_area",
        "keyedBy": "label",
    }
    _refused(doc, "declares fct_cdc_nndss_weekly's conformedDimensions, with its own column names")


def test_validate_checks_each_view_against_its_mart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from health_data_registry import cli

    def refuse(contract: Contract, *_a: Any) -> Any:
        raise ValueError(f"{contract.id}: refused for the test")

    monkeypatch.setattr(tg, "view_mart", refuse)
    assert cli.validate(REGISTRY, tmp_path / "lake") == 1
    err = capsys.readouterr().err
    assert "FAIL data products: sti_nndss_weekly: refused for the test" in err
    assert "FAIL data products: nndss_annual_cases: refused for the test" in err


def test_only_the_where_column_may_describe_itself() -> None:
    doc = _doc("sti_nndss_weekly")
    _prop(doc, "condition")["description"] = "The STI, as CDC labels it."
    tg.view_mart(_contract(doc), MODELS, REGISTRY)


def test_a_views_note_follows_the_marts_unchanged_description() -> None:
    view = MODELS["us_hepatitis_cases"]
    tg.view_mart(view, MODELS, REGISTRY)
    mart = {p["name"]: p for p in MODELS["fct_cdc_heptracker"].raw["schema"][0]["properties"]}
    doc = _doc("us_hepatitis_cases")
    note = next(c["value"] for c in _prop(doc, "rate")["customProperties"] if c["property"] == "viewNote")
    assert _prop(doc, "rate")["description"] == f"{mart['rate']['description']} {note}"

    path = REPO / tg.MODEL_CONTRACTS / "us_hepatitis_cases.odcs.yaml"
    text = path.read_text(encoding="utf-8")
    once = tg.view_contract_text("x", text, view, MODELS["fct_cdc_heptracker"])
    again = tg.view_contract_text("x", once, _contract(yaml.safe_load(once)), MODELS["fct_cdc_heptracker"])
    assert once == text == again


@pytest.mark.parametrize(
    "description",
    ["mart only", "note only", "note first", "other words"],
)
def test_a_noted_column_carries_the_mart_description_then_the_note(description: str) -> None:
    doc = _doc("us_hepatitis_cases")
    rate = _prop(doc, "rate")
    note = next(c["value"] for c in rate["customProperties"] if c["property"] == "viewNote")
    mart_text = rate["description"].removesuffix(f" {note}")
    rate["description"] = {
        "mart only": mart_text,
        "note only": note,
        "note first": f"{note} {mart_text}",
        "other words": f"{mart_text} {note} And more.",
    }[description]
    _refused(doc, "rate must carry fct_cdc_heptracker's rate description unchanged")


@pytest.mark.parametrize(
    ("column", "note", "message"),
    [
        ("source_id", "Cases.", "source_id takes no viewNote"),
        ("case_or_death", "Cases.", "case_or_death takes no viewNote"),
        ("year", "", "year's viewNote is a short text"),
        ("year", 3, "year's viewNote is a short text"),
    ],
)
def test_a_note_the_view_cannot_take_is_refused(column: str, note: Any, message: str) -> None:
    doc = _doc("us_hepatitis_cases")
    _prop(doc, column)["customProperties"].append({"property": "viewNote", "value": note})
    _refused(doc, message)


def test_a_view_must_select_the_column_its_where_reads() -> None:
    doc = _doc("sti_nndss_weekly")
    doc["schema"][0]["properties"] = [p for p in doc["schema"][0]["properties"] if p["name"] != "condition"]
    _custom(doc, "conformedDimensions")["value"]["condition"] = {"none": "test"}
    _refused(doc, r"selects the column its where reads \(condition\)")


def test_a_view_over_a_live_only_mart_waits_for_the_live_read() -> None:
    live = next(ds for ds in tg.live_only(REGISTRY))
    doc = copy.deepcopy(_doc("sti_us_annual"))
    _custom(doc, "view")["value"] = {"model": f"fct_{live.id}"}
    _refused(doc, "is read live")


def test_generate_writes_each_view_with_its_tag_and_product_tests() -> None:
    files = tg.generate(REGISTRY)
    sql = files[tg.MODELS_DIR / "marts" / "sti_nndss_weekly.sql"]
    yml = yaml.safe_load(files[tg.MODELS_DIR / "marts" / "sti_nndss_weekly.yml"])
    model = yml["models"][0]
    assert sql.startswith("-- Generated by `make contracts` from contracts/models/sti_nndss_weekly.odcs.yaml")
    assert model["config"]["tags"] == ["marts", tg.PRODUCT_TAG]
    assert model["meta"]["view_of"] == "fct_cdc_nndss_weekly"
    assert model["meta"]["conformed_dimensions"]["condition"] == {"column": "condition", "keyedBy": "label"}
    assert any("expect_table_row_count_to_equal_other_table" in str(t) for t in model["data_tests"])


def _product(**kw: Any) -> Product:
    base: dict[str, Any] = {
        "id": "p",
        "name": "P",
        "version": "0.1.0",
        "question": "Q?",
        "inputs": (TopicPort("m", "m", "1.0.0"),),
        "outputs": (TopicPort("v", "v", "0.1.0"),),
    }
    return Product(**{**base, **kw})


@pytest.mark.parametrize(
    ("products", "models", "problem"),
    [
        ({"p": _product(question="")}, {"m": ("1.0.0", None), "v": ("0.1.0", "m")}, "states the question"),
        ({"p": _product()}, {"m": ("1.0.0", None)}, "v has no model contract"),
        ({"p": _product()}, {"m": ("1.0.0", None), "v": ("0.2.0", "m")}, "v is at 0.2.0, not 0.1.0"),
        ({"p": _product()}, {"m": ("1.1.0", None), "v": ("0.1.0", "m")}, "m is at 1.1.0, not 1.0.0"),
        ({"p": _product()}, {"m": ("1.0.0", None), "v": ("0.1.0", None)}, "v is not a data product view"),
        (
            {"p": _product()},
            {"m": ("1.0.0", None), "v": ("0.1.0", "n")},
            "v reads n, which is not an input port",
        ),
        (
            {"p": _product(), "q": _product(id="q")},
            {"m": ("1.0.0", None), "v": ("0.1.0", "m")},
            "v is an output port of both p and q",
        ),
        (
            {"p": _product(outputs=(TopicPort("v", "v", "0.1.0"), TopicPort("v", "v", "0.1.0")))},
            {"m": ("1.0.0", None), "v": ("0.1.0", "m")},
            "p: lists output port v more than once",
        ),
        (
            {"p": _product(inputs=(TopicPort("m", "m", "1.0.0"), TopicPort("n", "n", "1.0.0")))},
            {"m": ("1.0.0", None), "n": ("1.0.0", None), "v": ("0.1.0", "m")},
            "p: input port n is read by none of its views",
        ),
        (
            {"p": _product()},
            {"m": ("1.0.0", None), "v": ("0.1.0", "m"), "w": ("0.1.0", "m")},
            "w: a data product view that no product lists as an output port",
        ),
        (
            {"p": _product(inputs=(TopicPort("m", "m", "1.0.0"), TopicPort("w", "w", "0.1.0")))},
            {"m": ("1.0.0", None), "w": ("0.1.0", "m"), "v": ("0.1.0", "m")},
            "p: input port w is a view, not a mart",
        ),
        (
            {"p": _product(inputs=(TopicPort("m", "m", "1.0.0"), TopicPort("m", "m", "1.0.0")))},
            {"m": ("1.0.0", None), "v": ("0.1.0", "m")},
            "p: lists input port m more than once",
        ),
        (
            {"p": _product(outputs=(TopicPort("w", "v", "0.1.0"),))},
            {"m": ("1.0.0", None), "v": ("0.1.0", "m")},
            "p: output port w must be named after its contract, v",
        ),
        (
            {"p": _product(inputs=(TopicPort("n", "m", "1.0.0"),))},
            {"m": ("1.0.0", None), "v": ("0.1.0", "m")},
            "p: input port n must be named after its contract, m",
        ),
        (
            {"p": _product(outputs=(TopicPort("v", "", "0.1.0"),))},
            {"m": ("1.0.0", None), "v": ("0.1.0", "m")},
            "p: output port 1 (v) names no contractId",
        ),
        (
            {"p": _product(outputs=())},
            {"m": ("1.0.0", None)},
            "p: has no output port, so it serves nothing",
        ),
    ],
)
def test_product_problems_name_each_mismatch(
    products: dict[str, Product], models: dict[str, tuple[str, str | None]], problem: str
) -> None:
    assert any(problem in p for p in product_problems(products, models)), product_problems(products, models)
    assert product_problems({"p": _product()}, {"m": ("1.0.0", None), "v": ("0.1.0", "m")}) == []


def test_load_products_refuses_a_file_that_is_not_its_own_product(tmp_path: Path) -> None:
    assert load_products(tmp_path) == {}
    folder = tmp_path / "contracts" / "products"
    folder.mkdir(parents=True)
    (folder / "sti.odps.yaml").write_text("kind: DataProduct\nid: other\n", encoding="utf-8")
    with pytest.raises(ValueError, match="id is its file name"):
        load_products(tmp_path)
    (folder / "sti.odps.yaml").write_text("kind: DataContract\nid: sti\n", encoding="utf-8")
    with pytest.raises(ValueError, match="id is its file name"):
        load_products(tmp_path)


def test_a_view_passes_its_marts_flags_through_without_a_fill_rate_test() -> None:
    # #644: a view's flag and flag-meaning columns are its mart's, empty wherever the publisher flags nothing, so
    # the view gives them no fill-rate test either, whether or not the view's contract marks them mayBeEmpty.
    view = MODELS["sti_nndss_weekly"]
    mart, _ds = tg.view_mart(view, MODELS, REGISTRY)
    flags = tg.view_flag_columns(view, mart, REGISTRY)
    assert flags == tg.mart_flag_columns(mart, REGISTRY)
    assert {"week_cases_flag", "week_cases_flag_meaning"} <= flags and "week_cases" not in flags
    doc = _doc("sti_nndss_weekly")
    for name in ("week_cases_flag", "week_cases_flag_meaning"):
        _prop(doc, name).pop("mayBeEmpty", None)
    yml = tg._model_yml(_contract(doc), "sti_nndss_weekly", "x", ["marts"], flags=flags)
    columns = {c["name"]: str(c.get("data_tests")) for c in yaml.safe_load(yml)["models"][0]["columns"]}
    assert "not_all_empty" not in columns["week_cases_flag"] + columns["week_cases_flag_meaning"]


@pytest.mark.parametrize(
    ("text", "message"),
    [("kind: DataProduct\nid: [sti\n", "not readable YAML"), ("- kind: DataProduct\n", "not a list")],
)
def test_a_product_file_that_is_not_a_yaml_mapping_is_a_plain_refusal(
    tmp_path: Path, text: str, message: str
) -> None:
    from health_data_registry.product import PRODUCT_FILE, load_ports

    folder = tmp_path / "contracts" / "products"
    folder.mkdir(parents=True)
    (folder / "sti.odps.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_products(tmp_path)
    (tmp_path / PRODUCT_FILE).write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_ports(tmp_path)


@pytest.mark.parametrize(
    "text",
    [
        "- kind: DataProduct\n",
        "kind: DataProduct\nid: sti\noutputPorts: [sti_nndss_weekly]\n",
        "kind: DataProduct\nid: sti\ninputPorts: fct_cdc_nndss_weekly\n",
        "- a\n",
        "kind: DataProduct\nid: sti\ninputPorts: [fct_cdc_sti_annual]\n",
        "kind: DataProduct\nid: sti\noutputPorts: {name: x}\n",
    ],
)
def test_load_products_refuses_a_document_or_port_that_is_not_a_mapping(tmp_path: Path, text: str) -> None:
    folder = tmp_path / "contracts" / "products"
    folder.mkdir(parents=True)
    (folder / "sti.odps.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="sti.odps.yaml"):
        load_products(tmp_path)


def test_a_view_candidate_key_is_its_marts_or_its_own_when_the_mart_has_none() -> None:
    # The mart declares a key: the view's must be the same one, or the warn test would watch a key it doesn't state.
    doc = _doc("sti_us_annual")
    doc["schema"][0]["customProperties"].append({"property": "candidateKey", "value": ["year"]})
    _refused(
        doc,
        r"candidateKey is fct_cdc_sti_annual's, with its own column names: "
        r"\['data_file', 'sti', 'year', 'sex', 'syphilis_stage'\]",
    )
    # The mart declares none: the view's own key is watched.
    view = MODELS["cauris_nndss_weekly"]
    mart, ds = tg.view_mart(view, MODELS, REGISTRY)
    tests, _columns = tg.view_tests(view, mart, ds)
    key = next(t["one_row_per_key"] for t in tests if "one_row_per_key" in t)
    assert key["arguments"]["columns"] == ["reporting_area", "mmwr_year", "mmwr_week", "condition"]
    assert key["config"] == {"severity": "warn"}


def test_a_view_header_says_which_rows_it_keeps() -> None:
    for name, words in (
        ("nndss_annual_cases", "every row of fct_cdc_nndss_annual,"),
        ("sti_nndss_weekly", "its where keeps"),
    ):
        mart, ds = tg.view_mart(MODELS[name], MODELS, REGISTRY)
        assert words in tg.view_sql(MODELS[name], "x", mart, ds)


def test_the_respiratory_product_serves_respnet_rates_as_a_view() -> None:
    resp = load_products(REPO)["respiratory_viruses"]
    assert resp.question == "How busy are COVID-19, flu and RSV, nationally and in Detroit?"
    assert [p.contract_id for p in resp.outputs] == ["respnet_hospitalization_rates"]
    view = tg.mart_view(MODELS["respnet_hospitalization_rates"]) or {}
    assert view == {"model": "fct_cdc_respnet", "where": {"column": "unit", "in": ["Rate per 100,000"]}}
