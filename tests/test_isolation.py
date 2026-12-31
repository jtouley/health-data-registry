"""Issue #64 and #74 item 1: every hosted query runs in a child process with a memory limit and a hard kill."""

from __future__ import annotations

import datetime as dt
import decimal
import hashlib
import math
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import built_files, isolation, live, private, quality, tools
from health_data_registry.deadline import DeadlineExceeded, call_deadline
from health_data_registry.isolation import (
    POISONED,
    TOO_MUCH_MEMORY,
    TOO_SLOW,
    Isolation,
    IsolationRefused,
    Job,
    Source,
    decode,
    encode,
    execute,
)
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Registry, load_registry
from health_data_registry.sql_guard import SqlRefused, guard_sql
from tests.mdhhs_pdf_helpers import ROOT, private_engine
from tests.michigan_models_helpers import COVID_ROWS, engine
from tests.private_store_helpers import a_row

LINUX = sys.platform.startswith("linux")
# One function call DuckDB's interrupt can't stop, and whose 1.5 GB string its memory_limit doesn't count.
HUGE = "SELECT length(repeat('x', 1500000000)) AS n"


def snapshot_db(lake: Path) -> Path:
    found = sorted(lake.glob("datasets/toy_cases/run_date=*/*/data.duckdb"))
    assert found
    return found[-1]


def sources(lake: Path) -> tuple[Source, ...]:
    return (Source("attach", "toy_cases", path=str(snapshot_db(lake))),)


class Recording(Isolation):
    """Remembers every child it started and how it ended, to check each one is gone when run() returns."""

    procs: list[Any]
    ends: list[tuple[int | None, bool]]
    started: list[Any]

    def _start(self, job: Job) -> tuple[Any, Any, Any]:
        reader, writer, proc = super()._start(job)
        self.__dict__.setdefault("started", []).append(proc)
        return reader, writer, proc

    def _reap(self, proc: Any, target: Any = None) -> tuple[int | None, bool]:
        self.__dict__.setdefault("procs", []).append(proc)
        end = super()._reap(proc, target)
        self.__dict__.setdefault("ends", []).append(end)
        return end


# --------------------------------------------------------------------------------------- the reply codec


def test_replies_round_trip_every_engine_type_without_pickle() -> None:
    values = [
        None, True, 3, 2.5, "text", dt.date(2024, 1, 2), dt.datetime(2024, 1, 2, 3, 4, 5),
        dt.datetime(2024, 1, 2, 3, 4, tzinfo=dt.UTC), dt.time(1, 2, 3), dt.timedelta(days=2, seconds=5, microseconds=7),
        decimal.Decimal("1.10"), uuid.UUID(int=5), b"\x00\xff", [1, [dt.date(2020, 1, 1)]],
        {"a": 1, "b": [2]}, {(1, 2): "pair"},
    ]  # fmt: skip
    status, cols, rows = decode(encode(("ok", ["c"], [values])))
    assert status == "ok" and cols == ["c"]
    assert rows == [[*values[:-1], {(1, 2): "pair"}]]
    assert type(rows[0][10]) is decimal.Decimal and type(rows[0][5]) is dt.date
    nan = decode(encode(("ok", [], [[math.nan]])))[2][0][0]
    assert math.isnan(nan)
    assert decode(encode(("ok", [], [[object]])))[2][0][0] == str(object)  # no JSON form: its text
    assert decode(b'["ok",[],[{"plain":1}]]')[2] == [{"plain": 1}]  # an untagged object stays as it is
    with pytest.raises(ValueError, match="unknown tag"):
        decode(b'["ok",[],[{"$t":"pickle","v":"x"}]]')


# ------------------------------------------------------------------------------- the child's own work


def test_execute_runs_trusted_and_guarded_sql_on_a_read_only_copy(lake: Path, registry: Registry) -> None:
    src = sources(lake)
    sql = "SELECT reporting_area, cases FROM toy_cases WHERE year = 2023 ORDER BY ALL"
    status, cols, rows = execute(Job(src, sql=sql))
    assert status == "ok" and cols == ["reporting_area", "cases"] and len(rows) == 4
    assert execute(Job(src, sql=sql, limit=1))[2] == [rows[0]]
    assert execute(Job(src, sql="SELECT ? + 1 AS x", params=(41,)))[2] == [[42]]
    q = guard_sql(
        sql, allowed_tables={"toy_cases": registry.get("toy_cases").contract.column_names}, max_rows=10
    )
    assert execute(Job(src, guarded=q))[1:] == (cols, rows)
    # The copy is attached READ_ONLY and the connection is hardened: no write, no file outside the catalogue.
    for bad, want in (
        ('CREATE TABLE "snap_toy_cases".x AS SELECT 1', "query_failed"),
        ("SELECT * FROM read_csv('/etc/passwd')", "not_allowed"),
    ):
        status, code, message = execute(Job(src, sql=bad))
        assert status == "refused" and code == want and message.endswith(isolation.FAILED_NEXT)
        assert "Exception" not in message and "Error" not in message  # plain words, never the engine's type


