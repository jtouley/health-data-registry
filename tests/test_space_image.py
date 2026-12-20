"""space/Dockerfile copies every path the wheel build reads, to the same place, so the Space's `uv sync` builds."""

from __future__ import annotations

import posixpath
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def copies(dockerfile: str) -> list[tuple[str, str]]:
    """(source under /src, path in the working directory) for each source of each `COPY --from=source` line.

    Continuation lines (a trailing backslash) are joined first, and flags may come in any order. A source copied
    to a directory (a destination ending in "/", or several sources) lands under its own base name there.
    """
    joined = re.sub(r"\\\n", " ", dockerfile)
    out = []
    for line in joined.splitlines():
        words = line.split()
        if not words or words[0] != "COPY" or "--from=source" not in words:
            continue
        args = [w for w in words[1:] if not w.startswith("--")]
        *sources, dest = args
        into_dir = dest.endswith("/") or len(sources) > 1
        dest = posixpath.normpath(dest)
        for src in sources:
            assert src.startswith("/src/"), f"a COPY from the source stage reads outside /src: {src}"
            rel = posixpath.normpath(src.removeprefix("/src/"))
            out.append(
                (rel, posixpath.normpath(posixpath.join(dest, posixpath.basename(rel))) if into_dir else dest)
            )
    return out


def covered(path: str, copied: list[tuple[str, str]]) -> bool:
    """`path` (relative to the project root) reaches the same place in the image: copied itself, or inside a copied
    folder that lands under its own name."""
    for src, dest in copied:
        if path == src and dest == path:
            return True
        if path.startswith(src + "/") and dest == src:
            return True
    return False


def wheel_inputs() -> list[str]:
    """Every path the wheel build reads from the project root: the readme, the licence files, the packages and the
    force-included paths."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel = project["tool"]["hatch"]["build"]["targets"]["wheel"]
    return [
        "pyproject.toml",
        project["project"]["readme"],
        *project["project"]["license-files"],
        *wheel["packages"],
        *wheel["force-include"],
    ]


def test_every_wheel_input_is_copied_to_the_same_place_in_the_space_image() -> None:
    copied = copies((ROOT / "space" / "Dockerfile").read_text(encoding="utf-8"))
    missing = [p for p in wheel_inputs() if not covered(p, copied)]
    assert not missing, (
        f"space/Dockerfile doesn't copy {missing} to the same path, which the wheel build reads"
    )


def test_a_copy_of_a_sibling_file_or_to_another_place_does_not_count() -> None:
    sibling = copies(
        "COPY --from=source --chown=user /src/config/branch_keep.yaml ./config/branch_keep.yaml\n"
    )
    assert not covered("config/condition_matching.yaml", sibling)
    elsewhere = copies("COPY --from=source /src/config ./etc/config\n")
    assert not covered("config/condition_matching.yaml", elsewhere)
    folder = copies("COPY --chown=user --from=source /src/config ./config\n")
    assert covered("config/condition_matching.yaml", folder)


def test_continuation_lines_and_several_sources_are_read() -> None:
    copied = copies("COPY --from=source --chown=user /src/pyproject.toml \\\n    /src/NOTICE ./\n")
    assert covered("pyproject.toml", copied)
    assert covered("NOTICE", copied)
