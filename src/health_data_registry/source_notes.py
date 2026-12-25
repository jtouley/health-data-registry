"""Save each source's own notes (codebook, technical notes, data dictionary, footnotes) with every refresh.

    python -m health_data_registry.source_notes --previous DIR --out DIR [--sources '["id", ...]']

What is read is what the catalog and the contracts already declare: ``codebook_url``, each contract's
``businessDefinition`` addresses and an AtlasPlus source's codebook and notes. There is no second list. An address
shared by several sources is read once a run, under the sources' own hosts, pace and refusal rules, and robots.txt
as the access policy reads it; a source read with the browser has its own pages read the same way. who.int is never
read by this job.

Copies go to a private dataset only (restricted sources' notes are among them, hard rule 10): every new sha256 is
kept as ``raw/<sha256>``, and each run adds ``log/<run>.ndjson``. A page that can't be read is recorded and the last
good copy stays. When a page's words change, the run names the sources whose contracts may quote them, so someone
reads them again; a contract is never changed from here (hard rules 1 and 9).

It never stops the data: nothing waits for this job. Its annotations are what the weekly crawl report shows
(crawl_slo.py): counts and catalogued source ids, which are public.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from health_data_registry import editions, private_settings
from health_data_registry.adapters.html import PageTooLarge, parse_html
from health_data_registry.crawl import Robots
from health_data_registry.editions import Row, host_of
from health_data_registry.registry import Dataset, Registry, definitions, load_registry

TITLE: Final = "Publisher notes"  # the annotations' title, which crawl_slo.py looks for
# The longest a run may take: far more than every declared page needs at the pace.
BUDGET_S: Final = 3600.0


def addresses(ds: Dataset) -> list[str]:
    """Where one source's notes are, from its own catalog entry and contract."""
    out = [ds.entry.codebook_url]
    if cfg := ds.entry.source.dashboard_export:
        out += [cfg.atlasplus.codebook_url, cfg.atlasplus.notes_url]
    out += definitions(ds.contract.raw, kinds=("businessDefinition",))
    return list(dict.fromkeys(out))


def declared(datasets: Iterable[Dataset]) -> dict[str, list[str]]:
    """Each declared address once, with the sources that declare it."""
    out: dict[str, set[str]] = {}
    for ds in datasets:
        for url in addresses(ds):
            out.setdefault(url, set()).add(ds.id)
    return {url: sorted(ids) for url, ids in sorted(out.items())}


def wording(content: bytes, content_type: str | None) -> str:
    """A digest of what a reader reads, so a page that only changes its plumbing is not called a change: a web
    page's visible text, a JSON document's strings (a portal's usage counts and cached column statistics left out),
    and any other file's bytes."""
    head = content[:512].lstrip().lower()
    try:
        if head.startswith((b"<!doctype", b"<html")) or "html" in (content_type or ""):
            text = parse_html(content).text()
        elif head.startswith((b"{", b"[")):
            text = "\n".join(_strings(json.loads(content)))
        else:
            return hashlib.sha256(content).hexdigest()
    except (ValueError, PageTooLarge, RecursionError):
        return hashlib.sha256(content).hexdigest()
    return hashlib.sha256(text.encode()).hexdigest()


def _strings(node: Any) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, Mapping):
        return [s for k, v in sorted(node.items()) if k != "cachedContents" for s in _strings(v)]
    if isinstance(node, list):
        return [s for v in node for s in _strings(v)]
    return []


@dataclass
class Result:
    declared: int = 0
    read: int = 0
    unread: dict[str, set[str]] = field(
        default_factory=dict
    )  # why -> the sources it left without a fresh copy
    changed: set[str] = field(default_factory=set)
    changed_data: set[str] = field(default_factory=set)  # ...where a file that also holds data changed
    failed: int = 0


def _kind(url: str) -> str:
    suffix = url.split("?")[0].rsplit(".", 1)[-1].lower()
    return suffix if suffix in ("pdf", "xlsx", "xls", "docx", "doc", "csv") else ""


