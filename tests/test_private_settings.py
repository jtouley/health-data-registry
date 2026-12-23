"""private_settings.py and the limits fixed in code: invented settings, hosts and topics; nothing is fetched."""

from __future__ import annotations

import hashlib
import json
import traceback
from pathlib import Path
from typing import Any

import huggingface_hub
import pytest

from health_data_registry import private, private_settings, sitemaps

SEEDS = """version: 1
sitemaps:
  - {name: example_health, url: "https://www.example.gov/sitemap.xml", scan: example}
"""


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(private_settings.DIR_ENV, raising=False)
    monkeypatch.delenv(private_settings.TOKEN_ENV, raising=False)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.setenv("HDR_PRIVATE_HF_OWNER", "someone")
    private_settings.forget()


def _downloader(calls: list[str], text: str = "a: 1\n") -> Any:
    def download(repo: str, token: str, folder: Path) -> str:
        calls.append(repo)
        out = folder / private_settings.REMOTE_DIR
        out.mkdir(parents=True)
        (out / "discovery.yaml").write_text(text, encoding="utf-8")
        return "c" * 40

    return download


def test_a_folder_is_read_without_a_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "discovery.yaml").write_text("a: 1\n", encoding="utf-8")
    monkeypatch.setenv(private_settings.DIR_ENV, str(tmp_path))
    got = private_settings.read(private_settings.DISCOVERY)
    assert got.text == "a: 1\n"
    assert got.record() == {"file": "discovery.yaml", "sha256": hashlib.sha256(b"a: 1\n").hexdigest(),
                            "dataset": None, "commit": None}  # fmt: skip


def test_no_folder_and_no_token_says_why_and_gives_no_value() -> None:
    with pytest.raises(private_settings.SettingsUnavailable, match=private_settings.DIR_ENV):
        private_settings.read(private_settings.DISCOVERY)


def test_the_dataset_is_read_once_and_its_commit_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setenv(private_settings.TOKEN_ENV, "not-a-real-token")
    first = private_settings.read(private_settings.DISCOVERY, downloader=_downloader(calls))
    assert private_settings.read(private_settings.DISCOVERY, downloader=_downloader(calls)) is first
    assert calls == ["someone/health-data-registry-ops-source-index"]
    assert first.record()["commit"] == "c" * 40


def test_a_dataset_that_is_not_private_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    def public(*_a: Any, **_k: Any) -> str:
        raise private.PrivateRefused("not_private", "the dataset is not private")

    monkeypatch.setenv(private_settings.TOKEN_ENV, "not-a-real-token")
    with pytest.raises(private_settings.SettingsUnavailable, match="not private"):
        private_settings.read(private_settings.DISCOVERY, downloader=public)


def test_a_fetched_folder_keeps_the_dataset_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(private_settings.TOKEN_ENV, "not-a-real-token")
    got = private_settings.read(private_settings.DISCOVERY, downloader=_downloader([]))
    private_settings.write_folder([got], tmp_path / "to")
    again = private_settings.read(private_settings.DISCOVERY, folder=tmp_path / "to")
    assert again.record() == got.record()
    assert json.loads((tmp_path / "to" / private_settings.RECORD).read_text("utf-8"))
    (tmp_path / "to" / "discovery.yaml").write_text("a: 2\n", encoding="utf-8")
    assert (
        private_settings.read(private_settings.DISCOVERY, folder=tmp_path / "to").record()["commit"] is None
    )


def _seeds(folder: Path, text: str) -> Path:
    (folder / private_settings.DASHBOARD_SCAN).write_text(text, encoding="utf-8")
    return folder


def test_the_sitemap_list_comes_from_the_settings(tmp_path: Path) -> None:
    seeds, record = sitemaps.load_seeds(_seeds(tmp_path, SEEDS))
    assert [s.name for s in seeds] == ["example_health"] and record["file"] == "dashboard_scan.yaml"
    assert sitemaps.allowed_hosts(seeds) == frozenset({"www.example.gov"})


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("https://www.example.gov", "http://www.example.gov"),
        ("https://www.example.gov", "https://user:pw@www.example.gov"),
        ("name: example_health", "name: 'Bad Name'"),
        ("scan: example", "surprise: 1"),
        ("sitemaps:", "maps:"),
    ],
)
def test_a_sitemap_list_it_cant_use_is_refused(tmp_path: Path, old: str, new: str) -> None:
    assert old in SEEDS
    with pytest.raises((private_settings.SettingsUnavailable, sitemaps.SitemapError)):
        sitemaps.load_seeds(_seeds(tmp_path, SEEDS.replace(old, new)))


