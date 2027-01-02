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

from health_data_registry import analysis, tools, transform_gen
from health_data_registry.query import Engine
from health_data_registry.registry import (
    ConditionAlias,
    Registry,
    RegistryError,
    load_registry,
    norm_label,
    spelling_key,
)
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import CATALOG, SEMANTIC, raw_fetch, write_registry
from tests.fixture_lake_helpers import built, fixture_records
from tests.source_cdc_atlasplus_hiv_historic_helpers import RECORDS as HISTORIC_RECORDS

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
                "Pertussis - number of reported cases",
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
    assert out["did_you_mean"] == [
        *(
            x
            for x in catalogue.get("cdc_nndss_weekly").condition_labels
            if x.startswith("Meningococcal disease")
        ),
        "Meningococcal disease",  # MDHHS's own label (mdhhs_vpd_annual)
    ]
    assert len(out["did_you_mean"]) == 6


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


GATED = """\
  - condition: syphilis early-onset
    label: Early-onset syphilis
    metric: case_rate
    measure: rate
    filters: {condition: Syphilis}
    location_dimension: state
    time_dimension: year
    asked_with: ["early-onset"]
    offered_when_pinned: true
"""


ALL_LABELS = """\
generic_series:
  - {metric: case_count, measure: cases, location_dimension: state, time_dimension: year}
"""


@pytest.mark.parametrize("plain", [True, False])
def test_a_synonym_gets_an_offered_series_only_where_its_label_would(tmp_path: Path, plain: bool) -> None:
    """ "group B strep" is the all-ages rate, never the infant early-onset one; "C. difficile" is CMS's ratio, its
    only series. With the series' own word, the synonym names it either way."""
    others, own = SEMANTIC.split("  - condition: syphilis\n")
    model = f"{others}  - condition: Syphilis\n{own}" if plain else others
    semantic = (
        model + GATED + ALL_LABELS + SYN.format(synonym="lues", labels="Syphilis", source="https://x.test/cb")
    )
    catalog = CATALOG.replace("contract: contracts/", textwrap.dedent(VOCAB) + "contract: contracts/")
    reg = load_registry(write_registry(tmp_path / "r", catalog=catalog, semantic=semantic))

    def named(asked: str) -> set[str]:
        return {s.label for _, s in tools.series_for(reg, asked, None, "toy_cases")}

    assert named("lues early-onset") == {"Early-onset syphilis"}
    assert named("lues") == ({"Syphilis"} if plain else {"Early-onset syphilis"})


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


# ------------------------------------------------- names moved from the catalog's conditions.aliases (#781)
# Each still reads the series and rows it read as a catalog alias, and now brings its note, only when it is asked.

STI, HIV, ILI = "cdc_sti_state_rates", "cdc_hiv_diagnoses_characteristics", "cdc_fluview_ilinet"
ATLAS = "cdc_atlasplus_sti"
PREVALENCE, HISTORIC, ADULT = (
    "cdc_hiv_prevalence_characteristics",
    "cdc_atlasplus_hiv_historic",
    "cdc_adult_vax_coverage",
)
CMS = ("cms_hai_state", "cms_hai_national")
CLABSI = "Central Line Associated Bloodstream Infection (ICU + select Wards)"
CAUTI = "Catheter Associated Urinary Tract Infections (ICU + select Wards)"
CDI = "Clostridium Difficile (C.Diff)"
CMS_NAMES = [
    ("CLABSI", CLABSI),
    ("central line-associated bloodstream infection", CLABSI),
    ("CAUTI", CAUTI),
    ("catheter-associated urinary tract infection", CAUTI),
    ("SSI: Colon", "SSI - Colon Surgery"),
    ("surgical site infection from colon surgery", "SSI - Colon Surgery"),
    ("SSI: Hysterectomy", "SSI - Abdominal Hysterectomy"),
    ("surgical site infection from abdominal hysterectomy", "SSI - Abdominal Hysterectomy"),
    ("MRSA bloodstream infection", "MRSA Bacteremia"),
    ("Methicillin-resistant Staphylococcus aureus bacteremia", "MRSA Bacteremia"),
    ("C. diff", CDI),
    ("C. difficile", CDI),
    ("Clostridium difficile", CDI),
    ("Clostridioides difficile infection", CDI),
]

