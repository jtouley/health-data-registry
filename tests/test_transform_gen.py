"""The dbt project's staging layer comes only from the contracts: generated, reproducible, and typed by them."""

from __future__ import annotations

import copy
import dataclasses
import functools
import json
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml

from health_data_registry import release_gate as rg
from health_data_registry import transform_gen as tg
from health_data_registry.dbt_raw import PROVENANCE
from health_data_registry.live import load_live
from health_data_registry.query import newest_release_sql
from health_data_registry.registry import (
    DUCKDB_TYPES,
    PrintedUnder,
    Registry,
    RegistryError,
    UnknownDataset,
    load_registry,
    load_yaml,
    parse_contract,
)
from health_data_registry.staging import (
    SILVER_METADATA_KEY,
    StagingReport,
    problem_select,
    silver_schema,
    stage,
    write_parquet,
)
from health_data_registry.store import build_snapshot, keep_raw_records, latest_snapshot, write_ndjson
from tests.conftest import CONTRACT, RECORDS, raw_fetch, write_registry
from tests.mmwr_helpers import mmwr_weeks

REPO = Path(__file__).resolve().parents[1]
MODELS = REPO / "transform" / "models"

FLAGGED = CONTRACT.replace(
    "      - name: rate_per_100k\n",
    "      - name: cases_flag\n"
    "        physicalType: VARCHAR\n"
    "        logicalType: string\n"
    "        description: Why the count is empty.\n"
    "        customProperties:\n"
    "          - {property: role, value: attribute}\n"
    "          - {property: sourceField, value: m1_flag}\n"
    "          - {property: flagFor, value: cases}\n"
    "          - {property: flagCodes, value: {'-': no reported cases, U: unavailable}}\n"
    "      - name: rate_per_100k\n",
)

ALWAYS = "a value is always expected here, and the publisher sent none that can be read"
WHOLE_NUMBER = "the publisher sent something here that isn't a whole number"


def test_committed_transform_files_are_exactly_what_the_contracts_generate() -> None:
    files = tg.generate(load_registry(REPO))
    assert tg.stale(REPO, files) == []
    assert tg.main(["--check", "--root", str(REPO)]) == 0


# Hand-written files that may name a marker, each with the one exact text that may: RESP-NET publishes a column
# named data_type, which its unit test's CSV header reads (and never declares).
ALLOWED_HEADERS = {
    Path("transform/models/unit_tests/fct_cdc_respnet.yml"): (
        "surveillance_network,season,date_type,date,age_category,race,sex,state,data_type,estimate_type,rate_type,"
        "estimate,is_total_row,state_key,state_partial_note,_snapshot_id,_raw_sha256"
    ),
}


def test_no_column_type_or_code_is_declared_outside_the_contract() -> None:
    """Every staging column's type and code list is the contract's; nothing else in transform/ declares one."""
    reg = load_registry(REPO)
    generated = {REPO / p for p in tg.generate(reg)}
    for ds in tg.stored(reg):
        doc = yaml.safe_load((REPO / tg.STAGING_DIR / f"stg_{ds.id}.yml").read_text())
        cols = {c["name"]: c for c in doc["models"][0]["columns"]}
        assert list(cols) == [*(c.name for c in ds.contract.columns), *PROVENANCE]
        for c in ds.contract.columns:
            assert cols[c.name]["data_type"] == tg.DBT_TYPES[c.physical_type]
            assert cols[c.name]["meta"]["codes"] == [k for k, _ in c.flag_codes]
            assert cols[c.name]["meta"]["missing_codes"] == list(c.missing_codes)
        assert [c.physical_type for c in silver_schema(ds.contract)] == [
            c.physical_type for c in ds.contract.columns
        ]
    for path in MODELS.rglob("*"):
        if path.is_file() and path not in generated:
            assert not tg.is_generated(path), f"{path}: a generated file no contract makes any more"
            assert path.parent != REPO / tg.STAGING_DIR, f"{path}: staging is generated only"
            # The one exception is a publisher's column that happens to be named data_type (RESP-NET's), read in a
            # unit test's CSV header: that exact header is removed before the check, and nothing else is.
            text = path.read_text().lower()
            allowed = ALLOWED_HEADERS.get(path.relative_to(REPO))
            if allowed:
                assert text.count(allowed) == 1, f"{path}: the allowed header changed; update ALLOWED_HEADERS"
                text = text.replace(allowed, "")
            for marker in ("data_type", "accepted_values", "missing_codes", "constraints"):
                assert marker not in text, f"{path} declares {marker!r}; only the contract may"


DATA_SUFFIXES = {
    ".csv",
    ".tsv",
    ".json",
    ".ndjson",
    ".jsonl",
    ".parquet",
    ".duckdb",
    ".xlsx",
    ".xls",
    ".zip",
    ".gz",
}


def test_transform_has_no_seeds_no_data_and_every_input_has_an_odcs_contract() -> None:
    """Owner decision, 25 Nov: every dbt input and model is backed by an ODCS contract; no seeds, no data files."""
    root = REPO / "transform"
    project = yaml.safe_load((root / "dbt_project.yml").read_text())
    assert not (root / "seeds").exists() and "seed-paths" not in project and "seeds" not in project
    ignored = {"target", "logs", "dbt_packages"}
    for path in root.rglob("*"):
        if path.is_file() and not ignored & set(path.relative_to(root).parts):
            assert path.suffix.lower() not in DATA_SUFFIXES, f"{path}: no data files in transform/"
    sources: dict[str, str] = {}
    models: dict[str, str] = {}
    for path in MODELS.rglob("*.yml"):
        doc = yaml.safe_load(path.read_text())
        for src in doc.get("sources") or []:
            for t in src["tables"]:
                sources[f"{src['name']}.{t['name']}"] = t["meta"]["contract"]
        for m in doc.get("models") or []:
            models[m["name"]] = m["meta"]["contract"]
    for contract in [*sources.values(), *models.values()]:
        assert (REPO / contract).is_file() and contract.endswith(".odcs.yaml"), contract
    sql = {p.stem: p.read_text() for p in MODELS.rglob("*.sql")}
    assert set(sql) == set(models), "every model has a contract-backed schema, and every schema a model"
    for name, text in sql.items():
        for kind, ref in re.findall(r"\b(source|ref)\(([^)]*)\)", text):
            parts = [x.strip(" '\"") for x in ref.split(",")]
            key = ".".join(parts) if kind == "source" else parts[-1]
            assert key in (sources if kind == "source" else models), (
                f"{name}: {kind}({ref}) has no ODCS contract"
            )
    assert sources and models


@pytest.mark.parametrize(
    ("year", "start", "weeks"),
    # CDC's rule (MMWR Weeks, business rules): week 1 holds 1 January when it falls Sunday to Wednesday, else it
    # is the first full week. Hand-written from CDC's published weeks: 2020 and 2025 have 53 weeks. Before 2015
    # (#666) CDC's own ILINet rows (cdc_fluview_ilinet, read 20 Dec 2026) give a week 53 in 1997, 2003, 2008 and
    # 2014 and 52 weeks in every other year; their first weeks start on the Sunday the rule names.
    [(1997, date(1996, 12, 29), 53), (2003, date(2002, 12, 29), 53), (2008, date(2007, 12, 30), 53),
     (2014, date(2013, 12, 29), 53), (2009, date(2009, 1, 4), 52),
     (2019, date(2018, 12, 30), 52), (2020, date(2019, 12, 29), 53), (2021, date(2021, 1, 3), 52),
     (2023, date(2023, 1, 1), 52), (2025, date(2024, 12, 29), 53), (2026, date(2026, 1, 4), 52)],
)  # fmt: skip
def test_mmwr_calendar_model_follows_cdc_rule(year: int, start: date, weeks: int) -> None:
    rows = mmwr_weeks(year, year)
    assert len(rows) == weeks
    assert rows[0] == (year, 1, start, start + timedelta(days=6))
    assert rows[-1][1] == weeks
    assert all(
        b[2] == a[2] + timedelta(days=7) and b[3] == b[2] + timedelta(days=6)
        for a, b in zip(rows, rows[1:], strict=False)
    )
    assert all(r[2].isoweekday() == 7 for r in rows)  # every week starts on a Sunday


def test_mmwr_calendar_years_join_without_gaps_and_match_the_contract() -> None:
    rows = mmwr_weeks(1997, 2030)
    assert all(b[2] == a[3] + timedelta(days=1) for a, b in zip(rows, rows[1:], strict=False))
    assert {r[0] for r in rows} == set(range(1997, 2031))
    project = yaml.safe_load((REPO / "transform" / "dbt_project.yml").read_text())
    assert (project["vars"]["mmwr_first_year"], project["vars"]["mmwr_last_year"]) == (1997, 2030)
    doc = yaml.safe_load((MODELS / "reference" / "mmwr_calendar.yml").read_text())
    (m,) = doc["models"]
    assert m["meta"]["contract"] == "contracts/models/mmwr_calendar.odcs.yaml"
    assert m["meta"]["primary_key"] == ["mmwr_year", "mmwr_week"]
    assert m["data_tests"] == [
        {"one_row_per_key": {"name": "mmwr_calendar_one_row_per_mmwr_year_mmwr_week",
                             "arguments": {"columns": ["mmwr_year", "mmwr_week"]}}},
        *({"one_row_per_key": {"name": f"mmwr_calendar_one_row_per_{c}", "arguments": {"columns": [c]}}}
          for c in ("week_start", "week_end"))]  # fmt: skip
    assert (REPO / "transform" / "tests" / "mmwr_calendar_weeks_follow_cdc_rule.sql").is_file()
    assert [(c["name"], c["data_type"]) for c in m["columns"]] == [
        ("mmwr_year", "bigint"), ("mmwr_week", "bigint"), ("week_start", "date"), ("week_end", "date")]  # fmt: skip


def test_mmwr_calendar_years_cover_every_source_that_joins_it() -> None:
    """Every model contract that joins the MMWR calendar names a source whose catalogued years fall inside the
    calendar's dbt vars, so no week of that source gets empty period dates from the left join."""
    project = yaml.safe_load((REPO / "transform" / "dbt_project.yml").read_text())
    first, last = project["vars"]["mmwr_first_year"], project["vars"]["mmwr_last_year"]
    checked = []
    for path in sorted((REPO / "contracts" / "models").glob("*.odcs.yaml")):
        (table,) = yaml.safe_load(path.read_text(encoding="utf-8"))["schema"]
        props = {p["property"]: p["value"] for p in table.get("customProperties", [])}
        if props.get("calendar", {}).get("model") != "mmwr_calendar":
            continue
        catalog = yaml.safe_load((REPO / "catalog" / f"{props['source']}.yaml").read_text(encoding="utf-8"))
        start, end = catalog["years"]["start"], catalog["years"]["end"]
        assert first <= start and (end or start) <= last, (
            f"{path.name}: {props['source']} has years {start}-{end}"
        )
        checked.append(path.name)
    assert checked


def test_live_only_sources_get_models_that_are_off_on_the_lake() -> None:
    """Live-only sources have models too (tests/test_live_models.py), disabled unless the live_only_models var is
    on, so the lake's dbt build reads only the stored sources."""
    reg = load_registry(REPO)
    files = tg.generate(reg)
    assert tg.LIVE_CONFIG in files[Path("transform/models/staging/stg_who_gho_tb_incidence.sql")]
    assert len(tg.stored(reg)) == sum(1 for ds in reg if ds.entry.licence.redistribution)
    assert {ds.id for ds in tg.modelled(reg)} == {
        ds.id for ds in [*tg.stored(reg), *tg.live_only(reg), *tg.private_tier(reg)]
    }


def test_raw_fields_cannot_change_without_a_version_bump(tmp_path: Path) -> None:
    reg = load_registry(write_registry(tmp_path / "reg"))
    before = tg.raw_sources(reg)
    renamed = CONTRACT.replace("{property: sourceField, value: m2}", "{property: sourceField, value: m9}")
    after = tg.raw_sources(load_registry(write_registry(tmp_path / "r2", contract=renamed)))
    with pytest.raises(tg.RawContractChanged, match=r"toy_cases: the raw fields changed .* still 0\.1\.0"):
        tg.check_raw_versions(before, after)
    bumped = renamed.replace("version: 0.1.0\nstatus", "version: 0.2.0\nstatus")
    tg.check_raw_versions(
        before, tg.raw_sources(load_registry(write_registry(tmp_path / "r3", contract=bumped)))
    )
    tg.check_raw_versions(before, before)
    tg.check_raw_versions("", after)  # a new source has nothing to compare against
    # write() refuses too, and leaves the committed files alone
    root = write_registry(tmp_path / "w", contract=renamed)
    (root / tg.SOURCES_FILE).parent.mkdir(parents=True)
    (root / tg.SOURCES_FILE).write_text(before)
    with pytest.raises(tg.RawContractChanged):
        tg.write(root, tg.generate(load_registry(root)))
    assert (root / tg.SOURCES_FILE).read_text() == before


def test_raw_source_declares_fields_as_text_with_the_contract_version(tmp_path: Path) -> None:
    reg = load_registry(write_registry(tmp_path / "reg"))
    doc = yaml.safe_load(tg.raw_sources(reg))
    (src,) = doc["sources"]
    assert (src["name"], src["schema"]) == ("raw", "raw")
    (t,) = src["tables"]
    assert t["name"] == "toy_cases"
    assert t["meta"] == {"raw_contract_version": "0.1.0", "contract": "contracts/toy_cases.odcs.yaml",
                         "load": "snapshot", "load_key": [], "updated_field": None,
                         "plugin": "hdr_raw", "source_fields": ["label", "m1", "m2", "states", "year"],
                         "live_only": False}  # fmt: skip
    assert [c["name"] for c in t["columns"]] == ["label", "m1", "m2", "states", "year", *PROVENANCE]
    assert {c["data_type"] for c in t["columns"]} == {"varchar"}
    cols = {c["name"]: c["description"] for c in t["columns"]}
    assert cols["states"].startswith("Publisher field states, as text; read into reporting_area (")
    assert cols["_snapshot_id"] == tg.PROVENANCE_DOCS["_snapshot_id"]
    assert "LATEST" in t["description"] and "structural reshaping" in t["description"]
    # The provenance columns aren't publisher fields: adding them never counts as a raw field change.
    assert tg._raw_versions(tg.raw_sources(reg))["toy_cases"] == (
        "0.1.0",
        ["label", "m1", "m2", "states", "year"],
    )


