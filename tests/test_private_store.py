"""The private store (private.py) and how the harvester and the read path use it. Synthetic rows only."""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest

from health_data_registry import doi_harvest, naming, private, research_tags, tools
from health_data_registry.adapters import doi_abstracts as doi
from health_data_registry.fetch import NotInstalled
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import RawFetch
from tests.doi_abstracts_helpers import FakeApis, cr_item, crossref_body, raw, two_pages
from tests.private_store_helpers import a_row

DOI_A, DOI_B = "10.1093/ofid/ofaf695.001", "10.1093/ofid/ofaf695.002"


@pytest.fixture
def reg() -> Registry:
    return load_registry()


# ------------------------------------------------------------------------------------------------ write


def test_write_rows_upserts_projects_and_records_a_manifest(reg: Registry, tmp_path: Path) -> None:
    ds = reg.get("idweek_abstracts")
    assert private.write_rows(tmp_path, ds, "year=2025", [a_row(DOI_A)]) == 1
    folder = private.area(tmp_path, ds.id)
    assert private.private_root(tmp_path).stat().st_mode & 0o777 == 0o700
    assert folder.stat().st_mode & 0o777 == 0o700
    assert (folder / "year=2025.jsonl").stat().st_mode & 0o777 == 0o600
    m = private.read_manifest(folder, "year=2025")
    assert m is not None and m["rows"] == 1 and m["complete"] is False and m["partition"] == "year=2025"
    assert m["contract_version"] == ds.contract.version and m["harvester_version"]
    # A stored row with a column the contract no longer has loses it on the next write.
    path = folder / "year=2025.jsonl"
    stale = json.loads(path.read_text())
    stale["dropped_column"] = "old"
    path.write_text(json.dumps(stale) + "\n")
    assert private.write_rows(tmp_path, ds, "year=2025", [a_row(DOI_B)], complete=True) == 2
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [r["doi"] for r in rows] == [DOI_A, DOI_B] and all("dropped_column" not in r for r in rows)
    assert private.read_manifest(folder, "year=2025")["complete"] is True  # type: ignore[index]
    # A sample upserted onto a full read stays complete; a replace makes it exactly the rows given.
    private.write_rows(tmp_path, ds, "year=2025", [a_row(DOI_A, title="U")])
    assert private.read_manifest(folder, "year=2025")["complete"] is True  # type: ignore[index]
    assert private.write_rows(tmp_path, ds, "year=2025", [a_row(DOI_B)], replace=True) == 1
    assert private.read_manifest(folder, "year=2025")["complete"] is False  # type: ignore[index]
    assert set(private.stored_rows(tmp_path, ds, "year=2025")) == {(DOI_B,)}
    assert private.stored_rows(tmp_path, ds, "year=1999") == {}


def test_a_doi_is_stored_once_across_the_source(reg: Registry, tmp_path: Path) -> None:
    ds = reg.get("idweek_abstracts")
    private.write_rows(tmp_path, ds, "year=2024", [a_row(DOI_A, year=2024)])
    with pytest.raises(private.PrivateRefused) as e:
        private.write_rows(tmp_path, ds, "year=2025", [a_row(DOI_A), a_row(DOI_B)])
    assert e.value.code == "duplicate_key" and "year=2024" in str(e.value) and DOI_A in str(e.value)
    private.write_rows(tmp_path, ds, "year=2024", [a_row(DOI_A, title="again")])  # the same partition is fine
    with pytest.raises(private.PrivateRefused, match="bad_partition|not a partition"):
        private.write_rows(tmp_path, ds, "../x", [a_row(DOI_A)])


def test_raw_responses_stay_in_the_private_area(reg: Registry, tmp_path: Path) -> None:
    ds = reg.get("idweek_abstracts")
    r = raw("https://api.crossref.org/x", b"abstract text inside")
    private.write_raw_private(tmp_path, ds, [r, r])
    stored = private.area(tmp_path, ds.id) / "raw" / r.sha256
    assert stored.read_bytes() == b"abstract text inside" and stored.stat().st_mode & 0o777 == 0o600
    assert not (tmp_path / "raw").exists()
    bad = RawFetch(url=r.url, content=b"other", sha256=r.sha256, retrieved_at=r.retrieved_at)
    with pytest.raises(private.PrivateRefused, match="don't match"):
        private.write_raw_private(tmp_path, ds, [bad])
    stored.chmod(0o600)
    stored.write_bytes(b"abstract text insid")  # cut short on disk: refused on reuse, never trusted
    with pytest.raises(private.PrivateRefused, match="no longer holds the bytes it is named for") as e:
        private.write_raw_private(tmp_path, ds, [r])
    assert e.value.code == "raw_mismatch" and stored.read_bytes() == b"abstract text insid"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_bytes(r.content)
    stored.unlink()
    stored.symlink_to(elsewhere)  # the right bytes behind a link: refused, never followed
    with pytest.raises(private.PrivateRefused, match="is a link to another file") as e:
        private.write_raw_private(tmp_path, ds, [r])
    assert e.value.code == "raw_mismatch" and stored.is_symlink()
    with pytest.raises(private.PrivateRefused):
        private.write_raw_private(tmp_path, next(d for d in reg if d.entry.tier != "private"), [r])


# ------------------------------------------------------------------------------------------------ read


def test_read_rows_reports_completeness_and_version(reg: Registry, tmp_path: Path) -> None:
    ds = reg.get("idweek_abstracts")
    assert private.read_rows(tmp_path, ds) is None
    private.write_rows(tmp_path, ds, "year=2025", [a_row(DOI_A)], complete=True)
    got = private.read_rows(tmp_path, ds)
    assert got is not None and got.origin == "local" and got.complete and got.revision is None
    v1 = got.version
    private.write_rows(tmp_path, ds, "year=2024", [a_row(DOI_B, year=2024)])
    got2 = private.read_rows(tmp_path, ds)
    assert got2 is not None and not got2.complete and got2.version != v1 and len(got2.rows) == 2
    (private.area(tmp_path, ds.id) / "year=2024.manifest.json").unlink()
    got3 = private.read_rows(tmp_path, ds)
    assert got3 is not None and not got3.complete
    assert {m["partition"] for m in got3.manifests} == {"year=2024", "year=2025"}
    assert not private.PrivateRows([], "local").complete


