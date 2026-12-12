"""Our own rule-based tags for conference abstracts in the research index: fixed word rules, never a model.

The research index (CROI and the DOI-published conferences: IDWeek, SHEA Spring, APIC, ICID) tags every
abstract the same way, from its title and, where we hold it, its text. A tag is a hint for finding prior work,
not a fact about the study: a missing tag doesn't mean the topic is absent (ADR 0006: no model output is stored).

The condition, design, data-source and geography rules are the CROI adapter's (wip/croi-index), with conditions
for healthcare-associated infection and stewardship added for the infection-prevention meetings.

Rules match in any case, except the short acronyms that are everyday words in lower case ("state of the art",
"bowel prep", "a pep talk"): those are written `(?-i:...)`, so only ART, PrEP, PEP, TB and STI(s) in capitals tag an
abstract, and TB right after a number ("40 TB of data") doesn't. A line with no lower-case letter (a title set in
capitals) can't tell them apart, so these rules skip it. An abstract that writes "art" or "prep" in lower case for
the drugs loses those tags unless another rule (hiv, antiretroviral, pre-exposure prophylaxis) finds it. A fellow's
own search words still name them in any case (rules_for).
"""

from __future__ import annotations

import re

CONDITION_RULES: dict[str, tuple[str, ...]] = {
    "hiv": (r"\bhiv\b", r"\bpwh\b", r"\bplwh\b", r"antiretroviral", r"(?-i:\bART\b)"),
    "hiv_prevention": (
        r"(?-i:\bP[Rr][Ee]P\b)",
        r"pre-exposure prophylaxis",
        r"(?-i:\bPEP\b)",
        r"lenacapavir",
        r"cab-la",
    ),
    "hepatitis_b": (r"hepatitis b", r"\bhbv\b"),
    "hepatitis_c": (r"hepatitis c", r"\bhcv\b"),
    "tuberculosis": (r"tuberculosis", r"(?-i:(?:^|[^0-9\s]|[^0-9]\s)\bTB\b)", r"mycobacterium"),
    "covid19": (r"covid", r"sars-cov-2"),
    "mpox": (r"\bmpox\b", r"monkeypox"),
    "syphilis": (r"syphilis",),
    "stis": (r"gonorr", r"chlamydia", r"sexually transmitted", r"(?-i:\bSTIs?\b)"),
    "cryptococcal": (r"cryptococ",),
    "hpv": (r"\bhpv\b", r"papillomavirus", r"anal cancer", r"cervical cancer"),
    "cmv": (r"\bcmv\b", r"cytomegalovirus"),
    "influenza": (r"\binfluenza",),  # not parainfluenza
    "rsv": (r"\brsv\b", r"respiratory syncytial"),
    "measles": (r"measles",),
    "c_difficile": (r"difficile", r"\bcdi\b"),
    "mrsa": (r"\bmrsa\b", r"methicillin-resistant"),
    "candida_auris": (r"candida auris", r"\bc\.? auris\b"),
    "cre": (r"\bcre\b", r"carbapenem-resistant", r"carbapenemase"),
    "clabsi": (r"\bclabsi\b", r"central line", r"\bcabsi\b"),
    "cauti": (r"\bcauti\b", r"catheter-associated urinary"),
    "ssi": (r"\bssi\b", r"surgical site infection"),
    "pneumonia": (r"pneumonia", r"\bvap\b", r"\bnv-hap\b"),
    # Word boundaries: "antiseptic", "aseptic" and "antisepsis" are not sepsis.
    "sepsis": (r"\bsepsis\b", r"\bseptic\b", r"bacteremia", r"bloodstream infection"),
}
DESIGN_RULES: dict[str, tuple[str, ...]] = {
    "randomized_trial": (r"randomi[sz]ed", r"\brct\b", r"placebo"),
    "cohort": (r"\bcohort\b", r"prospective", r"retrospective"),
    "cross_sectional": (r"cross-sectional",),
    "case_control": (r"case-control",),
    "modelling": (r"\bmodel(l)?ing\b", r"mathematical model", r"cost-effective"),
    "qualitative": (r"qualitative", r"in-depth interview", r"focus group"),
    "systematic_review": (r"systematic review", r"meta-analys"),
    "phylogenetic": (r"phylogen", r"whole-genome sequencing", r"\bwgs\b"),
    "quality_improvement": (r"quality improvement", r"\bpdsa\b"),
    "outbreak_investigation": (r"outbreak",),
}
DATA_SOURCE_RULES: dict[str, tuple[str, ...]] = {
    "surveillance": (r"surveillance", r"\bnndss\b", r"notifiable", r"\bnhsn\b"),
    "ehr": (r"electronic health record", r"\behr\b", r"medical records"),
    "claims": (r"\bclaims\b", r"medicaid", r"medicare", r"marketscan"),
    "registry": (r"\bregistry\b",),
    "national_survey": (r"\bnhanes\b", r"\bphia\b", r"demographic and health survey", r"\bdhs\b"),
    "cohort_consortium": (
        r"na-accord",
        r"\bcnics\b",
        r"\bieDEA\b",
        r"\bmacs\b",
        r"\bwihs\b",
        r"\breprieve\b",
    ),
}
_PLACES = (
    "United States", "USA", "Canada", "Mexico", "Brazil", "Peru", "Argentina", "Colombia", "Haiti",
    "United Kingdom", "UK", "France", "Spain", "Italy", "Germany", "Netherlands", "Switzerland", "Denmark",
    "Russia", "Ukraine", "China", "India", "Thailand", "Vietnam", "Cambodia", "Indonesia", "Japan", "Australia",
    "South Africa", "Kenya", "Uganda", "Tanzania", "Zambia", "Zimbabwe", "Malawi", "Mozambique", "Botswana",
    "Eswatini", "Lesotho", "Nigeria", "Ghana", "Cameroon", "Rwanda", "Ethiopia", "Côte d'Ivoire",
    "sub-Saharan Africa", "Europe", "Latin America", "Asia", "Malaysia", "Pakistan", "Bangladesh",
)  # fmt: skip
# The places outside the United States a question or an abstract can name (read by suggest_datasets too).
PLACE_NAMES: tuple[str, ...] = _PLACES
GEOGRAPHY_RULES: dict[str, tuple[str, ...]] = {
    p.lower().replace(" ", "_").replace("'", ""): (rf"\b{re.escape(p)}\b",) for p in _PLACES
}
_CASE_SENSITIVE_PLACES = frozenset({"usa", "uk"})
# Named data sets a question about prior work can ask for ("abstracts that used GBD data"). Read at search time
# only (find_prior_work matches them in the title and held text); they are not stored as tags, so a harvest's
# stored columns don't change.
NAMED_DATA_RULES: dict[str, tuple[str, ...]] = {
    "gbd": (r"global burden of disease", r"\bgbd\b", r"\bihme\b", r"institute for health metrics"),
    "nhsn": (r"\bnhsn\b", r"national healthcare safety network"),
    "nndss": (r"\bnndss\b", r"notifiable diseases? surveillance system"),
    "who_gho": (r"global health observatory",),
    "cdc_wonder": (r"cdc wonder",),
    "nhanes": (r"\bnhanes\b", r"national health and nutrition examination"),
    "brfss": (r"\bbrfss\b", r"behavioral risk factor surveillance"),
    "marketscan": (r"marketscan",),
}
# Which stored tag column each rule set fills (None: matched at search time only).
RULE_SETS: tuple[tuple[str | None, dict[str, tuple[str, ...]]], ...] = (
    ("condition_tags", CONDITION_RULES),
    ("design_tags", DESIGN_RULES),
    ("data_source_tags", DATA_SOURCE_RULES),
    ("geography_tags", GEOGRAPHY_RULES),
    (None, NAMED_DATA_RULES),
)


