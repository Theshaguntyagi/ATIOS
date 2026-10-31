import json

import pytest
from pydantic import ValidationError

from app.contracts import SCHEMA_PATH, DispatchPayload, find_cycle
from tests.conftest import payload


def test_valid_diamond_graph():
    p = DispatchPayload.model_validate(
        payload(1, {"brief": [], "copy": ["brief"], "design": ["brief"], "qa": ["copy", "design"]})
    )
    assert len(p.tasks) == 4


@pytest.mark.parametrize(
    "deps, message",
    [
        ({"a": ["a"]}, "depends on itself"),
        ({"a": ["ghost"]}, "unknown temp_id"),
        ({"a": ["c"], "b": ["a"], "c": ["b"]}, "dependency cycle"),
        ({"a": [], "b": ["a", "a"]}, "dependency twice"),
    ],
)
def test_invalid_graphs_rejected(deps, message):
    with pytest.raises(ValidationError, match=message):
        DispatchPayload.model_validate(payload(1, deps))


def test_duplicate_temp_ids_rejected():
    data = payload(1, {"a": []})
    data["tasks"].append(dict(data["tasks"][0]))
    with pytest.raises(ValidationError, match="duplicate temp_id"):
        DispatchPayload.model_validate(data)


def test_unknown_fields_rejected():
    # e.g. the LLM inventing "suggested_assignee_email" must fail, not be silently dropped
    data = payload(1, {"a": []})
    data["tasks"][0]["suggested_assignee_email"] = "made.up@x.com"
    with pytest.raises(ValidationError, match="Extra inputs"):
        DispatchPayload.model_validate(data)


def test_empty_task_list_rejected():
    with pytest.raises(ValidationError):
        DispatchPayload.model_validate(payload(1, {}))


def test_find_cycle_returns_path():
    assert find_cycle({"a": ["b"], "b": ["a"]}) in (["a", "b", "a"], ["b", "a", "b"])
    assert find_cycle({"a": [], "b": ["a"]}) is None


def test_exported_schema_is_current():
    """The frozen contract file must match the code. Re-export: uv run python -m app.contracts"""
    on_disk = json.loads(SCHEMA_PATH.read_text("utf-8"))
    assert on_disk == DispatchPayload.model_json_schema()
