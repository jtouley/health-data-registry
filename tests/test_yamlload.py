"""The package reads YAML through libyaml's safe loader when PyYAML has it (yamlload.safe_load), for speed. These
tests hold it to the pure-Python safe loader: the same values for every file it reads, and the same refusals."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from health_data_registry import registry, yamlload

REPO = Path(__file__).resolve().parents[1]
FILES = sorted(
    p.relative_to(REPO)
    for folder in ("catalog", "contracts", "semantic", "control_plane", "config", "transform")
    for p in (REPO / folder).rglob("*.y*ml")
    if not {"dbt_packages", "target", "logs"} & set(p.relative_to(REPO).parts)  # not ours, or not committed
)


def test_libyaml_is_installed() -> None:
    """Every wheel we install ships libyaml, so the package takes the fast path here and in CI."""
    assert hasattr(yaml, "CSafeLoader")


@pytest.mark.parametrize("path", FILES, ids=str)
def test_every_registry_file_reads_the_same_through_both_safe_loaders(path: Path) -> None:
    text = (REPO / path).read_text(encoding="utf-8")
    fast = yamlload.safe_load(text)
    assert fast == yaml.load(text, Loader=yaml.SafeLoader)
    assert repr(fast) == repr(yaml.load(text, Loader=yaml.SafeLoader))  # same types too (1 vs 1.0 vs True)


def test_there_are_files_to_compare() -> None:
    assert {p.parts[0] for p in FILES} >= {"catalog", "contracts", "semantic", "transform"}


def test_without_libyaml_it_reads_with_the_pure_python_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "a: 1\nb: [x, 2.5, true, null]\nc: '2026-12-01'\n"
    fast = yamlload.safe_load(text)
    monkeypatch.delattr(yaml, "CSafeLoader")
    assert yamlload.safe_load(text) == fast == {"a": 1, "b": ["x", 2.5, True, None], "c": "2026-12-01"}


@pytest.mark.parametrize("libyaml", [True, False])
def test_both_paths_refuse_python_objects(monkeypatch: pytest.MonkeyPatch, libyaml: bool) -> None:
    if not libyaml:
        monkeypatch.delattr(yaml, "CSafeLoader")
    with pytest.raises(yaml.YAMLError):
        yamlload.safe_load("!!python/object/apply:os.system ['true']\n")


def test_a_broken_file_is_a_registry_error_naming_it(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("a: [1, 2\n", encoding="utf-8")
    with pytest.raises(registry.RegistryError, match="bad.yaml: not valid YAML"):
        registry._yaml(bad)
