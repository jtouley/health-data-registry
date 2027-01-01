"""Made-up workbooks shaped like MDHHS's immunization files, and the pages that link them. Every figure is made up."""

from __future__ import annotations

import hashlib
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from health_data_registry import private_fill
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from health_data_registry.store import RawFetch
from tests.adapters.helpers import zip_bytes

ROOT = Path(__file__).resolve().parents[1]
CARDS, SCHOOLS = "mdhhs_imm_report_cards", "mdhhs_school_imm_status"
_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
BASE = (
    "https://www.michigan.gov/mdhhs/-/media/Project/Websites/mdhhs/Adult-and-Childrens-Services/"
    "Children-and-Families/Immunization-Information/"
)
Cells = dict[str, "str | float"]


def workbook(sheets: dict[str, Cells]) -> bytes:
    """A workbook of the named sheets, each given as its cells by address (text, or a number)."""
    parts: dict[str, bytes] = {}
    names, rels = [], []
    for n, (name, cells) in enumerate(sheets.items(), start=1):
        rows: dict[int, list[tuple[int, str]]] = {}
        for ref, value in cells.items():
            letters = ref.rstrip("0123456789")
            row, column = int(ref[len(letters) :]), 0
            for ch in letters:
                column = column * 26 + ord(ch) - 64
            if isinstance(value, str):
                xml = f'<c r="{ref}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'
            else:
                xml = f'<c r="{ref}"><v>{value}</v></c>'
            rows.setdefault(row, []).append((column, xml))
        data = "".join(
            f'<row r="{r}">{"".join(x for _c, x in sorted(cs))}</row>' for r, cs in sorted(rows.items())
        )
        parts[f"xl/worksheets/sheet{n}.xml"] = (
            f'<worksheet xmlns="{_MAIN}"><sheetData>{data}</sheetData></worksheet>'.encode()
        )
        names.append(f'<sheet name="{name}" sheetId="{n}" r:id="rId{n}"/>')
        rels.append(f'<Relationship Id="rId{n}" Type="worksheet" Target="worksheets/sheet{n}.xml"/>')
    parts["xl/workbook.xml"] = (
        f'<workbook xmlns="{_MAIN}" xmlns:r="{_REL}"><sheets>{"".join(names)}</sheets></workbook>'.encode()
    )
    parts["xl/_rels/workbook.xml.rels"] = (
        f'<Relationships xmlns="{_PKG}">{"".join(rels)}</Relationships>'.encode()
    )
    parts["xl/styles.xml"] = (
        f'<styleSheet xmlns="{_MAIN}"><cellXfs><xf numFmtId="0"/></cellXfs></styleSheet>'.encode()
    )
    return zip_bytes(parts)


def table(rows: list[list[str | float | None]]) -> Cells:
    return {
        f"{chr(65 + c)}{r}": v for r, row in enumerate(rows, 1) for c, v in enumerate(row) if v is not None
    }


def all_counties(mmr: float, extra: dict[str, Cells] | None = None) -> bytes:
    return workbook(
        {
            "Child_Covg": table(
                [
                    ["cntyname", "covgmmr", "MMR_Rank"],
                    ["Bay", mmr, 3],
                    ["Alger", ".", "."],
                    ["Michigan", 70, "."],
                ]
            ),
            "Schools": table([["cntyname", "waiv_K"], ["Bay", 4.5], ["Keweenaw", 50]]),
            **(extra or {}),
        }
    )


def county_card(county: str, mmr: float, as_of: str = "March 5, 2026", extra: Cells | None = None) -> bytes:
    cells: Cells = {
        "A1": "County Quarterly Immunization Report Card",
        "A2": county,
        "G2": f"Data as of: {as_of}",
        "C16": f"{county} (MCIR)",
        "G16": "US Average (NIS Child 2024)",
        "H16": "Your County Rank (n=84)",
        "A23": "1+ MMR",
        "C23": mmr,
        "D23": -0.5,
        "E23": "-",
        "F23": 70,
        "G23": "90.1ᵃ",
        "H23": 3,
        "G50": "Another average",
        "A52": "Percent Waived (K+7+O)",
        "C52": 6.5,
    }
    return workbook({county: {**cells, **(extra or {})}})


def state_card() -> bytes:
    first: Cells = {
        "A1": "Michigan's Statewide Quarterly Immunization Report Card",
        "F3": "CURRENT DATA as of March 5, 2026",
        "B18": "MCIR",
        "E18": "MCIR",
        "D21": "1+ MMR",
        "E21": 70,
        "F21": "90.1",
        "A25": "Hispanic",
        "B25": 61,
    }
    second: Cells = {"B5": "Series", "C5": "2025 Q4", "B6": "4313314*", "C6": "60.0"}
    return workbook({"State Page 1": first, "State Page 2": second})