# (source, the name moved, the publisher's label it reads as)
MOVED = [
    *(
        (f"cdc_arbonet_{k}", name, f"{virus} virus disease")
        for k, virus, names in (
            ("eee", "Eastern equine encephalitis", ["Eastern equine encephalitis"]),
            ("jcv", "Jamestown Canyon", ["Jamestown Canyon"]),
            ("lac", "La Crosse", []),
            ("pow", "Powassan", ["Powassan"]),
            ("sle", "St. Louis encephalitis", ["St. Louis encephalitis"]),
            ("wnv", "West Nile", ["West Nile"]),
        )
        for name in [f"{virus} virus", *names]
    ),
    (ILI, "ILI", "Influenza-like illness"),
    (STI, "P&S syphilis", "Primary and secondary syphilis"),
    (STI, "CS", "Congenital syphilis"),
    (ATLAS, "P&S syphilis", "Primary and Secondary Syphilis"),
    (ATLAS, "CS", "Congenital Syphilis"),
    (HIV, "HIV infection", "HIV"),
    (PREVALENCE, "HIV infection", "HIV"),
    (HISTORIC, "HIV infection", "HIV"),
    (ADULT, "Td or Tdap", "Tetanus"),
    *((ds, name, label) for ds in CMS for name, label in CMS_NAMES),
]
IDS = [f"{ds}-{name}" for ds, name, _ in MOVED]


def _records(ds: str) -> list[dict[str, str]]:
    doc = {"document_url": "https://www.cdc.gov/x.csv", "document_sha256": "1" * 64,
           "document_retrieved_at": "2026-12-11T00:00:00+00:00"}  # fmt: skip
    if ds == ATLAS:
        # The fixture load and, for Michigan in 2023, an all-groups row of each of the two STIs (CDC's codes).
        rows = fixture_records(ds)
        first = rows[[r["record_kind"] for r in rows].index("sourcedata")]
        return [*rows, first | {"p00": "208"}, first | {"p00": "214"}]
    if ds == ILI:
        cols = ["REGION TYPE", "REGION", "YEAR", "WEEK", "% WEIGHTED ILI", "%UNWEIGHTED ILI", "AGE 0-4",
                "AGE 25-49", "AGE 25-64", "AGE 5-24", "AGE 50-64", "AGE 65", "ILITOTAL", "NUM. OF PROVIDERS",
                "TOTAL PATIENTS"]  # fmt: skip
        rows = [["States", "Michigan", "2026", "46", "X", "3.9", "X", "X", "X", "X", "X", "X", "150", "60",
                 "3850"]]  # fmt: skip
    elif ds == STI:
        cols = ["STI", "Year", "State Name", "State USPS", "State FIPS", "Rate", "Rate Category"]
        rows = [[sti, "2023", "Michigan", "MI", "26", rate, "made up"]
                for sti, rate in (("Primary and secondary syphilis", "1.5"), ("Congenital syphilis", "2.5"))]  # fmt: skip
    elif ds in CMS:
        cols = ["State", "Measure ID", "Measure Name", "Score", "Footnote", "Start Date", "End Date"]
        measures = [
            CLABSI,
            CAUTI,
            "SSI - Colon Surgery",
            "SSI - Abdominal Hysterectomy",
            "MRSA Bacteremia",
            CDI,
        ]
        rows = [["MI", f"HAI_{n}_{code}", f"{measure}{suffix}", "0.7", "", "01/01/2025", "12/31/2025"]
                for n, measure in enumerate(measures, 1)
                for code, suffix in (("SIR", ""), ("CILOWER", ": Lower Confidence Limit"),
                                     ("CIUPPER", ": Upper Confidence Limit"))]  # fmt: skip
        if ds == "cms_hai_national":
            cols, rows = cols[1:], [r[1:] for r in rows if r[1].endswith("SIR")]
    elif ds == HISTORIC:
        return HISTORIC_RECORDS
    elif ds == ADULT:
        cols = ["vaccine", "dose", "geography_type", "geography", "fips", "year_season", "dimension_type",
                "dimension", "coverage_estimate", "_95_ci", "population_sample_size"]  # fmt: skip
        rows = [["Tetanus", "Td or Tdap", "HHS Regions/National", "United States", "00", "2022", ">=18 Years",
                 "Overall", "60.0", "59.0 to 61.0", "1000"]]  # fmt: skip
    elif ds in (HIV, PREVALENCE):
        years = ["2020 (COVID-19 pandemic)a", "2021", "2022", "2023", "2024"]
        cells = {f"{y} | {c}": "10" for y in years for c in ("No.", "Rateb")}
        total = {"sheet_row": "1", "characteristic": "Total" if ds == HIV else "Totalk",
                 "characteristic_group": "Region of residencej",
                 "transmission_group": None, "area": "United States"}  # fmt: skip
        return [total | cells | doc]
    else:
        cols = ["Type", "Year", "State", "Reported Cases", "Legend categories"]
        rows = [[kind, "2025", "MI", n, "1 to 3"]
                for kind, n in (("All disease cases", "3"), ("Neuroinvasive disease cases", "2"))]  # fmt: skip
    return [dict(zip(cols, r, strict=True)) | doc for r in rows]


