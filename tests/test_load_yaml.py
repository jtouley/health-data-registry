"""hdr.load_yaml: what yaml.safe_load returns, through libyaml's C parser where PyYAML has it."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
import yaml

from health_data_registry import registry as hdr

ROOT = Path(__file__).resolve().parents[1]


def _repo_yaml() -> list[Path]:
    """The YAML the package reads: the catalog, contracts, semantic models, transform/, control plane and CI."""
    dirs = ("catalog", "contracts", "semantic", "transform", "control_plane", "ci", ".github")
    return sorted(
        p for d in dirs for p in (ROOT / d).rglob("*") if p.suffix in (".yaml", ".yml") and p.is_file()
    )


def test_the_c_parser_is_used_where_pyyaml_has_it() -> None:
    assert hdr._YAML_LOADER is (yaml.CSafeLoader if yaml.__with_libyaml__ else yaml.SafeLoader)


def test_every_yaml_file_in_the_repo_loads_to_what_safe_load_gives() -> None:
    files = _repo_yaml()
    assert len(files) > 100  # the catalog, contracts and semantic models are all here
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert hdr.load_yaml(text) == yaml.safe_load(text), path


@pytest.mark.parametrize(
    "text",
    [
        "a: 1\nb: [x, 'y', 2.5, null, true, 2026-12-11]\nc: {d: 'N', e: no, f: 0o17, g: 1_000}\n",
        "- !!str 1\n- ~\n- .inf\n- '-'\n- |\n  two\n  lines\n",
        "",
        "just a string",
    ],
)
def test_types_and_tags_resolve_as_safe_load_does(text: str) -> None:
    assert hdr.load_yaml(text) == yaml.safe_load(text)
    assert hdr.load_yaml(text.encode()) == yaml.safe_load(text.encode())
    assert hdr.load_yaml(io.StringIO(text)) == yaml.safe_load(io.StringIO(text))


@pytest.mark.parametrize(
    "text",
    [
        "a: [1, 2\n",  # unclosed flow sequence
        "a: b: c\n",  # mapping values not allowed here
        "!!python/object/apply:os.system ['true']\n",  # never an arbitrary object
        "a: !!python/name:os.system\n",
        "--- 1\n--- 2\n",  # more than one document
    ],
)
def test_bad_or_unsafe_yaml_raises_the_same_error_class(text: str) -> None:
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load(text)
    with pytest.raises(yaml.YAMLError):
        hdr.load_yaml(text)


def test_the_pure_python_loader_gives_the_same_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """A PyYAML built without libyaml falls back to SafeLoader, with the same results."""
    monkeypatch.setattr(hdr, "_YAML_LOADER", yaml.SafeLoader)
    for path in _repo_yaml()[:20]:
        text = path.read_text(encoding="utf-8")
        assert hdr.load_yaml(text) == yaml.safe_load(text), path


@pytest.mark.parametrize(
    "loader", [yaml.UnsafeLoader, yaml.FullLoader, type("Extra", (yaml.SafeLoader,), {})]
)
def test_only_the_two_safe_loaders_ever_parse(monkeypatch: pytest.MonkeyPatch, loader: type) -> None:
    """A swapped-in loader, even a SafeLoader subclass with constructors of its own, is refused before it parses."""
    monkeypatch.setattr(hdr, "_YAML_LOADER", loader)
    with pytest.raises(TypeError, match="safe loaders"):
        hdr.load_yaml("a: 1\n")