KEYED = CONTRACT.replace("        required: true\n        description: The state", "        required: true\n        primaryKey: true\n        primaryKeyPosition: 2\n        description: The state", 1).replace(
    "      - name: year\n        physicalType: INTEGER\n",
    "      - name: year\n        physicalType: INTEGER\n        primaryKey: true\n        primaryKeyPosition: 1\n",
)  # fmt: skip


def test_staging_model_types_every_row_and_never_dedupes(tmp_path: Path) -> None:
    ds = load_registry(write_registry(tmp_path / "reg")).get("toy_cases")
    kds = load_registry(write_registry(tmp_path / "k", contract=KEYED)).get("toy_cases")
    assert tg.primary_key(ds.contract) == [] and tg.primary_key(kds.contract) == ["year", "reporting_area"]
    for d in (ds, kds):
        sql = tg.staging_sql(d)
        assert sql.endswith("from {{ source('raw', 'toy_cases') }}\n")
        assert "qualify" not in sql and "row_number" not in sql and "filename" not in sql
    # The SQL runs: two rows with one key inside the load both survive, typed, with their snapshot link.
    con = duckdb.connect()
    con.execute("CREATE TABLE raw AS SELECT * FROM (VALUES ('MICHIGAN', '2023', 'Legionellosis', '5', '1.0', 's1', 'h1'), "
                "('MICHIGAN', '2023', 'Legionellosis', '6.0', '1.5', 's1', 'h1')) "
                "t(states, year, label, m1, m2, _snapshot_id, _raw_sha256)")  # fmt: skip
    body = tg.staging_sql(kds).replace("{{ source('raw', 'toy_cases') }}", "raw")
    rows = con.execute(body + " ORDER BY cases").fetchall()
    assert rows == [("MICHIGAN", 2023, "Legionellosis", 5, 1.0, "s1", "h1"),
                    ("MICHIGAN", 2023, "Legionellosis", 6, 1.5, "s1", "h1")]  # fmt: skip
    # ...and the keyed model's test names the key, so dbt build fails on them instead of choosing one.
    (m,) = yaml.safe_load(tg.staging_yml(kds))["models"]
    assert m["data_tests"] == [{"one_row_per_key": {"name": "stg_toy_cases_one_row_per_year_reporting_area",
                                                    "arguments": {"columns": ["year", "reporting_area"]}}}]  # fmt: skip
    assert "constraints" not in m
    macro = (REPO / "transform" / "macros" / "generic_tests.sql").read_text(encoding="utf-8")
    assert "{% test one_row_per_key(model, columns) %}" in macro and "having count(*) > 1" in macro


def test_staging_yml_is_an_enforced_contract_with_tests_from_codes(tmp_path: Path) -> None:
    ds = load_registry(write_registry(tmp_path / "reg", contract=FLAGGED)).get("toy_cases")
    doc = yaml.safe_load(tg.staging_yml(ds))
    (m,) = doc["models"]
    assert m["name"] == "stg_toy_cases"
    assert m["config"] == {"materialized": "table", "contract": {"enforced": True}, "tags": ["staging"]}
    assert m["meta"] == {"contract": "contracts/toy_cases.odcs.yaml", "contract_id": "toy_cases",
                         "contract_version": "0.1.0", "primary_key": []}  # fmt: skip
    assert "constraints" not in m and "data_tests" not in m
    cols = {c["name"]: c for c in m["columns"]}
    # required: a not_null test, never an enforced constraint, and no fill-rate test
    assert "constraints" not in cols["reporting_area"] and "constraints" not in cols["cases"]
    assert cols["reporting_area"]["data_tests"] == [
        {"not_null": {"name": "stg_toy_cases_reporting_area_not_null"}}
    ]
    # No fill-rate test on staging: int_toy_cases checks the same values with the contract's fill-rate rule (#456).
    assert "data_tests" not in cols["cases"]
    int_tests = yaml.safe_load(tg.intermediate_yml(ds))["models"][0]["data_tests"]
    assert "toy_cases_fill_rate_cases" in [t["odcs_check"]["name"] for t in int_tests if "odcs_check" in t]
    assert cols["cases_flag"]["description"] == (
        "Why the count is empty. Codes (publisher's codebook): - = no reported cases; U = unavailable."
    )
    assert cols["cases"]["description"] == ds.contract.column("cases").description
    for p in PROVENANCE:
        assert cols[p] == {"name": p, "data_type": "varchar", "description": tg.PROVENANCE_DOCS[p],
                           "constraints": [{"type": "not_null"}]}  # fmt: skip
    assert cols["cases"]["meta"]["missing_codes"] == ["-", "N"]
    assert cols["cases"]["meta"]["source_field"] == "m1"
    assert cols["year"]["data_type"] == "integer"
    assert cols["rate_per_100k"]["data_type"] == "double"
    # A flag column takes no fill-rate test: it is empty wherever the publisher flags nothing (a clean release), as
    # quality.fill_rate_rules leaves it out on the read path.
    (t,) = cols["cases_flag"]["data_tests"]
    assert t["accepted_values"]["arguments"] == {"values": ["-", "U"]}
    assert t["accepted_values"]["config"]["severity"] == "warn"
    assert t["accepted_values"]["name"] == "stg_toy_cases_cases_flag_codes"
    assert tg.staging_yml(ds).startswith(
        "# Generated by `make contracts` from contracts/toy_cases.odcs.yaml."
    )


def test_write_deletes_only_its_own_stale_staging_files_and_refuses_anything_else(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = write_registry(tmp_path / "reg")
    files = tg.generate(load_registry(root))
    assert set(tg.write(root, files)) == {str(p) for p in files}
    assert tg.stale(root, files) == []
    assert tg.main(["--check", "--root", str(root)]) == 0
    # Stage (b)'s hand-written models and schemas outside staging/ are never stale, deleted or refused.
    marts = root / tg.MODELS_DIR / "marts"
    marts.mkdir()
    (marts / "fct_hand.yml").write_text("version: 2\n", encoding="utf-8")
    (marts / "fct_hand.sql").write_text("select 1", encoding="utf-8")
    (root / tg.MODELS_DIR / "intermediate").mkdir(exist_ok=True)  # stage (b) generates int_* models here
    (root / tg.MODELS_DIR / "intermediate" / "flag_hand.yml").write_text("version: 2\n", encoding="utf-8")
    # A generated file no contract makes any more, in staging/: deleted.
    old = root / tg.STAGING_DIR / "stg_gone.sql"
    old.write_text(
        "-- " + tg.HEADER.format(src="contracts/gone.odcs.yaml") + "\nselect 1\n", encoding="utf-8"
    )
    (root / tg.SOURCES_FILE).write_text((root / tg.SOURCES_FILE).read_text() + "# edited\n")
    assert tg.stale(root, files) == [str(tg.SOURCES_FILE), str(tg.STAGING_DIR / "stg_gone.sql")]
    assert tg.main(["--check", "--root", str(root)]) == 1
    assert tg.main(["--root", str(root)]) == 0
    assert not old.exists() and tg.stale(root, files) == []
    assert (marts / "fct_hand.yml").is_file() and (marts / "fct_hand.sql").is_file()
    assert (root / tg.MODELS_DIR / "intermediate" / "flag_hand.yml").is_file()
    # A hand-written file in staging/, a generated file outside staging/ that no contract makes, and a hand edit
    # that dropped the header of a generated file: refused, named, and nothing is deleted or written.
    hand = root / tg.STAGING_DIR / "stg_hand.sql"
    hand.write_text("select 1", encoding="utf-8")
    orphan = marts / "orphan.yml"
    orphan.write_text(
        "# " + tg.HEADER.format(src="contracts/models/orphan.odcs.yaml") + "\n", encoding="utf-8"
    )
    edited = root / tg.STAGING_DIR / "stg_toy_cases.sql"
    edited.write_text("select 2", encoding="utf-8")
    with pytest.raises(tg.NotGenerated) as err:
        tg.write(root, files)
    for p in (hand, orphan, edited):
        assert str(p.relative_to(root)) in str(err.value)
    assert str(tg.SOURCES_FILE) not in str(err.value)
    assert hand.is_file() and orphan.is_file() and edited.read_text() == "select 2"
    assert tg.main(["--root", str(root)]) == 1
    assert "make contracts stopped: make contracts writes and deletes only its own generated files" in (
        capsys.readouterr().err
    )
    assert set(tg.stale(root, files)) == {str(p.relative_to(root)) for p in (hand, orphan, edited)}


def test_is_generated_reads_the_header_as_utf8(tmp_path: Path) -> None:
    p = tmp_path / "x.yml"
    p.write_text("# " + tg.HEADER.format(src="contracts/é.odcs.yaml") + "\nα: β\n", encoding="utf-8")
    assert tg.is_generated(p)
    p.write_text("-- " + tg.HEADER.format(src="x") + "\n", encoding="utf-8")
    assert tg.is_generated(p)
    p.write_text("version: 2  # " + tg.GENERATED_MARK + "\n", encoding="utf-8")
    assert not tg.is_generated(p)  # the mark only counts as the header comment
    p.write_text("# hand-written\n", encoding="utf-8")
    assert not tg.is_generated(p)
    p.write_bytes(b"\xff\xfe# " + tg.GENERATED_MARK.encode())
    assert not tg.is_generated(p)
    assert not tg.is_generated(tmp_path / "missing.yml")
    root = write_registry(tmp_path / "reg")
    files = tg.generate(load_registry(root))
    tg.write(root, files)
    assert not tg._differs(root / tg.SOURCES_FILE, files[tg.SOURCES_FILE])
    assert tg._differs(root / "nope.yml", "")


def _calendar_declaring(tmp_path: Path, layer: str) -> Path:
    """A registry whose one model contract is the MMWR calendar's, with this in place of its layer declaration."""
    text = (REPO / "contracts" / "models" / "mmwr_calendar.odcs.yaml").read_text(encoding="utf-8")
    text = text.replace("{property: layer, value: reference}", layer).replace("      - \n", "")
    if layer != "{property: layer, value: reference}":  # unique is refused where nothing tests it
        text = text.replace("        unique: true\n", "")
    root = write_registry(tmp_path / "reg")
    (root / tg.MODEL_CONTRACTS).mkdir(parents=True)
    (root / tg.MODEL_CONTRACTS / "mmwr_calendar.odcs.yaml").write_text(text, encoding="utf-8")
    return root


@pytest.mark.parametrize("layer", ["reference", "intermediate", "marts"])
def test_model_contracts_may_declare_each_layer(tmp_path: Path, layer: str) -> None:
    files = tg.generate(load_registry(_calendar_declaring(tmp_path, f"{{property: layer, value: {layer}}}")))
    assert tg.MODELS_DIR / layer / "mmwr_calendar.yml" in files


@pytest.mark.parametrize(
    "bad",
    [
        "{property: layer, value: staging}",
        "{property: layer, value: marts}\n      - {property: layer, value: marts}",
        "",
    ],
)
def test_model_contracts_must_declare_one_known_layer(tmp_path: Path, bad: str) -> None:
    root = _calendar_declaring(tmp_path, bad)
    with pytest.raises(
        ValueError, match="declares its layer once, as one of reference, intermediate, flag, marts"
    ):
        tg.generate(load_registry(root))


def test_logical_type_must_match_physical_type(tmp_path: Path) -> None:
    bad = CONTRACT.replace(
        "physicalType: DOUBLE\n        logicalType: number",
        "physicalType: DOUBLE\n        logicalType: integer",
    )
    with pytest.raises(
        RegistryError,
        match=r"rate_per_100k: logicalType 'integer' does not match physicalType DOUBLE \(expected number\)",
    ):
        load_registry(write_registry(tmp_path / "reg", contract=bad))
    assert set(tg.DBT_TYPES) == DUCKDB_TYPES  # every contract type has a dbt type


def test_stage_reports_unlisted_codes_and_keeps_them(tmp_path: Path) -> None:
    ds = load_registry(write_registry(tmp_path / "reg", contract=FLAGGED)).get("toy_cases")
    con = duckdb.connect()
    con.execute("CREATE TABLE raw AS SELECT * FROM (VALUES ('MICHIGAN', '2023', 'Legionellosis', NULL, 'X', '1'), "
                "('OHIO', '2023', 'Legionellosis', NULL, 'Q', '1'), ('OHIO', '2022', 'Legionellosis', NULL, 'U', '1'), "
                "('OHIO', '2021', 'Legionellosis', '4', ' ', '1')) t(states, year, label, m1, m1_flag, m2)")  # fmt: skip
    report = stage(con, ds.contract, "raw", table="toy_cases")
    assert report == StagingReport(row_count=4, unlisted_codes={"cases_flag": ("Q", "X")})
    assert con.execute("SELECT cases_flag FROM toy_cases ORDER BY year").fetchall() == [
        (" ",),
        ("U",),
        ("X",),
        ("Q",),
    ]
    assert report.notes() == [
        "The publisher's cases_flag column holds the codes 'Q', 'X', which the reviewed contract doesn't list, so "
        "what they mean is not known here."
    ]
    one = StagingReport(row_count=1, unlisted_codes={"cases_flag": ("Q",)})
    assert one.notes() == [
        "The publisher's cases_flag column holds the code 'Q', which the reviewed contract doesn't list, so what "
        "it means is not known here."
    ]
    assert one.as_dict() == {"layout_version": "1", "row_count": 1, "unlisted_codes": {"cases_flag": ["Q"]}}
    comments = dict(
        con.execute(
            "SELECT column_name, comment FROM duckdb_columns() WHERE table_name = 'toy_cases'"
        ).fetchall()
    )
    assert comments["cases_flag"] == "Why the count is empty."
    path = tmp_path / "t.parquet"
    write_parquet(con, ds.contract, "toy_cases", str(path))
    meta = dict(con.execute("SELECT key, value FROM parquet_kv_metadata(?)", [str(path)]).fetchall())
    layout = json.loads(meta[SILVER_METADATA_KEY.encode()])
    assert layout["contract_id"] == "toy_cases" and layout["contract_version"] == "0.1.0"
    assert [c["name"] for c in layout["columns"]] == [c.name for c in ds.contract.columns]
    assert layout["columns"][-2]["codes"] == ["-", "U"]


def _tables(con: duckdb.DuckDBPyConnection) -> list[str]:
    return [r[0] for r in con.execute("SELECT table_name FROM duckdb_tables() ORDER BY 1").fetchall()]


def test_stage_keeps_and_flags_what_it_cant_read(tmp_path: Path) -> None:
    ds = load_registry(write_registry(tmp_path / "reg")).get("toy_cases")
    con = duckdb.connect()
    con.execute("CREATE TABLE raw AS SELECT * FROM (VALUES (NULL::VARCHAR, '2023', 'L', '2.5', '1'), ('X', '2024', 'L', 'many', '1')) "
                "t(states, year, label, m1, m2)")  # fmt: skip
    report = stage(con, ds.contract, "raw", table="toy_cases")
    assert report.row_count == 2
    assert con.execute("SELECT cases FROM toy_cases").fetchall() == [(None,), (None,)]
    assert report.problems == (
        ("cases", WHOLE_NUMBER, 2),
        ("reporting_area", ALWAYS, 1),
    )
    queue = problem_select(ds.contract, "raw")
    assert queue is not None and queue.count("FROM raw") == 1  # one scan, whatever the number of columns
    kept = con.execute(f"SELECT value_as_sent FROM ({queue}) WHERE column_name = 'cases' ORDER BY 1")
    assert kept.fetchall() == [("2.5",), ("many",)]  # beside the empty cell, as sent
    assert any("2 row(s) have no usable value in cases" in n for n in report.notes())


@pytest.mark.parametrize(("sent", "listed"), [("many", ["many"]), ("2", [])])
def test_the_dbt_review_test_lists_exactly_what_staging_left_empty(
    tmp_path: Path, sent: str, listed: list[str]
) -> None:
    """The warning test `make contracts` writes, run over a load with one unreadable value and over a clean one."""
    ds = load_registry(write_registry(tmp_path / "reg")).get("toy_cases")
    (text,) = tg.review_tests(ds).values()
    query = re.sub(r"\{\{ source\([^}]*\) \}\}", "raw", text).replace("{{ config(severity='warn') }}", "")
    assert "{{" not in query
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE raw AS SELECT * FROM (VALUES ('A', '2023', 'L', ?, '1')) t(states, year, label, m1, m2)",
        [sent],
    )
    con.execute("ALTER TABLE raw ADD COLUMN _snapshot_id VARCHAR")
    con.execute("ALTER TABLE raw ADD COLUMN _raw_sha256 VARCHAR")
    rows = con.execute(query)
    at = [d[0] for d in rows.description].index("value_as_sent")
    assert [r[at] for r in rows.fetchall()] == listed


