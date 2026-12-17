# S1 production cutover on thor128

**Hold.** This document and the two `deploy/dab-trial-*.service` files are
review artifacts, not installation or start authorization. A syntax check is
not trial acceptance. Perform the staged checks below and obtain explicit
operator approval for the host maintenance window and first start. Leave both
approval markers absent until their respective gates are signed off. No
automatic enablement, restart, fallback, or resumption is part of this trial.

## 0. Baseline and known compatibility gaps

Observed on thor128: the active runtime and dashboard are `systemctl --user`
units running as `nmc220` (2002:2001), listening at `127.0.0.1:4310` and
`192.168.0.115:4390`, respectively. Manager and legacy workers also run as that
UID. The inference and tunnel user units are active, with loopback listeners on
8083 and 8082. No `dab-*` system units were listed, and the exact S1 state path
was not a mountpoint. These checks did not prove reachability, route integrity,
or dispatch quiescence. The proposed dashboard binds only on loopback; decide
the operator access path first (SSH forwarding, or a separately reviewed TLS
frontend). Do not silently re-expose the current HTTP LAN listener.

The snapshot at
`/home/nmc220/.local/share/agent-bridge-backups/pretrial-20261217T194844Z`
has a `0700` root and `0600` metadata. Its notes record successful per-DB
`quick_check` and isolated import/fsck of three bundles. The DB snapshots were
individually consistent but not an atomic pair. No production restore was
tested. External venvs, local Git metadata, and SQLite sidecars/leases were
excluded. Only the notes and file metadata were inspected here; the payload
and manifest were not revalidated. The deploy checkout's source caps runtime
schema at 13; the trial tree caps it at 16. Do not point the old executable at
the migrated DB or attempt a SQL downgrade.

Live configuration names only: the v2 runtime env uses
`AGENT_BRIDGE_RUNTIME_TOKEN`; dashboard base/v2 envs use
`AGENT_BRIDGE_RUNTIME_URL`, `AGENT_BRIDGE_RUNTIME_TOKEN`,
`DASHBOARD_V2_OWNER_TOKEN`, `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD`,
`DASHBOARD_SESSION_SECRET`, `DASHBOARD_MODE`, `DASHBOARD_HOST`,
`DASHBOARD_PORT`, `DASHBOARD_ALLOWED_NETWORKS`, `DASHBOARD_LOG_LEVEL`.
Dashboard unit overrides include `DASHBOARD_OPERATOR_DB`,
`DASHBOARD_V2_PROJECTS`, `DASHBOARD_CHIEF_ENGINEER_PROJECTS`,
`DASHBOARD_BOUND_SESSIONS_ONLY`, `DASHBOARD_AUTHORIZED_WORKTREE_ROOTS`,
`DASHBOARD_REGISTRATION_ROOT`, `DASHBOARD_ADDITIONAL_SESSIONS`, and per-role
URL, credentials file and model keys. Do not import those overrides or either
old environment wholesale. Legacy OpenCode server credentials are not S1
credentials. Do not print effective env values or use tokens on command lines.

## 1. Rehearse the release off production

1. Pin a reviewed, reproducible runtime/broker/runner/proxy/guard release and
   a compatible dashboard build plus dependencies and OpenCode binary. The
   inspected trial worktree contains modifications/untracked code; a HEAD
   identifier alone does not identify the release. Build root-owned venvs
   under `/opt/dab-trial/{runtime,dashboard}/venv`; install packages there,
   without `PYTHONPATH`, editable installs, or dependencies under the login
   user's home. Verify package import paths and hashes.
2. Restore disposable copies of the two DBs and repo bundle before touching
   the host. With separate backup authorization, check
   `sha256sum -c --strict MANIFEST.sha256` from the snapshot root without
   dumping payloads. Verify SQLite integrity, schema, foreign keys, project and
   work identifiers, and Git refs/objects (including `delivery` and `sandbox`).
   Rehearse 13-to-16 on the copy, with inference and brokers fenced. Compare
   durable history and addresses (`repo_path`, integration refs, evidence and
   candidate bindings) before/after. Rehearse both rollback branches below.
3. Prove first start cannot dispatch old work. On the staged copy, inspect
   queued/recoverable legacy work, open integrations, live V2 activations,
   pending exports and unresolved actions. Use supported lifecycle controls to
   drain/fence them and disable activation on all historical projects; preserve
   their records. Empty legacy registry and no manager are required but not a
   complete fence: the daemon does startup recovery and integration polling.
   If any pending operation can execute or its state cannot be reconciled, do
   not start; do not edit status/lease rows or delete evidence to pass this gate.

