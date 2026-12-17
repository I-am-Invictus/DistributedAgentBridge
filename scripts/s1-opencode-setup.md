# Confined OpenCode trial

This extends, but does not replace, the offline S1 profile in
[`docs/v2-s1-secure-execution.md`](../docs/v2-s1-secure-execution.md). Operator
instructions below are for an approved disposable host, not a deployment step
performed by this change. Use Linux/systemd with cgroups, Python 3, Git, Bash,
and `/usr/lib/systemd/systemd-socket-proxyd`. Use the reviewed standalone
OpenCode 1.18.27 binary matching the host's ABI. Recheck the stub test before
changing the CLI version; its JSON events are part of this transport.

## Operator setup

1. Provision the baseline jailed root as in the offline S1 setup. Ensure the
   installed broker, runner, jail root, executables, proxy code, and config are
   all root-owned and non-writable by the runtime and jail. For a new root,
   create the offline setup's `/lib` and `/bin` links and any dynamic-loader
   link required by the host ABI (e.g. `/lib64` on x86-64). Never replace a
   deployed broker or repurpose persistent candidate state for this test.
2. From the trial worktree, install the artifacts:

```sh
sudo install -d -o root -g root -m 0755 /opt/dab-s1/inference
sudo install -o root -g root -m 0755 scripts/s1-exec-broker.py /opt/dab-s1/broker
sudo install -o root -g root -m 0644 scripts/s1-exec-runner.py /opt/dab-s1/root/runner.py
sudo install -o root -g root -m 0755 /home/nmc220/.opencode/bin/opencode /opt/dab-s1/opencode
sudo install -o root -g root -m 0644 scripts/s1-inference-proxy.py /opt/dab-s1/inference-proxy.py
sudo install -o root -g root -m 0644 scripts/dab-s1-inference@.socket scripts/dab-s1-inference@.service /etc/systemd/system/
```

3. For each enabled route, create `/opt/dab-s1/inference/a.json` or `b.json`,
   root-owned `0644`. Example: `{"port": 8080, "models": ["local-coder"]}`.
   The backend must listen on host `127.0.0.1` at that port and implement
   `POST /v1/chat/completions` with OpenAI-compatible SSE and, for Workers,
   tool calls. Each alias is the exact model ID forwarded to that backend.
   No auth is forwarded; use a dedicated loopback-only inference listener
   (or operator-controlled inference frontend), not a paid or general-purpose
   forwarding endpoint. Other host users who can connect to the backend's
   loopback port are outside this proxy's access control. Keep unused routes
   unconfigured and their sockets stopped.
4. Create the socket directory under `/run` with root ownership and mode
   `0700`, or verify that mode and ownership if it already exists. For reboot
   persistence, provision `/etc/tmpfiles.d/dab-s1-inference.conf` with the line
   `d /run/dab-s1-inference 0700 root root -`; the shipped socket unit also
   creates a missing directory with mode `0700`. Start only enabled sockets:

```sh
sudo install -d -o root -g root -m 0700 /run/dab-s1-inference
sudo systemctl daemon-reload
sudo systemctl start dab-s1-inference@a.socket
```

The socket's `0666` mode admits arbitrary transient DynamicUser UIDs once the
socket inode is mounted in the jail; `0700` on the host parent prevents ordinary
host users from reaching it. Do not mount its parent or any host network
namespace. Route config is read on service start; restart the relevant
`dab-s1-inference@a.service` (or `@b.service`) to apply updates to a running
instance. Give the runtime its existing fixed-broker sudo grant, updated for
the new verb and enumerated route argument if the grant matches argv. Do not
grant general `sudo`, `systemd-run` or service-manager access.

## Python runtime contract

- Invoke `/usr/bin/sudo -n /opt/dab-s1/broker opencode <id> <a|b>` with one
  UTF-8 JSON object on stdin and EOF. The ID is exactly 32 lowercase hex digits.
  Send `revision` (40 lowercase hex), `instruction` (nonblank, up to 64 KiB
  UTF-8), `role` (`worker`, `chief_engineer`, `engineering_manager`), `model`
  (route-allowlisted alias), and `route` (must match argv). A Worker also sends
  `pack` (strict base64 of a Git pack of at most 16 MiB). Nonworkers send no
  pack or repo; use a separate ID per execution and never a candidate ID for a
  nonworker. No caller-supplied `argv`, paths, URLs, or credentials. Input is
  capped at 24 MiB including JSON encoding.