@pytest.fixture(scope="module")
def as_aliases() -> Registry:
    """The real catalog as it was: each moved name declared as a catalog alias and not as a synonym."""
    reg = load_registry(ROOT)
    for ds_id, name, label in MOVED:
        source = reg.get(ds_id)
        source.semantic.condition_synonyms[:] = [
            s for s in source.semantic.condition_synonyms if s.synonym != name
        ]
        alias = ConditionAlias(alias=name, label=label, source="as before", review="publisher_codebook")
        source.entry.conditions.aliases.append(alias)
    return reg


def _engine(registry: Registry, tmp_path: Path, ds: str) -> Engine:
    lake = tmp_path / "lake"
    lake.mkdir()
    records = _records(ds)
    f = tmp_path / "r.ndjson"
    write_ndjson(f, records)
    build_snapshot(lake, registry.get(ds), [raw_fetch("https://www.cdc.gov/x.csv", records)], [f])
    return Engine(registry=registry, lake=lake, hub=None, fetch_at_run_time=False)


def _series(registry: Registry, words: str, ds: str | None) -> list[tuple[str, str]]:
    return [(d.id, s.label) for d, s in tools.series_for(registry, words, None, ds)]


def _find(find: Any, registry: Registry, words: str) -> Any:
    if find is tools.search_datasets:
        return find(registry, topic=words, fmt="json")
    return find(registry, words, fmt="json")


def _answer(registry: Registry, engine: Engine, words: str, ds: str) -> dict[str, Any]:
    out = tools.get_series(registry, engine, condition=words, source_id=ds, fmt="json")
    assert isinstance(out, dict) and out["rows"], out
    return out


@pytest.mark.parametrize(("ds", "name", "label"), MOVED, ids=IDS)
def test_a_moved_name_gets_the_rows_its_label_gets_and_its_note_once(
    catalogue: Registry, as_aliases: Registry, tmp_path: Path, ds: str, name: str, label: str
) -> None:
    source = catalogue.get(ds)
    assert name not in {a.alias for a in source.entry.conditions.aliases}
    (declared,) = [s for s in source.semantic.condition_synonyms if s.synonym == name]
    assert declared.labels == [label]
    row = as_aliases.conditions.exact(ds, name)[1]
    assert row is not None and row.name_kind == "catalog_alias"
    want = _series(catalogue, label, ds)
    assert _series(catalogue, name, ds) == want != []
    engine = _engine(catalogue, tmp_path, ds)
    new = _answer(catalogue, engine, name, ds)
    (note,) = tools.synonym_notes(catalogue, name, [source, source])
    assert declared.note in note and declared.quote in note
    assert [n for n in new["notes"] if declared.note in n] == [note]
    assert not [n for n in _answer(catalogue, engine, label, ds)["notes"] if declared.note in n]
    if _series(as_aliases, name, ds) != want:
        # The old catalog alias didn't find all its label did; the name now reads what the label reads (#781).
        of_label = _answer(catalogue, engine, label, ds)
        assert new["columns"] == of_label["columns"] and sorted(new["rows"], key=str) == sorted(
            of_label["rows"], key=str
        )
        return
    before = Engine(registry=as_aliases, lake=engine.lake, hub=None, fetch_at_run_time=False)
    old = _answer(as_aliases, before, name, ds)
    assert new["columns"] == old["columns"] and new["rows"] == old["rows"]
    assert [n for n in new["notes"] if n != note] == old["notes"]


