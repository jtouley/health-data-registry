"""Nothing a doctor or their assistant sees casts doubt on the tool (the maintainer's decision of 25 Dec 2026): no
answer, tool description, server instruction, helper, plugin or kit text, README, docs/tools.md or page on the site says a source is
unreviewed, untested or unconfirmed. Facts about the data (suppression, gaps, what the publisher doesn't say) stay.
Review and test status live in maintainer views only (validate, readiness, the control plane)."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from health_data_registry import analysis, format_choice, publication, tools
from health_data_registry.query import Engine
from health_data_registry.server import INSTRUCTIONS, build_server
from tests import source_cdc_abcs_group_a_strep_helpers as gas
from tests.breakdown_helpers import REG, _engine

ROOT = Path(__file__).resolve().parents[1]

DOUBT = re.compile(
    r"not yet (been )?(reviewed|confirmed)|unreviewed|\bnot reviewed|hasn't (yet )?(passed|checked)|"
    r"maintainer's decision|maintainer's declaration|contract records no|contract doesn't yet|warn until|\(ADR \d|see openQuestions|the open question|not yet in the|unconfirmed by|we have not|we haven't|not yet checked|not been checked|Review status|maintainer confirms|wait[s]? for a maintainer|test questions|not passed yet|reviewed contract|is not known here|awaiting (the )?maintainer|awaits maintainer|until a maintainer|"
    r"maintainer('s)? (review\b|hasn't)|pending (a |maintainer |)review|\b(is|still) a draft\b|"
    r"\bdraft (contract|choice|rubric)|reviewed by (a|the) maintainer",
    re.IGNORECASE,
)


def _found(where: str, text: str) -> list[str]:
    return [f"{where}: ...{text[max(0, m.start() - 80) : m.end() + 40]!r}" for m in DOUBT.finditer(text)]


def _said(out: object) -> str:
    out = out.render("json") if isinstance(out, tools.Result) else out
    return out if isinstance(out, str) else json.dumps(out, default=str)


def test_no_tool_answer_about_any_source_casts_doubt_on_the_tool(tmp_path: Path) -> None:
    eng = Engine(registry=REG, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    bad = _found("list_sources", _said(tools.list_sources(REG, eng)))
    bad += _found("list_caveats", _said(tools.list_caveats(REG, eng, fmt="json")))
    for ds in REG:
        for fmt in ("json", "csv"):
            bad += _found(ds.id, _said(tools.describe_dataset(REG, ds.id, eng, fmt=fmt)))
    bad += _found("outlook", _said(publication.get_publication_outlook(conference="IDWeek")))
    bad += _found("format", _said(format_choice.choose_output_format("new_data", "analysed", 0, "yes")))
    assert not bad, "\n".join(bad[:40])


def test_no_description_helper_or_doc_casts_doubt_on_the_tool(tmp_path: Path) -> None:
    eng = Engine(registry=REG, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    bad = _found("instructions", INSTRUCTIONS)
    for t in asyncio.run(build_server(REG, eng).list_tools()):
        bad += _found(t.name, f"{t.description} {json.dumps(t.input_schema)}")
    files = [ROOT / "README.md", ROOT / "docs/tools.md", ROOT / "docs/helpers.md", ROOT / "docs/setup.md"]
    files += [ROOT / "docs/data-conventions.md"]
    files += [ROOT / "docs/site.yaml", *(ROOT / "site").glob("*.html")]
    for folder in ("plugin", "template"):
        files += [p for p in (ROOT / folder).rglob("*") if p.is_file() and p.suffix in {".md", ".json"}]
    for p in files:
        bad += _found(str(p.relative_to(ROOT)), p.read_text(encoding="utf-8"))
    assert not bad, "\n".join(bad[:40])


def test_no_text_an_answer_can_quote_from_the_registry_files_casts_doubt() -> None:
    """Every contract, catalog and semantic-model text a tool can quote, as loaded (data answers quote metric and
    measure descriptions, units and case definitions, which an empty lake never reaches)."""
    pointer = re.compile(r"open ?[Qq]uestion|not yet in the contract|not confirmed")
    bad: list[str] = []
    for ds in REG:
        texts = [ds.semantic.model_dump_json(), ds.entry.model_dump_json(exclude={"source"})]
        texts += [f"{c.description} {c.unit} {c.meaning} {c.flag_codes}" for c in ds.contract.columns]
        texts += [
            f"{ds.contract.rate_denominator} {ds.contract.unreliable_rule} {ds.contract.geography_basis}"
        ]
        for text in texts:
            bad += _found(ds.id, text)
            bad += [
                f"{ds.id}: {text[max(0, m.start() - 90) : m.end() + 20]!r}" for m in pointer.finditer(text)
            ]
    assert not bad, "\n".join(sorted(set(bad))[:60])


def test_no_data_answer_casts_doubt_on_the_tool(tmp_path: Path) -> None:
    """Real models over synthetic records: series rows, a trend across years and the notes beside them."""
    eng = _engine(tmp_path, {gas.DS: gas.RECORDS})
    ask: dict[str, Any] = {"condition": gas.BUG, "source_id": gas.DS, "fmt": "json"}
    outs = [
        tools.get_series(REG, eng, **ask),
        tools.get_aligned_with_gbd(REG, eng, condition=gas.BUG, locations=[], fmt="json"),
        analysis.get_rate(REG, eng, year=2022, **ask),
        analysis.get_trend(REG, eng, location="ABCs surveillance areas", **ask),
    ]
    bad = [line for out in outs for line in _found("answer", _said(out))]
    assert not bad, "\n".join(bad[:30])
