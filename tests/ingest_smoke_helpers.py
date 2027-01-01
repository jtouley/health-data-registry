"""The ingest smoke test: one small made-up partial per adapter type, served by a fake publisher at the fetch
boundary only, taken through the real refresh or ingest, the release gate's dbt build, a local export and the MCP
server's tools (scripts/gate_normal_build.py runs it, in `make transform`).

Everything between the fake publisher and the answer is the project's own code; no publisher is asked, so an outage
never turns a pull request red (the nightly live checks cover the real publishers). Every value is made up (hard rule
5): the rows are those of tests/fixtures/transform, or pages the other tests already write, with one marked number.

A sample names the adapter type and route it covers. `uncovered` fails the run when a type in adapters.TYPES, a kind
in ingest.KINDS or the live read has none, so a new one can't arrive without a sample here.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import shutil
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import duckdb
import pytest

from health_data_registry import (
    adapters,
    browser_fetch,
    cli,
    crawl,
    discovered,
    discovery,
    fetch,
    ingest,
    listing,
    private,
    private_fill,
)
from health_data_registry.hub import Hub
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from health_data_registry.server import build_server
from health_data_registry.store import latest_snapshot
from tests import croi_pages, mdhhs_sti_pages
from tests.adapters.pdf_fixture import Ruled, render_ruled
from tests.discovered_helpers import MICHIGAN, candidate, scored_row, write_index
from tests.doi_abstracts_helpers import FakeApis, two_pages
from tests.fixture_lake_helpers import fixture_records
from tests.offline_helpers import block_network
from tests.openalex_helpers import openalex_publisher
from tests.pubmed_helpers import article, article_set, search_answer
from tests.tableau_helpers import as_synthetic, boot, col, pane

# A publisher: (url, the request's body) -> the answer's bytes, or None for a 404.
Publisher = Callable[[str, bytes | None], bytes | None]
LIVE, REFRESH = "live", "refresh"
ROUTES = (REFRESH, LIVE, *ingest.KINDS)


@dataclass(frozen=True)
class Sample:
    """One source's made-up partial: how it is read, what its fake publisher serves and what must come back."""

    kind: str  # the adapter type
    route: str
    source: str
    marker: str  # a value only this publisher serves
    publisher: Callable[[Registry], Publisher]
    years: str | None = None  # `ingest --years`
    ask: tuple[str, Mapping[str, Any]] | None = None  # the tool that shows the marker; None: query_sql
    shape: Callable[[Registry], Registry] | None = None  # a smaller or synthetic copy of the source's entry


def marked(source: str, field: str, marker: str) -> list[dict[str, Any]]:
    """The fixture lake's records of a source, as the publisher sent them, with one value replaced by the marker."""
    first, *rest = fixture_records(source)
    assert field in first, f"{source}: the fixture rows have no {field!r}"
    return [{**first, field: marker}, *rest]


def paths(**served: bytes) -> Publisher:
    """A publisher that answers by the last part of the address."""
    return lambda url, _body: served.get(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])


# ------------------------------------------------------------------------------------------- the wire formats


