"""Regression tests for fetch, adapter, and private-store security and parsing edge cases."""

from __future__ import annotations

import io
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import browser_fetch as bf
from health_data_registry import private
from health_data_registry.adapters import html, socrata, tableau, xlsx
from health_data_registry.adapters.errors import LayoutError
from health_data_registry.fetch import PROXY_ENV, FetchRefused, FetchResult
from health_data_registry.registry import Dataset, load_registry

# ---------------------------------------------------------------- browser_fetch


@dataclass
class _Req:
    url: str
    resource_type: str = "document"
    navigation: bool = True
    parent: Any = None
    redirected_from: Any = None

    def is_navigation_request(self) -> bool:
        return self.navigation

    @property
    def frame(self) -> Any:
        return type("F", (), {"parent_frame": self.parent})()


@dataclass
class _Resp:
    url: str
    status: int = 200
    content: bytes = b"<html>ok</html>"
    request: _Req = field(default_factory=lambda: _Req("https://dash.example.gov/page"))
    headers: dict[str, str] = field(default_factory=lambda: {"content-type": "text/html"})
    body_calls: int = 0

    def body(self) -> bytes:
        self.body_calls += 1
        return self.content


def _fake_playwright(responses: list[_Resp]) -> Any:
    class Page:
        def __init__(self) -> None:
            self.handler: Any = lambda r: None

        def on(self, event: str, handler: Any) -> None:
            self.handler = handler

        def goto(self, url: str, *, wait_until: str, timeout: float) -> Any:
            for r in responses:
                self.handler(r)
            return responses[-1] if responses else None

        def wait_for_timeout(self, ms: float) -> None:
            return None

    class Context:
        def route(self, pattern: str, handler: Any) -> None:
            return None

        def route_web_socket(self, pattern: str, handler: Any) -> None:
            return None

        def on(self, event: str, handler: Any) -> None:
            return None

        def new_page(self) -> Page:
            return Page()

    class Browser:
        def new_context(self, **kw: Any) -> Context:
            return Context()

        def close(self) -> None:
            return None

    class Chromium:
        def launch(self, **kw: Any) -> Browser:
            return Browser()

    @contextmanager
    def factory() -> Any:
        yield type("PW", (), {"chromium": Chromium()})()

    return factory


def test_browser_fetch_refuses_disallowed_subresource_redirect() -> None:
    doc = _Resp("https://dash.example.gov/page", request=_Req("https://dash.example.gov/page"))
    sub_req = _Req(
        "https://evil.example/leak.js",
        resource_type="script",
        navigation=False,
        redirected_from=_Req("https://dash.example.gov/app.js", resource_type="script", navigation=False),
    )
    sub = _Resp("https://evil.example/leak.js", content=b"console.log(1)", request=sub_req)
    with pytest.raises(FetchRefused) as exc:
        bf.browser_fetch(
            "https://dash.example.gov/page",
            allowed_hosts=frozenset({"dash.example.gov"}),
            resolve=lambda host: ("93.184.216.34",),
            playwright=_fake_playwright([doc, sub]),
        )
    assert exc.value.code == "redirect_refused"


def test_browser_fetch_checks_content_length_before_reading_body() -> None:
    doc = _Resp(
        "https://dash.example.gov/page",
        content=b"x" * 200,
        headers={"content-type": "text/html", "content-length": "999999999"},
    )
    with pytest.raises(FetchRefused) as exc:
        bf.browser_fetch(
            "https://dash.example.gov/page",
            allowed_hosts=frozenset({"dash.example.gov"}),
            max_bytes=1024,
            resolve=lambda host: ("93.184.216.34",),
            playwright=_fake_playwright([doc]),
        )
    assert exc.value.code == "too_large"
    assert doc.body_calls == 0


def test_browser_fetch_validates_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PROXY_ENV, "http://user:pass@proxy.internal:8080")
    doc = _Resp("https://dash.example.gov/page")
    with pytest.raises(FetchRefused) as exc:
        bf.browser_fetch(
            "https://dash.example.gov/page",
            allowed_hosts=frozenset({"dash.example.gov"}),
            resolve=lambda host: ("93.184.216.34",),
            playwright=_fake_playwright([doc]),
        )
    assert exc.value.code == "proxy_config"


# ---------------------------------------------------------------- xlsx


