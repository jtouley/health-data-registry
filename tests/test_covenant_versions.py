"""`covenant versions` runs beside the contract-version check (.github/workflows/covenant-versions.yml): advisory,
with covenant pinned to one full commit in tools/covenant. Nothing here needs covenant installed."""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import contract_check

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "covenant" / "covenant_versions.py"
REPOSITORY = "https://github.com/jtouley/covenant"


def _workflow(name: str) -> dict[Any, Any]:
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))


def test_ci_result_does_not_wait_for_covenant() -> None:
    assert "covenant" not in str(_workflow("ci.yml")["jobs"])


def test_the_workflow_installs_the_one_locked_commit() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    block = text.split("# /// script\n", 1)[1].split("# ///\n", 1)[0]
    metadata = tomllib.loads("".join(line[2:] or "\n" for line in block.splitlines(keepends=True)))
    source = metadata["tool"]["uv"]["sources"]["odcs-covenant"]
    assert source["git"] == REPOSITORY and re.fullmatch(r"[0-9a-f]{40}", source["rev"])
    lock = tomllib.loads(SCRIPT.with_name(f"{SCRIPT.name}.lock").read_text(encoding="utf-8"))
    packages = {p["name"]: p["source"] for p in lock["package"]}
    assert packages["odcs-covenant"] == {"git": f"{REPOSITORY}?rev={source['rev']}#{source['rev']}"}
    assert "covenant" not in packages  # PyPI's project of that name is someone else's
    runs = [step.get("run", "") for step in _workflow("covenant-versions.yml")["jobs"]["compare"]["steps"]]
    assert any("uv sync --locked --script tools/covenant/covenant_versions.py" in run for run in runs)


ACCEPTS = (
    "every changed contract carries the version bump it needs\n"  # covenant's own lines, at the pinned commit
)
REFUSES = "FAIL a: bump it\n"


def _printed_by_contract_check(
    case: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[int, str]:
    """contract_check's real exit code and output for one outcome."""

    def check(*_: object) -> tuple[list[str], list[str]]:
        if case == "could not run":
            raise ValueError("no such commit")
        return (["a: bump it"] if case == "refuses" else []), []

    monkeypatch.setattr(contract_check, "check", check)
    code = contract_check.main(["--base", "" if case == "no base" else "HEAD", "--root", str(ROOT)])
    printed = capsys.readouterr()
    return code, printed.out + printed.err


@pytest.mark.parametrize(
    ("covenant", "covenant_output", "ours", "says", "passes"),
    [
        (0, ACCEPTS, "accepts", "accepts (exit 0); contract_check accepts", True),
        (0, ACCEPTS, "refuses", "accepts (exit 0); contract_check refuses", True),
        (1, REFUSES, "accepts", "refuses (exit 1); contract_check accepts", False),
        (1, REFUSES, "could not run", "refuses (exit 1); contract_check did not judge", False),
        (1, REFUSES, "no base", "refuses (exit 1); contract_check did not judge", False),
        (1, "covenant versions: broke\n", "refuses", "did not judge (exit 1); contract_check refuses", False),
        (1, REFUSES + "Traceback (most recent call last):\n", "accepts", "did not judge (exit 1)", False),
        (0, "usage: covenant\n", "accepts", "did not judge (exit 0)", False),
        (0, ACCEPTS + "x\n" * 60000, "accepts", "accepts (exit 0); contract_check accepts", True),
    ],
)
def test_the_workflow_reads_each_verdict(
    covenant: int,
    covenant_output: str,
    ours: str,
    says: str,
    passes: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The workflow's two check steps as written, with a stand-in `uv` that prints what each checker would."""
    ours_code, ours_output = _printed_by_contract_check(ours, monkeypatch, capsys)
    (tmp_path / "covenant").write_text(covenant_output, encoding="utf-8")
    (tmp_path / "ours").write_text(ours_output, encoding="utf-8")
    (tmp_path / "uv").write_text(
        "#!/bin/bash\n"
        f'case "$*" in *covenant_versions.py*) cat "{tmp_path}/covenant"; exit {covenant};; esac\n'
        f'cat "{tmp_path}/ours"; exit {ours_code}\n',
        encoding="utf-8",
    )
    (tmp_path / "uv").chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "MERGE_BASE": "0" * 40,
    }
    steps = {s.get("name"): s for s in _workflow("covenant-versions.yml")["jobs"]["compare"]["steps"]}

    def run(name: str) -> subprocess.CompletedProcess[str]:
        (tmp_path / "step.sh").write_text(steps[name]["run"], encoding="utf-8")
        return subprocess.run(
            ["/bin/bash", "-e", "step.sh"], env=env, cwd=tmp_path, capture_output=True, text=True
        )

    assert run("contract_check, before covenant is installed").returncode == 0
    env["OURS_CODE"] = (tmp_path / "output").read_text(encoding="utf-8").strip().removeprefix("code=")
    done = run("covenant, and both verdicts side by side")
    assert (done.returncode == 0) is passes, done.stdout
    assert says in done.stdout
    agree = "accepts (exit 0); contract_check accepts" in says
    assert ("::warning::" in done.stdout.split("::\n")[-1]) is not agree
    cut = "Output cut at 100000 bytes" in (tmp_path / "summary").read_text(encoding="utf-8")
    assert cut is (len(covenant_output) > 100000)
