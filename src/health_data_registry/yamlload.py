"""One safe YAML reader for the package: libyaml's safe loader where PyYAML was built with it, else the pure-Python
one.

Both are safe loaders with the same resolver and constructor, so a file reads to the same values either way
(tests/test_yamlload.py checks every file in the registry); the C one is about ten times faster. The registry alone is
read on every server start, validate, refresh and decide, and the test suite reads it more than a thousand times.
"""

from __future__ import annotations

from typing import Any

import yaml


def safe_load(text: str | bytes) -> Any:
    """yaml.safe_load, through libyaml when it is there (every wheel we install has it)."""
    if hasattr(yaml, "CSafeLoader"):
        return yaml.load(text, Loader=yaml.CSafeLoader)
    return yaml.safe_load(text)
