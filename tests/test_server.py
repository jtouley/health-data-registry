from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from health_data_registry import helpers, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from health_data_registry.server import TITLES, build_server

SPEC_TOOLS = {
    "list_sources", "search_datasets", "describe_dataset", "suggest_datasets", "get_series",
    "get_aligned_with_gbd", "get_rate", "get_provenance", "list_caveats", "find_prior_work", "query_sql",
    "compare_rates", "get_trend", "age_adjust", "check_signal", "get_publication_outlook", "choose_output_format",
}  # fmt: skip
SPEC_HELPERS = {
    "start_here", "research_story", "scope_an_area", "find_opportunities", "refine_hypothesis", "build_story",
    "help_me_fix_it", "walk_me_through_install", "set_up_my_project", "choose_format",
}  # fmt: skip


def test_tool_and_helper_surface_matches_spec(registry: Registry, lake: Path) -> None:
    s = build_server(registry, Engine(registry=registry, lake=lake))
    listed = asyncio.run(s.list_tools())
    assert {t.name for t in listed} == SPEC_TOOLS
    assert all(t.annotations and t.annotations.read_only_hint for t in listed)
    assert {p.name for p in asyncio.run(s.list_prompts())} == SPEC_HELPERS


def test_every_tool_meets_the_directory_annotation_rules(registry: Registry, lake: Path) -> None:
    """The Connectors Directory's review criteria: a title, readOnlyHint and a name of 64 characters or fewer."""
    s = build_server(registry, Engine(registry=registry, lake=lake))
    listed = asyncio.run(s.list_tools())
    assert set(TITLES) == {t.name for t in listed}
    for t in listed:
        assert len(t.name) <= 64, t.name
        assert t.title and t.title == TITLES[t.name], t.name
        assert t.annotations is not None, t.name
        assert t.annotations.title == t.title, t.name
        assert t.annotations.read_only_hint is True, t.name
        assert t.annotations.destructive_hint is False, t.name
    titles = [t.title for t in listed]
    assert len(set(titles)) == len(titles)  # two tools never share a title


def test_helper_prompt_fills_arguments(registry: Registry, lake: Path) -> None:
    s = build_server(registry, Engine(registry=registry, lake=lake))
    r = asyncio.run(s.get_prompt("refine_hypothesis", {"idea": "syphilis rising in Ohio"}))
    text = r.messages[0].content.text  # type: ignore[union-attr]
    assert "My idea: syphilis rising in Ohio." in text and "patient information" in text
    blank = asyncio.run(s.get_prompt("start_here", {})).messages[0].content.text  # type: ignore[union-attr]
    assert blank == helpers.get("start_here").render()


def test_helpers_never_ask_for_secrets() -> None:
    for h in helpers.PROMPTS:
        body = h.render().lower()
        assert "patient" in body or h.name == "walk-me-through-install", h.name
        assert "password" not in body or "never" in body


def test_tool_call_end_to_end_returns_csv(registry: Registry, lake: Path) -> None:
    s = build_server(registry, Engine(registry=registry, lake=lake))
    out = asyncio.run(s.call_tool("get_series", {"condition": "syphilis", "locations": ["Michigan"]}))
    text = out.content[0].text  # type: ignore[union-attr]
    assert text.startswith("location,year,value")


def test_unexpected_failure_is_plain_words(
    registry: Registry, lake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: object, **k: object) -> str:
        raise RuntimeError("duckdb internal error at 0x7f")

    monkeypatch.setattr(tools, "get_series", boom)
    s = build_server(registry, Engine(registry=registry, lake=lake))
    out = asyncio.run(s.call_tool("get_series", {"condition": "syphilis"}))
    text = out.content[0].text  # type: ignore[union-attr]
    assert "couldn't be read" in text and "0x7f" not in text and "Traceback" not in text


def test_instructions_route_every_tool_and_close_on_numbers(registry: Registry, lake: Path) -> None:
    from health_data_registry.server import INSTRUCTIONS

    s = build_server(registry, Engine(registry=registry, lake=lake))
    names = {t.name for t in asyncio.run(s.list_tools())} - {"get_publication_outlook"}
    missing = [n for n in sorted(names) if f"{n}(" not in INSTRUCTIONS]
    assert not missing, missing
    assert "never calls GBD" in INSTRUCTIONS and "IHME GBD connector" in INSTRUCTIONS
    assert "ONE week" in INSTRUCTIONS and "last resort" in INSTRUCTIONS
    # No arithmetic of the model's own (4 Dec baselines): totals and differences come from a tool.
    assert "Do no arithmetic of your own" in INSTRUCTIONS and "never add rows" in INSTRUCTIONS
    flat = " ".join(INSTRUCTIONS.split())
    assert "when the doctor asks for one, call the tool that works it out" in flat
    assert "publisher, data set, URL and retrieved date" in flat
    assert "never put one in a reply, even when asked" in flat


def test_publication_outlook_over_mcp(registry: Registry, lake: Path) -> None:
    s = build_server(registry, Engine(registry=registry, lake=lake))
    out = asyncio.run(s.call_tool("get_publication_outlook", {"conference": "IDWeek"}))
    text = out.content[0].text  # type: ignore[union-attr]
    assert text.startswith("conference,stage,step") and "24–30%" in text and "base rate only" in text


def _text(result: object) -> str:
    content = getattr(result, "content", [])
    text = getattr(content[0], "text", None) if content else None
    assert isinstance(text, str)
    return text


def test_choose_output_format_over_mcp(registry: Registry, lake: Path) -> None:
    s = build_server(registry, Engine(registry=registry, lake=lake))
    args = {"contribution": "methods_standard", "data_maturity": "frozen_dataset", "worked_examples": 7,
            "needs_methods_section": True}  # fmt: skip
    text = _text(asyncio.run(s.call_tool("choose_output_format", args)))
    assert text.startswith("row,format,criterion") and "full original manuscript ranks first" in text
    words = _text(asyncio.run(s.call_tool("choose_output_format", {**args, "contribution": "opinion"})))
    assert "contribution must be one of" in words and "Traceback" not in words


def test_a_broken_rubric_never_stops_the_server(
    registry: Registry, lake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry import format_choice

    def broken() -> format_choice.Rubric:
        raise format_choice.RubricError("criterion speed has no basis")

    monkeypatch.setattr(format_choice, "load_rubric", broken)
    s = build_server(registry, Engine(registry=registry, lake=lake))  # builds; the other tools still work
    assert "list_sources" in {t.name for t in asyncio.run(s.list_tools())}
    args = {"contribution": "empirical", "data_maturity": "idea", "worked_examples": 0,
            "needs_methods_section": False}  # fmt: skip
    words = _text(asyncio.run(s.call_tool("choose_output_format", args)))
    assert "has no basis" in words and "maintainer" in words and "Traceback" not in words
