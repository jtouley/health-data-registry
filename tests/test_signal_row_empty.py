from __future__ import annotations

from health_data_registry import published


def test_a_series_with_no_week_is_said_and_not_raised() -> None:
    assert published._signal_row([None] * 12, [], 2024, 10)[11].startswith("not checked: no week")