## 2. Separate identities, credentials and routes

1. Reserve two distinct static system UID:GID pairs with private groups and
   nologin shells (`dab-runtime`, `dab-dashboard`). Record the numeric IDs;
   neither is `nmc220`. No shared supplementary groups, home access grants,
   polkit manager permissions, or general sudo. Provision separate `0700`
   state dirs `/var/lib/dab-trial-runtime` and `/var/lib/dab-trial-dashboard`
   with only the corresponding service owner. Pre-stage copies of the existing
   DBs there, `0600`, never empty DBs. Avoid recursive chown of old trees. Check
   service users cannot read each other's files or the original home state.
2. Use root-owned `/etc/dab-trial`; only root writes service config and approved
   markers there. Put the runtime principal JSON under
   `/etc/dab-trial/runtime-private/` (root:`dab-runtime` `0750` directory,
   `dab-runtime` `0400` regular `principals.json`, no symlinks). The loader
   requires the runtime's effective UID as file owner. The schema is a list
   with entry keys `token`, `principal_id`, `role`, `projects`. Use distinct
   principal IDs and credentials and explicit DB project IDs, no wildcards.
   Bind each Chief, Manager and Worker A/B to the new trial project only;
   keep human owner authority separate. Never issue `runtime_service` as a
   project-scoped reader: its unfiltered activation list is broader.
3. The two mandatory env files are private root-owned `0600` PID-1 inputs,
   not shell scripts. Current runtime CLI requires `AGENT_BRIDGE_RUNTIME_TOKEN`
  even with principal JSON; keep that broad legacy bearer runtime-only, never
   in the dashboard, a shared env file, browser, argv, journal, or jail. A
   private env-file input still puts the secret in the process environment;
   audit same-UID access and child inheritance. Prefer a credential-file API
   where available. A private file does not make a token scoped. The current
   dashboard uses that bearer for generic live RPC and uses
   `DASHBOARD_V2_OWNER_TOKEN` for owner operations. Therefore the current build
   is **not** the dashboard to start:
   require a compatible revision that uses a genuinely read-only, scoped
   credential for the operator views (including any generic read calls),
   enforced and tested at the server or at a non-bypassable trusted boundary.
   Use a separate dashboard-only private token file for that credential; for
   an adapter loading a root-owned env file, keep it limited to approved
   credential and local login/session keys. Do not copy the legacy bearer or
   the old owner token into `dashboard.env`. If a later control UI is approved,
   bind its distinct actor to the trial project and explicitly approved writes;
   no owner token belongs in the read-only profile. Test rejection of writes,
   unauthenticated calls and cross-project reads, and confirm tokens stay out
   of browser responses and journals. A dashboard-side RPC allowlist alone is
   not proof of credential scope.
4. Prepare, but do not activate, the fixed root-owned broker, runner, jail,
   proxy and socket artifacts described in [S1](v2-s1-secure-execution.md) and
   [OpenCode setup](../scripts/s1-opencode-setup.md). Only `dab-runtime` may
   invoke `/usr/bin/sudo -n /opt/dab-s1/broker` with the reviewed fixed verbs
   and validated 32-hex IDs (`opencode <id> <a|b>`; only needed export,
   verification and stop verbs). Validate the precise argv policy with
   `visudo -c` and a disposable positive/negative exercise. No generic sudo,
   `systemd-run`, guard, shell, arbitrary unit, or dashboard broker grant.
   Ensure the bound storage cannot be bypassed by standalone callers or an
   unguarded replacement runtime. Test the final sudo/broker invocation from
   the actual system unit and check it cannot retain or forward API credentials.

| Fixed route | Root-owned config | Loopback backend on thor128 |
| --- | --- | --- |
| `a` | `/opt/dab-s1/inference/a.json` | `127.0.0.1:8083`, dedicated thor128 inference |
| `b` | `/opt/dab-s1/inference/b.json` | `127.0.0.1:8082`, supervised SSH forward to `127.0.0.1:8081` on thor128-2 |

