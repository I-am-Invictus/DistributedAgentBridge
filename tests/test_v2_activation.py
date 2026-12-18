"""Assignment R1: durable activation ledger and schema-14 claim tests.

Covers the atomic claim gates (project opt-in, suspension, responsibility
ownership/revision, finite per-project and per-principal capacity, runtime
lease), atomic duplicate prevention (two-connection races, idempotent replay,
changed-digest conflict), the delivery/restart contract (session identity and
outcomes survive restart; an ambiguous or stale-lease send is never
auto-retried), and the R0 cold-load contract (no time-based failure).

The ledger is exercised directly against isolated SQLite databases; no model,
adapter, Git, or network is involved.
"""

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_bridge.organization_activation import (
    ACTIVATION_OPT_IN_KEY,
    ACTIVE_STATUSES,
    COLD_MODEL_LOAD_OBSERVED_SECONDS,
    SLOT_KIND_CHIEF_TURN,
    SLOT_KIND_WORKER_TURN,
    STATUS_AMBIGUOUS,
    STATUS_CLAIMED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_SENDING,
    STATUS_STOPPED,
    STATUS_SUPERSEDED,
    TERMINAL_STATUSES,
    Activation,
    ActivationConflict,
    ActivationLedger,
    canonical_digest,
)
from agent_bridge.storage import JobStore


class FakeLease:
    """Stand-in for the runtime lease guard; R3 adapts the BridgeService lease."""

    def __init__(self, generation="gen-1", owns=True):
        self._generation = generation
        self._owns = owns

    @property
    def generation(self):
        return self._generation

    def owns(self):
        return self._owns

    def fence(self):
        self._owns = False

    def reassign(self, generation):
        self._generation = generation


def _now():
    return "2026-01-01T00:00:00+00:00"


def _seed(
    store,
    *,
    project_id="p",
    opt_in=True,
    suspended=False,
    responsibility_owner="chief-1",
    responsibility_role="chief_engineer",
    responsibility_state="acknowledged",
    responsibility_revision=1,
    responsibility_id="resp-1",
    with_responsibility=True,
):
    conn = store.connection
    metadata = {}
    if opt_in:
        metadata[ACTIVATION_OPT_IN_KEY] = True
    if suspended:
        metadata["execution_suspended"] = True
        metadata["execution_revision"] = 1
    conn.execute(
        "INSERT INTO projects (project_id, name, repo_path, metadata, created_at) "
        "VALUES (?, 'P', '/repo', ?, ?)",
        (project_id, json.dumps(metadata), _now()),
    )
    conn.execute(
        "INSERT INTO milestones (milestone_id, project_id, title, status, lifecycle, revision, created_at) "
        "VALUES ('ms-1', ?, 'M', 'executing', 'v2', 1, ?)",
        (project_id, _now()),
    )
    if with_responsibility:
        conn.execute(
            "INSERT INTO engineering_responsibilities (responsibility_id, project_id, milestone_id, "
            "owner_id, owner_role, kind, state, revision, created_at, updated_at) "
            "VALUES (?, ?, 'ms-1', ?, ?, 'planning', ?, ?, ?, ?)",
            (
                responsibility_id, project_id, responsibility_owner, responsibility_role,
                responsibility_state, responsibility_revision, _now(), _now(),
            ),
        )
    conn.commit()


def _seeded_store(db_path, **kwargs):
    store = JobStore(db_path)
    _seed(store, **kwargs)
    return store


def _ledger(store, lease=None, **kwargs):
    return ActivationLedger(store, lease=lease or FakeLease(), **kwargs)


def _claim(ledger, *, origin_id="req-1", origin_revision=0, principal_id="chief-1",
           role="chief_engineer", digest=None, slot_kind=SLOT_KIND_CHIEF_TURN,
           responsibility_id="resp-1", expected_responsibility_revision=1,
           model="thor2/qwen4-35b-a3b", **kwargs):
    return ledger.claim(
        project_id="p",
        slot_kind=slot_kind,
        origin_id=origin_id,
        origin_revision=origin_revision,
        principal_id=principal_id,
        role=role,
        context_digest=digest if digest is not None else canonical_digest({"prompt": "hello"}),
        endpoint_key="chief",
        model=model,
        responsibility_id=responsibility_id,
        expected_responsibility_revision=expected_responsibility_revision,
        **kwargs,
    )


# ------------------------------------------------------------- basic claim


def test_claim_creates_claimed_activation(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = _claim(ledger)
        assert activation.status == STATUS_CLAIMED
        assert activation.project_id == "p"
        assert activation.slot_kind == SLOT_KIND_CHIEF_TURN
        assert activation.origin_id == "req-1"
        assert activation.origin_revision == 0
        assert activation.principal_id == "chief-1"
        assert activation.role == "chief_engineer"
        assert activation.lease_generation == "gen-1"
        assert activation.endpoint_key == "chief"
        assert activation.model == "thor2/qwen4-35b-a3b"
        assert activation.session_id is None
        assert activation.responsibility_id == "resp-1"
        assert activation.expected_responsibility_revision == 1
        assert activation.created_at and activation.updated_at
        assert activation.sent_at is None and activation.completed_at is None
        # Persisted exactly once.
        count = store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0]
        assert count == 1
    finally:
        store.close()


