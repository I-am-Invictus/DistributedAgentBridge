"""Cost-first operational metrics (Phase 4D, Phase 4A §13.4).

Two complementary sources, both deterministic and LLM-free:

- **maintained counters** (``metrics_counters`` table): incremented at the
  points they occur — manager invocations, redeliveries, escalations prepared.
- **derived counters**: computed on demand from the append-only ``events`` log
  and the ``jobs`` rows (task completions, worker attempts, recovery
  savings, worker-side token telemetry already collected in ``JobResult``).

Honesty constraints (Phase 4A §13.4, encoded as policy): cached tokens are
never reported as free; the headline metric is *verified engineering output per
frontier-model invocation*, and nothing here fabricates a measurement. Counters
that cannot be derived deterministically from existing data are intentionally
omitted rather than estimated.
"""

from __future__ import annotations

import json
import threading
from typing import Any, Optional

from ..models import utc_now

#: Counter names this module maintains or derives (documentation + tests).
#: Phase 4E adds the principal-engineer workflow counters
#: (``principal.*``), escalation lifecycle counters
#: (``escalations.deduplicated``/``resolved``), and the rework/integration/
#: acceptance counters derived from the event log and task-layer tables.
#: External inference accounting (invocations, tokens, estimated cost,
#: operator-reported usage, unknown usage) lives in the ``cost_usage`` table
#: with explicit source labels — see :mod:`agent_bridge.manager.cost` —
#: because those values are floats and must never be conflated.
KNOWN_COUNTERS: tuple[str, ...] = (
    "manager.invocations",
    "manager.batches_redelivered",
    "escalations.prepared",
    "escalations.deduplicated",
    "escalations.resolved",
    "principal.packets_generated",
    "principal.packets_exported",
    "principal.responses_submitted",
    "principal.responses_accepted",
    "principal.responses_rejected",
    "external.authorizations",
    "worker.attempts",
    "tasks.completed",
    "tasks.failed_attempts",
    "tasks.escalated",
    "tasks.changes_requested",
    "tasks.integrated",
    "milestones.accepted",
    "recovery.reattached",
    "recovery.collected",
    "events.total",
    "events.processed_without_llm",
    "worker.tokens_in",
    "worker.tokens_out",
    "worker.tokens_reasoning",
)

#: Event kinds whose count maps directly onto a derived counter.
_EVENT_KIND_COUNTERS: dict[str, str] = {
    "job.created": "worker.attempts",
    "task.completed": "tasks.completed",
    "task.failed_attempts": "tasks.failed_attempts",
    "task.escalated": "tasks.escalated",
    "task.changes_requested": "tasks.changes_requested",
    "job.reattached": "recovery.reattached",
    "job.recovered_from_restart": "recovery.collected",
}


class MetricsStore:
    """Maintained + derived operational counters over a shared JobStore."""

    def __init__(self, store) -> None:  # JobStore — duck-typed
        self._store = store

    @property
    def _conn(self):
        return self._store.connection

    @property
    def _lock(self) -> threading.RLock:
        return self._store.lock

    # ---------------------------------------------------- maintained counters

    def increment(self, name: str, by: int = 1) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO metrics_counters (name, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    value = metrics_counters.value + excluded.value,
                    updated_at = excluded.updated_at
                """,
                (name, int(by), utc_now()),
            )
            self._conn.commit()

    def set(self, name: str, value: int) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO metrics_counters (name, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    value = excluded.value, updated_at = excluded.updated_at
                """,
                (name, int(value), utc_now()),
            )
            self._conn.commit()

    def get(self, name: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM metrics_counters WHERE name = ?", (name,)
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def snapshot(self) -> dict[str, int]:
        """Maintained counters only (those explicitly incremented)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT name, value FROM metrics_counters ORDER BY name"
            ).fetchall()
        return {row[0]: int(row[1]) for row in rows}

    # ------------------------------------------------------- derived counters

    def derived(self) -> dict[str, int]:
        """Counters derived deterministically from the event log and jobs."""
        with self._lock:
            event_rows = self._conn.execute(
                "SELECT kind, COUNT(*) AS n FROM events GROUP BY kind"
            ).fetchall()
            result_rows = self._conn.execute(
                "SELECT result FROM jobs WHERE result IS NOT NULL"
            ).fetchall()
            # Phase 4F.4 (DD-2): only integrations the executor actually
            # landed count — ``merged_commit`` is the landing evidence.
            # Record-only ``merged`` decisions (manual integration mode:
            # ``merged_commit`` IS NULL) are deliberately NOT counted; a
            # record-only directive is not evidence that code was landed.
            integrated_rows = self._conn.execute(
                "SELECT COUNT(*) AS n FROM integrations "
                "WHERE status = 'merged' AND merged_commit IS NOT NULL"
            ).fetchall()
            milestone_rows = self._conn.execute(
                "SELECT COUNT(*) AS n FROM milestones WHERE status = 'done'"
            ).fetchall()
        kind_counts = {row[0]: int(row[1]) for row in event_rows}
        out: dict[str, int] = {name: 0 for name in _EVENT_KIND_COUNTERS.values()}
        for kind, counter in _EVENT_KIND_COUNTERS.items():
            out[counter] = out.get(counter, 0) + kind_counts.get(kind, 0)
        total_events = sum(kind_counts.values())
        out["events.total"] = total_events
        # Every event is handled by deterministic runtime logic; the only LLM
        # step is a manager invocation, counted separately. So the runtime
        # processes all events without inference.
        out["events.processed_without_llm"] = total_events
        # Verified engineering output counters. Phase 4F.4 (DD-2) tightened
        # ``tasks.integrated``: it counts integrations the executor actually
        # landed (durable ``merged_commit`` evidence), not record-only merged
        # decisions — a record-only directive is not evidence that code was
        # landed. ``milestones.accepted`` counts milestones that passed the
        # acceptance gate. Both derive from durable tables.
        out["tasks.integrated"] = int(integrated_rows[0][0]) if integrated_rows else 0
        out["milestones.accepted"] = (
            int(milestone_rows[0][0]) if milestone_rows else 0
        )
        tokens_in = tokens_out = tokens_reasoning = 0
        for row in result_rows:
            try:
                result = json.loads(row[0]) if isinstance(row[0], str) else row[0]
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(result, dict):
                continue
            tokens_in += int(result.get("input_tokens") or 0)
            tokens_out += int(result.get("output_tokens") or 0)
            tokens_reasoning += int(result.get("reasoning_tokens") or 0)
        out["worker.tokens_in"] = tokens_in
        out["worker.tokens_out"] = tokens_out
        out["worker.tokens_reasoning"] = tokens_reasoning
        return out

    def all(self) -> dict[str, int]:
        """Merged view: derived counters overlaid with maintained ones."""
        merged = self.derived()
        merged.update(self.snapshot())
        return dict(sorted(merged.items()))