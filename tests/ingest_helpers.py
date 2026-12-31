"""Shared by the ingestion tests: a made-up response, a getter that records what it is asked and a checkpoint."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from fnmatch import fnmatch
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from health_data_registry import checkpoint
from health_data_registry.store import RawFetch


def response(url: str) -> RawFetch:
    body = url.encode()
    return RawFetch(url, body, hashlib.sha256(body).hexdigest(), datetime(2026, 1, 1, tzinfo=UTC))


class FakeHub:
    """Private datasets held in memory: what was uploaded is what a later download writes."""

    def __init__(self, private: bool = True) -> None:
        self.private, self.calls = private, []
        self.repos: dict[str, dict[str, bytes]] = {}

    def repo_info(self, repo_id: str, repo_type: str) -> Any:
        return SimpleNamespace(private=self.private)

    def snapshot_download(self, repo_id: str, **kw: Any) -> None:
        assert kw["repo_type"] == "dataset"
        self.calls.append(("get", repo_id, tuple(kw["allow_patterns"])))
        for name, content in self.repos.get(repo_id, {}).items():
            if any(fnmatch(name, p) for p in kw["allow_patterns"]):
                target = Path(kw["local_dir"]) / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)

    def upload_folder(self, **kw: Any) -> None:
        assert kw["repo_type"] == "dataset"  # HfApi's default is a model repo
        self.calls.append(("put", kw["repo_id"], tuple(kw["allow_patterns"])))
        folder = Path(kw["folder_path"])
        for path in folder.rglob("*"):
            name = path.relative_to(folder).as_posix()
            wanted = any(fnmatch(name, p) for p in kw["allow_patterns"])
            if path.is_file() and wanted and not any(fnmatch(name, p) for p in kw["ignore_patterns"]):
                self.repos.setdefault(kw["repo_id"], {})[name] = path.read_bytes()


class Recording:
    """A getter that notes each address it answers, with `answer`'s response. Given an `error`, it raises it once,
    in place of answering after `after` responses."""

    def __init__(
        self,
        answer: Callable[..., RawFetch] = response,
        *,
        error: BaseException | None = None,
        after: int = 0,
    ) -> None:
        self.answer, self.error, self.after = answer, error, after
        self.urls: list[str] = []

    def __call__(self, url: str, *args: Any, **kwargs: Any) -> RawFetch:
        if self.error is not None and len(self.urls) == self.after:
            error, self.error = self.error, None
            raise error
        self.urls.append(url)
        return self.answer(url, *args, **kwargs)


def crawl(tmp_path: Path, config: str = "a", scope: str = "latest", **over: Any) -> checkpoint.Crawl:
    raw = tmp_path / "raw"
    raw.mkdir(exist_ok=True)

    def keep(fetched: RawFetch) -> None:
        (raw / fetched.sha256).write_bytes(fetched.content)

    return checkpoint.Crawl(tmp_path, "one", scope, config, raw, keep, **over)
