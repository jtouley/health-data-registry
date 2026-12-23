"""Settings kept out of the public repository (the maintainer's decision of 23 Dec 2026).

They are files under ``control_plane/`` of the private ops dataset ``naming.ops_dataset("source-index")``. A
settings file is found, in this order:

1. a local folder: the ``folder`` argument, else ``$HDR_SETTINGS_DIR``;
2. the private dataset, read with the token the job already has (by default the server's read-only
   ``HDR_PRIVATE_HF_TOKEN``). A dataset that isn't private is never read.

There is no fallback in code: without either, ``SettingsUnavailable`` says why. Every read carries the file's
sha256 and, when it came from the dataset, the dataset and commit, for the run's output (``Settings.record``).
``python -m health_data_registry.private_settings fetch --to DIR NAME...`` is the one step of a workflow that
holds a token: it writes the files and their record to a folder, which later steps read with no token.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from health_data_registry import deadline, naming, private

DIR_ENV: Final = "HDR_SETTINGS_DIR"
TOKEN_ENV: Final = private.HF_TOKEN_ENV
JOB_ENV: Final = "HF_TOKEN"  # a workflow step's own token
JOB: Final = "source-index"
REMOTE_DIR: Final = "control_plane"
DISCOVERY: Final = "discovery.yaml"
TAG_RULES: Final = "research_tags.yaml"
DASHBOARD_SCAN: Final = "dashboard_scan.yaml"
FILES: Final = (DISCOVERY, TAG_RULES, DASHBOARD_SCAN)
RECORD: Final = "settings_record.json"
TTL_S: Final = 3600.0


class SettingsUnavailable(ValueError):
    """A settings file can't be had. The message is in plain words and never holds a token."""


@dataclass(frozen=True)
class Settings:
    name: str
    data: bytes
    dataset: str | None = None  # None: a local folder with no record of where it came from
    revision: str | None = None

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    @property
    def text(self) -> str:
        try:
            return self.data.decode("utf-8")
        except UnicodeDecodeError as e:
            raise SettingsUnavailable(f"the settings file {self.name} is not readable text") from e

    def record(self) -> dict[str, str | None]:
        """What a run's output says about the settings it used."""
        return {"file": self.name, "sha256": self.sha256, "dataset": self.dataset, "commit": self.revision}


def configured(folder: Path | None = None, *, token_env: str = TOKEN_ENV) -> bool:
    """Whether a folder or a token is given at all: without one, a check that needs settings is skipped."""
    return bool(folder or os.environ.get(DIR_ENV, "").strip() or os.environ.get(token_env, "").strip())


def read(
    name: str,
    *,
    folder: Path | None = None,
    token_env: str = TOKEN_ENV,
    downloader: private.Downloader | None = None,
) -> Settings:
    """One settings file, from the local folder when one is given, else from the private dataset."""
    if name not in FILES:
        raise ValueError(f"{name!r} is not a settings file")
    env = os.environ.get(DIR_ENV, "").strip()
    local = folder or (Path(env).expanduser() if env else None)
    if local is not None:
        return _from_folder(local, name)
    token = os.environ.get(token_env, "").strip()
    if not token:
        raise SettingsUnavailable(
            f"the settings file {name} is kept privately and isn't set up here: set {DIR_ENV} to a folder that "
            f"holds it, or set {token_env} to a token that can read the private settings dataset"
        )
    found = deadline.bounded(lambda: _from_dataset(token, downloader or _download)).get(name)
    if found is None:
        raise SettingsUnavailable(f"the private settings dataset holds no {REMOTE_DIR}/{name}")
    return found


def _from_folder(folder: Path, name: str) -> Settings:
    try:
        data = (folder / name).read_bytes()
    except OSError as e:
        raise SettingsUnavailable(
            f"the settings folder ({DIR_ENV} or --settings) holds no readable {name} ({type(e).__name__})"
        ) from e
    got = Settings(name, data)
    try:
        noted = json.loads((folder / RECORD).read_text(encoding="utf-8")).get(name) or {}
    except (OSError, ValueError, AttributeError):
        return got
    if not isinstance(noted, dict) or noted.get("sha256") != got.sha256:
        return got  # the file was changed since it was fetched: no commit is claimed for it
    return Settings(name, data, noted.get("dataset"), noted.get("commit"))