- Zero exit status returns only UTF-8 final assistant text, without a framing
  newline. Reject nonzero exit status; missing, unfinished, or oversized final
  text is an error rather than a truncated response. Budget up to 24,000 bytes
  for 6,000 Unicode characters. The CLI is capped at 175 s and the transient
  service at 180 s plus up to 2 s stop; allow systemd start/stop margin (e.g.
  190 s runtime-side). Use `stop-worker <id>` to cancel any OpenCode role.
- A Worker starts at the exact detached base and must explicitly `git commit`
  in its private checkout, then report the resulting candidate SHA. No
  synthetic commit or snapshot is made. After completion, `export <id>` with
  `{"revision":"<candidate SHA>","base":"<base SHA>"}` returns the existing
  binary candidate pack. Apply the same trusted quarantine and validation as
  the offline flow. Treat the assistant text and claimed SHA as untrusted.
- Existing `worker`, `verify`, `export`, `stop-worker` and `stop-verify` keep
  their two-argument syntax and offline profile.

## Isolation and checks

The OpenCode unit keeps `PrivateNetwork=yes`; only it adds `AF_INET` for its
private loopback. The selected filesystem Unix socket is the only inference
egress. The host proxy is unprivileged. It reconstructs one HTTP POST to the
fixed loopback backend, enforces the model allowlist, rejects other paths,
redirects, attachments and arbitrary top-level backend options, and never
forwards caller headers. Proxy bounds per route: four concurrent requests,
2 MiB request, 8 MiB response, 4,096 generated tokens per request, and 120 s
wall time per request. These are not inference accounting or spend quotas.
Use the baseline S1 recommendation for a bounded state volume and explicit
candidate retention. The new jail caps memory at 1 GiB, tasks at 96, CPU at
one core, and files at 32 MiB. OpenCode uses ephemeral session data, one
configured local provider, no external plugins/updates or model catalog fetch,
and no tools for nonworkers. Worker tool permissions supplement, not replace,
the OS jail. Remote inference and paid fallback are not implemented.

```sh
python3 -B scripts/s1-test-opencode.py -v
DAB_TEST_OPENCODE=/home/nmc220/.opencode/bin/opencode python3 -B scripts/s1-test-opencode.py -v
systemd-analyze verify scripts/dab-s1-inference@.socket scripts/dab-s1-inference@.service
```

The opt-in test launches the real CLI only against a scripted localhost SSE
backend; it does not start systemd units, install artifacts, contact a model,
or verify the actual host/jail mount and network boundary. Before a real trial,
repeat with a scripted backend under the installed broker; verify route
separation, host socket directory permissions, blocked host connectivity,
offline verb isolation, cancellation, and candidate export on that host.

## Cost-first disposition

| Principle | Transport scope and evidence |
| --- | --- |
| 1. Deterministic work | Offline profiles stay unchanged; contract tests check they have no inference socket. |
| 2. Local-first | The scripted CLI test exercises the loopback inference transport; live model suitability is untested. |
| 3. Authorized external use | External invocation is not implemented. The host proxy uses only a fixed, operator-configured local port. |
| 4. Independent of credentials | No credentials are needed for either the stub or the offline S1 regression tests. |
| 5. No default paid use | No paid provider or fallback is configured. The operator must not point a local route at a paid frontend. |
| 6. Event-driven activation | Runtime responsibility; not changed or verified by this slice. |
| 7. Batching | Runtime responsibility; not changed or verified by this slice. |
| 8. Compact context | The runner bounds the instruction and the proxy bounds each request; runtime context selection is out of scope. |
| 9. Duplicate prevention | Runtime journal and dispatch policy remain out of scope. |
| 10. Interchangeable providers | Routes and model IDs are operator data; OpenAI-compatible SSE is the required backend interface. |
| 11. Lowest-cost routing | The transport honors the explicit route; model selection policy is out of scope. |
| 12. Usage accounting | Not implemented by this text-only transport. |
| 13. Budget enforcement | Per-request bounds are implemented; cumulative budgets are out of scope. |
| 14. No expensive fallback | The broker mounts one route and the CLI enables one provider; no fallback route is implemented. |
| 15. Verification quality | The scripted CLI test exercises a real Git commit and exact candidate export; real-model output quality and OS isolation still need acceptance tests. |