def test_the_hub_read_checks_privacy_pins_and_swaps_the_cache(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ds = reg.get("idweek_abstracts")
    monkeypatch.setenv(naming.OWNER_ENV, "org")
    monkeypatch.setenv(private.HF_TOKEN_ENV, "secret")
    private._hub_read_at.clear()
    files = {
        "year=2025.jsonl": json.dumps(a_row(DOI_A)) + "\n",
        "year=2024.jsonl": json.dumps(a_row(DOI_B)) + "\n",
    }
    asked: list[tuple[str, str]] = []

    def download(repo: str, token: str, local: Path) -> str:
        asked.append((repo, token))
        for name, body in files.items():
            (local / name).write_text(body)
        return "abc123"

    got = private.read_rows(tmp_path, ds, downloader=download)
    assert got is not None and got.origin == "hub" and got.revision == "abc123" and len(got.rows) == 2
    assert asked == [("org/health-data-registry-private-idweek-abstracts", "secret")]
    cache = private.hub_cache(tmp_path, ds.id)
    assert cache.stat().st_mode & 0o777 == 0o700 and cache.parent.stat().st_mode & 0o777 == 0o700
    assert (cache / "year=2025.jsonl").stat().st_mode & 0o777 == 0o600
    # Within the TTL the cache is read again without downloading.
    assert private.read_rows(tmp_path, ds, downloader=download) is not None and len(asked) == 1
    # After it, a file removed upstream is gone here too.
    private._hub_read_at.clear()
    del files["year=2024.jsonl"]
    got2 = private.read_rows(tmp_path, ds, downloader=download)
    assert got2 is not None and [r["doi"] for r in got2.rows] == [DOI_A]
    assert not (cache / "year=2024.jsonl").exists()
    # A failing download keeps nothing half-written and falls back to live links.
    private._hub_read_at.clear()

    def broken(repo: str, token: str, local: Path) -> str:
        (local / "half.jsonl").write_text("{")
        raise OSError("gone")

    assert private.read_rows(tmp_path, ds, downloader=broken) is None
    assert not list(cache.parent.glob(f".{cache.name}.new*"))
    # A hub dataset that isn't private is refused, never read.
    private._hub_read_at.clear()

    def public(repo: str, token: str, local: Path) -> str:
        raise private.PrivateRefused("hub_not_private", "public")

    with pytest.raises(private.PrivateRefused):
        private.read_rows(tmp_path, ds, downloader=public)
    monkeypatch.delenv(private.HF_TOKEN_ENV)
    assert private.read_rows(tmp_path / "other", ds, downloader=download) is None
    private._hub_read_at.clear()


def test_require_private_repo() -> None:
    def api(**info: Any) -> Any:
        return SimpleNamespace(repo_info=lambda repo, repo_type: SimpleNamespace(**info))

    assert private.require_private_repo("o/r", api(private=True, sha="abc")) == "abc"
    assert private.require_private_repo("o/r", api(private=True, sha=None)) is None
    for bad in (api(private=False, sha="abc"), api(sha="abc"), api(private="yes")):
        with pytest.raises(private.PrivateRefused) as e:
            private.require_private_repo("o/r", bad)
        assert e.value.code == "hub_not_private" and "o/r is not a private dataset" in str(e.value)


# ------------------------------------------------------------------------------------------------ harvest


def test_an_enricher_answering_in_another_shape_is_noted_not_fatal(reg: Registry, tmp_path: Path) -> None:
    class Odd(FakeApis):
        def __call__(self, url: str) -> RawFetch:
            if urlsplit(url).hostname == doi.OPENALEX_HOST:
                self.urls.append(url)
                return raw(url, b'{"error": "maintenance"}')
            return super().__call__(url)

    s = doi_harvest.harvest(reg, tmp_path, "idweek", year=2025, get=Odd(two_pages()))
    assert s.rows == 3 and s.skipped[0].startswith("OpenAlex could not be read (OpenAlex answered in a shape")


def test_a_degraded_rerun_keeps_what_the_missing_api_gave_before(reg: Registry, tmp_path: Path) -> None:
    ds = reg.get("idweek_abstracts")
    page = [crossref_body([cr_item(1, abstract=None, license=None)], cursor=None)]
    doi_harvest.harvest(reg, tmp_path, "idweek", year=2025, get=FakeApis(list(page)))
    (before,) = private.read_rows(tmp_path, ds).rows  # type: ignore[union-attr]
    assert before["pubmed_pmid"] == "41000001" and before["abstract_text"] == "Cohort in Kenya"
    assert before["europepmc_source_url"] is not None
    # Europe PMC is down and OpenAlex is skipped: the stored row keeps their values, text and provenance.
    s = doi_harvest.harvest(reg, tmp_path, "idweek", year=2025, enrich=False, get=FakeApis(list(page)))
    assert s.complete
    (after,) = private.read_rows(tmp_path, ds).rows  # type: ignore[union-attr]
    for col in (
        "pubmed_pmid", "pmcid", "abstract_text", "abstract_tier", "abstract_licence", "openalex_source_url",
        "openalex_raw_sha256", "europepmc_source_url", "europepmc_raw_sha256", "condition_tags", "geography_tags",
    ):  # fmt: skip
        assert after[col] == before[col], col
    assert after["metadata_sources"] == "crossref; openalex; europepmc"
    assert after["metadata_terms"] == before["metadata_terms"]
    assert after["geography_tags"] == "kenya"


def test_keep_stored_rules(reg: Registry) -> None:
    cols = doi_harvest.columns(reg.get("idweek_abstracts"))
    new = a_row(DOI_A, title="Antiseptic bathing", abstract_text=None, pubmed_pmid="9")
    old = a_row(
        DOI_A, abstract_text="kenya sepsis", abstract_tier="public", abstract_licence="cc-by", pubmed_pmid="1",
        pmcid="PMC1", metadata_sources="crossref; europepmc", europepmc_source_url="https://www.ebi.ac.uk/x",
        europepmc_raw_sha256="1" * 64, europepmc_retrieved_at="t",
    )  # fmt: skip
    assert doi_harvest.keep_stored(new, None, missed={"europepmc"}, cols=cols) is new
    assert doi_harvest.keep_stored(new, old, missed=set(), cols=cols) is new
    out = doi_harvest.keep_stored(new, old, missed={"europepmc"}, cols=cols)
    assert out["pubmed_pmid"] == "9" and out["pmcid"] == "PMC1"  # a value the new row has wins
    assert (out["abstract_text"], out["abstract_tier"], out["abstract_licence"]) == (
        "kenya sepsis",
        "public",
        "cc-by",
    )
    assert out["condition_tags"] == "sepsis" and out["geography_tags"] == "kenya"  # tags from the kept text
    assert (
        out["europepmc_source_url"] == "https://www.ebi.ac.uk/x"
        and out["metadata_sources"] == "crossref; europepmc"
    )
    # OpenAlex missed but it gave the old row nothing: not listed as a source.
    only_oa = doi_harvest.keep_stored(new, old, missed={"openalex"}, cols=cols)
    assert only_oa["metadata_sources"] == "crossref" and only_oa.get("openalex_source_url") is None
    # A stored row whose tier is link only keeps its text too: the tier is a fact beside it.
    old_lo = {**old, "abstract_tier": "link_only"}
    kept = doi_harvest.keep_stored(new, old_lo, missed={"europepmc"}, cols=cols)
    assert (kept["abstract_text"], kept["abstract_tier"]) == ("kenya sepsis", "link_only")


def test_a_complete_run_replaces_the_year_and_a_sample_only_upserts(reg: Registry, tmp_path: Path) -> None:
    ds = reg.get("idweek_abstracts")
    doi_harvest.harvest(reg, tmp_path, "idweek", year=2025, enrich=False, get=FakeApis(two_pages()))
    assert {r["doi"] for r in private.read_rows(tmp_path, ds).rows} == {  # type: ignore[union-attr]
        "10.1093/ofid/ofaf695.001", "10.1093/ofid/ofaf695.003", "10.1093/ofid/ofaf695.004",
    }  # fmt: skip
    # A sample run upserts and the year stays marked complete.
    doi_harvest.harvest(
        reg, tmp_path, "idweek", year=2025, max_records=1, enrich=False, get=FakeApis(two_pages())
    )
    got = private.read_rows(tmp_path, ds)
    assert got is not None and len(got.rows) == 3 and got.complete
    # DOI 004 left the supplement (now excluded): a full run removes it.
    sup = ds.entry.source.supplements[-1]
    ds.entry.source.supplements[-1] = sup.model_copy(
        update={"exclude_dois": [*sup.exclude_dois, "10.1093/ofid/ofaf695.004"]}
    )
    try:
        doi_harvest.harvest(reg, tmp_path, "idweek", year=2025, enrich=False, get=FakeApis(two_pages()))
    finally:
        ds.entry.source.supplements[-1] = sup
    assert "10.1093/ofid/ofaf695.004" not in {r["doi"] for r in private.read_rows(tmp_path, ds).rows}  # type: ignore[union-attr]


def test_the_harvest_caps_its_crawl_delay_wait() -> None:
    assert doi_harvest.CRAWL_DELAY_BUDGET_S == 3600.0


def test_sepsis_and_influenza_need_whole_words() -> None:
    def cond(title: str) -> str:
        return research_tags.tag_record(title, None)["condition_tags"]

    assert cond("Chlorhexidine antiseptic bathing to reduce CLABSI") == "clabsi"
    assert cond("Aseptic technique and antisepsis audits") == ""
    assert cond("Septic shock in adults") == cond("Neonatal sepsis") == "sepsis"
    assert cond("Parainfluenza in children") == "" and cond("Influenza vaccine uptake") == "influenza"


def test_everyday_words_are_not_read_as_acronyms() -> None:
    def cond(title: str) -> str:
        return research_tags.tag_record(title, None)["condition_tags"]

    assert cond("State of the art in infection prevention") == ""
    assert cond("Bowel prep before colorectal surgery") == ""
    assert cond("A pep talk for hand hygiene champions") == ""
    assert cond("Tb of storage for the surveillance archive") == ""
    assert cond("Sti and other words") == ""
    # A number before TB is a size; a title set in capitals can't tell an acronym from a word.
    assert cond("Storing 40 TB of NHSN surveillance data") == cond("A 2TB archive") == ""
    assert cond("BOWEL PREP AND SURGICAL SITE INFECTION") == "ssi"
    assert cond("STATE OF THE ART IN HAND HYGIENE") == ""
    assert (
        research_tags.tag_record("TB IN PRISONS", "TB screening reached 80%.")["condition_tags"]
        == "tuberculosis"
    )


def test_acronyms_in_capitals_are_tagged() -> None:
    def cond(title: str) -> str:
        return research_tags.tag_record(title, None)["condition_tags"]

    assert cond("Early ART after diagnosis") == "hiv"
    assert (
        cond("PrEP uptake in clinics")
        == cond("PREP persistence")
        == cond("PEP after exposure")
        == ("hiv_prevention")
    )
    assert (
        cond("TB screening in prisons")
        == cond("Latent TB in contacts")
        == cond("(TB) care")
        == "tuberculosis"
    )
    assert cond("STI testing in emergency departments") == cond("STIs among adolescents") == "stis"


def test_a_search_word_names_an_acronym_tag_in_any_case() -> None:
    assert research_tags.any_case(r"(?-i:\bART\b)") == r"(?:\bART\b)"
    assert research_tags.any_case(r"\bhiv\b") == r"\bhiv\b"
    two = research_tags.any_case(r"(?-i:\bART\b)|(?-i:\bcART\b)")
    assert two == r"(?:\bART\b)|(?:\bcART\b)" and re.fullmatch(two, "cart", re.I)
    for term, tag in (("art", "hiv"), ("prep", "hiv_prevention"), ("Pep", "hiv_prevention"),
                      ("tb", "tuberculosis"), ("sti", "stis"), ("STIs", "stis")):  # fmt: skip
        assert tag in {t for _c, t, _p, _s in research_tags.rules_for(term)}, term


# ------------------------------------------------------------------------------------------------ read path


def test_the_read_path_serves_private_sources_from_their_store(reg: Registry, tmp_path: Path) -> None:
    ds = reg.get("idweek_abstracts")
    lake = tmp_path / "lake"
    eng = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    with pytest.raises(QueryRefused) as e:
        eng.manifest(ds.id)
    assert e.value.code == "private_store_unavailable" and "https://academic.oup.com/ofid" in str(e.value)
    assert eng.provenance(ds.id)["data_from"].startswith("not loaded yet: the source's private store")
    private.write_rows(
        lake, ds, "year=2025",
        [a_row(DOI_A, openalex_source_url="https://api.openalex.org/w", openalex_raw_sha256="2" * 64)],
    )  # fmt: skip
    eng = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    m = eng.manifest(ds.id)
    assert (
        m.origin == "private" and m.partial and m.snapshot_id.startswith("private-") and not m.redistribution
    )
    assert m.source_urls == ["https://api.crossref.org/x", "https://api.openalex.org/w"]
    assert m.raw_sha256 == ["0" * 64, "2" * 64] and m.row_count == 1
    assert m.notes[0].startswith("These rows come from a sample harvest")
    # The contract's data checks ran on the store's rows, and their record is kept, as for a live table.
    assert m.quality["tool"] == "contract-rules" and m.quality["results"]
    out = eng.query_sql(f"SELECT doi, year FROM {ds.id}")
    assert out["rows"] == [[DOI_A, "2025"]] or out["rows"] == [[DOI_A, 2025]]
    assert any("Licence:" in c for c in out["caveats"])
    assert eng.provenance(ds.id)["data_from"].startswith("the source's private store, copy private-")


def _store(reg: Registry, lake: Path, source: str = "idweek_abstracts", n: int = 3) -> Engine:
    ds = reg.get(source)
    rows = [
        a_row(f"10.1093/ofid/ofaf695.{i:03d}", condition_tags="sepsis" if i % 2 else "") for i in range(n)
    ]
    private.write_rows(lake, ds, "year=2025", rows, complete=True)
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def test_a_sum_of_ones_and_count_if_give_the_same_count_on_an_abstract_table(
    reg: Registry, tmp_path: Path
) -> None:
    """One row per DOI: counting rows that match is the same answer either way, so the guard allows both (#166)."""
    eng = _store(reg, tmp_path / "lake", n=5)
    by_count_if = eng.query_sql("SELECT count_if(condition_tags = 'sepsis') AS n FROM idweek_abstracts")
    by_sum = eng.query_sql(
        "SELECT sum(CASE WHEN condition_tags = 'sepsis' THEN 1 ELSE 0 END) AS n FROM idweek_abstracts"
    )
    assert by_count_if["rows"] == by_sum["rows"] == [[2]]


def test_each_caveat_line_is_printed_once_and_names_its_source(reg: Registry, tmp_path: Path) -> None:
    """A private source's notes already carry the catalog's caveats; the answer never repeats them (#166). When an
    answer combines sources, each line says which source it is about, so two conferences' caveats stay apart."""
    lake = tmp_path / "lake"
    eng = _store(reg, lake)
    _store(reg, lake, "shea_abstracts")
    # A query across two sources needs a declared join (#82); declared here to reach the multi-source caveats.
    eng.declared_joins = frozenset({frozenset({"idweek_abstracts", "shea_abstracts"})})
    one = "SELECT doi FROM idweek_abstracts"
    lines = [x.removeprefix("# ") for x in str(tools.query_sql(eng, one)).splitlines() if x.startswith("# ")]
    for caveat in reg.get("idweek_abstracts").entry.caveats:
        assert [x for x in lines if caveat in x] == [f"{private.CAVEAT_NOTE}{caveat}"]
    both = eng.query_sql(f"{one} UNION ALL SELECT doi FROM shea_abstracts")["caveats"]
    for source in ("idweek_abstracts", "shea_abstracts"):
        assert f"{source}: Licence: " in "\n".join(both)  # the licence names its source too (hard rule 10)
        for caveat in reg.get(source).entry.caveats:
            said = [x for x in both if x.endswith(caveat) and x.startswith(f"{source}: ")]
            assert said == [f"{source}: {private.CAVEAT_NOTE}{caveat}"], (caveat, said)
    assert all(x.startswith(("idweek_abstracts: ", "shea_abstracts: ")) for x in both), both


def test_a_caveat_is_kept_unless_a_printed_note_already_says_it(reg: Registry) -> None:
    """Only the notes an answer prints stand in for a catalog caveat: with none printed, every caveat is listed."""
    from health_data_registry.query import _caveats_not_in_notes

    ds = reg.get("idweek_abstracts")
    caveats = list(ds.entry.caveats)
    assert len(caveats) >= 2
    assert _caveats_not_in_notes(ds, []) == caveats
    assert _caveats_not_in_notes(ds, ["Licence: x"]) == caveats
    assert _caveats_not_in_notes(ds, [f"{private.CAVEAT_NOTE}{caveats[0]}"]) == caveats[1:]


class _Counting:
    """A DuckDB connection that counts the statements sent to it."""

    def __init__(self, con: Any) -> None:
        self.con, self.statements = con, 0

    def execute(self, *a: Any, **kw: Any) -> Any:
        self.statements += 1
        return self.con.execute(*a, **kw)

    def executemany(self, sql: str, rows: list[Any]) -> Any:
        self.statements += len(rows)  # DuckDB runs an executemany one row at a time
        return self.con.executemany(sql, rows)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.con, name)