def test_execute_answers_every_failure_in_plain_words(lake: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import duckdb

    q = guard_sql(
        "SELECT cases FROM toy_cases", allowed_tables={"toy_cases": frozenset({"cases"})}, max_rows=5
    )
    unhardened = Job(sources(lake), guarded=q)
    monkeypatch.setattr(isolation, "build_connection", lambda *a: duckdb.connect(":memory:"))
    assert execute(unhardened)[:2] == ("refused", "not_hardened")
    for exc, code, words in (
        (MemoryError(), "too_much_memory", TOO_MUCH_MEMORY),
        (duckdb.OutOfMemoryException("x"), "too_much_memory", TOO_MUCH_MEMORY),
        (duckdb.InterruptException("x"), "too_slow", TOO_SLOW),
        (KeyError("secret path"), "query_failed", f"{isolation.FAILED} {isolation.FAILED_NEXT}"),
        (
            duckdb.BinderException("x"),
            "query_failed",
            "The query does not fit the tables' columns or types. No numbers are shown. "
            + isolation.FAILED_NEXT,
        ),
    ):

        def boom(*_: Any, e: BaseException = exc) -> Any:
            raise e

        monkeypatch.setattr(isolation, "build_connection", boom)
        assert execute(Job(()))[1:] == (code, words)


def test_unknown_sources_are_refused(tmp_path: Path) -> None:
    for s in (Source("ftp", "x", path="/x"), Source("attach", "x"), Source("table", "x")):
        with pytest.raises(ValueError, match="unknown source kind"):
            isolation.build_connection([s])


def test_the_child_sets_its_limits_where_the_platform_has_them(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, tuple[int, int]]] = []

    class Resource:
        RLIMIT_AS, RLIMIT_DATA, RLIMIT_FSIZE, RLIMIT_CORE = "as", "data", "fsize", "core"

        @staticmethod
        def setrlimit(which: str, value: tuple[int, int]) -> None:
            calls.append((which, value))

        @staticmethod
        def getrlimit(which: str) -> tuple[int, int]:
            return next(v for w, v in reversed(calls) if w == which)

    monkeypatch.setitem(sys.modules, "resource", Resource)
    assert isolation.limit_child(1234) is LINUX
    assert calls == [("fsize", (0, 0)), ("core", (0, 0)), ("as", (1234, 1234)), ("data", (1234, 1234))]
    calls.clear()
    assert isolation.limit_child(None) is False and [c[0] for c in calls] == ["fsize", "core"]

    class Lower(Resource):  # a container hard limit below the one asked for: set, but not what was asked
        @staticmethod
        def getrlimit(which: str) -> tuple[int, int]:
            return (1000, 1000)

    monkeypatch.setitem(sys.modules, "resource", Lower)
    assert isolation.limit_child(1234) is False

    class Refuses(Resource):
        @staticmethod
        def setrlimit(which: str, value: tuple[int, int]) -> None:
            raise ValueError("not on this kernel")  # macOS refuses RLIMIT_AS

    monkeypatch.setitem(sys.modules, "resource", Refuses)
    assert isolation.limit_child(1234) is False

    class DataRefused(Resource):  # RLIMIT_AS took but RLIMIT_DATA didn't: not enforced as asked
        @staticmethod
        def setrlimit(which: str, value: tuple[int, int]) -> None:
            if which == "data":
                raise OSError("over the container's hard limit")
            calls.append((which, value))

    calls.clear()
    monkeypatch.setitem(sys.modules, "resource", DataRefused)
    assert isolation.limit_child(1234) is False and ("as", (1234, 1234)) in calls
    monkeypatch.setitem(sys.modules, "resource", None)  # Windows: no resource module
    assert isolation.limit_child(1234) is False


def test_limits_come_from_the_environment_and_bad_ones_refuse_to_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    iso = Isolation()
    assert iso.memory_mb == isolation.DEFAULT_MEMORY_MB and not hasattr(iso, "result_mb")
    monkeypatch.setenv("HDR_QUERY_MEMORY_MB", "2048")
    monkeypatch.setenv("HDR_QUERY_RESULT_MB", "1")  # no longer read: no reply is capped
    assert Isolation().memory_mb == 2048
    for bad in ("1023", "lots", "-5", "0"):
        monkeypatch.setenv("HDR_QUERY_MEMORY_MB", bad)
        with pytest.raises(
            ValueError, match="HDR_QUERY_MEMORY_MB must be a whole number of MiB, at least 1,024"
        ):
            Isolation()
    monkeypatch.delenv("HDR_QUERY_MEMORY_MB")
    assert isolation.start_method() == ("forkserver" if LINUX or sys.platform == "darwin" else "spawn")
    status = iso.status()
    assert status == {"poisoned": False, "memory_limit_mb": 4096, "memory_limit_enforced": None,
                      "start_method": isolation.start_method(),
                      "runs_as_root": isolation.running_as_root()}  # fmt: skip
    # Measured by a child, not assumed from the platform: the warm start runs one tiny query, once.
    assert iso.measure() is LINUX and iso.status()["memory_limit_enforced"] is LINUX
    assert iso.measure() is LINUX


def test_the_child_reports_its_address_space_and_data_limit(lake: Path) -> None:
    """Issue #93 item 2: a probe from the child, not an assumption from the host's core count."""
    iso = Isolation()
    assert iso.last_probe is None
    iso.run(Job(sources(lake), sql="SELECT count(*) AS n FROM toy_cases"))
    probe = iso.last_probe
    assert probe is not None and set(probe) == {"vm_size_kb", "vm_peak_kb", "data_limit_bytes"}
    limit = iso.memory_mb * isolation.MIB
    measured = probe["vm_size_kb"] or 0, probe["vm_peak_kb"] or 0
    # On Linux the child read /proc/self/status and set RLIMIT_DATA to the same bound as RLIMIT_AS; elsewhere the
    # probe reports nothing it couldn't read.
    assert (0 < measured[0] <= measured[1] and measured[1] * 1024 <= limit) is LINUX
    assert (probe["data_limit_bytes"] == limit) is LINUX


