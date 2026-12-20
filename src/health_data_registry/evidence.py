"""The evidence table for one structured abstract (#906, docs/dev/evidence-table.md).

A client keeps the table beside its study manifest (#905), in its own workspace; the server stores none of it.
Each result is one number with its exact value, its shown figure, the rows it came from or the results it was
calculated from, and its qualifiers. Each claim is one sentence of the abstract with the results it rests on.

The checks recompute every calculated result from its inputs before rounding, check each shown figure rounds from
its value, and read each sentence for a number that isn't one of its results, a qualifier it dropped, a result
without a source row and an interpretation without evidence of its own. "Supported by the checks" never means
"checked by a person": only a sign-off the table records makes a claim human-verified, and a problem found later
still shows.

Codes are for programs; every `say` and `said` is a plain sentence for the physician.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from decimal import ROUND_HALF_UP, Decimal, DivisionByZero, InvalidOperation, localcontext
from typing import Any

CHECK_CODES: tuple[str, ...] = (
    "recompute_mismatch",
    "rounding_mismatch",
    "missing_input",
    "unknown_calculation",
    "unknown_result",
    "wrong_row",
    "unlinked_number",
    "qualifier_dropped",
    "unsupported_interpretation",
    "missing_citation",
)

STATUSES: tuple[str, ...] = ("supported", "incomplete", "needs_human_review", "human_verified")

# A number as a sentence writes it: 30, 0.33, 10,037,261. A digit inside a word (C3, H5N1) is not one.
_NUMBER = re.compile(r"(?<![\w.,])\d{1,3}(?:,\d{3})+(?:\.\d+)?(?![\w])|(?<![\w.,])\d+(?:\.\d+)?(?![\w])")
_CALCULATED = ("difference", "rate", "ratio")


def _dec(text: Any) -> Decimal | None:
    try:
        return Decimal(str(text).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


def _places_of(d: Decimal) -> int:
    exp = d.as_tuple().exponent
    return -exp if isinstance(exp, int) and exp < 0 else 0


def _round(d: Decimal, places: int) -> Decimal:
    return d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def _short(d: Decimal) -> str:
    """A recomputed figure short enough to read, to six significant digits."""
    return f"{d:.6g}"


def _by_id(table: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    return {str(r.get("id")): r for r in table.get("results", []) if isinstance(r, Mapping)}


def _name(result: Mapping[str, Any]) -> str:
    return str(result.get("label") or result.get("id"))


def _recompute(result: Mapping[str, Any], results: Mapping[str, Mapping[str, Any]]) -> Decimal | str:
    """The exact value from the result's inputs, or the code of the reason it can't be had."""
    kind = result.get("kind")
    if kind not in _CALCULATED:
        return "unknown_calculation"
    inputs = [str(i) for i in result.get("inputs", [])]
    if len(inputs) != 2 or any(i not in results for i in inputs):
        return "missing_input"
    a, b = (_dec(results[i].get("value")) for i in inputs)
    if a is None or b is None:
        return "missing_input"
    with localcontext() as ctx:
        ctx.prec = 34
        if kind == "difference":
            return a - b
        try:
            quotient = a / b
        except (DivisionByZero, InvalidOperation):
            return "missing_input"
        if kind == "ratio":
            return quotient
        per = _dec(result.get("per"))
        return quotient * per if per is not None else "missing_input"


def _result_problems(
    result: Mapping[str, Any], results: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, str]]:
    name = _name(result)
    rid = str(result.get("id"))
    out: list[dict[str, str]] = []
    value = _dec(result.get("value"))
    places = result.get("places")
    if result.get("kind") != "source_value":
        exact = _recompute(result, results)
        if isinstance(exact, str):
            say = {
                "missing_input": f"“{name}” can't be recalculated: one of the figures it is calculated from is "
                "missing from the table. Add it, or link the result it came from.",
                "unknown_calculation": f"“{name}” can't be recalculated here: only differences, ratios and rates "
                "are. A person needs to check this calculation.",
            }[exact]
            out.append({"result": rid, "code": exact, "say": say})
        elif value is None or not _matches(value, exact, places):
            held = result.get("value")
            out.append(
                {
                    "result": rid,
                    "code": "recompute_mismatch",
                    "say": f"“{name}” recalculated from its inputs is {_short(exact)}, but the table holds {held}. "
                    "Keep the full value before rounding, and round only the figure that is shown.",
                }
            )
            return out
    if value is not None and isinstance(places, int) and places >= 0:
        shown = _dec(result.get("display"))
        if shown is None or shown != _round(value, places) or _places_of(shown) != places:
            out.append(
                {
                    "result": rid,
                    "code": "rounding_mismatch",
                    "say": f"“{name}” is {result.get('value')}, which rounds to {_round(value, places)}, but it is "
                    f"shown as {result.get('display')}. Show the rounded figure.",
                }
            )
    return out


def _matches(value: Decimal, exact: Decimal, places: Any) -> bool:
    """The stored value is the exact result, or the exact result kept to more places than the shown figure."""
    if value == exact:
        return True
    kept = _places_of(value)
    shown = places if isinstance(places, int) else 0
    return kept > shown and _round(exact, kept) == value


def check_results(table: Mapping[str, Any]) -> list[dict[str, str]]:
    """Recompute every calculated result before rounding and check every shown figure rounds from its value."""
    results = _by_id(table)
    return [p for r in results.values() for p in _result_problems(r, results)]


def _closure(ids: Iterable[str], results: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """The results named and everything they were calculated from, in first-seen order."""
    seen: list[str] = []
    todo = list(ids)
    while todo:
        rid = todo.pop(0)
        if rid in seen:
            continue
        seen.append(rid)
        if rid in results:
            todo.extend(str(i) for i in results[rid].get("inputs", []))
    return seen


def _allowed_numbers(linked: Iterable[Mapping[str, Any]]) -> tuple[set[Decimal], set[Decimal]]:
    """The figures a sentence may state for its linked results, and the numbers that only name them (years,
    'per 100,000', the interval's level)."""
    figures: set[Decimal] = set()
    naming: set[Decimal] = set()
    for r in linked:
        for key in ("display", "value"):
            if (d := _dec(r.get(key))) is not None:
                figures.add(d)
        unc = r.get("uncertainty") or {}
        if unc.get("kind") in ("publisher", "analyst"):
            for key in ("lower", "upper"):
                if (d := _dec(unc.get(key))) is not None:
                    figures.add(d)
            naming.add(_dec(unc.get("level", "95")) or Decimal(95))
        for key in ("period", "units"):
            for m in _NUMBER.finditer(str(r.get(key) or "")):
                if (d := _dec(m.group())) is not None:
                    naming.add(d)
        if (d := _dec(r.get("per"))) is not None:
            naming.add(d)
    return figures, naming


def _claim_items(
    claim: Mapping[str, Any],
    results: Mapping[str, Mapping[str, Any]],
    problems: Mapping[str, list[dict[str, str]]],
) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    text = str(claim.get("text") or "")
    named = [str(i) for i in claim.get("results", [])]
    for rid in named:
        if rid not in results:
            items.append(
                {
                    "code": "unknown_result",
                    "say": f"This sentence points to a result the table doesn't hold ({rid}). Add the result or "
                    "correct the link.",
                }
            )
    linked = [results[i] for i in named if i in results]
    if not linked:
        items.append(
            {
                "code": "missing_citation",
                "say": "This sentence isn't linked to any result. Link the results its numbers come from.",
            }
        )
    for rid in _closure([r for r in named if r in results], results):
        r = results.get(rid)
        if r is None:
            continue
        items.extend({"code": p["code"], "say": p["say"]} for p in problems.get(rid, []))
        if r.get("kind") == "source_value" and not r.get("sources"):
            items.append(
                {
                    "code": "missing_citation",
                    "say": f"“{_name(r)}” doesn't name the source row it came from. Add the source and row.",
                }
            )
    figures, naming = _allowed_numbers(linked)
    for m in _NUMBER.finditer(text):
        n = _dec(m.group())
        if n is None or n in figures or n in naming:
            continue
        owner = next(
            (
                r
                for rid, r in results.items()
                if rid not in named and n in {_dec(r.get("display")), _dec(r.get("value"))}
            ),
            None,
        )
        if owner is not None:
            items.append(
                {
                    "code": "wrong_row",
                    "say": f"{m.group()} is the figure for “{_name(owner)}”, not for a result this sentence is "
                    "linked to. Correct the number or the link.",
                }
            )
        else:
            items.append(
                {
                    "code": "unlinked_number",
                    "say": f"{m.group()} doesn't match any result this sentence is linked to. Link the result it "
                    "comes from, or correct the number.",
                }
            )
    lowered = text.lower()
    for r in linked:
        for q in r.get("qualifiers", []):
            if str(q).lower() not in lowered:
                items.append(
                    {
                        "code": "qualifier_dropped",
                        "say": f"“{_name(r)}” is marked {q} by its source, and this sentence doesn't say so. "
                        f"Say it is {q}.",
                    }
                )
    if _interprets(claim) and not claim.get("support"):
        items.append(
            {
                "code": "unsupported_interpretation",
                "say": "This sentence explains or interprets the numbers, and the numbers alone can't show that. "
                "Cite the evidence for it, or describe only what the data show.",
            }
        )
    return items


def _interprets(claim: Mapping[str, Any]) -> bool:
    """Whether a claim is read as an interpretation: anything not marked a plain fact, so a claim with no kind, or a
    kind the checks don't know, needs evidence of its own and a person, never "supported" by the checks alone."""
    return claim.get("kind") != "fact"


def _said(status: str, count: int) -> str:
    if status == "incomplete":
        return f"The checks found {count} thing{'s' if count != 1 else ''} to fix before this sentence can be used."
    if status == "needs_human_review":
        return (
            "The checks found nothing to fix, but this sentence interprets the numbers: a person needs to read the "
            "evidence it cites and sign it off."
        )
    if status == "human_verified":
        return "A person has checked this sentence, and the checks have found nothing to fix since."
    return (
        "Every number in this sentence matches a result it is linked to, and the checks found nothing to fix. "
        "It still needs a person to check it."
    )


def review(table: Mapping[str, Any]) -> dict[str, Any]:
    """The review checklist: per claim, its status, each item to fix and one plain sentence."""
    results = _by_id(table)
    problems: dict[str, list[dict[str, str]]] = {}
    for p in check_results(table):
        problems.setdefault(p["result"], []).append(p)
    claims = []
    for claim in table.get("claims", []):
        if not isinstance(claim, Mapping):
            continue
        items = _claim_items(claim, results, problems)
        if items:
            status = "incomplete"
        elif claim.get("review") == "human_verified":
            status = "human_verified"
        elif _interprets(claim):
            status = "needs_human_review"
        else:
            status = "supported"
        claims.append(
            {"id": claim.get("id"), "status": status, "items": items, "said": _said(status, len(items))}
        )
    return {"claims": claims}


def affected(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, list[str]]:
    """What to review again after a change: the results that changed, every result calculated from them, and every
    claim that rests on any of those or whose own text or links changed."""
    old, new = _by_id(before), _by_id(after)
    changed = {rid for rid in old.keys() | new.keys() if old.get(rid) != new.get(rid)}
    grew = True
    while grew:
        dependents = {
            rid
            for rid, r in new.items()
            if rid not in changed and changed & {str(i) for i in r.get("inputs", [])}
        }
        grew = bool(dependents)
        changed |= dependents
    old_claims = {str(c.get("id")): c for c in before.get("claims", []) if isinstance(c, Mapping)}
    claims = [
        str(c.get("id"))
        for c in after.get("claims", [])
        if isinstance(c, Mapping)
        and (old_claims.get(str(c.get("id"))) != c or changed & {str(i) for i in c.get("results", [])})
    ]
    return {"results": sorted(changed), "claims": claims}


def uncertainty_words(result: Mapping[str, Any]) -> str:
    """Whose interval it is, in plain words: published by the source, calculated here, or none."""
    unc = result.get("uncertainty") or {}
    kind = unc.get("kind")
    level = unc.get("level", "95")
    span = f"{unc.get('lower')} to {unc.get('upper')}"
    if kind == "publisher":
        return f"{level}% interval published by the source: {span}"
    if kind == "analyst":
        method = f" ({unc['method']})" if unc.get("method") else ""
        return f"{level}% interval calculated here{method}: {span}"
    return "no interval was supplied"