_CASE_ONLY = "(?-i:"


def any_case(pattern: str) -> str:
    """A rule with each case-sensitive group `(?-i:...)` made a plain group, for matching a fellow's own search
    words in any case."""
    return pattern.replace(_CASE_ONLY, "(?:")


def _cased_lines(text: str) -> str:
    """The lines of the text with a lower-case letter: the only ones where a capitalised acronym means one."""
    return "\n".join(line for line in text.splitlines() if any(c.islower() for c in line))


def rules_for(term: str) -> list[tuple[str | None, str, tuple[str, ...], bool]]:
    """The tags a search term names: the tag it is the name of, or whose word rule matches the whole term.

    A rule that matches only part of the term never counts, so a longer term narrows the search instead of
    widening it ("Candida auris bloodstream infection" is not every sepsis abstract). When a named data set's rule
    matches (NHSN, NHANES, MarketScan), the broader kind-of-data tags whose rules also match it (surveillance,
    national_survey, claims) are dropped, so "NHSN" is not every surveillance abstract. Each is (stored tag column
    or None, tag, patterns, case_sensitive), so a search finds an abstract by its stored tag and by the same fixed
    rules read over its title and text (ADR 0006: rules, never a model)."""
    words = term.strip()
    name = words.lower().replace(" ", "_").replace("-", "_")
    out = []
    for column, rules in RULE_SETS:
        for tag, patterns in rules.items():
            sensitive = column == "geography_tags" and tag in _CASE_SENSITIVE_PLACES
            flags = 0 if sensitive else re.I
            # The search words themselves match in any case: "art" or "tb" in a question names the tag.
            if tag == name or any(re.fullmatch(any_case(p), words, flags) for p in patterns):
                out.append((column, tag, patterns, sensitive))
    if any(column is None for column, *_ in out):
        out = [t for t in out if t[0] is None or t[1] == name]
    return out


def tags(
    rules: dict[str, tuple[str, ...]], text: str, *, case_sensitive: frozenset[str] = frozenset()
) -> str:
    """Every tag whose rule matches the text, sorted and joined with '; '."""
    hits = []
    cased = _cased_lines(text)
    for tag, patterns in rules.items():
        flags = 0 if tag in case_sensitive else re.I
        if any(re.search(p, cased if _CASE_ONLY in p else text, flags) for p in patterns):
            hits.append(tag)
    return "; ".join(sorted(hits))


def tag_record(title: str, text: str | None) -> dict[str, str]:
    """The four tag columns of the research index for one abstract."""
    words = f"{title}\n{text or ''}"
    return {
        "condition_tags": tags(CONDITION_RULES, words),
        "design_tags": tags(DESIGN_RULES, words),
        "data_source_tags": tags(DATA_SOURCE_RULES, words),
        "geography_tags": tags(GEOGRAPHY_RULES, words, case_sensitive=_CASE_SENSITIVE_PLACES),
    }
