# Orchestration: how the primary agent delegates to workers (Phase 2C)

This document is the canonical orchestration guide for the **primary coding
agent** (the OpenCode session a user talks to). It is summarized — more
 tersely — in `AGENTS.md` (repo root) and the global
`~/.config/opencode/AGENTS.md`, both of which point here.

The user interacts with **one** primary agent. Everything below happens
behind the scenes through the `agent-bridge` MCP server; the user never
invokes worker tools manually.

## 1. The tools

| Tool | Returns | Notes |
| --- | --- | --- |
| `worker_list` | workers, availability, active job counts | cheap; call once to pick a worker |
| `worker_start(task, repo_path, worker_id?, metadata?)` | `job_id`, initial `state`, `worker_id` | returns **immediately**; never blocks on execution |
| `worker_status(job_id)` | compact state, timestamps, `error`, `is_terminal`, **`worktree`** (`path`, `branch`, `base`, ...) | no raw logs |
| `worker_result(job_id)` | stored `result` (`summary`, `files_changed`, `tests_executed`, `test_results`, `errors`, `duration_seconds`) or `error`, plus **`worktree`** | fetch **once**, when terminal |
| `worker_cancel(job_id)` | `accepted`, new `state` | cooperative; the worker confirms |

`repo_path` must be a **clean** git repository: the worker gets its own
worktree (branch `agent-bridge/<job_id>`) created from HEAD; a dirty repo
fails the job explicitly before any session starts.

## 2. When to delegate

**Delegate** when all of these hold:

- the task is independently implementable (a worker can finish it without
  asking you questions);
- it isolates into its own worktree (its writable files do not overlap what
  you or another worker are touching);
- research or test work can proceed in parallel with your own;
- the worker can produce a concrete, reviewable result (files + tests).

**Do not delegate**:

- tiny changes where delegation overhead (worktree, session, inference
  round-trips) exceeds the benefit — just do them;
- work that depends heavily on unfinished primary changes;
- multiple tasks that must modify the same files simultaneously;
- tasks where the worker lacks necessary context (you must be able to write
  a self-contained task spec — see §3).

## 3. Task decomposition (before delegating)

1. Understand the requested overall outcome.
2. Identify **independent work packages** (disjoint writable files).
3. Define exact scope and boundaries per worker: which files may be created
   or modified, and what must NOT be touched.
4. Specify the relevant files and interfaces (signatures, styles, existing
   conventions the worker must follow).
5. Specify acceptance criteria (tests to pass, behavior to verify, how the
   worker should self-check).
6. Identify dependencies between packages; sequence what cannot be parallel.
7. Never assign overlapping writable files to two workers — conflicts are
   resolvable but wasteful.

The task text you pass to `worker_start` must contain all of the above; the
worker sees nothing else.

## 4. Worker execution

1. Call `worker_start`; **record the `job_id`**.
2. Continue your own independent work immediately — the submission is async.
3. Retrieve results only when needed: poll `worker_status` **sparingly**
   (e.g. every 20–60 s, or after a natural checkpoint). Never poll in a tight
   loop; never stream or copy worker conversations into your context.
4. Do not start a redundant worker for the same task; check your recorded
   job ids first.
5. `worker_cancel(job_id)` when the work is no longer useful. Cancellation is
   cooperative: `CANCEL_REQUESTED` → the worker confirms → `CANCELLED`. The
   worktree is preserved either way.

Token-efficiency contract: progress is never forwarded to you continuously;
the conversation log stays in the worker's OpenCode session; you receive only
compact status, then one concise result.

## 5. Result review (every completed worker)

1. `worker_result(job_id)` — read `summary`, `files_changed`, `error`.
2. Inspect the `worktree` block: `path`, `branch`, `base` (the commit the
   worktree was created from).
3. Inspect the actual changes:
   ```bash
   git -C <worktree.path> log --oneline <worktree.base>..<worktree.branch>
   git -C <worktree.path> diff <worktree.base>..<worktree.branch> --stat
   git -C <worktree.path> diff <worktree.base>..<worktree.branch>
   ```
4. Verify the changes are **in the assigned scope** (`files_changed` ⊆ the
   files you authorized; anything else is a scope violation — investigate
   before integrating).
5. Run the relevant tests **yourself** in the worktree:
   ```bash
   cd <worktree.path> && <project test command>
   ```
   A worker's claim that tests passed is **not evidence**.
6. Check for conflicts with your own concurrent work
   (`git -C <repo> merge-tree` or simply attempt the merge and inspect).
7. Decide: **integrate**, **request revisions** (re-delegate with corrected
   task text), or **reject** (leave the worktree/branch in place; nothing is
   auto-applied).

## 6. Integration (explicit, git-native, controlled)

The bridge never merges, pushes, or deletes anything. Integration is your
job, after review:

```bash
# If the worker left its changes uncommitted in the worktree (common — an
# OpenCode session edits files but does not always commit), commit the
# *reviewed* files yourself on the worker's branch first:
git -C <worktree.path> add -- <reviewed files>
git -C <worktree.path> commit -m "reviewed <job_id> work"

# from the primary checkout (clean tree!):
git -C <repo> status                      # must be clean or committed first
git -C <repo> merge --no-ff <worktree.branch> -m "integrate <job_id>: <summary>"
# or cherry-pick selected commits:
git -C <repo> cherry-pick <sha>...
```