def test_the_probe_reads_proc_status_and_says_nothing_where_there_is_none(tmp_path: Path) -> None:
    status = tmp_path / "status"
    status.write_text(
        "Name:\tpython\nVmPeak:\t  2048 kB\nVmSize:\t  1024 kB\nVmRSS:\t 10 kB\n", encoding="ascii"
    )
    got = isolation.probe_child(str(status))
    assert (got["vm_size_kb"], got["vm_peak_kb"]) == (1024, 2048)
    missing = isolation.probe_child(str(tmp_path / "no-proc"))  # macOS, Windows: no /proc
    assert (missing["vm_size_kb"], missing["vm_peak_kb"]) == (None, None)
    status.write_text("VmSize:\n", encoding="ascii")  # a line it can't read is left out, never an error
    assert isolation.probe_child(str(status))["vm_size_kb"] is None


def test_a_probe_travels_with_the_reply_and_a_bad_one_is_refused() -> None:
    probe = {"vm_size_kb": 5, "vm_peak_kb": 6, "data_limit_bytes": None}
    reply, enforced, got = isolation.decode_full(encode(("ok", ["c"], [[1]]), None, probe))
    assert (reply, enforced, got) == (("ok", ["c"], [[1]]), None, probe)
    assert isolation.decode_full(encode(("ok", [], []), True)) == (("ok", [], []), True, None)
    for bad in (
        b'["ok",[],[],true,{"vm_size_kb":"big"}]',
        b'["ok",[],[],true,[1]]',
        b'["ok",[],[],true,{"a":true}]',
    ):
        with pytest.raises(ValueError, match="probe"):
            isolation.decode_full(bad)