def test_stage_reports_a_declared_field_no_record_carries(tmp_path: Path) -> None:
    ds = load_registry(write_registry(tmp_path / "reg")).get("toy_cases")
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE raw AS SELECT * FROM (VALUES ('A', '2023', 'L', '1', '1')) t(states, year, label, m1, m2)"
    )
    seen = {"states", "year", "label", "m1", "m2"}
    assert stage(con, ds.contract, "raw", table="t1", present=seen).absent == ()
    assert stage(con, ds.contract, "raw", table="t2", present=None).absent == ()  # not known: not checked
    renamed = stage(con, ds.contract, "raw", table="t3", present=seen - {"m2"} | {"m2_renamed"})
    assert renamed.absent == ("m2",) and any("no longer have the field 'm2'" in n for n in renamed.notes())
    # A column the contract marks mayBeEmpty may be absent from a whole load.
    optional = CONTRACT.replace(
        "{property: sourceField, value: m2}",
        "{property: sourceField, value: m2}, {property: mayBeEmpty, value: true}",
    )
    ods = load_registry(write_registry(tmp_path / "o", contract=optional)).get("toy_cases")
    assert ods.contract.column("rate_per_100k").may_be_empty and not ods.contract.column("cases").may_be_empty
    assert stage(con, ods.contract, "raw", table="t4", present=seen - {"m2"}).row_count == 1
    (m,) = yaml.safe_load(tg.staging_yml(ods))["models"]
    assert "data_tests" not in {c["name"]: c for c in m["columns"]}["rate_per_100k"]  # no fill-rate floor


@pytest.mark.parametrize("field", ["m{1}", 'm"1', "m\\1", "m\n1", "m`1"])
def test_registry_refuses_field_names_generated_sql_cant_carry(tmp_path: Path, field: str) -> None:
    bad = CONTRACT.replace(
        "{property: sourceField, value: m2}", "{property: sourceField, value: " + json.dumps(field) + "}"
    )
    with pytest.raises(
        RegistryError,
        match="rate_per_100k: sourceField .* has a brace, double quote, backtick, backslash or control",
    ):
        load_registry(write_registry(tmp_path / "reg", contract=bad))


def test_registry_accepts_an_apostrophe_in_a_publisher_field_name(tmp_path: Path) -> None:
    named = CONTRACT.replace(
        "{property: sourceField, value: m2}",
        "{property: sourceField, value: " + json.dumps("Person's Residence") + "}",
    )
    ds = load_registry(write_registry(tmp_path / "reg", contract=named)).get("toy_cases")
    assert ds.contract.column("rate_per_100k").source_field == "Person's Residence"


def test_registry_refuses_a_may_be_empty_that_isnt_a_boolean(tmp_path: Path) -> None:
    bad = CONTRACT.replace(
        "{property: sourceField, value: m2}",
        "{property: sourceField, value: m2}, {property: mayBeEmpty, value: yes please}",
    )
    with pytest.raises(RegistryError, match="rate_per_100k: mayBeEmpty must be true or false"):
        load_registry(write_registry(tmp_path / "reg", contract=bad))


def test_a_live_load_keeps_and_flags_what_it_cant_read(tmp_path: Path) -> None:
    """Live sources are checked like stored ones."""
    ds = load_registry(write_registry(tmp_path / "reg")).get("toy_cases")
    con = duckdb.connect(":memory:")
    good = [dict(r) for r in RECORDS]
    report = load_live(con, ds, good)
    assert report.staging.row_count == len(RECORDS) and report.staging.problems == ()
    con.execute("DROP TABLE toy_cases")
    flagged = load_live(con, ds, [*good, {**good[0], "states": None}])
    assert flagged.staging.row_count == len(RECORDS) + 1
    assert flagged.staging.problems == (("reporting_area", ALWAYS, 1),)
    con.execute("DROP TABLE toy_cases")
    blank = load_live(con, ds, [*good, {**good[0], "states": "  "}])
    assert blank.staging.problems == (("reporting_area", ALWAYS, 1),)  # a blank is no key
    con.execute("DROP TABLE toy_cases")
    renamed = load_live(con, ds, [{k: v for k, v in r.items() if k != "m2"} for r in good])
    assert renamed.staging.absent == ("m2",)


def test_full_loads_keep_their_raw_records_and_partial_loads_do_not(tmp_path: Path) -> None:
    reg = load_registry(write_registry(tmp_path / "reg"))
    ds = reg.get("toy_cases")
    page = tmp_path / "p.ndjson"
    write_ndjson(page, RECORDS)
    lake = tmp_path / "lake"
    lake.mkdir()
    m = build_snapshot(lake, ds, [raw_fetch("https://data.cdc.gov/resource/a.json", RECORDS)], [page])
    kept = lake / "raw_records" / "toy_cases" / f"{m.snapshot_id}.ndjson"
    assert kept.read_bytes() == page.read_bytes()
    assert m.silver == {
        "layout_version": "1",
        "row_count": len(RECORDS),
        "unlisted_codes": {},
        "fields": sorted(RECORDS[0]),
    }
    p = build_snapshot(
        lake, ds, [raw_fetch("https://data.cdc.gov/resource/b.json", RECORDS)], [page], partial=True
    )
    assert not (lake / "raw_records" / "toy_cases" / f"{p.snapshot_id}.ndjson").exists()
    # Two pages become one file in page order, written once.
    other = tmp_path / "q.ndjson"
    write_ndjson(other, RECORDS[:1])
    out = keep_raw_records(lake, ds, "20260101T000000Z-000000000000", [page, other])
    assert out == lake / "raw_records" / "toy_cases" / "20260101T000000Z-000000000000.ndjson"
    assert out.read_bytes() == page.read_bytes() + other.read_bytes()
    assert keep_raw_records(lake, ds, "20260101T000000Z-000000000000", [other]) == out
    assert out.read_bytes() == page.read_bytes() + other.read_bytes()
    assert not list(out.parent.glob(".*.tmp"))


def test_a_snapshot_built_before_raw_records_gets_them_on_the_next_refresh(tmp_path: Path) -> None:
    ds = load_registry(write_registry(tmp_path / "reg")).get("toy_cases")
    page = tmp_path / "p.ndjson"
    write_ndjson(page, RECORDS)
    lake = tmp_path / "lake"
    lake.mkdir()
    fetch = raw_fetch("https://data.cdc.gov/resource/a.json", RECORDS)
    m = build_snapshot(lake, ds, [fetch], [page])
    kept = lake / "raw_records" / "toy_cases" / f"{m.snapshot_id}.ndjson"
    kept.unlink()  # as in a lake from before this change
    again = build_snapshot(lake, ds, [fetch], [page])  # same inputs: the early return
    assert again == m and kept.read_bytes() == page.read_bytes()
    found = latest_snapshot(lake, "toy_cases")
    assert found is not None and found[1].snapshot_id == m.snapshot_id
    # A partial sample takes the early return without keeping records.
    pm = build_snapshot(lake, ds, [fetch], [page], partial=True)
    (lake / "raw_records" / "toy_cases" / f"{pm.snapshot_id}.ndjson").unlink(missing_ok=True)
    build_snapshot(lake, ds, [fetch], [page], partial=True)
    assert not (lake / "raw_records" / "toy_cases" / f"{pm.snapshot_id}.ndjson").exists()


def test_raw_records_are_never_kept_for_a_restricted_source(tmp_path: Path) -> None:
    from tests.conftest import CATALOG

    restricted = (
        CATALOG.replace("redistribution: true", "redistribution: false")
        .replace("public-domain-us-federal", "CC-BY-NC-SA-3.0-IGO")
        .replace("hosting: public\n", "")
    )
    ds = load_registry(write_registry(tmp_path / "reg", catalog=restricted)).get("toy_cases")
    page = tmp_path / "p.ndjson"
    write_ndjson(page, RECORDS)
    lake = tmp_path / "lake"
    with pytest.raises(ValueError, match="^toy_cases: its licence forbids keeping a copy"):
        keep_raw_records(lake, ds, "20260101T000000Z-000000000000", [page])
    assert not (lake / "raw_records").exists()
    lake.mkdir()
    fetch = raw_fetch("https://data.cdc.gov/resource/a.json", RECORDS)
    build_snapshot(lake, ds, [fetch], [page])
    build_snapshot(lake, ds, [fetch], [page])  # and on the early return
    assert not (lake / "raw_records").exists()


def test_a_failed_raw_records_copy_leaves_no_temporary_file(tmp_path: Path) -> None:
    ds = load_registry(write_registry(tmp_path / "reg")).get("toy_cases")
    page = tmp_path / "p.ndjson"
    write_ndjson(page, RECORDS)
    lake = tmp_path / "lake"
    with pytest.raises(FileNotFoundError):
        keep_raw_records(lake, ds, "20260101T000000Z-000000000000", [page, tmp_path / "missing.ndjson"])
    folder = lake / "raw_records" / "toy_cases"
    assert list(folder.iterdir()) == []


def test_a_full_load_missing_a_declared_field_is_served_and_says_so(tmp_path: Path) -> None:
    ds = load_registry(write_registry(tmp_path / "reg")).get("toy_cases")
    renamed = [{("m2_new" if k == "m2" else k): v for k, v in r.items()} for r in RECORDS]
    page = tmp_path / "p.ndjson"
    write_ndjson(page, renamed)
    lake = tmp_path / "lake"
    lake.mkdir()
    m = build_snapshot(lake, ds, [raw_fetch("https://data.cdc.gov/resource/a.json", renamed)], [page])
    assert m.silver["absent"] == ["m2"] and any("m2" in note for note in m.notes)
    assert latest_snapshot(lake, "toy_cases") is not None


def test_a_control_plane_export_is_a_source_only_while_a_model_reads_it(tmp_path: Path) -> None:
    """dbt-duckdb loads a plugin source only for a node that reads it: an export nothing reads would advertise a pin
    check and plugin checks that never run in a build (#398's data review)."""
    assert tg.control_plane_read(REPO) == {"owner_decisions"}
    doc = yaml.safe_load(tg.control_plane_sources(REPO))
    assert [t["name"] for t in doc["sources"][0]["tables"]] == ["owner_decisions"]
    model = tmp_path / "transform" / "models" / "reference" / "x.sql"
    model.parent.mkdir(parents=True)
    model.write_text("select * from {{ source( \"control_plane\" , 'readiness_runs' ) }}\n")
    assert tg.control_plane_read(tmp_path) == {"readiness_runs"}


