"""metastore_url (resolve) and https_file reading through it: table-driven over tiny hand-written metadata records.

The metadata here is synthetic and written by hand (hard rule 5), shaped like a DCAT-US record. Sockets are off for
every test in this folder (conftest.no_sockets), so the extension and the type can only reach the fake site.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest
from pydantic import ValidationError

from health_data_registry.access import ScopeRefused
from health_data_registry.adapters import LayoutError, pages, publisher_fields
from health_data_registry.adapters.extensions import ExtensionLayoutRefused, check_uses
from health_data_registry.adapters.extensions import metastore_url as mu
from health_data_registry.fetch import FetchRefused
from health_data_registry.source_config import ExtensionUse
from tests.adapters.helpers import HOST, Site, entry, published

META_URL = f"https://{HOST}/toy/data"  # the catalog's api_url (helpers.entry)
FILE_PATH = "/files/resources/abc123_1700000000/Toy-Hospital.csv"
FILE_URL = f"https://{HOST}{FILE_PATH}"
CSV = b"Facility ID,Score\n000001,0.5\n"
ARGS = {"dataset_id": "abcd-1234", "media_type": "text/csv", "file_name": "Toy-Hospital.csv"}
SCOPE = [r"/files/resources/[0-9a-f]{1,64}_[0-9]{10}/Toy-Hospital\.csv"]


def meta(**over: Any) -> bytes:
    doc: dict[str, Any] = {
        "identifier": "abcd-1234",
        "title": "Toy",
        "distribution": [{"mediaType": "text/csv", "downloadURL": FILE_URL}],
    }
    doc.update(over)
    return json.dumps(doc).encode()


def run(content: bytes, **args: Any) -> str:
    return mu.resolve(mu.Args.model_validate({**ARGS, **args}), content, META_URL)


# ------------------------------------------------------------------------------------------- the extension alone


@dataclass
class Case:
    name: str
    content: bytes
    match: str | None = None  # None: resolves to FILE_URL
    args: dict[str, Any] = field(default_factory=dict)


CASES = [
    Case("the one csv link", meta()),
    Case(
        "another media type beside it is ignored",
        meta(
            distribution=[
                {"mediaType": "application/pdf", "downloadURL": "https://x/y.pdf"},
                {"mediaType": "text/csv", "downloadURL": FILE_URL},
            ]
        ),
    ),  # fmt: skip
    Case("another dataset's record", meta(identifier="zzzz-9999"), "not for dataset abcd-1234"),
    Case("no identifier", meta(identifier=None), "not for dataset"),
    Case("not json", b"<html>maintenance</html>", "not JSON"),
    Case("not utf-8", b"\xff\xfe{}", "not JSON"),
    Case("a list, not a record", b"[1, 2]", "not one record"),
    Case("deeply nested", b"[" * 50_000 + b"]" * 50_000, "not JSON", {"max_bytes": 2_000_000}),
    Case("too large", b" " * 1_001 + meta(), "past the 1,000-byte limit", {"max_bytes": 1_000}),
    Case("no distribution list", meta(distribution="x"), "no distribution list"),
    Case(
        "no csv", meta(distribution=[{"mediaType": "application/pdf", "downloadURL": FILE_URL}]), "0 text/csv"
    ),
    Case(
        "two csvs: which can't be told",
        meta(distribution=[{"mediaType": "text/csv", "downloadURL": FILE_URL}] * 2),
        "2 text/csv",
    ),
    Case(
        "a link that isn't text",
        meta(distribution=[{"mediaType": "text/csv", "downloadURL": 7}]),
        "plain https",
    ),
    Case(
        "http link",
        meta(distribution=[{"mediaType": "text/csv", "downloadURL": FILE_URL.replace("https", "http")}]),
        "plain https",
    ),  # fmt: skip
    Case(
        "query string",
        meta(distribution=[{"mediaType": "text/csv", "downloadURL": FILE_URL + "?x=1"}]),
        "plain https",
    ),  # fmt: skip
    Case(
        "fragment",
        meta(distribution=[{"mediaType": "text/csv", "downloadURL": FILE_URL + "#x"}]),
        "plain https",
    ),
    Case(
        "backslash",
        meta(distribution=[{"mediaType": "text/csv", "downloadURL": FILE_URL.replace("/files", "\\files")}]),
        "plain https",
    ),  # fmt: skip
    Case(
        "space",
        meta(distribution=[{"mediaType": "text/csv", "downloadURL": FILE_URL.replace("Toy-", "Toy ")}]),
        "plain https",
    ),  # fmt: skip
    Case(
        "too long",
        meta(distribution=[{"mediaType": "text/csv", "downloadURL": "https://" + "a" * 2_100}]),
        "plain https",
    ),  # fmt: skip
    Case(
        "another file name",
        meta(distribution=[{"mediaType": "text/csv", "downloadURL": FILE_URL.replace("Hospital", "State")}]),
        "named 'Toy-State.csv'",
    ),
    Case(
        "the name only as a suffix",
        meta(distribution=[{"mediaType": "text/csv", "downloadURL": FILE_URL.replace("/Toy-", "/xToy-")}]),
        "named 'xToy-Hospital.csv'",
    ),
]


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_metastore_url(case: Case) -> None:
    if case.match is None:
        assert run(case.content, **case.args) == FILE_URL
        return
    with pytest.raises(ExtensionLayoutRefused, match=case.match):
        run(case.content, **case.args)


def test_a_refusal_is_a_layout_refusal() -> None:
    # The server and the CLI give one plain-words refusal for every layout change (adapters.LayoutError).
    with pytest.raises(LayoutError):
        run(b"nope")


@pytest.mark.parametrize(
    "bad",
    [
        {"dataset_id": ""},
        {"dataset_id": "../x"},
        {"media_type": "csv"},
        {"file_name": "a/b.csv"},
        {"file_name": ".hidden"},
        {"file_name": "*.csv"},
        {"max_bytes": 0},
        {"max_bytes": 999},
        {"max_bytes": 2_000_001},
        {"pattern": ".*"},
    ],
    ids=lambda b: next(iter(b)),
)
def test_arguments_are_exact_and_bounded(bad: dict[str, Any]) -> None:
    # No argument is a pattern, and no cap can be switched off with 0 or raised past its ceiling.
    with pytest.raises(ValidationError):
        mu.Args.model_validate({**ARGS, **bad})


def test_every_argument_but_the_cap_is_required() -> None:
    for name in ("dataset_id", "media_type", "file_name"):
        with pytest.raises(ValidationError):
            mu.Args.model_validate({k: v for k, v in ARGS.items() if k != name})


def test_resolve_runs_only_on_https_file_and_once() -> None:
    use = ExtensionUse(name="metastore_url", hook="resolve", args=ARGS)
    check_uses("https_file", [use])
    with pytest.raises(ValueError, match="does not run resolve"):
        check_uses("https_csv", [use])
    with pytest.raises(ValueError, match="runs at hook resolve"):
        check_uses("https_file", [ExtensionUse(name="metastore_url", hook="locate", args=ARGS)])


# ------------------------------------------------------------------------------- https_file through the resolver


def resolving(**source: Any) -> Any:
    src = {"extensions": [{"name": "metastore_url", "hook": "resolve", "args": ARGS}], "scope_paths": SCOPE}
    return entry("https_file", {"format": "csv"}, **{**src, **source})


def test_reads_the_file_the_metadata_names() -> None:
    site = Site({META_URL: meta(), FILE_URL: CSV})
    got = list(pages(resolving(), site))
    assert site.calls == [META_URL, FILE_URL]
    data, index = (
        got  # the file first, so provenance lists the document the rows came from ahead of the metadata
    )
    assert index.records == [] and index.fetch.content == meta()  # the metadata kept for provenance
    assert data.fetch.url == FILE_URL and data.fetch.content == CSV
    assert published(data) == [{"Facility ID": "000001", "Score": "0.5"}]
    assert data.provenance["resolved_from"] == META_URL
    assert data.provenance["resolved_from_sha256"] == index.fetch.sha256
    assert data.records[0]["document_url"] == FILE_URL  # every row names the file it was read from


def test_without_a_resolver_the_catalog_url_is_the_file() -> None:
    site = Site({META_URL: CSV})
    got = list(pages(entry("https_file", {"format": "csv"}), site))
    assert site.calls == [META_URL] and len(got) == 1 and "resolved_from" not in got[0].provenance


@pytest.mark.parametrize(
    "link",
    [
        "https://evil.example.org/files/resources/abc123_1700000000/Toy-Hospital.csv",  # another host
        f"https://{HOST}/files/other/abc123_1700000000/Toy-Hospital.csv",  # a path outside scope_paths
        f"https://{HOST}/files/resources/abc123_1700000000/../../../admin/Toy-Hospital.csv",  # climbs out
        f"https://{HOST}/files/resources/abc123_1700000000/%2e%2e/Toy-Hospital.csv",  # encoded climb
        f"https://user@{HOST}/files/resources/abc123_1700000000/Toy-Hospital.csv",  # user info
        f"https://{HOST}:8443/files/resources/abc123_1700000000/Toy-Hospital.csv",  # a port
    ],
    ids=["other-host", "out-of-scope", "dotdot", "encoded-dotdot", "userinfo", "port"],
)
def test_a_link_outside_the_entry_is_refused_before_any_request(link: str) -> None:
    site = Site({META_URL: meta(distribution=[{"mediaType": "text/csv", "downloadURL": link}])})
    with pytest.raises(ScopeRefused, match="outside what the catalog entry"):
        list(pages(resolving(), site))
    assert site.calls == [META_URL]  # the resolved link itself was never requested


def test_a_resolver_needs_scope_paths_at_load() -> None:
    with pytest.raises(ValidationError, match="scope_paths"):
        resolving(scope_paths=[])


def test_one_resolver_per_source() -> None:
    use = {"name": "metastore_url", "hook": "resolve", "args": ARGS}
    with pytest.raises(ValidationError, match="one resolve extension at most|listed twice"):
        resolving(extensions=[use, use])


def test_the_pin_applies_to_the_resolved_file() -> None:
    e = entry("https_file", {"format": "csv", "expected_sha256": "0" * 64},
              extensions=[{"name": "metastore_url", "hook": "resolve", "args": ARGS}], scope_paths=SCOPE)  # fmt: skip
    with pytest.raises(LayoutError, match="changed"):
        list(pages(e, Site({META_URL: meta(), FILE_URL: CSV})))


def test_bad_metadata_stops_before_the_file() -> None:
    site = Site({META_URL: b"<html>down for maintenance</html>"})
    with pytest.raises(LayoutError, match="not JSON"):
        list(pages(resolving(), site))
    assert site.calls == [META_URL]


def test_publisher_fields_reads_through_the_resolver() -> None:
    got = publisher_fields(resolving(), Site({META_URL: meta(), FILE_URL: CSV}))
    assert {"Facility ID", "Score"} <= got


def test_max_rows_keeps_the_metadata_page() -> None:
    got = list(pages(resolving(), Site({META_URL: meta(), FILE_URL: CSV + b"000002,0.7\n"}), max_rows=1))
    assert [len(p.records) for p in got] == [1, 0]


def test_a_resolver_returning_no_link_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from health_data_registry.adapters.extensions import EXTENSIONS, Extension

    monkeypatch.setitem(
        EXTENSIONS,
        "metastore_url",
        Extension("metastore_url", "resolve", mu.Args, lambda a, c, u: None, "test"),
    )
    with pytest.raises(LayoutError, match="gave no link"):
        list(pages(resolving(), Site({META_URL: meta()})))


def moved(to: str) -> FetchRefused:
    """What the polite getter raises at a redirect for a resolving source (it follows none itself)."""
    return FetchRefused("too_many_redirects", "moved", location=to)


def test_a_link_under_the_landing_url_but_outside_scope_paths_is_refused() -> None:
    """A resolved link is held to scope_paths alone: a host-root landing_url doesn't widen what it may reach."""
    link = f"https://{HOST}/anything/else/Toy-Hospital.csv"
    site = Site({META_URL: meta(distribution=[{"mediaType": "text/csv", "downloadURL": link}])})
    with pytest.raises(ScopeRefused, match="outside what the catalog entry"):
        list(pages(resolving(landing_url=f"https://{HOST}/"), site))
    assert site.calls == [META_URL]


