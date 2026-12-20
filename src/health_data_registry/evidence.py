"""The evidence table for one structured abstract (#906, docs/dev/evidence-table.md).

A client keeps the table beside its study manifest (#905), in its own workspace; the server stores none of it.
Each result is one number with its exact value, its shown figure, the rows it came from or the results it was
calculated from, and its qualifiers. Each claim is one sentence of the abstract with the results it rests on.

The checks recompute every calculated result from its inputs before rounding, check each shown figure rounds from
the exact value, and read each sentence for a number that isn't one of its results, a qualifier it dropped, a
result without a source row and an interpretation without evidence of its own. "Supported by the checks" never
means "signed off by a person": only a sign-off the table records for the claim's exact wording (sign_off) makes a
claim human-verified, and a problem found later still shows.

Codes are for programs; every `say` and `said` is a plain sentence for the physician.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from decimal import ROUND_HALF_UP, Decimal, DivisionByZero, InvalidOperation, localcontext
from typing import Any

CHECK_CODES: tuple[str, ...] = (
    "recompute_mismatch",
    "rounding_mismatch",
    "missing_value",
    "missing_input",
    "unknown_calculation",
    "duplicate_result",
    "unknown_result",
    "wrong_row",
    "unlinked_number",
    "qualifier_dropped",
    "unsupported_interpretation",
    "missing_citation",
)

STATUSES: tuple[str, ...] = ("supported", "incomplete", "needs_human_review", "human_verified")

# A number as a sentence writes it: 30, -3, 0.33, .45, 10,037,261. A digit inside a word (C3, H5N1) is not one; a
# minus sign (- or −) is read only where it starts the number, not as a hyphen between words ("2022-2024").
_NUMBER = re.compile(
    r"(?:(?<![\w.,\-−])[-−])?"
    r"(?:(?<![\w.])\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![\w.])\d+(?:\.\d+)?|(?<![\w.])\.\d+)"
    r"(?![\w])"
)
_CALCULATED = ("difference", "rate", "ratio")
_PRECISION = (
    34  # digits kept while recomputing: far more than any shown figure, so rounding happens only once
)


def _list(value: Any) -> list[Any]:
    """A field that should hold a list, as a list: null or a missing field is none."""
    return list(value) if isinstance(value, list | tuple) else []


def _mapping(value: Any) -> Mapping[str, Any]:
    """A field that should hold an object, as one: null or a missing field is empty."""
    return value if isinstance(value, Mapping) else {}


def _dec(text: Any) -> Decimal | None:
    if text is None:
        return None
    try:
        return Decimal(str(text).replace(",", "").replace("−", "-").strip())
    except (InvalidOperation, ValueError):
        return None


def _places_of(d: Decimal) -> int:
    exp = d.as_tuple().exponent
    return -exp if isinstance(exp, int) and exp < 0 else 0


def _round(d: Decimal, places: int) -> Decimal:
    return d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def _written(d: Decimal, like: Any = None) -> str:
    """A figure as a physician reads it: digits grouped as the shown figure groups them (10,037,261), never in
    scientific notation."""
    text = f"{d:,f}" if like is None or "," in str(like) else f"{d:f}"
    return text.replace("-", "−") if text.startswith("-") and "−" in str(like or "") else text


def _readable(exact: Decimal, places: int) -> str:
    """A recomputed figure short enough to read and long enough to show how it differs from a held value: a whole
    number in full, else to a few more places than the shown figure."""
    if exact == exact.to_integral_value():
        return _written(exact.to_integral_value(), like=",")
    return _written(_round(exact, max(places + 4, 6)).normalize(), like="")


def _by_id(table: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """The results by id; with two results under one id, the first (check_results names the duplicate)."""
    out: dict[str, Mapping[str, Any]] = {}
    for r in _list(table.get("results")):
        if isinstance(r, Mapping):
            out.setdefault(str(r.get("id")), r)
    return out


def _name(result: Mapping[str, Any]) -> str:
    return str(result.get("label") or result.get("id"))


def _shown_places(result: Mapping[str, Any]) -> int | None:
    """How many decimal places the shown figure has: the result's own `places`, else read from its display."""
    places = result.get("places")
    if isinstance(places, int) and not isinstance(places, bool) and places >= 0:
        return places
    shown = _dec(result.get("display"))
    return _places_of(shown) if shown is not None else None


def _recompute(result: Mapping[str, Any], results: Mapping[str, Mapping[str, Any]]) -> Decimal | str:
    """The exact value from the result's inputs, or the code of the reason it can't be had."""
    kind = result.get("kind")
    if kind not in _CALCULATED:
        return "unknown_calculation"
    inputs = [str(i) for i in _list(result.get("inputs"))]
    if len(inputs) != 2 or any(i not in results for i in inputs):
        return "missing_input"
    a, b = (_dec(results[i].get("value")) for i in inputs)
    if a is None or b is None:
        return "missing_input"
    with localcontext() as ctx:
        ctx.prec = _PRECISION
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


