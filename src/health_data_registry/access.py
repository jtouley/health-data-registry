"""The fetch rules every crawler shares (ADR 0016, section 4), beside crawl.Robots and crawl.fetcher.

One place for what was three policies (crawl.Robots, sitemaps.Pace with BrowserRobots, and the polite client a
listing crawl needs):

- **Scope.** A source fetches only from its own hosts, and only its catalogued URLs, paths under them, the paths
  its type owns, or paths its ``scope_paths`` allow. Every link is resolved against the page it came from and
  normalised first (no user name, no port, ``..`` resolved, percent-decoded once), and patterns match the whole
  path (``in_scope``). One source can never reach another source's host, nor inherit its robots.txt policy.
- **Pace.** The wait between two requests to a host is the longest of the policy floor (10 s on government and
  browser hosts), robots.txt's Crawl-delay or Request-rate, an API's published rate and the source's own
  ``min_interval_s``: config can only slow a crawl (``pace_s``). ``HDR_PACE_SCALE`` (a number, at least 1)
  multiplies that wait, for jobs that fetch side by side from their own lakes and so can't share a pace (#832). A long crawl writes the time of each request
  before sending it (``PaceStore``), so a crash or a restart can't send two requests closer than the pace, and a
  restored state is refused when it names another host or holds a value that isn't a time.
- **One crawler per host** for this user (``HostLock``), whatever lake or checkout it writes to.
- **robots.txt is used for at most 24 hours** (RFC 9309, 2.4) before it is read again (``ROBOTS_MAX_AGE_S``).
- **Provenance.** A URL is recorded with any key or token stripped from its query (``redact_url``).
- **Live reads** are clamped to the hosted call's deadline (``clamp_live``).
- **The 8-week stop rule** (owner decision, 25 Nov 2026; issue #75): a source stops being crawled only after 8
  weeks of continuous failure, measured in time, not runs; any success resets the streak (``FailureStreaks``).
"""

from __future__ import annotations

import json
import math
import os
import posixpath
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

from health_data_registry.source_config import match_whole

if TYPE_CHECKING:
    from health_data_registry.registry import Source

ROBOTS_MAX_AGE_S: Final = 24 * 3600.0
DORMANT_AFTER: Final = timedelta(weeks=8)
LOCKS_ENV: Final = "HDR_CRAWL_LOCKS"
PACE_SCALE_ENV: Final = "HDR_PACE_SCALE"
# Query parameters that carry a credential: never written to a manifest, a fetch log or an answer. Names are
# compared folded (lower case, without "$", "-" and "_"), so api-key, apiKey and API_KEY are one name; a name
# that starts with one of SECRET_PREFIXES (cloud pre-signed URLs) is a credential whatever follows.
SECRET_PARAMS: Final = frozenset(
    {"key", "apikey", "apptoken", "token", "accesstoken", "auth", "authorization", "signature", "sig", "password",
     "passwd", "pwd", "secret", "clientsecret", "subscriptionkey", "credential", "sessiontoken", "securitytoken",
     "idtoken", "refreshtoken", "bearer", "jwt"}
)  # fmt: skip
SECRET_PREFIXES: Final = ("xamz", "xgoog", "xms", "awsaccesskey")


def _secret(name: str) -> bool:
    folded = name.lower().lstrip("$").replace("-", "").replace("_", "")
    return folded in SECRET_PARAMS or folded.startswith(SECRET_PREFIXES)


class ScopeRefused(ValueError):
    """A link outside the source's own hosts or declared paths; nothing was fetched."""

    code = "out_of_scope"