def test_claim_does_not_mutate_responsibility_or_create_lifecycle(tmp_path):
    """The ledger records execution only; durable responsibilities remain the
    ownership authority and no task lifecycle is advanced by a claim."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        before = store.connection.execute(
            "SELECT owner_id, owner_role, state, revision FROM engineering_responsibilities "
            "WHERE responsibility_id = 'resp-1'"
        ).fetchone()
        _claim(_ledger(store))
        after = store.connection.execute(
            "SELECT owner_id, owner_role, state, revision FROM engineering_responsibilities "
            "WHERE responsibility_id = 'resp-1'"
        ).fetchone()
        assert tuple(before) == tuple(after)
        # No task was created and no job row exists.
        assert store.connection.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
        assert store.connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    finally:
        store.close()


def test_claim_emits_durable_audit_event(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        _claim(_ledger(store))
        events = store.list_events(kinds=["v2.activation.claimed"])
        assert len(events) == 1
        assert events[0].entity_type == "activation"
        assert events[0].payload["origin_id"] == "req-1"
    finally:
        store.close()


# --------------------------------------------------- duplicate / idempotency


def test_duplicate_claim_same_digest_is_idempotent_replay(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        first = _claim(ledger)
        second = _claim(ledger)
        assert second.activation_id == first.activation_id
        assert store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 1
    finally:
        store.close()


def test_duplicate_claim_changed_digest_conflicts(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        _claim(ledger, digest=canonical_digest({"prompt": "v1"}))
        with pytest.raises(ActivationConflict, match="different context digest"):
            _claim(ledger, digest=canonical_digest({"prompt": "v2"}))
        assert store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 1
    finally:
        store.close()


def test_chief_prompt_origin_is_request_key(tmp_path):
    """A Chief prompt uses its request key as origin_id; two distinct request
    keys are distinct activations, the same request key is one activation.
    Chief-prompt activations carry no responsibility binding."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        unbound = dict(responsibility_id=None, expected_responsibility_revision=None)
        a = _claim(ledger, origin_id="request-alpha", **unbound)
        b = _claim(ledger, origin_id="request-beta", **unbound)
        assert a.activation_id != b.activation_id
        again = _claim(ledger, origin_id="request-alpha", **unbound)
        assert again.activation_id == a.activation_id
        assert store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 2
    finally:
        store.close()