After merging, re-run the full test suite in the primary checkout — the
combined project must pass, not just the worker's part.

**Never**: force-reset the primary branch; overwrite uncommitted user
changes; push to a remote automatically; merge unreviewed worker changes;
delete a worker's worktree or branch before the result has been reviewed.

Cleanup (only after review/integration):

```bash
# remove the worktree (the branch is preserved by the bridge):
git -C <repo> worktree remove <worktree.path>
# optionally delete the branch once its commits are safely merged:
git -C <repo> branch -d <worktree.branch>
```

The bridge's `worktrees` table (in its SQLite DB) records every mapping:
`sqlite3 <db> "SELECT job_id, branch, path, base, removed_at FROM worktrees;"`

## 7. Failure and conflict handling

| Situation | What happens | What you do |
| --- | --- | --- |
| Worker task fails (model/API error) | job `FAILED` with the assistant's typed error | read `worker_result(job_id).error`; fix the task spec and re-delegate, or do it yourself |
| Worker server unreachable at submit | `worker_start` raises a tool error; job stays `QUEUED` (auto-pick) or the dispatch fails explicitly | check `worker_list`; retry later or use another worker |
| Server dies mid-job | job `FAILED` ("opencode connection error: ..."); never silently completed | explain to the user; re-submit once the server is back (`systemctl --user restart agent-bridge-opencode-worker`) |
| Cancellation | `CANCEL_REQUESTED` → worker aborts → `CANCELLED`; worktree preserved | review/clean up the worktree as desired |
| You finish before the worker | worker completes independently; its branch is simply behind/ahead | merge normally; resolve conflicts explicitly (§8) |
| Merge conflict | git stops; nothing is lost (both sides' commits exist) | resolve per §8; never `--ours`/`--theirs` blindly |
| Worker wrote unexpected files | visible in `files_changed` + `git diff` | scope violation: reject or integrate selectively; do not merge blindly |
| Worker claims success but tests fail | `worker_result` may look fine | **your own test run in the worktree is the gate** (§5.5); reject on failure |
| You lose MCP access (bridge died) | tool calls fail; jobs keep running or fail explicitly per the bridge's recovery | explain to the user; the bridge restarts with your next session and reconciles orphans automatically |
| Your session restarts while workers run | the bridge process ends with the session; jobs remain `RUNNING` in SQLite; a new bridge reconciles (aborts orphaned sessions) and fails them explicitly ("interrupted by server restart; work lost") | on reconnect, `worker_status` each recorded job id; re-delegate what was lost; worktrees/branches are preserved for inspection |

**Nothing is ever silently discarded**: every failure path leaves an
explicit job error, and worktrees/branches survive until you remove them.

## 8. Conflict resolution (example)

When both you and a worker appended to the same file:

```bash
git -C <repo> merge <worktree.branch>       # stops with conflicts
# inspect both sides:
git -C <repo> diff                          # conflict markers
git -C <repo> show :2:<file>                # ours (primary)
git -C <repo> show :3:<file>                # theirs (worker)
# edit the file to keep BOTH sides' intent, then:
git -C <repo> add <file>
git -C <repo> commit                        # completes the merge
# verify:
<project test command>
```

If resolution is not tractable, `git merge --abort` returns to a clean
state; the worker's commits still exist on its branch — re-delegate with
tighter scope instead.

## 9. Manual recovery and inspection

```bash
# worker server health / lifecycle
systemctl --user status agent-bridge-opencode-worker
systemctl --user restart agent-bridge-opencode-worker
journalctl --user -u agent-bridge-opencode-worker -n 100

# bridge database (jobs, logs, worktrees)
sqlite3 data/agent_bridge.db "SELECT job_id, state, worker_id, error FROM jobs ORDER BY created_at DESC LIMIT 20;"
sqlite3 data/agent_bridge.db "SELECT ts, level, message FROM job_logs WHERE job_id='<id>' ORDER BY id;"

# a job's OpenCode session (title convention: agent-bridge <job_id>)
#   see docs/opencode-adapter.md §4 for authenticated inspection commands

# stale recovery lease (pathological fallback only: lease v2 takes over
# dead-pid and stale-heartbeat owners automatically at the next startup;
# manual removal is for corrupt or foreign lease files):
#   verify no bridge process is alive, then remove the lease:
kill -0 <pid>; rm data/agent_bridge.db.lease
```

The lease (`<db>.lease`) exists so that a second bridge process never
aborts jobs a *live* bridge is actively watching. It carries a `lease_id`,
the owner pid, and a heartbeat timestamp (10 s refresh, 60 s TTL): dead-pid
and stale-heartbeat leases are taken over automatically at the next
startup, and a taken-over owner fences itself from dispatching.

## 10. Verifying all of this

- Hermetic suite: `.venv/bin/pytest` (no real servers).
- Real single-job E2E: `.venv/bin/python scripts/e2e_opencode_real.py`.
- Real concurrency/failure E2E (this phase):
  `.venv/bin/python scripts/e2e_concurrent_real.py` — runs the full
  delegate → parallel primary work → review → integrate loop plus the
  failure scenarios above, in disposable `/tmp` repos against the live
  worker server.