def test_loading_a_private_store_takes_the_same_statements_for_ten_rows_or_a_thousand(
    reg: Registry, tmp_path: Path
) -> None:
    """The first question in a session loads each abstract table into memory; one statement per row made that take
    over a minute for a full conference year (#166). The load is one bulk insert whatever the row count."""
    import duckdb

    from health_data_registry.live import load_live

    ds = reg.get("idweek_abstracts")
    counts = []
    for n in (10, 1000):
        lake = tmp_path / str(n)
        private.write_rows(lake, ds, "year=2025", [a_row(f"10.1093/ofid/ofaf695.{i:04d}") for i in range(n)])
        got = private.read_rows(lake, ds)
        assert got is not None
        records = [{k: (None if v is None else str(v)) for k, v in r.items()} for r in got.rows]
        con: Any = _Counting(duckdb.connect(":memory:"))
        staged = load_live(con, ds, records)
        assert staged.staging.row_count == n
        assert con.execute(f"SELECT count(DISTINCT doi), count(*) FROM {ds.id}").fetchone() == (n, n)
        counts.append(con.statements)
    assert counts[0] == counts[1]


def _raw_after_load(
    monkeypatch: pytest.MonkeyPatch, ds: Any, records: list[dict[str, Any]], chunk: int | None = None
) -> tuple[list[str], list[tuple[Any, ...]], int]:
    """The raw table load_live fills, read before staging, and the statements it took to fill it."""
    import duckdb

    from health_data_registry import live

    seen: dict[str, Any] = {}

    def capture(con: Any, _contract: Any, raw: str, **_kw: Any) -> None:
        cur = con.execute(f"SELECT * FROM {raw}")
        seen["cols"] = [d[0] for d in cur.description]
        seen["rows"] = cur.fetchall()
        seen["statements"] = con.statements

    monkeypatch.setattr(live, "stage_checked", capture)
    if chunk is not None:
        monkeypatch.setattr(live, "LOAD_CHUNK", chunk)
    con: Any = _Counting(duckdb.connect(":memory:"))
    live.load_live(con, ds, records)
    return seen["cols"], seen["rows"], seen["statements"]


