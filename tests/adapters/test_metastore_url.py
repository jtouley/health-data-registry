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
    index, data = got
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
    assert [len(p.records) for p in got] == [0, 1]


def test_a_resolver_returning_no_link_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from health_data_registry.adapters.extensions import EXTENSIONS, Extension

    monkeypatch.setitem(
        EXTENSIONS,
        "metastore_url",
        Extension("metastore_url", "resolve", mu.Args, lambda a, c, u: None, "test"),
    )
    with pytest.raises(LayoutError, match="gave no link"):
        list(pages(resolving(), Site({META_URL: meta()})))
