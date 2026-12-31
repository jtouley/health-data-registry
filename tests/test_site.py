"""The start page, user guide and "What's new" (site/, webpages.py, #1245): current, self-contained, linked, plain."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import distribution, helpers, webpages
from scripts import check_site_links

ROOT = Path(__file__).resolve().parents[1]
PAGES = webpages.pages(ROOT)
README = (ROOT / "README.md").read_text(encoding="utf-8")


class _Seen(HTMLParser):
    """The tags with their attributes, and the words a reader sees."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.words: list[str] = []
        self._hidden = 0
        self.feed(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        self._hidden += tag in ("code", "title")

    def handle_endtag(self, tag: str) -> None:
        self._hidden -= tag in ("code", "title")

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.words.append(data)


def test_the_committed_pages_are_what_make_docs_writes() -> None:
    for rel, text in PAGES.items():
        assert (ROOT / rel).read_text(encoding="utf-8") == text, f"run `make docs`: {rel}"


def test_the_readme_blocks_are_what_make_docs_writes() -> None:
    assert webpages.readme_blocks(ROOT, README) == README


def test_the_pages_load_nothing_from_outside_and_run_no_script() -> None:
    for rel, text in PAGES.items():
        seen = _Seen(text)
        tags = {tag for tag, _ in seen.tags}
        assert not tags & {"script", "iframe", "img", "form", "object", "embed", "style", "video"}, rel
        assert not any(k == "style" or k.startswith("on") for _, a in seen.tags for k in a), rel
        loaded = [a["href"] for tag, a in seen.tags if tag == "link"]
        assert loaded == ["icon.svg", "style.css"], rel
        assert ("meta", {"http-equiv": "Content-Security-Policy", "content": webpages.CSP}) in seen.tags, rel
    css = (ROOT / "site/style.css").read_text(encoding="utf-8")
    assert not re.search(r"@import|url\(|@font-face|https?:", css)


def test_each_page_has_one_main_heading_no_skipped_level_and_a_language() -> None:
    for rel, text in PAGES.items():
        seen = _Seen(text)
        levels = [int(tag[1]) for tag, _ in seen.tags if re.fullmatch(r"h[1-6]", tag)]
        assert levels.count(1) == 1 and levels[0] == 1, rel
        assert all(b - a <= 1 for a, b in zip(levels, levels[1:], strict=False)), rel
        assert ("html", {"lang": "en"}) in seen.tags, rel


def test_no_link_inside_the_site_is_broken() -> None:
    assert check_site_links.broken_inside(ROOT / "site") == []


def test_the_button_is_the_readme_install_link() -> None:
    link = distribution.install_link(distribution.settings(ROOT).public_url)
    assert f"]({link})" in README
    for text in PAGES.values():
        assert link in [a.get("href") for tag, a in _Seen(text).tags if tag == "a"]


def test_the_pages_use_a_doctors_words_and_say_who_they_are_not() -> None:
    for rel, text in PAGES.items():
        words = " ".join(_Seen(text).words)
        assert not re.search(
            r"\bMCP\b|\bserver\b|\bsnapshot\b|data contract|still early|early version|\bbeta\b", words, re.I
        ), rel
        assert (
            "Not affiliated with or endorsed by IHME, CDC, WHO, OpenEvidence or any health department."
            in words
        ), rel
        assert not re.search(r"[\w.+-]+@[\w-]+\.\w+", words), f"{rel} shows an email address"
        assert "{" not in words, f"{rel} has a placeholder nothing filled"
        assert "GBD" not in text.split("<title>")[1].split("</title>")[0], rel


def test_the_pages_name_the_publishers_from_the_catalog() -> None:
    names = webpages.agencies(ROOT)
    assert "CDC" in names and not any("IDWeek" in n for n in names)
    assert webpages.listed(names) in " ".join(" ".join(_Seen(PAGES[webpages.START_PAGE]).words).split())


def test_each_card_draws_the_figures_it_states_with_a_source() -> None:
    cards = webpages.Site(ROOT).c["cards"]
    assert len(cards) == 4
    for card in cards:
        assert card["source"] and card["link"].startswith("https://"), card["question"]
        for bar in card.get("bars", []):
            assert float(bar["shown"]) == bar["value"], card["question"]


def test_a_news_card_shows_its_question_only_if_it_has_one() -> None:
    card = {"title": "T", "month": "M", "topic": "ask", "text": "X."}
    assert '<p class="question">Try asking: “Why <em>C. auris</em>?”</p>' in webpages._news(
        [{**card, "ask": "Why *C. auris*?"}]
    )
    assert 'class="question"' not in webpages._news([card])


def test_the_guide_opens_on_get_started_and_keeps_the_old_address_of_what_is_new() -> None:
    guide = PAGES[webpages.GUIDE_PAGE]
    order = [guide.index(f'<section id="{anchor}"') for anchor in ("get-started", "more")]
    assert order == sorted(order)
    assert (
        '<h2 id="new-title">What&#x27;s new</h2>\n<p><a href="new.html">See what&#x27;s new</a></p>' in guide
    )
    assert 'class="news"' not in guide


def test_what_is_new_has_every_card_and_the_start_page_names_the_newest() -> None:
    news = webpages.Site(ROOT).c["news"]
    page, start = PAGES[webpages.NEWS_PAGE], PAGES[webpages.START_PAGE]
    titles = [page.index(f"<h4>{webpages.inline(n['title'])}</h4>") for n in news]
    assert titles == sorted(titles)
    for month in {n["month"] for n in news}:
        assert page.count(f">{month}</h2>") == 1, month
    for version in {n["version"] for n in news}:
        assert f">Version {version}</h3>" in page
    newest = webpages.inline(news[0]["title"])
    assert f'New in {news[0]["month"]}: <a href="new.html">{newest}, and more</a>' in start
    assert 'class="news"' not in start
    about = webpages.Site(ROOT).c["news_description"]
    assert f'<meta property="og:description" content="{about}">' in page and about not in start


def test_a_news_card_links_the_guide_only_where_a_part_of_it_covers_the_card() -> None:
    card = {"title": "T", "month": "M", "text": "X."}
    assert "guide.html" not in webpages._news([card])
    assert '<a href="guide.html#read">Learn more' in webpages._news([{**card, "topic": "read"}])


def test_every_page_links_what_is_new_and_the_guide_from_its_header() -> None:
    for rel, text in PAGES.items():
        header = text.split("<header")[1].split("</header>")[0]
        assert 'href="new.html"' in header and 'href="guide.html"' in header, rel
        here = [a["href"] for tag, a in _Seen(header).tags if tag == "a" and a.get("aria-current") == "page"]
        assert here == ([] if rel == webpages.START_PAGE else [Path(rel).name]), rel


def test_two_news_cards_with_one_title_fail_in_plain_words() -> None:
    site = webpages.Site(ROOT)
    site.c["news"] = [*site.c["news"], dict(site.c["news"][0])]
    with pytest.raises(ValueError, match="Give each card its own title"):
        webpages.news_page(site)


def _release_news_problem(content: dict[str, Any], version: str) -> str:
    """What is missing from docs/site.yaml for `version`, in words for whoever prepares the release; else ""."""
    where = 'docs/dev/distribution.md, "What\'s new"'
    listed = [n["version"] for n in content["news"]]
    if listed != sorted(listed, key=lambda v: [int(part) for part in v.split(".")], reverse=True):
        return (
            f"Put the `news` entries in docs/site.yaml newest version first; they read {', '.join(listed)}."
        )
    reasons = content.get("nothing_new") or {}
    if isinstance(reasons, dict):  # a string or list names no version: the message below says what to write
        empty = [v for v, reason in reasons.items() if not str(reason or "").strip()]
        if empty:
            return (
                f"`nothing_new` in docs/site.yaml gives no reason for {empty[0]}. Say in one line why a doctor "
                f"would notice nothing, or write that version's `news` entries instead ({where})."
            )
        if version in listed or version in reasons:
            return ""
    return (
        f"Version {version} says nothing about what's new. In docs/site.yaml, add its entries at the top of "
        f"`news:` (version, month, title, text, and `ask` where a question makes sense). If a doctor would notice "
        f'nothing, add `"{version}": "why, in one line"` under `nothing_new` (create the key if it isn\'t there). '
        f"Then run `make docs`. Steps: {where}."
    )


def test_the_version_in_pyproject_says_whats_new_or_why_not() -> None:
    problem = _release_news_problem(webpages.Site(ROOT).c, distribution.settings(ROOT).version)
    assert not problem, problem


def test_a_release_that_says_nothing_new_and_gives_no_reason_fails() -> None:
    content: dict[str, Any] = {"news": [{"version": "0.1.9"}, {"version": "0.1.8"}]}
    assert not _release_news_problem(content, "0.1.9")
    assert _release_news_problem(content, "0.1.10").startswith(
        "Version 0.1.10 says nothing about what's new."
    )
    assert not _release_news_problem({**content, "nothing_new": {"0.1.10": "Fixes only."}}, "0.1.10")
    for blank in ("", "  ", None):
        problem = _release_news_problem({**content, "nothing_new": {"0.1.10": blank}}, "0.1.10")
        assert "gives no reason for 0.1.10" in problem, blank
    for shape in ("Fixes only.", ["0.1.10"]):
        problem = _release_news_problem({**content, "nothing_new": shape}, "0.1.10")
        assert problem.startswith("Version 0.1.10 says nothing about what's new."), shape


def test_news_entries_out_of_version_order_fail() -> None:
    content = {"news": [{"version": "0.1.9"}, {"version": "0.1.10"}]}
    assert "newest version first" in _release_news_problem(content, "0.1.10")
    assert not _release_news_problem({"news": content["news"][::-1]}, "0.1.10")


def test_the_citation_on_the_start_page_is_built_from_citation_cff() -> None:
    assert (
        webpages.apa_citation(
            "title: t\nversion: 1.2.3\ndate-released: 2027-01-02\nrepository-code: https://x.y/t\n"
            "authors: [{family-names: Doe, given-names: Ann Bo}, {family-names: Roe, given-names: Cy}]\n"
        )
        == "Doe, A. B., & Roe, C. (2027). *t* (Version 1.2.3) [Computer software]. https://x.y/t"
    )
    version = distribution.settings(ROOT).version
    assert f"(Version {version}) [Computer software]." in PAGES[webpages.START_PAGE]


def test_every_starter_with_a_line_is_on_the_start_page() -> None:
    starters = [w for w in helpers.PROMPTS if w.gives]
    assert starters
    for w in starters:
        assert w.title in PAGES[webpages.START_PAGE]


def test_the_guide_folds_adding_it_by_hand_with_the_address_to_copy() -> None:
    steps = distribution.install_steps(distribution.settings(ROOT))
    assert len(webpages.install_items(steps)) == 2
    by_hand = webpages.by_hand_html(steps)
    assert "<pre" in by_hand and "screenshot" not in by_hand and "**" not in by_hand
    assert "If the link didn" not in by_hand and "Skip this step" not in by_hand


def test_the_guide_links_the_install_window_only_from_its_buttons() -> None:
    link = distribution.install_link(distribution.settings(ROOT).public_url)
    hrefs = [
        (a.get("class"), a.get("href")) for tag, a in _Seen(PAGES[webpages.GUIDE_PAGE]).tags if tag == "a"
    ]
    assert [cls for cls, href in hrefs if href == link] == ["button", "button"]  # the top bar and step 1


def test_text_is_escaped_before_the_little_markdown_is_read() -> None:
    assert webpages.inline("<b> & *C. auris* [a](https://x.y/?a=1&b=2)") == (
        '&lt;b&gt; &amp; <em>C. auris</em> <a href="https://x.y/?a=1&amp;b=2">a</a>'
    )


def test_the_link_check_finds_a_missing_id_and_file(tmp_path: Path) -> None:
    (tmp_path / "a.html").write_text(
        '<h2 id="x"></h2><a href="#y">1</a><a href="b.html">2</a><a href="a.html#x">3</a>'
    )
    found = check_site_links.broken_inside(tmp_path)
    assert len(found) == 2 and "'#y'" in found[0] and "'b.html'" in found[1]


def test_the_folder_that_is_published_holds_only_the_pages_own_files() -> None:
    files = sorted((ROOT / "site").iterdir())
    assert [p.name for p in files] == [
        "guide.html",
        "icon.svg",
        "index.html",
        "new.html",
        "preview.png",
        "style.css",
    ]
    assert not any(p.is_symlink() or p.is_dir() for p in files)
    icon = (ROOT / "site/icon.svg").read_text(encoding="utf-8")
    assert not re.search(r"<script|\son\w+=|href=", icon, re.I)