def test_running_as_root_is_logged_once_without_request_content(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Issue #93 item 3: root ignores the hub cache's 0444, and DuckDB opens files by path, so say so."""
    caplog.set_level("WARNING", logger="health_data_registry.isolation")
    monkeypatch.setattr(isolation.os, "geteuid", lambda: 0, raising=False)
    iso = Isolation()
    iso.context()
    iso.context()  # once per Isolation, not per query
    warned = [r for r in caplog.records if "running as root" in r.getMessage()]
    assert len(warned) == 1 and iso.status()["runs_as_root"] is True
    caplog.clear()
    monkeypatch.setattr(isolation.os, "geteuid", lambda: 1000, raising=False)
    Isolation().context()
    assert not caplog.records and isolation.running_as_root() is False
    monkeypatch.delattr(isolation.os, "geteuid")  # Windows: no effective user id
    assert isolation.running_as_root() is False


# ------------------------------------------------------------------------------- the child process


def test_a_query_runs_in_a_child_and_the_child_is_gone_after(lake: Path) -> None:
    iso = Recording()
    cols, rows = iso.run(Job(sources(lake), sql="SELECT count(*) AS n FROM toy_cases"))
    assert (cols, rows) == (["n"], [[6]])
    assert len(iso.procs) == 1 and iso.ends == [(0, False)]  # exited by itself, reaped
    with pytest.raises(ValueError, match="closed"):  # and closed: its sentinel fd is released now
        iso.procs[0].is_alive()


def test_an_uninterruptible_call_is_killed_at_the_deadline(lake: Path) -> None:
    """A single long function call ignores con.interrupt(); the child is killed at the deadline anyway."""
    iso = Recording(memory_mb=16_384)  # memory is not what stops it here
    start = time.monotonic()
    with pytest.raises(IsolationRefused) as e:
        iso.run(Job(sources(lake), sql=HUGE, timeout_s=0.3))
    took = time.monotonic() - start
    assert e.value.code == "too_slow" and e.value.message == TOO_SLOW
    assert took < 0.3 + isolation.KILL_MARGIN_S + 1.0  # the query alone runs for several seconds
    assert iso.ends[0][0] == -9  # SIGKILLed, and reaped


def test_the_call_deadline_kills_the_child_and_says_so(lake: Path, registry: Registry) -> None:
    eng = Engine(registry=registry, lake=lake, isolation=Recording(memory_mb=16_384))
    eng.connect()
    start = time.monotonic()
    with call_deadline(0.4), pytest.raises(DeadlineExceeded):
        eng._run(HUGE)
    assert time.monotonic() - start < 2.0
    with pytest.raises(QueryRefused) as e:  # outside a call deadline: the job's own limit, in plain words
        eng._run(HUGE, timeout_s=0.2)
    assert (e.value.code, str(e.value)) == ("too_slow", TOO_SLOW)


@pytest.mark.skipif(not LINUX, reason="RLIMIT_AS is enforced only on Linux (the Space)")
def test_memory_over_the_limit_is_refused_not_an_out_of_memory_of_the_server(lake: Path) -> None:
    iso = Isolation(memory_mb=1536)  # DuckDB's baseline (~1 GiB of address space) plus a little
    with pytest.raises(IsolationRefused) as e:
        iso.run(Job(sources(lake), sql=HUGE, timeout_s=30))
    assert e.value.code == "too_much_memory" and e.value.message == TOO_MUCH_MEMORY
    assert iso.run(Job(sources(lake), sql="SELECT 1 AS x")) == (["x"], [[1]])  # the server carries on


def test_a_large_reply_is_read_whole(lake: Path) -> None:
    """An answer is never cut: a large reply under HDR_QUERY_REPLY_MB comes back whole."""
    iso = Isolation()
    cols, rows = iso.run(Job(sources(lake), sql="SELECT repeat('x', 2000000) AS big"))
    assert cols == ["big"] and len(rows[0][0]) == 2_000_000

    class Pipe:
        def __init__(self, error: str = "bad message length", ready: bool = True) -> None:
            self.error, self.ready = error, ready

        def poll(self, _: float) -> bool:
            return self.ready

        def recv_bytes(self, maxlength: int) -> bytes:
            assert maxlength == iso.reply_mb * isolation.MIB  # read at most the reply limit
            raise OSError(self.error)

    cap = iso.reply_mb * isolation.MIB
    # Killed part-way through a reply, or died mid-reply: no reply; _why says which it was.
    killed = isolation.threading.Event()
    assert iso._read(Pipe("got end of file during message"), 1.0, killed, cap) is None
    assert not killed.is_set()
    killed.set()
    assert iso._read(Pipe(), 1.0, killed, cap) is None
    # A reply over the child's own memory limit (no honest one is) or a read fault: an engine fault, never a cut.
    with pytest.raises(IsolationRefused) as e:
        iso._read(Pipe(), 1.0, isolation.threading.Event(), cap)
    assert (e.value.code, e.value.message) == ("engine_failed", isolation.UNREADABLE)
    # A wait that runs out is a timeout before any cleanup kill happens.
    late = isolation.threading.Event()
    assert iso._read(Pipe(ready=False), 1.0, late, cap) is None and late.is_set()


def test_many_rows_come_back_whole(lake: Path) -> None:
    """Every row the query returned is in the reply, however many."""
    cols, rows = Isolation().run(Job(sources(lake), sql="SELECT range AS n FROM range(300000)"))
    assert cols == ["n"] and len(rows) == 300_000 and rows[-1] == [299_999]


def test_a_timed_out_worker_cant_change_shared_state_after_the_next_request(
    lake: Path, registry: Registry
) -> None:
    """The killed child is reaped before run() returns, held only read-only files, and its reply is never read."""
    db = snapshot_db(lake)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    iso = Recording(memory_mb=16_384)
    eng = Engine(registry=registry, lake=lake, isolation=iso)
    with call_deadline(0.3), pytest.raises(DeadlineExceeded):
        eng._run(HUGE)
    # Gone (killed and reaped) before the next request starts. Under heavy CPU load the deadline can run out
    # before a child is even started (#309); then there is no child to leave behind, so every child that was
    # started, if any, must have been reaped and killed, and none may be left unreaped.
    started, ends = iso.__dict__.get("started", []), iso.__dict__.get("ends", [])
    assert len(ends) == len(started), (started, ends)
    assert iso.__dict__.get("procs", []) == started
    assert all(code == -9 for code, _ in ends), ends
    assert not iso._unreaped
    out = eng.query_metric("toy_cases", "case_count", filters={"condition": "Legionellosis", "year": 2023})
    assert out["rows"] == [[710, 0]]
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert iso.poisoned() is False


def test_isolated_answers_match_in_process_answers(lake: Path, registry: Registry) -> None:
    inproc = Engine(registry=registry, lake=lake)
    iso = Engine(registry=registry, lake=lake, isolation=Isolation())
    args: dict[str, Any] = {"filters": {"condition": "Legionellosis"}, "group_by": ["state", "year"]}
    assert iso.query_metric("toy_cases", "case_count", **args) == inproc.query_metric(
        "toy_cases", "case_count", **args
    )
    sql = "SELECT reporting_area, year, cases FROM toy_cases"
    assert iso.query_sql(sql) == inproc.query_sql(sql)
    assert iso.distinct_values("toy_cases", "reporting_area") == inproc.distinct_values(
        "toy_cases", "reporting_area"
    )
    assert (
        iso.loaded_values("toy_cases", "year")
        == inproc.loaded_values("toy_cases", "year")
        == [2022, 2023, 2024]
    )
    with pytest.raises(QueryRefused) as e:  # a failure inside the child comes back as the guard's own words
        iso.query_sql("SELECT CAST(reporting_area AS INTEGER) AS n FROM toy_cases")
    assert (e.value.code, str(e.value)) == (
        "query_failed",
        "A value could not be converted to the type the query needs.",
    )
    pinned = iso.at({})
    assert pinned is iso and pinned.isolation is iso.isolation


def test_loaded_values_give_up_quietly_when_the_child_refuses(lake: Path, registry: Registry) -> None:
    class Refusing(Isolation):
        def run(self, job: Job, timeout_s: float | None = None) -> tuple[list[str], list[list[Any]]]:
            assert job.timeout_s == 5.0  # describe_dataset's own limit
            raise IsolationRefused("too_slow", TOO_SLOW)

    eng = Engine(registry=registry, lake=lake, isolation=Refusing())
    assert eng.loaded_values("toy_cases", "year") is None

    class Poisoned(Isolation):
        def run(self, job: Job, timeout_s: float | None = None) -> tuple[list[str], list[list[Any]]]:
            raise IsolationRefused("busy", POISONED)

    eng = Engine(registry=registry, lake=lake, isolation=Poisoned())
    with pytest.raises(QueryRefused) as e:  # a poisoned engine is said, not read as "no values"
        eng.loaded_values("toy_cases", "year")
    assert (e.value.code, str(e.value)) == ("busy", POISONED)


# ------------------------------------------------------------------------------------- poisoned


class Unkillable:
    """A child stuck in the kernel: SIGKILL doesn't take, join never returns it."""

    alive = True
    exitcode = None

    def join(self, _: float | None = None) -> None:
        return None

    def is_alive(self) -> bool:
        return self.alive

    def kill(self) -> None:
        return None


def test_a_child_that_cant_be_reaped_poisons_the_engine_until_it_exits(lake: Path) -> None:
    iso = Isolation(kill_wait_s=0.01)
    stuck = Unkillable()
    iso._reap(stuck)
    assert iso.poisoned() and iso.status()["poisoned"] is True
    with pytest.raises(IsolationRefused) as e:
        iso.run(Job(sources(lake), sql="SELECT 1 AS x"))
    assert (e.value.code, e.value.message) == ("busy", POISONED)
    stuck.alive = False  # it finally exits
    assert not iso.poisoned() and iso.run(Job(sources(lake), sql="SELECT 1 AS x")) == (["x"], [[1]])


def test_why_a_child_gave_no_reply() -> None:
    import signal

    stopped = ("engine_failed", isolation.STOPPED)
    memory = ("too_much_memory", TOO_MUCH_MEMORY)
    assert Isolation._why(-9, killed=True) == ("too_slow", TOO_SLOW)
    assert Isolation._why(-signal.SIGKILL, killed=False) == memory  # the kernel's out-of-memory kill
    assert Isolation._why(-signal.SIGABRT, killed=False) == memory  # an abort on a refused allocation
    assert Isolation._why(-signal.SIGKILL, killed=False, forced=True) == stopped  # the server's own reap kill
    for sig in ("SIGSEGV", "SIGXFSZ", "SIGBUS", "SIGTERM"):  # a crash is never "needed more memory"
        if hasattr(signal, sig):
            assert Isolation._why(-int(getattr(signal, sig)), killed=False) == stopped
    assert Isolation._why(1, killed=False) == stopped
    assert Isolation._why(None, killed=False) == stopped
    with pytest.raises(IsolationRefused) as e:
        Isolation().run(Job(()), timeout_s=0)
    assert e.value.code == "too_slow"


def test_a_wait_that_runs_out_is_a_timeout_even_before_the_timer_kills(
    lake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #92 review: when poll() gave up before the kill timer ran, the reap's SIGKILL read as out of memory."""

    class Never:  # the race: the timer thread hasn't run when poll returns
        def __init__(self, *_: Any) -> None:
            self.daemon = True

        def start(self) -> None:
            return None

        def cancel(self) -> None:
            return None

    monkeypatch.setattr(isolation.threading, "Timer", Never)
    iso = Recording(memory_mb=16_384)
    with pytest.raises(IsolationRefused) as e:
        iso.run(Job(sources(lake), sql=HUGE, timeout_s=0.2))
    assert (e.value.code, e.value.message) == ("too_slow", TOO_SLOW)
    assert iso.ends[0] == (-9, True)  # the cleanup kill, not the memory limit


def test_a_child_that_cant_start_closes_its_pipe_and_says_so_plainly(monkeypatch: pytest.MonkeyPatch) -> None:
    import multiprocessing

    pipes: list[Any] = []

    class Ctx:
        def Pipe(self, duplex: bool) -> Any:  # noqa: N802 - multiprocessing's own name
            pipes.extend(multiprocessing.Pipe(duplex=duplex))
            return pipes[0], pipes[1]

        def Process(self, **_: Any) -> Any:  # noqa: N802 - multiprocessing's own name
            class P:
                def start(self) -> None:
                    raise OSError(11, "Resource temporarily unavailable")  # EAGAIN from fork

            return P()

    iso = Isolation()
    iso._ctx = Ctx()
    with pytest.raises(IsolationRefused) as e:
        iso.run(Job((), sql="SELECT 1"))
    assert (e.value.code, e.value.message) == ("engine_failed", isolation.NOT_STARTED)
    assert all(p.closed for p in pipes) and len(pipes) == 2

    class NoPipes(Ctx):
        def Pipe(self, duplex: bool) -> Any:  # noqa: N802 - multiprocessing's own name
            raise OSError(24, "Too many open files")

    iso._ctx = NoPipes()
    with pytest.raises(IsolationRefused) as e:
        iso.run(Job((), sql="SELECT 1"))
    assert (e.value.code, e.value.message) == ("engine_failed", isolation.NOT_STARTED)


@pytest.mark.parametrize(
    "reply",
    [
        b"not json",
        b'{"a": 1}',
        b'["ok", [], [], "yes"]',
        b'["ok"]',
        b'["ok", [], [{"$t": "pickle", "v": 1}]]',
        b'["ok", [], [{"$t": "dict", "v": [[[[1]], 1]]}]]',
        b'["ok", 5, []]',
        b"[" * 100_000,
    ],
)
def test_a_reply_that_cant_be_decoded_is_refused_in_plain_words(reply: bytes) -> None:
    class Garbled(Isolation):
        def _read(self, *_: Any) -> bytes | None:
            return reply

    with pytest.raises(IsolationRefused) as e:
        Garbled().run(Job((), sql="SELECT 1"))
    assert (e.value.code, e.value.message) == ("engine_failed", isolation.UNREADABLE)


def test_the_child_keeps_no_secret_and_writes_nothing_to_a_log_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = {
        "HOME": "/home/x",
        "PATH": "/bin",
        "HF_TOKEN": "secret",
        "HDR_SIGNING_KEY": "secret",
        "SPACE_SIGNING_SECRET": "secret",
    }
    monkeypatch.setattr(isolation.os, "environ", fake)
    isolation.scrub_environment()
    assert fake == {"HOME": "/home/x", "PATH": "/bin"}


def _write_after_quiet(path: str) -> None:  # runs in a spawned child
    import os
    import resource

    isolation.quiet_output()
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    os.write(2, b"a library writing to stderr")
    print("and to stdout")
    try:
        with open(path, "w") as f:  # noqa: PTH123 - the plain call a library would make
            f.write("x")
    except OSError:
        os._exit(3)  # refused with an error (EFBIG), not killed by SIGXFSZ
    os._exit(0)


@pytest.mark.skipif(not LINUX, reason="RLIMIT_FSIZE and SIGXFSZ behave this way on Linux")
def test_output_under_rlimit_fsize_never_kills_the_child(tmp_path: Path) -> None:
    """PR #92 review: inherited stderr pointing at a log file would SIGXFSZ the child under RLIMIT_FSIZE 0."""
    import multiprocessing

    p = multiprocessing.get_context("spawn").Process(target=_write_after_quiet, args=(str(tmp_path / "f"),))
    p.start()
    p.join(60)
    assert p.exitcode == 3


def test_only_the_tables_a_query_reads_go_to_the_child(lake: Path, registry: Registry) -> None:
    """PR #92 review: every source went to every child; a broken one elsewhere failed every query."""
    jobs: list[Job] = []

    class Watching(Isolation):
        def run(self, job: Job, timeout_s: float | None = None) -> tuple[list[str], list[list[Any]]]:
            jobs.append(job)
            return super().run(job, timeout_s)

    eng = Engine(registry=registry, lake=lake, isolation=Watching())
    eng.connect()
    eng._sources.append(Source("table", "broken_elsewhere"))  # would fail build_connection if it were sent
    out = eng.query_metric("toy_cases", "case_count", filters={"condition": "Legionellosis", "year": 2023})
    assert out["rows"] == [[710, 0]]
    assert eng.query_sql("SELECT count(*) AS n FROM toy_cases")["rows"] == [
        [6, 5]
    ]  # and without the total row
    assert eng.distinct_values("toy_cases", "year") == [2022, 2023, 2024]
    assert eng.loaded_values("toy_cases", "year") == [2022, 2023, 2024]
    assert [[s.dataset_id for s in j.sources] for j in jobs] == [["toy_cases"]] * 4


def test_the_child_opens_duckdb_with_its_thread_and_memory_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR #92 review: a connection opened at DuckDB's defaults starts a thread per CPU before harden() runs."""
    import duckdb

    seen: list[dict[str, str]] = []
    real = duckdb.connect

    def connect(database: str, config: dict[str, str] | None = None) -> Any:
        seen.append(dict(config or {}))
        return real(database, config=config or {})

    monkeypatch.setattr(duckdb, "connect", connect)
    con = isolation.build_connection((), "1GB")
    assert seen == [
        {
            "threads": "2",
            "memory_limit": "1GB",
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
            "allow_community_extensions": "false",
            "allow_unsigned_extensions": "false",
        }
    ]
    assert con.execute("SELECT current_setting('threads')").fetchone() == (2,)


@pytest.mark.skipif(not hasattr(isolation.os, "pidfd_open"), reason="pidfd is Linux 5.3+")
def test_the_kill_goes_through_a_pidfd_so_it_cant_reach_a_reused_pid() -> None:
    import subprocess

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])  # noqa: S603 - our own Python
    target = isolation.Target(child)
    assert target.fd is not None
    target.kill()
    assert child.wait(10) == -9
    target.kill()  # gone: a no-op, never an error
    target.close()
    target.close()
    assert target.fd is None

    class NoPid:
        killed = False

        def kill(self) -> None:
            NoPid.killed = True

    fallback = isolation.Target(NoPid())
    assert fallback.fd is None
    fallback.kill()
    assert NoPid.killed


