"""private_settings.py and the limits fixed in code: invented settings, hosts and topics; nothing is fetched."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import geo, private, private_settings, research_tags, sitemaps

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
    assert private_settings.configured()
    got = private_settings.read(private_settings.DISCOVERY)
    assert got.text == "a: 1\n"
    assert got.record() == {"file": "discovery.yaml", "sha256": hashlib.sha256(b"a: 1\n").hexdigest(),
                            "dataset": None, "commit": None}  # fmt: skip


def test_no_folder_and_no_token_says_why_and_gives_no_value() -> None:
    assert not private_settings.configured()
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


def test_without_the_settings_prior_work_is_refused_in_plain_words() -> None:
    with pytest.raises(research_tags.ResearchTagsError, match="kept privately") as e:
        research_tags.load()
    assert "yaml" not in str(e.value) and "HDR_" not in str(e.value)


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("itch in kenya", ["Kenya"]),
        ("itch from Brazil and south africa", ["Brazil", "South Africa"]),
        ("itch in ground turkey", []),
        ("guinea worm in adults", []),
    ],
)
def test_a_country_is_read_from_a_question_without_any_settings(text: str, want: list[str]) -> None:
    assert sorted(label for _, label in geo.countries_after(text, ("in", "from"))) == want
