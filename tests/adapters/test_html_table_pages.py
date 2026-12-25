"""html_table's templated pages and section rows (#549), over tiny hand-written pages: every page the catalog names,
scoped reads, the live page budget, and the refusals for undeclared parameters, values off the list and other hosts."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from health_data_registry import deadline
from health_data_registry.adapters import LayoutError, pages, publisher_fields
from health_data_registry.adapters.errors import LiveReadTooLarge, PageScopeRefused

# Imported by name, so mutation testing maps these tests to the module.
from health_data_registry.adapters.html_table import read_table, template_pages
from health_data_registry.source_config import HtmlTableConfig
from tests.adapters.helpers import HOST, WHEN, Site, config_of, entry, published

TEMPLATE = "https://{host}/toy/data/trends.asp?Type={area_type}&Code={area_code}&Stat={stat}"
AREAS: dict[str, Any] = {
    "fields": ["area_type", "area_code"],
    "values": [["S", "0"], ["C", "82"], ["C", "50"]],
}
STATS: dict[str, Any] = {"fields": ["stat"], "values": [["N"], ["R"]]}
SECTIONS: dict[str, Any] = {
    "field": "section",
    "pattern": "(Number|Rate) of [A-Za-z ]+ Cases( \\(by age\\))?",
}


def block(**over: Any) -> dict[str, Any]:
    b: dict[str, Any] = {
        "shape": "table",
        "table_selector": "table#TC",
        "pages": {
            "url_template": TEMPLATE,
            "parameters": [AREAS, STATS],
            "max_pages": 6,
            "live_max_pages": 4,
        },
        "section_rows": SECTIONS,
    }
    b.update(over)
    return b


def url(t: str, c: str, s: str) -> str:
    return f"https://{HOST}/toy/data/trends.asp?Type={t}&Code={c}&Stat={s}"


def trends(stat: str, n: int) -> bytes:
    word = "Number" if stat == "N" else "Rate"
    body = "".join(
        f'<tr class="subtotal"><td>&nbsp;</td><td colspan="2"> {word} of {name} Cases (<a href="x">by age</a>)</td></tr>'
        f"<tr><td>Total</td><td>{n}</td><td>{n + 1}</td></tr><tr><td>Male</td><td>*</td><td>-</td></tr>"
        for name in ("Chlamydia", "Gonorrhea")
    )
    return (
        '<html><body><table id="TC"><thead><tr><th>Gender</th><th> 2023 </th><th> 2024 </th></tr></thead>'
        f"<tbody>{body}</tbody></table></body></html>"
    ).encode()


class PacedSite(Site):
    """A publisher whose host the access policy paces at 10 seconds a page, as it does a government host."""

    def pace_for(self, _host: str) -> float:
        return 10.0


def site() -> Site:
    return Site(
        {url(t, c, s): trends(s, int(c) + (1 if s == "R" else 0)) for t, c in AREAS["values"] for s in "NR"}
    )


def test_every_page_the_template_names_is_read_in_the_catalogs_order() -> None:
    s = site()
    got = list(pages(entry("html_table", block()), s))
    assert s.calls == [url(t, c, st) for t, c in AREAS["values"] for st in "NR"]
    first = published(got[0])
    assert first[0] == {
        "Gender": "Total", "2023": "0", "2024": "1", "section": "Number of Chlamydia Cases (by age)",
        "area_type": "S", "area_code": "0", "stat": "N",
    }  # fmt: skip
    assert [r["section"] for r in first] == ["Number of Chlamydia Cases (by age)"] * 2 + [
        "Number of Gonorrhea Cases (by age)"
    ] * 2
    assert first[1]["2023"] == "*" and first[1]["2024"] == "-"  # flags as printed, never a number
    assert {(r["area_code"], r["stat"]) for p in got for r in published(p)} == {
        (c, st) for _t, c in AREAS["values"] for st in "NR"
    }


def test_a_scoped_read_fetches_only_the_pages_asked_for() -> None:
    s = site()
    scope = {
        "area_type": frozenset({"S", "C"}),
        "area_code": frozenset({"82", "0"}),
        "stat": frozenset({"R"}),
    }
    got = list(pages(entry("html_table", block()), s, scope=scope))
    assert s.calls == [url("S", "0", "R"), url("C", "82", "R")]
    assert {r["area_code"] for p in got for r in published(p)} == {"0", "82"}


@pytest.mark.parametrize(
    ("scope", "match"),
    [
        ({"county": frozenset({"82"})}, "can't be chosen that way"),
        ({}, "can't be chosen that way"),  # only None reads every page
        ({"area_code": frozenset({"82"})}, "a whole place"),  # a code without its type: a set named in part
        ({"area_type": frozenset({"C"}), "area_code": frozenset({"83"})}, "no page for '83'"),
        ({"area_type": frozenset({"C"}), "area_code": frozenset({"82/../../admin"})}, "no page for"),
        ({"area_type": frozenset({"S"}), "area_code": frozenset({"82"})}, "everything asked for together"),
    ],
)
def test_a_scope_off_the_catalogs_list_is_refused_before_any_request(
    scope: dict[str, frozenset[str]], match: str
) -> None:
    s = site()
    with pytest.raises(PageScopeRefused, match=match) as e:
        list(pages(entry("html_table", block()), s, scope=scope))
    assert s.calls == []
    # Plain words for a clinician: no source id and no parameter field names (hard rule 12).
    assert "toy_source" not in str(e.value) and "area_" not in str(e.value)


def test_a_scope_value_that_is_not_a_set_is_refused_before_any_request() -> None:
    # A str would be read as its characters: '82' as {'8', '2'}, reaching pages 8 and 2 no one asked for.
    s = site()
    scope: Any = {"area_type": frozenset({"C"}), "area_code": "82"}
    with pytest.raises(TypeError, match="a set of values, not str"):
        list(pages(entry("html_table", block()), s, scope=scope))
    assert s.calls == []


def test_a_scope_on_a_source_that_declares_no_pages_is_refused() -> None:
    one = entry("html_table", {"shape": "table", "table_selector": "#TC"})
    s = Site({})
    with pytest.raises(PageScopeRefused, match="one page, read whole"):
        list(pages(one, s, scope={"area_code": frozenset({"82"})}))
    assert s.calls == []


def test_a_live_read_over_its_page_budget_is_refused_before_any_request() -> None:
    s = site()
    with pytest.raises(LiveReadTooLarge, match="needs 6 pages") as e:
        list(pages(entry("html_table", block()), s, live=True))
    assert s.calls == [] and e.value.allowed == 4 and e.value.code == "too_many_pages"
    # Years are columns on every page, not page parameters, so the next step names places only.
    assert "fewer places" not in str(e.value) and "Ask about fewer places" in e.value.next_step  # said once
    assert "years" not in str(e.value) and "years" not in e.value.next_step
    assert "about 15 seconds apart" in str(
        e.value
    )  # the default pace (10 s) plus live_seconds_per_page (5 s)


def test_the_live_budget_follows_the_hosted_deadline_and_the_hosts_pace() -> None:
    s = PacedSite(site().pages)
    scope = {"area_type": frozenset({"S", "C"}), "area_code": frozenset({"82", "0"})}  # four pages
    with deadline.call_deadline(31.0), pytest.raises(LiveReadTooLarge, match="has time for 2"):
        list(pages(entry("html_table", block()), s, live=True, scope=scope))
    assert s.calls == []
    with deadline.call_deadline(61.0):
        got = list(pages(entry("html_table", block()), s, live=True, scope=scope))
    assert len(got) == 4


def test_a_one_page_live_read_with_less_than_a_pages_time_left_is_refused_before_its_request() -> None:
    s = PacedSite(site().pages)
    scope = {"area_type": frozenset({"S"}), "area_code": frozenset({"0"}), "stat": frozenset({"N"})}
    with deadline.call_deadline(3.0), pytest.raises(LiveReadTooLarge, match="has no time left") as e:
        list(pages(entry("html_table", block()), s, live=True, scope=scope))
    assert s.calls == [] and e.value.allowed == 0


def test_the_live_seconds_per_page_come_from_the_catalog() -> None:
    s = PacedSite(site().pages)
    tpl = {"url_template": TEMPLATE, "parameters": [AREAS, STATS], "max_pages": 6, "live_max_pages": 4}
    slow = entry("html_table", block(pages={**tpl, "live_seconds_per_page": 20.0}))
    scope = {"area_type": frozenset({"S", "C"}), "area_code": frozenset({"82", "0"})}  # four pages
    with (
        deadline.call_deadline(61.0),
        pytest.raises(LiveReadTooLarge, match="about 30 seconds apart, .* time for 2"),
    ):
        list(pages(slow, s, live=True, scope=scope))
    assert s.calls == []


class PolicySite(Site):
    """A publisher read through a real access policy (crawl.Robots): robots.txt is read and each page waits its
    turn, on a fake clock."""

    def __init__(self, pages: Any, policy: Any) -> None:
        super().__init__(pages)
        self.policy = policy
        self.robots_asked: list[str] = []  # every robots.txt request the policy sent

    def __call__(self, url: str) -> Any:
        self.policy.wait_turn(url)
        return super().__call__(url)

    def pace_for(self, host: str) -> float:
        return float(self.policy.pace_for(host))

    def read_robots(self, host: str) -> bool:
        return bool(self.policy.read_robots(host))


def policy_site(
    monkeypatch: pytest.MonkeyPatch, robots: bytes | Exception, *, robots_s: float = 0.0
) -> PolicySite:
    """A site whose host's robots.txt answers ``robots`` (a body, or the error its fetch raises) after
    ``robots_s`` seconds; the policy paces the host at 10 s, as it does a government host. The clock is fake,
    and the hosted call's deadline reads it too."""
    from health_data_registry import crawl
    from health_data_registry import fetch as fetch_mod
    from health_data_registry.fetch import FetchResult

    now = [1_000.0]
    asked: list[str] = []

    def fetch(url: str, **_kw: Any) -> Any:
        asked.append(url)
        now[0] += robots_s
        if isinstance(robots, Exception):
            raise robots
        return FetchResult(url=url, final_url=url, status=200, content=robots, content_type=None,
                           sha256="0" * 64, retrieved_at=WHEN)  # fmt: skip

    def sleep(sec: float) -> None:
        now[0] += sec

    monkeypatch.setattr(fetch_mod, "fetch", fetch)
    monkeypatch.setattr(deadline.time, "monotonic", lambda: now[0])
    policy = crawl.Robots(frozenset({HOST}), paced_hosts=frozenset({HOST}), sleep=sleep, clock=lambda: now[0])
    s = PolicySite(site().pages, policy)
    s.robots_asked = asked
    return s