def test_overhead_of_a_child_per_query_is_small(lake: Path, registry: Registry) -> None:
    """Not a benchmark: a guard against a start method that loads Python and DuckDB for every query."""
    inproc = Engine(registry=registry, lake=lake)
    iso = Engine(registry=registry, lake=lake, isolation=Isolation())
    args: dict[str, Any] = {"filters": {"condition": "Legionellosis", "year": 2023}}
    iso.query_metric("toy_cases", "case_count", **args)  # starts the forkserver once
    start = time.monotonic()
    for _ in range(5):
        iso.query_metric("toy_cases", "case_count", **args)
    per_query = (time.monotonic() - start) / 5
    start = time.monotonic()
    for _ in range(5):
        inproc.query_metric("toy_cases", "case_count", **args)
    assert per_query - (time.monotonic() - start) / 5 < 1.0


def test_a_restricted_live_table_is_rebuilt_in_the_child_from_memory(tmp_path: Path) -> None:
    """A live source (never stored) reaches the child as its finished table over the pipe, never as a file."""
    reg = load_registry(ROOT)
    dataset = "detroit_dhd_covid_archive_daily"
    inproc = engine(reg, tmp_path, dataset, COVID_ROWS)
    iso = engine(reg, tmp_path, dataset, COVID_ROWS)
    iso.isolation = Isolation()
    args: dict[str, Any] = {"period": {"start": "2021-01-03", "end": "2021-01-12"}}
    want = inproc.query_metric(dataset, "daily_covid19_cases", **args)
    assert iso.query_metric(dataset, "daily_covid19_cases", **args) == want and want["rows"]
    assert [s.kind for s in iso._sources] == ["table"] and iso._sources[0].path is None


