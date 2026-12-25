"""robots.txt and crawl delays (outside review (d)): every publisher host's rules are read once and honoured."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import crawl
from health_data_registry import fetch as fetch_mod
from health_data_registry.registry import load_registry
from tests.robots_helpers import Clock, answer, fake

HOSTS = frozenset({"data.cdc.gov", "www2.census.gov"})


def test_disallowed_paths_are_refused_and_robots_is_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = fake(monkeypatch, {"data.cdc.gov": "User-agent: *\nDisallow: /private/\n"})
    clock = Clock()
    rb = crawl.Robots(HOSTS, sleep=clock.sleep, clock=clock)
    rb.wait_turn("https://data.cdc.gov/resource/x.json")
    rb.wait_turn("https://data.cdc.gov/resource/y.json")
    with pytest.raises(fetch_mod.FetchRefused) as e:
        rb.wait_turn("https://data.cdc.gov/private/z.json")
    assert e.value.code == "robots_disallowed" and "robots.txt" in str(e.value)
    assert seen == ["https://data.cdc.gov/robots.txt"]


def test_crawl_delay_is_honoured_within_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    fake(monkeypatch, {"data.cdc.gov": "User-agent: *\nCrawl-delay: 20\n"})
    clock = Clock()
    rb = crawl.Robots(HOSTS, sleep=clock.sleep, clock=clock, budget_s=45)
    for _ in range(2):
        rb.wait_turn("https://data.cdc.gov/a")
    # 20 s after robots.txt and between pages; a host the 10 s floor doesn't target is charged all of it
    assert clock.slept == [20.0, 20.0] and rb.waited == 40.0
    with pytest.raises(fetch_mod.FetchRefused) as e:
        rb.wait_turn("https://data.cdc.gov/a")
    assert e.value.code == "crawl_delay_budget"


def test_missing_forbidden_and_unreadable_robots(monkeypatch: pytest.MonkeyPatch) -> None:
    fake(monkeypatch, {"data.cdc.gov": 404, "www2.census.gov": 403})
    rb = crawl.Robots(HOSTS, sleep=lambda s: None)
    rb.wait_turn("https://data.cdc.gov/anything")  # no robots.txt: everything allowed
    with pytest.raises(fetch_mod.FetchRefused):
        rb.wait_turn("https://www2.census.gov/x.csv")  # robots.txt withheld: nothing allowed
    seen = fake(monkeypatch, {"data.cdc.gov": fetch_mod.FetchRefused("timeout", "slow")})
    rb2 = crawl.Robots(HOSTS, sleep=lambda s: None)
    rb2.wait_turn("https://data.cdc.gov/a")
    rb2.wait_turn("https://data.cdc.gov/b")
    assert seen.count("https://data.cdc.gov/robots.txt") == 2  # not cached: asked again


def test_the_default_fetcher_checks_robots(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    from health_data_registry.registry import load_registry
    from health_data_registry.store import FetchLog, read_fetch_log
    from tests.publish_helpers import write_hub_registry

    reg = load_registry(write_hub_registry(tmp_path / "reg"))
    fake(monkeypatch, {"data.cdc.gov": "User-agent: *\nDisallow: /\n"})
    get = crawl.fetcher(reg, FetchLog(tmp_path, "toy_cases"), sleep=lambda s: None)
    with pytest.raises(fetch_mod.FetchRefused):
        get("https://data.cdc.gov/resource/x.json")
    (row,) = read_fetch_log(tmp_path, "toy_cases")
    assert row["status"] == "error" and "robots.txt" in row["error"]
    assert row["code"] == "robots_disallowed"  # the access audit's policy exclusion (#908)


def test_robots_statuses_raised_by_the_real_fetcher(monkeypatch: pytest.MonkeyPatch) -> None:
    # The real fetcher raises for every status but 200; the status on the refusal decides the rules.
    fake(
        monkeypatch,
        {
            "data.cdc.gov": fetch_mod.FetchRefused("http_error", "gone", status=404),
            "www2.census.gov": fetch_mod.FetchRefused("http_error", "no", status=401),
        },
    )
    rb = crawl.Robots(HOSTS)
    rb.wait_turn("https://data.cdc.gov/anything")  # 404: no rules
    with pytest.raises(fetch_mod.FetchRefused) as e:
        rb.wait_turn("https://www2.census.gov/x.csv")  # 401: the host is blocked for the run
    assert e.value.code == "blocked" and e.value.status == 401
    for busy in (503, 502):
        seen = fake(monkeypatch, {"data.cdc.gov": fetch_mod.FetchRefused("http_error", "busy", status=busy)})
        rb2 = crawl.Robots(HOSTS)
        rb2.wait_turn("https://data.cdc.gov/a")
        rb2.wait_turn("https://data.cdc.gov/b")
        assert seen.count("https://data.cdc.gov/robots.txt") == 2  # not cached: asked again


def test_crawl_delay_never_sleeps_past_a_hosted_call_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inside a hosted call's deadline a crawl delay longer than what is left stops the call, without sleeping."""
    from health_data_registry.deadline import DeadlineExceeded, call_deadline

    asked: list[float] = []
    fake(monkeypatch, {"data.cdc.gov": "User-agent: *\nCrawl-delay: 5\n"})
    real = fetch_mod.fetch

    def timed(url: str, **kw: Any) -> fetch_mod.FetchResult:
        asked.append(kw["timeout"])
        return real(url, **kw)

    monkeypatch.setattr(fetch_mod, "fetch", timed)
    clock = Clock()
    rb = crawl.Robots(HOSTS, sleep=clock.sleep, clock=clock)
    with call_deadline(4.0), pytest.raises(DeadlineExceeded):
        # robots.txt is a request too, so the page waits its 5 s after it: more than the 4 s left
        rb.wait_turn("https://data.cdc.gov/resource/x.json")
    assert asked and asked[0] <= 4.0  # the robots.txt read is capped by the deadline too
    assert clock.slept == []
    with call_deadline(5.0), pytest.raises(DeadlineExceeded):  # exactly the delay left: still nothing sleeps
        rb.wait_turn("https://data.cdc.gov/resource/y.json")
    with call_deadline(60.0):
        rb.wait_turn("https://data.cdc.gov/resource/y.json")
    assert clock.slept == [5.0]


