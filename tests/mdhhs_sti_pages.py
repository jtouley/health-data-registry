"""Synthetic MDHHS STI trend pages (tests only): the layout of vitalstats.michigan.gov's STDMasterTrends.asp as read
on 2026-12-11, with made-up figures. No byte comes from MDHHS (hard rule 5; michigan.gov's terms forbid copying).

``page(area_type, area_code, statistic)`` builds one page: a heading naming the place and statistic, one table id TC
with a Gender column and the years 2001-2024, four sections (one per infection) each spanning the year columns, the
sex rows (Total, Male, Female, and on case pages Female/Male Ratio) and a blank footer row. Rate cells carry the
margin after the separator MDHHS's server sends (U+FFFD); some cells print '*' or '-' as MDHHS does.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

YEARS = list(range(2001, 2025))
INFECTIONS = ("Chlamydia", "Gonorrhea", "Primary &amp; Secondary Syphilis", "All Syphilis")
PLACES = {
    ("S", "0"): "Michigan",
    ("C", "82"): "Wayne County, Michigan",
    ("C", "42"): "Keweenaw County, Michigan",
}


def _cell(statistic: str, base: int, year: int, sex: str) -> str:
    if base < 10 and year % 3 == 0:
        return "-&nbsp;&nbsp;&nbsp;&nbsp;"  # MDHHS's dash: a quantity of zero
    if base < 10 and statistic == "R":
        return "*&nbsp;&nbsp;&nbsp;&nbsp;"  # MDHHS's asterisk: not reliable or precise enough to print
    n = base + (year - 2000) * (3 if sex == "Total" else 1)
    if sex == "Female/Male Ratio":
        return f"{1 + (year % 5) / 10:.1f}"
    if statistic == "N":
        return f"{n:,}"
    return f'{n / 10:.1f}<span class="ci">�{n / 100:.1f}</span>\n'


def page(area_type: str, area_code: str, statistic: str, place: str = "") -> bytes:
    """``place`` names a county that PLACES doesn't hold."""
    place = place or PLACES[(area_type, area_code)]
    word, link = ("Number", "Numbers") if statistic == "N" else ("Rate", "Rates")
    scale = {"0": 2000, "82": 900, "42": 1}.get(area_code, 500)
    head = "".join(f'<th valign="middle"> {y} </th>' for y in YEARS)
    body = []
    for i, inf in enumerate(INFECTIONS):
        body.append(
            f'<tr class="subtotal"><td>&nbsp;</td><td class="Centered" colspan="24"> {word} of {inf} Cases  '
            f'(<a href="STDTrendsByAge.asp?ActiveSTD=C" class="lnavButton">{link} by Age</a>'
            '<span class="arrow-e"></span>)</td></tr>'
        )
        sexes = ["Total", "Male", "Female"] + (["Female/Male Ratio"] if statistic == "N" else [])
        for sex in sexes:
            base = max(1, scale // (i + 1)) if scale > 1 else 1
            cells = "".join(f"<TD>{_cell(statistic, base, y, sex)}</td>" for y in YEARS)
            cls = ' class="subtotal"' if sex == "Total" else ""
            body.append(f'<tr{cls}><TD Class="leftaligned">{sex}</td>{cells}</tr>')
    foot = '<tfoot><tr class="footer">' + '<td class="footer">&nbsp;</td>' * 25 + "</tr></tfoot>"
    return (
        '<!DOCTYPE HTML><meta charset="UTF-8"><html><body><article>'
        f"<h2>{word} of Chlamydia, Gonorrhea and Syphilis Cases <br> by Sex<br> {place} Residents, 2001-2024</h2>"
        f'<table align="center" id="TC" class="GreenDeath"><thead><tr><th>Gender</th>{head}</tr></thead>'
        f"<tbody>{''.join(body)}</tbody>{foot}</table>"
        "<p><b>Notes:</b><br>Asterisk (*) indicates that data do not meet standards of reliability or precision."
        "<br>A dash (&quot;&ndash;&quot;) indicates quantity zero.</p></article></body></html>"
    ).encode()


def url(area_type: str, area_code: str, statistic: str) -> str:
    return (
        "https://vitalstats.michigan.gov/osr/std/STDMasterTrends.asp?"
        f"AreaCode={area_code}&AreaType={area_type}&ActiveGender=T&Stat={statistic}"
    )


def site_pages() -> dict[str, bytes]:
    """Every synthetic page, by the address the catalog's template names."""
    return {url(t, c, s): page(t, c, s) for (t, c) in PLACES for s in "NR"}


def read_live(reg: Any) -> Any:
    """The registry with mdhhs_sti_county read live from the publisher, as it shipped before the maintainer's decision
    of 11 Dec 2026 put it in a private store: the scoped live read (#593) stays a capability of any source that
    declares page places, and this is the one source that does, so its tests run on this copy."""
    ds = reg.datasets["mdhhs_sti_county"]
    live = replace(ds, entry=ds.entry.model_copy(update={"private_store": False}))
    return replace(reg, datasets={**reg.datasets, "mdhhs_sti_county": live})
