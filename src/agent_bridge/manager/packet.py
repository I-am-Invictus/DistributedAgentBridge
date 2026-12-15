"""Manager packet rendering and decision parsing (Phase 4D; Phase 4A §9.1).

The packet is the manager's *input*: a compact markdown brief plus an embedded
JSON decision template. Size discipline (Phase 4A §10.2): every packet renders
under a bounded budget (default 8 KB); the renderer truncates verbose blocks
and caps the number of items per section rather than inlining transcripts or
raw logs, which stay in the durable store.

The decision is the manager's *output*: structured JSON validated against
:class:`~agent_bridge.manager.models.ManagerDecision`. Parsing is tolerant of
markdown fences and surrounding prose (a local model rarely emits bare JSON)
but strict about the schema — an invalid decision is rejected, never coerced.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from .models import (
    MILESTONE_CONTEXT_LIMIT,
    ManagerDecision,
    ManagerPacket,
)

#: Default rendered-packet budget in bytes (Phase 4A §10.2).
DEFAULT_PACKET_BUDGET_BYTES = 8192

#: Cap on items rendered per packet section; the remainder is summarized.
DEFAULT_MAX_ITEMS_PER_SECTION = 25

_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def _decision_template(batch_id: str) -> dict[str, Any]:
    """The JSON skeleton the manager must fill in and return."""
    return {
        "batch_id": batch_id,
        "rationale": "<one short sentence, <= 1000 chars>",
        "task_submissions": [
            {
                "title": "<task title>",
                "spec": "<self-contained worker-facing task text>",
                "acceptance_criteria": ["<criterion>"],
                "depends_on": ["<task_id or omit>"],
                "max_attempts": 3,
                "authorized_files": ["<optional scope>"],
                "submit": False,
                "worker_id": None,
                "key": "<optional ref key for intra-batch depends_on>",
            }
        ],
        "task_dispatches": [
            {"task_id": "<existing READY task id>", "worker_id": "<optional worker id>"}
        ],
        "review_verdicts": [
            {
                "task_id": "<task_id>",
                "verdict": "approve | changes | reject",
                "findings": "<optional>",
            }
        ],
        "integration_directives": [
            {
                "task_id": "<task_id>",
                "status": "merged | conflict | rejected | skipped",
                "decided_by": "manager",
                "conflict_notes": "<optional>",
                "rejection_reason": "<optional>",
            }
        ],
        "escalation_requests": [
            {
                "task_id": "<task_id or omit>",
                "severity": "info | warning | critical",
                "reason": "<bounded justification>",
            }
        ],
        "principal_questions": ["<question deferred to the principal, or omit>"],
    }


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _section(title: str, lines: list[str]) -> list[str]:
    out = [f"## {title}", ""]
    out.extend(lines)
    out.append("")
    return out


def render_manager_packet(
    packet: ManagerPacket,
    budget_bytes: int = DEFAULT_PACKET_BUDGET_BYTES,
    max_items_per_section: int = DEFAULT_MAX_ITEMS_PER_SECTION,
) -> str:
    """Render ``packet`` as a bounded markdown brief + decision template.

    The returned string is guaranteed to be at most ``budget_bytes`` long: the
    data sections are truncated first (verbose blocks and per-section item
    caps), and the decision template — which the manager must receive intact —
    is always appended in full.
    """
    batch_id = packet.batch_id
    template_text = json.dumps(_decision_template(batch_id), indent=2)
    suffix = "\n\n## Required decision JSON\n\n```json\n" + template_text + "\n```\n"
    data_budget = max(0, budget_bytes - len(suffix))

    lines: list[str] = [
        "# Engineering manager decision packet",
        "",
        f"- project: `{packet.project_id}`",
        f"- batch: `{batch_id}`",
        f"- event range: {packet.cursor_start}..{packet.cursor_end}",
        "",
    ]

    if packet.milestone_context:
        lines += _section(
            "Milestone context", [_clip(packet.milestone_context, MILESTONE_CONTEXT_LIMIT)]
        )

    if packet.task_deltas:
        shown = packet.task_deltas[:max_items_per_section]
        body = [
            f"- `{d.task_id}` [{d.state}] {d.title}"
            + (f" ({d.transition})" if d.transition else "")
            for d in shown
        ]
        if len(packet.task_deltas) > len(shown):
            body.append(f"- … {len(packet.task_deltas) - len(shown)} more task deltas omitted")
        lines += _section("Task deltas since last ack", body)

    if packet.review_items:
        shown = packet.review_items[:max_items_per_section]
        body = []
        for item in shown:
            body.append(f"### review `{item.task_id}` (state {item.task_state or '?'})")
            if item.job_id:
                body.append(f"- job: `{item.job_id}`  attempt: `{item.attempt_id or '-'}`")
            if item.error_class:
                body.append(f"- error_class: `{item.error_class}`")
            if item.files_changed:
                body.append(f"- files_changed: {', '.join(item.files_changed[:10])}")
            body.append(f"- summary: {_clip(item.summary, 600)}")
            body.append("")
        if len(packet.review_items) > len(shown):
            body.append(f"… {len(packet.review_items) - len(shown)} more review items omitted")
        lines += _section("Worker results awaiting review", body)

    if packet.escalation_items:
        shown = packet.escalation_items[:max_items_per_section]
        body = [
            f"- `{e.escalation_id}` [{e.severity}] x{e.occurrences} "
            f"task=`{e.task_id or '-'}` {json.dumps(e.detail, ensure_ascii=False)}"
            for e in shown
        ]
        if len(packet.escalation_items) > len(shown):
            body.append(f"… {len(packet.escalation_items) - len(shown)} more escalations omitted")
        lines += _section("Open escalations", body)

    if packet.available_workers:
        lines += _section("Available workers", [", ".join(packet.available_workers)])

    if packet.ready_tasks:
        shown = packet.ready_tasks[:max_items_per_section]
        body = [f"- `{t.task_id}` {t.title}" for t in shown]
        if len(packet.ready_tasks) > len(shown):
            body.append(f"… {len(packet.ready_tasks) - len(shown)} more ready tasks omitted")
        lines += _section("Ready task pool", body)

    data_text = "\n".join(lines)
    if len(data_text) > data_budget:
        marker = "\n…[packet truncated to budget]\n"
        data_text = data_text[: max(0, data_budget - len(marker))] + marker

    return data_text + suffix


def extract_decision_json(text: str) -> dict[str, Any]:
    """Pull the decision JSON object out of a manager reply.

    Tolerates bare JSON, ```json fences, and JSON embedded in prose; rejects
    anything that does not contain a parseable JSON object.
    """
    stripped = text.strip()
    candidates: list[str] = [stripped]
    fenced = _FENCE_RE.search(text)
    if fenced:
        candidates.insert(0, fenced.group(1))
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    last_error: Optional[Exception] = None
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, TypeError) as exc:
            last_error = exc
            continue
        if isinstance(data, dict):
            return data
        last_error = ValueError("decision JSON is not an object")
    raise ValueError(f"no parseable decision JSON in manager reply: {last_error}")


def parse_decision(text: str, batch_id: str) -> ManagerDecision:
    """Validate a manager reply into a :class:`ManagerDecision`.

    The packet's ``batch_id`` is authoritative: whatever the reply claims, the
    decision is bound to ``batch_id`` so a redelivered batch cannot be applied
    twice under a different id.
    """
    data = extract_decision_json(text)
    data["batch_id"] = batch_id
    return ManagerDecision.model_validate(data)