class CrawlStopped(RuntimeError):
    """A long crawl stopped on purpose (another crawler holds the host, its saved pace can't be trusted)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ------------------------------------------------------------------------------------------------- links


def normalise(href: str, base: str | None = None) -> str:
    """The absolute https link ``href`` names (relative to ``base``), in one canonical form, or ScopeRefused.

    No user name or password, no port, no fragment; ``.`` and ``..`` segments resolved; the path percent-decoded
    once and re-encoded, so ``%2e%2e`` can't hide a ``..``; the host lower case.
    """
    text = href.strip()
    try:
        url = urljoin(base, text) if base else text
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        raise ScopeRefused(f"{href!r} is not a valid link") from e
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise ScopeRefused(f"{href!r} is not an https link")
    if parts.username is not None or parts.password is not None or port is not None:
        raise ScopeRefused(f"{href!r} has a user name, password or port in it")
    path = unquote(parts.path or "/")
    if "\\" in path or "\x00" in path:
        raise ScopeRefused(f"{href!r} has a backslash or a null in its path")
    clean = posixpath.normpath(path)
    if clean.startswith("//"):
        clean = "/" + clean.lstrip("/")
    if path.endswith("/") and clean != "/":
        clean += "/"
    return urlunsplit(
        ("https", parts.hostname.lower(), quote(clean, safe="/-._~!$&'()*+,;=:@"), parts.query, "")
    )


def _under(path: str, base: str) -> bool:
    base = base.rstrip("/")
    return path == base or path.startswith(base + "/") or (base == "" and path.startswith("/"))


def _own_host_path(source: Source, url: str) -> tuple[str, str] | None:
    """``url``'s host and unquoted path once normalised, or None when it isn't a plain https URL on the source's own
    hosts."""
    try:
        norm = urlsplit(normalise(url))
    except ScopeRefused:
        return None
    if norm.hostname is None or norm.hostname not in source.hosts:
        return None
    return norm.hostname, unquote(norm.path)


def in_scope(source: Source, url: str, *, own_paths: Iterable[str] = ()) -> bool:
    """May ``source`` fetch ``url``? Only on its own hosts, and only a catalogued URL, a path under one, a path its
    type owns (``own_paths``, exact) or a path one of its ``scope_paths`` matches whole. A landing_url that is a
    site's front page (path "/") puts only that exact address in scope, never every path on its host."""
    found = _own_host_path(source, url)
    if found is None:
        return False
    host, path = found
    landing = normalise(source.landing_url)
    if normalise(url) == landing:
        return True
    catalogued = [normalise(source.api_url), *([landing] if urlsplit(landing).path != "/" else [])]
    for c in map(urlsplit, catalogued):
        if c.hostname == host and _under(path, unquote(c.path)):
            return True
    if path in set(own_paths):
        return True
    return any(match_whole(p, path) for p in source.scope_paths)


def in_declared_scope(source: Source, url: str) -> bool:
    """May ``source`` fetch ``url`` when the URL is a link the publisher's metadata names (ADR 0016 section 4)? Only
    on its own hosts and only a path one of its ``scope_paths`` matches whole: never a path under ``api_url`` or
    ``landing_url``, nor one its type owns, as ``in_scope`` would allow."""
    found = _own_host_path(source, url)
    return found is not None and any(match_whole(p, found[1]) for p in source.scope_paths)


def redact_url(url: str) -> str:
    """``url`` with every credential-like query parameter, any user name or password and the fragment removed
    (provenance, logs, answers, refusals). Anything that isn't a URL is returned as it is."""
    try:
        parts = urlsplit(url)
        netloc = parts.hostname or ""
        if parts.port is not None:
            netloc += f":{parts.port}"
    except ValueError:
        return url
    if not parts.netloc:
        return url
    if "@" not in parts.netloc and not parts.fragment and not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in pairs if not _secret(k)]
    query = parts.query if len(kept) == len(pairs) else urlencode(kept)
    host = netloc if "@" in parts.netloc else parts.netloc
    return urlunsplit((parts.scheme, host, parts.path, query, ""))


# ------------------------------------------------------------------------------------------------- pace


def pace_s(*, floor: float, crawl_delay: float | None, request_rate: tuple[int, int] | None,
           api_interval: float | None, source_min: float | None) -> float:  # fmt: skip
    """Seconds between two requests to one host: the longest of everything that asks for a wait. A source's
    ``min_interval_s`` only ever adds to the wait; a ``Crawl-delay: 0`` or a missing value never removes one."""
    asked = [floor, crawl_delay or 0.0, api_interval or 0.0, source_min or 0.0]
    if request_rate is not None and request_rate[0] > 0:
        asked.append(request_rate[1] / request_rate[0])
    return max(max(asked), 0.0) * pace_scale()