TOY_MART = """\
apiVersion: v3.2.0
kind: DataContract
id: fct_toy
name: Fact - toy
version: 0.1.0
status: draft
schema:
  - name: fct_toy
    physicalName: fct_toy
    physicalType: table
    logicalType: object
    description: "One row per toy row."
    customProperties:
      - {property: layer, value: marts}
      - {property: source, value: toy_cases}
      - {property: candidateKey, value: [place, year]}
      - {property: totalRows, value: none}
      - property: conformedDimensions
        value:
          place: {column: place, keyedBy: name, level: place}
          condition: {none: "Toy reason."}
          time: {column: year, grain: year}
    properties:
      - {name: place, physicalType: VARCHAR, logicalType: string, required: true, description: "Place.",
         customProperties: [{property: role, value: dimension}, {property: sourceField, value: reporting_area}]}
      - {name: year, physicalType: BIGINT, logicalType: integer, required: true, description: "Year.",
         customProperties: [{property: role, value: dimension}]}
      - {name: place_year, physicalType: VARCHAR, logicalType: string, required: true, description: "Both.",
         customProperties: [{property: role, value: attribute},
                            {property: derivedBy, value: {concat: [reporting_area, condition]}}]}
      - name: status
        physicalType: VARCHAR
        logicalType: string
        required: true
        description: "Why."
        customProperties:
          - {property: role, value: attribute}
          - property: derivedBy
            value:
              cases:
                - {when: {column: cases, filled: true}, then: "the publisher's figure"}
                - {when: {column: condition, blank: true}, then: no condition}
                - {when: {column: condition, equals: X}, then: code X}
                - {when: {column: rate_per_100k, below: {sourceContract: unreliableRule.threshold}}, then: small}
              otherwise: other
      - name: is_x
        physicalType: BOOLEAN
        logicalType: boolean
        required: true
        description: "X."
        customProperties:
          - {property: role, value: attribute}
          - {property: derivedBy, value: {cases: [{when: {column: cases, filled: false}, then: true}], otherwise: false}}
      - name: title
        physicalType: VARCHAR
        logicalType: string
        required: true
        description: "The catalog's title."
        customProperties:
          - {property: role, value: attribute}
          - {property: derivedBy, value: {value: {catalog: title}}}
      - name: place_key
        physicalType: VARCHAR
        logicalType: string
        required: true
        relationships: [{to: dim_place.odcs.yaml#/schema/dim_place/properties/place_key}]
        description: "A key."
        customProperties:
          - {property: role, value: dimension}
          - property: derivedBy
            value:
              cases: [{when: {column: year, below: 2000}, then: {concat: [{text: OLD-}, reporting_area]}}]
              otherwise: {concat: [{text: K-}, reporting_area, {text: "-"}, condition]}
customProperties:
  - {property: unreliableRule, value: {kind: none, description: "None of its own (toy)."}}
"""


def _toy_mart(tmp_path: Path, text: str = TOY_MART, threshold: str = "20", declared: str = "") -> Path:
    contract = CONTRACT.replace(
        '{kind: none, description: "None stated (toy)."}',
        f'{{kind: publisher_suppressed, threshold: {threshold}, description: "Toy."}}',
    ).replace("customProperties:\n", "customProperties:\n" + declared, 1)
    root = write_registry(tmp_path / "reg", contract=contract)
    (root / tg.MODEL_CONTRACTS).mkdir(parents=True)
    (root / tg.MODEL_CONTRACTS / "fct_toy.odcs.yaml").write_text(text, encoding="utf-8")
    return root


def test_a_mart_with_a_source_is_generated_whole_from_its_contract(tmp_path: Path) -> None:
    files = tg.generate(load_registry(_toy_mart(tmp_path)))
    sql = files[tg.MODELS_DIR / "marts" / "fct_toy.sql"]
    assert sql.startswith("-- " + tg.HEADER.format(src="contracts/models/fct_toy.odcs.yaml"))
    assert '"reporting_area" as "place"' in sql and '"year" as "year"' in sql
    assert '"reporting_area" || "condition" as "place_year"' in sql
    assert (
        "case when \"cases\" is not null then 'the publisher''s figure'"
        " when nullif(trim(cast(\"condition\" as varchar)), '') is null then 'no condition'"
        " when trim(cast(\"condition\" as varchar)) = 'X' then 'code X'"
        " when \"rate_per_100k\" < 20 then 'small' else 'other' end as \"status\""
    ) in sql
    assert 'case when "cases" is null then true else false end as "is_x"' in sql
    assert "'Toy notifiable condition cases by state and year' as \"title\"" in sql
    assert (
        'case when "year" < 2000 then \'OLD-\' || "reporting_area"'
        ' else \'K-\' || "reporting_area" || \'-\' || "condition" end as "place_key"'
    ) in sql
    assert "from {{ ref('int_toy_cases') }}\n)" in sql
    # A derived place_key is kept only where dim_place has it.
    assert sql.rstrip().endswith('on dim."place_key" = facts."place_key"')
    model = yaml.safe_load(files[tg.MODELS_DIR / "marts" / "fct_toy.yml"])["models"][0]
    tests = model["data_tests"]
    assert tests[0]["dbt_expectations.expect_table_row_count_to_equal_other_table"]["arguments"] == {
        "compare_model": "ref('int_toy_cases')"
    }
    assert tests[1]["one_row_per_key"] == {
        "name": "fct_toy_candidate_key_holds",
        "arguments": {"columns": ["place", "year"]},
        "config": {"severity": "warn"},
    }
    # A mart whose place declares a level warns when one place is read at two levels (#462).
    assert tests[2]["one_level_per_place"] == {
        "name": "fct_toy_one_level_per_place",
        "arguments": {"place": "place", "level": "place"},
        "config": {"severity": "warn"},
    }
    status = next(c for c in model["columns"] if c["name"] == "status")
    assert status["data_tests"][-1]["accepted_values"]["arguments"] == {
        "values": ["'the publisher''s figure'", "'no condition'", "'code X'", "'small'", "'other'"],
        "quote": False,
    }
    is_x = next(c for c in model["columns"] if c["name"] == "is_x")
    assert "accepted_values" not in str(is_x.get("data_tests"))
    assert model["meta"]["conformed_dimensions"] == {
        "place": {"column": "place", "keyedBy": "name", "level": "place"},
        "condition": {"none": "Toy reason."},
        "time": {"column": "year", "grain": "year"},
    }
    # A derived column's lineage is its derivation, never a source field named after itself (#401's review).
    place_key = next(c for c in model["columns"] if c["name"] == "place_key")
    assert place_key["meta"]["source_field"] is None and "concat" in str(place_key["meta"]["derived_by"])
    place = next(c for c in model["columns"] if c["name"] == "place")
    assert place["meta"]["source_field"] == "reporting_area" and "derived_by" not in place["meta"]
    # A hand-written model (no source) gets its schema only.
    assert tg.MODELS_DIR / "reference" / "mmwr_calendar.sql" not in tg.generate(load_registry(REPO))


def test_a_threshold_from_the_source_contract_follows_it(tmp_path: Path) -> None:
    sql = tg.generate(load_registry(_toy_mart(tmp_path, threshold="7.5")))[
        tg.MODELS_DIR / "marts" / "fct_toy.sql"
    ]
    assert '"rate_per_100k" < 7.5 then' in sql


def test_equals_trims_the_column_when_the_fact_it_reads_is_text(tmp_path: Path) -> None:
    # The same trimmed comparison whether the contract writes the text or reads it from a declared fact
    # (#346's review): a published 'X ' matches either way.
    text = TOY_MART.replace("{column: condition, equals: X}", "{column: condition, equals: {catalog: title}}")
    sql = tg.generate(load_registry(_toy_mart(tmp_path, text)))[tg.MODELS_DIR / "marts" / "fct_toy.sql"]
    assert (
        "when trim(cast(\"condition\" as varchar)) = 'Toy notifiable condition cases by state and year'"
        in sql
    )


def test_all_and_matches_conditions(tmp_path: Path) -> None:
    # Two tests on one row (an empty count with a flag) and a code shape, as the status columns of the generated
    # facts need them; a lone or empty all is refused.
    text = TOY_MART.replace(
        "{when: {column: condition, blank: true}, then: no condition}",
        "{when: {all: [{column: cases, filled: false}, {column: condition, matches: '[A-Z]{2}'}]}, then: no condition}",
    )
    sql = tg.generate(load_registry(_toy_mart(tmp_path / "ok", text)))[
        tg.MODELS_DIR / "marts" / "fct_toy.sql"
    ]
    assert (
        "when (\"cases\" is null and regexp_full_match(cast(\"condition\" as varchar), '[A-Z]{2}')) then 'no condition'"
    ) in sql
    lone = TOY_MART.replace(
        "{when: {column: condition, blank: true}, then: no condition}",
        "{when: {all: [{column: cases, filled: false}]}, then: no condition}",
    )
    with pytest.raises(ValueError, match="lists two or more conditions"):
        tg.generate(load_registry(_toy_mart(tmp_path / "lone", lone)))
    # An all mixed with a test of its own, or a matches that isn't text, is refused with its own message (#420's
    # review), never as an unknown test.
    mixed = TOY_MART.replace(
        "{when: {column: condition, blank: true}, then: no condition}",
        "{when: {column: cases, all: [{column: cases, filled: false}, {column: condition, blank: true}]}, then: x}",
    )
    with pytest.raises(ValueError, match="all stands alone"):
        tg.generate(load_registry(_toy_mart(tmp_path / "mixed", mixed)))
    number = TOY_MART.replace("{column: condition, equals: X}", "{column: condition, matches: 12345}")
    with pytest.raises(ValueError, match="gives its regular expression as text"):
        tg.generate(load_registry(_toy_mart(tmp_path / "number", number)))


def test_one_of_matches_a_listed_value_trimmed_and_refuses_anything_but_text(tmp_path: Path) -> None:
    # A row is one of the values a publisher's footnote lists (TB's footnote 1, #462), compared trimmed like
    # equals; a oneOf branch shows the column is filled, and an empty or non-text list is refused.
    text = TOY_MART.replace("{column: condition, equals: X}", '{column: condition, oneOf: [X, "Y\'Z"]}')
    sql = tg.generate(load_registry(_toy_mart(tmp_path / "ok", text)))[
        tg.MODELS_DIR / "marts" / "fct_toy.sql"
    ]
    assert "when trim(cast(\"condition\" as varchar)) in ('X', 'Y''Z') then" in sql
    for bad in ("[]", "[1, 2]", "X"):
        broken = TOY_MART.replace("{column: condition, equals: X}", f"{{column: condition, oneOf: {bad}}}")
        with pytest.raises(ValueError, match="oneOf lists the text values"):
            tg.generate(load_registry(_toy_mart(tmp_path / f"bad{len(bad)}", broken)))


def test_one_of_reads_a_list_the_source_contract_declares(tmp_path: Path) -> None:
    # A publisher's list is written once, in the source contract, and the mart reads it there (#592).
    text = TOY_MART.replace(
        "{column: condition, equals: X}", "{column: condition, oneOf: {sourceContract: footnote.areas}}"
    )
    declared = '  - {property: footnote, value: {areas: [X, "Y\'Z"]}}\n'
    sql = tg.generate(load_registry(_toy_mart(tmp_path / "ok", text, declared=declared)))[
        tg.MODELS_DIR / "marts" / "fct_toy.sql"
    ]
    assert "when trim(cast(\"condition\" as varchar)) in ('X', 'Y''Z') then" in sql
    lists = [f"  - {{property: footnote, value: {{areas: {v}}}}}\n" for v in ("[]", "[1]", "X")]
    for number, bad in enumerate(["", *lists]):
        with pytest.raises(ValueError, match="non-empty list of texts the source contract declares"):
            tg.generate(load_registry(_toy_mart(tmp_path / f"bad{number}", text, declared=bad)))


PRINTED_UNDER = "{property: printedUnder, value: {heading: condition, orderBy: year, within: [condition]}}"


def test_printed_under_reads_the_nearest_heading_row_before_each_row(tmp_path: Path) -> None:
    # NNDSS prints each state under its census division and each territory under US TERRITORIES (#462): the
    # heading a row is under is the nearest row at or before it, in the declared order and within one printed
    # table, whose heading column is filled, read as a key.
    contract = CONTRACT.replace(
        "{property: sourceField, value: states}]",
        "{property: sourceField, value: states}, " + PRINTED_UNDER + "]",
    )
    reg = load_registry(write_registry(tmp_path, contract=contract))
    col = reg.get("toy_cases").contract.column("reporting_area")
    assert col.printed_under == PrintedUnder("condition", "year", ("condition",))
    sql = tg.intermediate_sql(reg.get("toy_cases"))
    assert (
        'last_value(nullif(regexp_replace(upper(trim(regexp_replace(CAST("condition" AS VARCHAR)'
    ) in sql and (
        'ignore nulls) over (partition by "condition" order by "year" rows between unbounded preceding and '
        'current row) AS "reporting_area_printed_under"'
    ) in sql


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("{heading: condition, orderBy: year}", "holds exactly heading, orderBy and within"),
        ("{heading: condition, orderBy: year, within: []}", "lists the columns one printed table is within"),
        ("{heading: nowhere, orderBy: year, within: [condition]}", "names nowhere, which is not a column"),
    ],
)
def test_printed_under_is_refused_unless_it_names_columns_of_the_contract(
    tmp_path: Path, value: str, message: str
) -> None:
    contract = CONTRACT.replace(
        "{property: sourceField, value: states}]",
        "{property: sourceField, value: states}, {property: printedUnder, value: " + value + "}]",
    )
    with pytest.raises(RegistryError, match=message):
        load_registry(write_registry(tmp_path, contract=contract))


@pytest.mark.parametrize(
    "value",
    [
        "{heading: reporting_area, orderBy: year, within: [condition]}",
        "{heading: year, orderBy: condition, within: [condition]}",
        "{heading: condition, orderBy: year, within: [condition, year]}",
    ],
)
def test_printed_under_is_refused_when_it_would_read_no_heading(tmp_path: Path, value: str) -> None:
    # A row as its own heading, a heading that isn't a printed label, or a table split by its own row order (every
    # row alone, so every heading empty) is refused when the model is generated, never built (#563's review).
    contract = CONTRACT.replace(
        "{property: sourceField, value: states}]",
        "{property: sourceField, value: states}, {property: printedUnder, value: " + value + "}]",
    )
    reg = load_registry(write_registry(tmp_path, contract=contract))
    with pytest.raises(
        ValueError, match="heading is another text .VARCHAR. column, and its orderBy column isn't in within"
    ):
        tg.intermediate_sql(reg.get("toy_cases"))


