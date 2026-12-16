"""Deterministic, bounded role context for future agent activation.

This module only formats already-authorized runtime records. It never reads
conversation history and never invokes a model.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ContextReference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["milestone", "task", "responsibility", "submission", "review",
                  "evidence", "event", "document", "repository"]
    identifier: str
    revision: int | None = None
    detail: str = ""


class RoleContext(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    role: Literal["chief_engineer", "engineering_manager", "worker"]
    project_id: str
    milestone_id: str | None = None
    task_id: str | None = None
    responsibility_id: str | None = None
    content: str
    omitted: list[str] = Field(default_factory=list)
    references: list[ContextReference] = Field(default_factory=list)
    critical_requirements: list[str] = Field(default_factory=list)


def render_context(*, role: str, project_id: str, milestone_id: str | None,
                   task_id: str | None, responsibility_id: str | None,
                   sections: dict[str, list[str]], critical: list[str],
                   references: list[ContextReference], budget_bytes: int) -> RoleContext:
    """Render priority-ordered sections with explicit omission reporting."""
    header = [f"# {role.replace('_', ' ').title()} engineering context", "",
              f"- project: `{project_id}`"]
    if milestone_id:
        header.append(f"- milestone: `{milestone_id}`")
    if task_id:
        header.append(f"- task: `{task_id}`")
    if responsibility_id:
        header.append(f"- responsibility: `{responsibility_id}`")
    header.append("")

    # Identity, assignment, acceptance criteria, evidence and unresolved
    # decisions outrank history and availability when the budget is tight.
    priority = ("objective", "assignment", "requirements", "evidence",
                "decisions", "feedback", "availability", "history")
    rendered: list[str] = []
    omitted: list[str] = []
    for name in priority:
        lines = sections.get(name)
        if not lines:
            continue
        block = "## " + name.replace("_", " ").title() + "\n\n" + "\n".join(lines) + "\n"
        rendered.append(block)

    critical_block = "## Critical requirements\n\n" + "\n".join(f"- {item}" for item in critical) + "\n"
    # The critical block is retained before optional sections. Individual
    # records are bounded by their authoritative query models upstream.
    suffix = ""
    budget = min(max(budget_bytes, 256), 65536)
    prefix = "\n".join(header)
    available = max(0, budget - len(prefix) - len(critical_block) - 1)
    body: list[str] = []
    for name, block in zip((n for n in priority if sections.get(n)), rendered):
        if len(block) <= available:
            body.append(block)
            available -= len(block)
        else:
            omitted.append(name)
    if omitted:
        omitted_block = "## Context omitted\n\n" + "\n".join(
            f"- `{name}`" for name in omitted
        ) + "\n"
        if len(omitted_block) <= available:
            suffix = omitted_block
        else:
            suffix = "## Context omitted\n\n- additional sections omitted\n"
    content = prefix + "\n" + critical_block + "\n" + "\n".join(body) + suffix
    if len(content) > budget:
        # The minimum budget still has to be honest about truncation. Critical
        # requirements remain available structurally in ``critical_requirements``.
        content = content[:max(0, budget - 16)] + "\n...[bounded]"
        if "content" not in omitted:
            omitted.append("content")
    return RoleContext(role=role, project_id=project_id, milestone_id=milestone_id,
                       task_id=task_id, responsibility_id=responsibility_id,
                       content=content, omitted=omitted, references=references,
                       critical_requirements=critical)
