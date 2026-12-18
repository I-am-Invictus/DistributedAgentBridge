"""SQLite-backed persistence for jobs and their logs.

The store owns a single connection guarded by an RLock (WAL mode), so it is
safe to use from multiple worker callbacks and the MCP request handlers.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from typing import Any, Optional

from .models import (
    EventRecord,
    Job,
    JobLogRecord,
    JobState,
    WorktreeInfo,
    is_valid_transition,
    utc_now,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    task TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    worker_id TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    result TEXT,
    error TEXT,
    status_message TEXT
);

CREATE TABLE IF NOT EXISTS job_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs (job_id)
);

CREATE INDEX IF NOT EXISTS idx_job_logs_job_id ON job_logs (job_id);

CREATE TABLE IF NOT EXISTS worktrees (
    job_id TEXT PRIMARY KEY,
    repo_path TEXT NOT NULL,
    branch TEXT NOT NULL,
    path TEXT NOT NULL,
    base TEXT,
    created_at TEXT NOT NULL,
    removed_at TEXT
);
"""

#: Phase 4B migration (user_version 1): durable task layer, event log, and
#: additive ``jobs`` columns. All statements are additive — no existing table
#: or column is altered or dropped. Idempotent under repeated execution and
#: safe on fresh databases (the base ``_SCHEMA`` above runs first).
_SCHEMA_V1_TABLES = """
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS milestones (
    milestone_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    title TEXT NOT NULL,
    plan_ref TEXT,
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    project_id TEXT REFERENCES projects(project_id),
    milestone_id TEXT REFERENCES milestones(milestone_id),
    title TEXT NOT NULL,
    spec TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    attempts_used INTEGER NOT NULL DEFAULT 0,
    authorized_files TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_deps (
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    depends_on TEXT NOT NULL REFERENCES tasks(task_id),
    on_event TEXT NOT NULL DEFAULT 'completed',
    PRIMARY KEY (task_id, depends_on)
);

CREATE TABLE IF NOT EXISTS task_attempts (
    attempt_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    attempt_no INTEGER NOT NULL,
    job_id TEXT,
    state TEXT NOT NULL DEFAULT 'submitted',
    error_class TEXT,
    notes TEXT,
    created_at TEXT NOT NULL,
    ended_at TEXT,
    UNIQUE (task_id, attempt_no)
);

CREATE TABLE IF NOT EXISTS reviews (
    review_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    attempt_id TEXT,
    reviewer TEXT NOT NULL,
    verdict TEXT NOT NULL,
    findings TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS integrations (
    integration_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    status TEXT NOT NULL,
    branch TEXT,
    base TEXT,
    merged_commit TEXT,
    conflict_notes TEXT,
    rejection_reason TEXT,
    decided_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    project_id TEXT,
    payload TEXT NOT NULL DEFAULT '{}',
    severity TEXT NOT NULL DEFAULT 'info'
);

CREATE INDEX IF NOT EXISTS idx_events_entity
    ON events (entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events (kind);

CREATE TABLE IF NOT EXISTS manager_state (
    consumer TEXT PRIMARY KEY,
    cursor INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""
#: Note: ``idx_jobs_task_id`` is deliberately NOT in this script — the
#: ``jobs.task_id`` column does not exist until the additive-column step
#: below runs, and the index is created there instead.

#: Additive ``jobs`` columns applied by the v1 migration. SQLite has no
#: ``ADD COLUMN IF NOT EXISTS``, so each column is checked against
#: ``table_info`` first — this keeps the migration replay-safe even after a
#: partially applied attempt.
_V1_JOB_COLUMNS: tuple[tuple[str, str], ...] = (
    ("error_class", "TEXT"),
    ("task_id", "TEXT"),
)

#: Phase 4D migration (user_version 2): the local engineering-manager layer.
#: All statements are additive — no existing table or column is altered or
#: dropped. Idempotent under repeated execution (``IF NOT EXISTS``) and safe
#: on fresh databases (the base ``_SCHEMA`` and the v1 script run first).
#:
#: * ``escalations`` — deduplicated escalation records (Phase 4A §10.4, §12.1).
#:   Phase 4D *prepares* them (fingerprint, dedupe, deterministic severity);
#:   principal-packet rendering and resolution stay in Phase 4E, so 4D only
#:   ever writes ``status = 'open'``. The ``detail`` column is a compact JSON
#:   handoff (deterministic signals + the manager's bounded ask) so 4E can
#:   render a packet without re-deriving context; it never holds raw logs or
#:   transcripts.
#: * ``manager_batches`` — one row per delivered event batch, keyed by a
#:   deterministic ``batch_id`` derived from the event range it covers.
#: * ``manager_decisions`` — the structured decision applied for a batch.
#:   ``batch_id`` is UNIQUE: a redelivered batch can never apply a second
#:   decision (Phase 4A §8.4 idempotency).
#: * ``metrics_counters`` — cost-first operational counters (§13.4), derived
#:   deterministically from events and job rows (never from LLM inference).
_SCHEMA_V2_TABLES = """
CREATE TABLE IF NOT EXISTS escalations (
    escalation_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    task_id TEXT REFERENCES tasks(task_id),
    fingerprint TEXT NOT NULL,
    severity TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    occurrences INTEGER NOT NULL DEFAULT 1,
    packet_path TEXT,
    resolution_ref TEXT,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_escalations_open_fp
    ON escalations (fingerprint) WHERE status != 'resolved';

CREATE TABLE IF NOT EXISTS manager_batches (
    batch_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    cursor_start INTEGER NOT NULL,
    cursor_end INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'delivered',
    created_at TEXT NOT NULL,
    acked_at TEXT
);

CREATE TABLE IF NOT EXISTS manager_decisions (
    decision_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL,
    decision_json TEXT NOT NULL,
    rationale TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_manager_decisions_project
    ON manager_decisions (project_id);

CREATE TABLE IF NOT EXISTS metrics_counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""

#: Phase 4E migration (user_version 3): the principal-engineer interface and
#: cost-first controls. All statements are additive — no existing table or
#: column is altered or dropped. Idempotent under repeated execution
#: (``IF NOT EXISTS``) and safe on fresh databases.
#:
#: * ``principal_packets`` — rendered principal-engineer packets (Phase 4A
#:   §10.1, §12.1). ``status`` is ``rendered`` until a response is accepted;
#:   ``request_json`` is the compact packet payload (never raw logs or
#:   transcripts); ``fingerprint`` is the content hash responses must match.
#: * ``principal_responses`` — one row per submitted response. ``packet_id``
#:   is UNIQUE: a duplicate submission can never apply a second set of
#:   decisions. ``validation`` records the boundary outcome (``accepted`` /
#:   ``rejected``) and ``applied_json`` the decisions actually applied.
#: * ``cost_policy`` — runtime cost-policy overrides (key/value), layered
#:   over the registry's ``cost:`` section; persists across restarts.
#: * ``cost_usage`` — append-only external-usage accounting. ``source``
#:   distinguishes ``measured``, ``estimated``, and ``operator_reported``
#:   values; unknown usage is recorded explicitly, never as zero.
_SCHEMA_V3_TABLES = """
CREATE TABLE IF NOT EXISTS principal_packets (
    packet_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'rendered',
    fingerprint TEXT NOT NULL,
    path TEXT,
    request_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    answered_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_principal_packets_project
    ON principal_packets (project_id);

CREATE TABLE IF NOT EXISTS principal_responses (
    response_id TEXT PRIMARY KEY,
    packet_id TEXT NOT NULL UNIQUE REFERENCES principal_packets(packet_id),
    response_json TEXT NOT NULL,
    validation TEXT NOT NULL,
    validation_reason TEXT,
    applied_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cost_policy (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cost_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period_key TEXT NOT NULL,
    counter TEXT NOT NULL,
    source TEXT NOT NULL,
    amount REAL NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cost_usage_period
    ON cost_usage (period_key, counter);
"""

#: Phase 4F.2: additive columns on ``integrations`` backing the safe Git
#: integration executor (worker-result binding, target branch, review and
#: authorization evidence, verification evidence, failure classification,
#: and the pre-merge rollback reference).
_V4_INTEGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("worker_commit", "TEXT"),
    ("target_branch", "TEXT"),
    ("review_ref", "TEXT"),
    ("authorization", "TEXT"),
    ("verification", "TEXT"),
    ("failure_class", "TEXT"),
    ("rollback_ref", "TEXT"),
)

#: Phase A milestone-domain migration (user_version 5): additive columns on
#: ``milestones`` for the extended domain (``docs/milestone-organization-
#: design.md`` §Target domain): objective, scope, exclusions, owner,
#: acceptance policy, priority, required deliverables, and verification
#: requirements. All statements are additive — no existing table or column is
#: altered or dropped. Columns are nullable and added only when missing, so
#: a crash mid-migration re-applies idempotently on the next startup and
#: pre-existing rows are never rewritten: their new columns stay NULL and the
#: safe legacy defaults (``objective=None``, empty scope/exclusions/
#: deliverables/verification lists, ``owner=None``, ``acceptance_policy=
#: "manual"``, ``priority=None``) are applied by the model and the store's
#: row->model conversion rather than fabricated into stored data.
_V5_MILESTONE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("objective", "TEXT"),
    ("scope", "TEXT"),
    ("exclusions", "TEXT"),
    ("owner", "TEXT"),
    ("acceptance_policy", "TEXT"),
    ("priority", "INTEGER"),
    ("required_deliverables", "TEXT"),
    ("verification_requirements", "TEXT"),
)

