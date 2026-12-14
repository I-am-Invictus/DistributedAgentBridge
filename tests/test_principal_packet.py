"""Phase 4E: unit tests for principal packet rendering, fingerprinting, and
response parsing."""

import pytest
from pydantic import ValidationError

from agent_bridge.manager.principal_models import (
    KIND_DEFAULT_ACTIONS,
    PrincipalPacket,
    PrincipalResponse,
)
from agent_bridge.manager.principal_packet import (
    DEFAULT_PRINCIPAL_PACKET_BUDGET_BYTES,
    compute_packet_fingerprint,
    parse_principal_response,
    render_principal_packet,
    response_template_for,
)


def _packet(**overrides) -> PrincipalPacket:
    base = dict(
        packet_id="pkt-test00000001",
        project_id="proj-test",
        kind="milestone_plan",
        objective="Approve the milestone plan.",
        requirements=["bounded context", "compact packets"],
        decision_requested="Approve or amend the plan.",
        permitted_actions=list(KIND_DEFAULT_ACTIONS["milestone_plan"]),
        created_at="2026-01-01T00:00:00+00:00",
    )
    base.update(overrides)
    packet = PrincipalPacket(**base)
    packet.fingerprint = compute_packet_fingerprint(packet)
    return packet


# ------------------------------------------------------------- fingerprinting


def test_fingerprint_is_deterministic():
    packet = _packet()
    again = _packet()
    assert packet.fingerprint == again.fingerprint


def test_fingerprint_excludes_identity_and_timestamp():
    """The fingerprint covers decision content only: two packets with the
    same content but different ids/timestamps share a fingerprint."""
    a = _packet(packet_id="pkt-aaaaaaaaaaaa", created_at="2026-01-01T00:00:00+00:00")
    b = _packet(packet_id="pkt-bbbbbbbbbbbb", created_at="2027-06-30T23:59:59+00:00")
    assert a.fingerprint == b.fingerprint


def test_fingerprint_changes_with_content():
    a = _packet(objective="Approve the plan.")
    b = _packet(objective="Approve a different plan.")
    assert a.fingerprint != b.fingerprint


# ------------------------------------------------------------------ rendering


def test_render_contains_header_objective_and_template():
    packet = _packet()
    markdown, omitted = render_principal_packet(packet, DEFAULT_PRINCIPAL_PACKET_BUDGET_BYTES)
    assert omitted is False
    assert markdown.startswith("# Principal engineer decision packet")
    assert packet.packet_id in markdown
    assert packet.fingerprint in markdown
    assert "Approve the milestone plan." in markdown
    assert "## Required response JSON" in markdown
    assert "```json" in markdown
    # The template carries the packet binding fields.
    assert f'"packet_id": "{packet.packet_id}"' in markdown
    assert f'"fingerprint": "{packet.fingerprint}"' in markdown


def test_render_reports_truncation_never_silent():
    """An oversized context is truncated but the omission is reported, and
    the header + decision request + response template always survive."""
    packet = _packet(
        requirements=["x" * 300] * 20,
        implementation_state="y" * 900,
    )
    markdown, omitted = render_principal_packet(packet, 1024)
    assert omitted is True
    assert markdown.startswith("# Principal engineer decision packet")
    assert "## Required response JSON" in markdown
    assert len(markdown.encode("utf-8")) <= 1024 + 512  # bounded, not exact


def test_render_budget_never_below_template():
    """A budget smaller than the mandatory suffix still renders the template
    (the packet stays actionable); truncation is reported."""
    packet = _packet()
    markdown, omitted = render_principal_packet(packet, 64)
    assert "## Required response JSON" in markdown
    assert omitted is True


def test_response_template_matches_permitted_actions():
    packet = _packet(
        kind="architecture_decision",
        permitted_actions=["architecture_decision"],
    )
    template = response_template_for(packet)
    assert '"architecture_decisions"' in template
    assert '"milestone_plans"' not in template
    assert '"integration_directives"' not in template


# ------------------------------------------------------------------- parsing


def test_parse_bare_json():
    response = parse_principal_response(
        '{"packet_id": "p1", "fingerprint": "f1", "rationale": "ok"}'
    )
    assert isinstance(response, PrincipalResponse)
    assert response.packet_id == "p1"
    assert response.rationale == "ok"


def test_parse_fenced_json():
    response = parse_principal_response(
        'Here is my decision:\n\n```json\n{"packet_id": "p1", "fingerprint": "f1"}\n```\n'
    )
    assert response.packet_id == "p1"


def test_parse_json_embedded_in_prose():
    response = parse_principal_response(
        'I reviewed the packet. {"packet_id": "p1", "fingerprint": "f1", '
        '"corrective_actions": ["tighten the spec"]} Done.'
    )
    assert response.packet_id == "p1"
    assert response.corrective_actions == ["tighten the spec"]


def test_parse_rejects_missing_json():
    # extract_decision_json raises ValueError when no JSON object is present.
    with pytest.raises(ValueError):
        parse_principal_response("no json here at all")


def test_parse_rejects_schema_violation():
    with pytest.raises(ValidationError):
        parse_principal_response('{"fingerprint": "f1"}')  # packet_id required


def test_unknown_fields_are_ignored_not_executed():
    """The response schema is lenient about unknown fields (repo-wide model
    convention), but an unknown field can never become an action: the
    pipeline's authorization check only ever sees the closed action
    vocabulary via :meth:`PrincipalResponse.actions_used`."""
    response = parse_principal_response(
        '{"packet_id": "p1", "fingerprint": "f1", "shell_command": "rm -rf /"}'
    )
    assert response.packet_id == "p1"
    assert "shell_command" not in response.actions_used()
    assert response.actions_used() == set()


def test_actions_used_empty_response():
    response = PrincipalResponse(packet_id="p1", fingerprint="f1")
    assert response.is_empty
    assert response.actions_used() == set()


def test_actions_used_lists_present_actions():
    response = PrincipalResponse(
        packet_id="p1",
        fingerprint="f1",
        milestone_plans=[{"milestone_title": "M"}],
        corrective_actions=["do better"],
    )
    assert not response.is_empty
    assert response.actions_used() == {"milestone_plan", "corrective_action"}