def pace_scale() -> float:
    """``HDR_PACE_SCALE``: how many crawlers share each host's pace without sharing a lake (the go-live eval's
    parallel dataset jobs, #832), so each waits that many times longer. Unset or blank is 1. It can only slow a
    crawl: anything but a finite number of at least 1 is refused, never read as a faster pace."""
    raw = os.environ.get(PACE_SCALE_ENV, "").strip()
    if not raw:
        return 1.0
    try:
        scale = float(raw)
    except ValueError:
        scale = math.nan
    if not (math.isfinite(scale) and scale >= 1):
        raise ValueError(
            f"{PACE_SCALE_ENV} must be a number of at least 1 (got {raw!r}); unset it for the usual pace."
        )
    return scale


def _seconds(v: object) -> bool:
    """None, or a finite, non-negative number (not a bool): a saved value the pacing can trust."""
    return v is None or (
        isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v) and v >= 0
    )


@dataclass
class RequestBudget:
    """The requests one run of a long crawl may send (a slice): shared by every partition and source the run reads,
    so a scheduled job ends well inside its time limit and the next run resumes from the checkpoints.

    ``take`` is asked before each request and says whether one more may go; it never sleeps or sends anything.
    Every HTTP attempt is charged: a fetcher that asks the same request again inside ``charging`` (after a 429, a
    503 or a timeout) says so with ``charge_retry``. A retry under way is never cut short, so ``sent`` can pass the
    budget, and the next request is then refused."""

    left: int
    sent: int = 0

    def __post_init__(self) -> None:
        if isinstance(self.left, bool) or not isinstance(self.left, int) or self.left < 0:
            raise ValueError("a request budget is a whole number of requests, 0 or more")

    def take(self) -> bool:
        if self.left <= 0:
            return False
        self.left -= 1
        self.sent += 1
        return True

    @contextmanager
    def charging(self) -> Iterator[None]:
        """Charge this budget for each retry made while the body runs (``charge_retry``)."""
        token = _CHARGING.set(self)
        try:
            yield
        finally:
            _CHARGING.reset(token)


_CHARGING: ContextVar[RequestBudget | None] = ContextVar("charging", default=None)


def charge_retry() -> None:
    """Note one more attempt at a request already taken, on the budget being charged, if any."""
    budget = _CHARGING.get()
    if budget is not None:
        budget.left -= 1
        budget.sent += 1


@dataclass
class PaceState:
    host: str
    last_request_at: float | None = None  # wall clock (time.time()), so it survives a restart
    pace_s: float | None = None


class PaceStore:
    """The time of the last request to each host, written whole before the request is sent.

    Kept with the lake (``crawl_state/pace/<host>.json``). A state that names another host, or holds a value that
    isn't a finite, non-negative number, or a last request in the future, is refused: its pacing can't be trusted.
    """

    def __init__(self, root: Path, *, clock: Callable[[], float]) -> None:
        self.root = root
        self.clock = clock

    def path(self, host: str) -> Path:
        return self.root / "crawl_state" / "pace" / f"{host}.json"

    def load(self, host: str) -> PaceState:
        p = self.path(host)
        if not p.is_file():
            return PaceState(host=host)
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except ValueError as e:
            raise CrawlStopped("state_unreadable", f"the saved pace for {host} ({p}) can't be read") from e
        if not isinstance(raw, dict) or raw.get("host") != host:
            raise CrawlStopped(
                "state_host_mismatch", f"the saved pace {p} was not written for {host}, so it was not reused"
            )
        last, pace = raw.get("last_request_at"), raw.get("pace_s")
        if not (_seconds(last) and _seconds(pace)) or (last is not None and last > self.clock()):
            raise CrawlStopped(
                "state_unreadable",
                f"the saved pace {p} holds a value that isn't a time, so it was not reused",
            )
        return PaceState(host=host, last_request_at=last, pace_s=pace)

    def save(self, state: PaceState) -> None:
        atomic_write(self.path(state.host), json.dumps(asdict(state), sort_keys=True) + "\n")