def test_env_mb_rejects_non_ascii_digits_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_TEST_MB", "²")
    with pytest.raises(ValueError, match="whole number"):
        isolation._env_mb("HDR_TEST_MB", 512, 64)


def test_parent_reply_read_cap_matches_the_reply_limit() -> None:
    assert not hasattr(isolation, "MAX_REPLY_BYTES")
    seen: list[int] = []

    class Capturing(Isolation):
        @staticmethod
        def _read(reader: Any, wait: float, killed: Any, max_bytes: int) -> bytes | None:
            seen.append(max_bytes)
            return Isolation._read(reader, wait, killed, max_bytes)

    Capturing(reply_mb=256).run(Job((), sql="SELECT 1"))
    assert seen == [256 * isolation.MIB]


def test_a_reply_over_the_limit_is_refused_in_plain_words_never_cut(lake: Path) -> None:
    iso = Isolation(reply_mb=1)
    with pytest.raises(IsolationRefused) as e:
        iso.run(Job(sources(lake), sql="SELECT repeat('x', 2000000) AS big"))
    assert (e.value.code, e.value.message) == ("reply_too_large", isolation.REPLY_TOO_LARGE)
    cols, rows = iso.run(Job(sources(lake), sql="SELECT repeat('x', 500000) AS big"))
    assert cols == ["big"] and len(rows[0][0]) == 500_000  # under it, whole


