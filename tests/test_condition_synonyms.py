"""Matching a physician's words to each source's own condition labels (MCP test of 2 Dec 2026).

Every case below is a question from the MCP test reports (scratchpad mcp-test-dev, -hai, -nndss), asked of the real
registry: synonyms come only from the semantic models' condition_synonyms, each with the publisher's own page, and
misspellings are only offered back, never read. Synthetic data only; no lake is needed to resolve words to labels.
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools, transform_gen
from health_data_registry.registry import Registry, RegistryError, load_registry, norm_label, spelling_key
from tests.conftest import CATALOG, SEMANTIC, write_registry

ROOT = Path(__file__).resolve().parents[1]


def labels(catalogue: Registry, words: str) -> set[tuple[str, str]]:
    return {(ds.id, s.condition) for ds, s in tools.series_for(catalogue, words)}


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict)
    return out


# ------------------------------------------------------------------------------- the reports' questions


MEASLES = {("cdc_nndss_weekly", "Measles, Imported"), ("cdc_nndss_weekly", "Measles, Indigenous")}


def test_rubeola_is_measles_and_never_rubella(catalogue: Registry) -> None:
    """DEV q27: 'rubeola' was offered Rubella. A correctly spelt declared synonym reads as its own disease only."""
    got = labels(catalogue, "rubeola")
    assert {x for x in got if x[0] == "cdc_nndss_weekly"} == MEASLES
    assert not any("rubella" in label.lower() for _, label in got)
    assert catalogue.conditions.exact("cdc_nndss_weekly", "Rubeola")[0] == [
        "Measles, Imported",
        "Measles, Indigenous",
    ]


def test_an_ambiguous_misspelling_lists_both_diseases_and_reads_neither(catalogue: Registry) -> None:
    """'rubeolla' is one edit from rubeola (measles) and two from rubella: both are offered, nothing is read."""
    assert tools.series_for(catalogue, "rubeolla") == []
    out = _json(tools.unknown_condition(catalogue, "rubeolla", "json"))
    assert {"Rubella", "Measles, Imported", "Measles, Indigenous"} <= set(out["did_you_mean"])


@pytest.mark.parametrize(
    ("asked", "expected"),
    [
        ("Legionnaires disease", {("cdc_nndss_weekly", "Legionellosis")}),  # DEV q3
        ("Legionnaires' disease", {("cdc_nndss_weekly", "Legionellosis")}),
        ("Shigella", {("cdc_nndss_weekly", "Shigellosis")}),  # DEV q7
        (
            "influenza pediatric deaths",
            {("cdc_nndss_weekly", "Influenza-associated pediatric mortality")},
        ),  # q4
        (
            "primary and secondary syphilis",
            {("cdc_nndss_weekly", "Syphilis, Primary and secondary")},
        ),  # NNDSS F5
        ("whooping cough", {("cdc_nndss_weekly", "Pertussis")}),
        ("TB", {("cdc_nndss_weekly", "Tuberculosis")}),
    ],
)
def test_everyday_names_reach_cdc_labels(
    catalogue: Registry, asked: str, expected: set[tuple[str, str]]
) -> None:
    got = {x for x in labels(catalogue, asked) if x[0] == "cdc_nndss_weekly"}
    assert got == expected


def test_influenza_pediatric_deaths_never_offers_covid(catalogue: Registry) -> None:
    """DEV q4: the first nearest served was COVID-19 pediatric mortality."""
    assert not any("COVID" in label for _, label in labels(catalogue, "influenza pediatric deaths"))


def test_hai_abbreviations_reach_every_source_that_publishes_them(catalogue: Registry) -> None:
    """HAI report #15: 'CRE' reached MuGSI only, never NHSN's 'Carbapenem-resistant Enterobacterales'."""
    nhsn = catalogue.get("cdc_nhsn_ar_hai")
    assert "Carbapenem-resistant Enterobacterales" in tools.catalogued_labels(catalogue, nhsn, "CRE")
    assert {ds.id for ds, _ in tools.series_for(catalogue, "CRE")} >= {"cdc_nhsn_ar_hai", "cdc_haicviz_mugsi"}
    assert tools.catalogued_labels(catalogue, nhsn, "MRSA") == ["Methicillin-resistant Staphylococcus aureus"]
    assert tools.catalogued_labels(catalogue, nhsn, "VRE") == [
        "Vancomycin-resistant Enterococcus faecalis",
        "Vancomycin-resistant Enterococcus faecium",
    ]
    for words in ("C. diff", "CDI", "c diff"):
        assert {ds.id for ds, _ in tools.series_for(catalogue, words)} == {"cdc_haicviz_cdi"}, words