In each JSON set `port` exactly as above and `models` to a one-element list
with the approved backend alias (historical alias `qwen4-35b-a3b`; verify both
against actual listeners, do not assume). Map Worker A to `a`, Worker B to `b`;
explicitly record Chief and Manager routes (rehearsal mapping: Chief `a`,
Manager `b`). No paid, shared gateway or alternate fallback. The trial YAML
uses `workers: []`, no legacy `manager`, `secure_execution.backend:
systemd-s1`, the exact bound `quarantine_root`, `worker_command: [/usr/bin/false]`,
`worker_principals` naming A and B, and `opencode_roles` entries with
`principal_id`, `route`, `model`. Set Worker `worker_slot` to `a`/`b` and
`inference_host` to `thor128`/`thor128-2` for display; these labels do not
enforce routing. Demonstrate each alone and fail-closed when
its route is unavailable; run the installed jail with a scripted backend on a
disposable host before any model canary. Verify deny of direct host network,
other route, unauthorized path/model, and nonbroker local socket access;
check cancellation, export, and no access to the other UID's files. Do not
stop or repoint the existing inference or tunnel as part of cutover.

## 3. Final offline snapshot, bounded volumes and clean sandbox

1. In the authorized window, close mutating ingress and fence retries,
   starts, exports and new broker callers. Drain, stop and fence automatic
   restart of the old dashboard first, then the old runtime. Check the user
   manager, system manager and other clients for all writers, S1 transients,
   queued jobs and broker processes, and ensure 4310/4390 are free. Record old
   unit/enablement state. Leave unrelated worker/inference services alone,
   but block trial access to legacy worker/manager execution endpoints.
2. Make a fresh, jointly quiesced recovery point of both current SQLite DBs
   (original locations from backup notes), configuration, authoritative refs
   and objects, worker state and quarantine together. Preserve SQLite
   sidecars in the forensic capture, and create consolidated verified SQLite
   copies for launch/rollback; do not transplant stale sidecars or leases to
   independently copied DBs. Record hashes, schema versions, key history
   counts, refs and owners; protect the recovery point from both service UIDs.
   Keep the original DBs and original Git repos untouched. Repeat the staged
   migration and history checks with those copies. If the DB already binds
   quarantine to a path, use that exact canonical path; if incompatible with
   a dedicated mount, stop rather than edit `v2_secure_execution_policy`.
3. Follow [bounded storage](v2-s1-bounded-storage.md) for device verification,
   allocated ext4, immutable underlying fallback dirs, offline copy and
   mount acceptance. Use distinct 1 GiB/32,768-inode StateDirectory and
   256 MiB/8,192-inode quarantine volumes; confirm actual device size and live
   inode capacity. State is `/var/lib/private/dab-s1`, never the public
   `/var/lib/dab-s1` view. The unit's quarantine example is
   `/var/lib/dab-trial-quarantine`; if a different path is bound, update the
   fstab target, both runtime mount dependencies for that mount (derive the
   name with `systemd-escape --path --suffix=mount`), guard argv and YAML
   together. Use root-owned non-secret `/etc/dab-trial/storage.conf` with
   `DAB_STATE_UUID`, `DAB_QUARANTINE_UUID`, `DAB_RUNTIME_UID`,
   `DAB_RUNTIME_GID`. Confirm quarantine owner IDs match the runtime unit and
   its `0700` mount root. Run the two unit `ExecStartPre` guards manually as
   root, then verify installed units with final fstab present. Before approving
   production start, prove missing/wrong mount refusal, mount-loss stop,
   immutable fallback, DynamicUser persistence, and independent byte/inode
   exhaustion in a disposable system. DBs, Git objects and logs are not
   covered by these two limits. Record capacity stop thresholds; do not grow
   automatically or delete candidate evidence on ENOSPC.
4. Give the trial a **new project ID and separate canonical repository**,
   e.g. `EngineeringSandbox-S1-<trial-id>` under the runtime state directory.
   Prepare it independently from an approved baseline commit in a verified
   copy of EngineeringSandbox, without alternates, shared writable objects,
   hooks, legacy worktrees, credentials or untracked files. Pin the baseline
   SHA and create only the approved trial refs; verify clean status, target
   refs and Git configuration with the runtime UID and secure Git validator.
   Register only through a supported project workflow, record the returned
   project ID and bind principals to that ID. Rehearse registration and
   binding order without granting broad dashboard authority. Do not rename,
   reset, repoint or remove the old project, refs, histories, evidence or
   project rows. If historical paths are not accessible under the new UID,
   leave their history as data; document which views need a read-only export
   or separately supported path migration. Do not loosen home permissions.

## 4. Controlled start (separate operator authorization)