def test_the_reply_limit_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Isolation().reply_mb == isolation.DEFAULT_REPLY_MB
    monkeypatch.setenv("HDR_QUERY_REPLY_MB", "64")
    assert Isolation().reply_mb == 64
    monkeypatch.setenv("HDR_QUERY_REPLY_MB", "0")
    with pytest.raises(ValueError, match="HDR_QUERY_REPLY_MB"):
        Isolation()


def test_running_as_root_warning_passes_through_privacy_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import logging

    from health_data_registry import hosted

    monkeypatch.setattr(isolation, "running_as_root", lambda: True)
    buf = io.StringIO()
    handler = hosted.configure_logging(buf)
    try:
        Isolation().context()
    finally:
        logging.getLogger().removeHandler(handler)
    logged = buf.getvalue()
    assert "running as root" in logged and "details withheld" not in logged


# ------------------------------------------------------- private and restricted tables reach the child finished


PUBLIC_DOI, PRIVATE_DOI = "10.1093/ofid/ofad500.001", "10.1093/ofid/ofaf695.003"


def abstract_store(lake: Path) -> Engine:
    """A private store without models (synthetic abstracts), on the hosted server."""
    reg = load_registry(ROOT)
    rows = [
        a_row(PUBLIC_DOI, title="C. auris in Michigan", condition_tags="candida_auris",
              geography_tags="michigan", abstract_tier="public", abstract_text="Open text."),
        a_row(PRIVATE_DOI, title="HIV care", abstract_tier="private", abstract_text="Private words."),
    ]  # fmt: skip
    private.write_rows(lake, reg.get("idweek_abstracts"), "year=2025", rows, complete=True)
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False, hosted=True)


def test_a_private_source_without_models_reaches_the_child(tmp_path: Path) -> None:
    """Its table was never handed over, so find_prior_work and query_sql failed on the hosted server."""
    eng = abstract_store(tmp_path)
    eng.isolation = Isolation()
    reg = eng.registry
    found = tools.find_prior_work(
        reg, eng, condition="C. auris", geography="Michigan", conference="IDWeek", fmt="json"
    )
    assert isinstance(found, dict) and [r[found["columns"].index("doi")] for r in found["rows"]] == [
        PUBLIC_DOI
    ]
    for name in ("idweek_abstracts", "IDWeek_Abstracts", '"IDWEEK_ABSTRACTS"'):
        out = eng.query_sql(f"SELECT doi, abstract_text FROM {name} ORDER BY doi")
        assert out["rows"] == [[PUBLIC_DOI, "Open text."], [PRIVATE_DOI, "Private words."]], name
    hit = tools.find_prior_work(reg, eng, condition="Private words", fmt="json")  # in the text only
    assert isinstance(hit, dict) and [r[hit["columns"].index("doi")] for r in hit["rows"]] == [PRIVATE_DOI]
    assert hit["rows"][0][hit["columns"].index("abstract_text")] == "Private words."


def handed_over(tmp_path: Path, kind: str) -> tuple[Engine, str]:
    """An engine with an Isolation holding one finished table: a private store without and with models, or a live
    table."""
    reg = load_registry(ROOT)
    if kind == "private":
        eng, dataset = abstract_store(tmp_path), "idweek_abstracts"
    elif kind == "private_models":
        eng, dataset = private_engine(tmp_path, "mdhhs_sti_trends"), "mdhhs_sti_trends"
    else:
        dataset = "detroit_dhd_covid_archive_daily"
        eng = engine(reg, tmp_path, dataset, COVID_ROWS)
    eng.isolation = Isolation()
    eng.manifest(dataset)
    return eng, dataset


def job_source(eng: Engine, dataset: str) -> Source:
    (source,) = [s for s in eng._sources if s.dataset_id == dataset]
    return source


def contents(con: Any, name: str) -> tuple[list[Any], str]:
    """Its columns with their exact types, and every value in order (as text of the Python values, so NaN compares)."""
    return con.execute(f'DESCRIBE "{name}"').fetchall(), repr(
        con.execute(f'SELECT * FROM "{name}"').fetchall()
    )


@pytest.mark.parametrize("kind", ["private", "private_models", "live"])
def test_the_child_holds_the_parents_table_and_reruns_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    eng, dataset = handed_over(tmp_path, kind)
    source = job_source(eng, dataset)
    if kind == "private":  # a store of rows is handed as its file
        assert source.kind == "parquet" and source.path is not None
    else:
        assert source.kind == "table" and source.table is not None
    ran: list[str] = []
    for module, name in (
        (live, "load_live"), (live, "run_models"), (live, "run_rules"), (live, "check_rules"),
        (live, "stage_compiled"), (live, "stage_checked"), (quality, "run_rules"),
    ):  # fmt: skip
        monkeypatch.setattr(module, name, lambda *a, _name=name, **k: ran.append(_name))
    child = isolation.build_connection((source,))
    assert ran == []
    want_columns, want_rows = contents(eng.connect(), dataset)
    got_columns, got_rows = contents(child, dataset)
    # A view reports every column as nullable; the names, types and order are the parent's.
    assert [c[:2] for c in got_columns] == [c[:2] for c in want_columns] and got_rows == want_rows
    child.close()
    _, rows = eng._run(f'SELECT * FROM "{dataset}"', tables=(dataset,))  # through a real child
    assert repr(rows) == repr([list(r) for r in eng.connect().table(dataset).fetchall()])