def _read_one(
    url: str,
    before: Row,
    *,
    hosts: frozenset[str],
    robots: Robots,
    browser: bool,
    reader: Callable[..., editions.Read],
) -> editions.Read:
    if not url.startswith("https://"):
        return editions.Read("failed", reason="not an https address")
    got = reader(
        url, hosts=hosts, robots=robots, browser=browser,
        etag=before.get("etag"), last_modified=before.get("last_modified"),
    )  # fmt: skip
    if got.result is not None and editions.not_the_file(_kind(url), got.result.content):
        return editions.Read("failed", reason="a web page came back in place of the file")
    return got


def _record(
    url: str, got: editions.Read, ids: list[str], before: Row, store: editions.Editions, out: Result
) -> Row:
    """Keep a new edition and count the answer; returns what the log row adds to it. A workbook or table that
    changed is noted apart: it holds data as well as notes."""
    extra: Row = {"sources": ids}
    if got.result is not None:
        store.keep(got.result)
        extra["wording"] = wording(got.result.content, got.result.content_type)
        if before and before.get("wording") != extra["wording"]:
            (out.changed_data if _kind(url) in ("xlsx", "xls", "csv") else out.changed).update(ids)
        out.read += 1
    elif got.status == "unchanged":
        extra |= {k: before[k] for k in ("sha256", "wording", "etag", "last_modified") if k in before}
        out.read += 1
    else:
        out.failed += 1
        out.unread.setdefault(got.reason or got.status, set()).update(ids)
    return extra


def save(
    registry: Registry,
    sources: Sequence[str],
    history: Sequence[Row],
    store: editions.Editions,
    *,
    now: datetime,
    net: editions.Net | None = None,
) -> Result:
    """Read every declared address of the named sources once, keep what is new and log each."""
    net = net or editions.Net()
    datasets = [registry.get(i) for i in sources]
    wanted = declared(datasets)
    hosts = frozenset(host_of(u) for u in wanted if u.startswith("https://")) - {""}
    robots = editions.access_policy(hosts, datasets, budget_s=BUDGET_S, sleep=net.sleep, clock=net.clock)
    browser_hosts = {d.entry.source.host for d in datasets if d.entry.source.browser}
    last_good = {r["url"]: r for r in history if r.get("sha256")}
    out = Result(declared=len(wanted))
    for url, ids in wanted.items():
        before = last_good.get(url, {})
        got = _read_one(
            url, before, hosts=hosts, robots=robots, browser=host_of(url) in browser_hosts,
            reader=net.reader or editions.read,
        )  # fmt: skip
        extra = _record(url, got, ids, before, store, out)
        store.log(editions.row(url, got, now=now) | extra)
    store.changes(
        {
            "changed_sources": sorted(out.changed),
            "changed_data_files": sorted(out.changed_data),
            "robots_overrides": list(robots.robots_overrides),
        }
    )
    return out


def messages(result: Result, sources: Sequence[str]) -> list[str]:
    """The run's words for the weekly report: counts and catalogued source ids, never an address."""
    lines = [
        f"{result.declared} declared notes addresses for {len(sources)} sources: {result.read} read, "
        f"{result.failed} not read."
    ]
    lines += [
        f"Not read ({why}), so the last good copy stands: {', '.join(sorted(ids))}."
        for why, ids in sorted(result.unread.items())
    ]
    if result.changed:
        lines.append(
            "Notes changed, so re-read the wording the contracts quote from them: "
            f"{', '.join(sorted(result.changed))}."
        )
    if result.changed_data:
        lines.append(
            "A file that holds both data and notes changed (often only its data), so check its notes: "
            f"{', '.join(sorted(result.changed_data))}."
        )
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Save each source's own notes")
    ap.add_argument("--previous", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--sources", default="", help="a JSON list of catalog ids; default: every source")
    args = ap.parse_args(argv)
    now = datetime.now(UTC)
    with private_settings.quiet_logs():
        registry = load_registry()
        sources = json.loads(args.sources) if args.sources else sorted(registry.datasets)
        history = editions.rows(sorted(args.previous.glob("**/log/*.ndjson")))
        stamp = editions.run_stamp(now, os.environ.get("GITHUB_RUN_ID", ""))
        store = editions.Editions(args.out, stamp, (str(r["sha256"]) for r in history if r.get("sha256")))
        result = save(registry, sources, history, store, now=now)
    for line in messages(result, sources):
        print(f"::notice title={TITLE}::{line}")
    if result.declared and not result.read:
        print("::error::no notes page could be read", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
