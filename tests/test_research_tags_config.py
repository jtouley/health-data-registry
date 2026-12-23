"""The research index's tag rules are control-plane config (control_plane/research_tags.yaml, hard rule 16, #723):
research_tags.py reads them strictly and holds none, and the rules read from the file give the tags the code gave
before the move."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from health_data_registry import research_tags as rt

REPO = Path(__file__).resolve().parents[1]

# Today's tags (computed from the tables research_tags.py held before #723 moved them into config): the same
# rules, read from the file, must give exactly these.
SAMPLES = [
    (("Early ART after HIV diagnosis in a cohort from Kenya", None),
     {"condition_tags": "hiv", "design_tags": "cohort", "data_source_tags": "", "geography_tags": "kenya"}),
    (("State of the art in hand hygiene", None),
     {"condition_tags": "", "design_tags": "", "data_source_tags": "", "geography_tags": ""}),
    (("BOWEL PREP AND SURGICAL SITE INFECTION", None),
     {"condition_tags": "ssi", "design_tags": "", "data_source_tags": "", "geography_tags": ""}),
    (("PrEP uptake among MSM in the USA: a cross-sectional survey",
      "Data from NHSN surveillance and electronic health records."),
     {"condition_tags": "hiv_prevention", "design_tags": "cross_sectional", "data_source_tags": "ehr; surveillance",
      "geography_tags": "usa"}),
    (("Storing 40 TB of NHSN surveillance data", None),
     {"condition_tags": "", "design_tags": "", "data_source_tags": "surveillance", "geography_tags": ""}),
    (("Latent TB screening in Côte d'Ivoire and South Africa", "A randomized trial; usa and uk in lower case."),
     {"condition_tags": "tuberculosis", "design_tags": "randomized_trial", "data_source_tags": "",
      "geography_tags": "côte_divoire; south_africa"}),
    (("Candida auris outbreak in long-term care, United Kingdom",
      "Whole-genome sequencing of isolates; meta-analysis."),
     {"condition_tags": "candida_auris", "design_tags": "outbreak_investigation; phylogenetic; systematic_review",
      "data_source_tags": "", "geography_tags": "united_kingdom"}),
    (("CLABSI and CAUTI in Medicare claims, UK and Brazil", None),
     {"condition_tags": "cauti; clabsi", "design_tags": "", "data_source_tags": "claims",
      "geography_tags": "brazil; uk"}),
]  # fmt: skip
TERMS = {
    "art": [("condition_tags", "hiv")],
    "tb": [("condition_tags", "tuberculosis")],
    "NHSN": [(None, "nhsn")],
    "USA": [("geography_tags", "usa")],
    "Candida auris": [("condition_tags", "candida_auris")],
    "sti": [("condition_tags", "stis")],
    "marketscan": [(None, "marketscan")],
    "Côte d'Ivoire": [("geography_tags", "côte_divoire")],
}


@pytest.mark.parametrize(("given", "want"), SAMPLES)
def test_the_rules_read_from_config_give_todays_tags(
    given: tuple[str, str | None], want: dict[str, str]
) -> None:
    assert rt.tag_record(*given) == want


@pytest.mark.parametrize(("term", "want"), sorted(TERMS.items()))
def test_a_search_term_names_the_same_tags_as_before(term: str, want: list[tuple[str | None, str]]) -> None:
    assert sorted((c, t) for c, t, _p, _s in rt.rules_for(term)) == sorted(want, key=str)


def test_the_tables_come_from_the_config_file_and_the_code_holds_none() -> None:
    t = rt.tables()
    assert rt.CONDITION_RULES is t["CONDITION_RULES"] and rt.PLACE_NAMES is t["PLACE_NAMES"]
    assert t["PRIOR_WORK_AREA"] == "research_landscape"
    assert t["GEOGRAPHY_RULES"]["côte_divoire"] == (r"\bCôte\ d'Ivoire\b",)
    assert {"United States", "USA"} <= set(t["PLACE_NAMES"])
    source = (REPO / "src" / "health_data_registry" / "research_tags.py").read_text(encoding="utf-8")
    for written in (
        r"hiv",
        "lenacapavir",
        "cab-la",
        "Eswatini",
        "national healthcare safety",
        "research_landscape",
    ):
        assert written not in source, written
    tools = (REPO / "src" / "health_data_registry" / "tools.py").read_text(encoding="utf-8")
    assert "PRIOR_WORK_AREA =" not in tools and '"research_landscape"' not in tools
    with pytest.raises(AttributeError):
        _ = rt.NOT_A_TABLE


def test_importing_the_module_reads_no_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """contract_check imports research_tags for its config path alone, so a broken file can't stop that check."""
    import importlib.util

    read = Path.read_text

    def guard(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        assert self.name != rt.CONFIG_PATH.name, "the config was read at import"
        return read(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", guard)
    spec = importlib.util.spec_from_file_location("fresh_research_tags", rt.__file__)
    assert spec is not None and spec.loader is not None
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)  # a fresh copy, nothing cached: an import that read the file fails here
    assert fresh.CONFIG_PATH == rt.CONFIG_PATH


def _root(tmp_path: Path, text: str) -> Path:
    (tmp_path / "control_plane").mkdir()
    (tmp_path / rt.CONFIG_PATH).write_text(text, encoding="utf-8")
    return tmp_path


ORIGINAL = (REPO / rt.CONFIG_PATH).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("old", "new", "says"),
    [
        ("version: 1", "version: 2", "version 1 file"),
        ("prior_work_area: research_landscape", "prior_work_area: ''", "prior_work_area must name"),
        ("  design_tags:", "  designs:", "tag_rules must have exactly"),
        ("    cohort: [", "    Cohort Study: [", "not a snake_case name"),
        ("    syphilis: ['syphilis']", "    syphilis: []", "one or more patterns"),
        ("    syphilis: ['syphilis']", "    syphilis: ['syph(ilis']", "not valid"),
        ("  case_sensitive: [uk, usa]", "  case_sensitive: [uk, usa, narnia]", "case_sensitive must list"),
        ("    - 'Canada'", "    - 'Canada'\n    - 'canada'", "one place twice"),
        ("named_data_sets:", "named_datasets:", "version 1 file"),
        ("version: 1", "version: true", "version 1 file"),
        ("  case_sensitive: [uk, usa]", "  case_sensitive: [{uk: true}, usa]", "case_sensitive must list"),
    ],
)
def test_a_config_it_cannot_use_is_refused_in_plain_words(
    tmp_path: Path, old: str, new: str, says: str
) -> None:
    assert old in ORIGINAL, old
    root = _root(tmp_path, ORIGINAL.replace(old, new, 1))
    with pytest.raises(rt.ResearchTagsError) as e:
        rt.load(root)
    assert says in e.value.detail
    # A clinician sees plain words with a next step; the file-level detail is for validate and the maintainer.
    assert "research_tags.yaml" not in str(e.value) and "Error" not in str(e.value)
    assert e.value.code == "tag_rules_unavailable" and "Something's wrong helper" in e.value.next_step