@pytest.mark.parametrize(
    "value",
    [
        "[]",
        "{condition: X}",
        "[{}]",
        "[{year: 2023}]",
        "[{condition: X}, {condition: X}]",
        "[{condition: true}]",
        "[{condition: 12}]",
    ],
)
def test_printed_unders_out_of_order_is_refused_unless_it_lists_tables_of_within(
    tmp_path: Path, value: str
) -> None:
    contract = CONTRACT.replace(
        "{property: sourceField, value: states}]",
        "{property: sourceField, value: states}, {property: printedUnder, value: {heading: condition, "
        "orderBy: year, within: [condition], outOfOrder: " + value + "}}]",
    )
    with pytest.raises(RegistryError, match="outOfOrder"):
        load_registry(write_registry(tmp_path, contract=contract))


def test_printed_under_belongs_on_a_text_dimension(tmp_path: Path) -> None:
    contract = CONTRACT.replace(
        "{property: sourceField, value: m2}]", "{property: sourceField, value: m2}, " + PRINTED_UNDER + "]"
    )
    with pytest.raises(RegistryError, match="printedUnder belongs on a text"):
        load_registry(write_registry(tmp_path, contract=contract))


def test_the_nndss_year_model_carries_the_heading_each_area_is_printed_under() -> None:
    # The yearly NNDSS fact keys its place level on the heading too, so the period model carries it.
    files = tg.generate(load_registry(REPO))
    sql = files[tg.MODELS_DIR / "intermediate" / "int_cdc_nndss_weekly_by_mmwr_year.sql"]
    # The heading of the last week as printed, empty included (arg_max would skip to an earlier week's heading).
    assert 'arg_max_null("states_printed_under", _ord) as "reporting_area_printed_under"' in sql
    # Read from the next year's row only where the year's own tables have none (#433).
    assert 'else cur."reporting_area_printed_under" end as "reporting_area_printed_under",' in sql


@pytest.mark.parametrize(
    "when",
    [
        "{all: [{column: cases, filled: true}, {column: condition, blank: true}]}",
        "{column: cases, matches: '[0-9]+'}",
    ],
)
def test_a_concat_reads_a_column_an_all_or_matches_branch_has_shown_is_filled(
    tmp_path: Path, when: str
) -> None:
    # Every part of an all holds in its branch, and a column that matches a pattern is not null, so a concat there
    # may read it (#420's merge with main); `matches` compares the value untrimmed, as the concat writes it.
    text = TOY_MART.replace(
        "{when: {column: condition, blank: true}, then: no condition}",
        f"{{when: {when}, then: {{concat: [{{text: 'n='}}, cases]}}}}",
    )
    sql = tg.generate(load_registry(_toy_mart(tmp_path, text)))[tg.MODELS_DIR / "marts" / "fct_toy.sql"]
    assert "then 'n=' || \"cases\"" in sql


@pytest.mark.parametrize(("test", "sign"), [("below", "<"), ("atMost", "<=")])
def test_a_cut_point_is_compiled_strict_for_below_and_inclusive_for_at_most(
    tmp_path: Path, test: str, sign: str
) -> None:
    text = TOY_MART.replace("below: {sourceContract: unreliableRule.threshold}", f"{test}: 50")
    sql = tg.generate(load_registry(_toy_mart(tmp_path, text)))[tg.MODELS_DIR / "marts" / "fct_toy.sql"]
    assert f"when \"rate_per_100k\" {sign} 50 then 'small'" in sql


def test_cases_whose_branches_all_give_one_value_compile_to_that_value(tmp_path: Path) -> None:
    # A constant written as cases reads the column for nothing (#346's review): it compiles to the value alone.
    text = TOY_MART.replace(
        "{cases: [{when: {column: cases, filled: false}, then: true}], otherwise: false}",
        "{cases: [{when: {column: cases, filled: false}, then: true}], otherwise: true}",
    )
    sql = tg.generate(load_registry(_toy_mart(tmp_path, text)))[tg.MODELS_DIR / "marts" / "fct_toy.sql"]
    assert '  true as "is_x"' in sql and 'case when "cases" is null' not in sql


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("unreliableRule.threshold", "unreliableRule.cutoff", "declares no single unreliableRule.cutoff"),
        ("{column: condition, equals: X}", "{column: condition}", "names its column and one test"),
        ("{column: condition, equals: X}", "{column: condition, equals: X, below: 3}", "one test"),
        ("{column: condition, equals: X}", "{column: condition, like: X}", "unknown derivedBy test"),
        ("{column: condition, blank: true}", "{column: condition, blank: false}", "unknown derivedBy test"),
        ("{column: cases, filled: true}", "{column: cases, filled: yes please}", "unknown derivedBy test"),
        ("then: code X", "then: [code, X]", "must be text, a number"),
        (
            "{concat: [reporting_area, condition]}",
            "{join: [reporting_area, condition]}",
            "declares value, concat",
        ),
        ("{catalog: title}", "{catalog: gbd}", "declares no single gbd"),
        ("{catalog: title}", "{catalog: years}", "declares no single years"),
        ("{text: OLD-}", "{words: OLD-}", "a concat part is a column name"),
        ('{none: "Toy reason."}', "{none: ' '}", "gives its reason, alone"),
        ('{none: "Toy reason."}', '{none: "Toy.", column: place}', "gives its reason, alone"),
        ("time: {column: year, grain: year}", "time: {column: nope, grain: year}", "names a column the mart"),
        ("\n          time: {column: year, grain: year}\n", "\n", "declares time as"),
        (
            "time: {column: year, grain: year}\n",
            "time: {column: year, grain: year}\n          season: {column: year}\n",
            "has no dimension 'season'",
        ),
        # How a dimension keys is checked, not only that its column exists (#401's review).
        ("keyedBy: name, level", "keyedBy: whatever, level", "keyedBy is one of key, name, label"),
        (
            "{column: place, keyedBy: name, level: place}",
            "{column: place, level: place}",
            "declares column and",
        ),
        ("level: place}", "level: place_kind}", "level names a column the mart doesn't have"),
        ("level: place}", "levle: place}", "declares column and keyedBy"),
        ("time: {column: year, grain: year}", "time: {column: year}", "declares column and grain"),
        ("time: {column: year, grain: year}", "time: {column: year, grain: ' '}", "grain is named in words"),
        # A concat reads only columns the source requires: `||` would give null, failing not-null at build time.
        (
            "{concat: [reporting_area, condition]}",
            "{concat: [reporting_area, cases]}",
            "has shown is filled: 'cases'",
        ),
        (
            "{concat: [reporting_area, condition]}",
            "{concat: [reporting_area, nope]}",
            "has shown is filled: 'nope'",
        ),
    ],
)
def test_a_bad_derivation_is_refused_by_name(tmp_path: Path, old: str, new: str, message: str) -> None:
    assert old in TOY_MART
    with pytest.raises(ValueError, match=message):
        tg.generate(load_registry(_toy_mart(tmp_path, TOY_MART.replace(old, new))))


def test_a_running_total_metric_gets_a_period_model_from_the_semantic_model() -> None:
    """NNDSS's annual_cases (cumulative_latest by mmwr_week, restated_by the prior-year column) becomes
    int_cdc_nndss_weekly_by_mmwr_year: one row per area, label and year, read from the declarations only."""
    reg = load_registry(REPO)
    ds = reg.get("cdc_nndss_weekly")
    assert tg.period_model_names(ds) == ["int_cdc_nndss_weekly_by_mmwr_year"]
    files = tg.period_models(ds)
    sql = files[tg.INTERMEDIATE_DIR / "int_cdc_nndss_weekly_by_mmwr_year.sql"]
    model = yaml.safe_load(files[tg.INTERMEDIATE_DIR / "int_cdc_nndss_weekly_by_mmwr_year.yml"])["models"][0]
    names = [c["name"] for c in model["columns"]]
    assert model["meta"]["primary_key"] == ["reporting_area_key", "condition_key", "mmwr_year"]
    for col in ("cases_year_to_date", "cases_year_to_date_mmwr_week", "table_last_mmwr_week", "period_complete",
                "value_kind", "cases_prior_year_to_date", "cases_prior_year_to_date_kind", "period_start",
                "calendar_last_mmwr_week", "cases_year_to_date_not_reported"):  # fmt: skip
        assert col in names
    # The declared grains (year of weeks) bring in the MMWR calendar; the restating measure is the next year's.
    assert "ref('mmwr_calendar')" in sql and '"year" - 1 as p' in sql
    # Nothing about the source is written in the generator: its columns come from the contract and semantic model.
    assert "'-'" not in sql and "'year_end'" in sql
    # Every read takes one fixed order (week, then the whole row), never the engine's choice on a tie (#346's review).
    assert 'order by "week", i) as _ord' in sql and 'arg_max("m3", "week")' not in sql
    # The flag is read from the row the number is from, or the last row where no week has a number.
    assert (
        'case when count("m3") > 0 then arg_max("m3_flag_meaning", _ord) filter (where "m3" is not null)'
        ' else arg_max("m3_flag_meaning", _ord) end'
    ) in sql
    # Two rows of one group at one week are counted before the group is read, and that count is what is tested.
    rows_per = next(c for c in model["columns"] if c["name"] == "rows_per_mmwr_week")
    assert rows_per["data_tests"][0]["accepted_values"]["arguments"] == {"values": [1], "quote": False}
    assert "data_tests" not in model
    # A restatement read at an earlier week than this year's table reaches is partial, a 52-week year after a
    # 53-week one included (the codebook doesn't say its prior-year column covers week 53); a group next year's
    # table has no row for is named apart from one with a row and no number.
    assert "when nxt.\"cases_prior_year_to_date_mmwr_week\" < tbl.table_last then 'partial'" in sql
    assert "ncal" not in sql and "when nxt.p is null then 'no_matching_row'" in sql
    kinds = {c["name"]: c.get("data_tests") for c in model["columns"]}
    assert kinds["value_kind"][0]["accepted_values"]["arguments"]["values"] == [
        "year_end", "running_total", "incomplete", "not_published", "only_in_next_year_table"
    ]  # fmt: skip
    # A group only the next year's table prints keeps a row (#433), and the condition is matched on the label key
    # (#435), never loosened.
    assert "union select" in sql and 'CAST("label" AS VARCHAR)' in sql
    assert kinds["cases_prior_year_to_date_kind"][0]["accepted_values"]["arguments"]["values"] == list(
        tg.RESTATED_KINDS
    )
    assert tg.period_lineage(ds)["int_cdc_nndss_weekly_by_mmwr_year"]["condition_key"] == "label"


def test_a_period_model_without_calendar_grains_reads_completeness_from_the_next_period(
    tmp_path: Path,
) -> None:
    semantic = """\
dataset: toy_cases
version: 0.1.0
dimensions:
  - {name: state, column: reporting_area, type: categorical, non_additive: false, description: Area}
  - {name: year, column: year, type: time, non_additive: false, description: Year}
  - {name: week, column: rate_per_100k, type: time, non_additive: true, non_additive_reason: within the year,
     description: Week}
  - {name: condition, column: condition, type: categorical, non_additive: true, non_additive_reason: differ,
     description: Condition}
measures:
  - {name: ytd, column: cases, kind: running_count, unit: "1", description: so far}
metrics:
  - {name: annual, description: Year, measure: ytd, aggregation: cumulative_latest, order_by: week,
     exclude_total_rows: true}
"""
    reg = load_registry(write_registry(tmp_path / "reg", semantic=semantic))
    ds = reg.get("toy_cases")
    files = tg.period_models(ds)
    sql = files[tg.INTERMEDIATE_DIR / "int_toy_cases_by_year.sql"]
    assert "mmwr_calendar" not in sql and "nx.p is not null" in sql and "'period_end'" in sql
    cols = [c["name"] for c in yaml.safe_load(files[tg.INTERMEDIATE_DIR / "int_toy_cases_by_year.yml"])
            ["models"][0]["columns"]]  # fmt: skip
    assert "period_start" not in cols and "period_grain" not in cols


def test_a_running_total_flag_without_flag_codes_is_carried_alone(tmp_path: Path) -> None:
    """A flag column with no flagCodes has no meaning or not-reported column in int_<id>, so the period model reads
    the flag alone, never a column that isn't there (#346's review)."""
    semantic = """\
dataset: toy_cases
version: 0.1.0
dimensions:
  - {name: state, column: reporting_area, type: categorical, non_additive: false, description: Area}
  - {name: year, column: year, type: time, non_additive: false, description: Year}
  - {name: week, column: rate_per_100k, type: time, non_additive: true, non_additive_reason: within the year,
     description: Week}
measures:
  - {name: ytd, column: cases, kind: running_count, unit: "1", description: so far}
metrics:
  - {name: annual, description: Year, measure: ytd, aggregation: cumulative_latest, order_by: week,
     exclude_total_rows: true}
"""
    unflagged = FLAGGED.replace(
        "          - {property: flagCodes, value: {'-': no reported cases, U: unavailable}}\n", ""
    )
    no_cases = FLAGGED.replace(
        "          - {property: flagCodes, value: {'-': no reported cases, U: unavailable}}\n",
        "          - {property: flagCodes, value: {'-': no reported cases, U: unavailable}}\n"
        "          - {property: noCasesCode, value: '-', description: The codebook's no reported cases.}\n",
    )
    for contract, has_codes, has_zero in (
        (no_cases, True, True),
        (FLAGGED, True, False),
        (unflagged, False, False),
    ):
        reg = load_registry(
            write_registry(tmp_path / f"{has_codes}{has_zero}", contract=contract, semantic=semantic)
        )
        files = tg.period_models(reg.get("toy_cases"))
        sql = files[tg.INTERMEDIATE_DIR / "int_toy_cases_by_year.sql"]
        cols = [c["name"] for c in yaml.safe_load(files[tg.INTERMEDIATE_DIR / "int_toy_cases_by_year.yml"])
                ["models"][0]["columns"]]  # fmt: skip
        assert '"ytd_flag"' in sql and "ytd_flag" in cols
        assert ('"cases_flag_meaning"' in sql) is has_codes and ("ytd_flag_meaning" in cols) is has_codes
        # The not-reported mark exists only where the contract declares a noCasesCode, and is false wherever a
        # number was published.
        assert ('"cases_flag_not_reported"' in sql) is has_zero and ("ytd_not_reported" in cols) is has_zero
        if has_zero:
            assert (
                'case when count("cases") > 0 then false else arg_max("cases_flag_not_reported", _ord) end'
                in sql
            )


