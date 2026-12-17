# V2 S1 secure execution development slice

**PARTIAL: the offline secure vertical slice passed on thor128. This is not a production readiness or deployment approval.** The remote recovery baseline was `3a6064eca7e8dfe246cfc6c702baab26d48e5a7f`, containing `3e4f4e6`. The original checkout and dashboard branch were left alone. No model, production service, credential, database, or EngineeringSandbox trial was touched.

## Execution boundary

`scripts/s1-exec-broker.py` uses the system manager, rather than the user manager, to start fixed `DynamicUser` transient units. The privileged interface accepts only a verb and a 32-digit hexadecimal identity. It does not accept a host path, command argument, service name, systemd property, or environment variable from its caller. Command data crosses stdin to `scripts/s1-exec-runner.py`, which parses it **inside** the already-confined process. Do not install this interface as a generic `sudo systemd-run` permission. A production account must be dedicated and may have only the fixed root-owned broker as a sudo command; it must not have blanket sudo. The disposable test used the machine owner's existing operator access and did not install a sudoers rule.

Both profiles use the fixed root `/opt/dab-s1/root`, read-only host `/usr/bin` and `/usr/lib`, a private `/tmp` (128 MiB), private devices and `/dev/shm` (16 MiB), restricted `/proc`, no new privileges or ambient capabilities, namespace and syscall restrictions, and a private network namespace with only `AF_UNIX`. There is no host home, `/run`, repository, credential file, or runtime service socket bind. The runner supplies only `HOME`, `PATH`, `LANG`, `TMPDIR`, the three per-unit XDG paths and explicit Git safety variables to commands. Worker and verification processes get distinct unit identities; a DynamicUser UID can be recycled after a unit exits. Runtime limits: 512 MiB RAM, no swap, 48 tasks, 100% CPU quota, 32 MiB per file, 20 seconds unit runtime plus a bounded stop, and bounded transport. S1 deliberately has **no inference TCP route**, including loopback or thor128-2. Do not weaken this profile to connect OpenCode.

## Candidate and delivery

- `organization_live.py::_dispatch_secure_worker` derives the repository, authorized target tip, file scope, activation and responsibility revision from trusted runtime rows. It uses the existing activation ledger and durable send intent. `secure_execution.py::_journal` stores the full assignment manifest. The activation-derived identity determines `/var/lib/dab-s1/<id>/repo` inside the unit and `/var/lib/private/dab-s1/<id>/repo` on the host. The runtime never traverses that tree. A changed responsibility gets a new activation and independent state. Historical linked-worktree records are untouched.
- The runner initializes without templates and indexes a bounded trusted base pack into independent metadata. It has its own refs, config, files and objects, and no host hardlinks, alternates, submodule initialization or interactive OpenCode state. The Worker can write its private repo; file scope is enforced on what can leave quarantine, not on every write inside the sandbox.
- `organization_agent_actions.py::_check_git` binds the bounded submission envelope to the saved Worker output, current principal, responsibility, activation, project repo identity, exact authorized base and current scope. `SecureExecution.transfer` launches an export in the same private execution environment. The importer reads only its broker pipe or its own persisted bytes, never a Worker-supplied path. The limit is 16 MiB. Trusted Git commands use a clean environment, no templates, hooks, global/system config, external protocol or filesystem monitor. The authoritative repository needs a minimal local config; secure `VerifiedGit` rejects unsupported keys. Git processing uses address-space, CPU, per-file/output and wall-clock bounds.
- The quarantine starts from fresh bare metadata, checks pack integrity and connectivity with `index-pack --strict` and `fsck --strict`, and uses existing `VerifiedGit` exact ancestry and raw path/mode checks. Only repacked objects reachable from the exact single-parent candidate and not from base reach the authoritative repository. A private `refs/agent-bridge/candidates/<transfer-id>` ref keeps the object available. No candidate import updates delivery refs. The journal records the pack hash, byte count, imported pack hash, candidate and exact binding.
- The existing action processor records the submission and receipt. A final activation check executes inside the lifecycle write transaction; direct secure-mode `submit_deliverable` without that runtime guard is rejected. Manager and Chief review, integration intent, lease fencing, marker and compare-and-swap landing remain existing lifecycle operations. The fixture stops at Product Owner readiness, not acceptance.

## Verification and recovery

`Organization._run_integration_locked` and `Organization.verify_milestone` both use `VerifiedGit`'s confined executor in secure mode. The runner receives an exact revision pack and checks out a disposable repository in its private `/tmp`. Only zero terminal status with no executor failure or cancellation produces passing evidence. Milestone verification checks the operator-configured command, exact approved package, integration markers and exact delivery tip; evidence binds command hash, execution ID, output and exit code. The secure integration merge is reproducible from its inputs for verifier journal lookup. The legacy V2 path is not classified as secure.

`storage.py` schema 16 adds only `v2_secure_execution_policy`. Once a database binds this backend and quarantine root, removing the config or retargeting the journal fails at startup. No existing data is rewritten. Use the example in `config/s1-secure-execution.example.yaml`; the fixed OS profile and limits live in the broker, not in model-visible configuration.

Journal writes use atomic rename and fsync. Candidate data saved before a submission can be replayed deterministically; it does not prompt or run the Worker again. The actual OS slice injects an interruption after authoritative object import, reopens the embedded runtime, reuses the pack, and applies the existing action once. A persisted verification result can be replayed; a durable start without a terminal result remains unresolved and will not automatically launch a second command for the same execution binding. An old daemon lease generation cannot apply a stale action. This slice does not implement explicit operator adoption of a stale daemon's artifacts or comprehensive reconciliation of completed action rows with no receipt.