@pytest.mark.parametrize(
    ("asked", "offered"),
    [
        ("chlamidya", ["Chlamydia", "Chlamydia trachomatis infection"]),  # DEV q19 (NNDSS, STI Surveillance)
        # DEV q12; WHO's DTP3 coverage is one indicator whose name holds the word, offered after the disease.
        (
            "pertusis",
            [
                "Pertussis",
                "Diphtheria tetanus toxoid and pertussis third-dose  (DTP3) immunization coverage among 1-year-olds (%) (WUENIC)",
            ],
        ),
        # DEV q22; NNDSS's annual Table 2 prints its label with CDC's footnote mark, kept as published.
        (
            "gonorhea",
            [
                "Gonorrhea",
                "Gonorrhea‡",
                "Antimicrobial resistance or decreased susceptibiity (DS/R) to antimicrobials testing  in Neisseria gonorrhoea isolates (WHO-GASP) (number)",
                "Antimicrobial resistance or decreased susceptibiity (DS/R) to antimicrobials in Neisseria gonorrhoea isolates (WHO-GASP) (proportion)",
            ],
        ),
    ],
)
def test_a_misspelling_is_offered_back(catalogue: Registry, asked: str, offered: list[str]) -> None:
    assert tools.series_for(catalogue, asked) == []
    assert _json(tools.unknown_condition(catalogue, asked, "json"))["did_you_mean"] == offered


def test_several_matching_labels_are_all_listed(catalogue: Registry) -> None:
    """DEV q26: 'meningococal' was offered Serogroup B only, a fraction of the cases. Every label is listed."""
    out = _json(tools.unknown_condition(catalogue, "meningococal disease", "json"))
    both = ("cdc_nndss_weekly", "cdc_nndss_weekly_2014_2021")  # the two spell them differently
    labels = [x for source in both for x in catalogue.get(source).condition_labels]
    named = set(filter(lambda x: x.startswith("Meningococcal disease"), labels))
    assert set(out["did_you_mean"]) == named and len(out["did_you_mean"]) == len(named)


def test_did_you_mean_never_repeats_the_words_asked(catalogue: Registry) -> None:
    """hepvax #22 and resp #6: 'Did you mean: MMR' for 'MMR'."""
    for words in ("MMR", "Influenza hospitalisations"):
        out = _json(tools.unknown_condition(catalogue, words, "json", "case counts"))
        assert all(norm_label(x) != norm_label(words) for x in out.get("did_you_mean", []))


# ------------------------------------------------------------- no misspelling lands on another disease


def _variants(word: str) -> list[str]:
    """A dropped letter and a swapped pair, each in the middle of the word."""
    mid = len(word) // 2
    return [word[:mid] + word[mid + 1 :], word[: mid - 1] + word[mid] + word[mid - 1] + word[mid + 1 :]]