def test_a_redirect_from_the_resolved_link_is_held_to_scope_paths() -> None:
    """An in-scope link that redirects elsewhere on the same host: the redirect target is never requested."""
    site = Site({META_URL: meta(), FILE_URL: moved(f"https://{HOST}/toy/elsewhere/Toy-Hospital.csv")})
    with pytest.raises(ScopeRefused, match="outside what the catalog entry"):
        list(pages(resolving(), site))
    assert site.calls == [META_URL, FILE_URL]


def test_a_redirect_within_scope_paths_is_followed() -> None:
    newer = f"https://{HOST}/files/resources/def456_1700000001/Toy-Hospital.csv"
    site = Site({META_URL: meta(), FILE_URL: moved(newer), newer: CSV})
    data, _index = list(pages(resolving(), site))
    assert site.calls == [META_URL, FILE_URL, newer] and published(data)[0]["Score"] == "0.5"


def test_a_redirect_from_the_metadata_stays_in_the_entrys_scope() -> None:
    inside, outside = f"https://{HOST}/toy/data/v2", f"https://{HOST}/admin/data"
    site = Site({META_URL: moved(inside), inside: meta(), FILE_URL: CSV})
    assert len(list(pages(resolving(), site))) == 2 and site.calls == [META_URL, inside, FILE_URL]
    site = Site({META_URL: moved(outside)})
    with pytest.raises(ScopeRefused):
        list(pages(resolving(), site))
    assert site.calls == [META_URL]