def test_every_private_or_live_table_the_server_holds_is_one_the_child_is_handed(tmp_path: Path) -> None:
    for kind in ("private", "private_models", "live"):
        eng, dataset = handed_over(tmp_path / kind, kind)
        held = {i for i, m in eng.manifests.items() if m.origin in ("private", "publisher")}
        handed = {s.dataset_id for s in eng._sources if s.kind in ("table", "parquet")}
        assert dataset in held and held == handed


def test_a_column_with_one_value_is_sent_and_held_once(tmp_path: Path) -> None:
    """A live read's provenance repeats every page's sha256 on every row, which cost a child gigabytes."""
    eng, dataset = handed_over(tmp_path, "private_models")
    source = job_source(eng, dataset)
    table = source.table
    assert table is not None
    names = [c for c, _ in table.columns]
    at = names.index("raw_sha256")
    assert at in table.fixed and table.values[at] == []
    repeated = table.values[names.index("statistic")]
    assert len({id(v) for v in repeated}) == len(
        set(repeated)
    )  # a value repeated down a column is one string
    child = isolation.build_connection((source,))
    rows = child.execute(f'SELECT count(*) FROM "{dataset}"').fetchone()[0]
    stored = child.execute(
        "SELECT column_name FROM duckdb_columns() WHERE table_name = ?", [f"_rows_{dataset}"]
    ).fetchall()
    child.close()
    assert rows > 1 and ("raw_sha256",) not in stored and len(stored) == len(names) - len(table.fixed)


@pytest.mark.parametrize("rows", [0, 1, 3])
def test_every_type_and_value_survives_the_hand_over(rows: int) -> None:
    import duckdb

    declared = (
        "i INTEGER, b BIGINT, f BOOLEAN, x DOUBLE, d DATE, ts TIMESTAMP, m DECIMAL(38, 6), s VARCHAR, "
        "empty VARCHAR, same VARCHAR, nul VARCHAR"
    )
    values = [
        (1, 2**62, True, float("nan"), "2024-02-29", "2024-01-02 03:04:05.000007", "1.100000", "a'b\n\u00e9",
         None, "it's", "a\x00b"),
        (None, -(2**62), False, -0.0, None, None, None, "", None, "it's", "a\x00b"),
        (3, None, None, 0.1 + 0.2, "1999-12-31", "1999-12-31 23:59:59", "-0.000001", None, None, "it's", "a\x00b"),
    ]  # fmt: skip
    parent = duckdb.connect(":memory:")
    parent.execute(f"CREATE TABLE t ({declared})")
    for row in values[:rows]:
        parent.execute(f"INSERT INTO t VALUES ({', '.join('?' * len(row))})", list(row))
    child = duckdb.connect(":memory:")
    isolation.load_table(child, "t", isolation.read_table(parent, "t"))
    assert [c[:2] for c in contents(child, "t")[0]] == [c[:2] for c in contents(parent, "t")[0]]
    assert contents(child, "t")[1] == contents(parent, "t")[1]


def found(eng: Engine, words: str) -> tuple[list[str], str]:
    """The DOIs find_prior_work lists for these words, and its notes."""
    out = tools.find_prior_work(eng.registry, eng, condition=words, fmt="json")
    assert isinstance(out, dict), out
    dois = [r[out["columns"].index("doi")] for r in out.get("rows", [])]
    return dois, " ".join(out["notes"])


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM _rows_idweek_abstracts",
        "SELECT * FROM _ROWS_IDWEEK_ABSTRACTS",
        'SELECT * FROM "_rows_idweek_abstracts"',
        "SELECT * FROM temp.main._rows_idweek_abstracts",
        "WITH _rows_idweek_abstracts AS (SELECT * FROM _rows_idweek_abstracts) SELECT * FROM _rows_idweek_abstracts",
        "SELECT * FROM idweek_abstracts WHERE doi IN (SELECT doi FROM _rows_idweek_abstracts)",
    ],
)
def test_query_sql_never_reads_the_table_behind_a_handed_over_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sql: str
) -> None:
    # A store kept as a table (its file couldn't be written) holds a repeated column behind a view.
    monkeypatch.setattr(built_files, "replace_table", lambda *a: None)
    eng = abstract_store(tmp_path)
    eng.isolation = Isolation()
    eng.manifest("idweek_abstracts")
    assert eng.connect().execute("SELECT count(*) FROM _rows_idweek_abstracts").fetchone() == (
        2,
    )  # it exists
    with pytest.raises(SqlRefused):
        eng.query_sql(sql)


def test_loading_another_source_builds_neither_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[str] = []
    load = live.load_live

    def counting(con: Any, ds: Any, *args: Any, **kwargs: Any) -> Any:
        built.append(ds.id)
        return load(con, ds, *args, **kwargs)

    monkeypatch.setattr(live, "load_live", counting)
    eng = private_engine(tmp_path, "mdhhs_sti_trends", "mdhhs_hiv_trends")
    eng.manifest("mdhhs_sti_trends")
    before = contents(eng.connect(), "mdhhs_sti_trends")
    notes = eng.manifest("mdhhs_sti_trends").notes
    eng.manifest("mdhhs_hiv_trends")  # reconnects
    assert built == ["mdhhs_sti_trends", "mdhhs_hiv_trends"]
    assert contents(eng.connect(), "mdhhs_sti_trends")[1] == before[1]
    assert eng.manifest("mdhhs_sti_trends").notes == notes
    eng._private["mdhhs_sti_trends"] = eng._read_private(eng.registry.get("mdhhs_sti_trends"))  # read again
    eng._reconnect()
    assert built.count("mdhhs_sti_trends") == 2