def test_no_misspelling_of_any_label_or_synonym_reads_another_disease(catalogue: Registry) -> None:
    """Over every condition label of every source and every declared synonym: a word misspelt by one edit never
    resolves to a label on its own, and is offered back with the labels the correct spelling names, so a fuzzy
    match can't land on a different disease than the label or declared synonym does."""
    matching = next(iter(catalogue)).matching
    known = {
        w
        for ds in catalogue
        for x in [*ds.condition_labels, *(s.synonym for s in ds.semantic.condition_synonyms)]
        for w in norm_label(x).split()
    }
    checked = 0
    for ds in catalogue:
        for name in [*ds.condition_labels, *(s.synonym for s in ds.semantic.condition_synonyms)]:
            right = set(tools.catalogued_labels(catalogue, ds, name))
            assert right, (ds.id, name)
            words = norm_label(name).split()
            for i, word in enumerate(words):
                if matching.max_edits(word) == 0 or word in matching.general:
                    continue
                for variant in _variants(word):
                    if variant in known or matching.max_edits(variant) == 0:
                        continue  # another real word names something else; a short word is never corrected
                    asked = " ".join([*words[:i], variant, *words[i + 1 :]])
                    got = set(tools.catalogued_labels(catalogue, ds, asked))
                    assert got <= right, (ds.id, name, asked, got)
                    if not got:
                        offered = set(tools.near_spellings(catalogue, asked))
                        assert right <= offered, (ds.id, name, asked)
                    checked += 1
    assert checked > 500


# ------------------------------------------------------------------------------- declarations, strictly


SYN = """\
condition_synonyms:
  - synonym: "{synonym}"
    labels: [{labels}]
    kind: other_name
    source: "{source}"
    quote: "toy codebook p.2 (synthetic)"
    note: "Another name (synthetic)."
"""
VOCAB = """\
conditions:
  dimension: condition
  source: "toy codebook (synthetic)"
  labels: [Legionellosis, Syphilis, Tularemia]
"""


def _toy(
    tmp: Path, synonym: str = "rabbit fever", labels: str = "Tularemia", source: str = "https://x.test/cb"
) -> Registry:
    catalog = CATALOG.replace("contract: contracts/", textwrap.dedent(VOCAB) + "contract: contracts/")
    semantic = SEMANTIC + SYN.format(synonym=synonym, labels=labels, source=source)
    return load_registry(write_registry(tmp / "r", catalog=catalog, semantic=semantic))


def test_a_declared_synonym_reads_as_its_labels(tmp_path: Path) -> None:
    dim = _toy(tmp_path).conditions
    assert dim.exact("toy_cases", "Rabbit  fever")[0] == ["Tularemia"]
    assert dim.exact("toy_cases", "rabbit")[0] == []
    assert dim.exact("toy_cases", "Tularemia") == (["Tularemia"], None)


@pytest.mark.parametrize(
    ("kwargs", "expect"),
    [
        ({"labels": "Anthrax"}, "not in the catalog's conditions.labels"),
        ({"synonym": "Syphilis", "labels": "Tularemia"}, "already one of the publisher's own labels"),
        ({"source": "toy codebook"}, "one https page"),
        ({"labels": "Tularemia, Tularemia"}, "lists a label twice"),
    ],
)
def test_synonyms_are_strict(tmp_path: Path, kwargs: dict[str, str], expect: str) -> None:
    with pytest.raises((RegistryError, ValueError), match=expect):
        _toy(tmp_path, **kwargs)


def test_the_server_reads_the_same_dim_sql_dbt_runs(catalogue: Registry) -> None:
    """Until the server reads gate-passed builds (ADR 0020), it runs the generated dim SQL in memory: the very
    text `make contracts` writes for dbt, so the server and dbt translate a name the same way."""
    for path in (transform_gen.DIM_CONDITION, transform_gen.DIM_CONDITION_LINK):
        assert catalogue.conditions.sql[path.stem] == (ROOT / path).read_text(encoding="utf-8"), path
    rows = sum(len(s.labels) for ds in catalogue for s in ds.semantic.condition_synonyms)
    aliases = sum(
        len(ds.entry.conditions.aliases) for ds in catalogue
    )  # catalog_alias rows, none repeating a name
    assert len(catalogue.conditions.names) == rows + aliases + sum(
        len(ds.condition_labels) for ds in catalogue
    )
    assert ("cdc_nndss_weekly", "rubeola", "Measles, Imported", "other_name") in {
        (n.dataset, n.name, n.label, n.name_kind) for n in catalogue.conditions.names
    }