def _matches(value: Decimal, exact: Decimal, places: int | None) -> bool:
    """The stored value is the exact result, or the exact result kept to more places than the shown figure."""
    if value == exact:
        return True
    kept = _places_of(value)
    return places is not None and kept > places and _round(exact, kept) == value


def _result_problems(
    result: Mapping[str, Any], results: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, str]]:
    name = _name(result)
    rid = str(result.get("id"))
    out: list[dict[str, str]] = []
    value = _dec(result.get("value"))
    places = _shown_places(result)
    if value is None:
        out.append(
            {
                "result": rid,
                "code": "missing_value",
                "say": f"“{name}” has no value in the table. Add its full value, before rounding.",
            }
        )
    basis = value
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
        else:
            basis = exact  # the shown figure is rounded from the exact result, never from a rounded value
            if value is not None and not _matches(value, exact, places):
                out.append(
                    {
                        "result": rid,
                        "code": "recompute_mismatch",
                        "say": f"“{name}” recalculated from its inputs is {_readable(exact, places or 0)}, but "
                        f"the table holds {result.get('value')}. Keep the full value before rounding, and round "
                        "only the figure that is shown.",
                    }
                )
                return out
    if basis is None or places is None:
        return out
    rounded = _round(basis, places)
    display = result.get("display")
    shown = _dec(display)
    if shown is None:
        out.append(
            {
                "result": rid,
                "code": "rounding_mismatch",
                "say": f"“{name}” has no shown figure. Show {_written(rounded, like=',')}.",
            }
        )
    elif shown != rounded or _places_of(shown) != places:
        out.append(
            {
                "result": rid,
                "code": "rounding_mismatch",
                "say": f"“{name}” rounds to {_written(rounded, like=display)}, but it is shown as {display}. "
                "Show the rounded figure.",
            }
        )
    return out


def check_results(table: Mapping[str, Any]) -> list[dict[str, str]]:
    """Recompute every calculated result before rounding, check every shown figure rounds from the exact value,
    and name a result id used twice (only the first is read)."""
    results = _by_id(table)
    ids = Counter(str(r.get("id")) for r in _list(table.get("results")) if isinstance(r, Mapping))
    out = [
        {
            "result": rid,
            "code": "duplicate_result",
            "say": f"Two results in the table share the name {rid}, so only the first is checked. Give each its "
            "own name.",
        }
        for rid, n in ids.items()
        if n > 1
    ]
    return out + [p for r in results.values() for p in _result_problems(r, results)]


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
            todo.extend(str(i) for i in _list(results[rid].get("inputs")))
    return seen