@pytest.mark.parametrize(("ds", "name", "label"), MOVED, ids=IDS)
def test_a_moved_name_is_still_found_by_search_and_suggest(
    catalogue: Registry, as_aliases: Registry, ds: str, name: str, label: str
) -> None:
    """suggest_datasets answers as before. search_datasets now reads the name's own words too (its word list holds
    synonyms, never catalog aliases), so it may rank more sources; the name's source is found whenever it was."""
    new, old = (_find(tools.suggest_datasets, r, name) for r in (catalogue, as_aliases))
    at = new["columns"].index("what_it_supports")
    assert [row[0] for row in new["rows"]] == [row[0] for row in old["rows"]]
    for row, before in zip(new["rows"], old["rows"], strict=True):
        if row != before and _series(as_aliases, name, row[0]) != _series(catalogue, name, row[0]):
            # The old catalog alias didn't find all its label did: the name now supports what the label does (#781).
            assert all(series in row[at] for _, series in _series(catalogue, label, row[0]))
            row, before = row[:at] + row[at + 1 :], before[:at] + before[at + 1 :]
        assert row == before
    found = _find(tools.search_datasets, catalogue, name)
    assert ds in [row[0] for row in found["rows"]] or ds not in str(
        _find(tools.search_datasets, as_aliases, name)
    )


@pytest.mark.parametrize("ds", CMS)
@pytest.mark.parametrize(("name", "label"), CMS_NAMES, ids=[n for n, _ in CMS_NAMES])
def test_a_moved_cms_name_beside_a_gate_word_reads_the_same_series_with_its_note_once(
    catalogue: Registry, as_aliases: Registry, ds: str, name: str, label: str
) -> None:
    asked = f"{name} SIR"
    assert _series(catalogue, asked, ds) == _series(as_aliases, asked, ds) != []
    assert _series(catalogue, asked, None) == _series(as_aliases, asked, None)
    assert ds in {d for d, _ in _series(catalogue, asked, None)}
    (declared,) = [s for s in catalogue.get(ds).semantic.condition_synonyms if s.synonym == name]
    (note,) = tools.synonym_notes(catalogue, asked, [catalogue.get(ds)])
    assert note.startswith(f"{ds}: '{asked}' is read as") and declared.note in note
    assert not tools.synonym_notes(catalogue, f"{label} SIR", [catalogue.get(ds)])
    onset = "hospital-onset, laboratory-identified" in declared.note
    assert onset == (label in (CDI, "MRSA Bacteremia"))


def test_a_rate_asked_for_cs_is_cdcs_rate_per_live_births(catalogue: Registry, tmp_path: Path) -> None:
    out = analysis.get_rate(
        catalogue,
        _engine(catalogue, tmp_path, ATLAS),
        condition="CS",
        year=2023,
        locations=["Michigan"],
        source_id=ATLAS,
        fmt="json",
    )
    assert isinstance(out, dict) and out["rows"], out
    (note,) = [n for n in out["notes"] if "read here as congenital syphilis" in n]
    assert "CDC's own congenital syphilis rate is per 100,000 live births" in note
    assert "no rate is worked out from the case counts" in note
    cols = out["columns"]
    rows = [dict(zip(cols, r, strict=True)) for r in out["rows"]]
    assert rows and all(r["unit"] == "per 100,000 live births" for r in rows)
    assert all(r["computed"] == "as published: the publisher's own figure, not computed here" for r in rows)


def test_an_sir_answer_carries_its_note_once(catalogue: Registry, tmp_path: Path) -> None:
    ds = "cms_hai_state"
    out = _answer(catalogue, _engine(catalogue, tmp_path, ds), "C. difficile SIR", ds)
    assert len([n for n in out["notes"] if "hospital-onset, laboratory-identified" in n]) == 1


@pytest.mark.parametrize(
    "asked", ["Td or Tdap vaccination", "adult Td or Tdap vaccination", "Td or Tdap coverage in adults"]
)
def test_an_age_word_does_not_drop_the_note(catalogue: Registry, asked: str) -> None:
    ds = "cdc_adult_vax_coverage"
    assert _series(catalogue, asked, None)
    (note,) = tools.synonym_notes(catalogue, asked, [catalogue.get(ds)])
    assert note.startswith(f"{ds}: '{asked}' is read as")


@pytest.mark.parametrize("ds", ["cms_hai_state", "cms_hai_national"])
def test_a_ratio_is_never_called_a_count(catalogue: Registry, ds: str) -> None:
    for s in catalogue.get(ds).semantic.condition_synonyms:
        assert "counts" not in s.note, s.synonym


