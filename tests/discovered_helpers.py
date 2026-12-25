"""A synthetic discovery run and Michigan index as discovered.py reads them from a local folder. Shared by
tests/test_discovered.py and the ingest smoke test (tests/ingest_smoke_helpers.py)."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from health_data_registry import discovery


def candidate(i: str, name: str, description: str = "Weekly counts by state.", **over: Any) -> dict[str, Any]:
    return {"domain": "data.cdc.gov", "id": i, "name": name, "description": description,
            "columns": over.get("columns", ["state", "week", "cases"]), "updated": over.get("updated", "2026-12-10T00:00:00.000Z"),
            "category": "Surveillance", "license": "Public Domain", "link": f"https://data.cdc.gov/d/{i}"}  # fmt: skip


def scored_row(config: discovery.Config, i: str, name: str, **over: Any) -> dict[str, Any]:
    row = {
        "id": i, "domain": "data.cdc.gov", "name": name, "infectious": "0.99", "role": "surveillance",
        "role_p": "0.9", "population_level": "0.98", "suppression": "0.8", "usefulness": "3.5",
        "updated": "2026-12-10T00:00:00.000Z", "link": f"https://data.cdc.gov/d/{i}", "known": "false",
        "description_cut": "false", "screened_at": "2026-12-17T03:50:00+00:00", "model": config.model,
        "screen_version": config.screen_version,
    }  # fmt: skip
    return row | over


def write_index(folder: Path, config: discovery.Config, scored: list[dict[str, Any]], cands: list[dict[str, Any]],
           michigan: list[dict[str, str]] | None = None) -> None:  # fmt: skip
    latest = folder / "discovery" / "latest"
    latest.mkdir(parents=True)
    with (latest / "scored.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=config.columns(), extrasaction="ignore")
        w.writeheader()
        w.writerows(scored)
    (latest / "candidates.json").write_text(json.dumps(cands), encoding="utf-8")
    (latest / "run.json").write_text(
        json.dumps({"started_at": "2026-12-17T03:41:00+00:00"}), encoding="utf-8"
    )
    if michigan is not None:
        (folder / "latest").mkdir()
        with (folder / "latest" / "sources.csv").open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(michigan[0]))
            w.writeheader()
            w.writerows(michigan)


MICHIGAN = [
    {"jurisdiction": "Detroit", "level": "city", "publisher": "Detroit Health Department",
     "name": "Measles Dashboard", "url": "https://example.detroitmi.gov/measles", "platform": "tableau",
     "topics": "measles; MMR coverage", "geography": "City of Detroit", "years": "2019-2026",
     "update_cadence": "monthly", "access": "browser_only", "export_route": "", "suppression_notes": "'<6' cells",
     "terms_or_licence_as_stated": "none stated", "priority": "1"},
]  # fmt: skip
