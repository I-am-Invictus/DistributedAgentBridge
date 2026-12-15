# Telemetry Capability Matrix

| Capability | Authoritative source | Interface | Current state | Limitation |
|---|---|---|---|---|
| Job lifecycle/history | Runtime job store | `job_list` | Implemented, awaiting runtime restart | Older daemon rejects operation |
| Job/task/worker correlation | Job rows and task attempts | `job_list` | Implemented | Pre-task jobs have no task ID |
| Execution snapshot | Runtime events and job records | `telemetry_snapshot` | Implemented, awaiting runtime restart | Detailed tool/session fields remain unknown |
| OpenCode session identity | Adapter session map/message title | `telemetry_snapshot` | Implemented, awaiting runtime activation | Historical sessions require API visibility |
| Tool starts/completions | OpenCode message parts | `telemetry_snapshot` | Implemented, awaiting runtime activation | OpenCode exposes bounded polling, not a cursor |
| Source/worktree progress | Registered worktree Git state | `job_list.progress` | Implemented for active local worktrees | Remote paths need collector deployment |
| Inference throughput | llama.cpp/llama-swap Prometheus | `telemetry_snapshot.inference` | Implemented, aggregate | Per-worker attribution only from session tokens |
| Host CPU/memory/GPU | `/proc`, `/sys`, `tegrastats` | `telemetry_snapshot.nodes` | Implemented locally | thor128-2 collector is deployment-gated |
| Stall warnings | Deterministic multi-signal classifier | `telemetry_snapshot.warnings` | Implemented, awaiting runtime activation | Insufficient telemetry remains explicit |

Unavailable values remain explicit. The dashboard never reads the runtime
database directly, invokes inference, retrieves unrestricted logs, or treats
aggregate counters as per-worker measurements.
