"""One source's refresh in the weekly run: why it failed, when it is asked again, and the run's ledger.

The weekly refresh (.github/workflows/refresh.yml) runs each public source in its own job, so one publisher's
failure never holds back another. This module is what each job and the final publish job share:

- **Failure kinds.** ``failure_kind`` sorts a failure into one kind (a rate limit, a block, a timeout, a DNS or TLS
  failure, a publisher 5xx, schema drift, a data-rule failure, ...) by walking the exception and its causes. The
  kind, not the source, decides what happens next: config/refresh.yaml maps each kind to retry, park or report.
- **Deferred rounds.** A transient failure is asked again later in the same job, after a backoff (or the
  publisher's Retry-After, when longer), plus a share of a spread fixed by the source's id so sources on one host
  don't wake together; never past the job's deadline. This is the usual practice for polite clients: honour
  Retry-After (RFC 9110, 10.2.3), back off exponentially, add jitter. Each attempt goes through the same fetcher
  rules as any refresh (access.py: pace, robots.txt, one crawler per host), so a retry can't ask sooner than the
  pace allows.
- **Parking.** A source still failing, or one whose kind says park, gets a not-before time and is asked again by
  the first scheduled or dispatched run after it (``plan``).
- **Report, not retry.** A schema or data-rule failure would fail the same way again: the last good copy is
  carried forward with the reason and the next weekly run tries afresh (ADR 0018; #243 makes data rules qualify
  rather than hold back, after which a data-rule failure stops occurring).
- **The ledger.** Every source's end status for the run (ok, parked, failed, or skipped while parked), with its
  kind, plain reason, attempts and not-before time. The publish job merges the jobs' outcomes into it, keeps it as
  the run's artifact (the next run plans from it) and appends it to the private ops log (lake/ops), and the job
  summary and the failure issue are written from it.

Every number used here is config with declared defaults (config/refresh.yaml, hard rule 16).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

CONFIG_PATH = Path("config/refresh.yaml")
LEDGER_LOG = "refresh_ledger.jsonl"  # appended in the ops folder, beside the release gate's logs
REASON_MAX = 300
Disposition = Literal["retry", "park", "report"]
Status = Literal["ok", "parked", "failed", "skipped"]
_ID = re.compile(r"^[a-z][a-z0-9_]{1,62}$")


class RefreshConfigError(ValueError):
    """config/refresh.yaml can't be used; the message says why. Nothing is fetched on a guess."""


# ---------------------------------------------------------------------------------------------------- config


class Retry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    rounds: int = Field(ge=0, le=10)
    backoffs_s: tuple[float, ...] = Field(min_length=1)
    spread_s: float = Field(ge=0)
    max_wait_s: float = Field(gt=0)
    deadline_s: float = Field(gt=0)

    @field_validator("backoffs_s")
    @classmethod
    def _positive(cls, v: tuple[float, ...]) -> tuple[float, ...]:
        if any(b < 0 for b in v):
            raise ValueError("a backoff is a number of seconds, never negative")
        return v

    def backoff(self, round_: int) -> float:
        return self.backoffs_s[min(round_, len(self.backoffs_s) - 1)]


class Park(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    after_s: float = Field(gt=0)
    max_after_s: float = Field(gt=0)


KINDS = (
    "rate_limited", "server_error", "timeout", "connect", "dns", "tls", "blocked", "http_error", "schema_drift",
    "data_rule", "gate_held", "dormant", "job_lost", "unknown",
)  # fmt: skip


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Literal[1]
    retry: Retry
    park: Park
    kinds: dict[str, Disposition]

    @field_validator("kinds")
    @classmethod
    def _every_kind(cls, v: dict[str, Disposition]) -> dict[str, Disposition]:
        missing, extra = set(KINDS) - set(v), set(v) - set(KINDS)
        if missing or extra:
            raise ValueError(
                "kinds must name every failure kind once"
                + (f"; missing {', '.join(sorted(missing))}" if missing else "")
                + (f"; unknown {', '.join(sorted(extra))}" if extra else "")
            )
        return v

    def disposition(self, kind: str) -> Disposition:
        return self.kinds.get(kind, self.kinds["unknown"])


def load_config(path: Path) -> Config:
    try:
        return Config.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, yaml.YAMLError, ValidationError) as e:
        raise RefreshConfigError(f"{path} can't be used ({e}); fix it in a pull request") from e