def test_a_missing_config_says_to_restore_it(tmp_path: Path) -> None:
    with pytest.raises(rt.ResearchTagsError) as e:
        rt.load(tmp_path)
    assert "can't be read" in e.value.detail
    (tmp_path / "ok").mkdir()
    shutil.copy(REPO / rt.CONFIG_PATH, _root(tmp_path / "ok", "") / rt.CONFIG_PATH)
    assert rt.load(tmp_path / "ok")["prior_work_area"] == "research_landscape"


def test_a_name_that_is_not_a_table_never_reads_the_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """hasattr, inspect and mock probe modules for names they may lack: those get AttributeError at once, even when
    the config can't be read, rather than the config's error."""

    def broken(root: Path | None = None) -> dict[str, object]:
        raise rt.ResearchTagsError("broken on purpose")

    monkeypatch.setattr(rt, "tables", broken)
    assert not hasattr(rt, "__wrapped__") and not hasattr(rt, "NOT_A_TABLE")
    with pytest.raises(rt.ResearchTagsError):
        _ = rt.CONDITION_RULES
    monkeypatch.undo()
    assert set(rt.tables()) == rt.TABLE_NAMES


def test_the_rules_are_cached_per_registry_root_not_per_first_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cache is keyed by the root actually in use (HDR_REGISTRY, else the checkout), so a call under another root
    never sees the first caller's rules."""
    assert rt.tables()["PRIOR_WORK_AREA"] == "research_landscape"
    other = _root(
        tmp_path, ORIGINAL.replace("prior_work_area: research_landscape", "prior_work_area: elsewhere")
    )
    monkeypatch.setenv("HDR_REGISTRY", str(other))
    assert rt.tables()["PRIOR_WORK_AREA"] == "elsewhere"
    monkeypatch.delenv("HDR_REGISTRY")
    assert rt.tables()["PRIOR_WORK_AREA"] == "research_landscape"
