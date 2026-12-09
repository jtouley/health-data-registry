"""registry.load_yaml: PyYAML's libyaml safe loader where installed, the pure-Python one otherwise (#489)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import registry
from health_data_registry.registry import RegistryError, load_registry, load_yaml

ROOT = Path(__file__).resolve().parents[1]
FOLDERS = ("catalog", "contracts", "semantic", "control_plane", "transform/models")


def _repo_yaml() -> list[Path]:
    return sorted(p for d in FOLDERS for p in (ROOT / d).rglob("*.y*ml") if p.is_file())


def test_the_fast_loader_is_installed() -> None:
    """CI's wheel has libyaml; without it every registry load falls back to the pure-Python parser, several times
    slower (the Tests jobs went from about 4 to 12-15 minutes under coverage)."""
    assert yaml.__with_libyaml__
    assert hasattr(yaml, "CSafeLoader")


def test_both_loaders_build_the_same_document_from_every_repo_yaml_file() -> None:
    files = _repo_yaml()
    assert len(files) > 100  # the folders moved or the glob is wrong: nothing would be compared
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert load_yaml(text) == yaml.safe_load(text), path


def test_the_fast_loader_is_the_one_used(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    real = yaml.load

    def spy(stream: str, **kw: Any) -> Any:
        seen.append(kw["Loader"])
        return real(stream, **kw)

    monkeypatch.setattr(yaml, "load", spy)
    assert load_yaml("a: [1, 2]\n") == {"a": [1, 2]}
    assert seen == [yaml.CSafeLoader]


def test_without_libyaml_it_is_plain_safe_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(yaml, "CSafeLoader")
    assert load_yaml("a: 1\nb: [x, 'y']\nc: 2026-12-09\n") == yaml.safe_load(
        "a: 1\nb: [x, 'y']\nc: 2026-12-09\n"
    )
    with pytest.raises(yaml.YAMLError):
        load_yaml("!!python/object/apply:os.system ['true']\n")


@pytest.mark.parametrize(
    "text",
    [
        "!!python/object/apply:os.system ['true']\n",
        "!!python/name:os.system\n",
        "a: !!python/tuple [1, 2]\n",
    ],
)
def test_unsafe_tags_are_refused_as_by_safe_load(text: str) -> None:
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load(text)
    with pytest.raises(yaml.YAMLError):
        load_yaml(text)


def test_invalid_yaml_in_the_registry_is_still_a_registry_error(tmp_path: Path) -> None:
    path = tmp_path / "broken.yaml"
    path.write_text("a: [1, 2\n", encoding="utf-8")
    with pytest.raises(RegistryError, match="not valid YAML"):
        registry._yaml(path)


def test_the_real_registry_loads_the_same_with_either_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    fast = load_registry(ROOT)
    monkeypatch.delattr(yaml, "CSafeLoader")
    slow = load_registry(ROOT)
    assert list(fast.datasets) == list(slow.datasets)
    for ds_id, a in fast.datasets.items():
        b = slow.datasets[ds_id]
        assert (a.entry, a.contract, a.semantic, a.contract_sha256) == (
            b.entry,
            b.contract,
            b.semantic,
            b.contract_sha256,
        )