def test_claim_without_responsibility_skips_ownership_recheck(tmp_path):
    """A Chief-prompt activation keyed by its request key carries no
    responsibility binding; the ownership/revision gate is not applicable."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = ledger.claim(
            project_id="p", slot_kind=SLOT_KIND_CHIEF_TURN, origin_id="request-key-1",
            origin_revision=0, principal_id="chief-1", role="chief_engineer",
            context_digest=canonical_digest({"prompt": "turn"}), endpoint_key="chief",
            model="thor2/qwen4-35b-a3b", responsibility_id=None,
            expected_responsibility_revision=None,
        )
        assert activation.status == STATUS_CLAIMED
        assert activation.responsibility_id is None
        assert activation.expected_responsibility_revision is None
    finally:
        store.close()


def test_origin_revision_part_of_unique_key(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        unbound = dict(responsibility_id=None, expected_responsibility_revision=None)
        a = _claim(ledger, origin_id="resp-1", origin_revision=1, **unbound)
        b = _claim(ledger, origin_id="resp-1", origin_revision=2, **unbound)
        assert a.activation_id != b.activation_id
        assert store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 2
    finally:
        store.close()


def test_unique_origin_index_enforced_at_database_level(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    store = _seeded_store(db_path)
    try:
        row = (
            "act-x", "p", SLOT_KIND_CHIEF_TURN, "req-1", 0, "chief-1", "chief_engineer",
            "digest-a", "gen-1", "chief", "thor2/qwen4-35b-a3b", STATUS_CLAIMED, _now(), _now(),
        )
        insert = (
            "INSERT INTO v2_activations (activation_id, project_id, slot_kind, origin_id, "
            "origin_revision, principal_id, role, context_digest, lease_generation, endpoint_key, "
            "model, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        store.connection.execute(insert, row)
        store.connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            store.connection.execute(insert, ("act-y",) + row[1:])
            store.connection.commit()
    finally:
        store.close()


# ------------------------------------------------------- two-connection races


def test_concurrent_claims_same_origin_produce_one_activation(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    seeding = _seeded_store(db_path)
    seeding.close()
    digest = canonical_digest({"prompt": "race"})
    barrier = threading.Barrier(2)

    def race(_):
        store = JobStore(db_path)
        try:
            barrier.wait(timeout=5)
            return _claim(_ledger(store), digest=digest)
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(race, range(2)))

    assert all(isinstance(result, Activation) for result in results)
    assert len({result.activation_id for result in results}) == 1
    check = JobStore(db_path)
    try:
        assert check.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 1
    finally:
        check.close()


def test_concurrent_claims_different_digest_exactly_one_wins(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    seeding = _seeded_store(db_path)
    seeding.close()
    barrier = threading.Barrier(2)

    def race(index):
        store = JobStore(db_path)
        try:
            barrier.wait(timeout=5)
            return _claim(_ledger(store), digest=canonical_digest({"prompt": f"v{index}"}))
        except ActivationConflict as exc:
            return exc
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(race, range(2)))

    successes = [result for result in results if isinstance(result, Activation)]
    conflicts = [result for result in results if isinstance(result, ActivationConflict)]
    assert len(successes) == 1
    assert len(conflicts) == 1
    check = JobStore(db_path)
    try:
        assert check.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 1
    finally:
        check.close()


# ------------------------------------------------------ claim gate: opt-in


def test_claim_requires_project_opt_in(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"), opt_in=False)
    try:
        with pytest.raises(ActivationConflict, match="opted into activation"):
            _claim(_ledger(store))
        assert store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 0
    finally:
        store.close()


def test_claim_fails_closed_for_unknown_project(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        with pytest.raises(KeyError):
            ledger.claim(
                project_id="missing", slot_kind=SLOT_KIND_CHIEF_TURN, origin_id="req-1",
                origin_revision=0, principal_id="chief-1", role="chief_engineer",
                context_digest=canonical_digest({}), endpoint_key="chief", model="m",
            )
    finally:
        store.close()


# ------------------------------------------------------ claim gate: suspension


def test_claim_blocked_when_suspended(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"), suspended=True)
    try:
        with pytest.raises(ActivationConflict, match="suspended"):
            _claim(_ledger(store))
        assert store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 0
    finally:
        store.close()


def test_result_not_applied_while_suspended(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = _claim(ledger)
        ledger.mark_sending(activation.activation_id, session_id="ses-1")
        store.connection.execute(
            "UPDATE projects SET metadata = ? WHERE project_id = 'p'",
            (json.dumps({ACTIVATION_OPT_IN_KEY: True, "execution_suspended": True}),),
        )
        store.connection.commit()
        with pytest.raises(ActivationConflict, match="suspended"):
            ledger.mark_completed(activation.activation_id)
        # The activation is unchanged (result not applied).
        assert ledger.get_activation(activation.activation_id).status == STATUS_SENDING
    finally:
        store.close()


# -------------------------------------------------- claim gate: responsibility


def test_claim_blocked_for_foreign_owner(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"), responsibility_owner="other-principal")
    try:
        with pytest.raises(ActivationConflict, match="does not own the responsibility"):
            _claim(_ledger(store), principal_id="chief-1")
    finally:
        store.close()


def test_claim_blocked_for_stale_responsibility_revision(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"), responsibility_revision=3)
    try:
        # The responsibility is at revision 3; claiming at revision 1 is stale.
        with pytest.raises(ActivationConflict, match="stale responsibility revision"):
            _claim(_ledger(store), expected_responsibility_revision=1)
        # Claiming at the current revision succeeds.
        activation = _claim(_ledger(store), expected_responsibility_revision=3)
        assert activation.status == STATUS_CLAIMED
    finally:
        store.close()


def test_claim_blocked_for_wrong_role(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"), responsibility_role="worker")
    try:
        with pytest.raises(ActivationConflict, match="owner role"):
            _claim(_ledger(store), role="chief_engineer")
    finally:
        store.close()


@pytest.mark.parametrize("state", ["completed", "cancelled"])
def test_claim_blocked_for_non_activatable_responsibility(tmp_path, state):
    store = _seeded_store(str(tmp_path / "jobs.db"), responsibility_state=state)
    try:
        with pytest.raises(ActivationConflict, match="activatable state"):
            _claim(_ledger(store))
    finally:
        store.close()


def test_claim_blocked_for_unknown_responsibility(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        with pytest.raises(KeyError):
            _claim(_ledger(store), responsibility_id="missing-resp")
    finally:
        store.close()


# ------------------------------------------------------- claim gate: capacity


def test_per_project_capacity_is_finite(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store, max_active_per_project=2, max_active_per_principal=10)
        unbound = dict(responsibility_id=None, expected_responsibility_revision=None)
        _claim(ledger, origin_id="req-1", **unbound)
        _claim(ledger, origin_id="req-2", **unbound)
        with pytest.raises(ActivationConflict, match="project activation capacity"):
            _claim(ledger, origin_id="req-3", **unbound)
        assert store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 2
    finally:
        store.close()


def test_per_principal_capacity_is_finite(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store, max_active_per_project=10, max_active_per_principal=2)
        unbound = dict(responsibility_id=None, expected_responsibility_revision=None)
        _claim(ledger, origin_id="req-1", **unbound)
        _claim(ledger, origin_id="req-2", **unbound)
        with pytest.raises(ActivationConflict, match="principal activation capacity"):
            _claim(ledger, origin_id="req-3", **unbound)
    finally:
        store.close()


def test_terminal_activation_releases_capacity(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store, max_active_per_project=1, max_active_per_principal=10)
        first = _claim(ledger, origin_id="req-1")
        ledger.mark_completed(first.activation_id, outcome="done")
        # The completed activation no longer consumes project capacity.
        second = _claim(ledger, origin_id="req-2")
        assert second.status == STATUS_CLAIMED
    finally:
        store.close()


def test_ambiguous_activation_still_consumes_capacity(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store, max_active_per_project=1, max_active_per_principal=10)
        unbound = dict(responsibility_id=None, expected_responsibility_revision=None)
        first = _claim(ledger, origin_id="req-1", **unbound)
        ledger.mark_ambiguous(first.activation_id, outcome="delivery interrupted")
        with pytest.raises(ActivationConflict, match="capacity"):
            _claim(ledger, origin_id="req-2", **unbound)
    finally:
        store.close()


def test_capacity_bounds_must_be_positive(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        with pytest.raises(ValueError):
            _ledger(store, max_active_per_project=0)
        with pytest.raises(ValueError):
            _ledger(store, max_active_per_principal=0)
    finally:
        store.close()


# --------------------------------------------------------- claim gate: lease


def test_claim_refused_when_lease_not_held(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        lease = FakeLease(owns=False)
        with pytest.raises(ActivationConflict, match="lease"):
            _claim(_ledger(store, lease=lease))
        assert store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 0
    finally:
        store.close()


# --------------------------------------------------- delivery state machine


def test_mark_sending_persists_session_before_prompt(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = _claim(ledger)
        sending = ledger.mark_sending(activation.activation_id, session_id="ses-abc")
        assert sending.status == STATUS_SENDING
        assert sending.session_id == "ses-abc"
        assert sending.sent_at is not None
    finally:
        store.close()


def test_mark_sending_requires_claimed_state(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = _claim(ledger)
        ledger.mark_sending(activation.activation_id, session_id="ses-1")
        with pytest.raises(ActivationConflict, match="not claimed"):
            ledger.mark_sending(activation.activation_id, session_id="ses-2")
    finally:
        store.close()


def test_terminal_transitions_and_immutability(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = _claim(ledger)
        completed = ledger.mark_completed(activation.activation_id, outcome="success")
        assert completed.status == STATUS_COMPLETED
        assert completed.completed_at is not None
        # A terminal activation cannot transition again.
        with pytest.raises(ActivationConflict, match="terminal"):
            ledger.mark_failed(activation.activation_id)
        with pytest.raises(ActivationConflict, match="terminal"):
            ledger.mark_ambiguous(activation.activation_id)
    finally:
        store.close()


def test_superseded_slot_is_terminal_and_cannot_revive(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = _claim(ledger)
        superseded = ledger.supersede(activation.activation_id, outcome="replaced")
        assert superseded.status == STATUS_SUPERSEDED
        with pytest.raises(ActivationConflict, match="terminal"):
            ledger.mark_completed(activation.activation_id)
        with pytest.raises(ActivationConflict, match="terminal"):
            ledger.stop(activation.activation_id)
    finally:
        store.close()


def test_stop_is_explicit_and_terminal(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = _claim(ledger)
        ledger.mark_sending(activation.activation_id, session_id="ses-1")
        stopped = ledger.stop(activation.activation_id, outcome="operator stop")
        assert stopped.status == STATUS_STOPPED
    finally:
        store.close()


def test_result_rechecks_responsibility_ownership(tmp_path):
    """A result is not applied if the responsibility was transferred away."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = _claim(ledger)
        ledger.mark_sending(activation.activation_id, session_id="ses-1")
        store.connection.execute(
            "UPDATE engineering_responsibilities SET owner_id = 'someone-else' "
            "WHERE responsibility_id = 'resp-1'"
        )
        store.connection.commit()
        with pytest.raises(ActivationConflict, match="ownership changed"):
            ledger.mark_completed(activation.activation_id)
    finally:
        store.close()