def test_a_host_that_is_not_a_government_one_is_never_allowed(tmp_path: Path) -> None:
    seeds, _ = sitemaps.load_seeds(_seeds(tmp_path, SEEDS.replace("www.example.gov", "www.example.com")))
    assert sitemaps.allowed_hosts(seeds) == frozenset()


@pytest.mark.parametrize("count", [0, sitemaps.MAX_SEEDS + 1])
def test_the_number_of_sitemaps_is_capped_in_code(tmp_path: Path, count: int) -> None:
    rows = "".join(f'  - {{name: s{n}, url: "https://www.example.gov/{n}.xml"}}\n' for n in range(count))
    with pytest.raises(sitemaps.SitemapError, match=f"1 to {sitemaps.MAX_SEEDS} sitemaps"):
        sitemaps.load_seeds(_seeds(tmp_path, "version: 1\nsitemaps:\n" + rows))


@pytest.mark.parametrize(
    "text",
    [
        "sitemaps: [sentinel-value",
        "sitemaps:\n  - {name: sentinel-value, url: 'https://[sentinel-value'}\n",
        "sitemaps:\n  - {name: [sentinel-value], url: 'https://www.example.gov/x'}\n",
        "sitemaps:\n  - {name: sentinel-value, url: 'https://www.example.gov:sentinel-value/x'}\n",
        "? [sentinel-value]\n: 1\n",
    ],
)
def test_a_bad_sitemap_list_never_prints_its_values(tmp_path: Path, text: str) -> None:
    with pytest.raises(sitemaps.SitemapError) as refused:
        sitemaps.load_seeds(_seeds(tmp_path, text))
    assert "sentinel" not in "".join(traceback.format_exception(refused.value))


def test_a_failed_refresh_keeps_the_last_copy_and_backs_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    now, calls = [1000.0], []
    monkeypatch.setattr(private_settings.time, "monotonic", lambda: now[0])
    monkeypatch.setenv(private_settings.TOKEN_ENV, "not-a-real-token")

    def read(downloader: Any) -> private_settings.Settings:
        return private_settings.read(private_settings.DISCOVERY, downloader=downloader)

    def down(*_a: Any) -> str:
        calls.append("down")
        raise OSError("not-a-real-token sentinel-value")

    with pytest.raises(private_settings.SettingsUnavailable, match="couldn't be read"):
        read(down)
    with pytest.raises(private_settings.SettingsUnavailable):
        read(down)
    assert calls == ["down"]  # not asked again on every question
    now[0] += private_settings.RETRY_S
    first = read(_downloader([]))
    now[0] += private_settings.TTL_S
    assert read(down).data == first.data and calls == ["down", "down"]
    assert "the last good copy is used" in caplog.text and "none is held" in caplog.text
    assert "not-a-real-token" not in caplog.text and "sentinel" not in caplog.text
    now[0] += private_settings.RETRY_S
    assert read(_downloader([], "a: 2\n")).text == "a: 2\n"


def test_a_dataset_with_no_settings_file_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(private_settings.TOKEN_ENV, "not-a-real-token")
    with pytest.raises(private_settings.SettingsUnavailable, match="holds no settings file"):
        private_settings.read(private_settings.DISCOVERY, downloader=lambda *_a: "c" * 40)


def test_the_stored_login_is_used_only_when_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(huggingface_hub, "get_token", lambda: "not-a-real-token")
    with pytest.raises(private_settings.SettingsUnavailable, match="kept privately"):
        private_settings.read(private_settings.DISCOVERY, downloader=_downloader([]))
    got = private_settings.read(private_settings.DISCOVERY, downloader=_downloader([]), stored_login=True)
    assert got.text == "a: 1\n"
