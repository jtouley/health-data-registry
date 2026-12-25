"""A stand-in for Hugging Face buckets, kept on disk: tests never touch the real Hub."""

from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any


class Missing(Exception):
    def __init__(self) -> None:
        super().__init__("not found")
        self.response = SimpleNamespace(status_code=404)


class FakeBuckets:
    """The bucket calls handoff.py makes. A bucket is public unless created private, as on the Hub."""

    def __init__(self, root: Path, *, private: bool | None = True) -> None:
        self.root = root
        self.private = private  # None: the bucket doesn't exist yet
        self.writes: list[str] = []

    def bucket_info(self, bucket_id: str) -> Any:
        if self.private is None:
            raise Missing
        return SimpleNamespace(id=bucket_id, private=self.private)

    def create_bucket(self, bucket_id: str, *, private: bool | None = None, exist_ok: bool = False) -> None:
        self.private = bool(private)

    def put(self, path: str, source: Path) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    def paths(self) -> list[str]:
        return sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file())

    def list_bucket_tree(self, bucket_id: str, prefix: str = "", *, recursive: bool = False) -> list[Any]:
        return [SimpleNamespace(type="file", path=p) for p in self.paths() if p.startswith(prefix)]

    def batch_bucket_files(
        self, bucket_id: str, *, add: list[tuple[Path, str]] | None = None, delete: list[str] | None = None
    ) -> None:
        assert bucket_id  # every call names the bucket it was checked against
        for source, path in add or []:
            self.writes.append(path)
            self.put(path, source)
        for path in delete or []:
            (self.root / path).unlink(missing_ok=True)

    def download_bucket_files(
        self, bucket_id: str, files: list[tuple[str, Path]], *, raise_on_missing_files: bool = False
    ) -> None:
        assert bucket_id
        for path, target in files:
            # As on the Hub: a file that is gone is skipped unless the caller asked for it to raise.
            if raise_on_missing_files or (self.root / path).is_file():
                shutil.copyfile(self.root / path, target)