def test_names_that_stay_in_the_catalog_still_read_as_their_labels(catalogue: Registry) -> None:
    for ds, name, label in (
        (ILI, "flu-like illness", "Influenza-like illness"),
        ("cdc_arbonet_lac", "La Crosse encephalitis", "La Crosse virus disease"),
    ):
        labels, row = catalogue.conditions.exact(ds, name)
        assert labels == [label]
        assert row is not None and row.name_kind == "catalog_alias" and row.note is None


# ------------------------------------------------------------ a synonym is answered as its label is (#781)

REAL = load_registry(ROOT)
DECLARED = [(ds.id, s.synonym, s.labels) for ds in REAL for s in ds.semantic.condition_synonyms]
# Synonyms whose labels find no series by themselves: they keep the series their own words find.
BY_THEIR_OWN_WORDS = {("cdc_nwss_measles", "measles"), ("cdc_nwss_mpox", "mpox")}


@pytest.mark.parametrize(("ds", "name", "labels_"), DECLARED, ids=[f"{d}-{n}" for d, n, _ in DECLARED])
def test_every_declared_synonym_finds_the_series_its_labels_find(
    ds: str, name: str, labels_: list[str]
) -> None:
    """Pinned to its source, for every measure and kind of series; unpinned, for the source's own series, less those
    only the label's words would open. Where the labels find nothing, the name keeps what its own words find."""
    source = REAL.get(ds)
    measures = {None, *(s.measure for s in source.semantic.series)}
    measures |= {g.measure for g in source.semantic.generic_series}
    said = set(norm_label(name).split())
    asks: list[tuple[str | None, str | None, Any]] = [
        (pin, measure, kind)
        for pin, among in ((ds, measures), (None, [None]))
        for measure in among
        for kind in ("plain", "weekly", "age")
    ]
    for pin, measure, kind in asks:

        def found(
            words: str, pin: str | None = pin, measure: str | None = measure, kind: Any = kind
        ) -> dict[tuple[str, str], Any]:
            got = tools.series_for(REAL, words, measure, pin, kind=kind)
            return {(s.label, s.metric): s for d, s in got if d.id == ds}

        by_label = {
            k for x in labels_ for k, s in found(x).items() if pin or tools.asks_for(s, said, source.matching)
        }
        by_name = set(found(name))
        if by_label or (ds, name) not in BY_THEIR_OWN_WORDS:
            assert by_name == by_label, (pin, measure, kind)
        elif pin and measure is None and kind == "plain":
            assert by_name


SCREENING = """\
  - condition: tularemia
    label: Tularemia screening positivity
    metric: case_rate
    measure: rate
    filters: {condition: Tularemia screening}
    location_dimension: state
    time_dimension: year
    asked_with: ["screening"]
  - condition: tularemia report
    label: Tularemia laboratory report
    metric: case_rate
    measure: rate
    filters: {condition: Tularemia}
    location_dimension: state
    time_dimension: year
"""


def test_a_synonym_reads_its_labels_named_series_and_never_opens_a_gate_for_them(tmp_path: Path) -> None:
    vocab = VOCAB.replace("Tularemia]", "Tularemia, Tularemia screening]")
    semantic = (
        SEMANTIC
        + SCREENING
        + ALL_LABELS
        + SYN.format(synonym="rabbit fever", labels="Tularemia", source="https://x.test/cb")
        + SYN.format(synonym="hunter check", labels="Tularemia screening", source="https://x.test/cb").split(
            "condition_synonyms:\n"
        )[1]
    )
    catalog = CATALOG.replace("contract: contracts/", textwrap.dedent(vocab) + "contract: contracts/")
    reg = load_registry(write_registry(tmp_path / "r", catalog=catalog, semantic=semantic))

    def named(asked: str, pin: str | None = None) -> set[str]:
        return {s.label for _, s in tools.series_for(reg, asked, None, pin)}

    assert "Tularemia laboratory report" in named("rabbit fever")
    for pin in (None, "toy_cases"):
        assert named("rabbit fever", pin) == named("Tularemia", pin)
    # The label holds the gate word and the synonym doesn't: unpinned, only the words typed open the gate.
    assert "Tularemia screening positivity" in named("Tularemia screening")
    assert "Tularemia screening positivity" not in named("hunter check")


