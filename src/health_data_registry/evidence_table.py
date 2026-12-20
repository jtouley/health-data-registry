"""The evidence table (#906): every number in a structured abstract traced to its source rows and calculation.

Like the study manifest (#905), the table is composed in the client's own workspace from answers the read-only
tools already give, and the server never stores one: no manuscript, patient detail or peer-review comment reaches
it. This first slice is the record and its checks; the abstract workflow that fills one comes later in #906.

A table holds:

- `results`: each figure a sentence may use, with a stable id, its unit, period, population and case definition,
  its formula, its interval and the publisher's qualifiers (such as "provisional"). A source figure names the
  source rows it was read from and carries the publisher's exact value; a calculated figure (a difference, or a
  rate with its denominator) names the results it is built from and is recomputed here from their unrounded
  values. Every result carries `shown`, the figure as the text displays it, at its declared precision;
- `claims`: each sentence of the abstract that states a number, with the results each number comes from, the
  citations, any causal explanation it offers with that explanation's own evidence, and a reviewer's sign-off.

`review` lists what doesn't hold up, each finding in a plain sentence: a shown figure that isn't its result
rounded, a number linked to the wrong result, a qualifier the sentence drops, a cause stated without evidence, a
claim with no citation. It describes missing support; it never decides whether a finding is scientifically true.
`status` keeps the checks apart from the person: "checked" means the checks found nothing, and only a reviewer's
own sign-off makes a claim "signed off". `changed` says which results and claims need review again after a source
value, definition, period or place changes, and leaves every unrelated claim alone.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Context, Decimal
from typing import Any

SCHEMA = "hdr.evidence-table"
SCHEMA_VERSION = "0.1.0"

# The rounding a table declares; a journal's own rule is the author's to choose, never assumed here.
ROUNDING = {"half_up": ROUND_HALF_UP, "half_even": ROUND_HALF_EVEN}
INTERVALS = ("publisher", "calculated", "none")
OPS = ("source", "difference", "rate")

_TOP = ("schema", "schema_version", "rounding", "results", "claims")
_RESULT = (
    "id",
    "shown",
    "precision",
    "unit",
    "period",
    "population",
    "definition",
    "formula",
    "interval",
    "qualifiers",
)
_SOURCE_ONLY = ("value", "sources")
_CLAIM = ("id", "text", "numbers", "citations")
_CLAIM_OPTIONAL = ("cause", "reviewer")
_ID = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
_DECIMAL = re.compile(r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$")
_CONTEXT = Context(prec=50)
# What `changed` compares: every field that can change a figure or what it means.
_MEANING = (*_RESULT, *_SOURCE_ONLY)


class EvidenceTableError(ValueError):
    """An evidence table this module can't check, said in plain words."""


def _fields(obj: Any, required: Sequence[str], where: str, optional: Sequence[str] = ()) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        raise EvidenceTableError(f"{where} must be an object.")
    extra = sorted(set(obj) - set(required) - set(optional))
    if extra:
        raise EvidenceTableError(f"{where} has fields this version doesn't define: {', '.join(extra)}.")
    missing = [k for k in required if k not in obj]
    if missing:
        raise EvidenceTableError(f"{where} is missing {', '.join(missing)}.")
    return obj


def _decimal(value: Any, where: str) -> Decimal:
    if not isinstance(value, str) or not _DECIMAL.match(value):
        raise EvidenceTableError(f'{where} must be a plain decimal number written as text, such as "12.5".')
    return Decimal(value)


def _refs(formula: Mapping[str, Any]) -> list[str]:
    if formula["op"] == "difference":
        return list(formula["of"])
    if formula["op"] == "rate":
        return [formula["count"], formula["population"]]
    return []


def _check_formula(result: Mapping[str, Any], where: str) -> None:
    formula = result["formula"]
    op = formula.get("op") if isinstance(formula, Mapping) else None
    if op not in OPS:
        raise EvidenceTableError(f"{where}'s formula must be one of: {', '.join(OPS)}.")
    if op == "source":
        _fields(formula, ("op",), f"{where}'s formula")
        _decimal(result.get("value"), f"{where}'s value")
        sources = result.get("sources")
        if not isinstance(sources, list) or not sources:
            raise EvidenceTableError(f"{where} must name at least one source row it was read from.")
        for i, source in enumerate(sources):
            _fields(source, ("source_id", "row", "column", "release"), f"{where}'s source {i + 1}")
        return
    if any(k in result for k in _SOURCE_ONLY):
        raise EvidenceTableError(f"{where} is calculated, so its value and source rows come from its inputs.")
    if op == "difference":
        _fields(formula, ("op", "of"), f"{where}'s formula")
        if not isinstance(formula["of"], list) or len(formula["of"]) != 2:
            raise EvidenceTableError(f"{where}'s difference must name two results, the later one first.")
    else:
        _fields(formula, ("op", "count", "population", "per"), f"{where}'s formula")
        _decimal(formula["per"], f"{where}'s rate multiplier")


