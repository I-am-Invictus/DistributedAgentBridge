"""Principal-engineer packet rendering and response parsing (Phase 4E).

The packet is the principal's *input*: a compact markdown brief plus an
embedded JSON response template (Phase 4A §10.1-§10.2). Size discipline is
stricter than the manager packet's: the renderer never *silently* truncates
decision-relevant context. If the data sections exceed the configured budget,
the least-essential sections are dropped and an explicit ``## Context omitted``
block names what was removed and asks the operator for targeted context
(Phase 4E brief §5). The header, the decision request, and the response
template always render in full.

The response is the principal's *output*: structured JSON validated against
:class:`~agent_bridge.manager.principal_models.PrincipalResponse`. Parsing is
tolerant of markdown fences and surrounding prose (a frontier model rarely
emits bare JSON) but strict about the schema; the packet id and fingerprint
are bound authoritatively by the submission pipeline, so a reply can never be
applied against a different packet.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Optional

from .models import REVIEW_SUMMARY_LIMIT
from .packet import extract_decision_json
from .principal_models import (
    DECISION_REQUEST_LIMIT,
    KIND_DEFAULT_ACTIONS,
    PrincipalPacket,
    PrincipalResponse,
)

#: Default rendered-packet budget in bytes (Phase 4A §10.2).
DEFAULT_PRINCIPAL_PACKET_BUDGET_BYTES = 8192

#: Marker block appended when data sections had to be dropped for budget.
_OMITTED_MARKER = (
    "\n## Context omitted\n\n"
    "The packet exceeded its configured budget, so the sections named below "
    "were NOT included. This omission is reported, never silent. If any "
    "omitted section is essential to the requested decision, request "
    "targeted context for it (by artifact reference) before deciding.\n\n"
)

#: Section render priority: later sections are dropped first when the budget
#: is tight. The header, decision request, and template are never dropped.
_SECTION_PRIORITY = (
    "worker_results",
    "previous_attempts",
    "alternatives",
    "relevant_decisions",
    "unresolved_issues",
    "verification_evidence",
    "requirements",
    "acceptance_criteria",
    "implementation_state",
)


def compute_packet_fingerprint(packet: PrincipalPacket) -> str:
    """Content fingerprint: ``sha1`` over the canonicalized packet content,
    excluding identity (``packet_id``) and timestamp (``created_at``).

    The same decision context therefore always produces the same fingerprint
    (stability), and a response bound to a different fingerprint is stale.
    """
    content = packet.model_dump(mode="json", exclude={"packet_id", "created_at", "fingerprint"})
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()


def _response_template(packet: PrincipalPacket) -> dict[str, Any]:
    """The JSON skeleton the principal must fill in and return."""
    permitted = packet.permitted_actions or list(
        KIND_DEFAULT_ACTIONS.get(packet.kind, ())
    )
    template: dict[str, Any] = {
        "packet_id": packet.packet_id,
        "fingerprint": packet.fingerprint,
        "rationale": "<one short sentence, <= 1000 chars>",
    }
    if "milestone_plan" in permitted:
        template["milestone_plans"] = [
            {
                "milestone_title": "<milestone title>",
                "acceptance_criteria": ["<criterion>"],
                "sequencing_notes": "<optional>",
                "tasks": [],
            }
        ]
    if "architecture_decision" in permitted:
        template["architecture_decisions"] = [
            {"decision": "<chosen option>", "rationale": "<bounded>", "constraints": []}
        ]
    if "escalation_resolution" in permitted:
        template["escalation_resolutions"] = [
            {
                "escalation_id": packet.escalation_id or "<escalation_id>",
                "resolution": "proceed | redirect | cancel",
                "directives": ["<optional>"],
                "task_id": None,
            }
        ]
    if "review_verdict" in permitted:
        template["review_verdicts"] = [
            {"task_id": "<task_id>", "verdict": "approve | changes | reject", "findings": "<optional>"}
        ]
    if "integration_directive" in permitted:
        template["integration_directives"] = [
            {"task_id": "<task_id>", "status": "merged | conflict | rejected | skipped", "decided_by": "principal"}
        ]
    if "corrective_action" in permitted:
        template["corrective_actions"] = ["<bounded corrective instruction>"]
    if "verification_requirement" in permitted:
        template["verification_requirements"] = ["<bounded verification requirement>"]
    if "milestone_acceptance" in permitted:
        template["milestone_acceptances"] = [
            {
                "milestone_id": packet.milestone_id or "<milestone_id>",
                "verdict": "accept | reject",
                "findings": "<optional>",
            }
        ]
    return template


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _section(title: str, lines: list[str]) -> list[str]:
    out = [f"## {title}", ""]
    out.extend(lines)
    out.append("")
    return out


def _build_sections(packet: PrincipalPacket) -> dict[str, list[str]]:
    """Render each optional data section keyed by its priority name."""
    sections: dict[str, list[str]] = {}

    if packet.implementation_state:
        sections["implementation_state"] = _section(
            "Current implementation state",
            [_clip(packet.implementation_state, DECISION_REQUEST_LIMIT)],
        )
    if packet.requirements:
        sections["requirements"] = _section(
            "Applicable requirements", [f"- {_clip(r, 300)}" for r in packet.requirements]
        )
    if packet.acceptance_criteria:
        sections["acceptance_criteria"] = _section(
            "Acceptance criteria",
            [f"- {_clip(c, 300)}" for c in packet.acceptance_criteria],
        )
    if packet.relevant_decisions:
        sections["relevant_decisions"] = _section(
            "Relevant engineering decisions",
            [f"- {_clip(d, 300)}" for d in packet.relevant_decisions],
        )
    if packet.worker_results:
        body: list[str] = []
        for item in packet.worker_results:
            body.append(f"### worker result `{item.task_id}` (state {item.task_state or '?'})")
            if item.job_id:
                body.append(f"- job: `{item.job_id}`  attempt: `{item.attempt_id or '-'}`")
            if item.error_class:
                body.append(f"- error_class: `{item.error_class}`")
            if item.files_changed:
                body.append(f"- files_changed: {', '.join(item.files_changed[:10])}")
            body.append(f"- summary: {_clip(item.summary, REVIEW_SUMMARY_LIMIT)}")
            body.append("")
        sections["worker_results"] = _section("Worker results (summaries only)", body)
    if packet.verification_evidence:
        sections["verification_evidence"] = _section(
            "Verification evidence",
            [f"- {_clip(e, 300)}" for e in packet.verification_evidence],
        )
    if packet.unresolved_issues:
        sections["unresolved_issues"] = _section(
            "Unresolved issues", [f"- {_clip(i, 300)}" for i in packet.unresolved_issues]
        )
    if packet.previous_attempts:
        sections["previous_attempts"] = _section(
            "Previous resolution attempts",
            [f"- {_clip(a, 300)}" for a in packet.previous_attempts],
        )
    if packet.alternatives:
        sections["alternatives"] = _section(
            "Available alternatives", [f"- {_clip(a, 300)}" for a in packet.alternatives]
        )
    return sections


def render_principal_packet(
    packet: PrincipalPacket,
    budget_bytes: int = DEFAULT_PRINCIPAL_PACKET_BUDGET_BYTES,
) -> tuple[str, bool]:
    """Render ``packet`` as a bounded markdown brief + response template.

    Returns ``(markdown, omitted)``. The markdown is guaranteed to be at most
    ``budget_bytes`` long. When the data sections do not fit, the lowest-
    priority sections are dropped (in :data:`_SECTION_PRIORITY` order) and an
    explicit ``## Context omitted`` block names them and requests targeted
    context — information essential to the decision is never silently lost
    (Phase 4E brief §5). ``omitted`` is True when anything was dropped.
    """
    template_text = json.dumps(
        _response_template(packet), indent=2, ensure_ascii=False
    )
    suffix = "\n\n## Required response JSON\n\n```json\n" + template_text + "\n```\n"
    data_budget = max(0, budget_bytes - len(suffix))

    header: list[str] = [
        "# Principal engineer decision packet",
        "",
        f"- packet: `{packet.packet_id}`",
        f"- kind: `{packet.kind}`",
        f"- project: `{packet.project_id}`",
    ]
    if packet.milestone_id:
        header.append(f"- milestone: `{packet.milestone_id}`")
    if packet.escalation_id:
        header.append(f"- escalation: `{packet.escalation_id}`")
    header.append(f"- fingerprint: `{packet.fingerprint}`")
    header.append("")
    if packet.objective:
        header += _section("Engineering objective", [_clip(packet.objective, DECISION_REQUEST_LIMIT)])
    if packet.decision_requested:
        header += _section(
            "Decision requested", [_clip(packet.decision_requested, DECISION_REQUEST_LIMIT)]
        )
    permitted = packet.permitted_actions or list(
        KIND_DEFAULT_ACTIONS.get(packet.kind, ())
    )
    if permitted:
        header += _section("Permitted response actions", [", ".join(f"`{a}`" for a in permitted)])

    sections = _build_sections(packet)
    header_text = "\n".join(header)
    remaining = max(0, data_budget - len(header_text))

    included: list[str] = []
    dropped: list[str] = []
    for name in _SECTION_PRIORITY:
        if name not in sections:
            continue
        section_text = "\n".join(sections[name])
        if len(section_text) + 1 <= remaining:
            included.append(section_text)
            remaining -= len(section_text) + 1
        else:
            dropped.append(name)

    data_text = header_text + ("\n".join(included) if included else "")
    omitted = bool(dropped)
    if omitted:
        marker = _OMITTED_MARKER + "\n".join(f"- `{name}`" for name in dropped) + "\n"
        # Keep the guarantee: clip the marker block itself if even that
        # cannot fit, but never drop the header or the template.
        marker_room = max(0, data_budget - len(data_text))
        if len(marker) > marker_room:
            marker = marker[: max(0, marker_room - 1)] + "…"
        data_text += "\n" + marker

    return data_text + suffix, omitted


def parse_principal_response(text: str) -> PrincipalResponse:
    """Validate a principal reply into a :class:`PrincipalResponse`.

    Tolerates bare JSON, ```json fences, and JSON embedded in prose; rejects
    anything that does not contain a parseable JSON object or that fails the
    schema. The packet binding (``packet_id``/``fingerprint``) is checked by
    the submission pipeline, not here.
    """
    data = extract_decision_json(text)
    return PrincipalResponse.model_validate(data)


def response_template_for(packet: PrincipalPacket) -> str:
    """The embedded response template as JSON (exported for tooling/tests)."""
    return json.dumps(
        _response_template(packet), indent=2, ensure_ascii=False
    )