# ------------------------------------------------------------------------------- "non-" labels (#1377)

# Every catalogued label with a "non-" word, and the dataset that publishes it (read from the catalog).
NEGATED = [
    (ds.id, label)
    for ds in load_registry(ROOT)
    for label in ds.entry.conditions.labels
    if " non " in f" {norm_label(label)} "
]


def _without_non(label: str) -> str:
    return " ".join(w for w in norm_label(label).split() if w != "non")


@pytest.mark.parametrize(("source", "label"), NEGATED)
def test_a_non_word_is_not_the_word_it_negates(catalogue: Registry, source: str, label: str) -> None:
    ds = catalogue.get(source)
    plain = _without_non(label)
    assert label not in tools.catalogued_labels(catalogue, ds, plain)
    # And back: the label's own name reads it, never the label it negates.
    own = tools.catalogued_labels(catalogue, ds, label)
    assert label in own
    assert not [x for x in own if norm_label(x) == plain]


@pytest.mark.parametrize(
    ("asked", "source", "read"),
    [
        ("congenital Zika", "cdc_nndss_weekly", []),
        (
            "congenital Zika",
            "cdc_nndss_annual_tables",
            [
                "Zika virus, Zika virus disease, congenital\u2020",
                "Zika virus, Zika virus infection, congenital\u2020",
            ],
        ),
        ("non-congenital Zika", "cdc_nndss_weekly", ["Zika virus disease, non-congenital"]),
        ("Zika", "cdc_nndss_weekly", ["Zika virus disease, non-congenital"]),
        ("congenital Oropouche", "cdc_nndss_weekly", []),
        ("hantavirus pulmonary syndrome cases", "cdc_nndss_weekly", ["Hantavirus pulmonary syndrome"]),
        # Still a hantavirus infection: the label says so apart from what it negates.
        (
            "hantavirus infection",
            "cdc_nndss_weekly",
            ["Hantavirus infection, non-hantavirus pulmonary syndrome"],
        ),
    ],
)
def test_questions_beside_non_labels(catalogue: Registry, asked: str, source: str, read: list[str]) -> None:
    assert tools.catalogued_labels(catalogue, catalogue.get(source), asked) == read


def test_congenital_zika_by_place_says_first_that_only_a_whole_area_figure_is_served(
    tmp_path: Path, catalogue: Registry
) -> None:
    """#1377: every row returned was "non-congenital". The congenital series has no "United States" row; CDC's
    printed Total is where it is."""
    cells = fixture_records("cdc_nndss_annual_tables")
    zika = [
        {**cells[0], "column_header": label, "Reporting Area": area}
        for label in catalogue.get("cdc_nndss_annual_tables").entry.conditions.labels
        if label.startswith("Zika")
        for area in ("Michigan", "Total")
    ]
    part = tmp_path / "annual.ndjson"
    write_ndjson(part, cells + zika)
    build_snapshot(
        tmp_path / "held",
        catalogue.get("cdc_nndss_annual_tables"),
        [raw_fetch("https://stacks.cdc.gov/view/cdc/251098", cells + zika)],
        [part],
    )
    engine = Engine(registry=catalogue, lake=tmp_path / "held", hub=None, fetch_at_run_time=False)
    ask = {"condition": "congenital Zika", "source_id": "cdc_nndss_annual_tables", "fmt": "json"}
    out = _json(tools.get_series(catalogue, engine, locations=["United States"], **ask))
    assert "rows" not in out
    # Michigan is listed as held by place, so the decline says only that the place asked isn't.
    assert out["message"].startswith("No series by place read for 'congenital Zika' holds United States")
    assert "Total row" in out["message"] and "Michigan" in out["available"]["cdc_nndss_annual_tables places"]
    assert "places listed below" in out["next_step"]
    # A year the whole-area figure doesn't hold is never pointed to it.
    later = _json(
        tools.get_series(
            catalogue, engine, locations=["United States"], year_start=2019, year_end=2019, **ask
        )
    )
    assert "Total row" not in str(later)
    got = tools.get_series(catalogue, engine, **ask)
    rows = [dict(zip(got["columns"], r, strict=True)) for r in _json(got)["rows"]]
    assert rows and not [r for r in rows if "non-" in r["condition"]]


