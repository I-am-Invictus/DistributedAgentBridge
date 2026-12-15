# Telemetry Capability Matrix

| Capability | Authoritative source | Interface | Current state | Limitation |
|---|---|---|---|---|
| Job lifecycle/history | Runtime job store | `job_list` | Implemented, awaiting runtime restart | Older daemon rejects operation |
| Job/task/worker correlation | Job rows and task attempts | `job_list` | Implemented | Pre-task jobs have no task ID |
| Execution snapshot | Runtime events and job records | `telemetry_snapshot` | Implemented, awaiting runtime restart | Detailed tool/session fields remain unknown |
| OpenCode session identity | Adapter session map | Not yet published | Unknown | Requires structured adapter publisher |
| Tool starts/completions | OpenCode message/event interface | Not yet published | Unknown | No reliable live event stream in current server |
| Source/worktree progress | Worker worktree | Not exposed remotely | Unknown | Requires bounded worker-published summary |
| Inference throughput | Inference endpoint | Not exposed by runtime | Aggregate only | Never attributed without request/session correlation |
| Host CPU/memory/GPU | Host OS/NVIDIA collector | None | Unavailable | Collector requires separate approval/deployment |
| Stall warnings | Deterministic dashboard classifier | Snapshot data | Fixture-tested | Live evidence is incomplete until publisher activation |

Unavailable values remain explicit. The dashboard never reads the runtime
database directly, invokes inference, retrieves unrestricted logs, or treats
aggregate counters as per-worker measurements.
