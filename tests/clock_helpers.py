"""A machine whose own clock is not UTC, as a maintainer's is: a time read in local time then shows."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest


@contextmanager
def local_clock() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", "EST5")
        time.tzset()
        try:
            yield
        finally:
            mp.undo()
            time.tzset()
