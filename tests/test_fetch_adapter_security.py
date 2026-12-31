"""Regression tests for adapter (xlsx, tableau, socrata, html) and private-store security and parsing edge cases."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest

from health_data_registry import private
from health_data_registry.adapters import html, odata, socrata, tableau, xlsx
from health_data_registry.adapters.archive import Caps
from health_data_registry.adapters.errors import LayoutError
from health_data_registry.fetch import FetchResult
from health_data_registry.registry import Dataset, load_registry
from health_data_registry.source_config import SocrataConfig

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
    raw = json.dumps(obj)
    return f"{len(raw)};{raw}".encode()


def _tableau_worksheet_payload(cols: list[dict[str, Any]], segs: dict[str, Any] | None = None) -> bytes:
    default_segs = {"0": {"dataColumns": [{"dataType": "cstring", "dataValues": ["A"]}]}}
    return _tableau_payload(
        {
            "secondaryInfo": {
                "presModelMap": {
                    "dataDictionary": {
                        "presModelHolder": {
                            "genDataDictionaryPresModel": {
                                "dataSegments": default_segs if segs is None else segs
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
                                                    "vizDataColumns": cols,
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


@pytest.mark.parametrize(
    "col",
    [
        {"fieldCaption": "State", "dataType": "cstring", "paneIndices": [0], "columnIndices": [-1]},
        {"fieldCaption": "State", "dataType": "cstring", "paneIndices": [-1], "columnIndices": [0]},
        {"fieldCaption": "State", "dataType": "cstring", "paneIndices": [7], "columnIndices": [0]},
        {"fieldCaption": "State", "dataType": "cstring", "paneIndices": [0], "columnIndices": ["x"]},
        {"fieldCaption": "State", "dataType": "cstring", "columnIndices": [0]},
        {"fieldCaption": "State", "dataType": "cstring", "paneIndices": [0, 0], "columnIndices": [0]},
    ],
)
def test_tableau_bad_column_and_pane_indices_raise_layout_error(col: dict[str, Any]) -> None:
    with pytest.raises(tableau.TableauLayoutError):
        tableau.read_worksheets(_tableau_worksheet_payload([col]))


def test_tableau_malformed_utf8_lengths_and_segments_raise_layout_error() -> None:
    with pytest.raises(tableau.TableauLayoutError):
        tableau.split_chunks(b"\xff\xfe")
    with pytest.raises(tableau.TableauLayoutError):
        tableau.split_chunks(("9" * 5000) + ";{}")
    with pytest.raises(tableau.TableauLayoutError):
        tableau.read_worksheets(_tableau_worksheet_payload([], segs={"not_an_int": {}}))
    with pytest.raises(tableau.TableauLayoutError):
        tableau.read_worksheets(
            _tableau_worksheet_payload(
                [], segs={"0": {"dataColumns": [{"dataType": "cstring", "dataValues": 3}]}}
            )
        )


# ---------------------------------------------------------------- socrata


def _socrata_entry() -> Any:
    return next(d.entry for d in load_registry() if d.entry.source.kind == "socrata")


def _reply(body: bytes) -> Any:
    return lambda url: FetchResult(url, url, 200, body, "application/json", "a" * 64, "2026-01-01T00:00:00Z")


def test_socrata_malformed_json_and_metadata_raise_layout_error() -> None:
    entry = _socrata_entry()
    with pytest.raises(LayoutError):
        list(socrata.pages(entry, _reply(b"{not json"), max_rows=5))
    # A JSON array of things that aren't rows parses: nothing of it is typed, and each is kept with the reason.
    for body in (b"[1, 2]", b"[" * 2000 + b"]" * 2000):
        (page,) = socrata.pages(entry, _reply(body), max_rows=5)
        assert page.records == [] and {r["reason"] for r in page.rejected} == {"not a JSON object"}

    for body in (b"{not json", b'{"columns": null}', b'{"columns": [{}]}'):
        with pytest.raises(LayoutError):
            socrata.publisher_fields(entry, _reply(body))


JSON_WRONG_SHAPE = (
    b"[1]",
    b"[]",
    b"null",
    b'"s"',
    b'{"value": {"a": 1}}',
    b'{"value": "x"}',
    b"[" * 100_000,
    b"\xff\xfe\xfa",
    b"9" * 5000,
)


@pytest.mark.parametrize("body", JSON_WRONG_SHAPE, ids=lambda b: repr(b[:12]))
def test_odata_reply_of_the_wrong_shape_is_refused_with_the_source_and_address(body: bytes) -> None:
    entry = _socrata_entry()
    url = entry.source.api_url

    reply = _reply(body)
    for read in (lambda: list(odata.pages(entry, reply)), lambda: odata.publisher_fields(entry, reply)):
        with pytest.raises(LayoutError, match=entry.id) as exc:
            read()
        assert url in str(exc.value)


def test_odata_rows_that_are_not_objects() -> None:
    entry = _socrata_entry()

    (page,) = odata.pages(entry, _reply(b'{"value": [1, [[2]], {"a": "1"}]}'))
    assert page.records == [{"a": "1"}] and len(page.rejected) == 2
    for body in (b'{"value": [1]}', b'{"value": [[1]]}'):
        with pytest.raises(LayoutError, match="not an object"):
            odata.publisher_fields(entry, _reply(body))


@pytest.mark.parametrize("module", [socrata, odata], ids=["socrata", "odata"])
def test_a_record_too_deep_to_write_as_text_is_refused(module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def too_deep(_values: list[Any]) -> Any:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(socrata, "not_objects", too_deep)
    body = b"[1]" if module is socrata else b'{"value": [1]}'
    with pytest.raises(LayoutError, match="nested too deeply"):
        list(module.pages(_socrata_entry(), _reply(body), max_rows=5))


def test_socrata_over_delivery_is_cut_only_at_max_rows() -> None:
    entry = _socrata_entry()
    rows = [{"a": str(i)} for i in range(12)]

    def publisher(extra: int) -> Any:
        """Sends `extra` rows more than each $limit asks for."""

        def fetch(url: str) -> Any:
            q = dict(parse_qsl(urlsplit(url).query))
            start, limit = int(q["$offset"]), int(q["$limit"])
            return _reply(json.dumps(rows[start : start + limit + extra]).encode())(url)

        return fetch

    def got(**kw: Any) -> list[str]:
        return [r["a"] for p in socrata.pages(entry, publisher(3), **kw) for r in p.records]

    assert got(max_rows=5) == [str(i) for i in range(5)]
    assert got(max_rows=9, page_size=2) == [str(i) for i in range(9)]
    assert got(page_size=2) == [str(i) for i in range(12)]  # every row sent, none twice
    mixed = _reply(b'[{"a": "1"}, 2, 3, {"a": "4"}, 5]')
    (page,) = socrata.pages(entry, mixed, max_rows=2)
    assert page.records == [{"a": "1"}] and len(page.rejected) == 1


def test_socrata_max_pages_in_config_and_not_reported_as_layout_changed() -> None:
    default_cfg = SocrataConfig()
    assert default_cfg.max_pages == socrata.MAX_PAGES
    assert "max_pages" not in default_cfg.model_dump()
    assert SocrataConfig(max_pages=50).model_dump()["max_pages"] == 50

    entry = _socrata_entry()

    def endless(url: str) -> FetchResult:
        return FetchResult(
            url, url, 200, b'[{"a": "1"}, {"a": "2"}]', "application/json", "a" * 64, "2026-01-01T00:00:00Z"
        )

    with pytest.raises(socrata.SocrataPageLimitError) as exc:
        list(socrata.pages(entry, endless, page_size=2, max_pages=3))
    assert exc.value.code != "layout_changed"


# ---------------------------------------------------------------- html


def test_html_counts_text_nodes_against_max_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(html, "MAX_NODES", 5)
    doc = "<div>" + "a<!--c-->" * 6 + "</div>"
    with pytest.raises(html.PageTooLarge):
        html.parse_html(doc)


def test_html_descendant_selector_is_memoized(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = "<div>" * 25 + "<span>x</span>" + "</div>" * 25
    root = html.parse_html(doc)
    calls = 0
    real_matches = html.Compound.matches

    def counted(self: html.Compound, el: html.Element) -> bool:
        nonlocal calls
        calls += 1
        return real_matches(self, el)

    monkeypatch.setattr(html.Compound, "matches", counted)
    assert html.select(root, "section div div div div div span") == []
    # Unmemoized backtracking takes >10,000 calls on 25 nested divs; memoized stays linear (<250).
    assert calls < 250


# ---------------------------------------------------------------- private


def _private_ds() -> Dataset:
    return next(d for d in load_registry() if private.is_private(d))


def test_private_stored_rows_refuses_invalid_partition(tmp_path: Path) -> None:
    ds = _private_ds()
    with pytest.raises(private.PrivateRefused):
        private.stored_rows(tmp_path, ds, "../escape")


def test_private_swap_in_restores_old_on_interrupted_swap_and_purge_deletes_siblings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "private"
    cache = root / "hub" / "src"
    old = cache.with_name(f".{cache.name}.old")
    old.mkdir(parents=True)
    (old / "good.jsonl").write_text('{"a": 1}\n', encoding="utf-8")

    # Interrupted swap: cache is missing, .old has the last good copy, and hub is down.
    def fail_dl(repo: str, token: str, dest: Path) -> str:
        raise RuntimeError("hub down")

    with pytest.raises(RuntimeError, match="hub down"):
        private.swap_in(cache, root, "owner/repo", "tok", fail_dl)
    assert (cache / "good.jsonl").is_file()
    assert not old.exists()

    # purge() must also remove leftover .old and .new sibling folders.
    ds = _private_ds()
    hub = private.hub_cache(tmp_path, ds.id)
    for suffix in (".old", ".new"):
        sib = hub.with_name(f".{hub.name}{suffix}")
        sib.mkdir(parents=True, exist_ok=True)
        (sib / "rows.jsonl").write_text('{"x": 1}\n', encoding="utf-8")
    done = private.purge(tmp_path, ds.id)
    assert done
    assert not hub.with_name(f".{hub.name}.old").exists()
    assert not hub.with_name(f".{hub.name}.new").exists()


def test_xlsx_refuses_a_row_zero_reference() -> None:
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    cells = '<c r="A0"><v>7</v></c><c r="A1"><v>8</v></c>'
    book = _minimal_xlsx(
        f'<worksheet {ns}><sheetData><row r="1">{cells}</row></sheetData></worksheet>', f"<sst {ns}/>"
    )
    with pytest.raises(xlsx.XlsxRefused, match="plain reference"):
        xlsx.read_sheet(
            book,
            "Sheet1",
            Caps(max_uncompressed_bytes=1_000_000, max_ratio=100, max_members=100),
            max_rows=10,
        )