# ------------------------------------------------------ restart recovery


def test_session_identity_and_outcome_survive_restart(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    store = _seeded_store(db_path)
    try:
        ledger = _ledger(store, lease=FakeLease("gen-1"))
        activation = _claim(ledger)
        ledger.mark_sending(activation.activation_id, session_id="ses-persist")
        ledger.mark_completed(activation.activation_id, outcome="success")
    finally:
        store.close()

    # Simulate a runtime restart: a fresh store over the same database.
    restarted = JobStore(db_path)
    try:
        ledger = _ledger(restarted, lease=FakeLease("gen-2"))
        recovered = ledger.get_activation(activation.activation_id)
        assert recovered.status == STATUS_COMPLETED
        assert recovered.session_id == "ses-persist"
        assert recovered.outcome == "success"
        assert recovered.lease_generation == "gen-1"  # recorded at claim time
        assert recovered.completed_at is not None
    finally:
        restarted.close()


def test_restart_never_retries_an_ambiguous_send(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    store = _seeded_store(db_path)
    try:
        ledger = _ledger(store, lease=FakeLease("gen-1"))
        activation = _claim(ledger)
        ledger.mark_sending(activation.activation_id, session_id="ses-ambiguous")
        ledger.mark_ambiguous(activation.activation_id, outcome="control lost before confirmation")
    finally:
        store.close()

    restarted = JobStore(db_path)
    try:
        # A new runtime generation observes the prior owner's unresolved send.
        ledger = _ledger(restarted, lease=FakeLease("gen-2"))
        stale = ledger.list_stale_lease()
        assert [item.activation_id for item in stale] == [activation.activation_id]
        assert stale[0].status == STATUS_AMBIGUOUS
        unresolved = ledger.list_unresolved()
        assert [item.activation_id for item in unresolved] == [activation.activation_id]
        # Re-claiming the same origin replays the existing ambiguous record —
        # it never creates a second activation or resends the inference.
        replayed = _claim(ledger)
        assert replayed.activation_id == activation.activation_id
        assert replayed.status == STATUS_AMBIGUOUS
        assert restarted.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 1
        # The ambiguous activation is still active (consumes capacity) and was
        # not auto-failed by the restart.
        assert ledger.get_activation(activation.activation_id).status == STATUS_AMBIGUOUS
    finally:
        restarted.close()


def test_stale_lease_fences_prior_owner_active_sends(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    store = _seeded_store(db_path)
    try:
        ledger = _ledger(store, lease=FakeLease("gen-1"))
        activation = _claim(ledger)
        ledger.mark_sending(activation.activation_id, session_id="ses-inflight")
    finally:
        store.close()

    restarted = JobStore(db_path)
    try:
        ledger = _ledger(restarted, lease=FakeLease("gen-2"))
        # The in-flight send from gen-1 is fenced for observation/retirement.
        stale = ledger.list_stale_lease(current_generation="gen-2")
        assert [item.activation_id for item in stale] == [activation.activation_id]
        # It is not terminal and was not auto-resent or auto-failed.
        assert ledger.get_activation(activation.activation_id).status == STATUS_SENDING
    finally:
        restarted.close()


# --------------------------------------------------- cold-load contract (R0)


def test_r0_cold_load_finding_preserved_in_contract():
    """R0 measured a 41.41 s cold model load; the contract preserves it as the
    latency floor R2/R3 must exceed, and the ledger exposes no time-based failure."""
    assert COLD_MODEL_LOAD_OBSERVED_SECONDS == 41.41
    # The ledger's only failure path is an explicit observed outcome.
    assert STATUS_FAILED not in ACTIVE_STATUSES
    assert not hasattr(ActivationLedger, "expire")
    assert not hasattr(ActivationLedger, "timeout")


def test_long_sending_activation_is_not_auto_failed(tmp_path):
    """A send that is merely slow (e.g. cold model load) stays non-terminal;
    only an explicit observed failure marks it failed."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = _claim(ledger)
        ledger.mark_sending(activation.activation_id, session_id="ses-cold")
        # No elapsed-time mechanism exists; the activation remains sending.
        current = ledger.get_activation(activation.activation_id)
        assert current.status == STATUS_SENDING
        assert current.completed_at is None
        # An explicit observed failure is still available.
        failed = ledger.mark_failed(activation.activation_id, outcome="observed upstream error")
        assert failed.status == STATUS_FAILED
    finally:
        store.close()


# ------------------------------------------------------------- read helpers


def test_find_by_origin_and_list_activations(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = _claim(ledger, origin_id="req-1")
        found = ledger.find_by_origin("p", SLOT_KIND_CHIEF_TURN, "req-1", 0)
        assert found is not None and found.activation_id == activation.activation_id
        assert ledger.find_by_origin("p", SLOT_KIND_CHIEF_TURN, "req-9", 0) is None
        listed = ledger.list_activations(project_id="p")
        assert [item.activation_id for item in listed] == [activation.activation_id]
        counts = ledger.active_counts("p", "chief-1")
        assert counts["project_active"] == 1
        assert counts["principal_active"] == 1
    finally:
        store.close()


def test_claim_validates_inputs(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        with pytest.raises(ValueError):
            ledger.claim(
                project_id="p", slot_kind="", origin_id="req-1", origin_revision=0,
                principal_id="chief-1", role="chief_engineer", context_digest="d",
                endpoint_key="chief", model="m",
            )
        with pytest.raises(ValueError):
            ledger.claim(
                project_id="p", slot_kind=SLOT_KIND_CHIEF_TURN, origin_id="req-1",
                origin_revision=-1, principal_id="chief-1", role="chief_engineer",
                context_digest="d", endpoint_key="chief", model="m",
            )
        with pytest.raises(ValueError):
            ledger.claim(
                project_id="p", slot_kind=SLOT_KIND_CHIEF_TURN, origin_id="req-1",
                origin_revision=0, principal_id="chief-1", role="not_a_role",
                context_digest="d", endpoint_key="chief", model="m",
            )
    finally:
        store.close()


# ------------------------------------------- hardening: responsibility slot


def test_claim_requires_revision_when_responsibility_bound(tmp_path):
    """A bound claim without an expected revision cannot be fenced against a
    revision change, so it is refused as malformed input."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        with pytest.raises(ValueError, match="expected_responsibility_revision is required"):
            ledger.claim(
                project_id="p", slot_kind=SLOT_KIND_CHIEF_TURN, origin_id="req-1",
                origin_revision=0, principal_id="chief-1", role="chief_engineer",
                context_digest=canonical_digest({"prompt": "x"}), endpoint_key="chief",
                model="m", responsibility_id="resp-1",
                expected_responsibility_revision=None,
            )
        assert store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 0
    finally:
        store.close()


def test_second_active_activation_same_responsibility_revision_conflicts(tmp_path):
    """Two distinct origins bound to the same responsibility revision cannot
    both be active: the second claim conflicts instead of fanning out into a
    parallel inference for the same unit of work."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        _claim(ledger, origin_id="req-1")
        with pytest.raises(ActivationConflict, match="active activation"):
            _claim(ledger, origin_id="req-2")
        assert store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 1
    finally:
        store.close()


def test_ambiguous_activation_occupies_responsibility_slot(tmp_path):
    """An ambiguous activation keeps its responsibility slot occupied until
    explicitly observed or retired — a second claim at the same revision is
    blocked even though no prompt is confirmed in flight."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        first = _claim(ledger, origin_id="req-1")
        ledger.mark_ambiguous(first.activation_id, outcome="delivery interrupted")
        with pytest.raises(ActivationConflict, match="active activation"):
            _claim(ledger, origin_id="req-2")
    finally:
        store.close()


def test_retired_activation_releases_responsibility_slot(tmp_path):
    """Retiring the incumbent (supersede) frees the responsibility revision
    for an explicitly newer activation."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        first = _claim(ledger, origin_id="req-1")
        ledger.supersede(first.activation_id, outcome="replaced by newer slot")
        second = _claim(ledger, origin_id="req-2")
        assert second.status == STATUS_CLAIMED
        assert second.responsibility_id == "resp-1"
    finally:
        store.close()


def test_active_responsibility_index_enforced_at_database_level(tmp_path):
    """The partial unique index blocks a second active row per
    (project, responsibility, revision) even for raw inserts, and excludes
    terminal rows from the guard."""
    db_path = str(tmp_path / "jobs.db")
    store = _seeded_store(db_path)
    try:
        insert = (
            "INSERT INTO v2_activations (activation_id, project_id, slot_kind, origin_id, "
            "origin_revision, principal_id, role, context_digest, lease_generation, "
            "endpoint_key, model, status, created_at, updated_at, responsibility_id, "
            "expected_responsibility_revision) "
            "VALUES (?, 'p', ?, ?, 0, 'chief-1', 'chief_engineer', 'digest', 'gen-1', "
            "'chief', 'thor2/qwen4-35b-a3b', ?, ?, ?, 'resp-1', 1)"
        )
        store.connection.execute(
            insert, ("act-a", SLOT_KIND_CHIEF_TURN, "req-a", STATUS_CLAIMED, _now(), _now())
        )
        store.connection.commit()
        # Same responsibility revision, different origin, still active: blocked.
        with pytest.raises(sqlite3.IntegrityError):
            store.connection.execute(
                insert, ("act-b", SLOT_KIND_CHIEF_TURN, "req-b", STATUS_CLAIMED, _now(), _now())
            )
            store.connection.commit()
        # A terminal row does not occupy the slot.
        store.connection.execute(
            insert, ("act-c", SLOT_KIND_CHIEF_TURN, "req-c", STATUS_COMPLETED, _now(), _now())
        )
        store.connection.commit()
        # An ambiguous row still occupies it.
        with pytest.raises(sqlite3.IntegrityError):
            store.connection.execute(
                insert, ("act-d", SLOT_KIND_CHIEF_TURN, "req-d", STATUS_AMBIGUOUS, _now(), _now())
            )
            store.connection.commit()
    finally:
        store.close()


def test_concurrent_claims_same_responsibility_revision_exactly_one_wins(tmp_path):
    """The race the origin index alone cannot stop: two *distinct* origins
    bound to the same responsibility revision. Exactly one claim succeeds."""
    db_path = str(tmp_path / "jobs.db")
    seeding = _seeded_store(db_path)
    seeding.close()
    barrier = threading.Barrier(2)

    def race(index):
        store = JobStore(db_path)
        try:
            barrier.wait(timeout=5)
            return _claim(_ledger(store), origin_id=f"req-{index}")
        except ActivationConflict as exc:
            return exc
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(race, range(2)))

    successes = [result for result in results if isinstance(result, Activation)]
    conflicts = [result for result in results if isinstance(result, ActivationConflict)]
    assert len(successes) == 1
    assert len(conflicts) == 1
    check = JobStore(db_path)
    try:
        assert check.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 1
    finally:
        check.close()


# ------------------------------------- hardening: replay binding comparison


def test_replay_with_changed_model_conflicts(tmp_path):
    """Idempotent replay requires every immutable binding to match, not just
    the context digest: a changed model on the same origin is a conflict."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        digest = canonical_digest({"prompt": "v1"})
        _claim(ledger, digest=digest, model="model-a")
        with pytest.raises(ActivationConflict, match="immutable binding"):
            _claim(ledger, digest=digest, model="model-b")
        assert store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 1
    finally:
        store.close()


def test_replay_dropping_responsibility_binding_conflicts(tmp_path):
    """Replaying an existing origin without its responsibility binding is a
    changed binding, never a silent re-key."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        digest = canonical_digest({"prompt": "v1"})
        _claim(ledger, digest=digest)
        with pytest.raises(ActivationConflict, match="immutable binding"):
            _claim(
                ledger, digest=digest,
                responsibility_id=None, expected_responsibility_revision=None,
            )
        assert store.connection.execute("SELECT count(*) FROM v2_activations").fetchone()[0] == 1
    finally:
        store.close()


# --------------------------------- hardening: dispatch/result generation fence


def test_mark_sending_refused_for_stale_lease_generation(tmp_path):
    """A replacement runtime that took over the lease can never dispatch an
    activation claimed under a prior generation."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        lease = FakeLease("gen-1")
        ledger = _ledger(store, lease=lease)
        activation = _claim(ledger)
        lease.reassign("gen-2")
        with pytest.raises(ActivationConflict, match="lease generation"):
            ledger.mark_sending(activation.activation_id, session_id="ses-1")
        assert ledger.get_activation(activation.activation_id).status == STATUS_CLAIMED
    finally:
        store.close()


def test_mark_sending_refused_when_lease_not_held(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        lease = FakeLease()
        ledger = _ledger(store, lease=lease)
        activation = _claim(ledger)
        lease.fence()
        with pytest.raises(ActivationConflict, match="lease"):
            ledger.mark_sending(activation.activation_id, session_id="ses-1")
    finally:
        store.close()


def test_mark_sending_refused_when_responsibility_transferred(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = _claim(ledger)
        store.connection.execute(
            "UPDATE engineering_responsibilities SET owner_id = 'someone-else' "
            "WHERE responsibility_id = 'resp-1'"
        )
        store.connection.commit()
        with pytest.raises(ActivationConflict, match="does not own"):
            ledger.mark_sending(activation.activation_id, session_id="ses-1")
        assert ledger.get_activation(activation.activation_id).status == STATUS_CLAIMED
    finally:
        store.close()


def test_mark_sending_refused_when_suspended(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = _claim(ledger)
        store.connection.execute(
            "UPDATE projects SET metadata = ? WHERE project_id = 'p'",
            (json.dumps({ACTIVATION_OPT_IN_KEY: True, "execution_suspended": True}),),
        )
        store.connection.commit()
        with pytest.raises(ActivationConflict, match="suspended"):
            ledger.mark_sending(activation.activation_id, session_id="ses-1")
        assert ledger.get_activation(activation.activation_id).status == STATUS_CLAIMED
    finally:
        store.close()


def test_mark_sending_refused_when_opt_in_revoked(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        ledger = _ledger(store)
        activation = _claim(ledger)
        store.connection.execute(
            "UPDATE projects SET metadata = '{}' WHERE project_id = 'p'"
        )
        store.connection.commit()
        with pytest.raises(ActivationConflict, match="opted into activation"):
            ledger.mark_sending(activation.activation_id, session_id="ses-1")
    finally:
        store.close()


def test_result_refused_for_stale_lease_generation(tmp_path):
    """Engineering results are generation-fenced: the new lease owner cannot
    resolve an activation claimed under the prior generation."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        lease = FakeLease("gen-1")
        ledger = _ledger(store, lease=lease)
        activation = _claim(ledger)
        ledger.mark_sending(activation.activation_id, session_id="ses-1")
        lease.reassign("gen-2")
        with pytest.raises(ActivationConflict, match="lease generation"):
            ledger.mark_completed(activation.activation_id)
        with pytest.raises(ActivationConflict, match="lease generation"):
            ledger.mark_failed(activation.activation_id)
        assert ledger.get_activation(activation.activation_id).status == STATUS_SENDING
    finally:
        store.close()


def test_reconciliation_allowed_across_generations(tmp_path):
    """The current lease owner can observe and retire a stale-generation
    activation (mark_ambiguous/stop/supersede), but never resolve it."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        lease = FakeLease("gen-1")
        ledger = _ledger(store, lease=lease)
        first = _claim(ledger, origin_id="req-1")
        ledger.mark_sending(first.activation_id, session_id="ses-1")
        lease.reassign("gen-2")
        ambiguous = ledger.mark_ambiguous(first.activation_id, outcome="control lost")
        assert ambiguous.status == STATUS_AMBIGUOUS
        retired = ledger.supersede(first.activation_id, outcome="retired by new owner")
        assert retired.status == STATUS_SUPERSEDED
        # The new generation claims and retires its own activation.
        second = _claim(ledger, origin_id="req-2")
        stopped = ledger.stop(second.activation_id, outcome="operator stop")
        assert stopped.status == STATUS_STOPPED
    finally:
        store.close()


def test_reconciliation_requires_lease(tmp_path):
    """Every mutation — including reconciliation — requires the runtime
    lease; a fenced process can neither dispatch, resolve, nor retire."""
    store = _seeded_store(str(tmp_path / "jobs.db"))
    try:
        lease = FakeLease()
        ledger = _ledger(store, lease=lease)
        activation = _claim(ledger)
        lease.fence()
        with pytest.raises(ActivationConflict, match="lease"):
            ledger.mark_ambiguous(activation.activation_id)
        with pytest.raises(ActivationConflict, match="lease"):
            ledger.stop(activation.activation_id)
        with pytest.raises(ActivationConflict, match="lease"):
            ledger.supersede(activation.activation_id)
        assert ledger.get_activation(activation.activation_id).status == STATUS_CLAIMED
    finally:
        store.close()


def test_operator_reconciliation_requires_complete_evidence_and_is_idempotent(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"), responsibility_owner="worker-1",
                          responsibility_role="worker")
    try:
        ledger = _ledger(store)
        activation = _claim(ledger, principal_id="worker-1", role="worker",
                             slot_kind=SLOT_KIND_WORKER_TURN)
        ledger.mark_sending(activation.activation_id, session_id="session-b")
        ledger.mark_ambiguous(activation.activation_id, outcome="timeout")
        checks = {name: True for name in (
            "execution_terminated", "no_action_receipt", "no_submission",
            "no_candidate", "no_transfer", "no_integration_intent",
            "no_committed_action")}
        with pytest.raises(ActivationConflict, match="stale"):
            ledger.reconcile_ambiguous(
                activation.activation_id, request_id="reconcile-1", operator_id="po",
                expected_status=STATUS_SENDING, expected_responsibility_id="resp-1",
                expected_responsibility_revision=1, checks=checks, evidence_digest="e1",
            )
        retired, record = ledger.reconcile_ambiguous(
            activation.activation_id, request_id="reconcile-1", operator_id="po",
            expected_status=STATUS_AMBIGUOUS, expected_responsibility_id="resp-1",
            expected_responsibility_revision=1, checks=checks, evidence_digest="e1",
        )
        assert retired.status == STATUS_STOPPED
        assert record["status"] == "applied"
        replay, replay_record = ledger.reconcile_ambiguous(
            activation.activation_id, request_id="reconcile-1", operator_id="po",
            expected_status=STATUS_AMBIGUOUS, expected_responsibility_id="resp-1",
            expected_responsibility_revision=1, checks=checks, evidence_digest="e1",
        )
        assert replay.status == STATUS_STOPPED
        assert replay_record["reconciliation_id"] == record["reconciliation_id"]
    finally:
        store.close()


def test_operator_reconciliation_rejects_failed_checks_without_releasing_slot(tmp_path):
    store = _seeded_store(str(tmp_path / "jobs.db"), responsibility_owner="worker-1",
                          responsibility_role="worker")
    try:
        ledger = _ledger(store)
        activation = _claim(ledger, principal_id="worker-1", role="worker",
                             slot_kind=SLOT_KIND_WORKER_TURN)
        ledger.mark_ambiguous(activation.activation_id, outcome="timeout")
        checks = {name: True for name in (
            "execution_terminated", "no_action_receipt", "no_submission",
            "no_candidate", "no_transfer", "no_integration_intent",
            "no_committed_action")}
        checks["execution_terminated"] = False
        result, record = ledger.reconcile_ambiguous(
            activation.activation_id, request_id="reconcile-active", operator_id="po",
            expected_status=STATUS_AMBIGUOUS, expected_responsibility_id="resp-1",
            expected_responsibility_revision=1, checks=checks, evidence_digest="e2",
        )
        assert result.status == STATUS_AMBIGUOUS
        assert record["status"] == "rejected"
    finally:
        store.close()
