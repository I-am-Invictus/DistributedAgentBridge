"""Durable, narrowly scoped operator actions for chief-engineer sessions."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any


class OperatorSessionStore:
    def __init__(self, path: str) -> None:
        self.path = path
        self.lock = threading.RLock()
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout=5000")
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS operator_sessions (
                id INTEGER PRIMARY KEY,
                role TEXT NOT NULL,
                project_id TEXT NOT NULL,
                directory TEXT NOT NULL,
                model TEXT NOT NULL,
                session_id TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                last_status TEXT NOT NULL DEFAULT 'created'
            );
            CREATE TABLE IF NOT EXISTS operator_requests (
                idempotency_key TEXT PRIMARY KEY,
                action TEXT NOT NULL,
                request_hash TEXT NOT NULL,
                response_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS operator_audit (
                id INTEGER PRIMARY KEY,
                action TEXT NOT NULL,
                project_id TEXT,
                session_id TEXT,
                request_id TEXT,
                detail TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS usage_samples (
                sample_key TEXT PRIMARY KEY,
                role TEXT NOT NULL,
                project_id TEXT,
                session_id TEXT NOT NULL,
                provider TEXT,
                model TEXT,
                observed_at TEXT NOT NULL,
                session_updated_at TEXT,
                input_tokens INTEGER,
                output_tokens INTEGER,
                reasoning_tokens INTEGER,
                cached_tokens INTEGER,
                source TEXT NOT NULL
            );
        """)
        self.connection.commit()

    def request(self, key: str, action: str, body: dict[str, Any], now: str) -> dict[str, Any] | None:
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with self.lock:
            row = self.connection.execute("SELECT action, request_hash, response_json FROM operator_requests WHERE idempotency_key=?", (key,)).fetchone()
            if row is None:
                return None
            if row["action"] != action or row["request_hash"] != digest:
                raise ValueError("idempotency key was already used for a different request")
            return json.loads(row["response_json"])

    def save_request(self, key: str, action: str, body: dict[str, Any], response: dict[str, Any], now: str) -> None:
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with self.lock:
            self.connection.execute("INSERT INTO operator_requests VALUES (?, ?, ?, ?, ?)", (key, action, digest, json.dumps(response, separators=(",", ":")), now))
            self.connection.commit()

    def claim_prompt(self, key: str, body: dict[str, Any], unknown: dict[str, Any], now: str) -> bool:
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with self.lock:
            cursor = self.connection.execute(
                "INSERT OR IGNORE INTO operator_requests VALUES (?, ?, ?, ?, ?)",
                (key, "prompt_chief_session", digest, json.dumps(unknown, separators=(",", ":")), now),
            )
            self.connection.commit()
            return cursor.rowcount == 1

    def complete_prompt(self, key: str, response: dict[str, Any]) -> None:
        with self.lock:
            try:
                self.connection.execute("UPDATE operator_requests SET response_json=? WHERE idempotency_key=?", (json.dumps(response, separators=(",", ":")), key))
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def save_session(self, role: str, project_id: str, directory: str, model: str, session_id: str, now: str) -> None:
        with self.lock:
            self.connection.execute("INSERT INTO operator_sessions (role, project_id, directory, model, session_id, created_at) VALUES (?, ?, ?, ?, ?, ?)", (role, project_id, directory, model, session_id, now))
            self.connection.commit()

    def audit(self, action: str, project_id: str | None, session_id: str | None, request_id: str | None, detail: str, now: str) -> None:
        with self.lock:
            self.connection.execute("INSERT INTO operator_audit (action, project_id, session_id, request_id, detail, created_at) VALUES (?, ?, ?, ?, ?, ?)", (action, project_id, session_id, request_id, detail[:500], now))
            self.connection.commit()

    def project_for_session(self, session_id: str) -> str | None:
        with self.lock:
            row = self.connection.execute("SELECT project_id FROM operator_sessions WHERE session_id=?", (session_id,)).fetchone()
        return str(row["project_id"]) if row else None

    def sessions_for_project(self, project_id: str, role: str | None = None) -> set[str]:
        with self.lock:
            sql = "SELECT session_id FROM operator_sessions WHERE project_id=?"
            args = (project_id,)
            if role is not None:
                sql += " AND role=?"
                args += (role,)
            rows = self.connection.execute(sql, args).fetchall()
        return {str(row["session_id"]) for row in rows}

    def project_for_sessions(self) -> dict[str, str]:
        with self.lock:
            rows = self.connection.execute("SELECT session_id, project_id FROM operator_sessions").fetchall()
        return {str(row["session_id"]): str(row["project_id"]) for row in rows}

    def save_usage_samples(self, samples: list[dict[str, Any]]) -> None:
        with self.lock:
            self.connection.executemany(
                """INSERT INTO usage_samples
                (sample_key, role, project_id, session_id, provider, model, observed_at,
                 session_updated_at, input_tokens, output_tokens, reasoning_tokens,
                 cached_tokens, source)
                VALUES (:sample_key, :role, :project_id, :session_id, :provider, :model,
                        :observed_at, :session_updated_at, :input_tokens, :output_tokens,
                        :reasoning_tokens, :cached_tokens, :source)
                ON CONFLICT(sample_key) DO UPDATE SET observed_at=excluded.observed_at,
                input_tokens=excluded.input_tokens, output_tokens=excluded.output_tokens,
                reasoning_tokens=excluded.reasoning_tokens, cached_tokens=excluded.cached_tokens""",
                samples,
            )
            self.connection.commit()

    def usage_samples(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.connection.execute("SELECT * FROM usage_samples ORDER BY observed_at DESC").fetchall()
        return [dict(row) for row in rows]