def school_file(title: str, rows: list[list[str | float | None]], extra: str = "") -> bytes:
    """`extra` heads one more column, which no contract names."""
    head: list[list[str | float | None]] = [[title], ["A made-up note."], [None], [None], [None]]
    head.append(["School Information", None, None, None, "Student Information", None, None, None, None,
                 "Number and Type of Waiver"])  # fmt: skip
    head.append([None] * 9 + ["Total", None, "Medical", None, "Religious", None, "PHIL"])
    head.append(["NAME", "DISTRICT", "TYPE", "COUNTY", "N", "COMP", "%COMP", "PROV", "INCOM", "n", "%", "n", "%",
                 "n", "%", "n", "%"])  # fmt: skip
    cells = table(head + rows)
    if extra:
        cells["R8"] = extra
    # a header label spans its columns, as the files' merged cells do
    cells.update({f"{c}6": "School Information" for c in "BCD"})
    cells.update({f"{c}6": "Student Information" for c in "FGHI"})
    cells.update({f"{c}{r}": v for r, v in ((6, "Number and Type of Waiver"),) for c in "KLMNOPQ"})
    cells.update({"K7": "Total", "M7": "Medical", "O7": "Religious", "Q7": "PHIL"})
    return workbook({"Sheet1": cells})


def school_row(name: str, county: str, waived: float) -> list[str | float | None]:
    return [name, "A District", "Pub", county, 40, 36, 90, 1, 1, 2, waived, 1, 2.5, 0, 0, 1, 2.5]


def site(
    card_mmr: float = 80.0,
    unreadable: str = "",
    *,
    as_of: str = "March 5, 2026",
    card_extra: Cells | None = None,
    schools: list[list[str | float | None]] | None = None,
    school_extra: str = "",
) -> dict[str, bytes]:
    """Each address this site answers, for both sources; `unreadable` links a county card that is not a workbook."""
    reg = load_registry(ROOT)
    links = {
        CARDS: [
            ("Report Card All Data", "County-Immunizations-Report-Card/all.xlsx?rev=1", all_counties(80.0)),
            ("State Level Report Card", "LHD/state.xlsx?rev=1", state_card()),
            (
                "Bay",
                "LHD/Immunization-Report-Cards/Bay.xlsx?rev=1",
                county_card("Bay", card_mmr, as_of, card_extra),
            ),
        ],
        SCHOOLS: [
            (
                "Kindergarten Immunization Status by Building, 2025",
                "School-Waiver-Information/k.xlsx?rev=1",
                school_file(
                    "20205 IMMUNIZATION STATUS OF KINDERGARTEN STUDENTS, MICHIGAN",
                    schools
                    or [
                        school_row("First School", "Gd. Traverse", 5),
                        school_row("Second School", "Bay", 7.5),
                    ],
                    school_extra,
                ),
            )
        ],
    }
    if unreadable:
        links[CARDS].append(
            (unreadable, f"LHD/Immunization-Report-Cards/{unreadable}.xlsx", b"not a workbook")
        )
    out: dict[str, bytes] = {}
    for dataset, files in links.items():
        body = "".join(f'<a href="{BASE}{path}">{text}</a>' for text, path, _b in files)
        out[reg.datasets[dataset].entry.source.api_url] = f"<html><body>{body}</body></html>".encode()
        out.update({BASE + path: content for _t, path, content in files})
    return out


def getter(pages: dict[str, bytes], day: int = 8) -> Any:
    def get(url: str, *_a: Any, **_k: Any) -> RawFetch:
        content = pages[url]
        return RawFetch(
            url=url,
            content=content,
            sha256=hashlib.sha256(content).hexdigest(),
            retrieved_at=datetime(2026, 1, day, tzinfo=UTC),
        )

    return get


class _Clock:
    """A clock that a wait moves, so the pace between files costs the test no time."""

    def __init__(self) -> None:
        self.at = time.time()

    def now(self) -> float:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.at += seconds


_CLOCK = _Clock()


def fill(lake: Path, dataset: str, get: Any) -> private_fill.FillSummary:
    clock = _CLOCK
    ds = load_registry(ROOT).datasets[dataset]
    return private_fill.fill(lake, ds, get, hold_host=False, clock=clock.now, sleep=clock.sleep)


def filled(lake: Path, *, day: int = 8, **kw: Any) -> Engine:
    """Both sources read from the made-up site into a private store, and an engine over it."""
    reg = load_registry(ROOT)
    get = getter(site(**kw), day)
    for dataset in (CARDS, SCHOOLS):
        summary = fill(lake, dataset, get)
        assert summary.failed is None, summary
    return Engine(reg, lake)