def test_a_cases_branch_may_concat_a_column_its_conditions_show_is_filled(tmp_path: Path) -> None:
    """A concat may read a column the source doesn't require only where the branch's own condition (filled, equals)
    or an earlier failed one (filled: false, blank: true) shows it is filled; anywhere else `||` could give null."""
    own = TOY_MART.replace(
        '{when: {column: cases, filled: true}, then: "the publisher\'s figure"}',
        "{when: {column: cases, filled: true}, then: {concat: [{text: 'n='}, cases]}}",
    )
    sql = tg.generate(load_registry(_toy_mart(tmp_path / "a", own)))[tg.MODELS_DIR / "marts" / "fct_toy.sql"]
    assert 'when "cases" is not null then \'n=\' || "cases"' in sql
    earlier = TOY_MART.replace(
        "{property: derivedBy, value: {cases: [{when: {column: cases, filled: false}, then: true}], otherwise: false}}",
        "{property: derivedBy, value: {cases: [{when: {column: cases, filled: false}, then: none}],"
        " otherwise: {concat: [{text: 'n='}, cases]}}}",
    ).replace("      - name: is_x\n        physicalType: BOOLEAN\n        logicalType: boolean",
              "      - name: is_x\n        physicalType: VARCHAR\n        logicalType: string")  # fmt: skip
    assert earlier != TOY_MART
    tg.generate(load_registry(_toy_mart(tmp_path / "b", earlier)))
    elsewhere = TOY_MART.replace("otherwise: other", "otherwise: {concat: [{text: 'n='}, cases]}")
    with pytest.raises(ValueError, match="has shown is filled: 'cases'"):
        tg.generate(load_registry(_toy_mart(tmp_path / "c", elsewhere)))


def test_a_generated_mart_reads_only_its_sources_models_and_a_declared_calendar(tmp_path: Path) -> None:
    root = _toy_mart(tmp_path, TOY_MART.replace(
        "      - {property: source, value: toy_cases}\n",
        "      - {property: source, value: toy_cases}\n      - {property: sourceModel, value: int_other}\n"))  # fmt: skip
    with pytest.raises(ValueError, match="sourceModel int_other is not a generated model of toy_cases"):
        tg.generate(load_registry(root))
    calendar_read = TOY_MART.replace(
        "customProperties: [{property: role, value: dimension}]}",
        "customProperties: [{property: role, value: dimension}, {property: sourceField, value: calendar.week_end}]}",
        1,
    )
    with pytest.raises(ValueError, match="reads calendar.week_end but declares no calendar"):
        tg.generate(load_registry(_toy_mart(tmp_path / "b", calendar_read)))
    joined = calendar_read.replace(
        "      - {property: source, value: toy_cases}\n",
        "      - {property: source, value: toy_cases}\n"
        "      - {property: calendar, value: {model: mmwr_calendar, joinOn: {week_end: reporting_area}}}\n",
    )
    sql = tg.generate(load_registry(_with_calendar(_toy_mart(tmp_path / "c", joined))))[
        tg.MODELS_DIR / "marts" / "fct_toy.sql"
    ]
    assert '"calendar.week_end" as "year"' in sql
    # A calendar names its reference model and the columns it joins on, or is refused by name (not a KeyError).
    for bad, message in (
        ("{model: mmwr_calendar, joinOn: {week_end: reporting_area}}", "names its reference model"),
        ("{joinOn: {week_end: reporting_area}}", "names its reference model"),
        ("{model: mmwr_calendar}", "names the columns it joins on"),
    ):
        with pytest.raises(ValueError, match=f"fct_toy: a calendar {message}"):
            broken = joined.replace(
                "{model: mmwr_calendar, joinOn: {week_end: reporting_area}}",
                bad
                if bad != "{model: mmwr_calendar, joinOn: {week_end: reporting_area}}"
                else "{model: ' ', joinOn: {}}",
            )
            tg.generate(load_registry(_toy_mart(tmp_path / f"d{len(bad)}", broken)))
    assert (
        'from (select src.*, cal."week_end" as "calendar.week_end" from {{ ref(\'int_toy_cases\') }} as src'
        ' left join {{ ref(\'mmwr_calendar\') }} as cal on cal."week_end" = src."reporting_area") as base'
    ) in sql


def _with_calendar(root: Path) -> Path:
    name = "mmwr_calendar.odcs.yaml"
    (root / tg.MODEL_CONTRACTS / name).write_bytes((REPO / tg.MODEL_CONTRACTS / name).read_bytes())
    return root


def test_a_calendar_join_covers_its_key_or_a_unique_column_and_warns_on_unmatched_rows(
    tmp_path: Path,
) -> None:
    # #432, #467: {mmwr_year: ...} alone matches about 52 weeks a row; a filled week the calendar lacks was silent.
    calendar = "      - {{property: calendar, value: {{model: mmwr_calendar, joinOn: {{{}}}}}}}\n"
    source = "      - {property: source, value: toy_cases}\n"
    short = TOY_MART.replace(source, source + calendar.format("mmwr_year: reporting_area"))
    with pytest.raises(ValueError, match="covers neither mmwr_calendar's primary key"):
        tg.generate(load_registry(_with_calendar(_toy_mart(tmp_path / "a", short))))
    covered = TOY_MART.replace(source, source + calendar.format("week_end: reporting_area"))
    files = tg.generate(load_registry(_with_calendar(_toy_mart(tmp_path / "b", covered))))
    (model,) = yaml.safe_load(files[tg.MODELS_DIR / "marts" / "fct_toy.yml"])["models"]
    (test,) = [t["keys_exist_in"] for t in model["data_tests"] if "keys_exist_in" in t]
    assert test == {
        "name": "fct_toy_weeks_in_mmwr_calendar",
        "arguments": {"to": "ref('mmwr_calendar')", "columns": ["place"], "to_columns": ["week_end"]},
        "config": {"severity": "warn", "where": '"place" is not null'},
    }
    (reference,) = yaml.safe_load(files[tg.MODELS_DIR / "reference" / "mmwr_calendar.yml"])["models"]
    names = [t["one_row_per_key"]["name"] for t in reference["data_tests"]]
    assert {"mmwr_calendar_one_row_per_week_start", "mmwr_calendar_one_row_per_week_end"} <= set(names)
    assert all(rg.structural(n, "one_row_per_key") for n in names)


def test_staged_week_ending_dates_are_checked_against_the_calendar_as_an_error() -> None:
    reg = load_registry(REPO)
    found = [t["keys_exist_in"] for ds in reg for t in tg.week_ending_tests(ds)]
    assert found and all(rg.structural(t["name"], "keys_exist_in") for t in found)
    assert all(t["arguments"]["to_columns"] == ["mmwr_year", "mmwr_week", "week_end"] for t in found)
    assert all("severity" not in t["config"] for t in found)


def test_a_condition_column_written_from_a_declaration_names_a_catalogued_label(tmp_path: Path) -> None:
    # #412: a literal condition that is no label of its source would name nothing in dim_condition.
    literal = TOY_MART.replace(
        'condition: {none: "Toy reason."}', "condition: {column: status, keyedBy: label}"
    )
    root = _toy_mart(tmp_path, literal)
    catalog = root / "catalog" / "toy_cases.yaml"
    doc = yaml.safe_load(catalog.read_text(encoding="utf-8"))
    doc["conditions"] = {"labels": ["Legionellosis"], "source": "Toy codebook."}
    catalog.write_text(yaml.safe_dump(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="condition column status gives .* not a condition label"):
        tg.generate(load_registry(root))


def test_fixed_conditions_with_no_catalog_list_are_checked_against_the_sources_series() -> None:
    # #1194's review: Michigan's catalog lists no labels (its pages name infections only inside section headings).
    reg = load_registry(REPO)
    ds = reg.get("mdhhs_sti_county")
    assert not ds.condition_labels
    path = REPO / tg.MODEL_CONTRACTS / "fct_mdhhs_sti_county.odcs.yaml"
    (mart,) = [c for p, c in tg.model_contracts(REPO) if p.name == path.name]
    tg.check_condition_literals(
        mart, ds
    )  # its four infections pass, and so do its two texts for no infection
    raw = copy.deepcopy(dict(mart.raw))
    (column,) = [c for c in raw["schema"][0]["properties"] if c["name"] == "infection"]
    (derived,) = [p["value"] for p in column["customProperties"] if p["property"] == "derivedBy"]
    (gonorrhea,) = [c for c in derived["cases"] if c["then"] == "Gonorrhea"]
    gonorrhea["then"] = "Gonorrhoea"
    with pytest.raises(
        ValueError, match="'Gonorrhoea', which is not a condition semantic/mdhhs_sti_county names"
    ):
        tg.check_condition_literals(dataclasses.replace(mart, raw=raw), ds)


def test_a_unique_column_outside_the_reference_layer_is_refused(tmp_path: Path) -> None:
    name = "      - {name: place, physicalType: VARCHAR,"
    assert name in FLAG_MART
    root = write_registry(tmp_path / "reg", contract=FLAGGED)
    (root / tg.MODEL_CONTRACTS).mkdir(parents=True)
    text = FLAG_MART.replace(name, name + " unique: true,")
    (root / tg.MODEL_CONTRACTS / "fct_flagged.odcs.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="place is declared unique, which is tested only on a reference"):
        tg.generate(load_registry(root))


def test_dim_gbd_scope_conditions_are_checked_against_dim_condition() -> None:
    files = tg.generate(load_registry(REPO))
    (model,) = yaml.safe_load(files[tg.MODELS_DIR / "marts" / "dim_gbd_scope.yml"])["models"]
    (test,) = [t["keys_exist_in"] for t in model["data_tests"] if "keys_exist_in" in t]
    assert test["arguments"]["to_columns"] == ["dataset", "label"] and "config" not in test
    assert rg.structural(test["name"], "keys_exist_in")


FLAG_MART = """\
apiVersion: v3.2.0
kind: DataContract
id: fct_flagged
name: Fact - flagged toy
version: 0.1.0
status: draft
schema:
  - name: fct_flagged
    physicalName: fct_flagged
    physicalType: table
    logicalType: object
    description: "One row per toy row."
    customProperties:
      - {property: layer, value: marts}
      - {property: source, value: toy_cases}
      - {property: totalRows, value: none}
    properties:
      - {name: place, physicalType: VARCHAR, logicalType: string, required: true, description: "Place.",
         customProperties: [{property: role, value: dimension}, {property: sourceField, value: reporting_area}]}
      - {name: cases, physicalType: BIGINT, logicalType: integer, required: false, description: "Cases.",
         customProperties: [{property: role, value: measure}]}
      - {name: flag, physicalType: VARCHAR, logicalType: string, required: false, description: "The flag.",
         customProperties: [{property: role, value: attribute}, {property: sourceField, value: cases_flag}]}
      - {name: flag_meaning, physicalType: VARCHAR, logicalType: string, required: false, description: "Its meaning.",
         customProperties: [{property: role, value: attribute}, {property: sourceField, value: cases_flag_meaning}]}
customProperties:
  - {property: unreliableRule, value: {kind: none, description: "None of its own (toy)."}}
"""


def test_a_flag_column_and_its_meaning_take_no_fill_rate_test_in_a_mart(tmp_path: Path) -> None:
    # #644: a publisher's flag is empty wherever it flags nothing (CMS's national file: no footnotes), which is a
    # clean release, not a renamed field. A measure beside it is checked once, by int_'s fill-rate rule (#456).
    root = write_registry(tmp_path / "reg", contract=FLAGGED)
    (root / tg.MODEL_CONTRACTS).mkdir(parents=True)
    (root / tg.MODEL_CONTRACTS / "fct_flagged.odcs.yaml").write_text(FLAG_MART, encoding="utf-8")
    reg = load_registry(root)
    contract = next(c for _p, c in tg.model_contracts(root) if c.id == "fct_flagged")
    assert tg.mart_flag_columns(contract, reg) == {"flag", "flag_meaning"}
    model = yaml.safe_load(tg.generate(reg)[tg.MODELS_DIR / "marts" / "fct_flagged.yml"])["models"][0]
    tests = {c["name"]: str(c.get("data_tests")) for c in model["columns"]}
    assert "not_all_empty" not in tests["flag"] and "not_all_empty" not in tests["flag_meaning"]
    assert "not_all_empty" not in tests["cases"]
    assert tg.mart_int_checked(contract, reg) == {"cases"}


def test_mart_flag_columns_reads_a_column_by_its_own_name_and_needs_a_source(tmp_path: Path) -> None:
    root = write_registry(tmp_path / "reg", contract=FLAGGED)
    reg = load_registry(root)
    doc = yaml.safe_load(FLAG_MART)
    props = doc["schema"][0]["properties"]
    # A column with no sourceField reads the source column of its own name.
    props.append(
        {
            "name": "cases_flag",
            "physicalType": "VARCHAR",
            "logicalType": "string",
            "required": False,
            "description": "The flag, by its own name.",
            "customProperties": [{"property": "role", "value": "attribute"}],
        }
    )
    contract = parse_contract(doc, expected_id="fct_flagged")
    assert tg.mart_flag_columns(contract, reg) == {"flag", "flag_meaning", "cases_flag"}
    # A model with no source has no source flags.
    no_source = copy.deepcopy(doc)
    no_source["schema"][0]["customProperties"] = [
        p for p in no_source["schema"][0]["customProperties"] if p["property"] != "source"
    ]
    assert tg.mart_flag_columns(parse_contract(no_source, expected_id="fct_flagged"), reg) == frozenset()
    # An unknown source is refused in the registry's words, naming the dataset.
    typo = copy.deepcopy(doc)
    next(p for p in typo["schema"][0]["customProperties"] if p["property"] == "source")["value"] = "typo_id"
    with pytest.raises(UnknownDataset, match="unknown dataset 'typo_id'"):
        tg.mart_flag_columns(parse_contract(typo, expected_id="fct_flagged"), reg)


def test_a_flag_without_listed_codes_has_no_meaning_column_to_leave_out(tmp_path: Path) -> None:
    # The intermediate model adds <flag>_meaning only for a flag whose codes the contract lists.
    no_codes = FLAGGED.replace(
        "          - {property: flagCodes, value: {'-': no reported cases, U: unavailable}}\n", ""
    )
    assert no_codes != FLAGGED
    reg = load_registry(write_registry(tmp_path / "reg", contract=no_codes))
    contract = parse_contract(yaml.safe_load(FLAG_MART), expected_id="fct_flagged")
    assert tg.mart_flag_columns(contract, reg) == {"flag"}


def test_otherwise_warns_adds_a_warning_that_no_row_takes_the_fallback(tmp_path: Path) -> None:
    # #643: a fallback the publisher's labels should never reach passes the declared-values test, so a new label
    # would pass every test; otherwiseWarns adds a warning (the row is kept with its fallback).
    text = TOY_MART.replace(
        "              otherwise: other\n",
        "              otherwise: other\n              otherwiseWarns: true\n",
    )
    model = yaml.safe_load(
        tg.generate(load_registry(_toy_mart(tmp_path, text)))[tg.MODELS_DIR / "marts" / "fct_toy.yml"]
    )
    status = next(c for c in model["models"][0]["columns"] if c["name"] == "status")
    assert status["data_tests"][-1] == {
        "dbt_expectations.expect_column_values_to_not_be_in_set": {
            "name": "fct_toy_status_never_otherwise",
            "arguments": {"value_set": ["'other'"], "quote_values": False},
            "config": {"severity": "warn"},
        }
    }
    # Without the declaration, a fallback is an ordinary declared value: no warning (most marts' fallbacks are).
    plain = yaml.safe_load(
        tg.generate(load_registry(_toy_mart(tmp_path / "plain")))[tg.MODELS_DIR / "marts" / "fct_toy.yml"]
    )
    assert "never_otherwise" not in str(plain)


_OTHERWISE = "              otherwise: other\n"
_SMALL = "then: small}\n"


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        # Not true: false is refused too, since leaving the key out already means no warning.
        (_OTHERWISE, _OTHERWISE + "              otherwiseWarns: false\n", "otherwiseWarns must be true"),
        (_OTHERWISE, _OTHERWISE + "              otherwiseWarns: often\n", "otherwiseWarns must be true"),
        # A fallback a case also gives: the warning would fire on a declared value.
        (_OTHERWISE, "              otherwise: small\n              otherwiseWarns: true\n", "no case gives"),
        # A fallback that isn't literal text: the test could not name it.
        (
            _OTHERWISE,
            "              otherwise: {concat: [{text: x}, reporting_area]}\n              otherwiseWarns: true\n",
            "literal text in every case",
        ),
        # A case resolved later (here from the source contract) could resolve to the otherwise's text.
        (
            _SMALL,
            "then: {sourceContract: unreliableRule.threshold}}\n",
            "literal text in every case",
        ),
    ],
)
def test_otherwise_warns_is_refused_where_its_warning_could_not_name_an_unexpected_value(
    tmp_path: Path, old: str, new: str, message: str
) -> None:
    text = TOY_MART
    if old == _SMALL:
        text = text.replace(_OTHERWISE, _OTHERWISE + "              otherwiseWarns: true\n")
    assert old in text
    with pytest.raises(ValueError, match=message):
        tg.generate(load_registry(_toy_mart(tmp_path, text.replace(old, new))))


