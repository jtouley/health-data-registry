"""verify-main-ci.yml's one step, run as bash with a made-up `gh` and `sleep`: it passes only a commit on main whose
CI passed, waits only for a used-up API allowance, and fails on every other answer."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

STEP = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "verify-main-ci.yml"
LIMIT = "gh: API rate limit exceeded for installation. (HTTP 403)"
OTHER = "gh: Not Found (HTTP 404)"
GH = """#!/usr/bin/env bash
n=$(cat "$FAKE/n" 2>/dev/null || echo 0); echo $((n + 1)) > "$FAKE/n"
answer=$(sed -n "$((n + 1))p" "$FAKE/answers")
case "$answer" in gh:*) echo '{"message": "refused"}'; echo "$answer" >&2; exit 1 ;; *) echo "$answer" ;; esac
"""


def _verify(tmp_path: Path, *answers: str) -> tuple[int, int, list[int]]:
    """The step's exit code, the requests made, and the seconds waited before each repeat."""
    (tmp_path / "answers").write_text("\n".join(answers) + "\n")
    for name, body in {"gh": GH, "sleep": '#!/usr/bin/env bash\necho "$1" >> "$FAKE/slept"\n'}.items():
        (tmp_path / name).write_text(body)
        (tmp_path / name).chmod(0o755)
    (check,) = yaml.safe_load(STEP.read_text(encoding="utf-8"))["jobs"].values()
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "FAKE": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_SHA": "a" * 40,
        "REF": "main",
        "REQUIRE_TAG": "false",
        "OUTCOME": "Nothing published.",
    }
    (tmp_path / "step.sh").write_text(check["steps"][-1]["run"], encoding="utf-8")
    done = subprocess.run(["/bin/bash", "-e", "step.sh"], env=env, cwd=tmp_path, check=False, timeout=30)
    slept = tmp_path / "slept"
    waits = [int(s) for s in slept.read_text().split()] if slept.exists() else []
    asked = tmp_path / "n"
    return done.returncode, int(asked.read_text()) if asked.exists() else 0, waits


@pytest.mark.parametrize(
    ("answers", "passes"),
    [
        (("identical", "1"), True),
        (("behind", "2"), True),
        (("ahead", "1"), False),
        (("diverged", "1"), False),
        (("identical", "0"), False),
        (("", "1"), False),
        (("identical", ""), False),
    ],
)
def test_only_a_commit_on_main_that_passed_ci(tmp_path: Path, answers: tuple[str, ...], passes: bool) -> None:
    code, _, waits = _verify(tmp_path, *answers)
    assert (code == 0) is passes and not waits


def test_a_used_up_allowance_is_waited_out_on_either_question(tmp_path: Path) -> None:
    code, asked, waits = _verify(tmp_path, LIMIT, "identical", LIMIT, LIMIT, "1")
    assert (code, asked) == (0, 5)
    assert len(waits) == 3 and all(w > 0 for w in waits)


@pytest.mark.parametrize("before", [(), (LIMIT, LIMIT, "identical"), (LIMIT,) * 5 + ("identical",)])
def test_waiting_ends_and_fits_the_jobs_time_limit(tmp_path: Path, before: tuple[str, ...]) -> None:
    """Whichever question is refused, and with waits already spent on the first one."""
    code, _, waits = _verify(tmp_path, *before, *[LIMIT] * 20)
    assert code != 0 and len(waits) == 5
    (check,) = yaml.safe_load(STEP.read_text(encoding="utf-8"))["jobs"].values()
    assert sum(waits) < check["timeout-minutes"] * 60


@pytest.mark.parametrize(
    "answers", [(OTHER, "identical", "1"), ("identical", OTHER, "1"), (LIMIT, OTHER, "1")]
)
def test_any_other_refusal_fails_at_once(tmp_path: Path, answers: tuple[str, ...]) -> None:
    code, asked, _ = _verify(tmp_path, *answers)
    assert code != 0 and asked == answers.index(OTHER) + 1