FOUR = {"area_type": frozenset({"S", "C"}), "area_code": frozenset({"82", "0"})}  # four pages


def test_the_live_budget_reads_robots_txt_first_and_counts_its_crawl_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #652: at 10 s + 5 s a page, 61 s has time for 4 pages; robots.txt's Crawl-delay of 20 s leaves time for 2.
    s = policy_site(monkeypatch, b"User-agent: *\nCrawl-delay: 20\n")
    with (
        deadline.call_deadline(61.0),
        pytest.raises(LiveReadTooLarge, match="about 25 seconds apart, .* time for 2"),
    ):
        list(pages(entry("html_table", block()), s, live=True, scope=FOUR))
    assert s.robots_asked == [f"https://{HOST}/robots.txt"]  # read once, through the access policy
    assert s.calls == []  # refused before the first page


def test_a_live_read_within_the_hosts_crawl_delay_goes_ahead_with_one_robots_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = policy_site(monkeypatch, b"User-agent: *\nCrawl-delay: 2\n")  # below our own floor: 10 s still holds
    with deadline.call_deadline(61.0):
        got = list(pages(entry("html_table", block()), s, live=True, scope=FOUR))
    assert len(got) == 4 and len(s.calls) == 4
    assert s.robots_asked == [f"https://{HOST}/robots.txt"]  # the budget's read is the one the pages use