def _check_interval(interval: Any, where: str) -> None:
    kind = interval.get("kind") if isinstance(interval, Mapping) else None
    if kind not in INTERVALS:
        raise EvidenceTableError(f"{where}'s interval kind must be one of: {', '.join(INTERVALS)}.")
    if kind == "none":
        _fields(interval, ("kind",), f"{where}'s interval (no bounds)")
        return
    if kind == "calculated":
        _fields(interval, ("kind", "method", "lower", "upper"), f"{where}'s interval (it needs a method)")
    else:
        _fields(interval, ("kind", "lower", "upper"), f"{where}'s interval")
    _decimal(interval["lower"], f"{where}'s lower bound")
    _decimal(interval["upper"], f"{where}'s upper bound")


def _check_results(results: Any) -> dict[str, Mapping[str, Any]]:
    if not isinstance(results, list):
        raise EvidenceTableError("results must be a list.")
    by_id: dict[str, Mapping[str, Any]] = {}
    for n, result in enumerate(results):
        where = f"result {n + 1}"
        _fields(result, _RESULT, where, _SOURCE_ONLY)
        rid = result["id"]
        if not isinstance(rid, str) or not _ID.match(rid):
            raise EvidenceTableError(f"{where}'s id must be letters, digits, dots, dashes or underscores.")
        if rid in by_id:
            raise EvidenceTableError(f"The result id {rid} is used twice.")
        by_id[rid] = result
        where = f"Result {rid}"
        if (
            isinstance(result["precision"], bool)
            or not isinstance(result["precision"], int)
            or not 0 <= result["precision"] <= 10
        ):
            raise EvidenceTableError(
                f"{where}'s precision must be a whole number of decimal places, 0 to 10."
            )
        _check_formula(result, where)
        _check_interval(result["interval"], where)
        for q in result["qualifiers"]:
            _fields(q, ("code", "phrase"), f"{where}'s qualifier")
    for rid, result in by_id.items():
        for ref in _refs(result["formula"]):
            if ref not in by_id:
                raise EvidenceTableError(f"Result {rid} is built from {ref}, which the table doesn't hold.")
    for rid in by_id:
        if rid in _inputs(by_id, rid):
            raise EvidenceTableError(f"Result {rid} is built from itself.")
    return by_id


def _inputs(by_id: Mapping[str, Mapping[str, Any]], rid: str) -> set[str]:
    """Every result `rid` is built from, directly or through other calculations."""
    seen: set[str] = set()
    stack = _refs(by_id[rid]["formula"])
    while stack:
        ref = stack.pop()
        if ref not in seen:
            seen.add(ref)
            stack.extend(_refs(by_id[ref]["formula"]))
    return seen


def _check_claims(claims: Any, by_id: Mapping[str, Mapping[str, Any]]) -> None:
    if not isinstance(claims, list):
        raise EvidenceTableError("claims must be a list.")
    ids: set[str] = set()
    for n, claim in enumerate(claims):
        _fields(claim, _CLAIM, f"claim {n + 1}", _CLAIM_OPTIONAL)
        cid = claim["id"]
        if not isinstance(cid, str) or not _ID.match(cid) or cid in ids:
            raise EvidenceTableError(
                f"claim {n + 1}'s id must be unique: letters, digits, dots, dashes, underscores."
            )
        ids.add(cid)
        for number in claim["numbers"]:
            _fields(number, ("shown", "result"), f"A number in claim {cid}")
            if number["result"] not in by_id:
                raise EvidenceTableError(
                    f"Claim {cid} cites the result {number['result']}, which the table doesn't hold."
                )
        if claim.get("cause") is not None:
            _fields(claim["cause"], ("stated", "evidence"), f"Claim {cid}'s cause")


def load(doc: Mapping[str, Any]) -> dict[str, Any]:
    """A checked copy of an evidence table, or EvidenceTableError saying in plain words what is wrong."""
    _fields(doc, _TOP, "The evidence table")
    if doc["schema"] != SCHEMA or doc["schema_version"] != SCHEMA_VERSION:
        raise EvidenceTableError(f"This is not an {SCHEMA} table at version {SCHEMA_VERSION}.")
    if doc["rounding"] not in ROUNDING:
        raise EvidenceTableError(f"rounding must be one of: {', '.join(ROUNDING)}.")
    by_id = _check_results(doc["results"])
    _check_claims(doc["claims"], by_id)
    return copy.deepcopy(dict(doc))


def recompute(table: Mapping[str, Any]) -> dict[str, Decimal]:
    """Every result's exact value: a source figure as the publisher sent it, a calculation from unrounded inputs."""
    by_id = {r["id"]: r for r in table["results"]}
    exact: dict[str, Decimal] = {}

    def value(rid: str) -> Decimal:
        if rid not in exact:
            formula = by_id[rid]["formula"]
            if formula["op"] == "source":
                exact[rid] = Decimal(by_id[rid]["value"])
            elif formula["op"] == "difference":
                exact[rid] = _CONTEXT.subtract(value(formula["of"][0]), value(formula["of"][1]))
            else:
                ratio = _CONTEXT.divide(value(formula["count"]), value(formula["population"]))
                exact[rid] = _CONTEXT.multiply(ratio, Decimal(formula["per"]))
        return exact[rid]

    for rid in by_id:
        value(rid)
    return exact


