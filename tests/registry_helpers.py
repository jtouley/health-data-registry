"""Private copies of selected checkout inputs for tests that edit registry files."""

import shutil
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def copy_datasets(root: Path, *datasets: str) -> None:
    """Copy the catalog, contract and semantic model for each source the test loads."""
    for folder, suffix in (("catalog", "yaml"), ("contracts", "odcs.yaml"), ("semantic", "yaml")):
        (root / folder).mkdir(parents=True, exist_ok=True)
        for dataset in datasets:
            path = Path(folder) / f"{dataset}.{suffix}"
            shutil.copyfile(REPO / path, root / path)
