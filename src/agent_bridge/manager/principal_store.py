"""SQLite persistence for the principal-engineer layer (Phase 4E).

Shares the :class:`~agent_bridge.storage.JobStore` connection and lock (like
:class:`~agent_bridge.manager.store.ManagerStore`) so principal records commit
atomically alongside the events they trigger.

Two tables (schema v3):

- ``principal_packets`` — rendered packets; ``status`` is ``rendered`` until
  a response is accepted, then ``answered``. Pending decisions survive
  restarts because the row is durable from render time (Phase 4E brief §14).
- ``principal_responses`` — one row per submitted response. ``packet_id`` is
  UNIQUE: a duplicate submission can never insert a second row, and the
  submission pipeline rejects it before applying anything, so duplicate
  response submission cannot repeat applied actions.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from typing import Any, Optional

from ..models import utc_now
from .principal_models import (
    PrincipalPacket,
    PrincipalPacketRecord,
    PrincipalResponse,
    PrincipalResponseRecord,
)


class PrincipalStore:
    """Persistence for principal packets and responses."""

    def __init__(self, store) -> None:  # JobStore — duck-typed to avoid a cycle
        self._store = store

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._store.connection

    @property
    def _lock(self) -> threading.RLock:
        return self._store.lock

    # -------------------------------------------------------------- packets

    def insert_packet(self, record: PrincipalPacketRecord) -> bool:
        """Insert a rendered packet. Returns False if the packet_id already
        exists (idempotent re-render), True on first insert."""
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO principal_packets (
                        packet_id, project_id, kind, status, fingerprint,
                        path, request_json, created_at, answered_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.packet_id,
                        record.project_id,
                        record.kind,
                        record.status,
                        record.fingerprint,
                        record.path,
                        json.dumps(record.request.model_dump(mode="json")),
                        record.created_at or utc_now(),
                        record.answered_at,
                    ),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                self._conn.rollback()
                return False

    def get_packet(self, packet_id: str) -> Optional[PrincipalPacketRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM principal_packets WHERE packet_id = ?",
                (packet_id,),
            ).fetchone()
        return self._row_to_packet_record(row) if row is not None else None

    def list_packets(
        self,
        project_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> list[PrincipalPacketRecord]:
        query = "SELECT * FROM principal_packets"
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
        return [self._row_to_packet_record(row) for row in rows]

    def mark_packet_answered(self, packet_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE principal_packets SET status = 'answered', answered_at = ? "
                "WHERE packet_id = ?",
                (utc_now(), packet_id),
            )
            self._conn.commit()

    def mark_escalation_packet(
        self, escalation_id: str, packet_path: Optional[str]
    ) -> None:
        """Record that a principal packet was rendered for an escalation
        (escalations.status -> ``packet_rendered``, Phase 4A §12.1)."""
        with self._lock:
            self._conn.execute(
                "UPDATE escalations SET status = 'packet_rendered', packet_path = ? "
                "WHERE escalation_id = ? AND status = 'open'",
                (packet_path, escalation_id),
            )
            self._conn.commit()

    # ------------------------------------------------------------ responses

    def insert_response(
        self,
        *,
        packet_id: str,
        response: PrincipalResponse,
        validation: str,
        validation_reason: Optional[str] = None,
        applied: Optional[dict[str, Any]] = None,
    ) -> tuple[bool, str]:
        """Persist one submitted response. ``packet_id`` is UNIQUE: returns
        ``(False, existing_response_id)`` when a response for this packet
        already exists (duplicate submission), else ``(True, new_id)``."""
        response_id = f"pres-{uuid.uuid4().hex[:12]}"
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO principal_responses (
                        response_id, packet_id, response_json, validation,
                        validation_reason, applied_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        response_id,
                        packet_id,
                        json.dumps(response.model_dump(mode="json")),
                        validation,
                        validation_reason,
                        json.dumps(applied) if applied is not None else None,
                        utc_now(),
                    ),
                )
                self._conn.commit()
                return True, response_id
            except sqlite3.IntegrityError:
                self._conn.rollback()
                row = self._conn.execute(
                    "SELECT response_id FROM principal_responses WHERE packet_id = ?",
                    (packet_id,),
                ).fetchone()
                return False, (row["response_id"] if row is not None else "")

    def get_response_by_packet(self, packet_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM principal_responses WHERE packet_id = ?",
                (packet_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "response_id": row["response_id"],
            "packet_id": row["packet_id"],
            "response": json.loads(row["response_json"]),
            "validation": row["validation"],
            "validation_reason": row["validation_reason"],
            "applied": json.loads(row["applied_json"]) if row["applied_json"] else None,
            "created_at": row["created_at"],
        }

    def update_response_applied(
        self, response_id: str, applied: dict[str, Any]
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE principal_responses SET applied_json = ? WHERE response_id = ?",
                (json.dumps(applied), response_id),
            )
            self._conn.commit()

    # ---------------------------------------------------------- row mapping

    @staticmethod
    def _row_to_packet_record(row) -> PrincipalPacketRecord:
        return PrincipalPacketRecord(
            packet_id=row["packet_id"],
            project_id=row["project_id"],
            kind=row["kind"],
            status=row["status"],
            fingerprint=row["fingerprint"],
            path=row["path"],
            request=PrincipalPacket.model_validate(json.loads(row["request_json"])),
            created_at=row["created_at"],
            answered_at=row["answered_at"],
        )