def _minimal_xlsx(sheet_xml: str, shared_strings_xml: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
        )
        zf.writestr("xl/sharedStrings.xml", shared_strings_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def test_xlsx_refuses_negative_shared_string_index() -> None:
    from health_data_registry.adapters.archive import Caps

    shared = (
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<si><t>first</t></si><si><t>last</t></si></sst>"
    )
    sheet = (
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="1"><c r="A1" t="s"><v>-1</v></c></row></sheetData></worksheet>'
    )
    with pytest.raises(xlsx.XlsxRefused):
        xlsx.read_sheet(
            _minimal_xlsx(sheet, shared),
            "Sheet1",
            Caps(max_uncompressed_bytes=1_000_000, max_ratio=100, max_members=100),
            max_rows=100,
        )


# ---------------------------------------------------------------- tableau


def _tableau_payload(obj: dict[str, Any]) -> bytes:
    import json

    raw = json.dumps(obj)
    return f"{len(raw)};{raw}".encode()


def test_tableau_refuses_negative_column_index() -> None:
    payload = _tableau_payload(
        {
            "secondaryInfo": {
                "presModelMap": {
                    "dataDictionary": {
                        "presModelHolder": {
                            "genDataDictionaryPresModel": {
                                "dataSegments": {
                                    "0": {"dataColumns": [{"dataType": "cstring", "dataValues": ["A"]}]}
                                }
                            }
                        }
                    },
                    "vizData": {
                        "presModelHolder": {
                            "genPresModelMapPresModel": {
                                "presModelMap": {
                                    "Sheet1": {
                                        "presModelHolder": {
                                            "genVizDataPresModel": {
                                                "paneColumnsData": {
                                                    "vizDataColumns": [
                                                        {
                                                            "fieldCaption": "State",
                                                            "dataType": "cstring",
                                                            "paneIndices": [0],
                                                            "columnIndices": [-1],
                                                        }
                                                    ],
                                                    "paneColumnsList": [
                                                        {"vizPaneColumns": [{"valueIndices": [0]}]}
                                                    ],
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    },
                }
            }
        }
    )
    with pytest.raises(tableau.TableauLayoutError):
        tableau.read_worksheets(payload)


def test_tableau_malformed_utf8_and_segment_keys_raise_layout_error() -> None:
    with pytest.raises(tableau.TableauLayoutError):
        tableau.split_chunks(b"\xff\xfe")
    bad_seg = _tableau_payload(
        {
            "secondaryInfo": {
                "presModelMap": {
                    "dataDictionary": {
                        "presModelHolder": {
                            "genDataDictionaryPresModel": {"dataSegments": {"not_an_int": {}}}
                        }
                    }
                }
            }
        }
    )
    with pytest.raises(tableau.TableauLayoutError):
        tableau.read_worksheets(bad_seg)


# ---------------------------------------------------------------- socrata


def _socrata_entry() -> Any:
    return next(d.entry for d in load_registry() if d.entry.source.kind == "socrata")


def test_socrata_malformed_json_and_non_dict_row_raise_layout_error() -> None:
    entry = _socrata_entry()

    def bad_json(url: str) -> FetchResult:
        return FetchResult(url, url, 200, b"{not json", "application/json", "a" * 64, "2026-01-01T00:00:00Z")

    with pytest.raises(LayoutError):
        list(socrata.pages(entry, bad_json, max_rows=5))

    def non_dict_row(url: str) -> FetchResult:
        return FetchResult(url, url, 200, b"[1, 2]", "application/json", "a" * 64, "2026-01-01T00:00:00Z")

    with pytest.raises(LayoutError):
        list(socrata.pages(entry, non_dict_row, max_rows=5))

    with pytest.raises(LayoutError):
        socrata.publisher_fields(entry, bad_json)


def test_socrata_pages_enforces_max_pages_cap() -> None:
    entry = _socrata_entry()

    def endless(url: str) -> FetchResult:
        return FetchResult(
            url, url, 200, b'[{"a": "1"}, {"a": "2"}]', "application/json", "a" * 64, "2026-01-01T00:00:00Z"
        )

    with pytest.raises(LayoutError):
        list(socrata.pages(entry, endless, page_size=2, max_pages=3))


# ---------------------------------------------------------------- html


def test_html_counts_text_nodes_against_max_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(html, "MAX_NODES", 5)
    # Only 2 element tags, but 6 text chunks interleaved with comments.
    doc = "<div>" + "a<!--c-->" * 6 + "</div>"
    with pytest.raises(html.PageTooLarge):
        html.parse_html(doc)


def test_html_descendant_selector_is_not_exponential() -> None:
    # 25 nested divs with a non-matching leaf: unmemoized 6-part descendant selector would take ~25^5 steps.
    doc = "<div>" * 25 + "<span>x</span>" + "</div>" * 25
    root = html.parse_html(doc)
    assert html.select(root, "section div div div div div span") == []


# ---------------------------------------------------------------- private


def _private_ds() -> Dataset:
    return next(d for d in load_registry() if private.is_private(d))


def test_private_stored_rows_refuses_invalid_partition(tmp_path: Path) -> None:
    ds = _private_ds()
    with pytest.raises(private.PrivateRefused):
        private.stored_rows(tmp_path, ds, "../escape")


def test_private_swap_in_keeps_existing_cache_if_rename_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "private"
    cache = root / "hub" / "src"
    cache.mkdir(parents=True)
    (cache / "keep.jsonl").write_text('{"a": 1}\n', encoding="utf-8")

    def fake_dl(repo: str, token: str, dest: Path) -> str:
        (dest / "new.jsonl").write_text('{"a": 2}\n', encoding="utf-8")
        return "rev2"

    real_rename = Path.rename

    def fail_fresh_rename(self: Path, target: Path) -> Path:
        if self.name.startswith(".") and self.name.endswith(".new"):
            raise OSError("simulated rename failure")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_fresh_rename)
    with pytest.raises(OSError, match="simulated rename failure"):
        private.swap_in(cache, root, "owner/repo", "tok", fake_dl)
    assert (cache / "keep.jsonl").is_file()
