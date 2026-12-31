"""No answer names one of a contract's own fields (#1064). Real declarations; no rows are read."""

from __future__ import annotations

import re

from health_data_registry import tools
from health_data_registry.registry import load_registry

_FIELDS = re.compile(r"openQuestions|idDimensions")


def test_no_answer_over_the_whole_registry_names_a_contract_field() -> None:
    registry = load_registry()
    answers: dict[str, object] = {"sources": tools.list_sources(registry)}
    for ds in registry:
        for fmt in ("csv", "json"):
            answers[f"describe {ds.id} {fmt}"] = tools.describe_dataset(registry, ds.id, fmt=fmt)
            answers[f"caveats {ds.id} {fmt}"] = tools.list_caveats(registry, None, source_id=ds.id, fmt=fmt)
    assert not [name for name, said in answers.items() if _FIELDS.search(str(said))]
