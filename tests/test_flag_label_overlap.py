"""flag_label_overlap (#174): an earlier and a later label published for the same place and week are listed for
review, never added together. Synthetic rows only (hard rule 5)."""

from __future__ import annotations

import re

import duckdb

from health_data_registry.registry import load_registry
from health_data_registry.transform_gen import label_overlap_sql


def _run(rows: list[tuple[str, int, int, str, int]]) -> list[tuple[str, str, int, str]]:
    sql = re.sub(r"\{\{ ref\('int_cdc_nndss_weekly'\) \}\}", "nndss", label_overlap_sql(load_registry()))
    sql = "\n".join(line for line in sql.splitlines() if not line.startswith("--"))
    con = duckdb.connect()
    con.execute('CREATE TABLE nndss (states VARCHAR, "year" BIGINT, week BIGINT, label VARCHAR, m3 BIGINT)')
    con.executemany("INSERT INTO nndss VALUES (?, ?, ?, ?, ?)", rows)
    got = con.execute(
        f"SELECT earlier_label, later_label, times_both_published, years FROM ({sql}) ORDER BY 1, 2"
    ).fetchall()  # noqa: S608 - generated test SQL
    return [(str(a), str(b), int(c), str(d)) for a, b, c, d in got]


def test_both_labels_in_one_area_week_are_listed_with_their_years() -> None:
    rows = [
        ("OHIO", 2023, 45, "Varicella morbidity", 4),
        ("OHIO", 2023, 45, "Varicella disease", 4),  # the same count under both labels
        ("OHIO", 2023, 46, "Varicella morbidity", 2),
        ("OHIO", 2023, 46, "Varicella disease", 2),
        ("OHIO", 2024, 1, "Varicella disease", 1),  # the later label alone
    ]
    assert _run(rows) == [("Varicella morbidity", "Varicella disease", 2, "2023")]


def test_labels_in_different_weeks_or_areas_are_not_paired() -> None:
    rows = [
        ("OHIO", 2023, 44, "Varicella morbidity", 4),
        ("OHIO", 2023, 45, "Varicella disease", 4),
        ("IOWA", 2023, 44, "Varicella disease", 1),
    ]
    assert _run(rows) == []
