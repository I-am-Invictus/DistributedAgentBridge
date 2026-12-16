"""Phase 4B/4D/4E/A: versioned SQLite migration tests.

Covers the v0 -> v1 migration (table creation, additive ``jobs`` columns,
replay safety, the forward-only guard against newer schemas, and migration of
a pre-existing v0 database with live rows), the Phase 4D v1 -> v2 migration
(the engineering-manager layer: ``escalations``, ``manager_batches``,
``manager_decisions``, ``metrics_counters``), the Phase 4E v2 -> v3
migration (the principal-engineer interface and cost-first controls:
``principal_packets``, ``principal_responses``, ``cost_policy``,
``cost_usage``), and the Phase A v4 -> v5 migration (the additive
    milestone-domain columns: ``objective``, ``scope``, ``exclusions``, ``owner``,
``acceptance_policy``, ``priority``, ``required_deliverables``,
``verification_requirements``), including migration of pre-existing databases
with live rows, plus Assignment A/B package and review evidence migration, and
the Assignment R1 v13 -> v14 migration that adds the durable activation ledger
(``v2_activations``) with its atomic duplicate-claim index.
"""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_bridge import storage
from agent_bridge.storage import (
    SCHEMA_VERSION,
    JobStore,
    SchemaVersionError,
    _column_exists,
    _migrate,
)