After the checks above and rollback rehearsal are recorded, install the final
system units (not user units), without `[Install]` or enablement, and reload
the system manager. Recheck old writers/ports, exact mounts, active UID
policy, pinned artifacts, route ownership and expected DB integrity. The
root-owned `/etc/dab-trial/runtime.approved` and `dashboard.approved` markers
are explicit start gates, not evidence by themselves. Give each marker only
after its checks pass; remove it again when re-fencing. `Requisite=` prevents
the dashboard from pulling in a stopped runtime, not from depending on an
unready one. Keep dispatch fenced until runtime readiness and tests pass.

Start the approved route sockets and runtime only with operator authorization.
Verify exact UID, loopback bind, correct DB/schema/lease, ready state, and zero
unexpected activation/dispatch/integration. Start the approved dashboard
separately only after the scoped client is proven; verify correct UID, DB,
loopback access and authorized reads. Keep other projects fenced. Run one
explicitly approved, bounded clean-project canary at a time (A then B); check
route-specific evidence, assignment/candidate containment and guard health.
Record both byte/inode headrooms before and after. Fail closed on any mismatch;
no automatic work, paid fallback or production acceptance is implied.

## 5. Read-only rollback

1. Keep ingress fenced. Remove both markers, stop dashboard then runtime,
   fence broker calls and stop only affected trial sockets/services once
   quiesced. Confirm no writers or systemd jobs remain; keep the old user
   runtime/dashboard stopped and fenced. Preserve current DBs, sidecars,
   quarantine, worker state and Git refs together before reverting any config
   or unmounting. Do not overwrite current data with the pretrial snapshot.
2. If no trial writes occurred, use the verified pre-cutover recovery point
   for inspection. If trial writes may have occurred, preserve and inspect a
   consistent *current* recovery point as well; reconcile durable records and
   candidate refs before any separate resume decision. Keep both recovery
   points. Expose consolidated, checked DB copies on a read-only mount to a
   separate inspection identity (`sqlite3 -readonly` plus `PRAGMA query_only=ON;`
   is defense in depth). Serve only static/redacted exports if a UI is needed;
   no runtime, writable operator dashboard, live SQLite store, dispatch token,
   or inference is needed. Test write denial at the filesystem and API/access
   boundary. The ordinary runtime and dashboard initialize stores and are not
   read-only recovery readers.
3. Leave volumes intact by default. If reversing storage layout is separately
   approved, follow the bounded-storage rollback: ordinary unmount of the two
   exact mounts, verify absence, then remove immutable fallbacks and restore
   the matching trees with metadata intact. Retain the current and prior
   volumes/backups. No restart against unbounded storage or a migrated DB;
   writable restoration has its own compatibility and approval gate.

## Release checklist

Local syntax-only check from the trial checkout, without installing or starting
anything. The two `.mount` files below are deliberately nonfunctional fixtures
for resolving dependencies in the verifier. Never install them; host acceptance
must use the mount units generated from the reviewed fstab.

```sh
systemd-analyze --man=no --recursive-errors=yes verify \
  deploy/dab-trial-runtime.service deploy/dab-trial-dashboard.service \
  scripts/dab-s1-inference@.socket scripts/dab-s1-inference@.service \
  docs/s1-unit-verify/*.mount
```

| Gate still open | What closes it |
| --- | --- |
| Release and identity | Reviewed release/digests and isolated installs; assigned static UID/GIDs, file ACL and broker tests. |
| Scoped dashboard and access | Compatible build with enforced scoped read auth, valid independent private credentials and a reviewed loopback access path. |
| Storage and bind | Known exact DB quarantine binding, reserved device/UUID and inode evidence, immutable fallback/mount-loss/persistence tests, successful host guards. |
| Route and jail | Verified alias and listener/tunnel provenance, installed isolation tests, fixed A/B routing and agreed Chief/Manager choices. |
| Data and rollback | Authorized manifest verification, fresh consistent capture, migration/restore rehearsal, original history retained and read-only rollback demonstrated. |
| Quiescence and sandbox | No pending work that can execute, clean new project with scoped principals, old services and all writers fenced for cutover. |
| Authorization | Operator sign-off on the evidence, maintenance timing, first service starts and the model canaries. |

Cost-first: preflight, migration and rollback are deterministic (1); no paid
fallback (2-5, 14). Dispatch, batching, prompt context, deduplication, provider
selection, accounting and spend budgets (6-13) are unchanged; this document
does not verify their behavior. Preserve history and require verification
evidence before acceptance (15); no production acceptance tests ran here.
