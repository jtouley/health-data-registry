"""Write a tiny text PDF by hand: Helvetica words at given positions and thin filled bars as cell borders.

Laid out the way a county's Word export prints a case-count table (a header band between two borders, one border
under each row), but every value is made up here. No PDF library is used to write it, so the reader is never fitted
to a particular writer's output.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

WIDTH, HEIGHT = 612.0, 792.0
SIZE, LINE, PAD, BAR = 8.0, 10.0, 4.0, 0.5
GROUP_X, LABEL_X, VALUES_X, VALUE_W = 72.0, 152.0, 280.0, 46.0


@dataclass(frozen=True)
class Table:
    headers: tuple[str, ...]
    rows: tuple[tuple[str, str, tuple[str, ...]], ...]  # (group, label, printed values)
    group_header: str = "Group"
    label_header: str = "Disease"


def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _ops(table: Table) -> list[str]:
    right = VALUES_X + VALUE_W * len(table.headers)
    ops: list[str] = []

    def bar(y_top: float) -> None:  # y measured down from the top of the page, as a reader sees it
        ops.append(f"{GROUP_X:.2f} {HEIGHT - y_top - BAR / 2:.2f} {right - GROUP_X:.2f} {BAR:.2f} re f")

    def text(x: float, y_top: float, s: str) -> None:
        ops.append(f"BT /F1 {SIZE:g} Tf {x:.2f} {HEIGHT - y_top - SIZE:.2f} Td ({_esc(s)}) Tj ET")

    y = 60.0
    text(GROUP_X, y, "Communicable disease report")
    y += 2 * LINE
    bar(y)
    text(GROUP_X + 2, y + PAD, table.group_header)
    text(LABEL_X + 2, y + PAD, table.label_header)
    for i, h in enumerate(table.headers):
        text(VALUES_X + i * VALUE_W + 4, y + PAD, h)
    y += 2 * PAD + LINE
    bar(y)
    for group, label, values in table.rows:
        top = y + PAD
        text(GROUP_X + 2, top, group)
        text(LABEL_X + 2, top, label)
        for i, v in enumerate(values):
            text(VALUES_X + i * VALUE_W + 4, top, v)
        y += 2 * PAD + LINE
        bar(y)
    return ops


def render(table: Table) -> bytes:
    """A one-page PDF of ``table``, with a correct cross-reference table."""
    return _pdf(_ops(table))


# Helvetica's widths, in thousandths of the type size, of what a printed number is made of.
_WIDTHS = {",": 278, ".": 278, "%": 889}


def render_words(
    words: Sequence[tuple[float, float, str]],
    *,
    ends: Sequence[tuple[float, float, str]],
    raw: Sequence[str] = (),
) -> bytes:
    """A one-page PDF of texts at (x, y down from the top): ``words`` start at x, the numbers of ``ends`` end at it.
    ``raw`` adds page operators as written, for what a plain word can't say (its colour, its character spacing)."""
    placed = [*words, *((x - sum(_WIDTHS.get(c, 556) for c in t) * SIZE / 1000, y, t) for x, y, t in ends)]
    return _pdf(
        [
            *(
                f"BT /F1 {SIZE:g} Tf {x:.2f} {HEIGHT - y - SIZE:.2f} Td ({_esc(t)}) Tj ET"
                for x, y, t in placed
            ),
            *raw,
        ]
    )


def _pdf(ops: Sequence[str]) -> bytes:
    content = "\n".join(ops).encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {WIDTH:g} {HEIGHT:g}] "
        "/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>".encode(),
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


# ------------------------------------------------------------------------------------------- ruled tables

CELL_W, LABEL_W = 70.0, 110.0


@dataclass(frozen=True)
class Ruled:
    """A table whose every cell is a stroked box, as CDC's NNDSS annual tables print it. Each cell is a tuple of
    the lines printed in its box (a wrapped header is several lines); the first row is the header."""

    rows: tuple[tuple[tuple[str, ...], ...], ...]
    title: str = ""  # a line printed above the table
    below: tuple[str, ...] = ()  # lines printed under the table, one each


def _ruled_ops(table: Ruled) -> list[str]:
    ops: list[str] = []
    y = 60.0
    if table.title:
        ops.append(f"BT /F1 {SIZE:g} Tf {GROUP_X:.2f} {HEIGHT - 40:.2f} Td ({_esc(table.title)}) Tj ET")
    for row in table.rows:
        height = 2 * PAD + LINE * max(len(c) for c in row)
        x = GROUP_X
        for i, cell in enumerate(row):
            w = LABEL_W if i == 0 else CELL_W
            ops.append(f"{x:.2f} {HEIGHT - y - height:.2f} {w:.2f} {height:.2f} re S")
            for k, line in enumerate(cell):
                ops.append(
                    f"BT /F1 {SIZE:g} Tf {x + 3:.2f} {HEIGHT - y - PAD - SIZE - k * LINE:.2f} Td ({_esc(line)}) Tj ET"
                )
            x += w
        y += height
    for k, said in enumerate(table.below):
        ops.append(
            f"BT /F1 {SIZE:g} Tf {GROUP_X:.2f} {HEIGHT - y - PAD - SIZE - k * LINE:.2f} Td ({_esc(said)}) Tj ET"
        )
    return ops


def render_ruled(*pages: Ruled) -> bytes:
    """A PDF with one ruled table per page (the header repeated on each), its text in WinAnsi (so '—' prints)."""
    contents = ["\n".join(_ruled_ops(t)).encode("cp1252") for t in pages]
    n = len(pages)
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
    font = 3 + 2 * n
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode()]
    for i, content in enumerate(contents):
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {WIDTH:g} {HEIGHT:g}] "
            f"/Resources << /Font << /F1 {font} 0 R >> >> /Contents {4 + 2 * i} 0 R >>".encode()
        )
        objects.append(
            b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream"
        )
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)
