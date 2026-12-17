"""One DOI conference harvest for the crawl-doi.yml workflow (one matrix job per conference).

Usage: python scripts/crawl_doi.py <conference> [--year YYYY|all] [--max-records N] [--no-enrich]

Harvests the conference's year (default: the latest catalogued; `all`: every year its catalog entry lists, oldest
first) into $HDR_LAKE/private/<source>/ with `health-data-registry harvest-doi`, prints the summary, and, when $GITHUB_OUTPUT is set, writes the step outputs the
workflow's upload step reads:

    source=<source id>                    the catalog source, e.g. idweek_abstracts
    folder=<lake>/private/<source id>     what to upload: the year partitions and their manifests (*.jsonl,
                                          *.manifest.json); raw/ beside them holds the API responses
    private_repo=<owner>/<name>           the source's private Hugging Face dataset (naming.private_dataset)
    complete=true|false                   whether every supplement asked for was read to the end
    rows=<n>                              rows written this run, all years together

When $GITHUB_STEP_SUMMARY is set, each year's line goes to the job summary too, so a run that wrote nothing says so
there. It never uploads anything itself and never runs inside the MCP server. Exit 0 on a harvest, 1 when it
stopped (with `all`, the years before the stop are kept in the store).
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from health_data_registry import doi_harvest, naming, private
from health_data_registry.adapters.doi_abstracts import ApiLayoutError
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import load_registry
from health_data_registry.store import lake_root


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("conference")
    p.add_argument(
        "--year", type=_year, default=None, help="a catalogued year, or `all` (default: the latest)"
    )
    p.add_argument("--max-records", type=int, default=None)
    p.add_argument("--no-enrich", action="store_true")
    a = p.parse_args(argv)
    registry, lake = load_registry(), lake_root()
    summaries: list[doi_harvest.HarvestSummary] = []
    try:
        ds = doi_harvest.conference_dataset(registry, a.conference)
        catalogued = sorted({s.year for s in ds.entry.source.supplements})
        years: list[int | None] = list(catalogued) if a.year == ALL else [a.year]
        for year in years:
            summaries.append(
                doi_harvest.harvest(
                    registry, lake, a.conference, year=year, max_records=a.max_records, enrich=not a.no_enrich
                )
            )
            _report(summaries[-1].lines())
    except (doi_harvest.HarvestRefused, private.PrivateRefused, ApiLayoutError, FetchRefused) as e:
        why = e.message if isinstance(e, FetchRefused) else str(e)
        print(f"::error::harvest stopped: {why}", file=sys.stderr)
        _summary([f"**Harvest stopped:** {why}"])
        return 1
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        owner = naming.owner() or naming.DEFAULT_OWNER
        complete = bool(summaries) and all(s.complete for s in summaries)
        with Path(out).open("a", encoding="utf-8") as fh:
            fh.write(f"source={ds.id}\n")
            fh.write(f"folder={private.area(lake, ds.id)}\n")
            fh.write(f"private_repo={naming.private_dataset(ds.id, owner)}\n")
            fh.write(f"complete={'true' if complete else 'false'}\n")
            fh.write(f"rows={sum(s.rows for s in summaries)}\n")
    return 0


ALL = "all"


def _year(text: str) -> int | str:
    if text == ALL:
        return ALL
    try:
        return int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a year or `all`") from None


def _report(lines: Sequence[str]) -> None:
    for line in lines:
        print(line)
    _summary([f"- {line}" for line in lines])


def _summary(lines: Sequence[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with Path(path).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
