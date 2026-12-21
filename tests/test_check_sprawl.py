"""scripts/check_sprawl.py: the sprawl ratchet finds what it should, and its baseline only shrinks unless told."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Under mutmut the suite runs in mutants/, which has no scripts/ of its own; load the checkout's.
SOURCE = ROOT.parent if ROOT.name == "mutants" else ROOT
FAST_ONLY = '[tool.check_sprawl]\nchecks = ["test-imports", "fixture-dupes"]\n'


@pytest.fixture
def cs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The script, pointed at a scratch repository in tmp_path with a tests/ package."""
    spec = importlib.util.spec_from_file_location("check_sprawl", SOURCE / "scripts" / "check_sprawl.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    (tmp_path / "pyproject.toml").write_text(FAST_ONLY, encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "tests" / "test_a.py").write_text("X = 1\n", encoding="utf-8")
    return mod


def write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def run(cs: ModuleType, monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["check_sprawl.py", *args])
    return int(cs.main())


def baseline(root: Path) -> dict[str, Any]:
    return dict(json.loads((root / ".sprawl-baseline.json").read_text(encoding="utf-8")))


def test_a_name_starting_test_that_is_no_test_module_is_not_a_finding(cs: ModuleType, tmp_path: Path) -> None:
    write(tmp_path, "tests/test_b.py", "from pkg.health import test_connection\nfrom tests.test_a import X\n")
    assert cs.check_test_imports(tmp_path / "tests") == {"tests/test_b.py -> test_a"}


def test_relative_importlib_and_helper_imports_of_a_test_module_are_found(
    cs: ModuleType, tmp_path: Path
) -> None:
    write(tmp_path, "tests/test_b.py", "from . import test_a\n")
    write(tmp_path, "tests/test_c.py", "from .test_a import X\n")
    write(tmp_path, "tests/test_d.py", 'import importlib\nm = importlib.import_module("tests.test_a")\n')
    write(tmp_path, "tests/b_helpers.py", "from tests.test_a import X\n")
    write(tmp_path, "tests/sub/__init__.py", "")
    write(tmp_path, "tests/sub/test_e.py", "from ..test_a import X\n")
    assert cs.check_test_imports(tmp_path / "tests") == {
        "tests/test_b.py -> test_a",
        "tests/test_c.py -> test_a",
        "tests/test_d.py -> test_a",
        "tests/b_helpers.py -> test_a",
        "tests/sub/test_e.py -> test_a",
    }


def test_a_module_importing_itself_by_name_is_not_a_finding(cs: ModuleType, tmp_path: Path) -> None:
    write(tmp_path, "tests/test_b.py", 'import sys\nimport tests.test_b\nsys.modules["tests.test_b"]\n')
    assert cs.check_test_imports(tmp_path / "tests") == set()


def test_a_module_whose_name_ends_in_a_test_modules_name_importing_it_is_a_finding(
    cs: ModuleType, tmp_path: Path
) -> None:
    # Both names end in test_app; only the file itself is excluded, not every file whose dotted name ends the same.
    write(tmp_path, "tests/test_app.py", "X = 1\n")
    write(tmp_path, "tests/smoke_test_app.py", "import test_app\n")
    write(tmp_path, "tests/sub/__init__.py", "")
    write(tmp_path, "tests/sub/test_app.py", "import test_app\n")
    assert cs.check_test_imports(tmp_path / "tests") == {
        "tests/smoke_test_app.py -> test_app",
        "tests/sub/test_app.py -> test_app",
    }


def completed(stdout: str, returncode: int) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


@pytest.mark.parametrize(
    "stdout",
    [
        "ERROR collecting tests/test_broken.py\n",
        "==== 1 error in 0.52s ====\n",
        "Fixture name: f, location: tests/conftest.py:3\n2 errors in 3.10s\n",
    ],
)
def test_dead_fixtures_fails_on_a_collection_error_even_when_pytest_exits_0(
    cs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout: str
) -> None:
    # pytest-deadfixtures 4.0.1 returns 0 or 11 whatever happened during collection.
    monkeypatch.setattr(cs.subprocess, "run", lambda *a, **k: completed(stdout, 0))
    with pytest.raises(SystemExit, match="dead-fixtures failed"):
        cs.check_dead_fixtures(tmp_path / "tests")


def test_dead_fixtures_reads_the_fixtures_reported_dead(
    cs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = "Fixture name: spare, location: tests/conftest.py:12\n"
    monkeypatch.setattr(cs.subprocess, "run", lambda *a, **k: completed(out, 11))
    assert cs.check_dead_fixtures(tmp_path / "tests") == {"tests/conftest.py::spare"}


def test_repeated_dead_code_findings_in_one_file_each_get_a_key(
    cs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    line = "tests/test_a.py:{n}: unreachable code after 'raise' (100% confidence)\n"
    out = line.format(n=4) + line.format(n=9) + "tests/test_a.py:12: unused variable 'v' (60% confidence)\n"
    write(tmp_path, "pyproject.toml", FAST_ONLY + 'dead_code_kinds = ["function", "unreachable"]\n')
    monkeypatch.setattr(cs.subprocess, "run", lambda *a, **k: completed(out, 3))
    assert cs.check_dead_code(tmp_path) == {
        "tests/test_a.py: unreachable code after 'raise'",
        "tests/test_a.py: unreachable code after 'raise' #2",
    }


def test_update_drops_fixed_keys_and_never_adds_new_ones(
    cs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write(tmp_path, "tests/test_b.py", "from tests.test_a import X\n")
    write(tmp_path, ".sprawl-baseline.json", json.dumps({"test-imports": ["tests/test_gone.py -> test_a"]}))
    assert run(cs, monkeypatch, "--update") == 0
    assert baseline(tmp_path)["test-imports"] == []
    out = capsys.readouterr().out
    assert "test-imports: - tests/test_gone.py -> test_a" in out
    assert "1 new finding(s) NOT added" in out
    assert run(cs, monkeypatch) == 1  # the new import still fails


def test_accept_new_adds_new_keys_and_says_so(
    cs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write(tmp_path, "tests/test_b.py", "from tests.test_a import X\n")
    assert run(cs, monkeypatch, "--accept-new") == 0
    assert baseline(tmp_path)["test-imports"] == ["tests/test_b.py -> test_a"]
    assert "+ tests/test_b.py -> test_a   <-- NEW DEBT ACCEPTED" in capsys.readouterr().out
    assert run(cs, monkeypatch) == 0


@pytest.mark.parametrize(
    ("path", "change"),
    [
        ("pyproject.toml", FAST_ONLY + "\n[tool.vulture]\nmin_confidence = 100\n"),
        (".jscpd.json", '{"minTokens": 100000}'),
    ],
)
def test_a_changed_setting_fails_until_accept_new_records_it(
    cs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, change: str
) -> None:
    assert run(cs, monkeypatch, "--accept-new") == 0
    assert run(cs, monkeypatch) == 0
    write(tmp_path, path, change)
    assert run(cs, monkeypatch) == 1
    assert run(cs, monkeypatch, "--update") == 0  # --update keeps the recorded digest
    assert run(cs, monkeypatch) == 1
    assert run(cs, monkeypatch, "--accept-new") == 0
    assert run(cs, monkeypatch) == 0


def test_a_deleted_settings_digest_fails_and_only_accept_new_records_one(
    cs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(cs, monkeypatch, "--accept-new") == 0
    recorded = baseline(tmp_path)
    del recorded[cs.SETTINGS_KEY]
    write(tmp_path, ".sprawl-baseline.json", json.dumps(recorded))
    write(tmp_path, ".jscpd.json", '{"minTokens": 100000}')  # loosened in the same change
    capsys.readouterr()
    assert run(cs, monkeypatch) == 1
    assert "is missing from .sprawl-baseline.json" in capsys.readouterr().out
    assert run(cs, monkeypatch, "--update") == 0
    assert cs.SETTINGS_KEY not in baseline(tmp_path)  # --update never records a digest
    assert run(cs, monkeypatch) == 1
    assert run(cs, monkeypatch, "--accept-new") == 0
    assert run(cs, monkeypatch) == 0


def test_a_settings_change_is_reported_with_the_other_failures(
    cs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(cs, monkeypatch, "--accept-new") == 0
    write(tmp_path, "tests/test_b.py", "from tests.test_a import X\n")
    write(tmp_path, ".jscpd.json", '{"minTokens": 100000}')
    capsys.readouterr()
    assert run(cs, monkeypatch) == 1
    out = capsys.readouterr().out
    assert "+ tests/test_b.py -> test_a" in out
    assert "does not match .sprawl-baseline.json" in out


def test_an_unknown_check_name_in_settings_fails(
    cs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path, "pyproject.toml", '[tool.check_sprawl]\nchecks = ["test-imports", "dead-cod"]\n')
    with pytest.raises(SystemExit, match="unknown name"):
        run(cs, monkeypatch)


def test_an_unknown_only_name_fails(cs: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit, match="unknown or disabled"):
        run(cs, monkeypatch, "--only", "test-imports,dead-code")


def test_a_fixed_key_still_in_the_baseline_fails(
    cs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path, ".sprawl-baseline.json", json.dumps({"test-imports": ["tests/test_gone.py -> test_a"]}))
    assert run(cs, monkeypatch) == 1