# ---------------------------------------------------------------------------------------------- failure kinds


def causes(e: BaseException) -> Iterator[BaseException]:
    """The exception, then each cause or context it was raised from (each at most once)."""
    seen: set[int] = set()
    cur: BaseException | None = e
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ or cur.__context__


def failure_kind(e: BaseException) -> str:
    """One kind for a failed refresh, the first that fits, outermost exception first. Reads only the exception
    types and the fetcher's own codes and statuses, never a source."""
    from health_data_registry.access import Dormant
    from health_data_registry.adapters.errors import LayoutError
    from health_data_registry.deadline import DeadlineExceeded
    from health_data_registry.fetch import FetchRefused
    from health_data_registry.quality import QualityBlocked
    from health_data_registry.staging import ContractLayoutRefused, PublisherDataRefused

    chain = list(causes(e))
    for c in chain:
        if isinstance(c, Dormant):
            return "dormant"
        if isinstance(c, QualityBlocked | PublisherDataRefused):
            return "data_rule"
        if isinstance(c, LayoutError | ContractLayoutRefused | SchemaDrift):
            return "schema_drift"
        if isinstance(c, FetchRefused):
            status = c.status or 0
            if status == 429 or c.code == "rate_limited":
                return "rate_limited"
            if c.code == "blocked" or c.code == "robots_disallowed" or status in (401, 403):
                return "blocked"
            if status >= 500:
                return "server_error"
            if c.code in ("timeout", "crawl_delay_budget"):
                return "timeout"
            if c.code == "dns_failed":
                return "dns"
            if c.code == "tls_error":
                return "tls"
            if c.code in ("connect_failed", "proxy_error"):
                return "connect"
            return "http_error" if status else "unknown"
        if isinstance(c, DeadlineExceeded | TimeoutError):
            return "timeout"
    return "unknown"


def retry_after(e: BaseException) -> float | None:
    """How long the publisher asked us to wait (Retry-After on a 429 or 503), if it said."""
    from health_data_registry.fetch import FetchRefused

    for c in causes(e):
        if isinstance(c, FetchRefused) and c.retry_after is not None:
            return max(0.0, float(c.retry_after))
    return None


def plain_reason(e: BaseException) -> str:
    """The failure in the words it was raised with (the fetcher's and the checks' messages are plain), one line,
    any credential stripped from a link in it, cut to a readable length."""
    from health_data_registry.access import redact_url

    text = " ".join(str(e).split()) or type(e).__name__
    text = re.sub(r"https://\S+", lambda m: redact_url(m.group(0)), text)
    return text if len(text) <= REASON_MAX else text[: REASON_MAX - 1] + "…"


class SchemaDrift(ValueError):
    """The publisher no longer serves a field the contract reads (check-contracts)."""


# ---------------------------------------------------------------------------------------------- one source


@dataclass(frozen=True)
class Outcome:
    """One source's end status for a run (a ledger row)."""

    source: str
    status: Status
    at: str
    kind: str | None = None
    reason: str | None = None
    attempts: int = 0
    not_before: str | None = None
    snapshot_id: str | None = None
    run_id: str | None = None
    # Carried over from an earlier run's ledger (a parked source not yet due), never refreshed in this run.
    since: str | None = None

    @property
    def fresh(self) -> bool:
        return self.status == "ok"

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, doc: Any) -> Outcome:
        if not isinstance(doc, Mapping) or not _ID.fullmatch(str(doc.get("source", ""))):
            raise ValueError("not a ledger row")
        if doc.get("status") not in ("ok", "parked", "failed", "skipped"):
            raise ValueError(f"{doc.get('source')}: unknown status {doc.get('status')!r}")
        for k in ("at", "not_before", "since"):
            if doc.get(k) is not None:
                _when(str(doc[k]))
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in doc.items() if k in known})


def _when(text: str) -> datetime:
    t = datetime.fromisoformat(text)
    if t.tzinfo is None:
        raise ValueError(f"{text!r} has no time zone")
    return t


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds")


def spread_offset(source: str, spread_s: float) -> float:
    """The source's fixed share of the spread: the same every run, different between sources."""
    h = int.from_bytes(hashlib.sha256(source.encode()).digest()[:4], "big")
    return spread_s * h / 2**32


