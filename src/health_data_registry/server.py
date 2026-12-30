"""MCP server (stdio here; Streamable HTTP in hosted.py): read-only tools and clinician helpers over the reviewed registry and the local lake.

Tool descriptions are written for the model a clinician is talking to; every refusal comes back as plain
words with a next step. Results are CSV by default (fmt="json" for structured output).
"""

from __future__ import annotations

import difflib
import inspect
import json
import re
from collections.abc import Callable
from typing import Annotated, Any, Literal

import anyio.to_thread
from mcp import types
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from pydantic import Field, ValidationError

from health_data_registry import (
    __version__,
    analysis,
    deadline,
    format_choice,
    helpers,
    publication,
    revisions,
    tools,
)
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, geography_levels_said, load_registry
from health_data_registry.store import lake_root

READ_ONLY = types.ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)

# The short name Claude shows for each tool, in plain words (the Connectors Directory requires a title on every
# tool: https://claude.com/docs/connectors/building/review-criteria.md#provide-tool-annotations). A tool without one
# fails at registration, and a test checks every registered tool carries its title and readOnlyHint.
TITLES: dict[str, str] = {
    "list_sources": "List the loaded sources",
    "search_datasets": "Search datasets by topic",
    "describe_dataset": "Describe a dataset",
    "suggest_datasets": "Suggest datasets for a question",
    "get_series": "Get yearly figures",
    "get_aligned_with_gbd": "Get figures keyed to GBD names",
    "get_rate": "Get a rate per 100,000",
    "compare_rates": "Compare two rates",
    "get_trend": "Get the trend over time",
    "age_adjust": "Age-adjust a rate",
    "check_signal": "Check for an unusual week",
    "compare_publications": "Compare two printings of a figure",
    "get_provenance": "Show where the numbers came from",
    "list_caveats": "List what the data can't tell you",
    "find_prior_work": "Find prior work",
    "find_unloaded_data": "Find public data not yet loaded",
    "get_publication_outlook": "Get a conference's publication outlook",
    "choose_output_format": "Choose an output format",
    "query_sql": "Run a read-only SQL query",
}


# The tools that can read a publisher's site while they answer (Engine._fetch_live, for a source whose licence keeps
# it out of the hub release): openWorldHint is true for these and false for the rest (#717). A test calls every tool
# and checks this list.
READS_LIVE: frozenset[str] = frozenset(
    {
        "get_series",
        "get_aligned_with_gbd",
        "get_rate",
        "compare_rates",
        "get_trend",
        "age_adjust",
        "check_signal",
        "get_provenance",
        "query_sql",
    }
)


def _annotations(name: str) -> types.ToolAnnotations:
    """READ_ONLY with the tool's title and openWorldHint; a KeyError here means a new tool has no title in TITLES
    yet."""
    return READ_ONLY.model_copy(update={"title": TITLES[name], "open_world_hint": name in READS_LIVE})


Fmt = Literal["csv", "json"]
Out = str | dict[str, Any]

