"""space/Dockerfile copies everything the wheel packs, so the Space's `uv sync` can build the package."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _copied() -> set[str]:
    """The top-level paths the final stage copies from the source stage."""
    text = (ROOT / "space" / "Dockerfile").read_text(encoding="utf-8")
    out: set[str] = set()
    for line in text.splitlines():
        if line.startswith("COPY --from=source"):
            for src in re.findall(r"/src/(\S+)", line):
                out.add(src.split("/")[0])
    return out


def test_every_wheel_force_include_is_copied_into_the_space_image() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    forced = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    needed = {src.split("/")[0] for src in forced}
    missing = needed - _copied()
    assert not missing, f"space/Dockerfile doesn't copy {sorted(missing)}, which the wheel force-includes"
