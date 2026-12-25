"""A dbt model's SQL, rendered so it runs on in-memory DuckDB relations (test_live_models, test_every_source_read)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import jinja2


def render(
    text: str, *, ref: Callable[[str], str], source: str, variables: dict[str, Any], prelude: str = ""
) -> str:
    """The model as Jinja renders it: ref() and source() name the given relations, config() is empty and var() reads
    `variables`, else its default. `prelude` holds macro definitions the model calls."""
    env = jinja2.Environment(
        undefined=jinja2.StrictUndefined,
        autoescape=jinja2.select_autoescape(enabled_extensions=(), default_for_string=False),  # SQL, not HTML
    )
    return env.from_string(prelude + text).render(
        source=lambda _schema, _name: source,
        ref=ref,
        config=lambda **_kw: "",
        var=lambda name, default=None: variables.get(name, default),
    )