def test_redirects_are_bounded() -> None:
    hops = [f"https://{HOST}/files/resources/abc123_170000000{i}/Toy-Hospital.csv" for i in range(6)]
    site = Site({META_URL: meta(distribution=[{"mediaType": "text/csv", "downloadURL": hops[0]}]),
                 **{h: moved(hops[i + 1]) for i, h in enumerate(hops[:-1])}})  # fmt: skip
    with pytest.raises(LayoutError, match="redirected more than"):
        list(pages(resolving(), site))
    assert len(site.calls) == 1 + 4  # the metadata, the link and three redirects


def test_the_getter_follows_no_redirect_for_a_resolving_source(registry: Any) -> None:
    """crawl.fetcher bound to a resolving source makes one request per call, so every hop comes back to the type."""
    from datetime import UTC, datetime

    import health_data_registry.fetch as fetch_mod
    from health_data_registry import crawl
    from health_data_registry.fetch import FetchResult

    calls: list[dict[str, Any]] = []

    def fake(u: str, **kw: Any) -> Any:
        calls.append(kw)
        return FetchResult(url=u, final_url=u, status=200, content=CSV, content_type=None, sha256="0" * 64,
                           retrieved_at=datetime(2026, 1, 1, tzinfo=UTC))  # fmt: skip

    mp = pytest.MonkeyPatch()
    mp.setattr(fetch_mod, "fetch", fake)
    try:
        get = crawl.fetcher(registry, None, robots=False)
        for e in (resolving(host="data.cdc.gov", api_url="https://data.cdc.gov/toy/data",
                            landing_url="https://data.cdc.gov/toy/"),
                  entry("https_file", {"format": "csv"}, host="data.cdc.gov", api_url="https://data.cdc.gov/toy/data",
                        landing_url="https://data.cdc.gov/toy/")):  # fmt: skip
            get.for_source(e.source)("https://data.cdc.gov/toy/data")
    finally:
        mp.undo()
    assert calls[0]["max_redirects"] == 0  # the resolving source
    assert "max_redirects" not in calls[1]  # a plain https_file source follows checked redirects as before