def shown(value: Decimal, precision: int, rounding: str) -> str:
    """`value` at `precision` decimal places, with thousands separators, as a sentence would show it."""
    rounded = value.quantize(Decimal(1).scaleb(-precision), rounding=ROUNDING[rounding])
    return f"{rounded:,}"


def interval_words(result: Mapping[str, Any]) -> str:
    """Whose interval a result carries, in plain words: the publisher's, one calculated here, or none."""
    interval = result["interval"]
    if interval["kind"] == "none":
        return "No interval supplied"
    if interval["kind"] == "publisher":
        return f"Interval as the publisher printed it: {interval['lower']} to {interval['upper']}"
    return f"95% interval calculated here ({interval['method']}): {interval['lower']} to {interval['upper']}"


def _qualifiers(by_id: Mapping[str, Mapping[str, Any]], rid: str) -> list[Mapping[str, str]]:
    """A result's qualifiers and those of everything it is built from: a difference of provisional counts is
    provisional too."""
    found: list[Mapping[str, str]] = []
    for ref in sorted({rid} | _inputs(by_id, rid)):
        found.extend(q for q in by_id[ref]["qualifiers"] if q not in found)
    return found


def review(table: Mapping[str, Any]) -> list[dict[str, str]]:
    """What doesn't hold up, one finding each: the result or claim id, a short code and a plain sentence."""
    by_id = {r["id"]: r for r in table["results"]}
    exact = recompute(table)
    rounding = table["rounding"]
    findings: list[dict[str, str]] = []

    def find(fid: str, code: str, message: str) -> None:
        findings.append({"id": fid, "code": code, "message": message})

    for rid, result in by_id.items():
        expected = shown(exact[rid], result["precision"], rounding)
        if result["shown"] != expected:
            find(
                rid,
                "shown_differs",
                f"Result {rid} shows {result['shown']}, but recomputed from its unrounded inputs it is {expected}.",
            )
    for claim in table["claims"]:
        cid, text = claim["id"], claim["text"]
        for number in claim["numbers"]:
            result = by_id[number["result"]]
            if number["shown"] not in text:
                find(
                    cid,
                    "number_not_in_text",
                    f"Claim {cid} links {number['shown']}, which its sentence doesn't state.",
                )
            if number["shown"] != result["shown"]:
                others = sorted(r for r, other in by_id.items() if other["shown"] == number["shown"])
                hint = f"; {', '.join(others)} shows that figure" if others else ""
                find(
                    cid,
                    "wrong_result",
                    f"Claim {cid} states {number['shown']} but links result {result['id']}, which shows "
                    f"{result['shown']}{hint}.",
                )
        stated = {q["phrase"] for n in claim["numbers"] for q in _qualifiers(by_id, n["result"])}
        for phrase in sorted(p for p in stated if p.lower() not in text.lower()):
            find(cid, "dropped_qualifier", f'Claim {cid} leaves out "{phrase}", which its figures carry.')
        if not claim["citations"]:
            find(cid, "missing_citation", f"Claim {cid} has no citation.")
        cause = claim.get("cause")
        if cause is not None and not cause["evidence"]:
            find(
                cid,
                "unsupported_cause",
                f'Claim {cid} explains the figures by "{cause["stated"]}" without evidence of its own; the '
                "numbers show what changed, not why.",
            )
    return findings


def status(table: Mapping[str, Any]) -> dict[str, str]:
    """Each claim: "incomplete" while any finding stands, else "signed off" once a reviewer has signed it, else
    "checked" (the checks found nothing, and no person has signed it yet)."""
    flagged = {f["id"] for f in review(table)}
    linked = {c["id"]: {n["result"] for n in c["numbers"]} for c in table["claims"]}
    out: dict[str, str] = {}
    for claim in table["claims"]:
        cid = claim["id"]
        if cid in flagged or linked[cid] & flagged:
            out[cid] = "incomplete"
        else:
            out[cid] = "signed off" if claim.get("reviewer") else "checked"
    return out


def changed(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, list[str]]:
    """The results and claims of `new` to review again: each result whose figure or meaning differs from `old`
    (or that is new), every result built from one, and every claim that cites any of them."""
    before = {r["id"]: r for r in old["results"]}
    by_id = {r["id"]: r for r in new["results"]}
    direct = {
        rid
        for rid, result in by_id.items()
        if rid not in before or any(result.get(k) != before[rid].get(k) for k in _MEANING)
    }
    results = {rid for rid in by_id if rid in direct or _inputs(by_id, rid) & direct}
    claims = sorted(c["id"] for c in new["claims"] if {n["result"] for n in c["numbers"]} & results)
    return {"results": sorted(results), "claims": claims}