def atomic_write(path: Path, text: str) -> None:
    """Write ``text`` whole or not at all: a temporary file, fsync, rename, then fsync the folder."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def host_lock_path(host: str) -> Path:
    """The per-user lock file for crawling ``host``: the same for every lake and checkout of this user."""
    base = os.environ.get(LOCKS_ENV, "").strip()
    if base:
        return Path(base) / f"{host}.lock"
    state_home = os.environ.get("XDG_STATE_HOME", "").strip()
    root = Path(state_home) if state_home else Path.home() / ".local" / "state"
    return root / "health-data-registry" / "locks" / f"{host}.lock"


class HostLock:
    """An exclusive, non-blocking ``flock`` on one host's lock file: one crawler per host for this user.

    The operating system drops the lock when the process ends, however it ends, so a crash leaves no stale lock.
    """

    def __init__(self, host: str, path: Path | None = None) -> None:
        import fcntl

        self.path = path or host_lock_path(host)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            raise CrawlStopped(
                "host_locked",
                f"another crawler of {host} is running (lock {self.path}), so this one did not start; wait for it "
                "to finish or stop it first",
            ) from e
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd: int | None = fd

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        import fcntl

        if self._fd is None:
            return
        fcntl.flock(self._fd, fcntl.LOCK_UN)
        os.close(self._fd)
        self._fd = None

    def __enter__(self) -> HostLock:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


# ------------------------------------------------------------------------------------------- a host's refusal

# A folder of host state (ingest.HostState): when it is set, the fetchers refuse a host a job recorded a refusal
# from, for as long as its record says. Unset, nothing is read.
STOPS_ENV: Final = "HDR_HOST_STOPS"


def stop_folder(root: Path, host: str) -> Path:
    """Where a host's refusals are kept: one file each, added and never changed, so an older copy of the record can
    never undo a newer refusal."""
    return root / "hosts" / host / "stops"


def stopped_until(host: str, *, root: Path | None = None, now: datetime | None = None) -> str | None:
    """The time until which ``host`` isn't asked for anything, or None: the latest of its recorded refusals. A record
    that can't be read stops it: a refusal is never forgotten by a damaged file."""
    if root is None:
        named = os.environ.get(STOPS_ENV, "").strip()
        if not named:
            return None
        root = Path(named)
    latest: datetime | None = None
    for path in stop_folder(root, host.lower()).glob("*.json"):
        try:
            until = datetime.fromisoformat(json.loads(path.read_text(encoding="utf-8"))["until"])
            latest = until if latest is None else max(latest, until)
        except (ValueError, KeyError, TypeError):
            return "its record is mended"
    if latest is None or (now or datetime.now(UTC)) >= latest:
        return None
    return latest.isoformat(timespec="minutes")