def park_until(cfg: Config, now: datetime, asked: float | None) -> datetime:
    wait = min(cfg.park.max_after_s, max(cfg.park.after_s, asked or 0.0))
    return now + timedelta(seconds=wait)


@dataclass
class Attempts:
    """Run ``attempt`` for one source with the deferred rounds config/refresh.yaml declares."""

    source: str
    cfg: Config
    sleep: Callable[[float], None] = lambda s: time.sleep(s)
    clock: Callable[[], float] = time.monotonic
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    log: Callable[[str], None] = lambda line: print(line, file=sys.stderr)
    started: float | None = None
    tries: int = field(default=0, init=False)

    def run(self, attempt: Callable[[], str | None]) -> Outcome:
        """``attempt`` returns the snapshot id (or None) on success and raises on failure."""
        r = self.cfg.retry
        start = self.started = self.clock() if self.started is None else self.started
        round_ = 0
        while True:
            self.tries += 1
            try:
                snapshot = attempt()
            except Exception as e:  # every failure is sorted, recorded and reported
                kind, asked, why = failure_kind(e), retry_after(e), plain_reason(e)
                disposition = self.cfg.disposition(kind)
                self.log(f"{self.source}: attempt {self.tries} failed ({kind}): {why}")
                if disposition == "report":
                    return Outcome(self.source, "failed", _iso(self.now()), kind, why, self.tries)
                if disposition == "retry" and round_ < r.rounds:
                    wait = max(asked or 0.0, r.backoff(round_)) + spread_offset(self.source, r.spread_s)
                    if wait <= r.max_wait_s and self.clock() + wait - start <= r.deadline_s:
                        self.log(
                            f"{self.source}: asking again in {wait:.0f} s (round {round_ + 1} of {r.rounds})"
                        )
                        self.sleep(wait)
                        round_ += 1
                        continue
                now = self.now()
                return Outcome(
                    self.source, "parked", _iso(now), kind, why, self.tries,
                    not_before=_iso(park_until(self.cfg, now, asked)),
                )  # fmt: skip
            return Outcome(self.source, "ok", _iso(self.now()), attempts=self.tries, snapshot_id=snapshot)


# ---------------------------------------------------------------------------------------------- the ledger


