"""Live contract test for cdc_nors_outbreaks (CDC's National Outbreak Reporting System, data.cdc.gov 5xkq-dg7x).

Socrata leaves an empty field out of a row, so every optional value is read with .get() and an empty one is
skipped, as the contract's own rules skip it.
"""

from __future__ import annotations

import pytest

from tests.integration import _live

DS = "cdc_nors_outbreaks"
pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def live():
    cat, con, sem = _live.load(DS)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    query = "SELECT * WHERE state IN ('Michigan', 'Ohio') AND year = '2023' LIMIT 2000"
    rows = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], {"$query": query}))
    return cat, con, sem, rows, meta


def _group(cat, field: str) -> set[str | None]:
    query = {"$query": f"SELECT {field} GROUP BY {field} LIMIT 1000"}
    return {r.get(field) for r in _live.get_json(cat, _live.with_query(cat["source"]["api_url"], query))}


def test_contract_structure(live):
    _cat, con, _sem, rows, meta = live
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])


def test_the_metadata_still_states_the_facts_the_contract_quotes(live):
    _cat, _con, _sem, _rows, meta = live
    assert meta["license"]["name"] == "Public Domain U.S. Government"
    assert meta["metadata"]["rowLabel"] == "Outbreak"
    described = {c["fieldName"]: " ".join(str(c.get("description") or "").split()) for c in meta["columns"]}
    assert "Multistate" in described["state"]
    assert "separated by a semicolon" in described["etiology"]
    assert "'Confirmed' or 'Suspected'" in described["etiology_status"]
    assert "information on hospitalization is available" in described["info_on_hospitalizations"]
    for field in ("food_vehicle", "ifsac_category", "water_exposure", "animal_type"):
        assert "only" in described[field], field


def test_the_last_update_is_still_the_one_the_caveat_names(live):
    """The catalog's freshness caveat names CDC's last update (2024-12-20) and latest year (2023). When CDC
    publishes a new year this fails, and the caveat, years.end and the contract's open question are updated."""
    cat, _con, _sem, _rows, meta = live
    assert meta["rowsUpdatedAt"] == 1734724660
    latest = max(int(y) for y in _group(cat, "year") if y)
    assert latest == cat["years"]["end"]


def test_every_mode_is_one_the_contract_lists(live):
    cat, con, _sem, _rows, _ = live
    prop = next(p for p in _live.properties(con) if p["name"] == "primary_mode")
    valid = set(prop["quality"][0]["arguments"]["validValues"])
    assert _group(cat, "primary_mode") <= valid


def test_codebook_facts_hold_on_the_rows_read(live):
    _cat, _con, _sem, rows, _ = live
    assert rows
    for r in rows:
        assert int(r["illnesses"]) >= 2, r
        assert 1 <= int(r["month"]) <= 12, r
        et, st = r.get("etiology"), r.get("etiology_status")
        assert (et is None) == (st is None), r
        if et:
            assert et.count(";") == st.count(";"), r
        for n, of in (("hospitalizations", "info_on_hospitalizations"), ("deaths", "info_on_deaths")):
            if r.get(n) is not None and r.get(of) is not None:
                assert int(r[n]) <= int(r[of]), r


def test_michigan_norovirus_illnesses_two_ways(live):
    _cat, con, sem, rows, _ = live
    noro = next(s for s in sem["series"] if s["condition"] == "Norovirus outbreaks")
    labels = set(noro["filters"]["etiology"])
    mine = [r for r in rows if r.get("state") == "Michigan" and r.get("etiology") in labels]
    assert mine, "no Michigan 2023 outbreak in the live rows has a label the norovirus series lists"
    value = _live.duckdb_metric(con, sem, mine, "outbreak_illnesses", {"state": "Michigan", "year": 2023})
    assert value == sum(int(r["illnesses"]) for r in mine)


# The two rules the semantic model's comment states for its pathogen series: a series named for a genus or virus
# takes every label of it; a series named for a species or pathotype takes only that species' own label.
GENUS = {
    "Norovirus outbreaks": "Norovirus",
    "Salmonella outbreaks": "Salmonella",
    "Shigella outbreaks": "Shigella",
    "Campylobacter outbreaks": "Campylobacter",
    "Legionella outbreaks": "Legionella",
    "Cryptosporidium outbreaks": "Cryptosporidium",
    "Giardia outbreaks": "Giardia",
    "Listeria outbreaks": "Listeria",
    "Cyclospora outbreaks": "Cyclospora",
    "Sapovirus outbreaks": "Sapovirus",
    "Rotavirus outbreaks": "Rotavirus",
}
SPECIES = {
    "STEC outbreaks": "Escherichia coli, Shiga toxin-producing",
    "Hepatitis A outbreaks": "Hepatitis A",
    "Clostridium perfringens outbreaks": "Clostridium perfringens",
    "Staphylococcus aureus outbreaks": "Staphylococcus aureus",
    "Bacillus cereus outbreaks": "Bacillus cereus",
}


def _fits(condition: str, etiology: str) -> bool:
    parts = etiology.split(";")
    if condition in GENUS:
        g = GENUS[condition]
        return all(p == g or p.startswith(g + " ") for p in parts)
    return all(p == SPECIES[condition] for p in parts)


@pytest.fixture(scope="module")
def pairs(live):
    cat = live[0]
    query = {
        "$query": "SELECT etiology, serotype_or_genotype, count(*) AS n "
        "GROUP BY etiology, serotype_or_genotype LIMIT 50000"
    }
    got = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], query))
    assert 0 < len(got) < 50000, len(got)
    return {(r.get("etiology"), r.get("serotype_or_genotype")) for r in got}


def test_every_live_label_of_a_pathogen_is_in_its_series(live, pairs):
    """A label CDC first uses in a later load is in no series until it is added: this fails on each one that fits a
    series' rule but is missing from its list, so a pathogen's outbreaks never drop out of its figures unseen."""
    _cat, _con, sem, _rows, _ = live
    labels = {e for e, _ in pairs if e}
    by = {s["condition"]: s for s in sem["series"]}
    assert set(GENUS) | set(SPECIES) == {c for c, s in by.items() if "serotype" not in s["filters"]}
    for condition in [*GENUS, *SPECIES]:
        listed = set(by[condition]["filters"]["etiology"])
        missing = sorted(e for e in labels if _fits(condition, e) and e not in listed)
        assert not missing, (condition, missing)
        assert listed <= {e for e in labels if _fits(condition, e)}, condition


def test_every_live_serotype_form_is_in_its_series(live, pairs):
    """Each serotype series reads its parent's etiologies with every listed serotype the named one, as CDC writes
    it ('Enteritidis;Enteritidis'); this fails on a form CDC first uses in a later load."""
    _cat, _con, sem, _rows, _ = live
    for s in sem["series"]:
        if "serotype" not in s["filters"]:
            continue
        etiologies = set(s["filters"]["etiology"])
        listed = set(s["filters"]["serotype"])
        named = s["filters"]["serotype"][0]
        found = {st for e, st in pairs if e in etiologies and st and all(p == named for p in st.split(";"))}
        assert found <= listed, (s["condition"], sorted(found - listed))
