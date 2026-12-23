"""After a data release: can the server read every source in it? Reports, never blocks.

    python scripts/read_check.py check --server NAME --out check.json [--release TAG] [--private]
    python scripts/read_check.py report --out report.md check.json ...

check: opens the release, asks the hub reader why it would refuse each public source (Hub.why_unreadable), then reads
a few rows of each through the normal read path. With --private it also counts the private stores that can be read
(never naming one, or anything in one). It runs on whatever copy of the project is installed, so the same check runs
for main and for the release tag the online server runs (crawl-report.yml): keep it to calls both have.

report: the plain-words section of the weekly crawl report, from one or more check files. A check whose file is
missing didn't run, and the report says so.
"""

from __future__ import annotations

import argparse
import json
import logging
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from sqlglot import exp

from health_data_registry import private
from health_data_registry.hub import Hub
from health_data_registry.query import Engine
from health_data_registry.registry import Dataset, Registry, load_registry

HUB = "hf://datasets/jtouley/health-data-registry"
SERVERS = {"online": "the online tool", "main": "the next release of the server"}
ROWS = 3
log = logging.getLogger("read_check")

FIXES = {
    "older": "the data release was made before the server's reading of the source changed. Run the weekly refresh "
    "to publish a new release.",
    "newer": "the data release is newer than this server. Release and deploy the server.",
    "not_on_hub": "the data release doesn't hold it. Run the weekly refresh for it.",
    "damaged": "the data release is damaged. Publish a corrected release.",
    "unreachable": "the data hub couldn't be reached during the check. Run the check again.",
    "read": "the release holds it, but reading it failed. See the run log of the check.",
}


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in text.split(".") if p.isdigit())


def _fix(code: str, hub: Any, ds: Dataset) -> str:
    """Which fix a refusal needs."""
    if code == "contract_mismatch":
        held = hub.release().get("sources", {}).get(ds.id, {}).get("contract", {}).get("version", "")
        return "newer" if _version(str(held)) > _version(str(ds.contract.version)) else "older"
    if code == "not_on_hub":
        return "not_on_hub"
    if code == "hub_unreachable":
        return "unreachable"
    return "damaged" if code.startswith("hub_") else "read"


def read_rows(registry: Registry, hub: Any, ds: Dataset, work: Path) -> None:
    """A few rows of one source, as a question would read them. A source whose text is only ever quoted isn't read
    whole, so its file is fetched and checked instead."""
    if ds.contract.excerpt_only:
        hub.snapshot(ds)
        return
    engine = Engine(
        registry=registry, lake=work / "no-local-lake", hub=hub, cache=work, fetch_at_run_time=False
    )
    engine.hosted = True
    try:
        engine.query_sql(exp.select("*").from_(ds.id).limit(ROWS).sql(dialect="duckdb"))
    finally:
        engine.close()


def check_source(
    registry: Registry, hub: Any, ds: Dataset, work: Path, read: Callable[..., None]
) -> str | None:
    """None when the source can be read, else which fix it needs."""
    try:
        refusal = hub.why_unreadable(ds)
        if refusal is not None:
            print(f"{ds.id}: refused ({refusal.code})")
            return _fix(refusal.code, hub, ds)
        read(registry, hub, ds, work)
    except Exception as e:
        # The source id, the error's type and its code only: a message could quote more than this public log may.
        print(f"{ds.id}: {type(e).__name__} {getattr(e, 'code', '')}".rstrip())
        log.debug("%s could not be read", ds.id, exc_info=True)
        return _fix(str(getattr(e, "code", "")), hub, ds)
    return None


def private_stores(registry: Registry, work: Path, read: Callable[..., Any]) -> dict[str, int]:
    """How many private stores there are and how many can be read."""
    stores = [d for d in registry if d.entry.private_store]
    readable = 0
    for ds in stores:
        try:
            readable += read(work / "private-lake", ds) is not None
        except Exception as e:
            print(f"a private store: {type(e).__name__} {getattr(e, 'code', '')}".rstrip())
            log.debug("a private store could not be read", exc_info=True)
    return {"total": len(stores), "readable": readable}


def check(
    registry: Registry,
    hub: Any,
    work: Path,
    *,
    server: str,
    with_private: bool = False,
    read: Callable[..., None] = read_rows,
    read_store: Callable[..., Any] = private.read_rows,
) -> dict[str, Any]:
    release = hub.revision()
    public = [d for d in registry if d.entry.hosting == "public"]
    problems = {}
    for ds in public:
        if why := check_source(registry, hub, ds, work, read):
            problems[ds.id] = why
    out: dict[str, Any] = {"server": server, "release": release, "sources": len(public), "problems": problems}
    if with_private:
        out["private"] = private_stores(registry, work, read_store)
    return out


def report(checks: Mapping[str, Mapping[str, Any] | None]) -> str:
    """The report's section: per server, how many sources it can't read, which, and what fixes each."""
    lines = ["### Can every source be read?", ""]
    for server, name in SERVERS.items():
        got = checks.get(server)
        if got is None:
            lines.append(
                f"- **The check of {name} didn't run**, so nothing is known about it. See this run's log."
            )
            continue
        problems, total, release = got["problems"], got["sources"], got["release"]
        if not problems:
            lines.append(f"- {name.capitalize()} can read all {total} public sources ({release}).")
        else:
            lines.append(
                f"- **{name.capitalize()} can't read {len(problems)} of {total} sources** ({release}):"
            )
        for fix in dict.fromkeys(problems.values()):
            ids = sorted(i for i, f in problems.items() if f == fix)
            lines.append(f"  - {', '.join(ids)}: {FIXES[fix]}")
        if stores := got.get("private"):
            lines.append(f"  - Private stores read: {stores['readable']} of {stores['total']}.")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Can the server read every source in a data release?")
    sub = ap.add_subparsers(dest="command", required=True)
    one = sub.add_parser("check")
    one.add_argument("--server", choices=list(SERVERS), required=True)
    one.add_argument("--release", default="", help="a release tag; default: the newest")
    one.add_argument("--private", action="store_true")
    one.add_argument("--out", type=Path, required=True)
    many = sub.add_parser("report")
    many.add_argument("--out", type=Path, required=True)
    many.add_argument("checks", nargs="*", type=Path)
    args = ap.parse_args(argv)
    if args.command == "report":
        got = [json.loads(p.read_text(encoding="utf-8")) for p in args.checks if p.is_file()]
        args.out.write_text(report({c["server"]: c for c in got}), encoding="utf-8")
        return 0
    # The package's own warnings name private datasets, and this log is public.
    logging.getLogger("health_data_registry").setLevel(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        url = f"{HUB}@{args.release}" if args.release else HUB
        got_one = check(
            load_registry(), Hub(url=url, cache=work), work, server=args.server, with_private=args.private
        )
    args.out.write_text(json.dumps(got_one, indent=1, sort_keys=True), encoding="utf-8")
    print(report({args.server: got_one}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
