"""Frozen contract between intake/AI (producer) and the engine (consumer).

Changing DispatchPayload requires sign-off from both developers. After a change, re-export:
    uv run python -m app.contracts
"""

import json
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.enums import Priority, Role

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "docs" / "dispatch_payload.schema.json"
TEMP_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"


class TaskSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    temp_id: str = Field(pattern=TEMP_ID_PATTERN)
    title: str = Field(min_length=1, max_length=300)
    description: str = ""
    role: Role
    deliverable_template: str | None = Field(default=None, max_length=100)
    # Set by code from the roster, never by the LLM. None = assign later.
    assignee_id: int | None = None
    estimated_hours: Decimal | None = Field(default=None, ge=0, le=1000)
    requires_jira: bool = False
    depends_on: list[str] = Field(default_factory=list)


class DispatchPayload(BaseModel):
    """A validated task graph for one request. Guaranteed acyclic with no dangling deps."""

    model_config = ConfigDict(extra="forbid")

    request_id: int
    summary: str = Field(min_length=1)
    priority: Priority
    tasks: list[TaskSpec] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def _validate_graph(self) -> "DispatchPayload":
        ids = [t.temp_id for t in self.tasks]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate temp_id(s): {sorted(dupes)}")
        known = set(ids)
        for t in self.tasks:
            if t.temp_id in t.depends_on:
                raise ValueError(f"task {t.temp_id} depends on itself")
            if len(set(t.depends_on)) != len(t.depends_on):
                raise ValueError(f"task {t.temp_id} lists a dependency twice")
            missing = set(t.depends_on) - known
            if missing:
                raise ValueError(f"task {t.temp_id} depends on unknown temp_id(s): {sorted(missing)}")
        cycle = find_cycle({t.temp_id: t.depends_on for t in self.tasks})
        if cycle:
            raise ValueError(f"dependency cycle: {' -> '.join(cycle)}")
        return self


def find_cycle(deps: dict[str, list[str]]) -> list[str] | None:
    """Return one cycle as a node path (first node repeated at the end), or None."""
    WHITE, GREY, BLACK = 0, 1, 2
    color = dict.fromkeys(deps, WHITE)
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        color[node] = GREY
        stack.append(node)
        for nxt in deps.get(node, []):
            if color.get(nxt) == GREY:
                return [*stack[stack.index(nxt) :], nxt]
            if color.get(nxt) == WHITE:
                found = visit(nxt)
                if found:
                    return found
        stack.pop()
        color[node] = BLACK
        return None

    for n in deps:
        if color[n] == WHITE:
            found = visit(n)
            if found:
                return found
    return None


def export_schema(path: Path = SCHEMA_PATH) -> None:
    text = json.dumps(DispatchPayload.model_json_schema(), indent=2) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    export_schema()
    print(f"wrote {SCHEMA_PATH}")