#: Schema version this code implements. Databases recording a *higher*
#: version were written by newer code and are rejected explicitly rather
#: than risked on an unknown schema (Phase 4B brief §5).
SCHEMA_VERSION = 17

_V6_DDL = (
    """CREATE UNIQUE INDEX IF NOT EXISTS v2_active_milestone ON milestones(project_id)
       WHERE lifecycle = 'v2' AND status NOT IN ('planned', 'ready', 'accepted', 'cancelled')""",
    """CREATE TABLE IF NOT EXISTS milestone_dependencies (
        milestone_id TEXT NOT NULL REFERENCES milestones,
        depends_on TEXT NOT NULL REFERENCES milestones,
        PRIMARY KEY (milestone_id, depends_on), CHECK (milestone_id != depends_on)
    )""",
    """CREATE TABLE IF NOT EXISTS organization_requests (
        principal_id TEXT NOT NULL, project_id TEXT NOT NULL REFERENCES projects,
        request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, result TEXT NOT NULL,
        PRIMARY KEY (principal_id, project_id, request_id)
    )""",
)

_V7_DDL = (
    """CREATE TABLE IF NOT EXISTS engineering_responsibilities (
        responsibility_id TEXT PRIMARY KEY NOT NULL,
        project_id TEXT NOT NULL REFERENCES projects,
        milestone_id TEXT NOT NULL REFERENCES milestones,
        task_id TEXT REFERENCES tasks,
        owner_id TEXT NOT NULL, owner_role TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('planning', 'work', 'review', 'consolidation')),
        state TEXT NOT NULL CHECK (state IN ('assigned', 'acknowledged', 'completed', 'cancelled')),
        revision INTEGER NOT NULL CHECK (revision >= 1),
        submission_id TEXT REFERENCES deliverable_submissions,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        CHECK ((task_id IS NOT NULL) = (kind IN ('work', 'review'))),
        CHECK ((submission_id IS NOT NULL) = (kind = 'review'))
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS v2_open_task_responsibility
       ON engineering_responsibilities(task_id) WHERE state IN ('assigned', 'acknowledged')""",
    """CREATE UNIQUE INDEX IF NOT EXISTS v2_milestone_responsibility
       ON engineering_responsibilities(milestone_id, kind) WHERE task_id IS NULL""",
    """CREATE INDEX IF NOT EXISTS v2_responsibility_owner
       ON engineering_responsibilities(project_id, owner_id, owner_role, responsibility_id)""",
    """CREATE TABLE IF NOT EXISTS deliverable_submissions (
        submission_id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL REFERENCES tasks,
        revision INTEGER NOT NULL CHECK (revision >= 1), worker_id TEXT NOT NULL,
        artifact_ref TEXT NOT NULL, summary TEXT NOT NULL,
        supersedes TEXT REFERENCES deliverable_submissions, created_at TEXT NOT NULL,
        UNIQUE (task_id, revision)
    )""",
    """CREATE TABLE IF NOT EXISTS deliverable_decisions (
        submission_id TEXT PRIMARY KEY NOT NULL REFERENCES deliverable_submissions,
        responsibility_id TEXT NOT NULL UNIQUE REFERENCES engineering_responsibilities,
        reviewer_id TEXT NOT NULL, verdict TEXT NOT NULL CHECK (verdict IN ('accept', 'correct')),
        feedback TEXT NOT NULL, created_at TEXT NOT NULL
    )""",
    *(
        f"""CREATE TRIGGER IF NOT EXISTS {table}_no_{op} BEFORE {op.upper()} ON {table}
            BEGIN SELECT RAISE(ABORT, 'deliverable evidence is immutable'); END"""
        for table in ("deliverable_submissions", "deliverable_decisions") for op in ("update", "delete")
    ),
)