def _download(repo: str, token: str, local_dir: Path) -> str | None:
    return private.download_private(repo, token, local_dir, [f"{REMOTE_DIR}/{n}" for n in FILES])


_lock = threading.Lock()
# By dataset and a digest of the token (never the token): when it was last read, and what came of it.
_cache: dict[tuple[str, str], tuple[float, dict[str, Settings] | SettingsUnavailable]] = {}


def forget() -> None:
    """Drop what was read from the dataset (tests)."""
    with _lock:
        _cache.clear()


def _from_dataset(token: str, downloader: private.Downloader) -> dict[str, Settings]:
    """Every settings file of the dataset, read into memory and held for TTL_S (a failure too, so a hub that
    fails isn't asked again on every question). Nothing is left on disk."""
    repo = naming.ops_dataset(JOB, naming.private_owner())
    key = (repo, hashlib.sha256(token.encode()).hexdigest())
    with _lock:
        held = _cache.get(key)
        if held is None or time.monotonic() - held[0] >= TTL_S:
            got: dict[str, Settings] | SettingsUnavailable
            try:
                got = _read_dataset(repo, token, downloader)
            except private.PrivateRefused as e:
                got = SettingsUnavailable(str(e))
            except deadline.DeadlineExceeded:
                raise
            except Exception as e:  # huggingface_hub's and httpx's errors; only the type is repeated
                got = SettingsUnavailable(
                    f"the private settings dataset couldn't be read ({naming._why(e)}): the token may have no "
                    "read access to it, or Hugging Face couldn't be reached"
                )
            held = _cache[key] = (time.monotonic(), got)
    if isinstance(held[1], SettingsUnavailable):
        raise SettingsUnavailable(str(held[1]))
    return held[1]


def _read_dataset(repo: str, token: str, downloader: private.Downloader) -> dict[str, Settings]:
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp) / "settings"
        revision = private.swap_in(cache, Path(tmp), repo, token, downloader)
        return {
            n: Settings(n, (cache / REMOTE_DIR / n).read_bytes(), repo, revision)
            for n in FILES
            if (cache / REMOTE_DIR / n).is_file()
        }


def write_folder(files: Sequence[Settings], to: Path) -> None:
    """The files and their record, readable by their owner only."""
    private._private_dir(to)
    for s in files:
        (to / s.name).write_bytes(s.data)
        (to / s.name).chmod(0o600)
    noted = {s.name: {k: v for k, v in s.record().items() if k != "file"} for s in files}
    (to / RECORD).write_text(json.dumps(noted, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None, *, downloader: Any = None) -> int:
    p = argparse.ArgumentParser(prog="python -m health_data_registry.private_settings", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    f = sub.add_parser("fetch", help="copy settings files from the private dataset (HF_TOKEN) to a folder")
    f.add_argument("--to", type=Path, required=True)
    f.add_argument("names", nargs="+", choices=FILES)
    a = p.parse_args(argv)
    token = os.environ.get(JOB_ENV, "").strip()
    try:
        if not token:
            raise SettingsUnavailable("no HF_TOKEN is set, so the private settings can't be read")
        got = _from_dataset(token, downloader or _download)
        missing = [n for n in a.names if n not in got]
        if missing:
            raise SettingsUnavailable(f"the private settings dataset holds no {', '.join(missing)}")
    except (SettingsUnavailable, naming.BadName) as e:
        print(f"::error::{e}", file=sys.stderr)
        return 1
    write_folder([got[n] for n in a.names], a.to)
    for n in a.names:
        print(f"{n}: sha256 {got[n].sha256}, dataset commit {got[n].revision}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
