"""Made-up rows for cdc_haicviz_candidemia's stored queries, and what each query says of them."""

from __future__ import annotations

from typing import Any


def _candida(year: int, topic: str, viewby: str, series: str, value: str) -> dict[str, Any]:
    """One made-up candidemia row."""
    return {"yearname": str(year), "topic": topic, "viewby": viewby, "series": series, "value": value}


RECORDS = [
    _candida(2018, "Species", "Area: All", "C. glabrata", "0.3"),
    _candida(2017, "Species", "Area: All", "C. glabrata", "0.2"),
    _candida(2017, "Species", "Area: All", "C. albicans", "0.4"),
    _candida(2017, "Species", "Area: Georgia", "C. glabrata", "0.5"),
    _candida(2018, "Incidence", "All cases", "All cases", "7.5"),
    _candida(2017, "Incidence", "All cases", "All cases", "6.5"),
    _candida(2017, "Incidence", "Age", "All cases", "6.5"),
    _candida(2017, "Mortality", "At hospital discharge", "All cases", "1.5"),
]
# Glabrata's share by year from the pooled sites only, then the all-cases incidence: never a site, another species,
# or the age view's repeat of the total.
EXPECTED = [
    [[2017, 0.2], [2018, 0.3]],
    [[2017, 6.5], [2018, 7.5]],
]
