"""Live contract test for cdc_atlasplus_sti (CDC NCHHSTP AtlasPlus's data service, gis.cdc.gov).

Fetches AtlasPlus's codebook and one small answer at test time with the project's own guard, writes nothing to
disk, and checks the catalog's and contract's structural facts: every id the nine declared bodies send is in the
codebook under the variable type its place in the body says (ADR 0023 section 5), the six STI indicators carry
the labels the contract's series filter on, and an answer row still holds 16 values that decode, through the
catalog's own codebook_decode step, into every field the contract reads. A refresh asks for every year and takes
about ten minutes, so only one small answer (Michigan, 2023, all groups) is fetched here.
"""

from __future__ import annotations

import json
from typing import Any

import duckdb
import pytest

from health_data_registry.adapters.extensions import resolved
from health_data_registry.fetch import fetch
from health_data_registry.registry import load_registry
from health_data_registry.source_config import DashboardExportConfig
from tests.integration import _live

DS = "cdc_atlasplus_sti"
pytestmark = pytest.mark.network

# The variable type of each segment of a declared body, in the order the catalog lists them: indicator, year,
# geography, race, sex, age group, transmission category (the codebook's vartypes, read 2026-12-12).
SEGMENT_TYPES = ["1", "2", "3", "5", "6", "7", "8"]
# Chlamydia, 2023, Michigan, all races/ethnicities, both sexes, all age groups, all transmission categories.
ONE_CELL = "206,545,5023,551,601,651,801"
# The whole-fetch deadline for that answer: above the catalog's read_timeout_s (130 s), as a refresh allows, since
# AtlasPlus takes 60 to 90 s whatever the body.
ANSWER_TIMEOUT_S = 150.0


def _config() -> DashboardExportConfig:
    cfg = load_registry().get(DS).entry.source.config()
    assert isinstance(cfg, DashboardExportConfig)
    return cfg


@pytest.fixture(scope="module")
def codebook() -> dict[tuple[str, str], str]:
    entry = load_registry().get(DS).entry
    got = fetch(_config().atlasplus.codebook_url, allowed_hosts=frozenset({entry.source.host}),
                timeout=_live.TIMEOUT_S)  # fmt: skip
    return {(str(v["id"]), str(v["vtid"])): str(v["name"]) for v in json.loads(got.content)["varvals"]}


@pytest.fixture(scope="module")
def answer() -> list[list[Any]]:
    entry = load_registry().get(DS).entry
    got = fetch(entry.source.api_url, allowed_hosts=frozenset({entry.source.host}), method="POST",
                body=json.dumps({"VariableIDs": ONE_CELL}).encode(), content_type="application/json; charset=utf-8", max_redirects=0,
                timeout=ANSWER_TIMEOUT_S, read_timeout=float(entry.source.read_timeout_s or 130))  # fmt: skip
    rows = json.loads(got.content)["sourcedata"]
    assert isinstance(rows, list)
    return rows


def _ids(segment: Any) -> list[int]:
    if isinstance(segment, dict):
        return list(range(segment["first"], segment["last"] + 1))
    return list(segment)


def test_every_declared_id_is_in_the_codebook_under_its_own_type(
    codebook: dict[tuple[str, str], str],
) -> None:
    for k, body in enumerate(_config().atlasplus.request.bodies):
        segments = body["VariableIDs"]["id_text"]
        assert len(segments) == len(SEGMENT_TYPES), k
        for seg, vtype in zip(segments, SEGMENT_TYPES, strict=True):
            missing = [i for i in _ids(seg) if (str(i), vtype) not in codebook]
            assert not missing, f"body {k + 1}: ids {missing} are not in the codebook as type {vtype}"


def test_every_declared_year_has_a_four_digit_label(codebook: dict[tuple[str, str], str]) -> None:
    """The contract types year from its label: a label that isn't a year (e.g. '2024 (Provisional)') would leave
    year empty on every row of that year (kept in year_label and warned about), so it is caught here first."""
    for k, body in enumerate(_config().atlasplus.request.bodies):
        for i in _ids(body["VariableIDs"]["id_text"][1]):
            label = codebook[(str(i), "2")]
            assert len(label) == 4 and label.isdigit(), f"body {k + 1}: year id {i} is labelled {label!r}"


def test_the_indicators_carry_the_labels_the_series_filter_on(codebook: dict[tuple[str, str], str]) -> None:
    _cat, con, _sem = _live.load(DS)
    enum = next(p["enum"] for p in _live.properties(con) if p["name"] == "indicator")
    labels = {codebook[(str(i), "1")] for i in (206, 207, 208, 213, 214, 290)}
    assert labels == {e["value"] for e in enum}


def test_an_answer_row_decodes_into_every_contract_field(
    codebook: dict[tuple[str, str], str], answer: list[list[Any]]
) -> None:
    cfg = _config()
    assert answer and all(len(r) == cfg.atlasplus.row_width for r in answer)
    entry = load_registry().get(DS).entry
    [(ext, args)] = resolved(entry.source.extensions, "staging")
    when = "2026-12-12T00:00:00+00:00"
    doc = {"document_url": entry.source.api_url, "document_sha256": "0" * 64, "document_retrieved_at": when}
    fields = ["record_kind", *(f"p{i:02d}" for i in range(16)), "id", "vtid", "name", *doc]
    con = duckdb.connect()
    con.execute("CREATE TABLE raw (" + ", ".join(f'"{f}" VARCHAR' for f in fields) + ")")
    rows = [["sourcedata", *(None if v is None else str(v) for v in r), None, None, None, *doc.values()]
            for r in answer]  # fmt: skip
    rows += [["codebook", *([None] * 16), i, t, n, *doc.values()] for (i, t), n in codebook.items()]
    con.executemany(f"INSERT INTO raw VALUES ({', '.join('?' * len(fields))})", rows)
    step = ext.run(args, "raw", fields)
    cur = con.execute(" ".join(["SELECT * FROM", step.sql]))
    cols = [d[0] for d in cur.description]
    decoded = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    _cat, contract, _sem = _live.load(DS)
    _live.check_structure(contract, decoded, cols)
    assert {(r["indicator"], r["year"], r["geography"]) for r in decoded} == {
        ("Chlamydia", "2023", "Michigan")
    }
    assert all(not str(v).startswith("not in CDC's codebook") for r in decoded for v in r.values())