INSTRUCTIONS = """\
Observed infectious disease data from CDC, WHO and other public publishers, for clinician-researchers; modelled \
burden (deaths, DALYs, YLLs, modelled incidence) is the IHME GBD connector's job. This server never calls GBD and \
never says whether GBD or local data is right.

━━━ TOOL ROUTING ━━━
Intent → tool. Each tool's own description carries its arguments and caveats.
  which sources could answer a question in plain words: suggest_datasets(question=...)
  help planning a study: suggest_datasets(question=...) may put a plan ahead of its table; run its calls in order
  find sources on a topic, place level or years: search_datasets(topic=..., geography=..., year_start=...)
  what one source holds, its condition labels and allowed filter values: describe_dataset(source_id) \
(read condition_labels and dimension_values before filtering)
  what is loaded and how fresh: list_sources(condition=..., geography_level=...)
  counts or published values by place and year: get_series(condition=<a label from describe_dataset>, \
locations=[...], year_start=..., year_end=..., source_id=...)
  how common per 100,000 here: get_rate(condition=..., year=..., locations=[...])
  higher here than there, or now than then: compare_rates(condition=..., location=..., year=..., \
other_location=... | other_year=... | group_by=..., group=..., other_group=...; week=... for a weekly series, with other_week=... to compare two weeks)
  is it rising, annual percent change: get_trend(condition=..., location=..., year_start=..., year_end=...)
  does age explain a difference: age_adjust(condition=..., location=..., year=...)
  is this week unusual: check_signal(condition=..., location=..., year=..., week=...)
  did a year's figure change in the next year's table, by area: compare_publications(condition=..., year=..., \
week=..., locations=[...])
  observed rows keyed to GBD names, with the GBD connector call to run next: get_aligned_with_gbd(condition=..., \
locations=[...])
  where a number came from, with its citation and its audit record: get_provenance(source_id)
  what the data can't tell you: list_caveats(source_id=..., condition=...)
  published case reports and conference abstracts: find_prior_work(condition=..., dataset=..., years=...)
  papers beyond those held here (treatment, outcomes, risk factors, whether an abstract became a paper): the \
OpenAlex connector, with the call an answer lists under "Outside this registry" (outside_registry in JSON), or \
search_works(query=<the topic words>) where it lists none. A plain count or rate needs no paper search. If the \
OpenAlex tools aren't there, say once per chat what OpenAlex adds (a free index of published papers, preprints and \
meeting abstracts) and how to turn it on (Settings, then Connectors, then OpenAlex; a free account), then still \
answer with what is held here and give the answer's openalex.org link to the same search \
(https://openalex.org/works?search=<the words>). Never stop for it or repeat it. Search words go to OpenAlex: \
leave out patient details. Don't suggest its author-profile or curation tools.
  public data that exists but isn't loaded here (what publishers list, how current, worth loading?): \
find_unloaded_data(topic=...)
  which output to aim for (abstract, research letter, manuscript, viewpoint): choose_output_format(\
contribution=..., data_maturity=..., worked_examples=..., needs_methods_section=...); ask the clinician for each \
value, never infer it from their description
  last resort, only when no tool above fits: query_sql(sql=<one read-only SELECT>)

━━━ WORDS THAT CHANGE THE NUMBER ━━━
  "so far this year", "year to date": a running total read at ONE week (the latest). Don't add weeks or running \
totals together yourself: weekly counts undercount the year, and a tool that adds them says so.
  "this year" for a running total is provisional; say so.
  clinical vs screening, confirmed vs probable, or any two condition labels: different series; keep them apart, \
and if a figure across them is asked for, give the tool's note with it (C. auris screening: screening detections, \
not incidence).
  rates, percents and estimates: don't add them up yourself; a tool that works out such a figure says what it \
can't mean.
  a county or city: pass it as a location; the place resolver matches it to the source's own place labels, and a \
source that stops at the state declines and names the nearest served here (for example "Travis County, Texas" \
→ Texas).
  a GBD cause or a modelled measure (DALYs, YLLs, modelled deaths): use the IHME GBD connector with the call \
in the "IHME GBD connector call" column (suggested_gbd_call in JSON), under "Outside this registry" \
(outside_registry in JSON), or as background under "GBD lookups" (gbd_context in JSON), which you run when GBD was \
asked for, saying how its figure differs; name only a GBD cause a response names, never one of your own.
  a broad term that names several conditions ("hepatitis", "fungal infections"): the tool answers with clarify \
or "Close spellings" (did_you_mean) listing each matching condition with its source; ask which one is meant, \
then ask for it by that name. Rows of a chosen series are never hidden.
  a subgroup ("in women", "aged 65 and older", "in Hispanic adults"): pass sex, age_group or race_ethnicity to \
get_series; the publisher's own subgroup rows come back where it publishes them, under its own labels (each \
source names its race and ethnicity groups its own way; never treat one source's group as another's). For how \
common it is in one group, pass the same to get_rate; to compare two groups, use compare_rates with group_by, \
group and other_group.

━━━ WHEN A TOOL DECLINES ━━━
  Follow its "What to do next:" (next_step in JSON). Each part comes under its own heading (the JSON key in \
brackets): "Close spellings" (did_you_mean) are close spellings of what was asked: check one means what was meant \
before using it. "Nearest served here" (nearest_served) is the closest thing served here, not the same thing: say \
so. "Where else to find it" (served_elsewhere) names other sources here or the publisher's own page. \
"Values that exist" (available) lists the values that do exist; "Columns in each source the query reads" \
(available_columns) names the columns query_sql can use.

  no source here: tell the doctor this registry has no data for it, name the publisher that collects this data \
if you know it (saying the name comes from general knowledge, not from this registry), and don't present figures \
from news reports or memory as surveillance data.

The user is a doctor: plain words, one step at a time. Never ask for or accept patient information.
Every number comes from a tool response, with its caveats. Do no arithmetic of your own: never add rows, round \
or widen a range, work out a bound, a lag, a fraction or a share, or give a code or number from memory. A total, \
change, ratio or difference is given only when a tool returned it; when the doctor asks for one, call the tool \
that works it out (get_rate, compare_rates, get_trend and the others) and give it as worked out here. Name the \
source of every number in plain words, the publisher and the data set, as its "Name the source in your answer \
as:" line gives it. Give the citation (the "Citation, give only when asked" line: a finished APA 7 citation with \
publisher, data set, URL and retrieved date) only when the doctor asks where the data came from or how to cite it. \
The "Provenance for <source_id>: (audit record, never quote it in a reply)" line and every audit record column ("Audit record: ..." in CSV, audit_... in JSON: raw \
file sha256, snapshot id, contract version, build id) are the registry's record: never put one in a reply, even \
when asked; say the exact data version is kept in the registry's provenance log. Where a source gives no \
interval, say so with the reason the tool gives. Show a published figure with its caveat; never set it aside for \
another figure, and never call one figure the right or safer one.
"""


def _rubric_enum(name: str) -> dict[str, Any] | None:
    """The rubric's accepted values for one input, for the tool's schema; None when the rubric can't be read.

    Never fatal: a broken rubric must not stop the server or the other tools. The schema then has no list of
    values, choose_output_format refuses in plain words (format_choice.RubricError), and `validate` fails.
    """
    try:
        return {"enum": list(format_choice.load_rubric().inputs[name])}
    except format_choice.RubricError:
        return None


