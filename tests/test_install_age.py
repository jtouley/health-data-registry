"""scripts/install_age.sh: the one pinned, checksum-verified age install that routing.yml and sealed-test.yml share
(#484), never whatever the Ubuntu archive has."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install_age.sh"
TEXT = SCRIPT.read_text(encoding="utf-8")
WORKFLOWS = ROOT / ".github" / "workflows"


def test_the_version_and_its_sha256_are_pinned_together() -> None:
    assert re.search(r'^VERSION="v\d+\.\d+\.\d+"$', TEXT, flags=re.MULTILINE)
    assert re.search(r'^SHA256="[0-9a-f]{64}"$', TEXT, flags=re.MULTILINE)
    assert "sha256sum --check --strict --quiet" in TEXT
    assert "--proto '=https' --proto-redir '=https'" in TEXT
    # The check comes before anything is unpacked or installed.
    assert TEXT.index("sha256sum --check") < TEXT.index("tar -xzf") < TEXT.index("sudo install")


def test_every_decrypting_workflow_installs_age_with_the_script_only() -> None:
    calls = {"routing.yml": 1, "sealed-test.yml": 2}
    for name, want in calls.items():
        text = (WORKFLOWS / name).read_text(encoding="utf-8")
        assert not re.search(r"apt-get install[^\n]*\bage\b", text), name
        runs = [
            s.get("run", "") for job in yaml.safe_load(text)["jobs"].values() for s in job.get("steps", [])
        ]
        assert sum("scripts/install_age.sh" in r for r in runs) == want, name


def test_a_tarball_with_the_wrong_sha256_is_not_installed(tmp_path: Path) -> None:
    # curl stands in with a file that is not age's release; sudo records whether anything was installed.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text(
        '#!/bin/bash\nwhile [ "$#" -gt 0 ]; do [ "$1" = --output ] && { echo junk > "$2"; }; shift; done\n',
        encoding="utf-8",
    )
    (bin_dir / "sudo").write_text('#!/bin/bash\necho "sudo $*" >> "$CALLS"\n', encoding="utf-8")
    for tool in ("curl", "sudo"):
        (bin_dir / tool).chmod(0o755)
    log = tmp_path / "calls.log"
    (tmp_path / "install_age.sh").write_text(TEXT, encoding="utf-8")
    proc = subprocess.run(
        ["/bin/bash", "install_age.sh"],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "CALLS": str(log)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "does not have the pinned sha256" in proc.stderr
    assert not log.exists()  # nothing was installed