def record_stop(
    root: Path, host: str, *, hours: int, status: int | None, now: datetime | None = None, whole: bool = False
) -> None:
    """Remember a refusal from ``host``. A 401, 403 or block page: nothing is asked of it for ``hours``. A 429 (too
    many requests) that came again after backing off: nothing until the next day (UTC)."""
    at = now or datetime.now(UTC)
    if status == 429 and not whole:  # whole: this caller rests every refusal for ``hours``
        until = (at + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        until = at + timedelta(hours=hours)
    record = {
        "host": host.lower(),
        "refused_at": at.isoformat(),
        "status": status,
        "until": until.isoformat(),
    }
    name = f"{at:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}.json"
    atomic_write(stop_folder(root, host.lower()) / name, json.dumps(record, sort_keys=True) + "\n")


# --------------------------------------------------------------------------------------- conditional requests


class NotModified(Exception):
    """The publisher answered 304: the copy we hold is still what it serves."""


# The validators of the saved copy, while one request is asked conditionally.
CONDITIONAL: ContextVar[dict[str, str] | None] = ContextVar("conditional", default=None)


@contextmanager
def conditional(etag: str | None, last_modified: str | None) -> Iterator[None]:
    """Ask for the next request only if it changed since the copy these validators came with."""
    headers = {k: v for k, v in (("If-None-Match", etag), ("If-Modified-Since", last_modified)) if v}
    token = CONDITIONAL.set(headers or None)
    try:
        yield
    finally:
        CONDITIONAL.reset(token)


# ------------------------------------------------------------------------------------------------- live reads


def clamp_live(count: int, per_item_s: float) -> int:
    """How many items a live read may fetch: ``count``, cut to what the hosted call's deadline leaves time for
    at ``per_item_s`` each (at least one, so the read can say in plain words that it ran out of time)."""
    from health_data_registry import deadline

    if not per_item_s > 0:
        raise ValueError(f"a live read's time per item is a positive number of seconds, got {per_item_s!r}")
    left = deadline.remaining()
    if left is None:
        return count
    return max(1, min(count, int(left // per_item_s)))


# ------------------------------------------------------------------------------------------------- 8-week rule


@dataclass
class Streak:
    source: str
    first_failure_at: str | None = None
    last_failure_at: str | None = None
    failed_runs: int = 0
    last_status: str | None = None

    def failing_for(self, now: datetime) -> timedelta:
        if self.first_failure_at is None:
            return timedelta(0)
        return now - datetime.fromisoformat(self.first_failure_at)

    def dormant(self, now: datetime) -> bool:
        """At least 8 weeks of continuous failure, by time, not by how many runs failed."""
        return self.first_failure_at is not None and self.failing_for(now) >= DORMANT_AFTER


class Dormant(RuntimeError):
    """The source has failed continuously for 8 weeks; it is not crawled again until the owner reactivates it."""

    code = "dormant"


class FailureStreaks:
    """Each source's failure streak, kept with the lake (``crawl_state/streaks/<source>.json``).

    Within a run nothing changes (blocks are for that run only). Across runs a failure is never permanent: each
    run tries again, a success resets the streak, and only 8 weeks of continuous failure marks the source dormant.
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, source: str) -> Path:
        return self.root / "crawl_state" / "streaks" / f"{source}.json"

    def get(self, source: str) -> Streak:
        p = self.path(source)
        if not p.is_file():
            return Streak(source=source)
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            s = Streak(**{k: raw.get(k) for k in ("first_failure_at", "last_failure_at", "last_status")},
                       source=source, failed_runs=int(raw.get("failed_runs") or 0))  # fmt: skip
            for stamp in (s.first_failure_at, s.last_failure_at):
                if stamp is not None and datetime.fromisoformat(str(stamp)).tzinfo is None:
                    raise ValueError("a failure time without its time zone")
        except (ValueError, TypeError, AttributeError) as e:
            raise CrawlStopped(
                "state_unreadable",
                f"the saved failure streak of {source} ({p}) can't be read, so the 8-week rule can't be applied; "
                f"delete that file (for the weekly refresh, streaks/{source}.json in the private hand-off bucket) "
                "to start the streak again",
            ) from e
        return s

    def failed(self, source: str, when: datetime, status: str) -> Streak:
        s = self.get(source)
        stamp = when.astimezone(UTC).isoformat()
        s.first_failure_at = s.first_failure_at or stamp
        s.last_failure_at, s.last_status = stamp, status
        s.failed_runs += 1
        atomic_write(self.path(source), json.dumps(asdict(s), sort_keys=True) + "\n")
        return s

    def succeeded(self, source: str) -> None:
        self.path(source).unlink(missing_ok=True)

    def check(self, source: str, now: datetime) -> Streak:
        """The streak, or Dormant when the source has failed continuously for 8 weeks."""
        s = self.get(source)
        if s.dormant(now):
            raise Dormant(
                f"{source} has failed on every run since {str(s.first_failure_at)[:10]} ({s.failed_runs} runs; last: "
                f"{s.last_status}), 8 weeks or more, so it is not crawled again until the owner reactivates it by "
                f"deleting its streak file: {self.path(source)}, or for the weekly refresh streaks/{source}.json in "
                "the private hand-off bucket. Answers keep using its last good snapshot and say it is stale."
            )
        return s


class HostPace:
    """At least ``seconds`` between two requests to one host, in memory, for a job that reads few pages."""

    def __init__(self, seconds: float, *, sleep: Callable[[float], None], clock: Callable[[], float]) -> None:
        if not seconds > 0:
            raise ValueError(f"a pace is a positive number of seconds, got {seconds!r}")
        self.seconds, self.sleep, self.clock = seconds, sleep, clock
        self.last: dict[str, float] = {}

    def wait(self, url: str) -> None:
        host = (urlsplit(url).hostname or "").lower()
        if host in self.last:
            due = self.last[host] + self.seconds - self.clock()
            if due > 0:
                self.sleep(due)
        self.last[host] = self.clock()
