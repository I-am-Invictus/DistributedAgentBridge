"""Durable activation ledger for bounded local-model execution (Assignment R1).

An *activation* is one recorded execution slot: a bounded attempt to run one
engineering role against one configured local endpoint on behalf of one
durable engineering origin. This module is the ledger only — it persists
execution records and enforces the claim gates. It is deliberately **not** a
scheduler, dispatcher, or adapter:

* Durable ``engineering_responsibilities`` rows remain the sole authority for
  ownership. The ledger never reassigns work, completes responsibilities, or
  creates a second engineering lifecycle; it records that an execution was
  claimed, sent, and observed.
* The ledger performs **no Git, network, or model I/O**. Every operation is a
  deterministic SQLite transaction. Issuing prompts, observing sessions, and
  reconciling outcomes are the responsibility of the later R2/R3 layers that
  consume this ledger.

Claim contract (``ActivationLedger.claim``)
-------------------------------------------

A claim atomically reserves one execution slot and re-checks, in one
``BEGIN IMMEDIATE`` transaction, every gate that must hold before an
activation may exist:

1. **Runtime lease** — the calling runtime must still own the lease; a fenced
   or stale process can never claim.
2. **Project opt-in** — ``projects.metadata[ACTIVATION_OPT_IN_KEY]`` must be
   explicitly true; activation fails closed for every other project.
3. **Suspension** — a suspended project admits no new activation.
4. **Responsibility ownership/revision** — when the activation is bound to a
   responsibility, that responsibility must still be ``assigned`` or
   ``acknowledged``, owned by the bound principal, matching the bound role,
   and at the expected revision. Only an eligible assigned/acknowledged
   responsibility may be claimed. A bound claim must also carry
   ``expected_responsibility_revision`` (a ``ValueError`` otherwise): an
   unbound revision cannot be fenced.
5. **Finite capacity** — the number of *active* activations stays strictly
   below the configured per-project and per-principal bounds.
6. **Atomic duplicate prevention** — the unique
   ``(project_id, slot_kind, origin_id, origin_revision)`` index admits at
   most one activation per origin. A Chief prompt uses its request key as
   ``origin_id``; re-claiming an existing origin returns the existing record
   (idempotent replay) only when the ``context_digest`` *and* every other
   immutable binding (principal, role, responsibility, revision, endpoint,
   model) are identical; any changed binding is a conflict and never a
   second inference.
7. **Responsibility-slot uniqueness** — at most one *active* activation may
   exist per ``(project_id, responsibility_id,
   expected_responsibility_revision)``. Two concurrent claims bound to the
   same responsibility revision — even under different origin ids — cannot
   both succeed: the partial unique index
   ``v2_activation_active_responsibility`` makes the second an integrity
   error, and the ledger pre-checks it inside the claim transaction to raise
   a clear :class:`ActivationConflict`. Terminal states release the slot;
   ``ambiguous`` keeps it occupied until explicitly observed or retired.

Dispatch and result fencing
---------------------------

Every mutation re-checks the runtime lease *inside* the write transaction.
On top of lease ownership, operations are fenced by lease generation:

* **Dispatch** (:meth:`ActivationLedger.mark_sending`) and **engineering
  results** (:meth:`ActivationLedger.mark_completed`,
  :meth:`ActivationLedger.mark_failed`) additionally require that the
  activation's ``lease_generation`` equals the current lease generation: a
  replacement runtime that took over the lease can neither dispatch nor
  resolve an activation claimed under a prior generation.
* **Reconciliation and retirement** (:meth:`ActivationLedger.mark_ambiguous`,
  :meth:`ActivationLedger.stop`, :meth:`ActivationLedger.supersede`) require
  lease ownership but *not* generation equality, so the current owner can
  always observe and retire a stale activation — never resend it.
* All reads are unfenced.

Runtime lease adapter requirements (R3)
---------------------------------------

The ledger fences at *claim/dispatch-record time*; a file-based lease and a
SQLite transaction cannot be atomic, so R3's adapter must:

* implement ``owns()`` as an **uncached** re-read of the lease file (fail
  closed on any error), and
* re-check lease ownership again **at the actual dispatch point** (after
  ``mark_sending`` commits, before the prompt is issued), because the lease
  can lapse between the transaction commit and the network call.

``generation`` must be a stable epoch identifier (e.g. the lease id) that
changes on every takeover or restart; the ledger records it at claim time and
fences dispatch/results against it.

Delivery and restart contract
-----------------------------

The session id and the intention to send are persisted (``mark_sending``)
*before* a prompt is issued. If control is lost between that write and a
confirmed upstream response, the activation must move to ``ambiguous``
(``mark_ambiguous``) — or be left in ``sending`` — and **automatic retry is
blocked**. After a restart or a lease takeover the prior owner's non-terminal
activations are fenced by ``lease_generation``; :meth:`list_stale_lease` and
:meth:`list_unresolved` surface them for explicit observation or manual
retirement. The ledger never resends an inference prompt to recover a database
response, and a retry or resume always requires an explicit authorized action
that cannot revive a ``superseded`` slot.

Cold-load contract (R0 evidence)
--------------------------------

R0 (``docs/v2-r0-connectivity-results.md``) measured a **41.41 s** cold model
load through llama-swap on the Chief endpoint; the session was aborted by a
test's fixed 45 s wait before first token, with zero inference error. A long
``sending`` duration is therefore *not* evidence of failed inference. This
ledger has **no time-based failure**: only an observed upstream error may move
an activation to ``failed``. R2/R3 must size every activation wait to exceed
the observed cold-load latency (:data:`COLD_MODEL_LOAD_OBSERVED_SECONDS`) and
must never classify a slow cold load as a failed inference.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import sqlite3
import uuid
from typing import Any, Iterator, Optional, Protocol

from pydantic import BaseModel

from .models import utc_now
from .runtime.identity import ROLES


#: Observed cold model load (seconds) from the R0 connectivity diagnosis.
#: Preserved here as the activation contract's latency floor for R2/R3: any
#: wait shorter than this can misclassify a cold-starting model as a failure.
COLD_MODEL_LOAD_OBSERVED_SECONDS = 41.41

#: Project metadata key that opts a project into activation. Fail closed: a
#: project without this key explicitly set to ``true`` admits no activation.
#: R3 wires the operator-facing setter for this gate.
ACTIVATION_OPT_IN_KEY = "activation_enabled"

#: Canonical slot kinds. The ledger validates the slot kind as a bounded
#: non-empty identifier and documents these canonical kinds for the V2 roles;
#: the durable origin (see below) distinguishes the concrete action.
SLOT_KIND_CHIEF_TURN = "chief_turn"
SLOT_KIND_MANAGER_TURN = "manager_turn"
SLOT_KIND_WORKER_TURN = "worker_turn"
CANONICAL_SLOT_KINDS = frozenset(
    {SLOT_KIND_CHIEF_TURN, SLOT_KIND_MANAGER_TURN, SLOT_KIND_WORKER_TURN}
)

# Activation status lifecycle. ``claimed`` -> ``sending`` -> terminal, or the
# non-terminal ``ambiguous`` state when delivery is interrupted/unconfirmed.
STATUS_CLAIMED = "claimed"
STATUS_SENDING = "sending"
STATUS_AMBIGUOUS = "ambiguous"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_STOPPED = "stopped"
STATUS_SUPERSEDED = "superseded"

#: States that represent a live (possibly still-running) execution and consume
#: per-project and per-principal capacity until they reach a terminal state.
ACTIVE_STATUSES = frozenset({STATUS_CLAIMED, STATUS_SENDING, STATUS_AMBIGUOUS})

#: Terminal states. They release capacity and can never be revived; a
#: ``superseded`` slot in particular cannot be resumed.
TERMINAL_STATUSES = frozenset(
    {STATUS_COMPLETED, STATUS_FAILED, STATUS_STOPPED, STATUS_SUPERSEDED}
)

#: Default finite capacity bounds. R3 may tighten these per deployment; the
#: bounds are always finite so a runaway loop can never grow the ledger
#: without bound.
DEFAULT_MAX_ACTIVE_PER_PROJECT = 4
DEFAULT_MAX_ACTIVE_PER_PRINCIPAL = 2

_IDENTIFIER_MAX_LENGTH = 128
_DIGEST_MAX_LENGTH = 256


class ActivationConflict(ValueError):
    """A well-formed activation operation conflicts with current durable state.

    Covers duplicate-origin digest changes, stale responsibility revisions,
    suspension, opt-in absence, capacity exhaustion, invalid state
    transitions, and a runtime lease that is no longer held.
    """


class RuntimeLeaseGuard(Protocol):
    """The runtime-lease interface the ledger fences against.

    R3 adapts the existing :class:`~agent_bridge.service.BridgeService` lease
    to this shape: ``generation`` is the current ownership epoch (the lease
    id) recorded on each activation, and ``owns()`` re-reads the lease so a
    fenced process fails closed.
    """

    @property
    def generation(self) -> str:
        """The current runtime-ownership epoch identifier."""

    def owns(self) -> bool:
        """True while this process still owns the runtime lease."""


def canonical_digest(parts: Any) -> str:
    """Deterministic SHA-256 hex digest of a canonical JSON structure.

    Used by callers (R3) to derive the activation ``context_digest`` from the
    exact context that will be sent, so an unchanged context replays to the
    same digest and a changed context conflicts.
    """
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class Activation(BaseModel):
    """One durable activation-ledger record (an execution slot)."""

    activation_id: str
    project_id: str
    slot_kind: str
    origin_id: str
    origin_revision: int
    principal_id: str
    role: str
    context_digest: str
    lease_generation: str
    endpoint_key: str
    model: str
    session_id: Optional[str] = None
    status: str
    outcome: Optional[str] = None
    responsibility_id: Optional[str] = None
    expected_responsibility_revision: Optional[int] = None
    created_at: str
    updated_at: str
    sent_at: Optional[str] = None
    completed_at: Optional[str] = None


def _require_identifier(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    stripped = value.strip()
    if not stripped or len(stripped) > _IDENTIFIER_MAX_LENGTH:
        raise ValueError(f"{name} must be a non-empty bounded identifier")
    if any(char in stripped for char in "\\\x00"):
        raise ValueError(f"{name} contains illegal characters")
    return stripped


def _require_digest(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    stripped = value.strip()
    if not stripped or len(stripped) > _DIGEST_MAX_LENGTH:
        raise ValueError(f"{name} must be a non-empty bounded digest")
    return stripped


class ActivationLedger:
    """The durable activation ledger over a :class:`~agent_bridge.storage.JobStore`.

    All operations are deterministic SQLite transactions guarded by the store
    lock and ``BEGIN IMMEDIATE``; multiple store connections (separate runtime
    processes) serialize on the database, and the unique origin index makes
    duplicate claims impossible. No method performs Git, network, or model I/O.
    """

    def __init__(
        self,
        store: Any,
        *,
        lease: RuntimeLeaseGuard,
        max_active_per_project: int = DEFAULT_MAX_ACTIVE_PER_PROJECT,
        max_active_per_principal: int = DEFAULT_MAX_ACTIVE_PER_PRINCIPAL,
    ) -> None:
        if max_active_per_project < 1 or max_active_per_principal < 1:
            raise ValueError("activation capacity bounds must be finite and positive")
        self._store = store
        self._conn = store.connection
        self._lock = store.lock
        self._lease = lease
        self._max_per_project = int(max_active_per_project)
        self._max_per_principal = int(max_active_per_principal)

    # ------------------------------------------------------------ internals

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            with self._conn:
                yield

    def _require_lease(self) -> None:
        if not self._lease.owns():
            raise ActivationConflict(
                "runtime lease is not held by this process; activation refused"
            )

    def _load_project_row(self, project_id: str):
        row = self._conn.execute(
            "SELECT * FROM projects WHERE project_id = ?", (project_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown project: {project_id}")
        return row

    @staticmethod
    def _project_metadata(row: Any) -> dict:
        try:
            metadata = json.loads(row["metadata"] or "{}")
        except (ValueError, TypeError):
            metadata = {}
        return metadata if isinstance(metadata, dict) else {}

    def _audit(self, *, kind: str, activation_id: str, project_id: str, **payload: Any) -> None:
        self._store._insert_event(
            kind=kind,
            entity_type="activation",
            entity_id=activation_id,
            project_id=project_id,
            payload=payload,
        )

    @staticmethod
    def _row_to_activation(row: Any) -> Activation:
        return Activation(**{key: row[key] for key in row.keys()})

    def _get_row(self, activation_id: str):
        row = self._conn.execute(
            "SELECT * FROM v2_activations WHERE activation_id = ?", (activation_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown activation: {activation_id}")
        return row

    def _active_status_clause(self) -> str:
        return ",".join("?" for _ in ACTIVE_STATUSES)

    def _active_statuses(self) -> list[str]:
        return sorted(ACTIVE_STATUSES)

    def _recheck_responsibility(
        self,
        project_id: str,
        responsibility_id: str,
        principal_id: str,
        role: str,
        expected_revision: Optional[int],
    ) -> None:
        row = self._conn.execute(
            "SELECT * FROM engineering_responsibilities "
            "WHERE project_id = ? AND responsibility_id = ?",
            (project_id, responsibility_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown responsibility in project: {responsibility_id}")
        if row["state"] not in ("assigned", "acknowledged"):
            raise ActivationConflict(
                "responsibility is not in an activatable state "
                f"({row['state']}); only assigned/acknowledged may be claimed"
            )
        if row["owner_id"] != principal_id:
            raise ActivationConflict(
                "bound principal does not own the responsibility"
            )
        if row["owner_role"] != role:
            raise ActivationConflict(
                "bound role does not match the responsibility owner role"
            )
        if expected_revision is not None and row["revision"] != expected_revision:
            raise ActivationConflict("stale responsibility revision")

    def _check_capacity(self, project_id: str, principal_id: str) -> None:
        placeholders = self._active_status_clause()
        project_count = self._conn.execute(
            f"SELECT count(*) FROM v2_activations WHERE project_id = ? "
            f"AND status IN ({placeholders})",
            [project_id, *self._active_statuses()],
        ).fetchone()[0]
        if project_count >= self._max_per_project:
            raise ActivationConflict(
                f"project activation capacity exceeded ({project_count} active "
                f"of {self._max_per_project})"
            )
        principal_count = self._conn.execute(
            f"SELECT count(*) FROM v2_activations WHERE principal_id = ? "
            f"AND status IN ({placeholders})",
            [principal_id, *self._active_statuses()],
        ).fetchone()[0]
        if principal_count >= self._max_per_principal:
            raise ActivationConflict(
                f"principal activation capacity exceeded ({principal_count} active "
                f"of {self._max_per_principal})"
            )

    # ----------------------------------------------------------------- claim

    def claim(
        self,
        *,
        project_id: str,
        slot_kind: str,
        origin_id: str,
        origin_revision: int,
        principal_id: str,
        role: str,
        context_digest: str,
        endpoint_key: str,
        model: str,
        responsibility_id: Optional[str] = None,
        expected_responsibility_revision: Optional[int] = None,
    ) -> Activation:
        """Atomically reserve one execution slot after re-checking every gate.

        Returns the newly created ``claimed`` activation, or — when an
        activation for this exact origin already exists — the existing record
        if ``context_digest`` matches (idempotent replay) or raises
        :class:`ActivationConflict` if it does not (a changed digest never
        produces a second activation or inference).
        """
        project_id = _require_identifier(project_id, "project_id")
        slot_kind = _require_identifier(slot_kind, "slot_kind")
        origin_id = _require_identifier(origin_id, "origin_id")
        principal_id = _require_identifier(principal_id, "principal_id")
        role = _require_identifier(role, "role")
        endpoint_key = _require_identifier(endpoint_key, "endpoint_key")
        model = _require_identifier(model, "model")
        context_digest = _require_digest(context_digest, "context_digest")
        if role not in ROLES:
            raise ValueError(f"unknown engineering role: {role}")
        if not isinstance(origin_revision, int) or isinstance(origin_revision, bool) or origin_revision < 0:
            raise ValueError("origin_revision must be a non-negative integer")
        if expected_responsibility_revision is not None and (
            not isinstance(expected_responsibility_revision, int)
            or isinstance(expected_responsibility_revision, bool)
            or expected_responsibility_revision < 0
        ):
            raise ValueError("expected_responsibility_revision must be a non-negative integer")
        if responsibility_id is not None:
            responsibility_id = _require_identifier(responsibility_id, "responsibility_id")
            if expected_responsibility_revision is None:
                raise ValueError(
                    "expected_responsibility_revision is required when "
                    "responsibility_id is bound"
                )

        with self._transaction():
            # Gate 1: the runtime must still own the lease (fence stale
            # processes). Checked inside the write transaction so the check
            # and the claim serialize together.
            self._require_lease()
            project_row = self._load_project_row(project_id)
            metadata = self._project_metadata(project_row)
            # Gate 2: project opt-in (fail closed).
            if metadata.get(ACTIVATION_OPT_IN_KEY) is not True:
                raise ActivationConflict(
                    "project has not opted into activation "
                    f"(metadata[{ACTIVATION_OPT_IN_KEY!r}] is not true)"
                )
            # Gate 3: suspension.
            if metadata.get("execution_suspended"):
                raise ActivationConflict("project execution is suspended")
            # Gate 4: responsibility ownership/revision (when bound).
            if responsibility_id is not None:
                self._recheck_responsibility(
                    project_id,
                    responsibility_id,
                    principal_id,
                    role,
                    expected_responsibility_revision,
                )
            # Gate 6: atomic duplicate prevention / idempotent replay. A
            # replay is only the *same* activation when every immutable
            # binding matches, not merely the context digest.
            existing = self._conn.execute(
                "SELECT * FROM v2_activations WHERE project_id = ? AND slot_kind = ? "
                "AND origin_id = ? AND origin_revision = ?",
                (project_id, slot_kind, origin_id, origin_revision),
            ).fetchone()
            if existing is not None:
                if existing["context_digest"] != context_digest:
                    raise ActivationConflict(
                        "activation origin already claimed with a different context digest"
                    )
                mismatched = [
                    name
                    for name, durable, requested in (
                        ("principal_id", existing["principal_id"], principal_id),
                        ("role", existing["role"], role),
                        ("endpoint_key", existing["endpoint_key"], endpoint_key),
                        ("model", existing["model"], model),
                        ("responsibility_id", existing["responsibility_id"], responsibility_id),
                        (
                            "expected_responsibility_revision",
                            existing["expected_responsibility_revision"],
                            expected_responsibility_revision,
                        ),
                    )
                    if durable != requested
                ]
                if mismatched:
                    raise ActivationConflict(
                        "activation origin replay changed immutable binding(s): "
                        + ", ".join(mismatched)
                    )
                return self._row_to_activation(existing)
            # Gate 5: finite per-project and per-principal capacity.
            self._check_capacity(project_id, principal_id)
            # Gate 7: at most one ACTIVE activation per responsibility
            # revision. The partial unique index
            # ``v2_activation_active_responsibility`` enforces this at the
            # database level; this pre-check inside the same transaction
            # turns a concurrent claim into a clear ActivationConflict.
            if responsibility_id is not None:
                placeholders = self._active_status_clause()
                clash = self._conn.execute(
                    "SELECT activation_id FROM v2_activations WHERE project_id = ? "
                    "AND responsibility_id = ? AND expected_responsibility_revision = ? "
                    f"AND status IN ({placeholders})",
                    [
                        project_id,
                        responsibility_id,
                        expected_responsibility_revision,
                        *self._active_statuses(),
                    ],
                ).fetchone()
                if clash is not None:
                    raise ActivationConflict(
                        "responsibility revision already has an active activation "
                        f"({clash['activation_id']}); observe or retire it first"
                    )

            activation_id = f"act-{uuid.uuid4().hex}"
            now = utc_now()
            generation = self._lease.generation
            try:
                self._conn.execute(
                    """INSERT INTO v2_activations (
                        activation_id, project_id, slot_kind, origin_id, origin_revision,
                        principal_id, role, context_digest, lease_generation, endpoint_key,
                        model, session_id, status, outcome, responsibility_id,
                        expected_responsibility_revision, created_at, updated_at, sent_at,
                        completed_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'claimed', NULL, ?, ?, ?, ?, NULL, NULL)""",
                    (
                        activation_id, project_id, slot_kind, origin_id, origin_revision,
                        principal_id, role, context_digest, generation, endpoint_key,
                        model, responsibility_id, expected_responsibility_revision, now, now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                # Defensive: the in-transaction pre-checks make this
                # unreachable under BEGIN IMMEDIATE serialization; if a
                # uniqueness guard is still hit, report it as a ledger
                # conflict rather than leaking a raw driver error.
                raise ActivationConflict(
                    "concurrent activation claim violated a uniqueness guard"
                ) from exc
            self._audit(
                kind="v2.activation.claimed",
                activation_id=activation_id,
                project_id=project_id,
                slot_kind=slot_kind,
                origin_id=origin_id,
                origin_revision=origin_revision,
                principal_id=principal_id,
                role=role,
                endpoint_key=endpoint_key,
                model=model,
                responsibility_id=responsibility_id,
                lease_generation=generation,
                context_digest=context_digest,
            )
            return self._row_to_activation(self._get_row(activation_id))

    # ------------------------------------------------------- delivery states

    def mark_sending(self, activation_id: str, *, session_id: str) -> Activation:
        """Persist the session id and the intention to send before issuing a prompt.

        Dispatch gate. Only a ``claimed`` activation may transition to
        ``sending``; this is the point of no automatic return. Every gate is
        re-checked inside the write transaction: the runtime owns the lease,
        the activation was claimed under the *current* lease generation (a
        replacement runtime can never dispatch a stale activation), the
        project is still opted in and not suspended, and — when the activation
        is bound to a responsibility — that responsibility is still owned by
        the bound principal, matches the bound role, is in an activatable
        state, and is at the bound revision.
        """
        session_id = _require_identifier(session_id, "session_id")
        with self._transaction():
            self._require_lease()
            row = self._get_row(activation_id)
            if row["status"] != STATUS_CLAIMED:
                raise ActivationConflict(
                    f"activation is not claimed (status={row['status']})"
                )
            if row["lease_generation"] != self._lease.generation:
                raise ActivationConflict(
                    "activation was claimed under a different lease generation; "
                    "dispatch refused"
                )
            project_row = self._load_project_row(row["project_id"])
            metadata = self._project_metadata(project_row)
            if metadata.get(ACTIVATION_OPT_IN_KEY) is not True:
                raise ActivationConflict(
                    "project has not opted into activation; dispatch refused"
                )
            if metadata.get("execution_suspended"):
                raise ActivationConflict(
                    "project execution is suspended; dispatch refused"
                )
            if row["responsibility_id"] is not None:
                try:
                    self._recheck_responsibility(
                        row["project_id"],
                        row["responsibility_id"],
                        row["principal_id"],
                        row["role"],
                        row["expected_responsibility_revision"],
                    )
                except KeyError as exc:
                    raise ActivationConflict(
                        "bound responsibility no longer exists; dispatch refused"
                    ) from exc
            now = utc_now()
            self._conn.execute(
                "UPDATE v2_activations SET status = 'sending', session_id = ?, "
                "sent_at = ?, updated_at = ? WHERE activation_id = ?",
                (session_id, now, now, activation_id),
            )
            self._audit(
                kind="v2.activation.sending",
                activation_id=activation_id,
                project_id=row["project_id"],
                session_id=session_id,
            )
            return self._row_to_activation(self._get_row(activation_id))

    def mark_ambiguous(self, activation_id: str, *, outcome: Optional[str] = None) -> Activation:
        """Record an interrupted or unconfirmed delivery; block automatic retry.

        The activation leaves the active send path into ``ambiguous``. It keeps
        consuming capacity until explicitly observed or retired; the ledger
        never auto-retries it. Reconciliation requires the runtime lease but
        not generation equality, so the current owner can always observe a
        stale activation.
        """
        with self._transaction():
            self._require_lease()
            row = self._get_row(activation_id)
            if row["status"] in TERMINAL_STATUSES:
                raise ActivationConflict(
                    f"activation is already terminal ({row['status']})"
                )
            now = utc_now()
            self._conn.execute(
                "UPDATE v2_activations SET status = 'ambiguous', outcome = ?, "
                "updated_at = ? WHERE activation_id = ?",
                (outcome, now, activation_id),
            )
            self._audit(
                kind="v2.activation.ambiguous",
                activation_id=activation_id,
                project_id=row["project_id"],
                outcome=outcome,
            )
            return self._row_to_activation(self._get_row(activation_id))

    # ------------------------------------------------------ terminal results

    def _apply_terminal(
        self, activation_id: str, status: str, outcome: Optional[str], *, recheck: bool
    ) -> Activation:
        with self._transaction():
            # Every mutation requires lease ownership, checked inside the
            # write transaction (as late as possible before the write).
            self._require_lease()
            row = self._get_row(activation_id)
            if row["status"] in TERMINAL_STATUSES:
                raise ActivationConflict(
                    f"activation is already terminal ({row['status']})"
                )
            if recheck:
                # Engineering results are fenced by lease generation: a
                # replacement runtime can neither dispatch nor resolve an
                # activation claimed under a prior generation. Retirement
                # (stop/supersede) and observation (mark_ambiguous) are not
                # generation-fenced, so a stale activation can always be
                # reconciled — never resent.
                if row["lease_generation"] != self._lease.generation:
                    raise ActivationConflict(
                        "activation was claimed under a different lease "
                        "generation; result not applied"
                    )
                project_row = self._load_project_row(row["project_id"])
                if self._project_metadata(project_row).get("execution_suspended"):
                    raise ActivationConflict(
                        "project execution is suspended; result not applied"
                    )
                if row["responsibility_id"] is not None:
                    resp = self._conn.execute(
                        "SELECT * FROM engineering_responsibilities "
                        "WHERE project_id = ? AND responsibility_id = ?",
                        (row["project_id"], row["responsibility_id"]),
                    ).fetchone()
                    if resp is None:
                        raise ActivationConflict(
                            "bound responsibility no longer exists; result not applied"
                        )
                    if resp["owner_id"] != row["principal_id"]:
                        raise ActivationConflict(
                            "responsibility ownership changed; result not applied"
                        )
                    if (
                        row["expected_responsibility_revision"] is not None
                        and resp["revision"] != row["expected_responsibility_revision"]
                    ):
                        raise ActivationConflict(
                            "responsibility revision changed; result not applied"
                        )
            now = utc_now()
            self._conn.execute(
                "UPDATE v2_activations SET status = ?, outcome = ?, completed_at = ?, "
                "updated_at = ? WHERE activation_id = ?",
                (status, outcome, now, now, activation_id),
            )
            self._audit(
                kind=f"v2.activation.{status}",
                activation_id=activation_id,
                project_id=row["project_id"],
                outcome=outcome,
            )
            return self._row_to_activation(self._get_row(activation_id))

    def mark_completed(self, activation_id: str, *, outcome: Optional[str] = None) -> Activation:
        """Apply a confirmed successful outcome after re-checking all gates.

        Generation-fenced: the activation must have been claimed under the
        current lease generation, the project must not be suspended, and a
        bound responsibility must still be owned at the bound revision.
        """
        return self._apply_terminal(activation_id, STATUS_COMPLETED, outcome, recheck=True)

    def mark_failed(self, activation_id: str, *, outcome: Optional[str] = None) -> Activation:
        """Apply a confirmed *observed* failed outcome after re-checking all gates.

        This is never invoked by a timer or by elapsed duration: a cold model
        load (see :data:`COLD_MODEL_LOAD_OBSERVED_SECONDS`) is not a failure.
        Generation-fenced like :meth:`mark_completed`.
        """
        return self._apply_terminal(activation_id, STATUS_FAILED, outcome, recheck=True)

    def stop(self, activation_id: str, *, outcome: Optional[str] = None) -> Activation:
        """Explicitly stop an activation (authorized stop control).

        Requires the runtime lease but not generation equality, so the current
        owner can retire a stale-generation activation.
        """
        return self._apply_terminal(activation_id, STATUS_STOPPED, outcome, recheck=False)

    def reconcile_ambiguous(
        self,
        activation_id: str,
        *,
        request_id: str,
        operator_id: str,
        expected_status: str,
        expected_responsibility_id: Optional[str],
        expected_responsibility_revision: Optional[int],
        checks: dict[str, bool],
        evidence_digest: str,
    ) -> tuple[Activation, dict[str, Any]]:
        """Retire an ambiguous slot after independent operator evidence.

        This is deliberately separate from ``stop``: cancellation was not
        confirmed, so the durable outcome names reconciliation rather than
        claiming a successful cancellation.  The ledger validates the exact
        binding and atomically releases the active responsibility reservation.
        """
        request_id = _require_identifier(request_id, "request_id")
        operator_id = _require_identifier(operator_id, "operator_id")
        expected_status = _require_identifier(expected_status, "expected_status")
        evidence_digest = _require_digest(evidence_digest, "evidence_digest")
        required = {
            "execution_terminated", "no_action_receipt", "no_submission",
            "no_candidate", "no_transfer", "no_integration_intent",
            "no_committed_action",
        }
        if set(checks) != required or any(type(value) is not bool for value in checks.values()):
            raise ValueError("reconciliation checks must contain the exact boolean evidence set")
        with self._transaction():
            self._require_lease()
            row = self._get_row(activation_id)
            existing_request = self._conn.execute(
                "SELECT * FROM v2_activation_reconciliations WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if existing_request is not None:
                if existing_request["activation_id"] != activation_id:
                    raise ActivationConflict("reconciliation request was used for another activation")
                return self._row_to_activation(self._get_row(activation_id)), dict(existing_request)
            if row["status"] != expected_status or row["status"] != STATUS_AMBIGUOUS:
                raise ActivationConflict("activation state or reconciliation revision is stale")
            if row["responsibility_id"] != expected_responsibility_id or row["expected_responsibility_revision"] != expected_responsibility_revision:
                raise ActivationConflict("activation responsibility binding is stale")
            prior = self._conn.execute(
                "SELECT * FROM v2_activation_reconciliations WHERE activation_id = ? "
                "AND status = 'applied' ORDER BY created_at DESC LIMIT 1", (activation_id,)
            ).fetchone()
            if prior is not None:
                raise ActivationConflict("activation was already reconciled")
            outcome = "operator-authorized ambiguous execution reconciliation"
            status = "applied" if all(checks.values()) else "rejected"
            now = utc_now()
            reconciliation_id = f"recon-{uuid.uuid4().hex}"
            self._conn.execute(
                """INSERT INTO v2_activation_reconciliations
                   (reconciliation_id, request_id, activation_id, project_id,
                    responsibility_id, expected_responsibility_revision,
                    expected_status, operator_id, checks, evidence_digest,
                    status, outcome, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (reconciliation_id, request_id, activation_id, row["project_id"],
                 row["responsibility_id"], row["expected_responsibility_revision"],
                 expected_status, operator_id, json.dumps(checks, sort_keys=True),
                 evidence_digest, status, outcome, now, now),
            )
            if status == "applied":
                self._conn.execute(
                    "UPDATE v2_activations SET status = 'stopped', outcome = ?, "
                    "updated_at = ?, completed_at = ? WHERE activation_id = ?",
                    (outcome, now, now, activation_id),
                )
            self._audit(
                kind="v2.activation.reconciled",
                activation_id=activation_id,
                project_id=row["project_id"],
                reconciliation_id=reconciliation_id,
                request_id=request_id,
                operator_id=operator_id,
                status=status,
                checks=checks,
                evidence_digest=evidence_digest,
            )
            recon = self._conn.execute(
                "SELECT * FROM v2_activation_reconciliations WHERE reconciliation_id = ?",
                (reconciliation_id,),
            ).fetchone()
            return self._row_to_activation(self._get_row(activation_id)), {
                key: recon[key] for key in recon.keys()
            }

    def supersede(self, activation_id: str, *, outcome: Optional[str] = None) -> Activation:
        """Retire an activation in favour of a newer explicit slot.

        A superseded slot is terminal and can never be revived or resumed.
        Requires the runtime lease but not generation equality.
        """
        return self._apply_terminal(activation_id, STATUS_SUPERSEDED, outcome, recheck=False)

    # ------------------------------------------------------------- reads

    def get_activation(self, activation_id: str) -> Activation:
        with self._lock:
            row = self._get_row(activation_id)
            return self._row_to_activation(row)

    def find_by_origin(
        self, project_id: str, slot_kind: str, origin_id: str, origin_revision: int
    ) -> Optional[Activation]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM v2_activations WHERE project_id = ? AND slot_kind = ? "
                "AND origin_id = ? AND origin_revision = ?",
                (project_id, slot_kind, origin_id, origin_revision),
            ).fetchone()
            return self._row_to_activation(row) if row is not None else None

    def list_activations(
        self,
        *,
        project_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
    ) -> list[Activation]:
        limit = max(1, min(int(limit), 500))
        query = "SELECT * FROM v2_activations"
        clauses: list[str] = []
        params: list[Any] = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if principal_id is not None:
            clauses.append("principal_id = ?")
            params.append(principal_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at DESC, activation_id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
            return [self._row_to_activation(row) for row in rows]

    def active_counts(self, project_id: str, principal_id: str) -> dict[str, int]:
        placeholders = self._active_status_clause()
        with self._lock:
            project_count = self._conn.execute(
                f"SELECT count(*) FROM v2_activations WHERE project_id = ? "
                f"AND status IN ({placeholders})",
                [project_id, *self._active_statuses()],
            ).fetchone()[0]
            principal_count = self._conn.execute(
                f"SELECT count(*) FROM v2_activations WHERE principal_id = ? "
                f"AND status IN ({placeholders})",
                [principal_id, *self._active_statuses()],
            ).fetchone()[0]
        return {
            "project_active": int(project_count),
            "principal_active": int(principal_count),
            "max_per_project": self._max_per_project,
            "max_per_principal": self._max_per_principal,
        }

    def list_unresolved(self, *, project_id: Optional[str] = None, limit: int = 100) -> list[Activation]:
        """Active (non-terminal) activations — the reconciliation set.

        R3 uses this after startup to observe or manually retire armed/unknown
        prompts; it never resends them.
        """
        placeholders = self._active_status_clause()
        query = (
            f"SELECT * FROM v2_activations WHERE status IN ({placeholders})"
        )
        params: list[Any] = list(self._active_statuses())
        if project_id is not None:
            query += " AND project_id = ?"
            params.append(project_id)
        query += " ORDER BY created_at ASC, activation_id ASC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
            return [self._row_to_activation(row) for row in rows]

    def list_stale_lease(
        self, *, current_generation: Optional[str] = None, limit: int = 100
    ) -> list[Activation]:
        """Non-terminal activations claimed under a *different* lease generation.

        After a restart or lease takeover these are the prior owner's armed or
        unknown prompts. They are surfaced for explicit observation or manual
        retirement — never for automatic resend.
        """
        generation = current_generation if current_generation is not None else self._lease.generation
        placeholders = self._active_status_clause()
        query = (
            f"SELECT * FROM v2_activations WHERE status IN ({placeholders}) "
            "AND lease_generation != ?"
        )
        params: list[Any] = [*self._active_statuses(), generation]
        query += " ORDER BY created_at ASC, activation_id ASC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
            return [self._row_to_activation(row) for row in rows]