def test_dbt_keys_match_the_service_reading_of_a_question(catalogue: Registry) -> None:
    """dbt computes name_key and name_words in SQL; the service reduces a question's words the same way."""
    for n in catalogue.conditions.names:
        assert (n.name_key, n.name_words) == (spelling_key(n.name), norm_label(n.name)), n.name


def test_a_synonym_kind_outside_the_dims_code_list_fails(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="codeList allows"):
        _ = load_registry(
            write_registry(
                tmp_path / "r",
                catalog=CATALOG.replace(
                    "contract: contracts/", textwrap.dedent(VOCAB) + "contract: contracts/"
                ),
                semantic=SEMANTIC
                + SYN.format(synonym="rabbit fever", labels="Tularemia", source="https://x.test").replace(
                    "kind: other_name", "kind: nickname"
                ),
            )
        ).conditions


# ------------------------------------------------------------------------- labels across years (NNDSS F5)


def test_renamed_labels_are_linked_and_never_joined(catalogue: Registry) -> None:
    nndss = catalogue.get("cdc_nndss_weekly")
    assert tools.linked_labels(
        catalogue, nndss, ["Carbapenemase-producing carbapenem-resistant Enterobacteriaceae"]
    ) == ["Carbapenemase-Producing Organisms (CPO), Total"]
    assert tools.linked_labels(catalogue, nndss, ["Hepatitis B, acute"]) == [
        "Hepatitis B, acute, Confirmed",
        "Hepatitis B, acute, Probable",
    ]
    assert "Coccidioidomycosis, Confirmed" in tools.linked_labels(catalogue, nndss, ["Coccidioidomycosis"])
    notes = tools.link_notes(catalogue, nndss, ["Coccidioidomycosis"])
    assert notes and all("related, not the same" in n and "https://" in n for n in notes)
    # Spellings CDC uses in different years stay the maintainer's open question: never linked here.
    assert not catalogue.conditions.links_of("cdc_nndss_weekly", "Coccidioidomycosis, Total") or all(
        "Coccidioidomycosis, total" not in (x.earlier, x.later)
        for x in catalogue.conditions.links_of("cdc_nndss_weekly", "Coccidioidomycosis, Total")
        if x.earlier != "Coccidioidomycosis"
    )


LINKS = (
    "customProperties: [{{property: role, value: dimension}}, {{property: sourceField, value: label}}, "
    "{{property: labelCrosswalk, value: [{{earlier: {earlier}, later: [Syphilis], relation: {relation}, "
    'evidence: "https://x.test/notes", quote: q, note: n}}]}}]'
)


@pytest.mark.parametrize(
    ("earlier", "relation", "expect"),
    [
        ("Legionellosis", "maybe", "relation is one of"),
        ("Anthrax", "related_not_same", "not in the catalog's conditions.labels"),
    ],
)
def test_label_crosswalk_is_strict(tmp_path: Path, earlier: str, relation: str, expect: str) -> None:
    from tests.conftest import CONTRACT

    marker = "customProperties: [{property: role, value: dimension}, {property: sourceField, value: label}]"
    assert CONTRACT.count(marker) == 1
    contract = CONTRACT.replace(marker, LINKS.format(earlier=earlier, relation=relation))
    catalog = CATALOG.replace("contract: contracts/", textwrap.dedent(VOCAB) + "contract: contracts/")
    with pytest.raises((RegistryError, ValueError), match=expect):
        load_registry(write_registry(tmp_path / "r", catalog=catalog, contract=contract))


def test_a_catalog_alias_still_reads_as_its_label(catalogue: Registry) -> None:
    """The catalog's conditions.aliases (kept beside condition_synonyms until they move) are dim_condition names of
    kind catalog_alias: each reads as its label, with no note of its own."""
    labels, row = catalogue.conditions.exact("cms_hai_state", "CLABSI")
    assert labels == ["Central Line Associated Bloodstream Infection (ICU + select Wards)"]
    assert row is not None and row.name_kind == "catalog_alias" and row.note is None
    assert catalogue.conditions.exact("cdc_arbonet_wnv", "West Nile")[0] == ["West Nile virus disease"]
