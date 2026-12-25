"""The smoke journey runs offline, and this enforces it: any socket connection off this machine fails the test.

HDR_HUB=off and HDR_FETCH_AT_RUN_TIME=0 (set by the autouse fixture in tests/conftest.py) are switches a code
path could ignore. Here a stray fetch to a publisher, the hub or anywhere else raises instead of quietly reading
live data, so a smoke result can only come from the synthetic lake.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.offline_helpers import block_network


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    block_network(monkeypatch)
    yield
