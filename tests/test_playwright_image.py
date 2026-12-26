"""The browser jobs (drift-check.yml, sitemaps.yml, fill-private.yml, dashboard-scan.yml,
document-watch.yml, refresh.yml) run in Playwright's own
container image, pinned by digest, so
Chromium comes with the image and `playwright install` never downloads an unverified browser (#348). The image's tag
must be the Playwright version uv.lock pins: the Python package looks for the Chromium revision of its own version in
 PLAYWRIGHT_BROWSERS_PATH."""

from __future__ import annotations

import pathlib
import re
import tomllib
from typing import Any

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
BROWSER_JOBS = [
    ("drift-check.yml", "drift"),
    ("sitemaps.yml", "snapshot"),
    ("fill-private.yml", "fill"),
    ("fill-dashboards.yml", "fill"),
    ("document-watch.yml", "watch"),
    ("refresh.yml", "notes"),
    ("dashboard-scan.yml", "scan"),
    ("dashboard-scan.yml", "trial"),
    ("dashboard-scan.yml", "crawl"),
    ("dashboard-scan.yml", "crawl-shared"),
    ("keep-live.yml", "keep"),
]
IMAGE = re.compile(r"mcr\.microsoft\.com/playwright/python:v(\d+\.\d+\.\d+)-noble@sha256:[0-9a-f]{64}")


def locked_playwright() -> str:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    (version,) = {p["version"] for p in lock["package"] if p["name"] == "playwright"}
    return str(version)


def job(workflow: str, name: str) -> dict[str, Any]:
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    return dict(data["jobs"][name])


@pytest.mark.parametrize(("workflow", "name"), BROWSER_JOBS)
def test_the_browser_job_runs_in_playwrights_image_for_the_locked_version(workflow: str, name: str) -> None:
    image = job(workflow, name)["container"]["image"]
    match = IMAGE.fullmatch(image)
    assert match, f"{workflow} pins Playwright's python image by digest: {image}"
    assert match.group(1) == locked_playwright(), f"{workflow}: bump the image with uv.lock's Playwright"


@pytest.mark.parametrize(("workflow", "name"), BROWSER_JOBS)
def test_the_browser_job_downloads_no_browser(workflow: str, name: str) -> None:
    runs = "\n".join(s.get("run", "") for s in job(workflow, name)["steps"])
    assert "playwright install" not in runs
    assert "--extra browser" in runs


def test_no_workflow_downloads_a_browser() -> None:
    for path in WORKFLOWS.glob("*.yml"):
        assert "playwright install" not in path.read_text(encoding="utf-8"), path.name
