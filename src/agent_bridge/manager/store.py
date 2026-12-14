"""SQLite persistence for the engineering-manager layer (Phase 4D).

Like :class:`~agent_bridge.taskstore.TaskStore`, this shares the
:class:`~agent_bridge.storage.JobStore` *connection and lock* so manager
records commit atomically alongside the task-layer events they trigger.

Three concerns live here:

- **escalations** — deduplicated, fingerprinted records (Phase 4A §10.4, §12.1).
  Phase 4D only ever writes ``status = 'open'``; resolution and packet
  rendering are Phase 4E.
- **manager_batches / manager_decisions** — the idempotency pair (Phase 4A
  §8.4). ``manager_decisions.batch_id`` is UNIQUE, so a redelivered batch can
  never apply a second decision.
- **metrics_counters** is owned by :class:`~agent_bridge.manager.metrics.
  MetricsStore` (same connection), not here.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from typing import Any, Optional

from ..models import utc_now
from .models import EscalationRecord, SeverityValue


class ManagerStore:
    """Persistence for escalations, manager batches, and decisions."""

    def __init__(self, store) -> None:  # JobStore — duck-typed to avoid a cycle
        self._store = store

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._store.connection

    @property
    def _lock(self) -> threading.RLock:
        return self._store.lock

    # ---------------------------------------------------------- escalations

    def insert_escalation(self, record: EscalationRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO escalations (
                    escalation_id, project_id, task_id, fingerprint, severity,
                    status, occurrences, packet_path, resolution_ref, detail,
                    created_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.escalation_id,
                    record.project_id,
                    record.task_id,
                    record.fingerprint,
                    record.severity,
                    record.status,
                    record.occurrences,
                    record.packet_path,
                    record.resolution_ref,
                    json.dumps(record.detail),
                    record.created_at or utc_now(),
                    record.resolved_at,
                ),
            )
            self._conn.commit()

    def get_escalation(self, escalation_id: str) -> Optional[EscalationRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM escalations WHERE escalation_id = ?",
                (escalation_id,),
            ).fetchone()
        return self._row_to_escalation(row) if row is not None else None

    def find_open_by_fingerprint(self, fingerprint: str) -> Optional[EscalationRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM escalations WHERE fingerprint = ? "
                "AND status != 'resolved' ORDER BY created_at ASC LIMIT 1",
                (fingerprint,),
            ).fetchone()
        return self._row_to_escalation(row) if row is not None else None

    def list_escalations(
        self,
        project_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> list[EscalationRecord]:
        query = "SELECT * FROM escalations"
        clauses: list[str] = []
        params: list[Any] = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at ASC"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._row_to_escalation(row) for row in rows]

    def upsert_open_escalation(
        self,
        *,
        project_id: str,
        fingerprint: str,
        task_id: Optional[str] = None,
        severity: SeverityValue = "warning",
        detail: Optional[dict[str, Any]] = None,
    ) -> tuple[EscalationRecord, bool]:
        """Atomically record an escalation, deduplicating on an open
        fingerprint (Phase 4A §10.4).

        Returns ``(record, created)``. When an open escalation with the same
        fingerprint already exists its ``occurrences`` counter is incremented
        and the existing record returned (``created=False``); otherwise a new
        ``open`` record is inserted (``created=True``). The UNIQUE partial index
        ``idx_escalations_open_fp`` is the backstop against a concurrent
        insert; the resulting IntegrityError is folded into the increment path.
        """
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM escalations WHERE fingerprint = ? "
                "AND status != 'resolved' ORDER BY created_at ASC LIMIT 1",
                (fingerprint,),
            ).fetchone()
            if existing is not None:
                self._conn.execute(
                    "UPDATE escalations SET occurrences = occurrences + 1 "
                    "WHERE escalation_id = ?",
                    (existing["escalation_id"],),
                )
                self._conn.commit()
                updated = self._conn.execute(
                    "SELECT * FROM escalations WHERE escalation_id = ?",
                    (existing["escalation_id"],),
                ).fetchone()
                return self._row_to_escalation(updated), False
            record = EscalationRecord(
                escalation_id=f"esc-{uuid.uuid4().hex[:12]}",
                project_id=project_id,
                task_id=task_id,
                fingerprint=fingerprint,
                severity=severity,
                status="open",
                occurrences=1,
                detail=dict(detail or {}),
                created_at=utc_now(),
            )
            try:
                self._conn.execute(
                    """
                    INSERT INTO escalations (
                        escalation_id, project_id, task_id, fingerprint,
                        severity, status, occurrences, detail, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.escalation_id,
                        record.project_id,
                        record.task_id,
                        record.fingerprint,
                        record.severity,
                        record.status,
                        record.occurrences,
                        json.dumps(record.detail),
                        record.created_at,
                    ),
                )
                self._conn.commit()
            except sqlite3.IntegrityError:
                # A concurrent transaction opened the same fingerprint first;
                # fold this occurrence into the winning record.
                self._conn.rollback()
                winner = self._conn.execute(
                    "SELECT * FROM escalations WHERE fingerprint = ? "
                    "AND status != 'resolved' ORDER BY created_at ASC LIMIT 1",
                    (fingerprint,),
                ).fetchone()
                if winner is None:  # pragma: no cover - defensive
                    raise
                self._conn.execute(
                    "UPDATE escalations SET occurrences = occurrences + 1 "
                    "WHERE escalation_id = ?",
                    (winner["escalation_id"],),
                )
                self._conn.commit()
                updated = self._conn.execute(
                    "SELECT * FROM escalations WHERE escalation_id = ?",
                    (winner["escalation_id"],),
                ).fetchone()
                return self._row_to_escalation(updated), False
            return record, True

    def resolve_escalation(
        self, escalation_id: str, resolution_ref: Optional[str] = None
    ) -> Optional[EscalationRecord]:
        """Mark an escalation resolved (Phase 4E uses this; provided here so
        the schema is complete). Returns the updated record or None."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE escalations SET status = 'resolved', "
                "resolution_ref = ?, resolved_at = ? WHERE escalation_id = ? "
                "AND status != 'resolved'",
                (resolution_ref, utc_now(), escalation_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM escalations WHERE escalation_id = ?",
                (escalation_id,),
            ).fetchone()
        return self._row_to_escalation(row) if row is not None else None

    # -------------------------------------------------------------- batches

    def insert_batch(
        self,
        *,
        batch_id: str,
        project_id: str,
        cursor_start: int,
        cursor_end: int,
    ) -> bool:
        """Register a delivered batch. Returns False if the batch_id already
        exists (a redelivery), True if this is the first delivery."""
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO manager_batches (
                        batch_id, project_id, cursor_start, cursor_end,
                        status, created_at
                    ) VALUES (?, ?, ?, ?, 'delivered', ?)
                    """,
                    (batch_id, project_id, cursor_start, cursor_end, utc_now()),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                self._conn.rollback()
                return False

    def get_batch(self, batch_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM manager_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def mark_batch_acked(self, batch_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE manager_batches SET status = 'acked', acked_at = ? "
                "WHERE batch_id = ?",
                (utc_now(), batch_id),
            )
            self._conn.commit()

    def list_unacked_batches(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM manager_batches WHERE status = 'delivered' "
                "ORDER BY created_at ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    # ----------------------------------------------------------- decisions

    def insert_decision(
        self,
        *,
        batch_id: str,
        project_id: str,
        decision: dict[str, Any],
        rationale: Optional[str] = None,
    ) -> tuple[bool, str]:
        """Persist the structured decision for a batch.

        ``manager_decisions.batch_id`` is UNIQUE: returns ``(False, existing_id)``
        when a decision for this batch already exists (idempotent redelivery),
        else ``(True, new_decision_id)``.
        """
        decision_id = f"dec-{uuid.uuid4().hex[:12]}"
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO manager_decisions (
                        decision_id, batch_id, project_id, decision_json,
                        rationale, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        decision_id,
                        batch_id,
                        project_id,
                        json.dumps(decision),
                        rationale,
                        utc_now(),
                    ),
                )
                self._conn.commit()
                return True, decision_id
            except sqlite3.IntegrityError:
                self._conn.rollback()
                row = self._conn.execute(
                    "SELECT decision_id FROM manager_decisions WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone()
                return False, (row["decision_id"] if row is not None else "")

    def get_decision_by_batch(self, batch_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM manager_decisions WHERE batch_id = ?", (batch_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "decision_id": row["decision_id"],
            "batch_id": row["batch_id"],
            "project_id": row["project_id"],
            "decision": json.loads(row["decision_json"]),
            "rationale": row["rationale"],
            "created_at": row["created_at"],
        }

    def list_decisions(
        self, project_id: Optional[str] = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM manager_decisions"
        params: list[Any] = []
        if project_id is not None:
            query += " WHERE project_id = ?"
            params.append(project_id)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [
            {
                "decision_id": row["decision_id"],
                "batch_id": row["batch_id"],
                "project_id": row["project_id"],
                "decision": json.loads(row["decision_json"]),
                "rationale": row["rationale"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # ---------------------------------------------------------- row mapping

    @staticmethod
    def _row_to_escalation(row) -> EscalationRecord:
        return EscalationRecord(
            escalation_id=row["escalation_id"],
            project_id=row["project_id"],
            task_id=row["task_id"],
            fingerprint=row["fingerprint"],
            severity=row["severity"],
            status=row["status"],
            occurrences=row["occurrences"],
            packet_path=row["packet_path"],
            resolution_ref=row["resolution_ref"],
            detail=json.loads(row["detail"] or "{}"),
            created_at=row["created_at"],
            resolved_at=row["resolved_at"],
        )