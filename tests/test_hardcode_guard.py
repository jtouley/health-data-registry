"""Hard rule 16 (nothing is hard-coded): src/ holds no declared name outside the baseline, and the baseline only
shrinks (scripts/hardcode_guard.py)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from health_data_registry.registry import load_registry

ROOT = Path(__file__).resolve().parents[1]


def _load() -> ModuleType:
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("hardcode_guard", ROOT / "scripts" / "hardcode_guard.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hardcode_guard"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def guard() -> ModuleType:
    return _load()


# ------------------------------------------------------------------------------------------- the real repository


def test_src_holds_no_declared_name_outside_the_baseline(guard: ModuleType) -> None:
    """The guard itself: a literal in src/ that repeats a declared dataset id, condition, place, measure, dimension
    or column name fails here unless the baseline lists it; a fixed one fails until its entry is removed."""
    baseline = (ROOT / guard.BASELINE).read_text(encoding="utf-8")
    problems = guard.compare(guard.current(ROOT), guard.parse_baseline(baseline)[0])
    assert problems == [], "\n".join(problems)


def test_every_baseline_entry_names_a_known_owner(guard: ModuleType) -> None:
    entries, owners = guard.parse_baseline((ROOT / guard.BASELINE).read_text(encoding="utf-8"))
    assert owners and all(why.strip() for why in owners.values())
    assert {e["owner"] for e in entries.values()} <= set(owners)


def test_every_allowlist_group_gives_a_reason(guard: ModuleType) -> None:
    groups = guard.parse_allowlist((ROOT / guard.ALLOWLIST).read_text(encoding="utf-8"))
    assert groups and all(g.reason.strip() and g.values for g in groups)


def test_the_vocabulary_is_read_from_every_declaration(guard: ModuleType) -> None:
    """Every catalogued id, condition label, alias, measure, dimension and column is in the vocabulary, so the
    guard grows with the catalog without a code change."""
    registry = load_registry(ROOT)
    vocab = guard.vocabulary(registry)
    for ds in registry:
        assert ds.id in vocab.dataset_ids
        names = [*ds.entry.conditions.labels, *(a.alias for a in ds.entry.conditions.aliases)]
        names += [m.name for m in ds.semantic.measures] + [d.name for d in ds.semantic.dimensions]
        names += [c.name for c in ds.contract.columns] + [m.name for m in ds.semantic.metrics]
        names += [s.measure for s in ds.semantic.series]
        assert all(guard.key(n) in vocab.terms for n in names), ds.id
        for col in ds.contract.columns:
            for later, earlier in col.renamed_labels:
                assert {guard.key(later), guard.key(earlier)} <= set(vocab.terms)


# --------------------------------------------------------------------------------------------- literals and scan


def test_docstrings_literal_types_and_mutant_copies_are_not_code(guard: ModuleType) -> None:
    source = '''
"""Module docstring naming alpha_source."""
from typing import Literal
Kind = Literal["alpha_source", "beta"]
def f():
    """Docstring alpha_source."""
    return "alpha_source", f"read {x} beta"
def x_f__mutmut_1():
    return "alpha_source"
def x_f__mutmut_orig():
    return "beta"
'''
    found = sorted(text for _, text in guard.literals(source))
    assert found == [" beta", "alpha_source", "beta", "read "]


def _vocab(guard: ModuleType) -> object:
    v = guard.Vocabulary()
    v.add("alpha_source", "dataset id")
    v.add("Gamma Fever", "condition label")
    v.add("Region Nine", "place label")
    v.add("year", "column name")
    v.dataset_ids = frozenset({"alpha_source"})
    return v


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        p = tmp_path / "src" / "health_data_registry" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return tmp_path


def test_scan_finds_declared_names_ignoring_case_and_ids_inside_messages(
    guard: ModuleType, tmp_path: Path
) -> None:
    root = _tree(
        tmp_path,
        {
            "a.py": 'X = "gamma  fever"\nY = "see alpha_source for more"\nZ = "alpha_sources"\nW = "REGION NINE"\n',
            "b.py": 'Y = "year"\n',
        },
    )
    allowed = guard.parse_allowlist("generic:\n  - {reason: calendar words, values: [year]}\n")
    hits = guard.scan(root, _vocab(guard), allowed)
    assert sorted(hits) == [
        ("src/health_data_registry/a.py", "alpha_source"),
        ("src/health_data_registry/a.py", "gamma fever"),
        ("src/health_data_registry/a.py", "region nine"),
    ]
    assert hits[("src/health_data_registry/a.py", "alpha_source")].kinds == {"dataset id"}


def test_an_allowlist_group_with_paths_covers_only_those_files(guard: ModuleType, tmp_path: Path) -> None:
    root = _tree(tmp_path, {"a.py": 'Y = "year"\n', "b.py": 'Y = "year"\n'})
    allowed = guard.parse_allowlist(
        "generic:\n  - {reason: r, paths: [src/health_data_registry/a.py], values: [year]}\n"
    )
    assert sorted(guard.scan(root, _vocab(guard), allowed)) == [("src/health_data_registry/b.py", "year")]


def test_an_allowlist_group_needs_a_reason(guard: ModuleType) -> None:
    with pytest.raises(ValueError, match="reason"):
        guard.parse_allowlist("generic:\n  - {values: [year]}\n")


def test_the_schema_enum_allowlist_is_read_from_the_schema(guard: ModuleType) -> None:
    from typing import get_args

    from health_data_registry.registry import MeasureKind

    (group,) = guard.parse_allowlist("schema_enums:\n  - {name: MeasureKind, reason: r}\n")
    assert group.values == frozenset(get_args(MeasureKind))


# ---------------------------------------------------------------------------------------------- baseline


BASE = """# header kept
owners: {builder-a: moves conditions}
findings:
- {file: src/x.py, value: Gamma Fever, count: 2, owner: builder-a}
- {file: src/y.py, value: alpha_source, count: 1, owner: builder-a}
"""


def _hit(guard: ModuleType, path: str, value: str, n: int) -> object:
    return guard.Hit(path, value, {"condition label"}, list(range(1, n + 1)))


def test_compare_reports_new_and_fixed_literals(guard: ModuleType) -> None:
    entries, _ = guard.parse_baseline(BASE)
    hits = {
        ("src/x.py", "gamma fever"): _hit(guard, "src/x.py", "Gamma Fever", 3),
        ("src/z.py", "gamma fever"): _hit(guard, "src/z.py", "Gamma Fever", 1),
    }
    problems = guard.compare(hits, entries)
    assert [p.split(" ", 1)[0] for p in problems] == ["NEW", "FIXED", "NEW"]
    assert "src/x.py:1,2,3" in problems[0] and "3 found, 2 in the baseline" in problems[0]
    assert "src/y.py" in problems[1] and "shrink" in problems[1]
    assert guard.compare({("src/x.py", "gamma fever"): _hit(guard, "src/x.py", "x", 2),
                          ("src/y.py", "alpha_source"): _hit(guard, "src/y.py", "x", 1)}, entries) == []  # fmt: skip


def test_baseline_entries_need_a_listed_owner_a_count_and_no_repeat(guard: ModuleType) -> None:
    with pytest.raises(ValueError, match="not in owners"):
        guard.parse_baseline("owners: {a: b}\nfindings:\n- {file: f, value: v, count: 1, owner: c}\n")
    with pytest.raises(ValueError, match="count"):
        guard.parse_baseline("owners: {a: b}\nfindings:\n- {file: f, value: v, count: 0, owner: a}\n")
    with pytest.raises(ValueError, match="twice"):
        guard.parse_baseline(
            "owners: {a: b}\nfindings:\n- {file: f, value: V, count: 1, owner: a}\n"
            "- {file: f, value: v, count: 1, owner: a}\n"
        )


def test_shrink_lowers_counts_drops_fixed_entries_and_never_adds(guard: ModuleType) -> None:
    hits = {
        ("src/x.py", "gamma fever"): _hit(guard, "src/x.py", "Gamma Fever", 5),
        ("src/new.py", "gamma fever"): _hit(guard, "src/new.py", "Gamma Fever", 1),
    }
    out = guard.shrunk(BASE, hits)
    assert out.startswith("# header kept\n")
    entries, owners = guard.parse_baseline(out)
    assert {k: e["count"] for k, e in entries.items()} == {("src/x.py", "gamma fever"): 2}
    assert owners == {"builder-a": "moves conditions"}
    hits[("src/x.py", "gamma fever")] = _hit(guard, "src/x.py", "Gamma Fever", 1)
    entries, _ = guard.parse_baseline(guard.shrunk(BASE, hits))
    assert {k: e["count"] for k, e in entries.items()} == {("src/x.py", "gamma fever"): 1}


def test_ratchet_refuses_growth_in_a_touched_file_only(guard: ModuleType) -> None:
    base, _ = guard.parse_baseline(BASE)
    grown, _ = guard.parse_baseline(
        BASE.replace("count: 2", "count: 3")
        + "- {file: src/z.py, value: Region Nine, count: 1, owner: builder-a}\n"
    )
    problems = guard.ratchet(base, grown, ["src/x.py", "src/z.py"])
    assert len(problems) == 2 and "grew from 2 to 3" in problems[0] and "grew from 0 to 1" in problems[1]
    # The code in src/x.py and src/z.py did not change: a declaration now names literals it already had.
    assert guard.ratchet(base, grown, ["catalog/some_source.yaml"]) == []
    shrunk, _ = guard.parse_baseline(BASE.replace("count: 2", "count: 1"))
    assert guard.ratchet(base, shrunk, ["src/x.py"]) == []
    assert guard.ratchet({}, base, []) == []


def test_ratchet_needs_a_full_sha_or_says_there_is_no_base(guard: ModuleType) -> None:
    assert guard.main(["ratchet", "--allow-no-base"]) == 0
    assert guard.main(["ratchet"]) == 2
    assert guard.main(["ratchet", "--base", "main"]) == 2