def read_ledger(path: Path) -> dict[str, Outcome]:
    """A ledger file ({"sources": [...]}); an unreadable or damaged one is empty, with a warning, so a bad
    artifact can only make the run refresh more, never skip a source."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        rows = [Outcome.from_json(r) for r in doc["sources"]]
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"::warning::the previous refresh ledger ({path}) can't be read ({e}); every source is planned")
        return {}
    return {r.source: r for r in rows}


def write_ledger(path: Path, rows: Iterable[Outcome], *, run_id: str | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"run_id": run_id, "sources": [r.to_json() for r in sorted(rows, key=lambda r: r.source)]}
    path.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")


@dataclass(frozen=True)
class RunPlan:
    fetch: list[str]
    waiting: list[Outcome]  # parked, not yet due: carried forward, not asked


def plan(
    public: Sequence[str], previous: Mapping[str, Outcome], now: datetime, *, parked_only: bool
) -> RunPlan:
    """Which sources this run fetches. A parked source is never asked before its not-before time; a full run asks
    every other public source, a parked-only run (the retry schedule) only the parked ones now due."""
    fetch, waiting = [], []
    for sid in sorted(public):
        prev = previous.get(sid)
        parked = prev is not None and prev.status in ("parked", "skipped") and prev.not_before is not None
        if parked and prev is not None and _when(str(prev.not_before)) > now:
            waiting.append(prev)
        elif parked or not parked_only:
            fetch.append(sid)
    return RunPlan(fetch, waiting)


def merge(
    planned: Sequence[str],
    outcomes: Mapping[str, Outcome],
    waiting: Iterable[Outcome],
    gate: Mapping[str, Mapping[str, Any]],
    cfg: Config,
    now: datetime,
    *,
    run_id: str | None,
) -> list[Outcome]:
    """The run's ledger: each planned source's outcome (a planned source whose job left none is `job_lost`), a
    fetched source the release gate held turned into `gate_held`, and each waiting parked source as `skipped`."""
    rows: list[Outcome] = []
    for sid in planned:
        o = outcomes.get(sid)
        if o is None:
            kind = "job_lost"
            disposition = cfg.disposition(kind)
            why = "its job ended without recording an outcome (cancelled, timed out or failed to start)"
            o = Outcome(sid, "parked" if disposition != "report" else "failed", _iso(now), kind, why,
                        not_before=_iso(park_until(cfg, now, None)) if disposition != "report" else None)  # fmt: skip
        elif o.fresh and sid in gate and not gate[sid].get("passed"):
            kind = "gate_held"
            why = f"the release gate held its build: {gate[sid].get('reason') or 'no reason recorded'}"
            if cfg.disposition(kind) == "report":
                o = replace(o, status="failed", kind=kind, reason=why[:REASON_MAX])
            else:
                o = replace(o, status="parked", kind=kind, reason=why[:REASON_MAX],
                            not_before=_iso(park_until(cfg, now, None)))  # fmt: skip
        elif o.fresh and sid not in gate:
            o = replace(o, status="failed", kind="gate_held", reason="the release gate has no verdict for it")
        rows.append(replace(o, run_id=run_id))
    for w in waiting:
        rows.append(replace(w, status="skipped", since=w.since or w.at, at=_iso(now), run_id=run_id))
    return rows


def retry_note(o: Outcome) -> str:
    if o.status in ("parked", "skipped") and o.not_before:
        return f"asked again by the first run after {o.not_before}"
    if o.status == "failed":
        return "not retried blindly; the next weekly refresh tries again"
    return ""


def carry_note(status: str, kind: str | None, reason: str | None, last_good: str | None) -> str:
    """What a source not refreshed in this run says in the release and in every answer from it."""
    when = f"last good from {last_good}" if last_good else "last good copy"
    if status == "unchanged":
        return f"{when}; not refreshed in this run"
    if status == "skipped":
        return f"{when}; not refreshed in this run: {reason or 'it is waiting to be asked again'}"
    return f"{when}, today's refresh failed: {reason or kind or 'no reason recorded'}"


def summary(rows: Sequence[Outcome]) -> str:
    """The job summary: one row per source, failures first."""
    order = {"failed": 0, "parked": 1, "skipped": 2, "ok": 3}
    lines = [
        "## Weekly refresh: each source's end status",
        "",
        "| Source | Status | Kind | Attempts | Reason | Retry |",
        "|---|---|---|---|---|---|",
    ]
    for r in sorted(rows, key=lambda r: (order[r.status], r.source)):
        why = (r.reason or "").replace("|", "\\|")
        lines.append(
            f"| `{r.source}` | {r.status} | {r.kind or ''} | {r.attempts} | {why} | {retry_note(r)} |"
        )
    ok = sum(r.fresh for r in rows)
    lines += ["", f"{ok} of {len(rows)} sources refreshed; every other one keeps its last served copy."]
    return "\n".join(lines) + "\n"


def issue_body(rows: Sequence[Outcome], run_url: str) -> str:
    bad = [r for r in rows if not r.fresh and r.status != "skipped"]
    lines = [f"The weekly refresh ({run_url}) could not refresh every source. Every source that passed was "
             "published; each one below keeps its last served copy, marked with the reason.", ""]  # fmt: skip
    for r in bad:
        lines.append(
            f"- `{r.source}`: {r.kind or 'unknown'}, {r.reason or 'no reason recorded'} ({retry_note(r)})"
        )
    lines += ["", "A schema or data-rule failure needs a look at the publisher's page, then a contract or adapter "
              "change in a pull request; a transient one is retried on its own."]  # fmt: skip
    return "\n".join(lines) + "\n"


def append_log(ops: Path, rows: Iterable[Outcome]) -> None:
    ops.mkdir(parents=True, exist_ok=True)
    with (ops / LEDGER_LOG).open("a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r.to_json(), sort_keys=True) + "\n")


# ---------------------------------------------------------------------------------------------- command line


def add_arguments(p: argparse.ArgumentParser) -> None:
    sub = p.add_subparsers(dest="refresh_cmd", required=True)
    for name in ("source", "mark", "plan", "merge", "issue", "record"):
        s = sub.add_parser(name)
        s.add_argument(
            "--config", type=Path, default=None, help="default: config/refresh.yaml in the checkout"
        )
    sub.choices["source"].add_argument("source")
    sub.choices["source"].add_argument("--out", type=Path, required=True, help="the outcome file to write")
    mk = sub.choices["mark"]
    mk.add_argument("--out", type=Path, required=True, help="the source's outcome file, rewritten")
    mk.add_argument("--kind", required=True, choices=KINDS)
    mk.add_argument("--reason", required=True)
    sub.choices["plan"].add_argument("--previous", type=Path, required=True)
    sub.choices["plan"].add_argument("--parked-only", action="store_true")
    sub.choices["plan"].add_argument("--only", default="")
    sub.choices["plan"].add_argument("--github-output", type=Path, default=None)
    m = sub.choices["merge"]
    m.add_argument("--planned", required=True, help="the plan's JSON list of source ids")
    m.add_argument("--outcomes", type=Path, required=True, help="a folder of outcome files")
    m.add_argument("--previous", type=Path, required=True)
    m.add_argument("--gate", type=Path, default=None, help="the release gate's verdicts (gate --verdicts)")
    m.add_argument("--out", type=Path, required=True)
    m.add_argument("--carry", type=Path, required=True, help="carry-forward list for export-public")
    m.add_argument("--summary", type=Path, default=None)
    m.add_argument("--run-id", default=None)
    m.add_argument("--github-output", type=Path, default=None)
    sub.choices["issue"].add_argument("--ledger", type=Path, required=True)
    sub.choices["issue"].add_argument("--run-url", required=True)
    sub.choices["record"].add_argument("--ledger", type=Path, required=True)
    sub.choices["record"].add_argument("--ops", type=Path, required=True)


def _ids(text: str) -> list[str]:
    ids = json.loads(text)
    if not isinstance(ids, list) or not all(isinstance(i, str) and _ID.fullmatch(i) for i in ids):
        raise ValueError("the planned sources must be a JSON list of source ids")
    return ids


def _output(path: Path | None, values: Mapping[str, str]) -> None:
    if path is not None:
        with path.open("a", encoding="utf-8") as fh:
            fh.write("".join(f"{k}={v}\n" for k, v in values.items()))


def refresh_one(registry: Any, source: str, lake: Path, attempts: Attempts) -> Outcome:
    """Fetch one source with deferred rounds, then check its publisher still serves every contract field (the
    same rounds). A fresh fetcher for every attempt, so a host blocked in one attempt is asked again in the next."""
    from health_data_registry.adapters import capabilities, publisher_fields
    from health_data_registry.crawl import fetcher, refresh_dataset, shared_robots
    from health_data_registry.quality import expected_ids, sample_blocked_message
    from health_data_registry.store import FetchLog

    ds = registry.get(source)

    def fetch_once() -> str | None:
        get = fetcher(registry, FetchLog(lake, ds.id), robots=shared_robots(registry))
        m = refresh_dataset(ds, lake, get)
        if m.partial and (
            why := sample_blocked_message(ds.id, m.quality, expected=expected_ids(ds.contract))
        ):
            from health_data_registry.quality import QualityBlocked

            raise QualityBlocked(why)
        return str(m.snapshot_id)

    def check_once() -> str | None:
        if capabilities(ds.entry).checks_layout_on_read:
            return None
        served = publisher_fields(ds.entry, fetcher(registry, None, robots=shared_robots(registry)))
        missing = sorted({c.source_field for c in ds.contract.columns} - served)
        if missing:
            raise SchemaDrift(f"the publisher no longer serves {', '.join(missing)}")
        return None

    got = attempts.run(fetch_once)
    if not got.fresh:
        return got
    checked = attempts.run(check_once)
    return replace(checked, snapshot_id=got.snapshot_id) if checked.fresh else checked


def main(a: argparse.Namespace, *, registry: Any = None, lake: Path | None = None) -> int:
    from health_data_registry.registry import load_registry
    from health_data_registry.store import lake_root

    registry = registry or load_registry()
    cfg_path = a.config or registry.root / CONFIG_PATH
    try:
        cfg = load_config(cfg_path)
        now = datetime.now(UTC)
        if a.refresh_cmd == "source":
            if a.source not in {ds.id for ds in registry if ds.entry.hosted}:
                print(f"{a.source!r} is not a public source", file=sys.stderr)
                return 1
            o = refresh_one(registry, a.source, lake or lake_root(), Attempts(a.source, cfg))
            a.out.parent.mkdir(parents=True, exist_ok=True)
            a.out.write_text(json.dumps(o.to_json(), indent=1) + "\n", encoding="utf-8")
            print(f"{o.source}: {o.status}" + (f" ({o.kind}): {o.reason}" if o.kind else ""))
            return 0 if o.fresh else 1
        if a.refresh_cmd == "mark":
            # A later step of the source's job failed (validate, its dbt build): the outcome says so, by kind.
            o = Outcome.from_json(json.loads(a.out.read_text(encoding="utf-8")))
            disposition = cfg.disposition(a.kind)
            reason = " ".join(a.reason.split())[:REASON_MAX] or a.kind
            o = replace(o, status="failed" if disposition == "report" else "parked", kind=a.kind, reason=reason,
                        not_before=None if disposition == "report" else _iso(park_until(cfg, now, None)))  # fmt: skip
            a.out.write_text(json.dumps(o.to_json(), indent=1) + "\n", encoding="utf-8")
            print(f"{o.source}: {o.status} ({o.kind}): {o.reason}")
            return 0
        if a.refresh_cmd == "plan":
            public = sorted(ds.id for ds in registry if ds.entry.hosted)
            if a.only:
                if a.only not in public:
                    print(f"::error::{a.only!r} is not a public source; choose one of {', '.join(public)}")
                    return 1
                public = [a.only]
            p = plan(public, read_ledger(a.previous), now, parked_only=a.parked_only)
            print("fetch:", ", ".join(p.fetch) or "nothing")
            for w in p.waiting:
                print(f"waiting: {w.source} until {w.not_before}")
            _output(a.github_output, {"sources": json.dumps(p.fetch)})
            return 0
        if a.refresh_cmd == "merge":
            planned = _ids(a.planned)
            outcomes: dict[str, Outcome] = {}
            for f in sorted(a.outcomes.glob("*.json")) if a.outcomes.is_dir() else []:
                try:
                    o = Outcome.from_json(json.loads(f.read_text(encoding="utf-8")))
                except (OSError, ValueError) as e:
                    print(f"::warning::{f.name} can't be read ({e}); its source counts as lost")
                    continue
                if o.source in planned and f.stem == o.source:
                    outcomes[o.source] = o
            previous = read_ledger(a.previous)
            waiting = plan(sorted(previous), previous, now, parked_only=True).waiting
            waiting = [w for w in waiting if w.source not in planned]
            verdicts = json.loads(a.gate.read_text(encoding="utf-8")) if a.gate and a.gate.is_file() else {}
            rows = merge(planned, outcomes, waiting, verdicts, cfg, now, run_id=a.run_id)
            write_ledger(a.out, rows, run_id=a.run_id)
            carry: dict[str, dict[str, Any]] = {
                r.source: {"status": r.status, "kind": r.kind, "reason": r.reason, "not_before": r.not_before}
                for r in rows
                if not r.fresh
            }
            # A public source this run didn't plan (a retry run asks only the parked ones) keeps its served copy as is.
            in_ledger = {r.source for r in rows}
            for sid in sorted(ds.id for ds in registry if ds.entry.hosted and ds.id not in in_ledger):
                carry[sid] = {"status": "unchanged"}
            a.carry.write_text(json.dumps(carry, indent=1) + "\n", encoding="utf-8")
            text = summary(rows)
            print(text)
            if a.summary:
                with a.summary.open("a", encoding="utf-8") as fh:
                    fh.write(text)
            fresh = [r.source for r in rows if r.fresh]
            _output(a.github_output, {"fresh": json.dumps(fresh),
                                      "failures": str(sum(r.status in ("failed", "parked") for r in rows))})  # fmt: skip
            return 0
        if a.refresh_cmd == "issue":
            print(issue_body(list(read_ledger(a.ledger).values()), a.run_url))
            return 0
        append_log(a.ops, read_ledger(a.ledger).values())
        return 0
    except (RefreshConfigError, ValueError) as e:
        print(f"::error::{e}", file=sys.stderr)
        return 1