def csv_bytes(rows: Sequence[Mapping[str, Any]]) -> bytes:
    out = io.StringIO()
    fields = [k for k in rows[0] if not k.startswith("document_")]  # the adapter adds the document's own
    writer = csv.DictWriter(out, fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode()


def _socrata(source: str, field: str, marker: str) -> Callable[[Registry], Publisher]:
    def publisher(_registry: Registry) -> Publisher:
        rows = json.dumps(marked(source, field, marker)).encode()

        def serve(url: str, _body: bytes | None) -> bytes | None:
            return rows if parse_qs(urlsplit(url).query).get("$offset", ["0"]) == ["0"] else b"[]"

        return serve

    return publisher


def _census(marker: str) -> Callable[[Registry], Publisher]:
    def publisher(_registry: Registry) -> Publisher:
        years = range(2020, 2026)
        head = ["SUMLEV", "REGION", "DIVISION", "STATE", "COUNTY", "STNAME", "CTYNAME"]
        lines = [[*head, *(f"POPESTIMATE{y}" for y in years)]]
        for level, county, name in (("040", "000", "Michigan"), ("050", "163", "Wayne County")):
            people = [marker if (county, y) == ("000", 2024) else "1000" for y in years]
            lines.append([level, "2", "3", "26", county, "Michigan", name, *people])
        body = "".join(",".join(line) + "\n" for line in lines).encode("latin-1")
        return lambda _url, _body: body

    return publisher


def _file(source: str, field: str, marker: str) -> Callable[[Registry], Publisher]:
    def publisher(_registry: Registry) -> Publisher:
        body = csv_bytes(marked(source, field, marker))
        return lambda _url, _body: body

    return publisher


def _html_table(source: str, field: str, marker: str) -> Callable[[Registry], Publisher]:
    def publisher(registry: Registry) -> Publisher:
        config = registry.get(source).entry.source.config()
        rows = marked(source, field, marker)
        fields = [k for k in rows[0] if not k.startswith("document_")]

        def tr(tag: str, cells: Sequence[object]) -> str:
            return "<tr>" + "".join(f"<{tag}>{escape(str(c))}</{tag}>" for c in cells) + "</tr>"

        page = (
            f'<html><meta charset="utf-8"><body><table><caption>{escape(config.caption)}</caption>'
            f"<thead>{tr('th', fields)}</thead><tbody>"
            + "".join(tr("td", [r.get(k, "") for k in fields]) for r in rows)
            + "</tbody></table></body></html>"
        ).encode()
        return lambda _url, _body: page

    return publisher


def _pdf_reports(marker: str) -> Callable[[Registry], Publisher]:
    """Each declared item page links one ruled annual table of its own letter and year (Table 2a of 2023, 2b of
    2022, ...), since a row's key is its year, area and condition."""

    def publisher(registry: Registry) -> Publisher:
        pages = registry.get("cdc_nndss_annual_tables").entry.source.config().item_pages
        served: dict[str, bytes] = {}
        for i, page in enumerate(pages):
            number = page.rsplit("/", 1)[-1]
            link = f"/view/cdc/{number}/cdc_{number}_DS1.pdf"
            served[urlsplit(page).path] = f'<html><body><a href="{link}">PDF</a></body></html>'.encode()
            title = (
                f"Table 2{chr(ord('a') + i)}. Annual reported cases* of notifiable diseases, by region and "
                f"reporting area, United States, U.S. Territories and Non-U.S. Residents, {2023 - i}"
            )
            header = (("Reporting Area",), ("Legionellosis",))
            # Vermont's dash gives the flag column a value, which the contract's flag rule needs to be judged.
            rows = (("New England", marker), ("Maine", marker), ("Vermont", "—"), ("Total", marker))
            served[link] = render_ruled(Ruled((header, *(((a,), (b,)) for a, b in rows)), title))
        return lambda url, _body: served.get(urlsplit(url).path)

    return publisher


def _atlasplus(marker: str) -> Callable[[Registry], Publisher]:
    source = "cdc_atlasplus_sti"

    def publisher(_registry: Registry) -> Publisher:
        records = fixture_records(source)
        book = [
            {"id": int(r["id"]), "name": r["name"], "sortid": r["sortid"], "vtid": int(r["vtid"])}
            for r in records
            if r["record_kind"] == "codebook"
        ]
        rows = [[r[f"p{i:02d}"] for i in range(16)] for r in records if r["record_kind"] == "sourcedata"]
        rows[0][9] = marker  # p09: cases
        answers = [json.dumps({"sourcedata": rows}).encode()]  # the first body's; the others answer empty

        def serve(url: str, body: bytes | None) -> bytes | None:
            if body is not None:
                return answers.pop() if answers else b'{"sourcedata": []}'
            if urlsplit(url).path.endswith("/getFootnotes"):
                return b"<notes/>"
            return json.dumps({"combo": {}, "varvals": book}).encode()

        return serve

    return publisher


def _who(marker: str) -> Callable[[Registry], Publisher]:
    def publisher(_registry: Registry) -> Publisher:
        body = json.dumps({"value": marked("who_gho_tb_incidence", "NumericValue", marker)}).encode()
        return lambda _url, _body: body

    return publisher


# ------------------------------------------------------------------------------------------- private stores


def _county_fill(marker: str) -> Callable[[Registry], Publisher]:
    """Every place's trend page of tests/mdhhs_sti_pages.py, under the heading the fill expects for that place."""

    def publisher(registry: Registry) -> Publisher:
        ds = registry.get("mdhhs_sti_county")
        places = {
            (min(p.scope["area_type"]), min(p.scope["area_code"])): p.place for p in private_fill.parts(ds)
        }

        def serve(url: str, _body: bytes | None) -> bytes | None:
            q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            page = mdhhs_sti_pages.page("S", "0", q["Stat"])
            place = places[(q["AreaType"], q["AreaCode"])]
            page = page.replace(b"Michigan Residents", f"{place} Residents".encode())
            return page.replace(b">2,003<", f">{marker}<".encode())

        return serve

    return publisher


def _two_places(registry: Registry) -> Registry:
    """The catalog names 84 places, a page each per statistic; the smoke test reads the first two."""
    ds = registry.get("mdhhs_sti_county")
    config = ds.entry.source.config()
    places = config.pages.place_set()
    two = places.model_copy(update={"values": places.values[:2], "places": places.places[:2]})
    pages = config.pages.model_copy(
        update={"parameters": [two if p is places else p for p in config.pages.parameters]}
    )
    source = ds.entry.source.model_copy(update={"html_table": config.model_copy(update={"pages": pages})})
    small = replace(ds, entry=ds.entry.model_copy(update={"source": source}))
    return replace(registry, datasets={**registry.datasets, ds.id: small})


def _croi(marker: str) -> Callable[[Registry], Publisher]:
    def publisher(_registry: Registry) -> Publisher:
        site = croi_pages.Site(3)
        first = croi_pages.page_url(0)
        old = croi_pages.title(0).encode()
        for url, body in site.pages.items():
            if url == first or url == croi_pages.listing_url(1):
                assert isinstance(body, bytes)
                site.pages[url] = body.replace(old, old + b" " + marker.encode())

        def serve(url: str, _body: bytes | None) -> bytes | None:
            body = site.pages.get(url)
            return body if isinstance(body, bytes) else None

        return serve

    return publisher


def _doi(marker: str) -> Callable[[Registry], Publisher]:
    def publisher(_registry: Registry) -> Publisher:
        pages = [p.replace(b"a cohort &amp; more", f"a cohort {marker}".encode()) for p in two_pages()]
        apis = FakeApis(pages)
        return lambda url, _body: apis(url).content

    return publisher


def _pubmed(marker: str) -> Callable[[Registry], Publisher]:
    def publisher(_registry: Registry) -> Publisher:
        record = article("99000001", title=f"A synthetic Bartonella case, {marker}.")

        def serve(url: str, _body: bytes | None) -> bytes | None:
            return search_answer(["99000001"]) if "esearch" in url else article_set(record)

        return serve

    return publisher


def _openalex(marker: str) -> Callable[[Registry], Publisher]:
    return lambda _registry: openalex_publisher(marker)


def _county_map(marker: str, year: str = "2026") -> bytes:
    sheet = {
        "vizDataColumns": [
            col("State", "cstring", [0], [0]),
            col("County", "cstring", [0], [1]),
            col("SUM(County case count)", "integer", [0], [2]),
            col("SUM(Outbreak case count)", "integer", [0], [3]),
            col("AGG(Year title heading)", "cstring", [0], [4]),
        ],
        # A negative alias index is the display text of that place in the string list (Tableau's encoding).
        "paneColumnsList": [pane(([], [-1]), ([], [-2]), ([], [-3]), ([], [-4]), ([], [-5]))],
    }
    data = {"cstring": ["Michigan", "Wayne", marker, "0", year]}
    return boot({"Outbreak map": sheet}, data, filters=(("Year (str)", year, ("Outbreak map",)),))


def _measles(marker: str) -> Callable[[Registry], Publisher]:
    return lambda _registry: lambda url, _body: _county_map(marker, "2025" if "2025" in url else "2026")


def _measles_layout(registry: Registry) -> Registry:
    """The catalog pins the live worksheet's column hash; the made-up worksheet has its own."""
    ds = as_synthetic(registry.get("mdhhs_measles_county"), _county_map("1"))
    return replace(registry, datasets={**registry.datasets, ds.id: ds})


SAMPLES: tuple[Sample, ...] = (
    Sample("socrata", REFRESH, "cdc_nors_outbreaks", "4321", _socrata("cdc_nors_outbreaks", "illnesses", "4321")),
    Sample("https_csv", REFRESH, "census_county_pop", "4321987", _census("4321987")),
    Sample("https_file", REFRESH, "cdc_arbonet_wnv", "4322", _file("cdc_arbonet_wnv", "Reported Cases", "4322")),
    Sample("html_table", REFRESH, "cdc_tb_age_group", "4323", _html_table("cdc_tb_age_group", "Total cases", "4,323")),
    Sample("pdf_table", REFRESH, "cdc_nndss_annual_tables", "4324", _pdf_reports("4324")),
    Sample("dashboard_export", REFRESH, "cdc_atlasplus_sti", "4325", _atlasplus("4325")),
    Sample("odata", LIVE, "who_gho_tb_incidence", "4326", _who("4326")),
    Sample("html_table", "fill", "mdhhs_sti_county", "4327", _county_fill("4327"), shape=_two_places),
    Sample(
        "html_table", "listing", "croi_abstracts_index", "Zyxomma", _croi("Zyxomma"), years=str(croi_pages.YEAR),
        ask=("find_prior_work", {"condition": "HIV"}),
    ),
    Sample("doi", "harvest", "idweek_abstracts", "Quokkaria", _doi("Quokkaria"),
           ask=("find_prior_work", {"condition": "Candida auris"})),
    Sample("eutils", "harvest", "pubmed_case_reports", "Wombatella", _pubmed("Wombatella"), years="2024",
           ask=("find_prior_work", {"condition": "Bartonella"})),
    Sample("openalex", "lookup", "openalex_works", "Numbatella", _openalex("Numbatella")),
    Sample("tableau", "dashboard", "mdhhs_measles_county", "4328", _measles("4328"), shape=_measles_layout),
)  # fmt: skip


def route_of(registry: Registry, source: str) -> str:
    ds = registry.get(source)
    return ingest.kind_of(ds) or (LIVE if not ds.entry.licence.redistribution else REFRESH)


def uncovered(registry: Registry, samples: Sequence[Sample] = SAMPLES) -> list[str]:
    """What the samples miss or misname, in words; empty when every adapter type and route has one."""
    problems = [
        f"no sample for adapter type {k}" for k in sorted(set(adapters.TYPES) - {s.kind for s in samples})
    ]
    problems += [f"no sample for the {r} route" for r in ROUTES if r not in {s.route for s in samples}]
    for s in samples:
        is_kind, is_route = registry.get(s.source).entry.source.kind, route_of(registry, s.source)
        if (is_kind, is_route) != (s.kind, s.route):
            problems.append(f"{s.source} is {is_kind}/{is_route} in the catalog, not {s.kind}/{s.route}")
    return problems


# ------------------------------------------------------------------------------------------- the journey


class FakeHf:
    """The private Hugging Face datasets an ingest run restores from and saves to: empty, private, and noted."""

    def __init__(self) -> None:
        self.uploaded: dict[str, set[str]] = {}

    def repo_info(self, _repo_id: str, **_kw: Any) -> SimpleNamespace:
        return SimpleNamespace(private=True)

    def snapshot_download(self, _repo_id: str, **_kw: Any) -> None:
        return None

    def create_commit(self, *, repo_id: str, operations: list[Any], **_kw: Any) -> None:
        names = {Path(op.path_in_repo).name for op in operations if op.path_in_repo.endswith(".jsonl")}
        self.uploaded.setdefault(repo_id, set()).update(names)


@contextmanager
def offline(publisher: Publisher, served: list[str]) -> Iterator[pytest.MonkeyPatch]:
    """The publisher in place of the network, at the fetch boundary; `served` collects each answer's sha256.

    Pacing is set to nothing, since no publisher is there to be spared; everything else is the real path."""

    def answer(url: str, **kw: Any) -> fetch.FetchResult:
        content = None if urlsplit(url).path == "/robots.txt" else publisher(url, kw.get("body"))
        if content is None:
            raise fetch.FetchRefused("http_error", f"The fake publisher has no {url}", status=404)
        digest, sent = hashlib.sha256(content).hexdigest(), kw.get("body")
        served.append(digest)
        return fetch.FetchResult(
            url, url, 200, content, None, digest, datetime.now(UTC), method=kw.get("method", "GET"),
            request_sha256=hashlib.sha256(sent).hexdigest() if sent else None,
        )  # fmt: skip

    def browser(url: str, **kw: Any) -> browser_fetch.BrowserResult:
        page = answer(url)
        return browser_fetch.BrowserResult(page, (page,) if kw.get("capture") else ())

    with pytest.MonkeyPatch.context() as mp:
        block_network(mp)
        mp.setattr(fetch, "fetch", answer)
        mp.setattr(browser_fetch, "browser_fetch", browser)
        mp.setattr(crawl, "MIN_INTERVAL_S", 0.0)
        mp.setattr(crawl, "_SHARED", {})
        policy = crawl.policy_for
        mp.setattr(crawl, "policy_for", lambda registry, **_kw: policy(registry, sleep=lambda _s: None))
        mp.setitem(crawl.Robots.__init__.__kwdefaults__, "sleep", lambda _s: None)  # the DOI harvest's own
        mp.setattr(listing, "time", SimpleNamespace(time=_Clock(), sleep=lambda _s: None))
        for name, fake in (("clock", _Clock()), ("sleep", lambda _s: None)):  # a fill's own pace
            mp.setitem(private_fill.fill.__kwdefaults__, name, fake)
        mp.delenv("GITHUB_STEP_SUMMARY", raising=False)
        yield mp


class _Clock:
    """A clock that has moved on by an hour each time it is read, so a paced crawl never waits."""

    def __init__(self) -> None:
        self.now = 2_000_000_000.0

    def __call__(self) -> float:
        self.now += 3600
        return self.now


def shaped(registry: Registry, sample: Sample) -> Registry:
    return sample.shape(registry) if sample.shape else registry


def take_in(registry: Registry, sample: Sample, lake: Path) -> list[str]:
    """Run the source's real command against its fake publisher into `lake`; returns the sha256 of each answer.

    A live source is taken in by the question itself (`ask`), so nothing is run for it here."""
    served: list[str] = []
    if sample.route == LIVE:
        return served
    others = {"listing": "croi_abstracts_text", "lookup": "openalex_lookups"}
    for source in (sample.source, others.get(sample.route, sample.source)):
        shutil.rmtree(
            private.area(lake, source), ignore_errors=True
        )  # only what this run read is in the store
    reg = shaped(registry, sample)
    with offline(sample.publisher(reg), served) as mp:
        mp.setenv("HDR_LAKE", str(lake.resolve()))
        mp.setenv("HDR_CRAWL_LOCKS", str(lake / "locks"))
        if sample.route == REFRESH:
            assert cli.main(["refresh", sample.source]) == 0, f"{sample.source}: refresh failed"
            return served
        hf = FakeHf()
        mp.setattr(ingest, "client", lambda: hf)
        mp.setenv("OPENALEX_API_KEY", "synthetic-key")
        name = ingest.name_of(reg.get(sample.source))
        code = ingest.command(reg, lake, name, years=sample.years, scheduled=False, store=True)
        assert code == 0, f"{sample.source}: ingest failed"
        assert any("-private-" in r and files for r, files in hf.uploaded.items()), (
            f"{sample.source}: nothing was saved to its private dataset ({hf.uploaded})"
        )
    return served


def call(registry: Registry, engine: Engine, tool: str, args: Mapping[str, Any]) -> str:
    out = asyncio.run(build_server(registry, engine).call_tool(tool, dict(args)))
    return str(out.content[0].text)  # type: ignore[union-attr]


def read_back(registry: Registry, sample: Sample, engine: Engine, served: list[str]) -> str:
    """Ask the MCP server: the marker must come out, and get_provenance must name the bytes the publisher sent."""
    reg = shaped(registry, sample)
    tool, args = sample.ask or ("query_sql", {"sql": f"SELECT * FROM {sample.source}"})
    with offline(sample.publisher(reg), served), closing(engine):
        answer = call(reg, engine, tool, args)
        assert sample.marker in answer, (
            f"{sample.source}: {tool} doesn't show {sample.marker}:\n{answer[:2000]}"
        )
        assert sample.source in answer, f"{sample.source}: {tool} doesn't name its source:\n{answer[-2000:]}"
        provenance = call(reg, engine, "get_provenance", {"source_id": sample.source})
    if sample.route in (REFRESH, LIVE):  # a private store's answers name its pages in the store, not here
        assert any(sha in provenance for sha in served), (
            f"{sample.source}: get_provenance names none of the answers just served:\n{provenance[:2000]}"
        )
    return answer


def staged(db: Path, lake: Path, sample: Sample) -> None:
    """dbt read the very snapshot the refresh wrote, not an empty or older raw source, and its rows reached the
    source's mart: the fact table, or for a denominator the dimension."""
    found = latest_snapshot(lake, sample.source)
    assert found is not None
    with duckdb.connect(str(db), read_only=True) as con:
        built = dict(con.execute("SELECT table_name, table_schema FROM information_schema.tables").fetchall())
        mart = next((t for t in (f"fct_{sample.source}", f"dim_{sample.source}") if t in built), None)
        assert mart, f"{sample.source}: dbt built no mart of it (fct_ or dim_)"
        for table in (f"stg_{sample.source}", mart):
            assert table in built, f"{sample.source}: dbt built no {table}"
            column = "_snapshot_id" if table.startswith("stg_") else "snapshot_id"
            (rows,) = con.execute(
                f'SELECT count(*) FROM "{built[table]}"."{table}" WHERE {column} = ?',  # noqa: S608
                [found[1].snapshot_id],
            ).fetchone() or (0,)
            assert rows, f"{sample.source}: {table} holds no row of the snapshot just taken in"


def sampled(registry: Registry) -> Registry:
    """The registry holding the sampled sources alone, to export: a release reads every hosted source's data files,
    which the fixture lake's other sources don't have. The private-tier and live ones stay in, so their absence from
    the release is the export's doing."""
    return replace(registry, datasets={s.source: registry.get(s.source) for s in SAMPLES})


def answers_from_lake(registry: Registry, lake: Path, served: Mapping[str, list[str]]) -> None:
    """The private-tier and live samples, asked of the server over the lake that holds their stores."""
    for sample in SAMPLES:
        if sample.route != REFRESH:
            engine = Engine(registry=shaped(registry, sample), lake=lake, hub=None, fetch_at_run_time=True)
            read_back(registry, sample, engine, served[sample.source])


def answers_from_release(
    registry: Registry, release: Path, work: Path, served: Mapping[str, list[str]]
) -> None:
    """Each public sample read back from the exported release, as the hosted server reads the hub; no private-tier
    or live sample's data is in it."""
    sources = json.loads((release / "manifest.json").read_text(encoding="utf-8"))["sources"]
    for sample in SAMPLES:
        if sample.route != REFRESH:
            assert not sources.get(sample.source, {}).get("hosted"), (
                f"{sample.source} is in the public release"
            )
            assert not list((release / sample.source).rglob("*.parquet")), (
                f"{sample.source}: data was exported"
            )
            continue
        hub = Hub(url=str(release), cache=work / "cache")
        engine = Engine(registry=registry, lake=work / "no-lake", hub=hub, cache=work / "cache")
        read_back(registry, sample, engine, served[sample.source])


_TB = "Incidence of tuberculosis (per 100 000 population per year)"
_WNV = "West Nile virus disease"

# One call of every tool the server lists, on the smoke lake: its arguments and what the answer has to show, a
# value from the samples where they hold one, and otherwise the plain words it declines with. A tool that answers
# with a failure instead shows neither. A new tool with no row here fails the test.
TOOL_CALLS: dict[str, tuple[dict[str, Any], str]] = {
    "list_sources": ({}, "cdc_atlasplus_sti"),
    "search_datasets": ({"topic": "tuberculosis"}, "cdc_tb_age_group"),
    "describe_dataset": ({"source_id": "cdc_atlasplus_sti"}, "condition='Chlamydia'"),
    "suggest_datasets": ({"question": "Is tuberculosis incidence rising?"}, "cdc_tb_age_group"),
    "get_series": ({"condition": "Tuberculosis", "source_id": "cdc_tb_age_group"}, "2024,4323"),
    "get_aligned_with_gbd": ({"condition": _WNV}, "Michigan,2025"),
    "get_rate": (
        {"condition": _WNV, "year": 2024, "source_id": "cdc_arbonet_wnv", "locations": ["Michigan"]},
        "4322,4321987,100.0",
    ),
    "compare_rates": (
        {"condition": _TB, "location": "AAA", "year": 2022, "other_location": "BBB"},
        "4326.0",
    ),
    "get_trend": ({"condition": _TB, "location": "AAA"}, "a trend needs at least three points"),
    "age_adjust": ({"condition": "Chlamydia", "location": "Michigan", "year": 2023}, "400.0"),
    "check_signal": (
        {"condition": _WNV, "location": "Michigan", "year": 2024, "week": 20},
        "No loaded source has weekly counts",
    ),
    "compare_publications": (
        {"condition": "Anthrax", "year": 2023},
        "no two publications of the same figure to compare",
    ),
    "get_provenance": ({"source_id": "cdc_nors_outbreaks"}, "https://data.cdc.gov/resource/"),
    "list_caveats": ({"condition": "Tuberculosis"}, "Only 2023 is loaded"),
    "find_prior_work": ({"condition": "Candida auris"}, "Quokkaria"),
    "find_unloaded_data": ({}, "Weekly influenza hospital admissions"),
    "get_publication_outlook": ({"conference": "IDWeek"}, "about 1 in 4"),
    "choose_output_format": (
        {
            "contribution": "empirical",
            "data_maturity": "frozen_dataset",
            "worked_examples": 1,
            "needs_methods_section": False,
        },
        "abstract",
    ),
    "query_sql": ({"sql": "SELECT * FROM who_gho_tb_incidence"}, "4326.0"),
}


def _discovery_run(lake: Path) -> None:
    """A made-up discovery run and Michigan index where find_unloaded_data reads a local copy."""
    config = discovery.load_config()
    name = TOOL_CALLS["find_unloaded_data"][1]
    write_index(
        lake / discovered.LOCAL_DIR,
        config,
        [scored_row(config, "aaaa-0001", name)],
        [candidate("aaaa-0001", name)],
        MICHIGAN,
    )


def every_tool(registry: Registry, lake: Path) -> None:
    """Every tool the server registers, called through the server on the lake the samples were taken into; the
    live sample's publisher answers as before."""
    reg = sampled(registry)
    _discovery_run(lake)
    live = [s.publisher(shaped(registry, s)) for s in SAMPLES if s.route == LIVE]

    def publisher(url: str, body: bytes | None) -> bytes | None:
        return next((found for p in live if (found := p(url, body)) is not None), None)

    with offline(publisher, []), closing(Engine(reg, lake=lake, hub=None, fetch_at_run_time=True)) as engine:
        listed = {t.name for t in asyncio.run(build_server(reg, engine).list_tools())}
        assert listed == set(TOOL_CALLS), (
            f"tools with no smoke call in TOOL_CALLS: {sorted(listed - set(TOOL_CALLS))}; calls for no tool: "
            f"{sorted(set(TOOL_CALLS) - listed)}"
        )
        for tool, (args, expected) in TOOL_CALLS.items():
            answer = call(reg, engine, tool, args)
            assert expected in answer, f"{tool} doesn't show {expected!r}:\n{answer[:2000]}"