@pytest.mark.parametrize(
    "derived_by",
    [
        "{value: x, otherwiseWarns: true}",
        "{cases: [{when: {column: cases, filled: false}, then: a}], otherwiseWarns: true}",
    ],
)
def test_otherwise_warns_outside_cases_with_an_otherwise_is_a_contract_error_not_a_key_error(
    tmp_path: Path, derived_by: str
) -> None:
    # mart_tests runs before mart_sql has checked the derivation's shape, so the check names the declaration itself.
    old = "{property: derivedBy, value: {cases: [{when: {column: cases, filled: false}, then: true}], otherwise: false}}"
    assert old in TOY_MART
    text = TOY_MART.replace(old, "{property: derivedBy, value: " + derived_by + "}")
    with pytest.raises(ValueError, match="otherwiseWarns goes only on cases with an otherwise"):
        tg.generate(load_registry(_toy_mart(tmp_path, text)))


def test_a_derived_by_that_is_not_a_mapping_is_a_contract_error(tmp_path: Path) -> None:
    old = "{property: derivedBy, value: {cases: [{when: {column: cases, filled: false}, then: true}], otherwise: false}}"
    text = TOY_MART.replace(old, '{property: derivedBy, value: "otherwiseWarns cases"}')
    with pytest.raises(ValueError, match="a derivedBy is a mapping"):
        tg.generate(load_registry(_toy_mart(tmp_path, text)))


def test_a_hand_written_model_writes_its_contract_derived_by_exactly() -> None:
    # A hand-written model's SQL is its own, so a derivedBy its contract declares (fct_arbonet_state_annual's
    # place_level, #754's review) is written there exactly as a generated mart's would be: a change to the
    # declaration that the SQL doesn't follow, or to the SQL that the contract doesn't, fails here, and a change to
    # the contract needs its version bump (make contract-versions).
    checked = 0
    for path, contract in tg.model_contracts(REPO):
        if tg.mart_source(contract) is not None or tg.mart_view(contract) is not None:
            continue
        sql = " ".join((MODELS / tg.model_layer(contract) / f"{contract.id}.sql").read_text().split())
        for prop in tg._mart_properties(contract):
            spec = tg._custom_props(prop).get(tg.DERIVED_BY)
            if spec is None:
                continue
            expr = tg.hand_written_derived_sql(spec)
            assert f"{expr} as {prop['name']}" in sql, f"{path}: {prop['name']} is not its derivedBy"
            checked += 1
    assert checked >= 1


def test_a_hand_written_model_gets_its_derived_by_tests_and_conformed_meta() -> None:
    # The labels test, the otherwise warning and the conformed declaration reach a hand-written mart's schema as a
    # generated mart's (#754's review): a misspelt label or a level naming no column fails, not passes silently.
    files = tg.generate(load_registry(REPO))
    model = yaml.safe_load(files[tg.MODELS_DIR / "marts" / "fct_arbonet_state_annual.yml"])["models"][0]
    level = next(c for c in model["columns"] if c["name"] == "place_level")
    names = [next(iter(t.values()))["name"] for t in level["data_tests"] if isinstance(t, dict)]
    assert "fct_arbonet_state_annual_place_level_declared" in names
    assert "fct_arbonet_state_annual_place_level_never_otherwise" in names
    assert model["meta"]["conformed_dimensions"]["place"] == {
        "column": "place",
        "keyedBy": "name",
        "level": "place_level",
    }


def test_a_new_respnet_period_kind_trips_its_warning() -> None:
    """#434: the declared-values test accepts the CASE's own fallback, so a new period kind (CDC's column label also
    names Year and Month) passed every test. Run the generated mart's expression on one, then the warning's check."""
    files = tg.generate(load_registry(REPO))
    sql = files[tg.MODELS_DIR / "marts" / "fct_cdc_respnet.sql"]
    (case,) = [
        line.strip().rstrip(",") for line in sql.splitlines() if line.strip().endswith('as "period_grain",')
    ]
    db = duckdb.connect()
    db.execute("CREATE TABLE t (date_type VARCHAR)")
    db.executemany("INSERT INTO t VALUES (?)", [("Week Ending Date",), ("Season",), ("Month",)])
    model = yaml.safe_load(files[tg.MODELS_DIR / "marts" / "fct_cdc_respnet.yml"])["models"][0]
    column = next(c for c in model["columns"] if c["name"] == "period_grain")
    (warning,) = [
        spec
        for test in column["data_tests"]
        for spec in test.values()
        if spec["name"] == "fct_cdc_respnet_period_grain_never_otherwise"
    ]
    assert warning["config"] == {"severity": "warn"}
    banned = ", ".join(warning["arguments"]["value_set"])
    caught = db.execute(
        f"SELECT date_type FROM (SELECT date_type, {case} FROM t) WHERE period_grain IN ({banned})"
    )
    assert caught.fetchall() == [("Month",)]


def test_visible_text_drops_only_what_nobody_can_see_from_a_required_text_column() -> None:
    ds = load_registry(REPO).get("cdc_nndss_annual_tables")
    sql = tg._derived_sql({"visibleText": "condition"}, ds)
    assert sql.isascii() and tg._columns_read({"visibleText": "condition"}) == ["condition"]
    printed = "COVID-\u200b19, Total\u00a7 \u200c\u200d\u2060\ufeff"
    got = duckdb.connect().execute(f"SELECT {sql} FROM (SELECT ? AS condition)", [printed]).fetchone()
    assert got == ("COVID-19, Total\u00a7 ",)  # case, footnote marks and ordinary spaces kept
    for column in ("cases_flag", "table_year", "nope"):  # not required, not text, not declared
        with pytest.raises(ValueError, match="names a text column .* declares required"):
            tg._derived_sql({"visibleText": column}, ds)


def test_a_hand_written_derived_by_reads_no_source() -> None:
    for spec in (
        {"visibleText": "condition"},
        {"value": {"catalog": "title"}},
        {"concat": ["place", {"text": "-"}]},
        {
            "cases": [{"when": {"column": "x", "equals": {"sourceContract": "a.b"}}, "then": "y"}],
            "otherwise": "z",
        },
    ):
        with pytest.raises(ValueError, match="literal values only"):
            tg.hand_written_derived_sql(spec)
    assert tg.hand_written_derived_sql({"value": "x"}) == "'x'"


def test_newest_over_marks_each_rows_newest_within_its_columns_and_refuses_what_could_be_empty() -> None:
    # #607: a window that marks a row (is it from its period's newest release?) and removes none. It reads only
    # required columns, so no row's mark is left empty by a null.
    ds = load_registry(REPO).get("cdc_covid_variants")
    spec = {"newestOver": {"column": "release_date", "within": ["region", "week_ending"]}}
    assert tg._derived_sql(spec, ds) == (
        '"release_date" = max("release_date") over (partition by "region", "week_ending")'
    )
    for bad, message in (
        ({"column": "release_date"}, "takes exactly two keys, column and within"),
        ({"column": "release_date", "within": []}, "lists one or more other columns"),
        ({"column": "release_date", "within": ["region", "region"]}, "lists one or more other columns"),
        ({"column": "release_date", "within": ["release_date"]}, "lists one or more other columns"),
        ({"column": "release_date", "within": ["share"]}, "'share' is optional in cdc_covid_variants"),
        (
            {"column": "nope", "within": ["region"]},
            "names 'nope', which the source contract cdc_covid_variants",
        ),
        # A text column sorts by its characters, so its largest value need not be the newest.
        ({"column": "region", "within": ["week_ending"]}, "must be a date, timestamp or number; .* string"),
    ):
        with pytest.raises(ValueError, match=message):
            tg._derived_sql({"newestOver": bad}, ds)
    # A live read fetches only a question's rows, so the window would see only some releases.
    live = tg.live_only(load_registry(REPO))[0]
    with pytest.raises(ValueError, match=f"{live.id} is read live"):
        tg._derived_sql({"newestOver": {"column": "a", "within": ["b"]}}, live)
    # A hand-written model has no one source to read the window over.
    with pytest.raises(ValueError, match="literal values only"):
        tg.hand_written_derived_sql(spec)


def test_newest_over_is_refused_on_a_mart_that_reads_a_period_model() -> None:
    # The window's columns are checked against the source contract, which describes int_<source>, not a period
    # model that renames or drops its columns.
    reg = load_registry(REPO)
    path, contract = next((p, c) for p, c in tg.model_contracts(REPO) if c.id == "fct_cdc_nndss_annual")
    raw = copy.deepcopy(contract.raw)
    raw["schema"][0]["properties"].append(
        {
            "name": "is_newest",
            "physicalType": "BOOLEAN",
            "logicalType": "boolean",
            "customProperties": [
                {"property": "derivedBy", "value": {"newestOver": {"column": "year", "within": ["state"]}}}
            ],
        }
    )
    with pytest.raises(
        ValueError, match="reads int_cdc_nndss_weekly, and this mart reads int_cdc_nndss_weekly_by"
    ):
        tg.mart_sql(dataclasses.replace(contract, raw=raw), str(path), reg)


def test_a_newest_over_on_the_release_matches_the_read_layers_newest_release_cell() -> None:
    # The mart's flag says it marks the release the series tools read, so its within columns must be the cell
    # query.newest_release_sql partitions by: a dimension added to the semantic model, or a change to
    # newest_release_across, fails here until the contract follows.
    reg = load_registry(REPO)
    checked = 0
    for _path, contract in tg.model_contracts(REPO):
        for prop in tg._mart_properties(contract):
            spec = tg._custom_props(prop).get(tg.DERIVED_BY)
            if not isinstance(spec, dict) or tg.NEWEST_OVER not in spec:
                continue
            sem = reg.get(str(tg.mart_source(contract))).semantic
            by = {d.name: d for d in sem.dimensions}
            for metric in (m for m in sem.metrics if m.newest_release):
                if by[str(metric.newest_release)].column != spec[tg.NEWEST_OVER]["column"]:
                    continue
                window = newest_release_sql(metric, sem.dimensions, [])
                cell = re.search(r"PARTITION BY (.*)\)", window)
                assert cell is not None, window
                read_layer = {c.strip().strip('"') for c in cell.group(1).split(",")}
                assert set(spec[tg.NEWEST_OVER]["within"]) == read_layer, (contract.id, metric.name)
                checked += 1
    assert checked, "no newestOver on a semantic model's newest_release column was found"


def test_the_variants_mart_marks_each_periods_newest_release() -> None:
    sql = (REPO / "transform/models/marts/fct_cdc_covid_variants.sql").read_text()
    assert (
        '"release_date" = max("release_date") over (partition by "region", "week_ending", "model_type", '
        '"time_interval") as "is_newest_release_for_period"'
    ) in sql