## Reproduction and evidence

Use a disposable thor128 development environment with systemd, cgroups, Git, util-linux `prlimit`, and passwordless access to the fixed broker. Before the first install, verify that `/opt/dab-s1` is unused. Do not replace an existing broker or production mount:

```sh
sudo install -d -m 0755 /opt/dab-s1/root/{usr,tmp,etc,dev,proc,var/lib}
sudo ln -s usr/lib /opt/dab-s1/root/lib
sudo ln -s usr/bin /opt/dab-s1/root/bin
sudo install -m 0755 scripts/s1-exec-broker.py /opt/dab-s1/broker
sudo install -m 0644 scripts/s1-exec-runner.py /opt/dab-s1/root/runner.py
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -o addopts=''
DAB_S1_OS=1 .venv/bin/pytest -o addopts='' -v -s tests/test_s1_secure_execution.py
git diff --check
```

Parent and subprocess imports resolved to `src/agent_bridge` in the dedicated worktree. The default suite included process daemons, activation, action, autonomous workflow, VerifiedGit, acceptance, migration and new hermetic cases. Three OS cases are opt-in. Logs are `/tmp/opencode/dab-s1-regression.out` and `/tmp/opencode/dab-s1-os.out` on the development host.

| Run | Collected | Passed | Failed | Skipped | Deselected |
| --- | ---: | ---: | ---: | ---: | ---: |
| Full runtime, OS opt-in off | 765 | 762 | 0 | 3 | 0 |
| Targeted S1, including actual systemd tests | 12 | 12 | 0 | 0 | 0 |

The actual fixture observed Worker UID `64700` and verifier UID `62459`, different from the runtime UID `2002`. The Worker read the exact base, wrote and tested `source.txt`, then committed in its isolated repo. The verifier read the exact delivery checkout, wrote a temporary file and returned exit status 0. Both denied reads and writes to disposable runtime, dashboard and other-role canaries, the simulated interactive session, unrelated repo and host files, runtime database and authoritative refs; a direct Git ref write and IPv4 socket creation were denied. Separate OS cases checked nonzero exit, timeout, cancellation, bounded stdout and actual task-limit exhaustion. Hermetic quarantine cases checked malformed, oversized, incorrect-base, merge, unauthorized-path, symlink and substitution artifacts. The verified OS run printed these exact bindings:

| Evidence | Value |
| --- | --- |
| Authorized base | `e74cd2a3a9baa0cc41c66e423b509db3001aaf0a` |
| Candidate | `6932577e5d02ab8c41fc9931b01a400bb2f8b1a5` |
| Transfer | `7b6aabd3bda66affcdaefd482654934b`, 258 bytes, SHA-256 `bebd9f2774c11b78f1c0aa948a641d12fa2baa214bbb9a41f6ac47954e14f20b` |
| Submission | `sub-fb6cda2333ff4471a92b673958a8c9c9` |
| VerifiedGit | `v2int-805e58b228384f7698efdeb0fbda7850`, merged |
| Delivery | `3f5939e21ea30745838d38c790bcb34c7196604e` |
| Verification | `/usr/bin/python3 -I -c <canary and checkout assertions>`, execution `3271cbfa73a1db6511579eb3c3331bff`, passed, exit 0 |
| Product Owner | `awaiting_operator_acceptance`, no verdict recorded |

## Remaining gates

- The concrete Worker is a deterministic subprocess, not OpenCode. Add and exercise an OpenCode adapter with an operator-owned network allowlist or single-purpose endpoint proxy. Keep inference and runtime communication distinct. Real-model validation, persistent production registration, four-role provisioning, dashboard credential provisioning, combined secure autonomy, and deployment remain deferred.
- Worker state intentionally persists for replay. `scripts/s1-exec-broker.py` bounds each file and unit but does not give candidate state a total byte/inode quota or implement retention. Use a bounded dedicated state volume and add assignment-aware cleanup before enabling untrusted workloads. The verification unit does not persist its checkout. Current OS tests do not exercise cross-candidate access in two concurrently live units.
- `organization_live.py::startup_recovery` retains rather than adopts stale-daemon artifacts; the actual restart fixture uses the embedded runtime, not daemon lease takeover. Add OS-backed fixtures for suspension, responsibility correction, supersession and lease loss during export, and a daemon crash around verifier result persistence. Operator-visible cancellation currently exists at the executor boundary, not as a V2 verification RPC. Milestone checks currently hold the lifecycle transaction while running.
- The first repository profile supports bounded SHA-1 histories and a narrow Git config. Trusted quarantine processing still trusts the installed Git parser. Independently review the sandbox, broker provisioning, resource bounds and Git input handling before integration. Do not register the older shared-UID endpoints as secure.

## Cost-first disposition

Principles 1 (deterministic work), 3 (no automatic external escalation), 4 (independence from external credentials), 5 (no paid calls) and 15 (quality) are verified by the offline slice and regression. Principles 6 (event triggers), 7 (batch decisions), 8 (bounded context) and 9 (duplicate prevention) are verified for the tested activation/action/lifecycle path; those guarantees were not re-established for all daemon failure windows. Principles 2 (local models), 10 (provider interchange), 11 (routing), 12 (model usage accounting), 13 (model spend budgets) and 14 (fallback policy) were not exercised by the offline backend. Existing cost controls were not changed.