def test_a_shared_pace_never_spends_the_budget_on_our_own_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    # HDR_PACE_SCALE: parallel jobs each wait longer; a crawl one job could finish still finishes.
    fake(monkeypatch, {"data.cdc.gov": ""})
    monkeypatch.setenv("HDR_PACE_SCALE", "4")
    clock = Clock()
    rb = crawl.Robots(HOSTS, paced_hosts=HOSTS, sleep=clock.sleep, clock=clock, budget_s=240)
    for _ in range(20):
        rb.wait_turn("https://data.cdc.gov/a")
    assert set(clock.slept) == {40.0} and rb.waited == 0.0


@pytest.mark.parametrize("spooled", [False, True])
def test_a_challenge_page_sent_as_a_normal_answer_blocks_the_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spooled: bool
) -> None:
    """A plain read knew a block by its status only, so a fill asked a site that refused it once per place."""
    asked: list[str] = []
    page = b"\n<html><head><title>Access Denied</title></head></html>"
    path = tmp_path / "page"
    path.write_bytes(page)

    def challenge(url: str, **_kw: Any) -> fetch_mod.FetchResult:
        asked.append(url)
        got = answer(url, body=page)
        return replace(got, content=b"", path=path) if spooled else got

    monkeypatch.setattr(fetch_mod, "fetch", challenge)
    get = crawl.fetcher(load_registry(), None, robots=False, sleep=lambda _s: None)
    for code in (1, 2):
        with pytest.raises(fetch_mod.FetchRefused) as e:
            get(f"https://vitalstats.michigan.gov/osr/std/STDMasterTrends.asp?AreaCode={code}")
        assert e.value.code == "blocked"
    assert len(asked) == 1  # the second place is never asked for


def test_data_that_mentions_a_challenge_is_still_data(monkeypatch: pytest.MonkeyPatch) -> None:
    body = b'[{"note": "<title>Access Denied</title>"}]'
    monkeypatch.setattr(fetch_mod, "fetch", lambda url, **_kw: answer(url, body=body))
    get = crawl.fetcher(load_registry(), None, robots=False, sleep=lambda _s: None)
    assert get("https://data.cdc.gov/resource/x9gk-5huc.json").content == body
