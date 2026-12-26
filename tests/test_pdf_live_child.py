"""A live pdf_table read parses each report in a child process with memory and time limits (issue #160)."""

from __future__ import annotations

import sys
import zlib

import pytest

from health_data_registry.adapters import pages, pdf_table
from health_data_registry.adapters.pdf_tables import PdfLayoutError
from health_data_registry.isolation import Isolation
from health_data_registry.source_config import PdfTableConfig, PrintedNotes
from tests.adapters.helpers import HOST, Site, entry
from tests.adapters.pdf_fixture import Ruled, Table, render, render_ruled

CFG = PdfTableConfig(index_link_pattern="/reports/.+")
RULED = PdfTableConfig(index_link_pattern="/reports/.+", table={"cells": "ruled", "group_header": None})
RULED_REPORT = render_ruled(Ruled(((("Disease",), ("2025",)), (("Toy pox",), ("1",)))))
RULED_NOTES = RULED.model_copy(update={"printed_notes": PrintedNotes()})
NOTED_REPORT = render_ruled(
    Ruled(((("Disease",), ("2025",)), (("Toy pox",), ("1",))), below=("Note: made up.",))
)
REPORT = render(
    Table(("2024", "2025"), (("Toy group", "Toy pox", ("1", "2")), ("Toy group", "Toy fever", ("3", "*"))))
)


def stream_pdf(chunk: bytes, times: int) -> bytes:
    """A one-page PDF, small on disk, whose compressed content stream expands to ``chunk`` ``times`` over."""
    packer = zlib.compressobj(6)
    packed = b"".join(packer.compress(chunk) for _ in range(times)) + packer.flush()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>",
        b"<< /Length %d /Filter /FlateDecode >>\nstream\n%s\nendstream" % (len(packed), packed),
    ]
    out, offsets = b"%PDF-1.4\n", []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (n, body)
    xref = b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return (
        out
        + b"xref\n0 5\n0000000000 65535 f \n%strailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (
            xref,
            len(out),
        )
    )


def read_live(content: bytes, cfg: PdfTableConfig = CFG) -> pdf_table.Document:
    return pdf_table._read_live(cfg, content, uses=(), url="https://data.example.gov/reports/a.pdf")


@pytest.mark.parametrize(
    ("cfg", "content"),
    [(CFG, REPORT), (RULED, RULED_REPORT), (RULED_NOTES, NOTED_REPORT), (RULED_NOTES, RULED_REPORT)],
    ids=["geometry", "ruled", "notes", "notes not located"],
)
def test_the_child_reads_a_report_exactly_as_this_process_does(cfg: PdfTableConfig, content: bytes) -> None:
    here = pdf_table.read_document(cfg, content, url="https://data.example.gov/reports/a.pdf")
    assert read_live(content, cfg) == here


def test_a_layout_refusal_comes_back_in_its_own_words() -> None:
    with pytest.raises(PdfLayoutError, match="no table headed"):
        read_live(render(Table(("2025",), (("g", "x", ("1",)),), label_header="Other", group_header="Else")))


def test_a_content_stream_that_expands_hugely_is_refused_and_this_process_survives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bomb = stream_pdf(b" " * 2**20, 1100)
    assert len(bomb) < 2_000_000
    small = Isolation(memory_mb=1024, child=pdf_table._report_child)
    monkeypatch.setattr(pdf_table, "reports", lambda: small)
    # The memory limit is enforced on Linux (the hosted server) only; elsewhere the read is refused another way.
    with pytest.raises(PdfLayoutError, match="more memory" if sys.platform.startswith("linux") else ""):
        read_live(bomb)
    assert read_live(REPORT).records and not small.poisoned()


def test_a_page_that_takes_too_long_is_killed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pdf_table, "MAX_PARSE_S", 1)
    with pytest.raises(PdfLayoutError, match="took too long"):
        read_live(stream_pdf(b"0 0 m 1 1 l S\n" * 10_000, 100))
    assert pdf_table.read_document(CFG, REPORT).records


def test_only_a_live_read_leaves_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    index = f"https://{HOST}/toy/data"
    report = f"https://{HOST}/reports/a.pdf"
    site = Site({index: b'<a href="/reports/a.pdf">r</a>', report: REPORT})
    e = entry("pdf_table", {"index_link_pattern": "/reports/.+"}, scope_paths=["/reports/.+"])

    def not_here(*_a: object, **_k: object) -> pdf_table.Document:
        raise AssertionError("parsed in this process")

    monkeypatch.setattr(pdf_table, "read_document", not_here)  # the child has its own, unpatched
    assert [r["Disease"] for p in pages(e, site, live=True) for r in p.records] == ["Toy pox", "Toy fever"]
    with pytest.raises(AssertionError, match="parsed in this process"):
        list(pages(e, site))


def test_the_notes_under_a_table_come_back_from_the_child() -> None:
    found, missed = read_live(NOTED_REPORT, RULED_NOTES), read_live(RULED_REPORT, RULED_NOTES)
    assert (found.notes, found.notes_located) == ("Note: made up.", True)
    assert "Toy pox" in missed.notes and not missed.notes_located