def test_a_required_column_is_a_test_never_an_enforced_constraint(tmp_path: Path) -> None:
    ds = load_registry(write_registry(tmp_path / "reg")).get("toy_cases")
    columns = yaml.safe_load(tg.staging_yml(ds))["models"][0]["columns"]
    assert not any(c.get("constraints") for c in columns if c["name"] not in PROVENANCE)
    (area,) = [c for c in columns if c["name"] == "reporting_area"]
    assert {"not_null": {"name": "stg_toy_cases_reporting_area_not_null"}} in area["data_tests"]


def test_a_review_test_no_contract_makes_any_more_is_stale_and_removed(tmp_path: Path) -> None:
    orphan = tmp_path / tg.TESTS_DIR / "gone_values_are_read.sql"
    orphan.parent.mkdir(parents=True)
    orphan.write_text(f"-- {tg.HEADER.format(src='contracts/gone.odcs.yaml')}\nselect 1\n")
    (orphan.parent / "hand_written.sql").write_text("select 1\n")
    assert tg.strays(tmp_path, {}) == [tg.TESTS_DIR / "gone_values_are_read.sql"]


def test_a_marts_flag_enum_is_written_from_its_source_and_nothing_else_moves() -> None:
    mart = (
        "schema:\n  - name: fct_x\n    properties:\n"
        "      - name: flag\n        description: Why.  # kept\n        customProperties:\n          - {property: role}\n"
        "      - name: n\n        customProperties: []\n"
    )
    codes = [{"value": "-", "label": "no reported cases"}]
    first = tg.mart_enum_text("fct_x", mart, {"flag": codes})
    written = "        enum:\n        - value: '-'\n          label: no reported cases\n"
    assert first == mart.replace(
        "        customProperties:\n          -", written + "        customProperties:\n          -"
    )
    assert tg.mart_enum_text("fct_x", first, {"flag": codes}) == first  # nothing to change
    renamed = tg.mart_enum_text("fct_x", first, {"flag": [{"value": "U", "label": "unavailable"}]})
    assert renamed == first.replace(
        "'-'\n          label: no reported cases", "U\n          label: unavailable"
    )
    assert tg.mart_enum_text("fct_x", first, {"flag": []}) == mart  # the source has none any more
    with pytest.raises(ValueError, match="write flag as a block"):
        tg.mart_enum_text(
            "fct_x", "schema: [{properties: [{name: flag, customProperties: []}]}]\n", {"flag": codes}
        )


# The marts' flag columns with no enum though their source lists another flag's codes in one: the publisher documents
# no complete list for the flag they carry.
NO_DOCUMENTED_LIST = {("fct_cdc_heptracker", "rate_flag"), ("fct_mdhhs_sti_county", "value_margin_flag")}


def test_every_mart_carries_its_sources_documented_codes() -> None:
    """Every flag column of every mart whose source lists a flag's codes, however the models between rename it."""
    registry = load_registry(REPO)
    without = set()
    for _path, mart in tg.model_contracts(REPO):
        if (source := tg.mart_source(mart)) is None:
            continue
        flags = [
            p for p in tg._mart_properties(registry.get(source).contract) if "flagFor" in tg._custom_props(p)
        ]
        lists = [p["enum"] for p in flags if p.get("enum")]
        for prop in tg._mart_properties(mart) if lists else []:
            if str(prop["name"]).endswith("flag"):
                assert prop.get("enum") is None or prop["enum"] in lists
                if not prop.get("enum"):
                    without.add((mart.id, prop["name"]))
    assert without == NO_DOCUMENTED_LIST


def test_a_mart_reading_a_period_model_takes_each_flags_own_codes() -> None:
    """fct_cdc_nndss_annual reads m3's and m4's flags under the period model's names for them."""
    registry = load_registry(REPO)
    weekly = registry.get("cdc_nndss_weekly")
    lineage = tg.period_lineage(weekly)["int_cdc_nndss_weekly_by_mmwr_year"]
    assert lineage["cases_year_to_date_flag"] == "m3_flag"
    assert lineage["cases_prior_year_to_date_flag"] == "m4_flag"
    annual = next(c for _p, c in tg.model_contracts(REPO) if c.id == "fct_cdc_nndss_annual")
    codes = {str(p["name"]): p.get("enum") for p in tg._mart_properties(weekly.contract)}
    assert tg._mart_enums(annual, registry) == {
        "ytd_cases_flag": codes["m3_flag"], "restated_flag": codes["m4_flag"]
    }  # fmt: skip


@pytest.mark.parametrize("dataset_id", sorted(ds.id for ds in load_registry(REPO)))
def test_a_flags_code_list_and_its_quality_rule_name_the_same_codes(dataset_id: str) -> None:
    """The enum drives the meanings and the unlisted-code report; the invalidValues rule drives the dbt test."""
    for prop in tg._mart_properties(load_registry(REPO).get(dataset_id).contract):
        for rule in prop.get("quality") or [] if prop.get("enum") else []:
            if valid := (rule.get("arguments") or {}).get("validValues"):
                assert {str(v) for v in valid} == {str(v["value"]) for v in prop["enum"]}, prop["name"]


def test_codes_in_enum_and_in_flag_codes_are_read_alike(tmp_path: Path) -> None:
    """Moving a flag's codes to enum changes no reader (#1152): the same codes and meanings, the same dbt columns and
    tests, and a code neither lists is still kept, reported and only ever a warning."""
    listed = "          - {property: flagCodes, value: {'-': no reported cases, U: unavailable}}\n"
    enum = "        enum: [{value: '-', label: no reported cases}, {value: U, label: unavailable}]\n"
    described = "        description: Why the count is empty.\n"
    assert FLAGGED.count(listed) == FLAGGED.count(described) == 1
    moved = FLAGGED.replace(listed, "").replace(described, described + enum)
    seen = []
    for n, contract in enumerate((FLAGGED, moved)):
        ds = load_registry(write_registry(tmp_path / str(n), contract=contract)).get("toy_cases")
        con = duckdb.connect()
        rows = [{**r, "m1_flag": code} for r, code in zip(RECORDS, ["-", "U", "ZZ"], strict=False)]
        write_ndjson(tmp_path / f"{n}.ndjson", rows)
        source = f"read_json('{tmp_path / f'{n}.ndjson'}', format='newline_delimited')"
        report = stage(con, ds.contract, source, table="t", temp=False)
        kept = con.execute("SELECT cases_flag FROM t ORDER BY 1").fetchall()
        seen.append((ds.contract.column("cases_flag").flag_codes, report.unlisted_codes, kept,
                     tg.staging_yml(ds), tg.intermediate_sql(ds), tg.intermediate_yml(ds)))  # fmt: skip
    assert seen[0] == seen[1]
    assert seen[1][1] == {"cases_flag": ("ZZ",)} and ("ZZ",) in seen[1][2]


def test_raw_sources_list_the_xlsx_adapters_number_format_fields() -> None:
    """#517: the https_file adapter writes '<column> (number format)' beside every sheet column of an xlsx source, so
    the raw source contract lists each of them (hard rule 15: every field the load hands on), exactly the ones the
    adapter writes in each xlsx source's synthetic load."""
    from health_data_registry.registry import load_registry
    from health_data_registry.transform_gen import number_format_fields, raw_sources

    root = Path(__file__).resolve().parents[1]
    reg = load_registry(root)
    xlsx = [ds for ds in reg if number_format_fields(ds)]
    assert xlsx, "no xlsx source declared"
    listed = yaml.safe_load(raw_sources(reg))
    columns = {t["name"]: {c["name"] for c in t["columns"]} for s in listed["sources"] for t in s["tables"]}
    for ds in xlsx:
        loads = sorted((root / "tests" / "fixtures" / "transform" / "raw_records" / ds.id).glob("*.ndjson"))
        written = {k for f in loads for line in f.read_text().splitlines() for k in json.loads(line)}
        made = set(number_format_fields(ds))
        assert made == {k for k in written if k.endswith(" (number format)")}, ds.id
        assert made <= columns[ds.id], ds.id


def test_a_source_that_keeps_every_read_keys_on_the_read_date() -> None:
    """Every stored read is kept, so a row is one place or item on one read: a key without the date would fail the
    one-row-per-key test as soon as a second read landed."""
    keyed = [
        ds
        for ds in load_registry(REPO)
        if ds.entry.history is not None
        and ds.entry.history.keep == "every_read"
        and tg.primary_key(ds.contract)
    ]
    assert keyed
    for ds in keyed:
        assert "read_date" in tg.primary_key(ds.contract), ds.id


@functools.cache
def _int_rule_names(yml: str) -> frozenset[str]:
    """The contract rules an int_ model's schema tests: parsed once, not once per column that relies on one."""
    (model,) = load_yaml(yml)["models"]
    return frozenset(t["odcs_check"]["name"] for t in model["data_tests"] if "odcs_check" in t)


def _int_rule_covering(
    reg: Registry, contracts: dict[str, Any], files: dict[Path, str], model: str, column: str
) -> str:
    """The int_ fill-rate test that covers a model's column, following plain copies down to it."""
    if model.startswith("stg_"):
        source, field = model.removeprefix("stg_"), column
    else:
        contract = contracts[model]
        custom = tg._custom_props(next(p for p in tg._mart_properties(contract) if p["name"] == column))
        assert tg.DERIVED_BY not in custom, f"{model}.{column} is derived"
        field = str(custom.get("sourceField") or column)
        sql = files[tg.MODELS_DIR / tg.model_layer(contract) / f"{model}.sql"]
        assert f'"{field}" as "{column}"' in sql, f"{model}.{column} is not a plain copy"
        view = tg.mart_view(contract)
        if view is not None:
            assert "where" not in view, f"{model}.{column}: a subset of rows needs its own check"
            return _int_rule_covering(reg, contracts, files, view["model"], field)
        source = str(tg.mart_source(contract))
        assert tg.mart_input(contract) == f"int_{source}", f"{model} doesn't read int_{source} row for row"
    name = f"{source}_fill_rate_{field}"
    assert name in _int_rule_names(files[tg.INTERMEDIATE_DIR / f"int_{source}.yml"])
    return name


def _expected_empty(reg: Registry, contracts: dict[str, Any], model: str) -> frozenset[str]:
    """A model's columns that take no fill-rate test for a reason other than int_'s rule."""
    if model.startswith("stg_"):
        return frozenset()
    contract = contracts[model]
    view = tg.mart_view(contract)
    if view is None:
        return tg.mart_flag_columns(contract, reg) | tg.mart_may_be_empty(contract, reg)
    mart = contracts[view["model"]]
    return tg.view_flag_columns(contract, mart, reg) | ({tg.PLACE_KEY} & tg.mart_may_be_empty(mart, reg))


def _lost_fill_rate_tests(
    reg: Registry, contracts: dict[str, Any], model: dict[str, Any]
) -> list[tuple[str, str]]:
    """A generated model's columns that could be all empty and take no not_all_empty test of their own."""
    name = model["name"]
    stg = name.startswith("stg_")
    contract = reg.get(name.removeprefix("stg_")).contract if stg else contracts[name]
    tested = {c["name"] for c in model["columns"] if "not_all_empty" in str(c.get("data_tests"))}
    skip = tested | _expected_empty(reg, contracts, name)
    return [
        (name, c.name)
        for c in contract.columns
        if not (c.required or c.may_be_empty or c.flag_for is not None) and c.name not in skip
    ]


def test_every_fill_rate_test_left_to_intermediate_is_covered_by_an_int_rule() -> None:
    # #456: the same all-empty column was reported by staging, int_ and the mart. A column that lost its
    # not_all_empty test must be a plain copy of an int_ column whose fill-rate rule checks it.
    reg = load_registry(REPO)
    files = tg.generate(reg)
    contracts = {c.id: c for _p, c in tg.filled_contracts(reg)[0]}
    lost = [
        pair
        for path, text in files.items()
        if path.suffix == ".yml" and path.is_relative_to(tg.MODELS_DIR) and path != tg.SOURCES_FILE
        for model in load_yaml(text).get("models") or []
        if model["name"] in contracts or model["name"].startswith("stg_")
        for pair in _lost_fill_rate_tests(reg, contracts, model)
    ]
    assert lost
    for model, column in lost:
        _int_rule_covering(reg, contracts, files, model, column)


def test_every_flag_code_staging_accepts_has_a_meaning() -> None:
    # #731: staging warns on a code the contract doesn't list, and every listed code reads as its meaning, so a
    # flag with no meaning is always one that warning names.
    con = duckdb.connect()
    checked = 0
    for ds in load_registry(REPO):
        columns = {c["name"]: c for c in tg._columns(ds.contract, f"stg_{ds.id}")}
        derived = {name: sql for name, _t, sql, _d in tg.derived_columns(ds.contract)}
        for flag in (c for c in ds.contract.columns if c.flag_codes):
            tests = columns[flag.name]["data_tests"]
            (accepted,) = [t["accepted_values"] for t in tests if "accepted_values" in t]
            codes = accepted["arguments"]["values"]
            assert codes and accepted["config"]["severity"] == "warn"
            read = f'SELECT {derived[f"{flag.name}_meaning"]} FROM (SELECT unnest(?) AS "{flag.name}") AS stg'
            assert all(m for (m,) in con.execute(read, [codes]).fetchall()), (ds.id, flag.name)
            checked += 1
    assert checked


@pytest.mark.parametrize(
    ("model", "column"),
    [
        ("marts/fct_cdc_fluvaxview_coverage", "estimate_flag"),
        ("marts/measles_county_read_changes", "previous_outbreak_cases_flag"),
        ("marts/detroit_covid19_weekly", "flags"),
        ("flag/flag_near_zero_running_totals", "ytd_flag"),
    ],
)
def test_a_hand_written_models_flag_column_takes_no_fill_rate_test(model: str, column: str) -> None:
    # #730: a publisher's flag is empty wherever it flags nothing, which is a clean release.
    (doc,) = yaml.safe_load((MODELS / f"{model}.yml").read_text(encoding="utf-8"))["models"]
    (col,) = [c for c in doc["columns"] if c["name"] == column]
    assert "not_all_empty" not in str(col.get("data_tests"))