def test_a_live_read_keeps_what_the_link_was_resolved_from() -> None:
    """live.fetch_live carries a page's provenance into its manifest, as a stored refresh does."""
    from types import SimpleNamespace

    from health_data_registry import live

    e = resolving()
    ds: Any = SimpleNamespace(id=e.id, entry=e, contract=SimpleNamespace(columns=[], version="1.0.0", area_figures=()),
                         semantic=SimpleNamespace(version="1.0.0"))  # fmt: skip
    m = live.fetch_live(ds, Site({META_URL: meta(), FILE_URL: CSV})).manifest
    assert m.source_urls == [FILE_URL, META_URL]
    assert m.method["resolved_from"] == META_URL and m.method["resolved_from_sha256"] == m.raw_sha256[1]


def test_a_resolver_beside_a_declared_request_is_refused_at_load() -> None:
    """Two ways of choosing the file (a link from metadata, or the answers to a declared POST, ADR 0021): a source
    takes one, so the catalog never loads one that names both."""
    from tests.declared_request_helpers import request

    with pytest.raises(ValidationError, match="one way"):
        entry(
            "https_file",
            {"format": "csv", "request": request()},
            extensions=[{"name": "metastore_url", "hook": "resolve", "args": ARGS}],
            scope_paths=SCOPE,
        )