def test_the_bulk_load_keeps_each_value_as_sent_and_beside_its_own_row(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hard rule 15 at the load: '' stays '', NULL stays NULL, quotes, commas and accents stay as sent, a field no
    record carries is NULL in every row, and field k of row i sits beside field j of row i, across chunks too."""
    ds = reg.get("idweek_abstracts")
    odd = ["", None, 'it\'s "quoted", [x]', "Sjögren, São Paulo", " 01 "]
    records = [
        {"doi": f"10.1/{i}", "title": odd[i % len(odd)], "conference": None if i % 2 else ""}
        for i in range(7)
    ]
    taken = []
    for chunk in (None, 3):  # one INSERT, then three chunks of up to 3 rows
        cols, rows, statements = _raw_after_load(monkeypatch, ds, records, chunk)
        taken.append(statements)
        got = [dict(zip(cols, r, strict=True)) for r in rows]
        assert [{k: g[k] for k in ("doi", "title", "conference")} for g in got] == records
        absent = [c for c in cols if c not in ("doi", "title", "conference")]
        assert absent and all(g[c] is None for g in got for c in absent)
    assert taken[1] == taken[0] + 2  # 7 rows in chunks of 3: two more INSERTs than one


def test_the_bulk_load_takes_text_or_null_only(reg: Registry) -> None:
    """A VARCHAR list would recast any other value (2 beside 1.5 becomes '2.0'), so load_live refuses it."""
    import duckdb

    from health_data_registry.live import load_live

    ds = reg.get("idweek_abstracts")
    with pytest.raises(ValueError, match="text or NULL"):
        load_live(duckdb.connect(":memory:"), ds, [{"doi": "10.1/a", "year": 2025}])


def test_a_private_table_whose_checks_did_not_all_run_is_refused(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #222, the private tier: a check that could not run leaves the table unanswered, in words that don't
    blame a publisher, and the next question reads the store again."""
    from health_data_registry import staging

    ds = reg.get("idweek_abstracts")
    lake = tmp_path / "lake"
    private.write_rows(lake, ds, "year=2025", [a_row(DOI_A)])
    real = staging.run_rules
    runs: list[int] = []

    def flaky(con: Any, table: str, rules: Any) -> Any:
        runs.append(1)
        report = real(con, table, rules)
        if len(runs) > 1:
            return report
        first = report.results[0]
        return type(report)(
            report.results[1:], ({"test": first["test"], "error": "boom"},), report.expected_checks
        )

    monkeypatch.setattr(staging, "run_rules", flaky)
    eng = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    with pytest.raises(QueryRefused) as e:
        eng.manifest(ds.id)
    assert e.value.code == "quality_not_run"
    assert str(e.value) == (
        f"The table for {ds.id} was read, but not all of its data checks could run, so no numbers are shown for "
        "it. Other sources are not affected."
    )
    assert ds.id not in eng.manifests and ds.id not in eng._private
    assert eng.manifest(ds.id).origin == "private" and ds.id not in eng._unchecked


def test_the_read_path_refuses_an_unsafe_store_in_plain_words(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ds = reg.get("idweek_abstracts")

    def refuse(lake: Path, d: Any, **kw: Any) -> Any:
        raise private.PrivateRefused("hub_not_private", "o/r is not a private dataset")

    monkeypatch.setattr(private, "read_rows", refuse)
    eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)
    with pytest.raises(QueryRefused) as e:
        eng.manifest(ds.id)
    assert e.value.code == "private_store_refused" and "o/r" not in str(e.value)
    assert "tell the maintainer" in str(e.value)


def test_rows_must_match_the_contract(reg: Registry, tmp_path: Path) -> None:
    ds = reg.get("idweek_abstracts")
    with pytest.raises(private.PrivateRefused) as e:
        private.write_rows(tmp_path, ds, "year=2025", [a_row(DOI_A, poster_pdf="x")])
    assert e.value.code == "undeclared_field" and "poster_pdf is not a column" in str(e.value)
    with pytest.raises(private.PrivateRefused) as e2:
        private.write_rows(tmp_path, ds, "year=2025", [a_row(DOI_A, title="")])
    assert e2.value.code == "missing_required" and "a row has no title" in str(e2.value)
    assert not (private.area(tmp_path, ds.id) / "year=2025.jsonl").exists()


def test_notes_carry_the_terms(reg: Registry) -> None:
    ds = reg.get("idweek_abstracts")
    lines = private.notes(ds)
    assert lines[0].startswith("Abstracts published in Open Forum Infectious Diseases")
    assert (
        lines[1].startswith(f"Licence: {ds.entry.licence.id} (") and "each abstract under its own" in lines[1]
    )
    assert any(x.startswith("Suppression: ") for x in lines) and lines[-1].startswith("How to cite: ")


def test_purge_deletes_every_private_copy(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ds = reg.get("idweek_abstracts")
    monkeypatch.delenv(naming.OWNER_ENV, raising=False)
    assert private.purge(tmp_path, ds.id) == [f"{ds.id} had no private copy on this computer"]
    private.write_rows(tmp_path, ds, "year=2025", [a_row(DOI_A)])
    private.hub_cache(tmp_path, ds.id).mkdir(parents=True)
    deleted: list[tuple[str, str]] = []
    api = SimpleNamespace(delete_repo=lambda repo, repo_type, missing_ok: deleted.append((repo, repo_type)))
    done = private.purge(tmp_path, ds.id, api=api, owner="org")
    assert done[0].startswith("deleted the local private area") and done[1].startswith(
        "deleted the hub cache"
    )
    assert done[2] == "deleted the private hub dataset org/health-data-registry-private-idweek-abstracts"
    assert deleted == [("org/health-data-registry-private-idweek-abstracts", "dataset")]
    assert not private.area(tmp_path, ds.id).exists()
    assert private.purge(tmp_path, ds.id, owner="org") == [
        "the private hub dataset org/health-data-registry-private-idweek-abstracts was not deleted: set HF_TOKEN "
        "to a write token and rerun"
    ]


def _hub_error(status: int, **headers: str) -> Exception:
    """The error huggingface_hub itself raises for a hub response (hf_raise_for_status), built offline."""
    import httpx2
    from huggingface_hub.errors import HfHubHTTPError
    from huggingface_hub.utils import hf_raise_for_status

    request = httpx2.Request("GET", "https://huggingface.co/api/datasets/org/health-data-registry-private-x")
    try:
        hf_raise_for_status(httpx2.Response(status, headers=headers, request=request))
    except HfHubHTTPError as e:  # the library's own error is what the test is about
        return e
    raise AssertionError(f"{status} raised nothing")


INVALID = {"X-Error-Message": "Invalid credentials in Authorization header"}


def _hub_read(monkeypatch: pytest.MonkeyPatch, value: str = "secret") -> None:
    """Set the owner and a read token (`value`), and forget every earlier hub read and refusal."""
    monkeypatch.setenv(naming.OWNER_ENV, "org")
    monkeypatch.setenv(private.HF_TOKEN_ENV, value)
    private._hub_read_at.clear()
    private._hub_refused.clear()


@pytest.mark.parametrize(("status", "headers"), [(401, INVALID), (403, {})])
def test_a_token_the_hub_refuses_is_refused_not_read_as_unreachable(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, headers: dict[str, str]
) -> None:
    """#769: a wrong, expired or unpermitted read token is refused in plain words, so the maintainer hears of it,
    rather than looking like a store not reached, which would quietly send every question to the publisher."""
    ds = reg.get("idweek_abstracts")
    _hub_read(monkeypatch, "expired")
    error = _hub_error(status, **headers)

    def refused(repo: str, token: str, local: Path) -> str:
        raise RuntimeError("the hub client's own wrapper") from error  # found through the chain of causes

    with pytest.raises(private.PrivateRefused) as e:
        private.read_rows(tmp_path, ds, downloader=refused)
    assert e.value.code == "hub_token_refused" and private.HF_TOKEN_ENV in str(e.value)
    assert "expired" not in str(e.value)  # the token itself is never shown
    # Kept for the hub TTL: the next question is refused without sending the bad token again.
    asked: list[str] = []

    def again(repo: str, token: str, local: Path) -> str:
        asked.append(repo)
        raise error

    with pytest.raises(private.PrivateRefused):
        private.read_rows(tmp_path, ds, downloader=again)
    assert asked == []
    # A renewed token is tried at once: the cache is keyed by a digest of the token, never the token itself.
    monkeypatch.setenv(private.HF_TOKEN_ENV, "renewed")
    assert all("expired" not in k[1] for k in private._hub_refused)
    with pytest.raises(private.PrivateRefused):
        private.read_rows(tmp_path, ds, downloader=again)
    assert len(asked) == 1
    _hub_read(monkeypatch)


@pytest.mark.parametrize(
    "error",
    [
        _hub_error(401, **{"X-Error-Code": "RepoNotFound"}),  # the hub's answer for a dataset not created yet
        _hub_error(404, **{"X-Error-Code": "RepoNotFound"}),  # ...or one this token can't see
        _hub_error(401),  # a repo URL refused without "Invalid credentials": RepositoryNotFoundError too
        _hub_error(403, **{"X-Error-Message": "Access to this resource is disabled."}),
        _hub_error(500),
        OSError("no route"),
    ],
)
def test_a_dataset_not_there_yet_or_a_hub_down_is_still_unreachable(
    reg: Registry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ds = reg.get("idweek_abstracts")
    _hub_read(monkeypatch)

    def failing(repo: str, token: str, local: Path) -> str:
        raise error

    assert private.read_rows(tmp_path, ds, downloader=failing) is None
    assert "couldn't be read" in caplog.text  # never passes unseen
    _hub_read(monkeypatch)


def test_a_refusal_suppressed_earlier_in_the_chain_is_not_taken_for_the_token(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`raise ... from None` hides the context: an earlier 401 handled on the way doesn't make a later network error
    read as a refused token."""
    ds = reg.get("idweek_abstracts")
    _hub_read(monkeypatch)

    def failing(repo: str, token: str, local: Path) -> str:
        from huggingface_hub.errors import HfHubHTTPError

        try:
            raise _hub_error(401, **INVALID)
        except HfHubHTTPError:  # handled, then a different failure
            raise OSError("no route") from None

    assert private.read_rows(tmp_path, ds, downloader=failing) is None
    _hub_read(monkeypatch)


def test_a_refused_token_never_sends_a_question_to_the_publisher_instead(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """For a store whose places can be read live as a fallback, a refused token is still a refusal, under its own code
    so the hosted counters show it: the answer says the store isn't set up safely and names the publisher's page, and
    no page is fetched."""
    from health_data_registry import hosted
    from tests.adapters.helpers import Site
    from tests.mdhhs_sti_pages import site_pages

    _hub_read(monkeypatch, "expired")
    error = _hub_error(401, **INVALID)

    def refused(*_a: Any) -> str:
        raise error

    monkeypatch.setattr(private, "_hf_download", refused)
    site = Site(site_pages())
    eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=True, getter=site)
    with pytest.raises(QueryRefused) as e:
        eng.manifest("mdhhs_sti_county")
    assert e.value.code == "private_store_token_refused" and "https://www.michigan.gov/HIVSTI" in str(e.value)
    assert hosted.outcome_of_exception(e.value) == ("refused", "private_store_token_refused")
    assert site.calls == []
    _hub_read(monkeypatch)


# ----------------------------------------------------------------- start-up visibility check (#812)


class _Api:
    """A stand-in HfApi: `whoami` raises `who` when set; `repo_info` answers each repo from `repos` (an error to
    raise, or the `private` flag of the dataset it finds). Records each call."""

    def __init__(self, repos: dict[str, Any], who: Exception | None = None) -> None:
        self.repos, self.who = repos, who
        self.calls: list[str] = []

    def whoami(self) -> dict[str, str]:
        self.calls.append("whoami")
        if self.who is not None:
            raise self.who
        return {"name": "reader"}

    def repo_info(self, repo_id: str, repo_type: str) -> SimpleNamespace:
        self.calls.append(repo_id)
        assert repo_type == "dataset"
        found = self.repos[repo_id]
        if isinstance(found, Exception):
            raise found
        return SimpleNamespace(private=found, sha="abc")


def _repo(source_id: str) -> str:
    return naming.private_dataset(source_id, "org")


def test_the_start_up_check_names_each_store_s_state(monkeypatch: pytest.MonkeyPatch) -> None:
    _hub_read(monkeypatch)
    api = _Api({
        _repo("seen"): True,
        _repo("unseen"): _hub_error(404, **{"X-Error-Code": "RepoNotFound"}),
        _repo("public"): False,
        _repo("off"): _hub_error(403, **{"X-Error-Message": "Access to this resource is disabled."}),
        _repo("down"): _hub_error(500),
        _repo("refused"): _hub_error(403),
        _repo("cut"): OSError("connection reset"),
    })  # fmt: skip
    got = private.hub_visibility(
        ["unseen", "seen", "public", "off", "down", "refused", "cut"], api=api, timeout_s=5
    )
    assert got == {
        "seen": "visible", "unseen": "not_visible", "public": "not_private", "off": "disabled",
        "down": "not_reached", "refused": "token_refused", "cut": "not_reached",
    }  # fmt: skip
    assert api.calls[0] == "whoami" and len(api.calls) == 8


def test_a_refused_token_is_told_apart_before_any_dataset_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    _hub_read(monkeypatch)
    api = _Api({}, who=_hub_error(401, **INVALID))
    got = private.hub_visibility(["a_source", "b_source"], api=api, timeout_s=5)
    assert got == {"a_source": "token_refused", "b_source": "token_refused"}
    assert api.calls == ["whoami"]  # the datasets are never asked: their answer would hide the refusal


@pytest.mark.parametrize("who", [_hub_error(429), _hub_error(500), OSError("x")])
def test_whoami_failing_otherwise_still_asks_each_dataset(
    monkeypatch: pytest.MonkeyPatch, who: Exception
) -> None:
    _hub_read(monkeypatch)
    api = _Api({_repo("a_source"): True}, who=who)  # e.g. whoami's own strict rate limit after a few restarts
    assert private.hub_visibility(["a_source"], api=api, timeout_s=5) == {"a_source": "visible"}
    assert api.calls == ["whoami", _repo("a_source")]


def test_a_hub_that_never_answers_is_cut_off_as_not_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    _hub_read(monkeypatch)
    release = threading.Event()

    class Stalled(_Api):
        def whoami(self) -> dict[str, str]:
            release.wait(
                30
            )  # takes the connection and never answers (huggingface_hub's client has no timeout)
            return {"name": "reader"}

        def repo_info(self, repo_id: str, repo_type: str) -> SimpleNamespace:
            release.wait(30)
            return super().repo_info(repo_id, repo_type)

    try:
        got = private.hub_visibility(["a_source"], api=Stalled({_repo("a_source"): True}), timeout_s=0.05)
    finally:
        release.set()
    assert got == {"a_source": "not_reached"}


def test_no_source_to_check_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    _hub_read(monkeypatch)
    api = _Api({})
    assert private.hub_visibility([], api=api, timeout_s=5) == {}
    assert api.calls == []


@pytest.mark.parametrize(
    ("owner", "token"), [("", ""), ("org", ""), ("", "secret"), ("not a name!", "secret")]
)
def test_a_missing_or_half_setup_is_reported_as_not_configured(
    monkeypatch: pytest.MonkeyPatch, owner: str, token: str
) -> None:
    # A served private store with no setup at all is the easiest mistake to make, so it is reported too: its
    # questions are read live, and nothing else says so.
    monkeypatch.setenv(naming.OWNER_ENV, owner)
    monkeypatch.setenv(private.HF_TOKEN_ENV, token)
    api = _Api({})
    assert private.hub_visibility(["a_source"], api=api, timeout_s=5) == {"a_source": "not_configured"}
    assert api.calls == []


# ------------------------------------------------------------------- what a store holds is declared (#768)


def _entry(reg: Registry, source: str, **change: Any) -> dict[str, Any]:
    entry = reg.get(source).entry.model_dump(mode="json", exclude_none=True)
    entry.update(change)
    return {k: v for k, v in entry.items() if v is not None}


DASHBOARDS = (
    "detroit_dhd_covid_archive_daily",
    "detroit_dhd_covid_deaths_daily",
    "detroit_dhd_covid_demographics",
    "detroit_dhd_epi_annual",
    "detroit_dhd_resp_ed_demographics",
    "detroit_dhd_resp_ed_weekly",
    "detroit_dhd_resp_immunization",
    "mdhhs_measles_county",
    "mdhhs_house_district_immunization",
    "mdhhs_senate_district_immunization",
)


def test_each_private_store_declares_what_it_holds(reg: Registry) -> None:
    kinds = {ds.id: ds.entry.private_store for ds in reg if ds.entry.private_store}
    assert kinds == {
        "apic_abstracts": "rows", "icid_abstracts": "rows", "idweek_abstracts": "rows", "shea_abstracts": "rows",
        "croi_abstracts_index": "rows", "croi_abstracts_text": "rows", "mdhhs_sti_county": "records",
        "mdhhs_measles_breakdowns": "records", "mdhhs_measles_county_status": "records",
        "mdhhs_measles_state": "records", "mdhhs_measles_weekly": "records", "pubmed_case_reports": "rows",
        "bashh_abstracts": "rows", "hivglasgow_abstracts": "rows", "ipasc_abstracts": "rows",
        "openalex_works": "rows", "openalex_lookups": "rows",
        "stihiv_abstracts": "rows", "stjude_abstracts": "rows",
        "mdhhs_hiv_trends": "records", "mdhhs_hiv_trends_2015_2024": "records", "mdhhs_vpd_annual": "records",
        "mdhhs_sti_trends": "records", "mdhhs_sti_trends_2015_2024": "records",
        "detroit_dhd_epi_demographics": "records", "detroit_dhd_hiv_annual": "records",
        "mdhhs_imm_report_cards": "records", "mdhhs_school_imm_status": "records",
        **dict.fromkeys(DASHBOARDS, "records"),
    }  # fmt: skip
    assert {i for i, k in kinds.items() if reg.get(i).entry.models_in_memory} == {
        i for i, k in kinds.items() if k == "records"
    }


def test_a_dbt_models_entry_never_moves_a_store_of_rows_to_records(reg: Registry) -> None:
    from pydantic import ValidationError

    from health_data_registry.registry import CatalogEntry

    # Before #768 a store of rows stayed one only because it declared `models` (or `dbt_models`): dropping it made
    # the store read as records. Now the store says what it holds, so it stays a store of rows either way, and one
    # that says nowhere where its models are is refused.
    entry = _entry(reg, "idweek_abstracts")
    entry.pop("models")
    with pytest.raises(ValidationError, match="private_store: rows runs no models on a read"):
        CatalogEntry.model_validate(entry)
    entry["dbt_models"] = {"status": "pending", "reason": "models on their way", "tracked_in": "#283"}
    assert not CatalogEntry.model_validate(entry).models_in_memory


@pytest.mark.parametrize(
    ("source", "change", "message"),
    [
        ("mdhhs_sti_county", {"private_store": True}, "private_store says what the store holds: records"),
        ("mdhhs_sti_county", {"private_store": "tables"}, "private_store"),
        ("mdhhs_sti_county", {"models": "private_tier"}, "private store of rows"),
        (
            "mdhhs_sti_county",
            {"dbt_models": {"status": "pending", "reason": "later", "tracked_in": "#1"}},
            "private_store: records is read through the source's compiled models",
        ),
        ("idweek_abstracts", {"private_store": "records"}, "private store of rows"),
    ],
)
def test_a_store_s_kind_must_fit_its_models(
    reg: Registry, source: str, change: dict[str, Any], message: str
) -> None:
    from pydantic import ValidationError

    from health_data_registry.registry import CatalogEntry

    with pytest.raises(ValidationError, match=message):
        CatalogEntry.model_validate(_entry(reg, source, **change))


def test_a_store_of_rows_records_its_kind_and_leaves_out_records(reg: Registry, tmp_path: Path) -> None:
    ds = reg.get("idweek_abstracts")
    private.write_rows(tmp_path, ds, "year=2025", [a_row(DOI_A)], complete=True)
    private.write_rows(tmp_path, ds, "year=2024", [a_row(DOI_B, year=2024)], complete=True)
    folder = private.area(tmp_path, ds.id)
    written = private.read_manifest(folder, "year=2025")
    assert written is not None and written["store"] == "rows"
    mpath = folder / f"year=2024{private.MANIFEST_SUFFIX}"
    m = json.loads(mpath.read_text(encoding="utf-8"))
    mpath.write_text(json.dumps({**m, "store": "records"}), encoding="utf-8")
    got = private.read_rows(tmp_path, ds)
    assert got is not None and [r["doi"] for r in got.rows] == [DOI_A]
    assert got.skipped == [
        (
            "year=2024",
            "stored as the publisher's records as sent, while this source's store holds rows by contract column",
        )
    ]


@pytest.mark.parametrize(
    ("manifest", "kind"),
    [
        ({"store": "rows", "pages": []}, "rows"),
        ({"store": "records"}, "records"),
        ({"pages": [{"url": "https://x"}]}, "records"),  # written before writers recorded their kind
        ({"rows": 3}, "rows"),
        ({"store": "Rows"}, "Rows"),  # an unknown kind matches neither, so its partition is left out
    ],
)
def test_a_manifest_says_what_its_partition_holds(manifest: dict[str, Any], kind: str) -> None:
    assert private.stored_kind(manifest) == kind


def test_an_answer_from_a_store_of_rows_names_a_partition_of_the_other_kind(
    reg: Registry, tmp_path: Path
) -> None:
    ds = reg.get("idweek_abstracts")
    private.write_rows(tmp_path, ds, "year=2025", [a_row(DOI_A)], complete=True)
    private.write_rows(tmp_path, ds, "year=2024", [a_row(DOI_B, year=2024)], complete=True)
    mpath = private.area(tmp_path, ds.id) / f"year=2024{private.MANIFEST_SUFFIX}"
    mpath.write_text(json.dumps({**json.loads(mpath.read_text(encoding="utf-8")), "store": "records"}))
    eng = Engine(registry=reg, lake=tmp_path, hub=None)
    rows, m = eng._read_private(ds)
    assert [r["doi"] for r in rows] == [DOI_A] and m.partial
    assert any(
        n.startswith("Part of the private copy (year=2024) was not used: stored as the publisher's")
        for n in m.notes
    )
    # Every partition of the other kind: the notes say why, never that the rows are a sample.
    mpath25 = private.area(tmp_path, ds.id) / f"year=2025{private.MANIFEST_SUFFIX}"
    mpath25.write_text(json.dumps({**json.loads(mpath25.read_text(encoding="utf-8")), "store": "records"}))
    rows, m = eng._read_private(ds)
    assert rows == [] and m.partial
    assert not any("sample harvest" in n for n in m.notes)
    assert sum(n.startswith("Part of the private copy (") for n in m.notes) == 2


@pytest.mark.parametrize("writer", ["write_rows", "write_records", "write_history"])
def test_an_uninstalled_run_stores_nothing(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    takes = {
        "write_rows": lambda d: not d.entry.models_in_memory,
        "write_records": lambda d: d.entry.models_in_memory,
        "write_history": lambda d: d.entry.history is not None,
    }[writer]
    ds = next(d for d in reg if _is_private(d) and takes(d))
    empty: dict[str, tuple[Any, ...]] = {
        "write_rows": ("p", []),
        "write_records": ("p", [], []),
        "write_history": ([], []),
    }
    monkeypatch.setattr("health_data_registry.fetch.__version__", "0+unknown")
    with pytest.raises(NotInstalled, match="uv sync"):
        getattr(private, writer)(tmp_path, ds, *empty[writer])
    assert list(tmp_path.iterdir()) == []


def _is_private(ds: Any) -> bool:
    try:
        private.require_private(ds)
    except private.PrivateRefused:
        return False
    return True


def test_two_downloads_of_one_store_at_once_never_share_the_fresh_folder(tmp_path: Path) -> None:
    cache = tmp_path / "cache" / "store"
    first_is_writing, second_started = threading.Event(), threading.Event()
    failures: list[BaseException] = []

    def download(repo: str, token: str, local: Path) -> str:
        if not first_is_writing.is_set():
            (local / "one.jsonl").write_text("{}")
            first_is_writing.set()
            assert second_started.wait(5)  # the second never waits for this one, and never reaches its folder
            (local / "two.jsonl").write_text("{}")
        else:
            second_started.set()
            (local / "one.jsonl").write_text("{}")
            (local / "two.jsonl").write_text("{}")
        return "rev"

    def run() -> None:
        try:
            private.swap_in(cache, tmp_path, "org/repo", "token", download)
        except BaseException as e:  # noqa: BLE001 - reported below, from the test's own thread
            failures.append(e)

    threads = [threading.Thread(target=run) for _ in range(2)]
    threads[0].start()
    assert first_is_writing.wait(5)
    threads[1].start()
    for t in threads:
        t.join(10)
    assert not failures and sorted(p.name for p in cache.iterdir()) == ["one.jsonl", "two.jsonl"]


@pytest.mark.parametrize("name", ["../outside", "a/b", ".hidden", ""])
def test_a_mart_name_that_is_not_a_plain_name_is_refused(tmp_path: Path, name: str) -> None:
    with pytest.raises(private.PrivateRefused):
        private.write_mart(tmp_path, "toy", name, "{}\n", {}, built_at="2026-01-01T00:00:00Z")
    assert not list(tmp_path.rglob("*.jsonl"))
