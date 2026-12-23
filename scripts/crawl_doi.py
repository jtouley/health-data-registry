"""One DOI conference harvest for the crawl-doi.yml workflow (one matrix job per conference).

Usage: python scripts/crawl_doi.py <conference> [--year YYYY|all] [--max-records N] [--no-enrich]

Harvests the conference's year (default: the latest catalogued; `all`: every verified year its catalog entry lists,
oldest first; a year the conference doesn't list is skipped, not refused) into $HDR_LAKE/private/<source>/ with
`health-data-registry harvest-doi`, prints the summary, and, when $GITHUB_OUTPUT is set, writes the step outputs
the workflow's upload step reads:

    source=<source id>                    the catalog source, e.g. idweek_abstracts
    folder=<lake>/private/<source id>     what to upload: the year partitions and their manifests (*.jsonl,
                                          *.manifest.json); raw/ beside them holds the API responses
    private_repo=<owner>/<name>           the source's private Hugging Face dataset (naming.private_dataset)
    complete=true|false                   whether every supplement asked for was read to the end
    rows=<n>                              rows written this run, all years together

The first three are written before the harvest starts and the last two when it ends or stops, so the workflow can
upload the years already stored after a stop (each year's partition is written whole, its manifest last).

When $GITHUB_STEP_SUMMARY is set, each year's line goes to the job summary too, so a run that wrote nothing says so
there. It never uploads anything itself and never runs inside the MCP server. Exit 0 on a harvest, 1 when it
stopped.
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
from health_data_registry.research_tags import ResearchTagsError
from health_data_registry.store import lake_root


def _reason(e: Exception) -> str:
    """What the log says stopped the run: for tag rules, what to fix in the settings."""
    if isinstance(e, ResearchTagsError):
        return e.detail
    return e.message if isinstance(e, FetchRefused) else str(e)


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
    except doi_harvest.HarvestRefused as e:
        return _stopped(str(e))
    # Where the rows go is written first, so the workflow uploads the years already stored even after a stop.
    owner = naming.owner() or naming.DEFAULT_OWNER
    _outputs(
        source=ds.id, folder=str(private.area(lake, ds.id)), private_repo=naming.private_dataset(ds.id, owner)
    )
    sups = sorted(ds.entry.source.supplements, key=lambda s: s.year)
    if a.year == ALL:
        # An unverified route is only ever sampled with one record (doi_harvest.harvest), never stored in a fill.
        for s in sups:
            if not s.verified:
                _report([f"{ds.id} {s.year}: skipped, its route isn't verified in the catalog yet"])
        years: list[int | None] = [s.year for s in sups if s.verified]
    elif a.year is not None and a.year not in {s.year for s in sups}:
        # One year asked of every conference: one that doesn't list it has nothing to do, which isn't a failure.
        _report([f"{ds.id} {a.year}: skipped, not a year this conference's catalog entry lists"])
        _outputs(complete="true", rows="0")
        return 0
    else:
        years = [a.year]
    try:
        for year in years:
            summaries.append(
                doi_harvest.harvest(
                    registry, lake, a.conference, year=year, max_records=a.max_records, enrich=not a.no_enrich
                )
            )
            _report(summaries[-1].lines())
    except (
        doi_harvest.HarvestRefused,
        private.PrivateRefused,
        ApiLayoutError,
        FetchRefused,
        ResearchTagsError,
    ) as e:
        _outputs(complete="false", rows=str(sum(s.rows for s in summaries)))
        return _stopped(_reason(e))
    complete = all(s.complete for s in summaries)
    _outputs(complete="true" if complete else "false", rows=str(sum(s.rows for s in summaries)))
    return 0


def _stopped(why: str) -> int:
    print(f"::error::harvest stopped: {why}", file=sys.stderr)
    _summary([f"**Harvest stopped:** {why}"])
    return 1


def _outputs(**values: str) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with Path(out).open("a", encoding="utf-8") as fh:
            fh.writelines(f"{k}={v}\n" for k, v in values.items())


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