def test_a_resolver_on_a_json_source_is_refused_at_load() -> None:
    """A JSON source reads its own api_url (or one URL per year), never through the resolver, so the catalog never
    loads one that names a resolver it would ignore."""
    with pytest.raises(ValidationError, match="csv or xlsx"):
        entry(
            "https_file",
            {"format": "json", "json_records": {"arrays": ["rows"], "array_field": "table"}},
            extensions=[{"name": "metastore_url", "hook": "resolve", "args": ARGS}],
            scope_paths=SCOPE,
        )


CDC = "https://data.cdc.gov"


def _refresh_through_the_getter(
    registry: Any, tmp_path: Any, answers: dict[str, Any], e: Any
) -> tuple[list[dict[str, Any]], BaseException | None]:
    """Run crawl.refresh_dataset's ending over a crawl.fetcher with a fetch log, its load reading ``e`` through
    ``answers`` (a FetchRefused is raised, bytes are served): the fetch log's rows and what the load raised."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    import health_data_registry.fetch as fetch_mod
    from health_data_registry import crawl
    from health_data_registry.fetch import FetchResult
    from health_data_registry.store import FetchLog, read_fetch_log

    def fake(u: str, **kw: Any) -> Any:
        got = answers[u]
        if isinstance(got, FetchRefused):
            raise got
        return FetchResult(url=u, final_url=u, status=200, content=got, content_type=None, sha256="0" * 64,
                           retrieved_at=datetime(2026, 1, 1, tzinfo=UTC))  # fmt: skip

    mp = pytest.MonkeyPatch()
    mp.setattr(fetch_mod, "fetch", fake)
    mp.setattr(crawl, "_refresh", lambda ds, lake, get, max_rows: list(pages(ds.entry, get)))
    raised = None
    try:
        get = crawl.fetcher(registry, FetchLog(tmp_path, "toy"), robots=False, sleep=lambda _s: None)
        ds = SimpleNamespace(id="toy", entry=e, contract=SimpleNamespace(area_figures=()))
        crawl.refresh_dataset(ds, tmp_path, get)  # type: ignore[arg-type]
    except (ScopeRefused, LayoutError, FetchRefused) as caught:
        raised = caught
    finally:
        mp.undo()
    return read_fetch_log(tmp_path, "toy"), raised


def _cdc() -> Any:
    return resolving(host="data.cdc.gov", api_url=f"{CDC}/toy/data", landing_url=f"{CDC}/toy/")


def test_a_followed_redirect_is_logged_as_a_redirect(registry: Any, tmp_path: Any) -> None:
    """#642: a resolving source's getter makes one request per call, so a redirect comes back to its type, which
    checks it and asks for it. Once asked for, that hop is a `redirected` row saying where it pointed (keys
    removed), never "the link redirected more than 0 times"."""
    first, newer = f"{CDC}{FILE_PATH}", f"{CDC}/files/resources/def456_1700000001/Toy-Hospital.csv"
    answers = {
        f"{CDC}/toy/data": meta(distribution=[{"mediaType": "text/csv", "downloadURL": first}]),
        first: FetchRefused("too_many_redirects", "The link redirected more than 0 times, so it was stopped.",
                            status=301, location=f"{newer}?api_key=SECRET"),
        f"{newer}?api_key=SECRET": CSV,
    }  # fmt: skip
    rows, raised = _refresh_through_the_getter(registry, tmp_path, answers, _cdc())
    assert raised is None
    assert [(r["url"], r["status"]) for r in rows] == [
        (f"{CDC}/toy/data", "ok"),
        (first, "redirected"),
        (newer, "ok"),
    ]
    hop = rows[1]
    assert hop["error"] is None and hop["http_status"] == 301 and hop["redirected_to"] == newer


@pytest.mark.parametrize(
    ("to", "refusal"),
    [
        (f"{CDC}/toy/elsewhere/Toy-Hospital.csv", "outside what the catalog entry"),  # off scope_paths
        ("https://elsewhere.example/Toy-Hospital.csv", "outside what the catalog entry"),  # off host
    ],
)
def test_a_redirect_the_type_refuses_ends_in_an_error_row(
    registry: Any, tmp_path: Any, to: str, refusal: str
) -> None:
    """A hop the type never asks for (out of scope here; out of hops alike) is an error row naming where it pointed
    and why, so a refused, possibly hostile redirect never reads as a step of a load that went on."""
    first = f"{CDC}{FILE_PATH}"
    answers = {
        f"{CDC}/toy/data": meta(distribution=[{"mediaType": "text/csv", "downloadURL": first}]),
        first: FetchRefused("too_many_redirects", "moved", status=302, location=to),
    }
    rows, raised = _refresh_through_the_getter(registry, tmp_path, answers, _cdc())
    assert isinstance(raised, ScopeRefused)
    (hop,) = [r for r in rows if r["url"] == first]
    assert hop["status"] == "error" and hop["redirected_to"] == to and hop["http_status"] == 302
    assert "it was not followed" in hop["error"] and refusal in hop["error"]
    assert [r["status"] for r in rows] == ["ok", "error"]  # nothing reads as redirected


def test_a_source_that_follows_redirects_itself_still_logs_the_limit_as_an_error(
    registry: Any, tmp_path: Any
) -> None:
    import health_data_registry.fetch as fetch_mod
    from health_data_registry import crawl
    from health_data_registry.store import FetchLog, read_fetch_log

    def fake(u: str, **kw: Any) -> Any:
        raise FetchRefused("too_many_redirects", "The link redirected more than 5 times, so it was stopped.",
                           status=301, location=f"{CDC}/toy/data.csv")  # fmt: skip

    mp = pytest.MonkeyPatch()
    mp.setattr(fetch_mod, "fetch", fake)
    try:
        get = crawl.fetcher(registry, FetchLog(tmp_path, "plain"), robots=False, sleep=lambda _s: None)
        plain = entry("https_file", {"format": "csv"}, host="data.cdc.gov", api_url=f"{CDC}/toy/data",
                      landing_url=f"{CDC}/toy/")  # fmt: skip
        with pytest.raises(FetchRefused):
            get.for_source(plain.source)(f"{CDC}/toy/data")
        get.close_redirects("unused")  # nothing was handed back, so nothing more is written
    finally:
        mp.undo()
    (failed,) = read_fetch_log(tmp_path, "plain")
    assert failed["status"] == "error" and "redirected more than" in failed["error"]
    assert "redirected_to" not in failed


@pytest.mark.parametrize(
    "bad",
    [{"ok": True, "redirected_to": "https://x.example/a"}, {"ok": False, "redirected_to": ""}],
)
def test_the_fetch_log_refuses_a_redirect_row_that_would_hide_what_happened(tmp_path: Any, bad: Any) -> None:
    from datetime import UTC, datetime

    from health_data_registry.store import FetchLog

    with pytest.raises(ValueError, match="redirected_to"):
        FetchLog(tmp_path, "toy").record("https://x.example/", when=datetime.now(UTC), **bad)


def test_an_error_beside_a_redirect_stays_an_error(tmp_path: Any) -> None:
    from datetime import UTC, datetime

    from health_data_registry.store import FetchLog

    row = FetchLog(tmp_path, "toy").record("https://x.example/", ok=False, when=datetime.now(UTC),
                                           error="refused", redirected_to="https://y.example/")  # fmt: skip
    assert (
        row["status"] == "error"
        and row["error"] == "refused"
        and row["redirected_to"] == "https://y.example/"
    )


# ------------------------------------------------------------------------------ the shared core (#640)


# Every adapter type that takes the resolve hook, with a resolving catalog entry of that type built from the
# keyword arguments. A type added to TYPE_HOOKS with resolve must be added here, so the test below reads through it.
RESOLVING: dict[str, Any] = {"https_file": resolving}


def test_every_type_that_takes_resolve_is_listed_here() -> None:
    from health_data_registry.source_config import TYPE_HOOKS

    assert sorted(t for t, hooks in TYPE_HOOKS.items() if "resolve" in hooks) == sorted(RESOLVING)


@pytest.mark.parametrize("kind", sorted(RESOLVING))
def test_no_type_that_takes_resolve_reaches_a_link_outside_scope_paths(kind: str) -> None:
    """ADR 0016 section 4, by behaviour: a link under api_url or landing_url (the wider access.in_scope) but outside
    scope_paths is refused, and the site is never asked for it, however the type is written."""
    for link in (f"https://{HOST}/anything/else/Toy-Hospital.csv", f"{META_URL}/Toy-Hospital.csv"):
        site = Site(
            {META_URL: meta(distribution=[{"mediaType": "text/csv", "downloadURL": link}]), link: CSV}
        )
        with pytest.raises(ScopeRefused, match="paths it declares for a link"):
            list(pages(RESOLVING[kind](landing_url=f"https://{HOST}/"), site))
        assert site.calls == [META_URL]


@pytest.mark.parametrize("kind", sorted(RESOLVING))
def test_a_getter_that_follows_a_redirect_itself_cannot_land_outside(kind: str) -> None:
    """The address an answer came from is checked as well as the one asked for: a getter that followed a redirect
    on its own (not crawl's, which follows none for a resolving source) can't bring back an out-of-scope file."""
    from tests.adapters.helpers import fetch_of

    off = f"https://{HOST}/anything/else/Toy-Hospital.csv"

    def follows(url: str) -> Any:
        return fetch_of(off if url == FILE_URL else url, meta() if url == META_URL else CSV)

    with pytest.raises(ScopeRefused, match="paths it declares for a link"):
        list(pages(RESOLVING[kind](landing_url=f"https://{HOST}/"), follows))


def test_a_metadata_redirect_out_of_scope_names_the_wider_scope() -> None:
    site = Site({META_URL: moved(f"https://{HOST}/admin/data")})
    with pytest.raises(ScopeRefused, match="catalogued URLs and declared paths"):
        list(pages(resolving(), site))


def test_declared_scope_allows_the_scope_paths_and_nothing_under_the_catalogued_urls() -> None:
    from health_data_registry.access import in_declared_scope, in_scope

    src = resolving(landing_url=f"https://{HOST}/anything/").source
    assert in_scope(src, f"https://{HOST}/anything/else.csv")  # under the landing_url: the wider scope
    assert not in_declared_scope(src, f"https://{HOST}/anything/else.csv")
    assert not in_declared_scope(src, META_URL)  # the api_url itself isn't a declared path
    assert in_declared_scope(src, FILE_URL)
    assert not in_declared_scope(src, f"https://elsewhere.org{FILE_PATH}")  # another host
    assert not in_declared_scope(src, f"http://{HOST}{FILE_PATH}")  # not https


def test_the_url_asked_for_is_the_normalised_one_that_was_checked() -> None:
    """A link the check and a server could read differently (`./`) is asked for in the form that passed."""
    odd = f"https://{HOST}/files/resources/./abc123_1700000000/Toy-Hospital.csv"
    site = Site({META_URL: meta(distribution=[{"mediaType": "text/csv", "downloadURL": odd}]), FILE_URL: CSV})
    data, _index = list(pages(resolving(), site))
    assert site.calls == [META_URL, FILE_URL] and data.fetch.content == CSV
