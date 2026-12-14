"""Integration authorization policy (Phase 4E brief §11).

Phase 4D separated integration *approval* (a recorded decision) from actual
Git *integration* (an explicit reviewer action). This module defines who may
approve an integration decision, and enforces the boundaries that make
unattended local engineering safe without an operator approving every
routine worker result:

- **A worker never approves its own implementation** solely on the basis of
  successful execution — in every mode, unconditionally.
- **Routine, low-risk changes** may be approved by the authorized local
  manager (mode ``manager_routine``, the default).
- **High-risk changes** (task flagged ``high_risk``, or an open critical
  escalation on the task) require operator or principal review.
- **Verification evidence is required before integration approval**: a
  ``merged`` directive needs an approving review record for the task (the
  task layer already gates ``merged`` behind AWAITING_INTEGRATION, which
  only an approving review produces; this policy makes the evidence
  requirement explicit and independently checkable).

Modes (Phase 4E brief §11):

- ``manual``        — every integration requires operator/principal.
- ``manager_routine`` — routine changes: manager allowed; high-risk:
  operator/principal only.
- ``locked_down``   — every integration requires operator/principal
  (identical enforcement to ``manual``, kept as a distinct named mode so
  deployments can state their intent explicitly).

The runtime still never executes git merges; this policy governs the
*decision* boundary only. A safe unattended git *executor* does not exist
yet — that gap is documented as a Phase 4F deployment blocker (Phase 4E
brief §11); this phase builds no new Git automation.
"""

from __future__ import annotations

from typing import Iterable, Optional

#: Integration authorization modes (Phase 4E brief §11). Closed set.
INTEGRATION_AUTH_MODES: tuple[str, ...] = (
    "manual",
    "manager_routine",
    "locked_down",
)

#: Identities that may approve any risk level.
PRIVILEGED_REVIEWERS = frozenset({"operator", "principal"})


class IntegrationAuthError(ValueError):
    """An integration decision violated the authorization policy."""


class IntegrationAuthPolicy:
    """Deterministic risk classification + approval authorization."""

    def __init__(self, mode: str = "manager_routine") -> None:
        if mode not in INTEGRATION_AUTH_MODES:
            raise ValueError(
                f"unknown integration auth mode {mode!r}; "
                f"expected one of {', '.join(INTEGRATION_AUTH_MODES)}"
            )
        self._mode = mode

    @property
    def mode(self) -> str:
        return self._mode

    # ------------------------------------------------------------ risk model

    @staticmethod
    def classify_risk(task_metadata: Optional[dict], open_critical_escalations: int = 0) -> str:
        """Deterministic risk classification.

        ``high`` when the task is explicitly flagged ``high_risk`` in its
        metadata or carries an open *critical* escalation; otherwise
        ``routine``. (``elevated`` is reserved for future deterministic
        signals — e.g. scope violations detected from ``files_changed`` vs
        ``authorized_files`` — and is not yet produced.)
        """
        metadata = task_metadata or {}
        if metadata.get("high_risk"):
            return "high"
        if open_critical_escalations > 0:
            return "high"
        return "routine"

    # ----------------------------------------------------------- authorization

    def check(
        self,
        *,
        decided_by: str,
        task_metadata: Optional[dict] = None,
        attempt_worker_ids: Iterable[str] = (),
        open_critical_escalations: int = 0,
        has_approving_review: bool = False,
        directive_status: str = "merged",
    ) -> None:
        """Raise :class:`IntegrationAuthError` when the decision is not
        authorized. Returns None when it is."""
        worker_ids = {w for w in attempt_worker_ids if w}
        if decided_by in worker_ids:
            raise IntegrationAuthError(
                "a worker may never approve its own implementation solely on "
                "the basis of successful execution; integration approval "
                "requires an independent reviewer"
            )
        risk = self.classify_risk(task_metadata, open_critical_escalations)
        if self._mode in ("manual", "locked_down"):
            if decided_by not in PRIVILEGED_REVIEWERS:
                raise IntegrationAuthError(
                    f"integration auth mode {self._mode!r} requires an "
                    f"operator or principal reviewer; got {decided_by!r}"
                )
        elif risk == "high":
            if decided_by not in PRIVILEGED_REVIEWERS:
                raise IntegrationAuthError(
                    "high-risk integration requires operator or principal "
                    f"review; got {decided_by!r}"
                )
        if directive_status == "merged" and not has_approving_review:
            raise IntegrationAuthError(
                "integration approval requires verification evidence: an "
                "approving review record must exist before a merged "
                "integration decision"
            )

    def explain(self) -> str:
        return (
            f"mode={self._mode}; workers never self-approve; high-risk "
            "integrations require operator/principal; merged decisions "
            "require an approving review (verification evidence)"
        )