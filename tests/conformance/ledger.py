"""Write known_failures.KNOWN from a JUnit report of a conformance run on main: `python -m tests.conformance.ledger
<report.xml> [<stdio report.xml>]` prints the dict to paste. Each failure goes to the fix builder whose area it is,
by the case kind and what the failure says; review the result before committing it."""

from __future__ import annotations

import re
import sys

from defusedxml import ElementTree as ET

OWNERS = {
    "dimension": "wt-fix-rows",
    "metric": "wt-fix-rows",
    "measure": "wt-fix-rows",
    "flag": "wt-fix-rows",
    "footnote": "wt-fix-rows",
    "provisional": "wt-fix-provisional",
    "alias": "wt-fix-conditions",
    "national": "wt-fix-places",
    "place_level": "wt-fix-places",
}


def owner(case_id: str, message: str) -> str:
    kind = case_id.split("[", 1)[0]
    if kind == "national" and ":get_rate:" in case_id:
        return "wt-fix-analysis"
    if kind != "analysis":
        return OWNERS[kind]
    if "about another source" in message:
        return "wt-fix-analysis"
    if "offers back the label" in message and "no loaded source" not in message.lower():
        return "wt-fix-routing"
    if "(population)" in message:
        return "wt-fix-routing"  # a population is no disease: the refusal's wording, not a method, is wrong
    if "a count by place and year" in message:
        return "wt-fix-analysis"
    return "wt-fix-weekly"


def failures(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for tc in ET.parse(path).getroot().iter("testcase"):
        bad = tc.find("failure")
        if bad is None:
            continue
        m = re.search(r"\[(.*)\]$", tc.get("name", ""))
        if m:  # pytest writes a non-ASCII character of an id as \uXXXX
            case_id = re.sub(r"\\u([0-9a-fA-F]{4})", lambda u: chr(int(u.group(1), 16)), m.group(1))
            out[case_id] = (bad.get("message") or "") + (bad.text or "")
    return out


def main() -> None:
    entries = {k: owner(k, v) for k, v in failures(sys.argv[1]).items()}
    if len(sys.argv) > 2:
        entries |= {f"stdio:{k}": owner(k, v) for k, v in failures(sys.argv[2]).items()}
    print("KNOWN: dict[str, str] = {")
    for k in sorted(entries):
        print(f"    {k!r}: {entries[k]!r},")
    print("}")


if __name__ == "__main__":
    main()