def _allowed_numbers(
    linked: Iterable[Mapping[str, Any]], inputs: Iterable[Mapping[str, Any]]
) -> tuple[set[Decimal], set[Decimal]]:
    """The figures a sentence may state for its linked results (and for the figures they are calculated from: "33
    cases among 10,037,261 residents"), and the numbers that only name them (years, 'per 100,000', the interval's
    level). A difference may be said either way round ("3 fewer" for −3)."""
    figures: set[Decimal] = set()
    naming: set[Decimal] = set()
    for r in [*linked, *inputs]:
        for key in ("display", "value"):
            if (d := _dec(r.get(key))) is not None:
                figures.add(d)
                if r.get("kind") == "difference":
                    figures.add(abs(d))
    for r in linked:
        unc = _mapping(r.get("uncertainty"))
        if unc.get("kind") in ("publisher", "analyst"):
            for key in ("lower", "upper"):
                if (d := _dec(unc.get(key))) is not None:
                    figures.add(d)
            naming.add(_dec(unc.get("level", "95")) or Decimal(95))
        for key in ("period", "units"):
            for m in _NUMBER.finditer(str(r.get(key) or "")):
                if (d := _dec(m.group())) is not None:
                    naming.add(abs(d))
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
    named = [str(i) for i in _list(claim.get("results"))]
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
                "say": "This sentence isn't linked to any result. Link the results it rests on.",
            }
        )
    closure = [rid for rid in _closure([r for r in named if r in results], results) if rid in results]
    for rid in closure:
        r = results[rid]
        items.extend({"code": p["code"], "say": p["say"]} for p in problems.get(rid, []))
        if r.get("kind") == "source_value" and not _list(r.get("sources")):
            items.append(
                {
                    "code": "missing_citation",
                    "say": f"“{_name(r)}” doesn't name the source row it came from. Add the source and row.",
                }
            )
    figures, naming = _allowed_numbers(linked, [results[rid] for rid in closure if rid not in named])
    for m in _NUMBER.finditer(text):
        n = _dec(m.group())
        if n is None or n in figures or n in naming:
            continue
        owner = next(
            (
                r
                for rid, r in results.items()
                if rid not in closure and n in {_dec(r.get("display")), _dec(r.get("value"))}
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
    for rid in closure:  # a flag on an input carries to every figure calculated from it
        r = results[rid]
        for q in _list(r.get("qualifiers")):
            if str(q).lower() not in lowered:
                items.append(
                    {
                        "code": "qualifier_dropped",
                        "say": f"“{_name(r)}” is marked {q} by its source, and this sentence doesn't say so. "
                        f"Say it is {q}.",
                    }
                )
    if _interprets(claim) and not _list(claim.get("support")):
        if claim.get("kind") == "interpretation":
            say = (
                "This sentence explains or interprets the numbers, and the numbers alone can't show that. Cite "
                "the evidence for it, or describe only what the data show."
            )
        else:
            say = (
                "This sentence isn't marked as a statement of fact, so it is read as an interpretation. Cite the "
                "evidence for it, or mark it a fact if it only states the numbers."
            )
        items.append({"code": "unsupported_interpretation", "say": say})
    return items


def _interprets(claim: Mapping[str, Any]) -> bool:
    """Whether a claim is read as an interpretation: anything not marked a plain fact, so a claim with no kind, or a
    kind the checks don't know, needs evidence of its own and a person, never "supported" by the checks alone."""
    return claim.get("kind") != "fact"


def sign_off(claim: Mapping[str, Any]) -> str:
    """What a person's sign-off records: a fingerprint of the claim's exact wording, the results it links and the
    evidence it cites. A client stores it as the claim's `signed_off`, beside `review: human_verified`; the sign-off
    counts only while the claim still matches it."""
    signed = {
        "text": claim.get("text"),
        "results": [str(i) for i in _list(claim.get("results"))],
        "support": [str(s) for s in _list(claim.get("support"))],
        "kind": claim.get("kind"),
    }
    data = json.dumps(signed, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _signed(claim: Mapping[str, Any]) -> bool | None:
    """Whether a recorded sign-off still holds: True, False for an earlier wording, None when there is none."""
    if claim.get("review") != "human_verified":
        return None
    return claim.get("signed_off") == sign_off(claim)


def _said(status: str, count: int, stale: bool) -> str:
    earlier = "A person signed off an earlier wording of this sentence, so that sign-off no longer counts. "
    if status == "incomplete":
        found = "1 problem" if count == 1 else f"{count} problems"
        return f"The checks found {found} to fix before this sentence can be used."
    if status == "needs_human_review":
        return (earlier if stale else "") + (
            "The checks found nothing to fix, but this sentence interprets the numbers: a person needs to read the "
            "evidence it cites and sign it off."
        )
    if status == "human_verified":
        return "A person has signed off this sentence, and the checks have found nothing to fix since."
    return (earlier if stale else "") + (
        "Every number in this sentence matches a result it is linked to, and the checks found nothing to fix. "
        "It still needs a person's sign-off."
    )


def review(table: Mapping[str, Any]) -> dict[str, Any]:
    """The review checklist: per claim, its status, each item to fix and one plain sentence."""
    results = _by_id(table)
    problems: dict[str, list[dict[str, str]]] = {}
    for p in check_results(table):
        problems.setdefault(p["result"], []).append(p)
    claims = []
    for claim in _list(table.get("claims")):
        if not isinstance(claim, Mapping):
            continue
        items = _claim_items(claim, results, problems)
        signed = _signed(claim)
        if items:
            status = "incomplete"
        elif signed:
            status = "human_verified"
        elif _interprets(claim):
            status = "needs_human_review"
        else:
            status = "supported"
        claims.append(
            {
                "id": claim.get("id"),
                "status": status,
                "items": items,
                "said": _said(status, len(items), stale=signed is False),
            }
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
            if rid not in changed and changed & {str(i) for i in _list(r.get("inputs"))}
        }
        grew = bool(dependents)
        changed |= dependents
    old_claims = {str(c.get("id")): c for c in _list(before.get("claims")) if isinstance(c, Mapping)}
    claims = [
        str(c.get("id"))
        for c in _list(after.get("claims"))
        if isinstance(c, Mapping)
        and (old_claims.get(str(c.get("id"))) != c or changed & {str(i) for i in _list(c.get("results"))})
    ]
    return {"results": sorted(changed), "claims": claims}


def uncertainty_words(result: Mapping[str, Any]) -> str:
    """Whose interval it is, in plain words: published by the source, calculated here, or none."""
    unc = _mapping(result.get("uncertainty"))
    kind = unc.get("kind")
    level = unc.get("level", "95")
    if kind not in ("publisher", "analyst"):
        return "no interval was supplied"
    whose = (
        "published by the source"
        if kind == "publisher"
        else "calculated here" + (f" ({unc['method']})" if unc.get("method") else "")
    )
    if unc.get("lower") is None or unc.get("upper") is None:
        return f"a {level}% interval {whose}, with no bounds in the table"
    return f"{level}% interval {whose}: {unc['lower']} to {unc['upper']}"
