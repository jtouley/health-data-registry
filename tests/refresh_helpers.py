"""refresh.yml's own run scripts, offline (tests/test_refresh_jobs.py).

A stand-in ``uv`` on PATH sends each command the script runs to one long-lived process with the package imported,
which forks to run it: the real command line, against a made-up publisher and a Hub kept on disk. Without the
fork server each command would pay the imports again.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import runpy
import shutil
import socket
import sys
from multiprocessing.synchronize import Event
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
# What the made-up publisher serves for every source, and the columns its metadata lists.
ROWS = [
    {"states": "MICHIGAN", "year": "2023", "label": "Legionellosis", "m1": "310", "m2": "3.1"},
    {"states": "US RESIDENTS", "year": "2023", "label": "Legionellosis", "m1": "9000", "m2": "2.7"},
]

CLIENT = """#!{python} -IS
import json, os, socket, sys
s = socket.socket(socket.AF_UNIX)
s.connect({socket!r})
socket.send_fds(s, [b"."], [0, 1, 2])
s.sendall(json.dumps([sys.argv[1:], os.getcwd(), dict(os.environ)]).encode())
s.shutdown(socket.SHUT_WR)
sys.exit(int(s.recv(16) or 1))
"""


class FakeDatasets:
    """The HfApi calls export-public makes, on disk: a commit's files, and each tag's copy of them."""

    def __init__(self, root: Path) -> None:
        self.head, self.tags = root / "head", root / "tags"

    def create_repo(self, repo_id: str, **_kw: Any) -> None:
        self.head.mkdir(parents=True, exist_ok=True)

    def list_repo_refs(self, repo_id: str, **_kw: Any) -> Any:
        return SimpleNamespace(tags=[SimpleNamespace(name=p.name) for p in sorted(self.tags.glob("*"))])

    def create_commit(self, *, operations: list[Any], **_kw: Any) -> Any:
        for op in operations:
            target = self.head / op.path_in_repo
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(op.path_or_fileobj, target)
        return SimpleNamespace(oid="0" * 40)

    def create_tag(self, repo_id: str, *, tag: str, **_kw: Any) -> None:
        shutil.copytree(self.head, self.tags / tag)

    def hf_hub_download(self, repo_id: str, filename: str, **kw: Any) -> str:
        from huggingface_hub.errors import EntryNotFoundError

        found = (self.tags / kw["revision"] if kw.get("revision") else self.head) / filename
        if not found.is_file():
            raise EntryNotFoundError(filename)
        return str(found)


def _install_fakes() -> None:
    import hashlib
    from datetime import UTC, datetime
    from urllib.parse import urlsplit

    import huggingface_hub

    from health_data_registry import crawl, fetch, handoff
    from tests.handoff_helpers import FakeBuckets
    from tests.offline_helpers import block_network

    def answer(url: str, **_kw: Any) -> fetch.FetchResult:
        path = urlsplit(url).path
        down = os.environ.get("FAKE_DOWN", "")
        if path == "/robots.txt" or (down and down in path):
            raise fetch.FetchRefused("http_error", f"The fake publisher has no {url}", status=404)
        columns = {"columns": [{"fieldName": name} for name in ROWS[0]]}
        body = json.dumps(columns if path.startswith("/api/views/") else ROWS).encode()
        sha = hashlib.sha256(body).hexdigest()
        return fetch.FetchResult(url, url, 200, body, None, sha, datetime.now(UTC))

    patch = pytest.MonkeyPatch()  # for the life of the server: every fork inherits it
    block_network(patch)
    patch.setattr(fetch, "fetch", answer)
    patch.setattr(crawl, "MIN_INTERVAL_S", 0.0)
    patch.setattr(handoff, "client", lambda: FakeBuckets(Path(os.environ["FAKE_HUB"]) / "bucket"))
    patch.setattr(huggingface_hub, "HfApi", lambda **_kw: FakeDatasets(Path(os.environ["FAKE_HUB"]) / "data"))


def _run(argv: list[str]) -> int:
    """One ``uv`` command line, as the workflow writes it."""
    assert argv[:2] == ["run", "--no-sync"], argv
    program, *rest = argv[2:]
    sys.argv = [program, *rest]
    if program == "health-data-registry":
        if rest[0] in ("pin-build", "gate"):  # dbt and the gate: tests/test_ingest_smoke.py runs them
            return 0
        from health_data_registry import cli

        return int(cli.main(rest))
    assert program == "python", argv
    if rest[0] == "-":  # a script on stdin, run from a file as `python -` would run it
        script = Path("stdin.py")
        with os.fdopen(0, "rb") as piped:  # multiprocessing points sys.stdin at nothing
            script.write_bytes(piped.read())
        runpy.run_path(str(script), run_name="__main__")
        return 0
    if rest[0] == "-m":
        return int(importlib.import_module(rest[1]).main(rest[2:]))
    sys.argv = rest
    runpy.run_path(str(ROOT / rest[0]), run_name="__main__")
    return 0


def _forked(argv: list[str], cwd: str, env: dict[str, str], fds: list[int]) -> None:
    """In the fork: take the caller's streams, folder and environment, run its command and exit."""
    import traceback

    code = 1
    try:
        for target, fd in enumerate(fds):
            os.dup2(fd, target)
        os.chdir(cwd)
        os.environ.clear()
        os.environ.update(env)
        code = _run(argv)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else int(e.code is not None)
    except BaseException:
        traceback.print_exc()
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)


def _answer(conn: socket.socket) -> None:
    """One caller: its streams, then its command line; its exit code back."""
    _, fds, _, _ = socket.recv_fds(conn, 1, 3)
    argv, cwd, env = json.loads(b"".join(iter(lambda: conn.recv(65536), b"")))
    pid = os.fork()
    if pid == 0:
        _forked(argv, cwd, env, fds)
    for fd in fds:
        os.close(fd)
    conn.sendall(str(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])).encode())


def serve(address: str, ready: Event) -> None:
    _install_fakes()
    server = socket.socket(socket.AF_UNIX)
    server.bind(address)
    server.listen()
    ready.set()
    while True:
        conn, _ = server.accept()
        with contextlib.suppress(ChildProcessError):
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        if (
            os.fork() == 0
        ):  # a caller at a time each, because a command can run others (scripts/fetch_group.py)
            server.close()
            with conn:
                _answer(conn)
            os._exit(0)
        conn.close()