def test_fresh_database_is_at_schema_version(tmp_path):
    store = JobStore(tmp_path / "jobs.db")
    try:
        assert store.schema_version == SCHEMA_VERSION
        assert _column_exists(store.connection, "jobs", "error_class")
        assert _column_exists(store.connection, "jobs", "task_id")
        # v1 tables exist.
        tables = {
            row[0]
            for row in store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        for name in (
            "projects",
            "milestones",
            "tasks",
            "task_deps",
            "task_attempts",
            "reviews",
            "integrations",
            "events",
            "manager_state",
            "engineering_responsibilities",
            "deliverable_submissions",
            "deliverable_decisions",
            "consolidated_packages",
            "package_review_decisions",
            "communications",
            "communication_receipts",
            "v2_activations",
        ):
            assert name in tables
        assert _column_exists(store.connection, "engineering_responsibilities", "package_id")
        assert _column_exists(store.connection, "engineering_responsibilities", "package_revision")
    finally:
        store.close()


def test_migration_is_replay_safe(tmp_path):
    """Re-applying the migration to an already-migrated database changes
    nothing and raises nothing."""
    db_path = tmp_path / "jobs.db"
    store = JobStore(db_path)
    store.close()

    conn = sqlite3.connect(db_path)
    try:
        before = int(conn.execute("PRAGMA user_version").fetchone()[0])
        version = _migrate(conn)
        assert version == before == SCHEMA_VERSION
        # Columns are not duplicated (still exactly one of each).
        cols = [
            row[1]
            for row in conn.execute("PRAGMA table_info(jobs)")
        ]
        assert cols.count("error_class") == 1
        assert cols.count("task_id") == 1
    finally:
        conn.close()


def test_newer_schema_version_is_rejected(tmp_path):
    db_path = tmp_path / "jobs.db"
    store = JobStore(db_path)
    store.close()

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        conn.commit()
        with pytest.raises(SchemaVersionError):
            _migrate(conn)
        with pytest.raises(SchemaVersionError):
            JobStore(db_path)
    finally:
        conn.close()


def test_v0_database_migrates_with_live_rows(tmp_path):
    """A database written by pre-4B code (no v1 tables, no new job columns)
    migrates in place; existing rows survive and gain NULL new columns."""
    db_path = tmp_path / "jobs.db"
    # Build a minimal v0-shaped database: jobs + job_logs only.
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE jobs (
            job_id TEXT PRIMARY KEY,
            state TEXT NOT NULL,
            task TEXT NOT NULL,
            repo_path TEXT NOT NULL,
            worker_id TEXT,
            result TEXT,
            error TEXT,
            status_message TEXT,
            created_at TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT,
            metadata TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE job_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            ts TEXT NOT NULL,
            level TEXT NOT NULL,
            message TEXT NOT NULL
        );
        PRAGMA user_version = 0;
        """
    )
    conn.execute(
        "INSERT INTO jobs (job_id, state, task, repo_path, created_at) "
        "VALUES ('job-old', 'COMPLETED', 'legacy', '/repo/x', '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    store = JobStore(db_path)
    try:
        assert store.schema_version == SCHEMA_VERSION
        job = store.get_job("job-old")
        assert job is not None
        assert job.error_class is None
        assert job.task_id is None
        # The new event log works on the migrated database.
        event_id = store.append_event(
            kind="job.created", entity_type="job", entity_id="job-old"
        )
        assert event_id >= 1
    finally:
        store.close()


def test_schema_version_property_and_accessors(tmp_path):
    store = JobStore(tmp_path / "jobs.db")
    try:
        assert store.schema_version == SCHEMA_VERSION
        assert store.connection is not None
        assert store.lock is not None
    finally:
        store.close()


# ------------------------------------------------------- Phase 4D: v1 -> v2


def _v2_tables():
    return {"escalations", "manager_batches", "manager_decisions", "metrics_counters"}


def test_fresh_database_has_v2_tables(tmp_path):
    """A database created by current code is at the current schema version
    and carries the engineering-manager tables."""
    store = JobStore(tmp_path / "jobs.db")
    try:
        assert store.schema_version == SCHEMA_VERSION
        tables = {
            row[0]
            for row in store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert _v2_tables() <= tables
    finally:
        store.close()


def test_v1_database_migrates_to_current_with_live_rows(tmp_path):
    """A database written by pre-4D code (v1: no manager tables) migrates in
    place all the way to the current version; existing rows survive and the
    v2/v3 tables are added and usable."""
    db_path = tmp_path / "jobs.db"
    conn = sqlite3.connect(db_path)
    try:
        # Build a v1-shaped database: base schema + v1 tables + additive job
        # columns, pinned at user_version = 1.
        conn.executescript(storage._SCHEMA)
        conn.executescript(storage._SCHEMA_V1_TABLES)
        with conn:
            for column, coltype in storage._V1_JOB_COLUMNS:
                if not _column_exists(conn, "jobs", column):
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} {coltype}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_task_id ON jobs (task_id)"
            )
            conn.execute("PRAGMA user_version = 1")
        # A live v1 row (the event log exists in both versions).
        conn.execute(
            "INSERT INTO events (ts, kind, entity_type, entity_id, payload) "
            "VALUES ('2026-01-01T00:00:00+00:00', 'job.created', 'job', 'j1', '{}')"
        )
        conn.commit()
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 1
    finally:
        conn.close()

    store = JobStore(db_path)
    try:
        assert store.schema_version == SCHEMA_VERSION
        tables = {
            row[0]
            for row in store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert _v2_tables() <= tables
        assert _v3_tables() <= tables
        # The pre-existing v1 event row survived the migration.
        row = store.connection.execute(
            "SELECT kind FROM events WHERE entity_id = 'j1'"
        ).fetchone()
        assert row is not None and row[0] == "job.created"
        # The new v2 tables are writable.
        store.connection.execute(
            "INSERT INTO metrics_counters (name, value, updated_at) "
            "VALUES ('manager.invocations', 1, '2026-01-01T00:00:00+00:00')"
        )
        store.connection.commit()
        # The new v3 tables are writable.
        store.connection.execute(
            "INSERT INTO cost_policy (key, value, updated_at) "
            "VALUES ('profile', 'economy_hybrid', '2026-01-01T00:00:00+00:00')"
        )
        store.connection.commit()
    finally:
        store.close()


def test_v2_migration_is_replay_safe(tmp_path):
    """Re-applying the migration to an already-current database is a no-op:
    the version is unchanged and no v2/v3 table is duplicated."""
    db_path = tmp_path / "jobs.db"
    store = JobStore(db_path)
    store.close()

    conn = sqlite3.connect(db_path)
    try:
        before = int(conn.execute("PRAGMA user_version").fetchone()[0])
        version = _migrate(conn)
        assert version == before == SCHEMA_VERSION
        for name in _v2_tables() | _v3_tables():
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name = ?",
                (name,),
            ).fetchall()
            assert len(rows) == 1
    finally:
        conn.close()


# ------------------------------------------------------- Phase 4E: v2 -> v3


def _v3_tables():
    return {
        "principal_packets",
        "principal_responses",
        "cost_policy",
        "cost_usage",
    }


def test_fresh_database_has_v3_tables(tmp_path):
    """A database created by current code carries the principal-engineer and
    cost-control tables alongside the v2 manager tables."""
    store = JobStore(tmp_path / "jobs.db")
    try:
        assert store.schema_version == SCHEMA_VERSION
        tables = {
            row[0]
            for row in store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert _v3_tables() <= tables
    finally:
        store.close()


def test_v2_database_migrates_to_v3_with_live_rows(tmp_path):
    """A database written by pre-4E code (v2: no principal/cost tables)
    migrates in place; existing rows survive and the v3 tables are added and
    usable."""
    db_path = tmp_path / "jobs.db"
    conn = sqlite3.connect(db_path)
    try:
        # Build a v2-shaped database: base schema + v1 + v2 tables, pinned at
        # user_version = 2.
        conn.executescript(storage._SCHEMA)
        conn.executescript(storage._SCHEMA_V1_TABLES)
        conn.executescript(storage._SCHEMA_V2_TABLES)
        with conn:
            conn.execute("PRAGMA user_version = 2")
        # Live v2 rows in both a base and a v2 table.
        conn.execute(
            "INSERT INTO events (ts, kind, entity_type, entity_id, payload) "
            "VALUES ('2026-01-01T00:00:00+00:00', 'job.created', 'job', 'j2', '{}')"
        )
        conn.execute(
            "INSERT INTO metrics_counters (name, value, updated_at) "
            "VALUES ('manager.invocations', 7, '2026-01-01T00:00:00+00:00')"
        )
        conn.commit()
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 2
    finally:
        conn.close()

    store = JobStore(db_path)
    try:
        assert store.schema_version == SCHEMA_VERSION
        tables = {
            row[0]
            for row in store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert _v2_tables() <= tables
        assert _v3_tables() <= tables
        # Pre-existing v2 rows survived the migration.
        row = store.connection.execute(
            "SELECT value FROM metrics_counters WHERE name = 'manager.invocations'"
        ).fetchone()
        assert row is not None and row[0] == 7
        # The new v3 tables are writable.
        store.connection.execute(
            "INSERT INTO cost_usage (period_key, counter, source, amount, recorded_at) "
            "VALUES ('2026-01-01', 'external.invocations', 'measured', 1, "
            "'2026-01-01T00:00:00+00:00')"
        )
        store.connection.commit()
    finally:
        store.close()


# ------------------------------------------------------- Phase A: v4 -> v5


def _v5_milestone_columns():
    return {column for column, _ in storage._V5_MILESTONE_COLUMNS}


def _build_v4_database(db_path):
    """Create a database shaped exactly like pre-Phase-A (v4): base schema +
    v1/v2/v3 tables + v4 integration columns, pinned at ``user_version = 4``,
    with one live legacy-shaped ``milestones`` row (original columns only)."""
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(storage._SCHEMA)
        conn.executescript(storage._SCHEMA_V1_TABLES)
        conn.executescript(storage._SCHEMA_V2_TABLES)
        conn.executescript(storage._SCHEMA_V3_TABLES)
        with conn:
            for column, coltype in storage._V4_INTEGRATION_COLUMNS:
                if not _column_exists(conn, "integrations", column):
                    conn.execute(
                        f"ALTER TABLE integrations ADD COLUMN {column} {coltype}"
                    )
            conn.execute("PRAGMA user_version = 4")
        # A live project + legacy milestone row (pre-migration column set).
        conn.execute(
            "INSERT INTO projects (project_id, name, repo_path, metadata, created_at) "
            "VALUES ('proj-legacy', 'Legacy', '/repo/legacy', '{}', "
            "'2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO milestones (milestone_id, project_id, title, plan_ref, "
            "status, created_at) VALUES ('ms-legacy', 'proj-legacy', "
            "'Legacy milestone', NULL, 'approved', '2026-01-01T00:00:00+00:00')"
        )
        conn.commit()
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 4
    finally:
        conn.close()


def test_fresh_database_has_v5_milestone_columns(tmp_path):
    """A database created by current code is at the current schema version and
    carries every additive Phase A milestone column."""
    store = JobStore(tmp_path / "jobs.db")
    try:
        assert store.schema_version == SCHEMA_VERSION
        cols = {
            row[1]
            for row in store.connection.execute("PRAGMA table_info(milestones)")
        }
        assert _v5_milestone_columns() <= cols
        # Existing milestone columns are unchanged.
        for name in ("milestone_id", "project_id", "title", "plan_ref",
                     "status", "created_at"):
            assert name in cols
    finally:
        store.close()


def test_v4_database_migrates_to_v5_with_live_rows(tmp_path):
    """A database written by pre-Phase-A code (v4: no milestone-domain columns)
    migrates in place; the existing milestone row survives untouched and gains
    NULL new columns (safe defaults are applied at the model layer, not
    fabricated into stored data)."""
    db_path = tmp_path / "jobs.db"
    _build_v4_database(db_path)

    store = JobStore(db_path)
    try:
        assert store.schema_version == SCHEMA_VERSION
        cols = {
            row[1]
            for row in store.connection.execute("PRAGMA table_info(milestones)")
        }
        assert _v5_milestone_columns() <= cols
        # The pre-existing v4 milestone row survived the migration.
        row = store.connection.execute(
            "SELECT title, status FROM milestones WHERE milestone_id = 'ms-legacy'"
        ).fetchone()
        assert row is not None
        assert row[0] == "Legacy milestone" and row[1] == "approved"
        # New columns are NULL for the legacy row (not fabricated).
        legacy = store.connection.execute(
            "SELECT objective, scope, exclusions, owner, acceptance_policy, "
            "priority, required_deliverables, verification_requirements "
            "FROM milestones WHERE milestone_id = 'ms-legacy'"
        ).fetchone()
        assert all(value is None for value in legacy)
        # Reading it through the store yields the safe legacy defaults.
        from agent_bridge.taskstore import TaskStore

        milestone = TaskStore(store).get_milestone("ms-legacy")
        assert milestone is not None
        assert milestone.objective is None
        assert (milestone.lifecycle, milestone.status, milestone.revision, milestone.updated_at) == (
            "legacy", "approved", 0, None,
        )
        assert milestone.scope == []
        assert milestone.exclusions == []
        assert milestone.owner is None
        assert milestone.acceptance_policy == "manual"
        assert milestone.priority is None
        assert milestone.required_deliverables == []
        assert milestone.verification_requirements == []
    finally:
        store.close()


def test_v5_migration_is_replay_safe(tmp_path):
    """Re-applying the migration to an already-current database is a no-op:
    the version is unchanged and no milestone column is duplicated."""
    db_path = tmp_path / "jobs.db"
    store = JobStore(db_path)
    store.close()

    conn = sqlite3.connect(db_path)
    try:
        before = int(conn.execute("PRAGMA user_version").fetchone()[0])
        version = _migrate(conn)
        assert version == before == SCHEMA_VERSION
        cols = [row[1] for row in conn.execute("PRAGMA table_info(milestones)")]
        for column in _v5_milestone_columns():
            assert cols.count(column) == 1
    finally:
        conn.close()


def test_v5_migration_recovers_partially_added_columns(tmp_path):
    db_path = tmp_path / "jobs.db"
    _build_v4_database(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("ALTER TABLE milestones ADD COLUMN objective TEXT")
    conn.commit()
    conn.close()
    store = JobStore(db_path)
    try:
        assert store.schema_version == SCHEMA_VERSION
        assert _v5_milestone_columns() <= {
            row[1] for row in store.connection.execute("PRAGMA table_info(milestones)")
        }
    finally:
        store.close()


def test_concurrent_v5_migration_from_v4(tmp_path):
    db_path = tmp_path / "jobs.db"
    _build_v4_database(db_path)
    barrier = threading.Barrier(2)

    def migrate():
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            barrier.wait(timeout=10)
            return _migrate(conn)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: migrate(), range(2)))
    assert results == [SCHEMA_VERSION, SCHEMA_VERSION]


# ------------------------------------------- Assignment R1: v13 -> v14 activation ledger


_V14_ACTIVATION_COLUMNS = {
    "activation_id",
    "project_id",
    "slot_kind",
    "origin_id",
    "origin_revision",
    "principal_id",
    "role",
    "context_digest",
    "lease_generation",
    "endpoint_key",
    "model",
    "session_id",
    "status",
    "outcome",
    "responsibility_id",
    "expected_responsibility_revision",
    "created_at",
    "updated_at",
    "sent_at",
    "completed_at",
}

_V14_ACTIVATION_INDEXES = {
    "v2_activation_origin",
    "v2_activation_project",
    "v2_activation_principal",
    "v2_activation_lease",
    "v2_activation_responsibility",
    "v2_activation_active_responsibility",
}


def _build_v13_database(db_path):
    """Create a database shaped exactly like pre-R1 (schema 13).

    Schema 14 is purely additive — one ``v2_activations`` table plus its
    indexes — so a genuine schema-13 database is reproduced by migrating
    fresh to the current schema, dropping the activation table (which also
    drops its indexes), and pinning ``user_version`` back to 13. One live
    pre-R1 project row is inserted and must survive the upgrade.
    """
    store = JobStore(db_path)
    try:
        store.connection.execute("DROP TABLE IF EXISTS v2_activations")
        store.connection.execute("PRAGMA user_version = 13")
        store.connection.execute(
            "INSERT INTO projects (project_id, name, repo_path, metadata, created_at) "
            "VALUES ('proj-v13', 'V13', '/repo/v13', '{}', '2026-01-01T00:00:00+00:00')"
        )
        store.connection.commit()
    finally:
        store.close()
    conn = sqlite3.connect(db_path)
    try:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 13
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "v2_activations" not in tables
    finally:
        conn.close()


def test_fresh_database_has_v15_action_receipt_table(tmp_path):
    """A database created by current code carries the R1 activation ledger
    with the full column set and the atomic duplicate-claim index."""
    store = JobStore(tmp_path / "jobs.db")
    try:
        assert store.schema_version == SCHEMA_VERSION == 15
        cols = {row[1] for row in store.connection.execute("PRAGMA table_info(v2_activations)")}
        assert _V14_ACTIVATION_COLUMNS <= cols
        indexes = {
            row[0]
            for row in store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='v2_activations'"
            )
        }
        assert _V14_ACTIVATION_INDEXES <= indexes
        # The duplicate-claim guard is a genuine UNIQUE index (PRAGMA
        # index_list reports the unique flag; the old pragma_index_info
        # probe resolved "unique" as a string literal and was vacuous).
        index_list = {
            row["name"]: row
            for row in store.connection.execute("PRAGMA index_list('v2_activations')")
        }
        assert index_list["v2_activation_origin"]["unique"] == 1
    finally:
        store.close()


def test_v14_active_responsibility_index_is_unique_and_partial(tmp_path):
    """The responsibility-slot guard is a UNIQUE *partial* index restricted to
    bound rows in active statuses: terminal rows release the slot and unbound
    (Chief-prompt) rows are never indexed."""
    store = JobStore(tmp_path / "jobs.db")
    try:
        row = store.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' "
            "AND name='v2_activation_active_responsibility'"
        ).fetchone()
        assert row is not None
        sql = row[0]
        assert "UNIQUE" in sql.upper()
        assert "responsibility_id IS NOT NULL" in sql
        index_list = {
            r["name"]: r
            for r in store.connection.execute("PRAGMA index_list('v2_activations')")
        }
        assert index_list["v2_activation_active_responsibility"]["unique"] == 1
        assert index_list["v2_activation_active_responsibility"]["partial"] == 1
    finally:
        store.close()


def test_v13_database_migrates_to_v15_with_live_rows(tmp_path):
    """A database written by pre-R1 code (v13: no activation ledger) migrates
    in place; the existing project row survives and the activation table is
    added and usable."""
    db_path = tmp_path / "jobs.db"
    _build_v13_database(db_path)

    store = JobStore(db_path)
    try:
        assert store.schema_version == SCHEMA_VERSION == 15
        tables = {row[0] for row in store.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "v2_activations" in tables
        # The pre-existing v13 row survived.
        row = store.connection.execute(
            "SELECT name FROM projects WHERE project_id = 'proj-v13'"
        ).fetchone()
        assert row is not None and row[0] == "V13"
        # The new activation table is writable.
        now = "2026-01-01T00:00:00+00:00"
        store.connection.execute(
            """INSERT INTO v2_activations (
                activation_id, project_id, slot_kind, origin_id, origin_revision,
                principal_id, role, context_digest, lease_generation, endpoint_key,
                model, status, created_at, updated_at)
               VALUES ('act-1', 'proj-v13', 'chief_turn', 'req-1', 0,
                'chief-1', 'chief_engineer', 'digest', 'gen-1', 'chief',
                'thor2/qwen4-35b-a3b', 'claimed', ?, ?)""",
            (now, now),
        )
        store.connection.commit()
        count = store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0]
        assert count == 1
    finally:
        store.close()


def test_v14_migration_is_replay_safe(tmp_path):
    """Re-applying the migration to an already-current database is a no-op:
    the version is unchanged and the activation table is not duplicated."""
    db_path = tmp_path / "jobs.db"
    store = JobStore(db_path)
    store.close()

    conn = sqlite3.connect(db_path)
    try:
        before = int(conn.execute("PRAGMA user_version").fetchone()[0])
        version = _migrate(conn)
        assert version == before == SCHEMA_VERSION
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='v2_activations'"
        ).fetchall()
        assert len(rows) == 1
    finally:
        conn.close()


def test_concurrent_v14_migration_from_v13(tmp_path):
    db_path = tmp_path / "jobs.db"
    _build_v13_database(db_path)
    barrier = threading.Barrier(2)

    def migrate():
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            barrier.wait(timeout=10)
            return _migrate(conn)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: migrate(), range(2)))
    assert results == [SCHEMA_VERSION, SCHEMA_VERSION]
