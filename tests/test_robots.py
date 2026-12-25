"""robots.txt and crawl delays (outside review (d)): every publisher host's rules are read once and honoured."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import crawl
from health_data_registry import fetch as fetch_mod
from health_data_registry.access import ROBOTS_MAX_AGE_S
from health_data_registry.deadline import DeadlineExceeded, call_deadline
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


GOV, OTHER = "data.cdc.gov", "api.example.org"
BOTH = frozenset({GOV, OTHER})


def policy(clock: Clock, **over: Any) -> crawl.Robots:
    return crawl.Robots(BOTH, sleep=clock.sleep, clock=clock, jitter=lambda base: 0.0, **over)


def answers(monkeypatch: pytest.MonkeyPatch, *queue: Any) -> list[tuple[str, dict[str, Any]]]:
    """robots.txt answers each of `queue` in turn (the last one for good); returns what was asked, and how."""
    asked: list[tuple[str, dict[str, Any]]] = []

    def f(url: str, **kw: Any) -> fetch_mod.FetchResult:
        asked.append((url, kw))
        got = queue[min(len(asked), len(queue)) - 1]
        if isinstance(got, Exception):
            raise got
        status, text = got
        return answer(url, status, text.encode())

    monkeypatch.setattr(fetch_mod, "fetch", f)
    return asked


def refused(status: int, retry_after: float | None = None) -> fetch_mod.FetchRefused:
    return fetch_mod.FetchRefused("http_error", "no", status=status, retry_after=retry_after)


@pytest.mark.parametrize(
    ("robots_txt", "over", "wait"),
    [
        ("", {}, 0.0),
        ("", {"paced_hosts": frozenset({OTHER})}, 10.0),
        ("", {"source_intervals": {OTHER: 7.0}}, 7.0),
        ("Crawl-delay: 30\n", {"source_intervals": {OTHER: 7.0}}, 30.0),  # a source's own only adds
        ("Request-rate: 1/15\n", {}, 15.0),
        ("", {"api_intervals": {OTHER: 4.0}}, 4.0),
        ("", {"api_intervals": {OTHER: 0.5}}, 0.5),  # less than a second is still waited
    ],
)
def test_the_longest_wait_asked_of_a_host_is_the_one_kept(
    monkeypatch: pytest.MonkeyPatch, robots_txt: str, over: dict[str, Any], wait: float
) -> None:
    answers(monkeypatch, (200, f"User-agent: {crawl.ROBOTS_AGENT}\n{robots_txt}"))
    clock = Clock()
    rb = policy(clock, **over)
    rb.wait_turn(f"https://{OTHER}/a")
    rb.wait_turn(f"https://{OTHER}/b")
    assert rb.pace_for(OTHER) == wait
    assert clock.slept == ([wait, wait] if wait else [])


def test_robots_txt_is_asked_of_the_host_itself_and_read_again_after_a_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = answers(monkeypatch, (200, ""), (200, "User-agent: *\nDisallow: /\n"))
    clock = Clock()
    rb = policy(clock)
    rb.wait_turn(f"https://{OTHER.upper()}/a")
    ((url, kw),) = asked
    assert url == f"https://{OTHER}/robots.txt"
    assert (kw["allowed_hosts"], kw["timeout"]) == (BOTH, crawl.ROBOTS_TIMEOUT_S)
    clock.now = ROBOTS_MAX_AGE_S - 1
    rb.wait_turn(f"https://{OTHER}/a")
    clock.now = ROBOTS_MAX_AGE_S
    with pytest.raises(fetch_mod.FetchRefused):
        rb.wait_turn(f"https://{OTHER}/a")  # the publisher's new rules are obeyed
    assert len(asked) == 2


@pytest.mark.parametrize(("status", "kept"), [(400, True), (499, True), (500, False)])
def test_only_an_answer_that_settles_the_rules_is_kept(
    monkeypatch: pytest.MonkeyPatch, status: int, kept: bool
) -> None:
    asked = answers(monkeypatch, refused(status))
    rb = policy(Clock())
    assert rb.allowed(f"https://{OTHER}/a") and rb.allowed(f"https://{OTHER}/b")
    assert len(asked) == (1 if kept else 2)


def test_the_browser_may_ask_nothing_of_a_host_that_refused_or_blocked_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers(monkeypatch, refused(403))
    rb = policy(Clock(), government_hosts=frozenset({GOV.upper()}))
    assert not rb.allowed(f"https://{OTHER}/a")
    assert rb.allowed(f"https://{GOV}/a")
    rb.block(GOV, 403)
    assert not rb.allowed(f"https://{GOV.upper()}/a")


@pytest.mark.parametrize("robots_txt", [(200, "User-agent: *\nDisallow: /\n"), refused(403)])
def test_a_request_that_takes_no_override_is_not_sent_past_robots_txt_on_a_government_host(
    monkeypatch: pytest.MonkeyPatch, robots_txt: Any
) -> None:
    answers(monkeypatch, robots_txt)
    clock = Clock()
    rb = policy(clock, government_hosts=frozenset({GOV}))
    with pytest.raises(fetch_mod.FetchRefused) as e:
        rb.wait_turn(f"https://{GOV}/a", override=False)
    assert e.value.code == "robots_disallowed" and rb.overridden == []


def test_a_government_override_is_reported_and_ends_when_robots_txt_is_readable_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers(monkeypatch, refused(403), (200, "User-agent: *\nDisallow: /x\n"), refused(403), refused(404))
    clock = Clock()
    rb = policy(clock, government_hosts=frozenset({GOV}))
    assert rb.wait_turn(f"https://{GOV}/a") is False
    for read, (url, overrode) in enumerate([("x", True), ("y", False)], start=1):
        clock.now = read * ROBOTS_MAX_AGE_S + 100
        if read == 1:
            assert rb.wait_turn(f"https://{GOV}/{url}") is overrode
            assert rb.wait_turn(f"https://{GOV}/a", override=False) is False  # no longer refused
        else:
            rb.wait_turn(f"https://{GOV}/{url}")
    clock.now = 3 * ROBOTS_MAX_AGE_S + 200  # now a 404: no rules, nothing refused
    assert rb.wait_turn(f"https://{GOV}/a", override=False) is False
    assert rb.overridden == [f"https://{GOV}/x"]


@pytest.mark.parametrize("status", [403, 429])
def test_the_stop_rule_asks_once_and_blocks_even_a_government_host(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    asked = answers(monkeypatch, refused(status))
    rb = policy(Clock(), government_hosts=frozenset({GOV}), stop_on_refused_robots=True)
    with pytest.raises(fetch_mod.FetchRefused):
        rb.wait_turn(f"https://{GOV}/a")
    assert len(asked) == 1 and rb.blocked == {GOV}


@pytest.mark.parametrize(
    ("retry_after", "slept", "asks"),
    [(crawl.MAX_RETRY_AFTER_S, [crawl.MAX_RETRY_AFTER_S], 2), (crawl.MAX_RETRY_AFTER_S + 1, [], 1)],
)
def test_a_busy_robots_txt_is_waited_for_no_longer_than_the_longest_wait(
    monkeypatch: pytest.MonkeyPatch, retry_after: float, slept: list[float], asks: int
) -> None:
    asked = answers(monkeypatch, refused(429, retry_after), (200, ""))
    clock = Clock()
    rb = policy(clock)
    assert rb.allowed(f"https://{OTHER}/a") is (asks == 2)
    assert (clock.slept, len(asked)) == (slept, asks)


def test_a_hosted_call_never_waits_past_its_deadline_for_a_busy_robots_txt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers(monkeypatch, refused(429, 60.0))
    clock = Clock()
    with call_deadline(30.0), pytest.raises(DeadlineExceeded):
        policy(clock).wait_turn(f"https://{OTHER}/a")
    assert clock.slept == []


@pytest.mark.parametrize(("budget", "stops"), [(40.0, False), (39.0, True)])
def test_the_crawl_delay_budget_may_be_spent_whole_and_no_more(
    monkeypatch: pytest.MonkeyPatch, budget: float, stops: bool
) -> None:
    answers(monkeypatch, (200, "User-agent: *\nCrawl-delay: 20\n"))
    clock = Clock()
    rb = policy(clock, budget_s=budget)
    rb.wait_turn(f"https://{OTHER}/a")
    if stops:
        with pytest.raises(fetch_mod.FetchRefused):
            rb.wait_turn(f"https://{OTHER}/b")
    else:
        rb.wait_turn(f"https://{OTHER}/b")
    assert rb.waited == (20.0 if stops else 40.0)


@pytest.mark.parametrize(
    ("retry_after", "paced", "slept"),
    [(0.5, frozenset(), 0.5), (1.0, frozenset({OTHER}), 10.0), (None, frozenset(), None)],
)
def test_a_busy_robots_txt_is_asked_again_no_sooner_than_it_or_the_hosts_pace_says(
    monkeypatch: pytest.MonkeyPatch, retry_after: float | None, paced: frozenset[str], slept: float | None
) -> None:
    asked = answers(monkeypatch, refused(429, retry_after), (200, ""))
    clock = Clock()
    rb = crawl.Robots(BOTH, sleep=clock.sleep, clock=clock, paced_hosts=paced)  # the default jitter
    assert rb.allowed(f"https://{OTHER}/a") and len(asked) == 2
    (waited,) = clock.slept
    assert waited == slept if slept else 2.0 <= waited <= 3.0


def test_nothing_is_waited_after_the_last_try_of_a_busy_robots_txt(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = answers(monkeypatch, refused(429))
    clock = Clock()
    assert not policy(clock).allowed(f"https://{OTHER}/a")
    assert (len(asked), clock.slept) == (crawl.RATE_LIMIT_TRIES, [2.0, 4.0, 8.0, 16.0])


@pytest.mark.parametrize("first", [refused(429, 60.0), (200, "User-agent: *\nCrawl-delay: 60\n")])
def test_a_wait_as_long_as_what_is_left_of_a_call_is_not_started(
    monkeypatch: pytest.MonkeyPatch, first: Any
) -> None:
    answers(monkeypatch, first)
    monkeypatch.setattr("health_data_registry.deadline.remaining", lambda: 60.0)
    monkeypatch.setattr("health_data_registry.deadline.cap", lambda seconds: seconds)
    clock = Clock()
    with pytest.raises(DeadlineExceeded):
        policy(clock).wait_turn(f"https://{OTHER}/a")
    assert clock.slept == []


def test_a_rule_beside_bytes_that_are_not_text_is_still_obeyed(monkeypatch: pytest.MonkeyPatch) -> None:
    body = b"# \xff\nUser-agent: *\nDisallow: /\n"
    monkeypatch.setattr(fetch_mod, "fetch", lambda url, **_kw: answer(url, 200, body))
    assert not policy(Clock()).allowed(f"https://{OTHER}/a")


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
