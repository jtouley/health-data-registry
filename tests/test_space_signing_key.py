"""scripts/space_signing_key.py and the deploy step that runs it: the Space gets a signing key once, never shown."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
REPO = "someone/health-data-registry-mcp"


def _module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "space_signing_key", ROOT / "scripts" / "space_signing_key.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


KEY = _module()


class Refused(RuntimeError):
    """An API error that carries a response, as huggingface_hub's do."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.response = type("Response", (), {"status_code": 403})()


class Space:
    """A fake Hub client: the Space's secret names, and every write it was asked to make."""

    def __init__(self, *names: str, listing_fails: bool = False, write_fails: bool = False) -> None:
        self.names, self.listing_fails, self.write_fails = names, listing_fails, write_fails
        self.writes: list[tuple[str, str, str]] = []

    def get_space_secrets(self, repo_id: str) -> dict[str, object]:
        if self.listing_fails:
            raise Refused("403 Forbidden")
        return {name: object() for name in self.names}

    def add_space_secret(self, repo_id: str, key: str, value: str) -> None:
        self.writes.append((repo_id, key, value))
        if self.write_fails:
            raise Refused(f"403 Forbidden: request body was {value}")


def run(api: Space, capsys: pytest.CaptureFixture[str]) -> str:
    assert KEY.main([REPO], api=api) == 0
    out, err = capsys.readouterr()
    assert err == ""
    for _, _, value in api.writes:
        assert value not in out
    return str(out)


def test_a_space_that_has_the_key_is_left_as_it_is(capsys: pytest.CaptureFixture[str]) -> None:
    api = Space("OTHER", "HDR_SIGNING_KEY")
    assert "left as it is" in run(api, capsys) and api.writes == []


def test_a_space_without_the_key_gets_one_of_64_hex_characters(capsys: pytest.CaptureFixture[str]) -> None:
    api = Space("OTHER")
    out = run(api, capsys)
    ((repo, name, value),) = api.writes
    assert (repo, name) == (REPO, "HDR_SIGNING_KEY") and re.fullmatch(r"[0-9a-f]{64}", value)
    assert out.strip() == "Added HDR_SIGNING_KEY to the Space."
    again = Space()
    run(again, capsys)
    assert again.writes[0][2] != value


def test_nothing_is_written_when_the_secrets_cant_be_listed(capsys: pytest.CaptureFixture[str]) -> None:
    api = Space(listing_fails=True)
    out = run(api, capsys)
    assert api.writes == [] and out.startswith("::warning::") and "Refused, HTTP 403" in out


def test_a_refused_write_warns_without_the_value_and_exits_0(capsys: pytest.CaptureFixture[str]) -> None:
    api = Space(write_fails=True)
    out = run(api, capsys)  # the exception's own text holds the value
    assert len(api.writes) == 1 and out.startswith("::warning::") and "Refused, HTTP 403" in out
    assert "request body" not in out


def test_the_deploy_runs_it_just_before_the_upload_with_the_token_on_that_step_only() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy-space.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["deploy"]
    steps = job["steps"]
    names = [s.get("name") for s in steps]
    at = names.index("Give the Space a signing key if it has none")
    assert names[at + 1] == "Upload space/ as one commit"
    step, upload = steps[at], steps[at + 1]
    assert step["if"] == "steps.gate.outputs.go == 'true'"
    assert step["env"] == {"HF_TOKEN": upload["env"]["HF_TOKEN"]} and "HF_TOKEN" not in job["env"]
    assert step["run"].splitlines() == [
        "space_repo=$(uv run --no-sync python -m health_data_registry.naming space)",
        'uv run --no-sync python scripts/space_signing_key.py "$space_repo"',
    ]
