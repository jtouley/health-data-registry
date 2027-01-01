"""Can the Hugging Face token the crawl jobs get reach their datasets? (check-crawl-keys.yml, job hugging-face)

    HF_TOKEN=... python scripts/check_crawl_token.py

One `auth_check` per private or ops dataset: a GET that changes nothing. Nothing is written, uploaded or created.
The dataset names come from naming.py, from the job lists the workflows run and from refresh.yml's own
`naming ops <job>` calls, so none is written here. A blocked source is left out. Not checked: the refresh's private
hand-off bucket, and `hub-publish`'s own token with the datasets only that job uses. The run is
public, so it prints counts by workflow only: no token, no dataset name, nothing Hugging Face answered. Exit 1
unless every dataset passes.
"""

from __future__ import annotations

import logging
import os
import re
import warnings
from collections import Counter
from pathlib import Path
from typing import Any, Final

import yaml

from health_data_registry import (
    ingest,
    kept_live,
    naming,
    openalex_harvest,
    private_settings,
    sitemaps,
)
from health_data_registry.landing import ingestion
from health_data_registry.registry import Registry, load_registry

INGEST: Final = {
    "crawl-croi.yml": "listing",
    "crawl-doi.yml": "harvest",
    "crawl-openalex.yml": "lookup",
    "fill-private.yml": "fill",
    "fill-dashboards.yml": "dashboard",
}
READS_ONLY: Final = "crawl-report.yml"
REFRESH: Final = "refresh.yml"
WORKFLOWS: Final = Path(__file__).resolve().parents[1] / ".github" / "workflows"
NAMED_OPS: Final = re.compile(r"health_data_registry\.naming ops ([a-z0-9-]+)")

NO_WRITE: Final = "no write access"
NOT_FOUND: Final = "not found or no access"
NOT_CHECKED: Final = "not checked (rate limit or outage)"


def datasets(registry: Registry) -> dict[str, set[str]]:
    """The private and ops datasets each crawl workflow uses, by workflow file."""
    config = ingestion(registry.root)
    if config is None:
        raise ingest.IngestRefused("control_plane/ingestion.yaml is missing")
    owner = naming.private_owner()
    used: dict[str, set[str]] = {}
    for workflow, kind in INGEST.items():
        repos = used[workflow] = set()
        for name in ingest.jobs(registry, kind, scheduled=True):
            ds = ingest.dataset(registry, name)
            held = ingest.storage(None, Path(), ds, ingest.members(registry, ds), config.crawl)
            repos |= {held.state, *(naming.private_dataset(s, owner) for s in held.stores)}
            if kind == "lookup":  # it also reads the stores whose records it looks up
                seeds = openalex_harvest.seed_stores(registry, ds)
                repos |= {naming.private_dataset(s, owner) for s in seeds}
    # keep-live keeps every source's saved tables in one dataset, with no crawl state of its own.
    used["keep-live.yml"] = {naming.private_dataset(kept_live.DATASET, owner)}
    index = naming.ops_dataset(private_settings.JOB, owner)
    copies = naming.ops_dataset(sitemaps.OPS_JOB, owner)
    used["dashboard-scan.yml"] = {index, copies}
    used["document-watch.yml"] = {index}
    used["sitemaps.yml"] = {index, copies}
    used["golden.yml"] = {naming.ops_dataset("golden", owner)}
    used[REFRESH] = {naming.ops_dataset(job, owner) for job in refresh_ops()}
    # Every job that reads publishers shares one record of each host (ingest.HostState): the ingests write it, and
    # the others read its refusals.
    hosts = naming.ops_dataset(ingest.HOST_STATE, owner)
    for workflow in (*INGEST, "keep-live.yml", "dashboard-scan.yml", "document-watch.yml", "sitemaps.yml",
                     "live-checks.yml"):  # fmt: skip
        used[workflow] = used.get(workflow, set()) | {hosts}
    # A blocked source's store may never have been created, and no job fails without it.
    used[READS_ONLY] = {
        naming.private_dataset(d.id, owner)
        for d in registry
        if d.entry.private_store and not (d.entry.history and d.entry.history.blocked)
    }
    return used


def refresh_ops() -> set[str]:
    """The ops datasets that refresh.yml's jobs outside `hub-publish` name: that environment has its own token."""
    workflow = yaml.safe_load((WORKFLOWS / REFRESH).read_text(encoding="utf-8"))
    return {
        name
        for job in workflow["jobs"].values()
        if job.get("environment") != "hub-publish"
        for step in job.get("steps", [])
        for name in NAMED_OPS.findall(step.get("run", ""))
    }


def access(api: Any, repo: str, *, write: bool) -> str | None:
    """None when the token has the access, else which of the three failures it is."""
    try:
        api.auth_check(repo, repo_type="dataset", write=write)
    except Exception as e:  # huggingface_hub's and httpx's errors; none is printed
        status = getattr(getattr(e, "response", None), "status_code", None)
        if status == 403 and write:
            return NO_WRITE
        return NOT_FOUND if status in (401, 403, 404) else NOT_CHECKED
    return None


def check(api: Any, used: dict[str, set[str]]) -> tuple[bool, list[str]]:
    """(whether everything passed, a line per workflow)."""
    passed, lines = True, []
    for workflow, repos in sorted(used.items()):
        write = workflow != READS_ONLY
        failed = Counter(why for r in sorted(repos) if (why := access(api, r, write=write)))
        verb = "written" if write else "read"
        line = f"{workflow}: {len(repos) - failed.total()} of {len(repos)} datasets can be {verb}"
        if failed:
            passed = False
            line += " (" + ", ".join(f"{why}: {n}" for why, n in sorted(failed.items())) + ")"
        if workflow == REFRESH:
            line += "; its private bucket is not checked"
        lines.append(line)
    return passed, lines


def main(api: Any = None) -> int:
    token = os.environ.get("HF_TOKEN", "")
    if not token:
        print("::error::This job got no Hugging Face token. Add one to the crawl environment.")
        return 1
    # The jobs send the token as it is saved, so it is never trimmed here to make it pass.
    if any(c.isspace() or not c.isprintable() for c in token):
        print(
            "::error::The Hugging Face token can't be sent as it is saved. Add it to the crawl environment again, "
            "with no space or line break."
        )
        return 1
    # A library's own log or warning could quote a request or an answer, and this log is public.
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    if api is None:
        from huggingface_hub import HfApi

        api = HfApi(token=token)
    passed, lines = check(api, datasets(load_registry()))
    print("\n".join(lines))
    print("This can't tell whether the token came from the crawl environment or from the repository.")
    if not passed:
        print("::error::The Hugging Face token the crawl jobs get can't reach every dataset they use.")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