# Every label, series condition and series name with a "non-" word, through the tools a question goes through.
NEGATED_NAMES = sorted(
    {
        (ds.id, name)
        for ds in load_registry(ROOT)
        for name in [
            *ds.entry.conditions.labels,
            *(s.condition for s in ds.semantic.series),
            *(s.label for s in ds.semantic.series),
        ]
        if " non " in f" {norm_label(name)} "
        # "neuroinvasive and non-neuroinvasive" (ArboNET's all cases) holds the cases asked either way.
        and "neuroinvasive and non neuroinvasive" not in norm_label(name)
    }
)


def _asks_for_the_negated(name: str) -> set[str]:
    """Questions for what a name says "non-" of: the name without "non", and from each such word on, its next few
    words ("secondary syphilis", "secondary syphilis cases")."""
    said = norm_label(name).split()
    tails = {" ".join(said[i + 1 : i + n]) for i, w in enumerate(said) if w == "non" for n in (2, 3, 4)}
    return {q for q in tails | {_without_non(name)} if len(q.split()) > 1 and "non" not in q.split()}


def _picked(catalogue: Registry, question: str, source: str) -> list[tuple[Any, ...]]:
    """What get_series and get_rate read for the words: their series of the source, by each of its names."""
    return [
        (s.condition, s.label)
        for _, s in [
            *tools.series_for(catalogue, question, None, source),
            *analysis.count_series(catalogue, question, source_id=source),
        ]
    ]


@pytest.mark.parametrize(("source", "name"), NEGATED_NAMES)
def test_no_tool_reads_a_non_name_for_the_word_it_negates(
    catalogue: Registry, source: str, name: str
) -> None:
    for question in _asks_for_the_negated(name):
        assert not [p for p in _picked(catalogue, question, source) if name in p], question
        out = _json(tools.suggest_datasets(catalogue, question, fmt="json"))
        supports = out["columns"].index("what_it_supports")
        said = [r[supports] for r in out["rows"] if r[0] == source]
        assert not [x for x in said if name in x], question
    # And back: its own words never read what it negates.
    assert not [p for p in _picked(catalogue, name, source) if _without_non(name) in map(norm_label, p)]


@pytest.mark.parametrize(
    ("question", "never"),
    [
        ("secondary syphilis cases", "Early Non-Primary, Non-Secondary Syphilis"),
        ("secondary syphilis", "Early Non-Primary, Non-Secondary Syphilis"),
        ("variola orthopoxvirus in wastewater", "Non-variola orthopoxvirus in wastewater"),
        ("congenital Zika", "Zika virus disease, non-congenital"),
        ("congenital Oropouche", "Oropouche, non-congenital"),
        ("medical exemption", "Kindergartners with a non-medical exemption"),
    ],
)
def test_the_reviewed_questions_never_read_the_non_series(
    catalogue: Registry, question: str, never: str
) -> None:
    assert never not in {s.condition for _, s in tools.series_for(catalogue, question)}
    assert never not in {s.condition for _, s in tools.gated_out(catalogue, question)}
    out = _json(tools.suggest_datasets(catalogue, question, fmt="json"))
    assert never not in str([out["rows"], out["notes"], out["feasibility"]])


def test_secondary_syphilis_cases_gives_primary_and_secondary_not_non_secondary(
    tmp_path: Path, catalogue: Registry
) -> None:
    # Made-up rows holding both indicators: CDC's early non-primary, non-secondary beside primary and secondary.
    sent = fixture_records("cdc_atlasplus_sti")
    chlamydia = [r for r in sent if r.get("p00") == "206"]
    codes = {"208": "Primary and Secondary Syphilis", "213": "Early Non-Primary, Non-Secondary Syphilis"}
    named = next(r for r in sent if r.get("id") == "206")
    records = [r for r in sent if r.get("id") != "208"]
    records += [{**named, "id": code, "name": name} for code, name in codes.items()]
    records += [{**r, "p00": code} for code in codes for r in chlamydia]
    engine, _ = built(tmp_path, "cdc_atlasplus_sti", records)
    for tool in (
        tools.get_series(catalogue, engine, condition="secondary syphilis cases", fmt="json",
                         source_id="cdc_atlasplus_sti"),
        analysis.get_rate(catalogue, engine, condition="secondary syphilis", year=2023, fmt="json",
                          source_id="cdc_atlasplus_sti"),
    ):  # fmt: skip
        assert "Early" not in str(_json(tool).get("rows"))
        assert "Primary and" in str(_json(tool).get("rows"))
