"""control_plane/limits.yaml is read strictly: a key that is missing, mistyped or would turn a limit off stops the
server in plain words (hard rule 16)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from health_data_registry import limits
from health_data_registry.hosted import HostedConfig, RateLimiter

REPO = Path(__file__).resolve().parents[1]


def write(root: Path, rate: object) -> Path:
    path = root / limits.CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"version": 1, "rate_limits": rate}))
    limits._document.cache_clear()
    return root


GOOD = {"per_session": 30, "sessionless": 20, "overall": 300, "max_keys": 5000, "min_keys": 1000}


def test_the_repos_config_reads_and_keeps_each_caller_below_the_overall_rate() -> None:
    got = limits.rate_limits(REPO)
    assert got.per_session < got.overall and got.sessionless < got.overall
    assert got.min_keys <= got.max_keys


def test_a_good_file_is_read(tmp_path: Path) -> None:
    assert limits.rate_limits(write(tmp_path, GOOD)) == limits.RateLimits(30, 20, 300, 5000, 1000)


@pytest.mark.parametrize(
    ("rate", "said"),
    [
        ({k: v for k, v in GOOD.items() if k != "overall"}, "must have exactly"),
        ({**GOOD, "overal": 300}, "must have exactly"),
        ({**GOOD, "overall": 0}, "rate_limits.overall must be a positive number"),
        ({**GOOD, "overall": -5}, "must be a positive number"),
        ({**GOOD, "overall": ".inf"}, "must be a positive number"),
        ({**GOOD, "overall": "300"}, "must be a positive number"),
        ({**GOOD, "overall": True}, "must be a positive number"),
        ({**GOOD, "max_keys": 10.5}, "rate_limits.max_keys must be a whole number"),
        ({**GOOD, "max_keys": 10}, "max_keys (10) is below min_keys (1,000)"),
        ("thirty", "must have exactly"),
        ({**GOOD, 7: 1}, "must have exactly"),  # a key that isn't text is named, not a crash
        ({**GOOD, "max_keys": 10000.0}, "rate_limits.max_keys must be a whole number"),
        ({**GOOD, "per_session": 300}, "rate_limits.per_session (300) must be below overall (300)"),
        ({**GOOD, "sessionless": 400}, "rate_limits.sessionless (400) must be below overall (300)"),
        ({**GOOD, "sessionless": 40}, "rate_limits.sessionless (40) must not be above per_session (30)"),
    ],
)
def test_a_bad_value_is_refused_in_plain_words(rate: object, said: str, tmp_path: Path) -> None:
    with pytest.raises(limits.LimitsError, match=said.replace("(", r"\(").replace(")", r"\)")):
        limits.rate_limits(write(tmp_path, rate))


def test_a_file_that_is_not_yaml_is_refused_in_plain_words(tmp_path: Path) -> None:
    """sharp-edges, code-review: a hand edit that breaks the YAML is a LimitsError (a plain refusal), never a
    parser traceback."""
    path = tmp_path / limits.CONFIG_PATH
    path.parent.mkdir(parents=True)
    path.write_text("version: 1\nrate_limits: {per_session: 30\n")
    limits._document.cache_clear()
    with pytest.raises(limits.LimitsError, match="can't be read"):
        limits.rate_limits(tmp_path)
    limits._document.cache_clear()


def test_a_missing_or_other_file_is_refused(tmp_path: Path) -> None:
    limits._document.cache_clear()
    with pytest.raises(limits.LimitsError, match="can't be read"):
        limits.rate_limits(tmp_path)
    (tmp_path / limits.CONFIG_PATH).parent.mkdir(parents=True)
    (tmp_path / limits.CONFIG_PATH).write_text("version: 2\n")
    limits._document.cache_clear()
    with pytest.raises(limits.LimitsError, match="not a version 1 limits file"):
        limits.rate_limits(tmp_path)


def test_the_server_takes_its_defaults_from_the_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("HDR_RATE_PER_SESSION", "HDR_RATE_SESSIONLESS", "HDR_RATE_GLOBAL", "HDR_RATE_KEYS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HDR_REGISTRY", str(write(tmp_path, GOOD)))
    cfg = HostedConfig(cache=tmp_path / "cache")
    assert (cfg.rate_per_session, cfg.rate_sessionless, cfg.rate_global, cfg.rate_keys) == (30, 20, 300, 5000)
    assert RateLimiter(5, 10).max_keys == 5000
    monkeypatch.setenv("HDR_RATE_KEYS", "999")  # below the config's min_keys
    with pytest.raises(ValueError, match="^HDR_RATE_KEYS must be a whole number of at least 1,000"):
        HostedConfig(cache=tmp_path / "cache")
    limits._document.cache_clear()


def write_live(root: Path, live: object) -> Path:
    path = root / limits.CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"version": 1, "rate_limits": GOOD, "live_reads": live}))
    limits._document.cache_clear()
    return root


def test_the_live_read_bounds_are_read(tmp_path: Path) -> None:
    assert limits.live_reads(write_live(tmp_path, {"read_s": 45.5, "workers": 3})) == limits.LiveReads(
        45.5, 3
    )
    got = limits.live_reads(REPO)
    assert got.read_s > 0 and got.workers >= 1


@pytest.mark.parametrize(
    ("live", "said"),
    [
        ({"read_s": 90}, "must have exactly"),
        ({"read_s": 0, "workers": 4}, "live_reads.read_s must be a positive number"),
        ({"read_s": 90, "workers": 2.5}, "live_reads.workers must be a whole number"),
        ({"read_s": 90, "workers": 0}, "live_reads.workers must be a whole number"),
    ],
)
def test_a_bad_live_read_bound_is_refused(live: object, said: str, tmp_path: Path) -> None:
    with pytest.raises(limits.LimitsError, match=said):
        limits.live_reads(write_live(tmp_path, live))
    limits._document.cache_clear()