def test_the_robots_request_counts_against_the_live_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    # robots.txt takes 9 s to answer: 61 s of the 70 are left, time for 4 pages at 15 s each.
    s = policy_site(monkeypatch, b"", robots_s=9.0)
    with deadline.call_deadline(70.0):
        assert len(list(pages(entry("html_table", block()), s, live=True, scope=FOUR))) == 4
    # Unreadable now (a timeout), it is asked for again before every page: each page is budgeted its 9 s too.
    from health_data_registry.fetch import FetchRefused

    s = policy_site(monkeypatch, FetchRefused("timeout", "slow"), robots_s=9.0)
    with (
        deadline.call_deadline(70.0),
        pytest.raises(LiveReadTooLarge, match="about 24 seconds apart, .* time for 2"),
    ):
        list(pages(entry("html_table", block()), s, live=True, scope=FOUR))
    assert s.calls == [] and len(s.robots_asked) == 1


def test_a_sources_own_pace_only_slows_the_live_budget() -> None:
    s = PacedSite(site().pages)  # the policy's 10 s
    slow = entry("html_table", block(), min_interval_s=25.0)
    with (
        deadline.call_deadline(61.0),
        pytest.raises(LiveReadTooLarge, match="about 30 seconds apart, .* time for 2"),
    ):
        list(pages(slow, s, live=True, scope=FOUR))
    fast = entry("html_table", block(), min_interval_s=1.0)  # never faster than the policy's pace
    with deadline.call_deadline(61.0):
        assert len(list(pages(fast, s, live=True, scope=FOUR))) == 4