Contribution = Annotated[str, Field(json_schema_extra=_rubric_enum("contribution"))]
DataMaturity = Annotated[str, Field(json_schema_extra=_rubric_enum("data_maturity"))]

PAGE_ARGS = "page: 1-based page of a long answer; pin: copy it from the previous page's Next line."


def _safe(fn: Callable[[], Out], fmt: Fmt) -> Out:
    """No stack trace ever reaches a clinician: any unexpected failure becomes a plain message."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - the whole point is that nothing escapes unworded
        return tools.refusal(e, fmt)


MAX_NAMES_SAID = 3  # unknown argument names repeated back, at most
_SAFE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,39}")
# What a JSON-schema type takes, in a physician's words.
_TAKES = {"integer": "a whole number, such as 2023", "number": "a number", "string": "text",
          "array": "a list, such as [\"Michigan\", \"Ohio\"]", "boolean": "true or false"}  # fmt: skip
STEP_NAMES = "Ask again with the argument names the tool takes, as listed above."
STEP_VALUE = "Ask again with that argument's value in the form named above."
STEP_TOOL = "Ask again with one of the tools listed above."


def _said(name: str) -> str:
    """A name the caller sent, repeated only when it is a plain identifier of at most 40 characters: no line breaks
    that could forge a decline line (such as 'What to do next:'), no size the result cap never sees."""
    return f"'{name}'" if _SAFE_NAME.fullmatch(name) else "an argument whose name isn't repeated here"


def _takes(tool: str, props: dict[str, Any], required: list[str]) -> str:
    return (
        f"{tool} takes: {', '.join(props)}"
        + (f" ({' and '.join(required)} required)" if required else "")
        + "."
    )


def argument_problem(
    tool: str, schema: dict[str, Any], arguments: dict[str, Any]
) -> tuple[str, list[str]] | None:
    """A tool call's argument names checked against the tool's own parameters, in plain words (hard rule 12): a name
    the tool doesn't take, with the nearest ones it does (also returned, for did_you_mean), or a required one left
    out. None when the names are right. An unknown name is never ignored: "location" for "locations" would
    otherwise answer for every place."""
    props: dict[str, Any] = schema.get("properties") or {}
    required = [r for r in schema.get("required") or [] if r in props]
    unknown = [a for a in arguments if a not in props]
    if unknown:
        near = [
            n for a in unknown[:MAX_NAMES_SAID] if _SAFE_NAME.fullmatch(a)
            for n in difflib.get_close_matches(a, list(props), n=1, cutoff=0.6)
        ]  # fmt: skip
        more = len(unknown) - MAX_NAMES_SAID
        said = ", ".join(_said(a) for a in unknown[:MAX_NAMES_SAID]) + (
            f" and {more} more" if more > 0 else ""
        )
        close = f" The nearest name {tool} takes: {', '.join(repr(n) for n in near)}." if near else ""
        return (
            f"{tool} has no argument {said}, so no numbers are shown.{close} {_takes(tool, props, required)}",
            near,
        )
    if missing := [r for r in required if r not in arguments]:
        need = " and ".join(repr(m) for m in missing)
        return f"{tool} needs {need}, so no numbers are shown. {_takes(tool, props, required)}", []
    return None


def _value_problem(tool: str, schema: dict[str, Any], e: ValidationError) -> str:
    """Which argument's value couldn't be read and what it takes (from the tool's own schema), named as the caller
    typed it (the top-level name, never a nested path or pydantic's words), never the value itself (the caller's)."""
    props: dict[str, Any] = schema.get("properties") or {}
    names = dict.fromkeys(
        str(err["loc"][0]) for err in e.errors() if err["loc"] and str(err["loc"][0]) in props
    )

    def kind(name: str) -> str:
        p = props[name]
        types_ = [p.get("type")] + [a.get("type") for a in p.get("anyOf") or [] if a.get("type") != "null"]
        said = [_TAKES[t] for t in types_ if t in _TAKES]
        if p.get("enum"):
            return "one of " + ", ".join(repr(v) for v in p["enum"])
        return said[0] if said else "a value of another form"

    if not names:
        return f"{tool} couldn't read the value given for an argument, so no numbers are shown."
    parts = "; ".join(f"'{n}' takes {kind(n)}" for n in names)
    return f"{tool} couldn't read the value given, so no numbers are shown: {parts}."


class _Server(MCPServer):
    """MCPServer whose tool calls never answer a misnamed, missing or unreadable argument, or an unknown tool, with
    a raw error or by silently dropping an argument: each becomes a plain-words decline (hard rule 12), run through
    the same guard as every tool body (`safe`, required), so the hosted server counts it."""

    def __init__(
        self, *args: Any, safe: Callable[[str, Callable[[], Out], Fmt], Out],
        decline: Callable[[str, Callable[[], Out], Fmt], Out] | None = None, **kw: Any,
    ) -> None:  # fmt: skip
        # No subscriptions/listen: nothing here ever publishes, and an open listen stream would hold up a stop.
        super().__init__(*args, subscriptions=False, **kw)
        self.safe = safe
        self.decline = decline

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        with deadline.arriving():  # before the hop to a worker thread, which may have to wait for one
            return await self._call_tool(name, arguments, context)

    async def _call_tool(self, name: str, arguments: dict[str, Any], context: Any) -> Any:
        tool = self._tool_manager.get_tool(name)
        if tool is None:
            listed = ", ".join(t.name for t in self._tool_manager.list_tools())
            said = f"'{name}'" if _SAFE_NAME.fullmatch(name) else "the tool asked for"
            return await self._decline(
                "unknown_tool", f"This server has no tool {said}. Its tools: {listed}.", arguments, STEP_TOOL,
                refused="unknown_tool",
            )  # fmt: skip
        if problem := argument_problem(name, tool.parameters, arguments):
            text, near = problem
            return await self._decline(name, text, arguments, STEP_NAMES, did_you_mean=near)
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError:
            raise  # a fault inside the tool, never the caller's argument
        except ToolError as e:
            if isinstance(e.__cause__, ValidationError):
                return await self._decline(
                    name, _value_problem(name, tool.parameters, e.__cause__), arguments, STEP_VALUE
                )
            raise

    async def _decline(
        self, name: str, text: str, arguments: dict[str, Any], step: str, *, refused: str = "bad_argument",
        did_you_mean: list[str] | None = None,
    ) -> types.CallToolResult:  # fmt: skip
        fmt: Fmt = "json" if arguments.get("fmt") == "json" else "csv"

        def answer() -> Out:
            return tools.message(text, fmt, refused=refused, next_step=step, did_you_mean=did_you_mean or [])

        if self.decline is not None:
            # It waits for nothing, so it runs here: every worker thread may be waiting for the engine.
            out = self.decline(name, answer, fmt)
        else:
            # `safe` may block, so it runs off the event loop, as every tool body does.
            out = await anyio.to_thread.run_sync(self.safe, name, answer, fmt)
        body = out if isinstance(out, str) else json.dumps(out)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=body)],
            structured_content={"result": out},
            is_error=True,
        )


# Runs one tool's body and returns its answer, or a plain-words refusal; it never raises. The hosted server's guard
# (hosted.CallGuard) adds one deadline per call, one engine user at a time and counters.
Guard = Callable[[str, Callable[[], Out], Fmt], Out]


def build_server(
    registry: Registry | None = None, engine: Engine | None = None, *, guard: Guard | None = None
) -> MCPServer:
    reg = (registry or load_registry().switched()).served()
    # Built at start, so a missing or broken dim_gbd_scope model contract stops the server here, never mid-answer.
    _ = reg.gbd_scopes
    eng = engine or Engine(registry=reg, lake=lake_root())

    def safe(tool: str, fn: Callable[[], Out], fmt: Fmt) -> Out:
        return guard(tool, fn, fmt) if guard is not None else _safe(fn, fmt)

    mcp = _Server(
        "health-data-registry", version=__version__, instructions=INSTRUCTIONS, safe=safe,
        decline=getattr(guard, "decline", None),
    )  # fmt: skip

    def paged_tool(fn: Callable[..., Out]) -> Callable[..., Out]:
        """A tool that returns rows: its description says how long answers come in pages."""
        doc = inspect.cleandoc(fn.__doc__ or "")
        name = fn.__name__
        return mcp.tool(
            title=TITLES[name],
            annotations=_annotations(name),
            description=f"{doc}\n\n{PAGE_ARGS} {helpers.TOOL_PAGING}",
        )(fn)

    def tool(fn: Callable[..., Out]) -> Callable[..., Out]:
        """A read-only tool with its plain-words title."""
        name = fn.__name__
        return mcp.tool(title=TITLES[name], annotations=_annotations(name))(fn)

    def list_sources(
        condition: str | None = None, geography_level: str | None = None, fmt: Fmt = "csv"
    ) -> Out:
        """What's loaded: one short row per source with its agency, years, places, how often it updates, when it was
        last fetched, and each licence named once in the notes."""
        return safe(
            "list_sources",
            lambda: tools.list_sources(
                reg, eng, condition=condition, geography_level=geography_level, fmt=fmt
            ),
            fmt,
        )

    # Every level the catalog uses, from the one declared vocabulary (#196).
    list_sources.__doc__ = f"{list_sources.__doc__} geography_level: {geography_levels_said()}."
    tool(list_sources)

    @tool
    def search_datasets(
        topic: str = "",
        id_area: str | None = None,
        geography: str | None = None,
        year_start: int | None = None,
        year_end: int | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """Datasets that fit a topic (e.g. "legionella", "syphilis in states"), ranked, each with a one-line
        reason. Filters: id_area (infectious_disease, denominator for population, or covariate for place measures
        such as social vulnerability, read beside an infectious-disease rate for the same places), geography
        level, years."""
        return safe(
            "search_datasets",
            lambda: tools.search_datasets(
                reg, topic=topic, id_area=id_area, geography=geography, year_start=year_start, year_end=year_end,
                engine=eng, fmt=fmt,
            ),
            fmt,
        )  # fmt: skip

    @tool
    def describe_dataset(source_id: str, fmt: Fmt = "csv") -> Out:
        """A source explained in clinical words: what one row is, the conditions and case definitions, what each
        column means, counts vs rates, missing codes, how many rows the loaded copy holds (by flag, and its first
        and last period), caveats, licence and how to cite it. Before comparing two sources, ask with fmt="json":
        series_metrics gives the column, unit, filters and aggregation of every metric a series is answered
        through, so you can check that the two sources' series measure the same thing."""
        return safe("describe_dataset", lambda: tools.describe_dataset(reg, source_id, eng, fmt=fmt), fmt)

    @tool
    def suggest_datasets(question: str, fmt: Fmt = "csv") -> Out:
        """For a research question in plain words: which sources can answer it, which can't and why. For help planning
        a study it may also put the calls to run, in order, ahead of the table."""
        return safe(
            "suggest_datasets", lambda: tools.suggest_datasets(reg, question, engine=eng, fmt=fmt), fmt
        )

    @paged_tool
    def get_series(
        condition: str,
        locations: list[str] | None = None,
        year_start: int | None = None,
        year_end: int | None = None,
        measure: str | None = None,
        sex: str | None = None,
        age_group: str | None = None,
        race_ethnicity: str | None = None,
        source_id: str | None = None,
        page: int | None = None,
        pin: str | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """Observed values over time for a condition (e.g. "legionellosis") in places (e.g. ["Michigan", "Ohio",
        "United States"]), one row per place and year, each with its source, fetch time and case definition.
        measure: cases, deaths, hospitalized, rate, percent. sex (e.g. "women"), age_group (e.g. "65+") and
        race_ethnicity (e.g. "Hispanic") read the publisher's own subgroup rows, under its own labels, where it
        publishes them. Naming the grouping in condition instead ("tuberculosis by race") lists each group's figure
        side by side, where the publisher splits it. Counts are added up; rates are shown as published, never added.
        Running totals give two observations per year: year_end_ytd (provisional) and
        subsequent_year_restatement (unverified, not a final count). The flag column gives the publisher's
        reason for an empty value."""
        return safe(
            "get_series",
            lambda: tools.get_series(
                reg, eng, condition=condition, locations=locations or [], year_start=year_start, year_end=year_end,
                measure=measure, sex=sex, age_group=age_group, race_ethnicity=race_ethnicity, source_id=source_id,
                page=page, pin=pin, fmt=fmt,
            ),
            fmt,
        )  # fmt: skip

    @paged_tool
    def get_aligned_with_gbd(
        condition: str,
        locations: list[str] | None = None,
        year_start: int | None = None,
        year_end: int | None = None,
        page: int | None = None,
        pin: str | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """The same observed rows keyed to GBD location and cause names, each with a note saying whether GBD's
        figure could be its counterpart, plus the exact IHME GBD connector calls: on a row only where GBD's figure
        could be its counterpart, else listed after the table as background, saying why. This
        server never calls GBD and never judges the two against each other."""
        return safe(
            "get_aligned_with_gbd",
            lambda: tools.get_aligned_with_gbd(
                reg, eng, condition=condition, locations=locations or [], year_start=year_start, year_end=year_end,
                page=page, pin=pin, fmt=fmt,
            ),
            fmt,
        )  # fmt: skip

    @paged_tool
    def get_rate(
        condition: str,
        year: int,
        locations: list[str] | None = None,
        year_end: int | None = None,
        source_id: str | None = None,
        sex: str | None = None,
        age_group: str | None = None,
        race_ethnicity: str | None = None,
        page: int | None = None,
        pin: str | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """How common is it here? Crude rate per 100,000 (count of cases, deaths or hospitalized patients / Census
        population) with an exact Poisson 95% interval, computed here and never age-standardised; for a source that
        publishes its own rate, percent or estimate, that figure as published, with its own interval where it has
        one. Suppressed counts stay empty, never zero; the source's own unreliable-rate rule is applied when its
        contract records one; the measure column says whether a row counts cases, deaths or hospitalized patients.
        year_end: the last year, one row per year from year. source_id: limit the answer to one source (from search_datasets) when several report the
        condition. sex (e.g. "women"), age_group (e.g. "65+") and race_ethnicity (e.g. "Hispanic"): the publisher's
        own rate, percent or estimate for that group, under its own label, where it publishes one; no group's rate
        is worked out from counts here."""
        return safe(
            "get_rate",
            lambda: analysis.get_rate(
                reg,
                eng,
                condition=condition,
                locations=locations or [],
                year=year,
                year_end=year_end,
                source_id=source_id,
                sex=sex,
                age_group=age_group,
                race_ethnicity=race_ethnicity,
                page=page,
                pin=pin,
                fmt=fmt,
            ),
            fmt,
        )

    @paged_tool
    def compare_rates(
        condition: str,
        location: str,
        year: int,
        other_location: str | None = None,
        other_year: int | None = None,
        source_id: str | None = None,
        week: int | None = None,
        group_by: str | None = None,
        group: str | None = None,
        other_group: str | None = None,
        page: int | None = None,
        pin: str | None = None,
        other_week: int | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """Is it higher here than there, now than then, or in one group than another? Rate ratio and rate
        difference with 95% intervals, between two places in one year (other_location), one place in two years
        (other_year) or two groups (group_by), from counts (cases, deaths or hospitalized patients) or from the
        publisher's own rates, percents and estimates. Intervals come from the published ones, where they exist. week: for a weekly series, the MMWR
        week to compare (default: the latest week both sides have); with other_week, that week against another. Two
        groups of a published rate: group_by (sex, age_group or race_ethnicity, or a dimension describe_dataset
        lists), group and other_group (e.g. "women" and "men"), each read as the publisher's own group, under its own
        label. Where plain words don't match (RESP-NET by race and ethnicity), give the publisher's exact label, such
        as "Black, NH". To compare one group between two places, years or weeks, give group alone with
        other_location, other_year or other_week.

        source_id: limit the answer to one source (from search_datasets) when several report the condition."""
        return safe(
            "compare_rates",
            lambda: analysis.compare_rates(
                reg, eng, condition=condition, location=location, year=year, other_location=other_location,
                other_year=other_year, source_id=source_id, week=week, group_by=group_by, group=group,
                other_group=other_group, other_week=other_week, page=page, pin=pin, fmt=fmt,
            ),
            fmt,
        )  # fmt: skip

    @paged_tool
    def get_trend(
        condition: str,
        location: str,
        year_start: int | None = None,
        year_end: int | None = None,
        include_provisional: bool = False,
        fit_on: Literal["rates", "counts"] = "rates",
        source_id: str | None = None,
        weeks: int | None = None,
        page: int | None = None,
        pin: str | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """Is it rising? Percent change per year (per week for a weekly series) with a 95% interval: a Poisson
        regression on year for counts (cases, deaths or hospitalized patients), or a least-squares line through a
        publisher's own weekly or yearly rates and estimates (percent change) and percents (percentage-point
        change), the method named in the answer. For counts: split where the case definition changed; a year still in progress is never fitted (its
        count so far is its own row); needs at least 3 usable years; fit_on "rates" (default) needs Census
        population for every year and refuses otherwise, "counts" is a trend in the counts that ignores population
        change. Rates from counts that are not incidence (C. auris screening) are fitted when asked and labelled
        so, with the clinical trend beside. weeks: for a weekly series, how many of the latest weeks to fit
        (default 8). include_provisional: for counts, kept for older calls (it adds nothing); for a publisher's own
        weekly figures, true also fits a week still in progress; a part year is never fitted.

        source_id: limit the answer to one source (from search_datasets) when several report the condition."""
        return safe(
            "get_trend",
            lambda: analysis.get_trend(
                reg, eng, condition=condition, location=location, year_start=year_start, year_end=year_end,
                include_provisional=include_provisional, fit_on=fit_on, source_id=source_id, weeks=weeks, page=page,
                pin=pin, fmt=fmt,
            ),
            fmt,
        )  # fmt: skip

    @paged_tool
    def age_adjust(
        condition: str,
        location: str,
        year: int,
        source_id: str | None = None,
        page: int | None = None,
        pin: str | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """Does age explain the difference? Rate directly standardised to the 2000 US standard population, with
        the gamma (Fay-Feuer) interval NCHS uses, when counts (cases, deaths or hospitalized patients) and
        populations exist for the same age groups.
        Where the publisher publishes its own age-adjusted rate, that figure beside its crude one, each named for
        what it is. Never comparable with GBD's age-standardised rates.

        source_id: limit the answer to one source (from search_datasets) when several report the condition."""
        return safe(
            "age_adjust",
            lambda: analysis.age_adjust(
                reg,
                eng,
                condition=condition,
                location=location,
                year=year,
                source_id=source_id,
                page=page,
                pin=pin,
                fmt=fmt,
            ),
            fmt,
        )

    @paged_tool
    def check_signal(
        condition: str,
        location: str,
        year: int,
        week: int,
        source_id: str | None = None,
        page: int | None = None,
        pin: str | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """Is this week unusual? The last 4 weeks (weekly cases, or the mean of a weekly published rate or
        percent) against the same, preceding and following 4 weeks of the past 5 years (MMWR weeks; fewer when the
        data holds fewer, and the answer says how many), in the style of CDC's historical limits for notifiable
        diseases. A signal is not an outbreak. A week with no number (the publisher's flag says why) is never
        counted as zero: for weekly cases, the 4-week totals add the weeks that have a number and name the ones
        that don't, and the signal says when the current total may be too low.

        source_id: limit the answer to one source (from search_datasets) when several report the condition."""
        return safe(
            "check_signal",
            lambda: analysis.check_signal(
                reg,
                eng,
                condition=condition,
                location=location,
                year=year,
                week=week,
                source_id=source_id,
                page=page,
                pin=pin,
                fmt=fmt,
            ),
            fmt,
        )

    @paged_tool
    def compare_publications(
        condition: str,
        year: int,
        week: int | None = None,
        locations: list[str] | None = None,
        source_id: str | None = None,
        worksheet: bool = False,
        drop_largest: list[int] | None = None,
        page: int | None = None,
        pin: str | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """Did a year's figure change when the next year's table printed it again? For a running total printed
        twice (CDC's NNDSS weekly tables: a year's cases so far in its own weekly table, and the same year to the
        same week in the next year's table), one row per reporting area at one MMWR week: both figures, their flags,
        the difference (later minus original, for two numbers only), each in plain words; fmt="json" adds a short
        code for each pairing and the publisher's column names and row keys. year: the year
        whose figure is compared, read from its own tables and the next year's (for 2023, the 2023 and 2024
        tables). week: the MMWR week to compare at (default: the latest week of that year's tables in the
        registry's copy); a week the later year doesn't have (week 53) is reported as unpaired, never matched to
        another week. Both are weekly provisional figures, neither is final, and no reason for a change is given.
        For a whole-year comparison, the publisher's finalized annual figure, where the registry holds one for that
        condition and year, is shown beside both (final_value, with its own source), never in place of either.
        worksheet=true adds a review worksheet (on page 1 of a long answer): the national row apart, the areas'
        changes and ranks, the same figures with each area left out in turn, what was kept apart, and what the data
        cannot establish. drop_largest (e.g. [1, 3]) also shows the figures without the 1 and the 3 areas with the
        largest changes. For a whole year it sets the publisher's finalized annual count beside both printings.
        fmt="json" adds review_candidates (each area's change, ranks, a summary without it, and its publisher rows in trace) and
        review_replay (the step and sources to ask again in a new session). It describes; it concludes nothing.
        The national row and the summary rows are shown separately from the areas, and the counts over the reporting
        areas say how many changed and how.

        source_id: limit the answer to one source (from search_datasets) when several report the condition."""
        return safe(
            "compare_publications",
            lambda: revisions.compare_publications(
                reg,
                eng,
                condition=condition,
                year=year,
                week=week,
                locations=locations or [],
                source_id=source_id,
                worksheet=worksheet,
                drop_largest=drop_largest or [],
                page=page,
                pin=pin,
                fmt=fmt,
            ),
            fmt,
        )

    @paged_tool
    def get_provenance(
        source_id: str,
        year: int | None = None,
        page: int | None = None,
        pin: str | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """Where a source's numbers came from: the exact URLs, when they were fetched, content hashes, how many
        rows the loaded copy holds (by flag, and its first and last period), case definitions and how to cite them."""
        return safe(
            "get_provenance",
            lambda: tools.get_provenance(
                reg, eng, source_id=source_id, year=year, page=page, pin=pin, fmt=fmt
            ),
            fmt,
        )

    @paged_tool
    def list_caveats(
        source_id: str | None = None,
        condition: str | None = None,
        page: int | None = None,
        pin: str | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """What the data can't tell you: geography traps, suppression, provisional years and what the publisher
        doesn't say about its figures."""
        return safe(
            "list_caveats",
            lambda: tools.list_caveats(
                reg, eng, source_id=source_id, condition=condition, page=page, pin=pin, fmt=fmt
            ),
            fmt,
        )

    @paged_tool
    def find_prior_work(
        condition: str | None = None,
        dataset: str | None = None,
        geography: str | None = None,
        years: str | None = None,
        conference: str | None = None,
        count_by: list[str] | None = None,
        with_text: bool = True,
        page: int | None = None,
        pin: str | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """Published case reports (from PubMed) and conference abstracts (IDWeek, SHEA Spring, APIC, ICID, CROI
        and pediatric, STI and HIV meetings), found by topic, data set used, place or years, or counted, each with
        its link and where its record came from. record_type says which each one is. The case reports held are those about infections of the
        heart, large vessels and their devices, any infection with a heart-assist device, and infections with a
        transplant, pregnancy, travel or immunosuppression; no match there doesn't mean none was published.

        Arguments: condition is a topic or word-rule tag (e.g. "C. auris"); dataset is a data set the abstract
        used (e.g. "GBD"); geography is a place; years is a year or span (e.g. "2023-2025"); conference is IDWeek,
        SHEA, APIC, ICID, CROI, stjude (St. Jude/PIDS), ipasc (pediatric antimicrobial stewardship), stihiv (STI &
        HIV World Congress), BASHH, hivglasgow or PubMed. A condition of several words is also found when a record holds all of them
        apart; those holding it as written come first. count_by (conference, year, tag) counts the abstracts instead of listing them.
        Each abstract comes with the text held for it, its authors, journal, licence and link (with_text=false
        gives the short list without the text): cite it and put its findings in your own words. A CROI abstract's
        text comes with CROI's copyright line. The answer says which
        conferences and years it searched, in full, in part or not at all, and how many abstracts matched in each,
        never presents a partial list as complete and never says "no match" for a year that isn't fully indexed;
        no match never shows that a topic is unstudied."""
        return safe(
            "find_prior_work",
            lambda: tools.find_prior_work(reg, eng, condition=condition, dataset=dataset, geography=geography,
                                          years=years, conference=conference, count_by=count_by,
                                          with_text=with_text, page=page, pin=pin, fmt=fmt),
            fmt,
        )  # fmt: skip

    @tool
    def find_unloaded_data(topic: str | None = None, limit: int = 25, fmt: Fmt = "csv") -> Out:
        """Public data that exists but isn't loaded here yet: the datasets CDC's data portal lists, a
        list of Michigan sources, and dashboards found on government health pages that aren't
        loaded. For each: what it is and who publishes it, how current it is (as the publisher says), whether it
        may be the same data as a source already loaded, whether it may hold one row per person (then it is listed
        by name and columns only, and never loaded), and an automated screen's rating, which is only a
        suggestion. topic narrows the list (e.g. "influenza hospitalizations"). None of these can
        answer a question here yet: use it to find data worth adding, or to send a researcher to the publisher's
        page. Finding a dashboard never loads it."""
        return safe(
            "find_unloaded_data",
            lambda: tools.find_unloaded_data(reg, eng, topic=topic, limit=limit, fmt=fmt),
            fmt,
        )

    @tool
    def get_publication_outlook(
        conference: str | None = None,
        design: str | None = None,
        data_sources: list[str] | None = None,
        condition: str | None = None,
        geography: str | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """How often presented abstracts at a conference (e.g. "IDWeek", "CROI") became full papers: one row per
        stage from idea to paper, each with its source, n and 95% interval, or "unknown". Base rate only: never a
        probability for this idea, never one number multiplied across stages, never a rate borrowed from another
        meeting. Without a conference it lists every conference side by side. design, data_sources, condition
        and geography are recorded but not used yet."""
        return safe(
            "get_publication_outlook",
            lambda: publication.get_publication_outlook(
                conference=conference, design=design, data_sources=data_sources, condition=condition,
                geography=geography, fmt=fmt,
            ),
            fmt,
        )  # fmt: skip

    @tool
    def choose_output_format(
        contribution: Contribution,
        data_maturity: DataMaturity,
        worked_examples: int,
        needs_methods_section: bool,
        weeks_to_deadline: int | None = None,
        conference: str | None = None,
        priorities: list[Annotated[str, Field(json_schema_extra={"enum": list(format_choice.PRIORITIES)})]]
        | None = None,
        fmt: Fmt = "csv",
    ) -> Out:
        """Which output fits this project now: conference abstract or poster, research letter or brief report,
        full original manuscript, or viewpoint or perspective.

        Answers with the format, the probability that each ranks first
        under the stated priorities, how settled that is, whether to act or discuss it with a mentor, what would
        change it, and every criterion's level with its source. A decision under stated priorities, never a
        prediction of publication and never a ranking of ideas or people. Ask the clinician for each answer:
        contribution (empirical, methods_standard, argument, case); data_maturity (idea, preliminary_counts,
        frozen_dataset, adjudicated); worked_examples (how many shown in full); needs_methods_section (true or
        false); conference (optional, e.g. IDWeek); weeks_to_deadline (weeks before that conference's deadline;
        ignored without a conference); priorities (from speed, citable_record, reach, effort, most important
        first; reach is accepted but can't be scored yet)."""
        return safe(
            "choose_output_format",
            lambda: format_choice.choose_output_format(
                contribution=contribution, data_maturity=data_maturity, worked_examples=worked_examples,
                needs_methods_section=needs_methods_section, weeks_to_deadline=weeks_to_deadline,
                conference=conference, priorities=priorities, fmt=fmt,
            ),
            fmt,
        )  # fmt: skip

    @paged_tool
    def query_sql(sql: str, page: int | None = None, pin: str | None = None, fmt: Fmt = "csv") -> Out:
        """Escape hatch for questions the other tools don't cover: one read-only SELECT over loaded sources
        (tables are named by source_id). Writes, file reads and undeclared joins are refused; results are capped.
        The SQL is DuckDB's dialect: https://duckdb.org/docs/stable/sql/introduction"""
        return safe("query_sql", lambda: tools.query_sql(eng, sql, page=page, pin=pin, fmt=fmt), fmt)

    for h in helpers.PROMPTS:
        _register_helper(mcp, h)

    return mcp


def _register_helper(mcp: MCPServer, h: helpers.Workflow) -> None:
    # Prompt arguments come from the function signature, so build one per helper with exactly its args.
    if not h.args:

        def no_args() -> str:
            return h.render()

        fn: Callable[..., str] = no_args
    else:

        def with_args(**values: str) -> str:
            return h.render(**values)

        sig_params = [
            inspect.Parameter(a, inspect.Parameter.KEYWORD_ONLY, default="", annotation=str) for a in h.args
        ]
        with_args.__signature__ = inspect.Signature(sig_params, return_annotation=str)  # type: ignore[attr-defined]
        with_args.__annotations__ = {**{a: str for a in h.args}, "return": str}
        fn = with_args
    fn.__name__ = h.prompt_name
    fn.__doc__ = h.description
    mcp.prompt(name=h.prompt_name, title=h.title, description=h.description)(fn)


def main() -> None:
    build_server().run("stdio")