# Assignment A: immutable Manager consolidation packages.  The responsibility
# index is widened by owner role so a completed Manager consolidation can hand
# the exact package to a distinct Chief Engineer responsibility.
_V8_DDL = (
    "DROP INDEX IF EXISTS v2_milestone_responsibility",
    """CREATE UNIQUE INDEX IF NOT EXISTS v2_milestone_responsibility
       ON engineering_responsibilities(milestone_id, kind, owner_role)
       WHERE task_id IS NULL""",
    """CREATE TABLE IF NOT EXISTS consolidated_packages (
        package_id TEXT PRIMARY KEY NOT NULL,
        project_id TEXT NOT NULL REFERENCES projects,
        milestone_id TEXT NOT NULL REFERENCES milestones,
        package_revision INTEGER NOT NULL CHECK (package_revision >= 1),
        submission_ids TEXT NOT NULL,
        decision_ids TEXT NOT NULL,
        scope_coverage TEXT NOT NULL,
        cancelled_task_ids TEXT NOT NULL,
        known_limitations TEXT NOT NULL,
        proposed_verification TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (milestone_id, package_revision)
    )""",
    "CREATE INDEX IF NOT EXISTS v2_packages_milestone ON consolidated_packages(milestone_id, package_revision)",
)

# Assignment A corrections and Assignment B package review.  Open milestone
# responsibilities are unique; completed rows remain immutable history and do
# not block a later correction cycle.  Package bindings make each Chief review
# point at one exact immutable package revision.
_V9_DDL = (
    "DROP INDEX IF EXISTS v2_milestone_responsibility",
    """CREATE UNIQUE INDEX IF NOT EXISTS v2_milestone_responsibility
       ON engineering_responsibilities(milestone_id, kind, owner_role)
       WHERE task_id IS NULL AND state IN ('assigned', 'acknowledged')""",
    "ALTER TABLE engineering_responsibilities ADD COLUMN package_id TEXT",
    "ALTER TABLE engineering_responsibilities ADD COLUMN package_revision INTEGER",
    """CREATE TABLE IF NOT EXISTS package_review_decisions (
        decision_id TEXT PRIMARY KEY NOT NULL,
        package_id TEXT NOT NULL REFERENCES consolidated_packages(package_id),
        package_revision INTEGER NOT NULL CHECK (package_revision >= 1),
        responsibility_id TEXT NOT NULL UNIQUE REFERENCES engineering_responsibilities,
        reviewer_id TEXT NOT NULL,
        verdict TEXT NOT NULL CHECK (verdict IN ('approve', 'correct')),
        feedback TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS v2_package_review_package ON package_review_decisions(package_id, package_revision)",
    *(
        f"""CREATE TRIGGER IF NOT EXISTS {table}_no_{op} BEFORE {op.upper()} ON {table}
            BEGIN SELECT RAISE(ABORT, 'consolidated evidence is immutable'); END"""
        for table in ("consolidated_packages", "package_review_decisions") for op in ("update", "delete")
    ),
)


_V10_DDL = (
    """CREATE TABLE IF NOT EXISTS v2_integration_intents (
        integration_id TEXT PRIMARY KEY NOT NULL REFERENCES integrations,
        project_id TEXT NOT NULL REFERENCES projects,
        task_id TEXT NOT NULL REFERENCES tasks,
        package_decision_id TEXT NOT NULL REFERENCES package_review_decisions,
        submission_id TEXT NOT NULL REFERENCES deliverable_submissions,
        milestone_revision INTEGER NOT NULL,
        repository TEXT NOT NULL, verification_command TEXT NOT NULL,
        candidate_commit TEXT, observed_tip TEXT, observed_marker TEXT,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS v2_integration_submission ON v2_integration_intents(submission_id)",
    "CREATE INDEX IF NOT EXISTS v2_integration_task ON v2_integration_intents(task_id)",
)

# Assignment D: milestone-level evidence is a content-addressed snapshot of
# the approved package and observed landings.  Decisions never update it.
_V11_DDL = (
    """CREATE TABLE IF NOT EXISTS milestone_verification_evidence (
        evidence_id TEXT PRIMARY KEY NOT NULL,
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        milestone_id TEXT NOT NULL REFERENCES milestones(milestone_id),
        evidence_revision INTEGER NOT NULL CHECK (evidence_revision >= 1),
        milestone_revision INTEGER NOT NULL,
        package_id TEXT NOT NULL REFERENCES consolidated_packages(package_id),
        package_revision INTEGER NOT NULL,
        package_decision_id TEXT NOT NULL REFERENCES package_review_decisions(decision_id),
        submission_ids TEXT NOT NULL, integration_ids TEXT NOT NULL,
        repository TEXT NOT NULL, target_ref TEXT NOT NULL, target_tip TEXT NOT NULL,
        checks TEXT NOT NULL, manual_tests TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (milestone_id, evidence_revision)
    )""",
    """CREATE TABLE IF NOT EXISTS milestone_acceptance_decisions (
        decision_id TEXT PRIMARY KEY NOT NULL,
        evidence_id TEXT NOT NULL REFERENCES milestone_verification_evidence(evidence_id),
        evidence_revision INTEGER NOT NULL,
        responsibility_id TEXT NOT NULL UNIQUE REFERENCES engineering_responsibilities,
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        milestone_id TEXT NOT NULL REFERENCES milestones(milestone_id),
        reviewer_id TEXT NOT NULL, verdict TEXT NOT NULL CHECK (verdict IN ('accept', 'correct')),
        feedback TEXT NOT NULL, reopen_task_ids TEXT NOT NULL, created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS v2_evidence_milestone ON milestone_verification_evidence(milestone_id, evidence_revision)",
    *(
        f"""CREATE TRIGGER IF NOT EXISTS {table}_no_{op} BEFORE {op.upper()} ON {table}
            BEGIN SELECT RAISE(ABORT, 'milestone evidence is immutable'); END"""
        for table in ("milestone_verification_evidence", "milestone_acceptance_decisions")
        for op in ("update", "delete")
    ),
)

_V12_DDL = (
    "ALTER TABLE milestone_verification_evidence ADD COLUMN submission_revisions TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE engineering_responsibilities ADD COLUMN evidence_id TEXT",
    "ALTER TABLE engineering_responsibilities ADD COLUMN evidence_revision INTEGER",
)

_V13_DDL = (
    """CREATE TABLE IF NOT EXISTS communications (
        communication_id TEXT PRIMARY KEY NOT NULL,
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        sender_id TEXT NOT NULL, recipient_id TEXT NOT NULL,
        milestone_id TEXT, task_id TEXT, communication_type TEXT NOT NULL,
        content TEXT NOT NULL, responsibility_id TEXT, evidence_id TEXT,
        related_event_id INTEGER NOT NULL REFERENCES events(id),
        idempotency_key TEXT NOT NULL,
        delivery_state TEXT NOT NULL CHECK (delivery_state IN ('pending', 'delivered', 'unknown', 'failed')),
        attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
        created_at TEXT NOT NULL, delivered_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS communication_receipts (
        receipt_id TEXT PRIMARY KEY NOT NULL,
        communication_id TEXT NOT NULL UNIQUE REFERENCES communications(communication_id),
        recipient_id TEXT NOT NULL, acknowledged_at TEXT, acknowledged_by TEXT,
        created_at TEXT NOT NULL
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS communication_idempotency ON communications(project_id, sender_id, idempotency_key)",
    "CREATE INDEX IF NOT EXISTS communication_recipient ON communications(project_id, recipient_id, communication_id)",
    "CREATE INDEX IF NOT EXISTS communication_delivery ON communications(delivery_state, communication_id)",
)

#: Assignment R1 (``docs/v2-local-continuation.md``): the durable activation
#: ledger. An activation row records one *execution* slot — a bounded attempt
#: to run one engineering role against one configured local endpoint. It is
#: strictly an execution record: durable ``engineering_responsibilities``
#: rows remain the sole authority for ownership, and the ledger never creates
#: a second engineering lifecycle, reassigns work, or infers ownership.
#:
#: Identity and idempotency. ``origin_id``/``origin_revision`` are the
#: immutable origin of the activation. For a responsibility-driven activation
#: the origin is the responsibility (``origin_id = responsibility_id``,
#: ``origin_revision = responsibility.revision``); for a Chief prompt the
#: origin is the request key (``origin_id = request_id``). The unique index
#: ``v2_activation_origin`` on ``(project_id, slot_kind, origin_id,
#: origin_revision)`` is the atomic duplicate-claim guard: two concurrent
#: claims for one origin can produce at most one row. ``context_digest`` is
#: the canonical hash of the activation context; re-claiming an existing
#: origin with a *different* digest is a conflict, never a silent overwrite
#: or a second inference.
#:
#: Responsibility-slot uniqueness. A bound responsibility revision admits at
#: most one *active* activation: the partial unique index
#: ``v2_activation_active_responsibility`` on ``(project_id,
#: responsibility_id, expected_responsibility_revision)`` — restricted to
#: ``responsibility_id IS NOT NULL`` and active statuses — makes a second
#: concurrent claim at the same revision an integrity error, so one
#: responsibility revision can never fan out into parallel inferences.
#: Terminal statuses release the slot; ``ambiguous`` keeps it occupied until
#: explicitly observed or retired.
#:
#: Execution binding. ``principal_id``/``role`` are the server-bound principal
#: and role authorized to execute (never a caller-supplied label).
#: ``endpoint_key`` and ``model`` name the configured local endpoint and the
#: pinned model; ``session_id`` is the upstream session identity, persisted
#: *before* the prompt is issued so it survives a restart. ``lease_generation``
#: is the runtime-lease epoch recorded at claim time; after a restart or a
#: lease takeover it fences the prior owner's non-terminal activations so a
#: stale process can never resume (and never auto-resend) an ambiguous prompt.
#:
#: Cold-load contract (R0 evidence, ``docs/v2-r0-connectivity-results.md``).
#: R0 measured a ~41.41 s cold model load through llama-swap on the Chief
#: endpoint. A long ``sending`` duration is therefore *not* evidence of a
#: failed inference. The ledger has no time-based failure: only an observed
#: upstream error may move an activation to ``failed``; an interrupted or
#: unconfirmed delivery moves it to ``ambiguous``, which blocks automatic
#: retry and requires explicit observation or manual retirement. R2/R3 must
#: size every activation wait to exceed the observed cold-load latency.
#:
#: Status lifecycle. ``claimed`` (slot reserved, send intention persisted)
#: -> ``sending`` (session id persisted, prompt dispatched) -> a terminal
#: ``completed`` / ``failed`` / ``stopped`` / ``superseded``, or the
#: non-terminal ``ambiguous`` state when delivery is interrupted/unconfirmed.
#: ``claimed``, ``sending`` and ``ambiguous`` are the active states that
#: consume per-project and per-principal capacity; terminal states release
#: it. A ``superseded`` slot is terminal and can never be revived.
_V14_DDL = (
    """CREATE TABLE IF NOT EXISTS v2_activations (
        activation_id TEXT PRIMARY KEY NOT NULL,
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        slot_kind TEXT NOT NULL,
        origin_id TEXT NOT NULL,
        origin_revision INTEGER NOT NULL CHECK (origin_revision >= 0),
        principal_id TEXT NOT NULL,
        role TEXT NOT NULL,
        context_digest TEXT NOT NULL,
        lease_generation TEXT NOT NULL,
        endpoint_key TEXT NOT NULL,
        model TEXT NOT NULL,
        session_id TEXT,
        status TEXT NOT NULL CHECK (status IN (
            'claimed', 'sending', 'ambiguous',
            'completed', 'failed', 'stopped', 'superseded')),
        outcome TEXT,
        responsibility_id TEXT,
        expected_responsibility_revision INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        sent_at TEXT,
        completed_at TEXT
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS v2_activation_origin "
    "ON v2_activations(project_id, slot_kind, origin_id, origin_revision)",
    "CREATE INDEX IF NOT EXISTS v2_activation_project "
    "ON v2_activations(project_id, status)",
    "CREATE INDEX IF NOT EXISTS v2_activation_principal "
    "ON v2_activations(principal_id, status)",
    "CREATE INDEX IF NOT EXISTS v2_activation_lease "
    "ON v2_activations(lease_generation, status)",
    "CREATE INDEX IF NOT EXISTS v2_activation_responsibility "
    "ON v2_activations(project_id, responsibility_id, status)",
    # One ACTIVE activation per responsibility revision (hardening concern 1):
    # a bound claim with the same (project, responsibility, revision) cannot
    # produce a second active row, so a responsibility revision can never fan
    # out into parallel inferences. Verified on SQLite 3.45: partial unique
    # indexes with an IN-list predicate are supported and enforce uniqueness.
    "CREATE UNIQUE INDEX IF NOT EXISTS v2_activation_active_responsibility "
    "ON v2_activations(project_id, responsibility_id, expected_responsibility_revision) "
    "WHERE responsibility_id IS NOT NULL AND status IN "
    "('claimed', 'sending', 'ambiguous')",
)

_V15_DDL = (
    """CREATE TABLE IF NOT EXISTS v2_action_receipts (
        action_id TEXT PRIMARY KEY NOT NULL,
        activation_id TEXT NOT NULL UNIQUE REFERENCES v2_activations(activation_id),
        project_id TEXT NOT NULL REFERENCES projects(project_id),
        principal_id TEXT NOT NULL,
        role TEXT NOT NULL,
        responsibility_id TEXT,
        responsibility_revision INTEGER,
        action_kind TEXT NOT NULL,
        payload_digest TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('applied', 'rejected')),
        result TEXT,
        error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS v2_action_receipts_project "
    "ON v2_action_receipts(project_id, created_at)",
)

_V17_DDL = (
    """CREATE TABLE IF NOT EXISTS v2_activation_reconciliations (
        reconciliation_id TEXT PRIMARY KEY NOT NULL,
        request_id TEXT NOT NULL UNIQUE,
        activation_id TEXT NOT NULL REFERENCES v2_activations,
        project_id TEXT NOT NULL REFERENCES projects,
        responsibility_id TEXT,
        expected_responsibility_revision INTEGER,
        expected_status TEXT NOT NULL,
        operator_id TEXT NOT NULL,
        checks TEXT NOT NULL,
        evidence_digest TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('applied', 'rejected')),
        outcome TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS v2_activation_reconciliation_project "
    "ON v2_activation_reconciliations(project_id, created_at)",
    "CREATE INDEX IF NOT EXISTS v2_activation_reconciliation_activation "
    "ON v2_activation_reconciliations(activation_id, created_at)",
)


class SchemaVersionError(Exception):
    """Raised when the database records a newer schema than this code."""


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row[1] == column for row in rows)


def _migrate(conn: sqlite3.Connection) -> int:
    """Bring ``conn`` up to :data:`SCHEMA_VERSION`; return the final version.

    Additive and forward-only. Replay-safe by construction: the version
    guard makes re-running a no-op, table/index DDL uses ``IF NOT EXISTS``,
    and the ``jobs`` columns are added only when missing. The whole
    migration runs inside one transaction where SQLite's script semantics
    allow it; a crash mid-migration leaves the version at its old value and
    the next startup re-applies it idempotently.
    """
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version > SCHEMA_VERSION:
        raise SchemaVersionError(
            f"database schema version {version} is newer than this code "
            f"supports (max {SCHEMA_VERSION}); refusing to operate on an "
            "unknown schema"
        )
    if version < 1:
        # Table/index DDL is idempotent (IF NOT EXISTS) and auto-committed
        # per statement by executescript; the additive columns, index, and
        # version bump run in one transaction. A crash anywhere leaves
        # user_version at its old value, and the next startup re-applies
        # the migration idempotently.
        conn.executescript(_SCHEMA_V1_TABLES)
        with conn:
            for column, coltype in _V1_JOB_COLUMNS:
                if not _column_exists(conn, "jobs", column):
                    conn.execute(
                        f"ALTER TABLE jobs ADD COLUMN {column} {coltype}"
                    )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_task_id ON jobs (task_id)"
            )
            conn.execute("PRAGMA user_version = 1")
        version = 1
    if version < 2:
        # Phase 4D: engineering-manager layer (escalations, batch/decision
        # idempotency, metrics counters). Table DDL is idempotent; the version
        # bump runs in one transaction so a crash mid-migration re-applies on
        # the next startup.
        conn.executescript(_SCHEMA_V2_TABLES)
        with conn:
            conn.execute("PRAGMA user_version = 2")
        version = 2
    if version < 3:
        # Phase 4E: principal-engineer interface and cost-first controls
        # (principal packets/responses, cost-policy overrides, usage
        # accounting). Table DDL is idempotent; the version bump runs in one
        # transaction so a crash mid-migration re-applies on the next start.
        conn.executescript(_SCHEMA_V3_TABLES)
        with conn:
            conn.execute("PRAGMA user_version = 3")
        version = 3
    if version < 4:
        # Phase 4F.2: safe Git integration executor evidence columns on
        # ``integrations``. Additive only; columns are added when missing so
        # a crash mid-migration re-applies idempotently on the next start.
        with conn:
            for column, coltype in _V4_INTEGRATION_COLUMNS:
                if not _column_exists(conn, "integrations", column):
                    conn.execute(
                        f"ALTER TABLE integrations ADD COLUMN {column} {coltype}"
                    )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_integrations_status "
                "ON integrations (status)"
            )
            conn.execute("PRAGMA user_version = 4")
        version = 4
    if version < 5:
        # Phase A: additive milestone-domain columns on ``milestones``. All
        # nullable; safe legacy defaults are applied at the model/conversion
        # layer (never fabricated into stored rows), so pre-existing records
        # are preserved untouched. Columns are added only when missing so a
        # crash mid-migration re-applies idempotently on the next start.
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise SchemaVersionError(f"database schema version {current} is newer than this code")
            if current < 5:
                for column, coltype in _V5_MILESTONE_COLUMNS:
                    if not _column_exists(conn, "milestones", column):
                        conn.execute(f"ALTER TABLE milestones ADD COLUMN {column} {coltype}")
                conn.execute("PRAGMA user_version = 5")
        version = max(current, 5)
    if version < 6:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise SchemaVersionError(f"database schema version {current} is newer than this code")
            if current < 6:
                for column, definition in (
                    ("lifecycle", "TEXT NOT NULL DEFAULT 'legacy' CHECK (lifecycle IN ('legacy', 'v2'))"),
                    ("revision", "INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)"),
                    ("updated_at", "TEXT"),
                ):
                    if not _column_exists(conn, "milestones", column):
                        conn.execute(f"ALTER TABLE milestones ADD COLUMN {column} {definition}")
                for ddl in _V6_DDL:
                    conn.execute(ddl)
                conn.execute("PRAGMA user_version = 6")
        version = max(current, 6)
    if version < 7:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise SchemaVersionError(f"database schema version {current} is newer than this code")
            if current < 7:
                for ddl in _V7_DDL:
                    conn.execute(ddl)
                conn.execute("PRAGMA user_version = 7")
        version = max(current, 7)
    if version < 8:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise SchemaVersionError(f"database schema version {current} is newer than this code")
            if current < 8:
                for ddl in _V8_DDL:
                    conn.execute(ddl)
                conn.execute("PRAGMA user_version = 8")
        version = max(current, 8)
    if version < 9:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise SchemaVersionError(f"database schema version {current} is newer than this code")
            if current < 9:
                # The columns are additive but SQLite has no ADD COLUMN IF
                # NOT EXISTS, so partial migration replay checks them first.
                for column, definition in (("package_id", "TEXT"), ("package_revision", "INTEGER")):
                    if not _column_exists(conn, "engineering_responsibilities", column):
                        conn.execute(f"ALTER TABLE engineering_responsibilities ADD COLUMN {column} {definition}")
                for ddl in _V9_DDL:
                    if ddl.startswith("ALTER TABLE"):
                        continue
                    conn.execute(ddl)
                conn.execute("PRAGMA user_version = 9")
        version = max(current, 9)
    if version < 10:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise SchemaVersionError(f"database schema version {current} is newer than this code")
            if current < 10:
                if not _column_exists(conn, "deliverable_submissions", "git_base"):
                    conn.execute("ALTER TABLE deliverable_submissions ADD COLUMN git_base TEXT")
                for ddl in _V10_DDL:
                    conn.execute(ddl)
                conn.execute("PRAGMA user_version = 10")
        version = max(current, 10)
    if version < 11:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current < 11:
                # SQLite cannot alter a CHECK constraint. Rebuild only this
                # small coordination table, retaining every historical row.
                conn.execute("ALTER TABLE engineering_responsibilities RENAME TO engineering_responsibilities_old")
                conn.execute("""CREATE TABLE engineering_responsibilities (
                    responsibility_id TEXT PRIMARY KEY NOT NULL, project_id TEXT NOT NULL REFERENCES projects,
                    milestone_id TEXT NOT NULL REFERENCES milestones, task_id TEXT REFERENCES tasks,
                    owner_id TEXT NOT NULL, owner_role TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('planning', 'work', 'review', 'consolidation', 'acceptance')),
                    state TEXT NOT NULL CHECK (state IN ('assigned', 'acknowledged', 'completed', 'cancelled')),
                    revision INTEGER NOT NULL CHECK (revision >= 1), submission_id TEXT REFERENCES deliverable_submissions,
                    package_id TEXT, package_revision INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    CHECK ((task_id IS NOT NULL) = (kind IN ('work', 'review'))),
                    CHECK ((submission_id IS NOT NULL) = (kind = 'review'))
                )""")
                conn.execute("""INSERT INTO engineering_responsibilities
                    SELECT responsibility_id, project_id, milestone_id, task_id, owner_id, owner_role, kind, state,
                           revision, submission_id, package_id, package_revision, created_at, updated_at
                    FROM engineering_responsibilities_old""")
                conn.execute("DROP TABLE engineering_responsibilities_old")
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS v2_open_task_responsibility ON engineering_responsibilities(task_id) WHERE state IN ('assigned', 'acknowledged')")
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS v2_milestone_responsibility ON engineering_responsibilities(milestone_id, kind, owner_role) WHERE task_id IS NULL AND state IN ('assigned', 'acknowledged')")
                conn.execute("CREATE INDEX IF NOT EXISTS v2_responsibility_owner ON engineering_responsibilities(project_id, owner_id, owner_role, responsibility_id)")
                for ddl in _V11_DDL:
                    conn.execute(ddl)
                conn.execute("PRAGMA user_version = 11")
        version = max(current, 11)
    if version < 12:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current < 12:
                for ddl, table, column in (
                    (_V12_DDL[0], "milestone_verification_evidence", "submission_revisions"),
                    (_V12_DDL[1], "engineering_responsibilities", "evidence_id"),
                    (_V12_DDL[2], "engineering_responsibilities", "evidence_revision"),
                ):
                    if not _column_exists(conn, table, column):
                        conn.execute(ddl)
                conn.execute("UPDATE milestone_verification_evidence SET submission_revisions = '{}' "
                             "WHERE submission_revisions = '[]'")
                conn.execute("PRAGMA user_version = 12")
        version = max(current, 12)
    if version < 13:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current < 13:
                for ddl in _V13_DDL:
                    conn.execute(ddl)
                conn.execute("PRAGMA user_version = 13")
        version = max(current, 13)
    if version < 14:
        # Assignment R1: the durable activation ledger. Additive table and
        # indexes only; the DDL is idempotent (IF NOT EXISTS) and the version
        # bump runs in one transaction, so a crash mid-migration re-applies on
        # the next startup and pre-existing rows are never touched.
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise SchemaVersionError(f"database schema version {current} is newer than this code")
            if current < 14:
                for ddl in _V14_DDL:
                    conn.execute(ddl)
                conn.execute("PRAGMA user_version = 14")
        version = max(current, 14)
    if version < 15:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise SchemaVersionError(f"database schema version {current} is newer than this code")
            if current < 15:
                for ddl in _V15_DDL:
                    conn.execute(ddl)
                conn.execute("PRAGMA user_version = 15")
        version = max(current, 15)
    if version < 16:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise SchemaVersionError(f"database schema version {current} is newer than this code")
            if current < 16:
                conn.execute("""CREATE TABLE IF NOT EXISTS v2_secure_execution_policy (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    backend TEXT NOT NULL, quarantine_root TEXT NOT NULL)""")
                conn.execute("PRAGMA user_version = 16")
        version = max(current, 16)
    if version < 17:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise SchemaVersionError(f"database schema version {current} is newer than this code")
            if current < 17:
                for ddl in _V17_DDL:
                    conn.execute(ddl)
                conn.execute("PRAGMA user_version = 17")
        version = max(current, 17)
    return version


class InvalidTransitionError(Exception):
    """Raised when a job state transition is not allowed."""

    def __init__(self, job_id: str, current: JobState, target: JobState) -> None:
        self.job_id = job_id
        self.current = current
        self.target = target
        super().__init__(
            f"invalid state transition for {job_id}: {current.value} -> {target.value}"
        )


class JobStore:
    """Thread-safe SQLite persistence for jobs and job logs."""

    def __init__(self, db_path: str | os.PathLike[str]) -> None:
        self._db_path = str(db_path)
        parent = os.path.dirname(self._db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        # Multiple bridge processes may share one database (e.g. a fresh
        # primary session while an earlier bridge is still alive); WAL alone
        # still fails writers immediately, so wait briefly on lock contention.
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        # Phase 4B: additive, versioned migration (task layer, event log,
        # jobs columns). Rejects databases from newer code explicitly.
        self._schema_version = _migrate(self._conn)

    @property
    def schema_version(self) -> int:
        """The schema version this database is at after initialization."""
        return self._schema_version

    @property
    def db_path(self) -> str:
        return self._db_path

    @property
    def connection(self) -> sqlite3.Connection:
        """The shared SQLite connection.

        Internal to the package: cooperating stores (e.g.
        :class:`~agent_bridge.taskstore.TaskStore`) use it so task-state and
        event writes can share one transaction with job writes. All writes
        must go through it while holding :attr:`lock`.
        """
        return self._conn

    @property
    def lock(self) -> threading.RLock:
        """The store-wide reentrant lock guarding the connection."""
        return self._lock

    # ------------------------------------------------------------------ jobs

    def _require_legacy_job_task(self, task_id):
        if task_id and self._conn.execute(
            "SELECT 1 FROM tasks t JOIN milestones m ON t.milestone_id = m.milestone_id "
            "WHERE t.task_id = ? AND m.lifecycle = 'v2'", (task_id,),
        ).fetchone():
            raise PermissionError("V2 task jobs require an authenticated execution contract")

    def insert_job(self, job: Job) -> None:
        with self._lock:
            self._require_legacy_job_task(job.task_id)
            self._conn.execute(
                """
                INSERT INTO jobs (
                    job_id, state, task, repo_path, worker_id, metadata,
                    created_at, started_at, completed_at, result, error,
                    status_message, error_class, task_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.job_id,
                    job.state.value,
                    job.task,
                    job.repo_path,
                    job.worker_id,
                    json.dumps(job.metadata),
                    job.created_at,
                    job.started_at,
                    job.completed_at,
                    json.dumps(job.result) if job.result is not None else None,
                    job.error,
                    job.status_message,
                    job.error_class,
                    job.task_id,
                ),
            )
            self._conn.commit()

    def get_job(self, job_id: str) -> Optional[Job]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return self._row_to_job(row) if row is not None else None

    def list_jobs(
        self, *, offset: int = 0, limit: int = 100,
        worker_id: Optional[str] = None, state: Optional[JobState] = None,
        task_ids: Optional[set[str]] = None,
    ) -> list[Job]:
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        with self._lock:
            query = "SELECT * FROM jobs"
            params: list[Any] = []
            clauses: list[str] = []
            if worker_id:
                clauses.append("worker_id = ?")
                params.append(worker_id)
            if state:
                clauses.append("state = ?")
                params.append(state.value)
            if task_ids is not None:
                if not task_ids:
                    return []
                clauses.append("task_id IN (" + ",".join("?" for _ in task_ids) + ")")
                params.extend(sorted(task_ids))
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            query += " ORDER BY created_at DESC, job_id DESC LIMIT ? OFFSET ?"
            params.extend((limit, offset))
            rows = self._conn.execute(query, params).fetchall()
        return [self._row_to_job(row) for row in rows]

    def set_state(
        self,
        job_id: str,
        target: JobState,
        *,
        worker_id: Optional[str] = None,
        started_at: Optional[str] = None,
        completed_at: Optional[str] = None,
        error: Optional[str] = None,
        status_message: Optional[str] = None,
        error_class: Optional[str] = None,
        event: Optional[tuple[str, str, dict[str, Any]]] = None,
    ) -> Job:
        """Atomically transition a job to ``target``, validating the edge.

        Raises :class:`InvalidTransitionError` if the edge is illegal and
        ``KeyError`` if the job does not exist.

        When ``event`` is given as ``(kind, entity_id, payload)``, the event
        row is inserted in the *same transaction* as the state change: a
        transition can never succeed without its event being persisted, and
        a rolled-back transition can never leave an event behind (Phase 4A
        §8.2 atomicity requirement).
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown job: {job_id}")
            current = JobState(row["state"])
            if not is_valid_transition(current, target):
                raise InvalidTransitionError(job_id, current, target)

            sets = ["state = ?"]
            params: list[Any] = [target.value]
            if worker_id is not None:
                sets.append("worker_id = ?")
                params.append(worker_id)
            if started_at is not None:
                sets.append("started_at = ?")
                params.append(started_at)
            if completed_at is not None:
                sets.append("completed_at = ?")
                params.append(completed_at)
            if error is not None:
                sets.append("error = ?")
                params.append(error)
            if status_message is not None:
                sets.append("status_message = ?")
                params.append(status_message)
            if error_class is not None:
                sets.append("error_class = ?")
                params.append(error_class)
            params.append(job_id)
            self._conn.execute(
                f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = ?", params
            )
            if event is not None:
                kind, entity_id, payload = event
                self._insert_event(
                    kind=kind,
                    entity_type="job",
                    entity_id=entity_id,
                    payload=payload,
                )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            return self._row_to_job(updated)  # type: ignore[arg-type]

    def set_metadata(self, job_id: str, metadata: dict[str, Any]) -> None:
        """Replace a job's metadata JSON (additive recovery bookkeeping)."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE jobs SET metadata = ? WHERE job_id = ?",
                (json.dumps(metadata), job_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                raise KeyError(f"unknown job: {job_id}")

    def set_task_id(self, job_id: str, task_id: str) -> None:
        """Link a job to its durable engineering task (additive)."""
        with self._lock:
            self._require_legacy_job_task(task_id)
            cur = self._conn.execute(
                "UPDATE jobs SET task_id = ? WHERE job_id = ?",
                (task_id, job_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                raise KeyError(f"unknown job: {job_id}")

    def update_status(self, job_id: str, status_message: str) -> None:
        """Update only the human-readable status message (no state change)."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE jobs SET status_message = ? WHERE job_id = ?",
                (status_message, job_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                raise KeyError(f"unknown job: {job_id}")

    def set_result(self, job_id: str, result: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE jobs SET result = ? WHERE job_id = ?",
                (json.dumps(result), job_id),
            )
            self._conn.commit()

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))
            self._conn.execute("DELETE FROM job_logs WHERE job_id = ?", (job_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------ logs

    def append_log(self, job_id: str, level: str, message: str, ts: Optional[str] = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO job_logs (job_id, ts, level, message) VALUES (?, ?, ?, ?)",
                (job_id, ts or utc_now(), level, message),
            )
            self._conn.commit()
            return int(cur.lastrowid)  # type: ignore[arg-type]

    def get_logs(self, job_id: str, limit: int = 200) -> list[JobLogRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM job_logs WHERE job_id = ? ORDER BY id ASC LIMIT ?",
                (job_id, limit),
            ).fetchall()
        return [
            JobLogRecord(
                id=row["id"],
                job_id=row["job_id"],
                ts=row["ts"],
                level=row["level"],
                message=row["message"],
            )
            for row in rows
        ]

    # ---------------------------------------------------------- event log
    #
    # Append-only (Phase 4A §8.2). ``id`` is the durable cursor. Delivery
    # guarantee is at-least-once: writers emit inside the same transaction
    # as the state change they describe; consumers advance their own cursor
    # and must be idempotent (replay is expected and safe).

    def _insert_event(
        self,
        *,
        kind: str,
        entity_type: str,
        entity_id: str,
        payload: Optional[dict[str, Any]] = None,
        project_id: Optional[str] = None,
        severity: str = "info",
        ts: Optional[str] = None,
    ) -> int:
        """Insert one event row WITHOUT committing (caller owns the
        transaction). Returns the new event id."""
        cur = self._conn.execute(
            """
            INSERT INTO events (ts, kind, entity_type, entity_id, project_id,
                                payload, severity)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts or utc_now(),
                kind,
                entity_type,
                entity_id,
                project_id,
                json.dumps(payload or {}),
                severity,
            ),
        )
        return int(cur.lastrowid)  # type: ignore[arg-type]

    def append_event(
        self,
        *,
        kind: str,
        entity_type: str,
        entity_id: str,
        payload: Optional[dict[str, Any]] = None,
        project_id: Optional[str] = None,
        severity: str = "info",
    ) -> int:
        """Append one standalone event (own transaction)."""
        with self._lock:
            event_id = self._insert_event(
                kind=kind,
                entity_type=entity_type,
                entity_id=entity_id,
                payload=payload,
                project_id=project_id,
                severity=severity,
            )
            self._conn.commit()
            return event_id

    def list_events(
        self,
        since_cursor: int = 0,
        kinds: Optional[list[str]] = None,
        limit: int = 100,
        project_id: Optional[str] = None,
    ) -> list[EventRecord]:
        """Events with ``id > since_cursor`` in durable order, capped."""
        limit = max(1, min(int(limit), 1000))
        with self._lock:
            query = "SELECT * FROM events WHERE id > ?"
            params: list[Any] = [since_cursor]
            if kinds:
                query += f" AND kind IN ({','.join('?' * len(kinds))})"
                params.extend(kinds)
            if project_id:
                query += " AND project_id = ?"
                params.append(project_id)
            query += " ORDER BY id ASC LIMIT ?"
            params.append(limit + 1)  # +1 lets callers detect has_more
            rows = self._conn.execute(query, params).fetchall()
        events = [self._row_to_event(row) for row in rows[:limit]]
        return events

    def has_more_events(
        self,
        since_cursor: int = 0,
        kinds: Optional[list[str]] = None,
        limit: int = 100,
    ) -> bool:
        limit = max(1, min(int(limit), 1000))
        with self._lock:
            query = "SELECT COUNT(*) FROM events WHERE id > ?"
            params: list[Any] = [since_cursor]
            if kinds:
                query += f" AND kind IN ({','.join('?' * len(kinds))})"
                params.extend(kinds)
            row = self._conn.execute(query, params).fetchone()
        return int(row[0]) > limit

    def last_event_id(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT MAX(id) FROM events").fetchone()
        return int(row[0] or 0)

    def latest_event(self, *, entity_type: str, entity_id: str, kind: Optional[str] = None) -> Optional[EventRecord]:
        """Return one compact latest event for correlation reads."""
        with self._lock:
            query = "SELECT * FROM events WHERE entity_type = ? AND entity_id = ?"
            params: list[Any] = [entity_type, entity_id]
            if kind:
                query += " AND kind = ?"
                params.append(kind)
            query += " ORDER BY id DESC LIMIT 1"
            row = self._conn.execute(query, params).fetchone()
        return self._row_to_event(row) if row is not None else None

    def get_consumer_cursor(self, consumer: str) -> int:
        """Last acknowledged event id for ``consumer`` (0 if unseen)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT cursor FROM manager_state WHERE consumer = ?",
                (consumer,),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def set_consumer_cursor(self, consumer: str, cursor: int) -> None:
        """Record ``consumer``'s processed-through event id (monotonic:
        a stale ack can never move a cursor backwards)."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO manager_state (consumer, cursor, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(consumer) DO UPDATE SET
                    cursor = excluded.cursor,
                    updated_at = excluded.updated_at
                WHERE manager_state.cursor <= excluded.cursor
                """,
                (consumer, int(cursor), utc_now()),
            )
            self._conn.commit()

    # ---------------------------------------------------------- worktrees

    def insert_worktree(self, info: WorktreeInfo) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO worktrees (
                    job_id, repo_path, branch, path, base, created_at, removed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    info.job_id,
                    info.repo_path,
                    info.branch,
                    info.path,
                    info.base,
                    info.created_at,
                    info.removed_at,
                ),
            )
            self._conn.commit()

    def get_worktree(self, job_id: str) -> Optional[WorktreeInfo]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM worktrees WHERE job_id = ?", (job_id,)
            ).fetchone()
        return self._row_to_worktree(row) if row is not None else None

    def list_worktrees(self, include_removed: bool = False) -> list[WorktreeInfo]:
        query = "SELECT * FROM worktrees"
        if not include_removed:
            query += " WHERE removed_at IS NULL"
        query += " ORDER BY created_at DESC"
        with self._lock:
            rows = self._conn.execute(query).fetchall()
        return [self._row_to_worktree(row) for row in rows]

    def mark_worktree_removed(self, job_id: str) -> None:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE worktrees SET removed_at = ? WHERE job_id = ?",
                (utc_now(), job_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                raise KeyError(f"unknown worktree: {job_id}")

    # ------------------------------------------------------------- internals

    @staticmethod
    def _row_to_worktree(row: sqlite3.Row) -> WorktreeInfo:
        return WorktreeInfo(
            job_id=row["job_id"],
            repo_path=row["repo_path"],
            branch=row["branch"],
            path=row["path"],
            base=row["base"],
            created_at=row["created_at"],
            removed_at=row["removed_at"],
        )

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> Job:
        keys = row.keys()
        return Job(
            job_id=row["job_id"],
            state=JobState(row["state"]),
            task=row["task"],
            repo_path=row["repo_path"],
            worker_id=row["worker_id"],
            metadata=json.loads(row["metadata"] or "{}"),
            created_at=row["created_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            result=json.loads(row["result"]) if row["result"] else None,
            error=row["error"],
            status_message=row["status_message"],
            error_class=row["error_class"] if "error_class" in keys else None,
            task_id=row["task_id"] if "task_id" in keys else None,
        )

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> EventRecord:
        return EventRecord(
            id=row["id"],
            ts=row["ts"],
            kind=row["kind"],
            entity_type=row["entity_type"],
            entity_id=row["entity_id"],
            project_id=row["project_id"],
            payload=json.loads(row["payload"] or "{}"),
            severity=row["severity"],
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
