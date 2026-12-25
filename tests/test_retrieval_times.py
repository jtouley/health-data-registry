"""A private store's provenance date is the latest retrieval time by the moment it names, never by its text (#99)."""

from __future__ import annotations

from health_data_registry.query import by_time


def test_times_are_parsed_before_they_are_ordered() -> None:
    stamps = [
        "2026-01-02T03:00:00.5+00:00",
        "2026-01-02T00:00:00Z",
        "2026-01-01T23:30:00-05:00",  # 04:30 UTC on the 2nd: the latest, though its text sorts first
        "not a time",
        "",
    ]
    assert by_time(stamps) == [
        "2026-01-02T00:00:00Z",
        "2026-01-02T03:00:00.5+00:00",
        "2026-01-01T23:30:00-05:00",
    ]


def test_a_time_without_an_offset_is_read_as_utc() -> None:
    assert by_time(["2026-01-02T01:00:00", "2026-01-02T00:30:00+00:00"]) == [
        "2026-01-02T00:30:00+00:00",
        "2026-01-02T01:00:00",
    ]
