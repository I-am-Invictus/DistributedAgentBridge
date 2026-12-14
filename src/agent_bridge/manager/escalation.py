"""Escalation workflow: preparation, dedupe, and resolution (Phase 4E).

Phase 4D *prepared* escalations (fingerprint, dedupe, deterministic
severity). Phase 4E completes the operator-facing workflow (Phase 4E brief
§7):

- **Reason classification** against a closed vocabulary. Escalation is
  appropriate for unresolved architectural ambiguity, conflicting
  requirements, repeated failure after bounded local attempts, high-risk
  decisions, scope changes, safety concerns, and acceptance blockers.
- **Eligibility gating**: conditions that must *not* escalate — slow local
  inference, transient worker unavailability, routine test failures,
  deterministically recoverable infrastructure errors, ordinary retries,
  and unchanged repeats of an already-escalated condition — are rejected
  here, not routed to a principal.
- **Deduplication** via stable fingerprints (Phase 4A §10.4): a repeated
  condition increments ``occurrences`` instead of opening a new escalation,
  and the dedupe is counted in telemetry.
- **Resolution**: ``resolve`` marks the record resolved (durable), emits
  ``escalation.resolved``, counts the metric, and resumes or cancels the
  blocked task per the principal's resolution directive.
- **Non-blocking**: an open escalation never stops unrelated engineering —
  only the escalated task is blocked; the runtime keeps serving everything
  else. Escalations never automatically invoke external inference: packet
  rendering and delivery are manual operator actions (Phase 4E brief §4).

Severity is classified from **deterministic signals only** — the runtime may
detect that a job stalled, timed out, or exhausted its budget; it never
judges whether an implementation is *technically correct*.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Optional

from ..models import TaskState
from .models import EscalationRecord, EscalationRequest, SeverityValue
from .store import ManagerStore

logger = logging.getLogger(__name__)

#: Signals that map to ``critical`` severity (§10.4).
_CRITICAL_SIGNALS: tuple[str, ...] = (
    "attempt_budget_exhausted",
    "scope_violation",
    "integration_conflict_unresolved",
)

#: Signals that map to ``warning`` severity (§10.4).
_WARNING_SIGNALS: tuple[str, ...] = (
    "deadline_exceeded",
    "worker_unavailable_beyond_threshold",
    "manager_requests_attention",
)

#: An identical failure occurring this many times is critical (§10.4).
_IDENTICAL_FAILURE_CRITICAL_COUNT = 3

_SEVERITY_RANK: dict[str, int] = {"info": 0, "warning": 1, "critical": 2}

#: Eligible escalation reason classes (Phase 4E brief §7; Phase 4A §10.4).
#: Closed vocabulary — an unclassified reason is allowed only when the
#: manager's judgment is the signal (``reason_class=None``).
ESCALATION_REASON_CLASSES: tuple[str, ...] = (
    "architectural_ambiguity",
    "conflicting_requirements",
    "repeated_failure",
    "high_risk_decision",
    "scope_change",
    "safety_concern",
    "acceptance_blocker",
)

#: Conditions that must NOT escalate (Phase 4E brief §7). When one of these
#: is supplied as ``reason_class`` the escalation is refused — the condition
#: belongs to the manager's retry/attempt machinery, not the principal.
NON_ESCALATABLE_REASONS: frozenset[str] = frozenset(
    {
        "slow_local_inference",
        "worker_temporarily_unavailable",
        "routine_test_failure",
        "recoverable_infrastructure_error",
        "ordinary_retry_needed",
        "unchanged_escalated_condition",
    }
)


class EscalationNotEligibleError(ValueError):
    """The requested escalation is not an eligible escalation condition."""


def compute_fingerprint(
    project_id: str,
    task_id: Optional[str],
    failure_class: Optional[str],
    error_message: Optional[str],
) -> str:
    """``sha1(project_id + task_id + failure_class + normalized_error)``
    (Phase 4A §10.4). Normalization lowercases and collapses whitespace so a
    repeated failure with cosmetic message differences still dedupes."""
    normalized = " ".join((error_message or "").lower().split())
    raw = f"{project_id}|{task_id or ''}|{failure_class or ''}|{normalized}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def classify_severity(signals: Optional[dict[str, Any]]) -> Optional[SeverityValue]:
    """Deterministic severity from signals; ``None`` when no signal matches."""
    if not signals:
        return None
    if int(signals.get("identical_failure_count") or 0) >= _IDENTICAL_FAILURE_CRITICAL_COUNT:
        return "critical"
    if any(signals.get(name) for name in _CRITICAL_SIGNALS):
        return "critical"
    if any(signals.get(name) for name in _WARNING_SIGNALS):
        return "warning"
    return None


def _higher(a: SeverityValue, b: SeverityValue) -> SeverityValue:
    return a if _SEVERITY_RANK[a] >= _SEVERITY_RANK[b] else b


def is_escalation_eligible(reason_class: Optional[str]) -> bool:
    """True when ``reason_class`` (or an unclassified manager judgment) is an
    eligible escalation condition. Non-escalatable conditions are refused."""
    if reason_class is None:
        return True
    if reason_class in NON_ESCALATABLE_REASONS:
        return False
    return True


class EscalationTracker:
    """Prepares, deduplicates, and resolves escalation records."""

    def __init__(
        self,
        manager_store: ManagerStore,
        job_store=None,
        metrics=None,
        task_store=None,
        budget_tracker=None,
    ) -> None:
        self._manager_store = manager_store
        self._job_store = job_store  # for event emission (optional)
        self._metrics = metrics  # MetricsStore (optional)
        self._task_store = task_store  # for resume/cancel on resolution (4E)
        self._budget = budget_tracker  # escalation budget (Phase 4E §9)

    def prepare(
        self,
        project_id: str,
        *,
        task_id: Optional[str] = None,
        failure_class: Optional[str] = None,
        error_message: Optional[str] = None,
        severity: Optional[SeverityValue] = None,
        reason: Optional[str] = None,
        reason_class: Optional[str] = None,
        signals: Optional[dict[str, Any]] = None,
        fingerprint_hint: Optional[str] = None,
    ) -> tuple[EscalationRecord, bool]:
        """Prepare an escalation; returns ``(record, created)``.

        ``severity`` (an explicit request, e.g. from the manager) and the
        deterministic ``signals`` classification are combined by taking the
        higher of the two. ``fingerprint_hint`` overrides the computed
        fingerprint (used when the caller already derived one).

        ``reason_class`` is validated against the closed vocabulary: an
        unknown class raises :class:`ValueError`; a non-escalatable class
        (slow inference, transient unavailability, routine failure, ...)
        raises :class:`EscalationNotEligibleError` — those conditions never
        reach the principal (Phase 4E brief §7). The escalation budget is
        checked before a *new* escalation is opened.
        """
        if reason_class is not None:
            if reason_class in NON_ESCALATABLE_REASONS:
                raise EscalationNotEligibleError(
                    f"reason_class {reason_class!r} is not an eligible "
                    "escalation condition; it belongs to the manager's "
                    "retry/attempt machinery, not the principal engineer"
                )
            if reason_class not in ESCALATION_REASON_CLASSES:
                raise ValueError(
                    f"unknown escalation reason_class {reason_class!r}; "
                    "expected one of "
                    + ", ".join(ESCALATION_REASON_CLASSES)
                )

        fingerprint = fingerprint_hint or compute_fingerprint(
            project_id, task_id, failure_class, error_message or reason
        )
        signal_severity = classify_severity(signals)
        final_severity: SeverityValue
        if severity is not None and signal_severity is not None:
            final_severity = _higher(severity, signal_severity)
        elif severity is not None:
            final_severity = severity
        elif signal_severity is not None:
            final_severity = signal_severity
        else:
            final_severity = "warning"

        detail: dict[str, Any] = {"reason": reason} if reason else {}
        if reason_class:
            detail["reason_class"] = reason_class
        if failure_class:
            detail["failure_class"] = failure_class
        if signals:
            detail["signals"] = {
                k: v for k, v in signals.items() if v
            }

        # Dedupe first: a repeated condition folds into the open record and
        # never touches the escalation budget (Phase 4E brief §7).
        existing = self._manager_store.find_open_by_fingerprint(fingerprint)
        if existing is not None and self._budget is not None:
            pass  # no budget check needed for a deduplicated occurrence
        elif self._budget is not None:
            self._budget.check_escalation_budget()

        record, created = self._manager_store.upsert_open_escalation(
            project_id=project_id,
            fingerprint=fingerprint,
            task_id=task_id,
            severity=final_severity,
            detail=detail,
        )
        if created:
            self._emit_created(record)
            if self._metrics is not None:
                self._metrics.increment("escalations.prepared")
            if self._budget is not None:
                self._budget.record_escalation_opened()
        else:
            if self._metrics is not None:
                self._metrics.increment("escalations.deduplicated")
        return record, created

    def prepare_from_request(
        self, project_id: str, request: EscalationRequest
    ) -> tuple[EscalationRecord, bool]:
        """Prepare an escalation from a manager :class:`EscalationRequest`."""
        return self.prepare(
            project_id,
            task_id=request.task_id,
            severity=request.severity,
            reason=request.reason,
            reason_class=request.reason_class,
            fingerprint_hint=request.fingerprint_hint,
        )

    # ------------------------------------------------------------ resolution

    def resolve(
        self,
        escalation_id: str,
        resolution_ref: Optional[str] = None,
        *,
        resolution: str = "proceed",
        task_id: Optional[str] = None,
    ) -> Optional[EscalationRecord]:
        """Resolve an escalation (Phase 4E brief §7).

        Marks the record ``resolved`` (durable), emits ``escalation.resolved``,
        and counts ``escalations.resolved``. When the escalation is tied to a
        task and a task store is wired:

        - ``proceed``  — an ESCALATED or BLOCKED task returns to READY (the
          blocked work resumes);
        - ``redirect`` — the task returns to READY with the principal's
          directives recorded in the resolution reference (the local manager
          re-decomposes under the new direction);
        - ``cancel``   — the task is CANCELLED.

        Resolving an already-resolved escalation is a no-op returning None
        (idempotent; the store's conditional update guarantees it).
        """
        if resolution not in ("proceed", "redirect", "cancel"):
            raise ValueError(
                f"unknown escalation resolution {resolution!r}; expected "
                "proceed, redirect, or cancel"
            )
        record = self._manager_store.resolve_escalation(
            escalation_id, resolution_ref=resolution_ref
        )
        if record is None:
            return None
        effective_task_id = task_id or record.task_id
        if effective_task_id and self._task_store is not None:
            self._apply_task_resolution(effective_task_id, resolution)
        self._emit_resolved(record, resolution, resolution_ref)
        if self._metrics is not None:
            self._metrics.increment("escalations.resolved")
        return record

    def _apply_task_resolution(self, task_id: str, resolution: str) -> None:
        """Resume or cancel the task tied to a resolved escalation. Best
        effort: a task that already moved on is left untouched."""
        try:
            task = self._task_store.get_task(task_id)
        except Exception:
            return
        if task is None:
            return
        try:
            if resolution in ("proceed", "redirect"):
                if task.state in (TaskState.ESCALATED, TaskState.BLOCKED):
                    self._task_store.set_task_state(
                        task_id,
                        TaskState.READY,
                        expected_state=task.state,
                        event_payload={"via": f"escalation_{resolution}"},
                    )
            elif resolution == "cancel":
                if task.state not in (TaskState.COMPLETED, TaskState.CANCELLED):
                    self._task_store.set_task_state(
                        task_id,
                        TaskState.CANCELLED,
                        expected_state=task.state,
                        event_payload={"via": "escalation_cancel"},
                    )
        except Exception:
            logger.exception(
                "could not apply task resolution %r for task %s",
                resolution,
                task_id,
            )

    def count_open_critical(self, task_id: Optional[str] = None) -> int:
        """Open escalations at ``critical`` severity (optionally for one
        task) — the deterministic input to risk classification."""
        records = self._manager_store.list_escalations(status="open")
        return sum(
            1
            for r in records
            if r.severity == "critical"
            and (task_id is None or r.task_id == task_id)
        )

    # ---------------------------------------------------------------- events

    def _emit_created(self, record: EscalationRecord) -> None:
        if self._job_store is None:
            return
        event_severity = "info" if record.severity == "info" else "warning"
        try:
            self._job_store.append_event(
                kind="escalation.created",
                entity_type="escalation",
                entity_id=record.escalation_id,
                project_id=record.project_id,
                severity=event_severity,
                payload={
                    "fingerprint": record.fingerprint,
                    "escalation_severity": record.severity,
                    "task_id": record.task_id,
                    "occurrences": record.occurrences,
                    "detail": record.detail,
                },
            )
        except Exception:  # pragma: no cover - event emission must not break prep
            logger.exception(
                "failed to emit escalation.created for %s", record.escalation_id
            )

    def _emit_resolved(
        self,
        record: EscalationRecord,
        resolution: str,
        resolution_ref: Optional[str],
    ) -> None:
        if self._job_store is None:
            return
        try:
            self._job_store.append_event(
                kind="escalation.resolved",
                entity_type="escalation",
                entity_id=record.escalation_id,
                project_id=record.project_id,
                payload={
                    "resolution": resolution,
                    "resolution_ref": resolution_ref,
                    "task_id": record.task_id,
                    "occurrences": record.occurrences,
                },
            )
        except Exception:  # pragma: no cover - event emission must not break resolve
            logger.exception(
                "failed to emit escalation.resolved for %s", record.escalation_id
            )