def test_a_live_templated_read_follows_no_redirect() -> None:
    from health_data_registry.fetch import FetchRefused

    moved = FetchRefused("too_many_redirects", "moved", location=url("S", "0", "R"))
    s = Site({url("S", "0", "N"): moved})
    scope = {"area_type": frozenset({"S"}), "area_code": frozenset({"0"}), "stat": frozenset({"N"})}
    with pytest.raises(LayoutError, match="follows none"):
        list(pages(entry("html_table", block()), s, live=True, scope=scope))
    assert s.calls == [url("S", "0", "N")]


def test_a_column_renamed_on_a_later_page_is_a_layout_change() -> None:
    s = site()
    last = url("C", "50", "R")
    page = s.pages[last]
    assert isinstance(page, bytes)
    s.pages[last] = page.replace(b"<th> 2024 </th>", b"<th> 2025 </th>")
    with pytest.raises(LayoutError, match="not the .* of the first page"):
        list(pages(entry("html_table", block()), s))


def test_max_rows_stops_across_pages() -> None:
    s = site()
    got = list(pages(entry("html_table", block()), s, max_rows=5))
    assert [len(p.records) for p in got] == [4, 1] and len(s.calls) == 2


def test_a_templated_page_outside_the_sources_paths_is_refused() -> None:
    off = {
        "url_template": "https://{host}/admin/x?c={area_code}",
        "parameters": [{"fields": ["area_code"], "values": [["1"]]}],
    }
    s = Site({})
    with pytest.raises(LayoutError, match="outside this source's pages"):
        list(pages(entry("html_table", block(pages=off)), s))
    assert s.calls == []


def test_the_parameter_values_are_url_encoded_and_publisher_fields_name_them() -> None:
    e = entry("html_table", block())
    tpl = config_of(e, HtmlTableConfig).pages
    assert tpl is not None and template_pages(e, tpl)[0][0] == url("S", "0", "N")
    assert publisher_fields(e, site()) - {"document_url", "document_sha256", "document_retrieved_at"} == {
        "Gender", "2023", "2024", "section", "area_type", "area_code", "stat",
    }  # fmt: skip


