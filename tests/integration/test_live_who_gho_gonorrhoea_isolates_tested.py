"""Live contract test for who_gho_gonorrhoea_isolates_tested. WHO data is never stored."""

from __future__ import annotations

import pytest

from tests.integration import _who_live

pytestmark = pytest.mark.network


def test_the_publisher_still_serves_what_the_contract_reads() -> None:
    _who_live.check("who_gho_gonorrhoea_isolates_tested")
