# ADR-0001 — Local execution with independent inference supersedes remote worker execution

- **Status:** Accepted (2026-12-12), approved by the operator with decisions D1–D9
  and six implementation safeguards (recorded in
  [docs/phase-3b-revised-plan.md](../phase-3b-revised-plan.md) §11.3).
- **Deciders:** operator (nmc220) + implementation agent.
- **Supersedes:** the Phase 3B remote-execution direction of
  [docs/phase-3a-remote-workers.md](../phase-3a-remote-workers.md) (§3–§9, §13 M4–M9).
  Phase 3A remains the historical design record.

## Context

Phase 3A designed, and Phase 3B began implementing, a **remote worker service on
thor128-2**: an SSH-tunneled bridge↔worker protocol (`protocol.py`), a
`RemoteWorkerAdapter` on the bridge side, per-repo bare Git exchange remotes on
thor128 (`remote_repos.py`), and a standalone worker service with its own job
ledger and runner (`worker_service/`). Three of nine milestones were partially
implemented (uncommitted; 144 tests green at the time).

The operator then revised the architecture direction:

> **Agent execution, model inference, and orchestration must be independently
> scalable resources.** For the initial deployment all OpenCode agents execute on
> thor128; thor128-2 provides model inference only through its existing
> llama-swap API; no coding-agent execution service is deployed on thor128-2.

This matches the principle already codified in `docs/architecture.md` §1
(inference host ≠ agent host ≠ coordination host) — the remote-worker direction
had been an experiment against it, not an extension of it.

## Decision

1. **Execution is local.** Every worker is a dedicated `opencode serve` process
   on thor128 with isolated systemd user unit, XDG config/data/state/cache
   directories, credentials, port, session state, health, and per-worker git
   worktree roots. Worker A (:4098, existing) is the template; worker B (:4099)
   is the first addition. Worker C is deferred until the two-worker configuration
   is tested and measured (decision D8).
2. **Inference is independent.** Workers talk directly to their configured
   inference endpoints (Qwen4 on thor128-2 via the existing SSH local-forward
   tunnel `127.0.0.1:8082 → thor128-2:8081`). The bridge never proxies, routes,
   or performs inference. Multiple workers may share one inference backend;
   sharing is declared explicitly via inference groups with a scheduler-enforced
   aggregate job cap (initial value 2, experimental — decisions D4/D5).
3. **One server process per worker** (not one server with multiplexed sessions),
   justified by measured overhead (≈556 MB RSS per idle worker server vs 47 GB
   available) against the isolation requirement: separate config surface,
   crash/OOM domain, health reporting, credentials, and restart behavior.
   OpenCode 1.18.27 *does* support per-session model selection (`POST /session`
   `model`, `POST /api/session/{id}/model`, per-message `model`; verified via
   `GET /doc`), so the shared-server alternative is technically feasible — it is
   rejected on isolation grounds, not capability grounds.
4. **Remote-execution material is parked, not deleted.** The protocol module,
   remote adapter, repo dispatcher, worker-service skeleton, and their tests move
   to `parked/phase-3b-remote/` (git-ignored) with a recovery README and a
   full-changes patch, plus a backup tarball **outside the repository** so no
   normal cleanup operation can be the loss path (decision D1). A future
   distributed-execution phase can reinstate them through the same adapter seam
   without redesigning orchestration or inference.
5. **Configuration ownership is explicit.** Each setting has exactly one
   authoritative home (see revised plan §6); registry mirrors exist only as
   expected values, verified against the live OpenCode API
   (`GET /config/providers`, verified live on 1.18.27) and against per-job
   assistant-message `info.model` (verified schema) — never by a generated
   config file, which would invert ownership.

## Consequences

**Positive**

- No network protocol, Git exchange lifecycle, or worker-transport security to
  build or secure in this phase; the proven Phase 2B worker pattern scales to N
  workers by addition (new unit + registry entry), never by redesign.
- Inference capacity becomes an explicit, bounded scheduling concept separate
  from worker concurrency (plan §5), with saturation producing controlled
  backpressure (QUEUED + event-driven dispatch sweeps) instead of crashes or
  duplicate execution.
- The working deployment (worker A, primary :4097, llama-swap on thor128-2) is
  provably untouched: before/after configuration snapshots are captured around
  the worker-B deployment (safeguard 3).

**Negative / accepted costs**

- Cross-machine agent execution is deferred; the parked code must be completed
  (its `worker_service/service.py` imports a missing `.server` module) before
  any reuse.
- One server process per worker costs ≈556 MB RSS each (measured idle);
  load-time memory is to be measured in the R6 performance comparison.
- The inference tunnel remains a bare `ssh -NT -L` process with keepalives but
  no restart mechanism; hardening is deferred (decision D6) and its dependency
  is documented as an operational assumption.

## Verified facts backing this ADR

| Fact | How verified |
|---|---|
| OpenCode 1.18.27 installed; worker A live on :4098 | `opencode --version`; `ss -tlnp`; systemd unit active |
| Per-session/per-message model selection exists in the API | `GET /doc` OpenAPI spec: `POST /session` body `model`; `POST /api/session/{id}/model` `{model: ModelRef}`; `ModelRef = {id, providerID, variant?}` |
| Assistant messages carry `model` and `tokens` | `/doc` schema `SessionMessageAssistant`: `model {id, providerID, variant}`, `tokens {input, output, reasoning, cache}` |
| `GET /config/providers` returns provider `options.baseURL` + per-model `limit` | Live HTTP 200 against :4098 with real Provider objects |
| llama-swap v255 on thor128-2 exposes Prometheus `/metrics` (GPU util/memory, CPU, load) through the tunnel | `GET http://127.0.0.1:8082/metrics`; `llama-swap --version` via read-only SSH |
| llama-swap exposes **no** token-throughput metrics; `/props` is not routed | `/metrics` series inventory; `GET /props` → `{"src":"llama-swap","error":...}` |
| Worker server idle RSS ≈ 556 MB; host 47 GB available | `ps -o rss`; `free -g` |
| Inference tunnel is a bare `ssh -NT -L 127.0.0.1:8082:127.0.0.1:8081 nmc220@thor128-2` (since Dec 11), no supervisor | `ps aux` |
| Ports 4099/4100/4101 free | `ss -tln` |

## References

- Revised plan (approved, with decisions D1–D9 and safeguards):
  [docs/phase-3b-revised-plan.md](../phase-3b-revised-plan.md)
- Historical remote-execution design: [docs/phase-3a-remote-workers.md](../phase-3a-remote-workers.md)
- Parked material + recovery procedure: `parked/phase-3b-remote/README.md`
- Architecture invariants: [docs/architecture.md](../architecture.md) §1