@pytest.mark.parametrize(
    ("pages_block", "match"),
    [
        (
            {"url_template": "https://elsewhere.org/x?c={area_code}", "parameters": [AREAS]},
            "source's own host",
        ),
        (
            {"url_template": "http://{host}/toy/data?c={area_code}", "parameters": [AREAS]},
            "source's own host",
        ),
        ({"url_template": TEMPLATE, "parameters": [AREAS]}, "declare"),  # {stat} used, not declared
        (
            {"url_template": "https://{host}/toy/data?c={area_code}", "parameters": [AREAS]},
            "declare",
        ),  # area_type unused
        (
            {"url_template": "https://{host}/toy/data?c={area_code!r}&t={area_type}", "parameters": [AREAS]},
            "declare",
        ),
        (
            {"url_template": "https://{host}/toy/data?c={area_code}&t={area_type}#x", "parameters": [AREAS]},
            "fragment",
        ),
        (
            {"url_template": "https://{host}/{{x}}?c={area_code}&t={area_type}", "parameters": [AREAS]},
            "braces",
        ),
        (
            {"url_template": "https://{host}/{host}?c={area_code}&t={area_type}", "parameters": [AREAS]},
            "once",
        ),
        ({"url_template": TEMPLATE, "parameters": [AREAS, STATS], "max_pages": 5}, "more than max_pages"),
        (
            {"url_template": TEMPLATE, "parameters": [AREAS, STATS], "max_pages": 6, "live_max_pages": 7},
            "at most max_pages",
        ),
        (
            {"url_template": TEMPLATE, "parameters": [AREAS, STATS], "live_max_pages": 31},
            "less than or equal",
        ),
        ({"url_template": TEMPLATE, "parameters": [AREAS, STATS], "max_pages": 0}, "greater than or equal"),
        (
            {"url_template": TEMPLATE, "parameters": [AREAS, {"fields": ["stat"], "values": [["N", "R"]]}]},
            "don't fill",
        ),
        (
            {"url_template": TEMPLATE, "parameters": [AREAS, {"fields": ["stat"], "values": [["N&x=1"]]}]},
            "letters, digits",
        ),
        (
            {"url_template": TEMPLATE, "parameters": [AREAS, {"fields": ["stat"], "values": [["N"], ["N"]]}]},
            "twice",
        ),
        (
            {"url_template": TEMPLATE, "parameters": [AREAS, {"fields": ["Stat"], "values": [["N"]]}]},
            "lower case",
        ),
        (
            {"url_template": TEMPLATE, "parameters": [AREAS, STATS, {"fields": ["stat"], "values": [["N"]]}]},
            "two sets",
        ),
        ({"url_template": TEMPLATE, "parameters": [AREAS, {"fields": ["stat"], "values": []}]}, "at least 1"),
        ({"url_template": TEMPLATE, "parameters": [AREAS, STATS], "extra": 1}, "Extra inputs"),
        (
            {"url_template": TEMPLATE, "parameters": [AREAS, {"fields": ["stat"], "values": [[".."]]}]},
            "dots alone",
        ),
        (
            {"url_template": TEMPLATE, "parameters": [AREAS, {"fields": ["stat"], "values": [["."]]}]},
            "dots alone",
        ),
        (
            {"url_template": TEMPLATE.replace("trends.asp", "a}b"), "parameters": [AREAS, STATS]},
            "unbalanced",
        ),
        (
            {"url_template": TEMPLATE + "&a{", "parameters": [AREAS, STATS]},
            "unbalanced",
        ),
        (
            {"url_template": TEMPLATE, "parameters": [AREAS, STATS], "live_seconds_per_page": 0.5},
            "greater than or equal",
        ),
    ],
)
def test_page_template_refusals_at_catalog_load(pages_block: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        entry("html_table", block(pages=pages_block))


@pytest.mark.parametrize(
    ("over", "match"),
    [
        ({"section_rows": {"field": "document_url", "pattern": "x"}}, "adapter itself adds"),
        ({"section_rows": {"field": "stat", "pattern": "x"}}, "own name"),
        ({"row_field": "section"}, "own name"),
        ({"section_rows": {"field": "section", "pattern": "(a)\\1"}}, "linear time"),
        ({"pages": None, "section_rows": None, "shape": "listing", "table_selector": None}, "listing"),
    ],
)
def test_section_and_field_name_refusals_at_catalog_load(over: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        entry("html_table", block(**over))


def test_pages_and_sections_are_for_tables_only() -> None:
    from tests.adapters.listing_helpers import LISTING

    for extra in (
        {"pages": {"url_template": TEMPLATE, "parameters": [AREAS, STATS]}},
        {"section_rows": SECTIONS},
    ):
        with pytest.raises(ValidationError, match="shape table only"):
            HtmlTableConfig.model_validate({"shape": "listing", "listing": LISTING, **extra})


def one_page(body: str, head: str = "<th>Gender</th><th>2023</th><th>2024</th>") -> bytes:
    return f'<table id="TC"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'.encode()


SEC = '<tr><td></td><td colspan="2">Number of Syphilis Cases</td></tr>'


@pytest.mark.parametrize(
    ("body", "match"),
    [
        (
            '<tr><td></td><td colspan="2">Deaths from Syphilis</td></tr>',
            "not a section the catalog describes",
        ),
        ("<tr><td>Total</td><td>1</td><td>2</td></tr>" + SEC, "before the first section row"),
        (SEC + '<tr><td>Total</td><td colspan="2">1</td></tr>', "spanning"),
        (SEC + '<tr><td colspan="2">Total</td><td>1</td></tr>', "spanning"),
        (SEC + '<tr><td></td><td rowspan="2" colspan="2">Number of Syphilis Cases</td></tr>', "spanning"),
        (SEC + '<tr><td>a</td><td colspan="2">Number of Syphilis Cases</td></tr>', "spanning"),
        ('<tr><td></td><td colspan="3">Number of Syphilis Cases</td></tr>', "spanning"),
    ],
)
def test_section_row_refusals(body: str, match: str) -> None:
    e = entry("html_table", {"shape": "table", "table_selector": "#TC", "section_rows": SECTIONS})
    with pytest.raises(LayoutError, match=match):
        read_table(e, config_of(e, HtmlTableConfig), one_page(body))


def test_a_section_row_spanning_the_whole_width_and_blank_rows_after_it() -> None:
    e = entry(
        "html_table",
        {"shape": "table", "table_selector": "#TC", "section_rows": SECTIONS, "row_field": "table_row"},
    )
    body = (
        '<tr><td colspan="3">Rate of Syphilis Cases</td></tr><tr><td>Total</td><td>1.2</td><td>*</td></tr>'
        + SEC
        + "<tr><td>Total</td><td>4</td><td>5</td></tr><tr><td>&nbsp;</td><td></td><td></td></tr>"
    )
    _labels, recs = read_table(e, config_of(e, HtmlTableConfig), one_page(body))
    assert recs == [
        {
            "Gender": "Total",
            "2023": "1.2",
            "2024": "*",
            "table_row": "2",  # the section row above it is the table's first body row
            "section": "Rate of Syphilis Cases",
        },
        {
            "Gender": "Total",
            "2023": "4",
            "2024": "5",
            "table_row": "4",
            "section": "Number of Syphilis Cases",
        },
        {"Gender": "", "2023": "", "2024": "", "table_row": "5", "section": "Number of Syphilis Cases"},
    ]


def test_a_table_column_named_like_an_added_field_is_refused() -> None:
    e = entry("html_table", block())
    with pytest.raises(LayoutError, match="named stat, a field the catalog adds"):
        read_table(
            e, config_of(e, HtmlTableConfig), one_page(SEC, "<th>Gender</th><th>Stat</th><th>2024</th>")
        )


def test_a_source_without_the_new_settings_keeps_its_method_digest() -> None:
    from health_data_registry.adapters import method_digest

    plain = entry("html_table", {"shape": "table", "table_selector": "#TC"})
    dumped = plain.source.config().model_dump(mode="json")
    assert "pages" not in dumped and "section_rows" not in dumped
    assert method_digest(plain) != method_digest(entry("html_table", block()))


@pytest.mark.parametrize(
    "err",
    [
        LiveReadTooLarge(12, 4, 15.0),
        PageScopeRefused("This source has no page for '83', so nothing was read."),
    ],
)
def test_a_tool_refusal_keeps_the_pages_own_words_and_next_step(
    err: LiveReadTooLarge | PageScopeRefused,
) -> None:
    from health_data_registry.tools import refusal

    out = refusal(err, "json")
    assert isinstance(out, dict)
    assert out["refused"] == err.code and out["message"] == str(err) and out["next_step"] == err.next_step
    assert "Try again" not in out["message"]


def test_a_shared_pace_is_counted_once_in_the_live_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    # HDR_PACE_SCALE=4: the policy already waits 40 s, so a page is budgeted 45 s, not 165.
    monkeypatch.setenv("HDR_PACE_SCALE", "4")
    s = policy_site(monkeypatch, b"")
    with deadline.call_deadline(190.0):
        assert len(list(pages(entry("html_table", block()), s, live=True, scope=FOUR))) == 4


def test_a_read_over_the_page_limit_sends_no_robots_request(monkeypatch: pytest.MonkeyPatch) -> None:
    s = policy_site(monkeypatch, b"")
    with pytest.raises(LiveReadTooLarge):
        list(
            pages(
                entry("html_table", block(pages={**block()["pages"], "live_max_pages": 2})),
                s,
                live=True,
                scope=FOUR,
            )
        )
    assert s.robots_asked == [] and s.calls == []
