# Phase 3B Results — Two-Worker Pool: Integration Tests and Performance Comparison

**Date of measurement:** 2026-12-12/13 (run artifacts timestamped in UTC).
**Authoritative artifact:** `/tmp/agent-bridge-e2e-pool/20261213-060002/results.json`
(final full run), with per-scenario SQLite databases, bridge logs, and worktrees
preserved under the same run directory. Harness: `scripts/e2e_pool_real.py`
(R6), plan: `docs/phase-3b-revised-plan.md`.

Every number in this document traces to `results.json`, a captured job database
row, or a captured bridge log line. Derived values are labeled as such.
Unavailable measurements are labeled, never estimated.

---

## 1. Executive summary

- **Phase 3B outcome:** the two-worker pool is functionally complete and
  demonstrated end-to-end against live Qwen4 inference. All ten default
  scenarios (t2, t5, t6, t7, t8, t9a, t9b, t10, t12, perf) passed in the final
  run `20261213-060002`; the hermetic suite (186 tests, including the
  T4-only coverage) passes as of this writing.
- **Two-worker integration:** both workers execute jobs concurrently (t2,
  observed `max_running = 2`), respect per-worker caps (t5), the shared
  inference-group cap (t6), and produce backpressure under saturation (t7)
  without crashes, duplicate sessions, or cap violations. Cancellation
  (t8), worker-restart (t9a), bridge-restart (t9b), unreachable-endpoint
  (t10), and worktree isolation with explicit merge (t12) all behave as
  specified.
- **Performance conclusion (measured, honest):** two workers sharing the Qwen4
  backend delivered **0.71x the baseline throughput** (66.77 vs 94.61 jobs/hour
  over 2 reps each) and **134.9% higher mean per-job run time** (88.1 s vs
  37.5 s). The second worker did **not** improve throughput; it increased
  contention on an inference-bound backend. This is reported as-is per
  safeguard 5.
- **Architectural findings:**
  1. Job concurrency and inference-request concurrency are distinct quantities;
     the backend serializes inference requests (harness note: Qwen4 runs with
     `--parallel 1`), so adding workers cannot add inference parallelism.
  2. The capacity model (per-worker caps + inference-group cap + QUEUED +
     event-driven sweeps) enforced every limit tested, including under
     saturation and across restarts.
  3. Isolation (separate servers, credentials, worktree roots) held: disjoint
     diffs, one session per job, no cross-contamination, explicit merge works.

---

## 2. Environment and topology

| Component | Detail | Source |
|---|---|---|
| thor128 (execution host) | Agent Bridge (SQLite, scheduler, JobManager, WorktreeManager) + OpenCode workers | plan §2/§3 |
| Worker A | `thor128-opencode-qwen4`, `opencode serve` 1.18.27 at `http://127.0.0.1:4098`, unit `agent-bridge-opencode-worker.service` | harness constants; `config/workers.yaml` |
| Worker B | `thor128-opencode-qwen4-b`, `opencode serve` 1.18.27 at `http://127.0.0.1:4099`, unit `agent-bridge-opencode-worker2.service` | harness constants; `config/workers.yaml` |
| thor128-2 (inference only) | llama-swap v255 :8081, Qwen4-35B-A3B loaded; no OpenCode, no bridge, unchanged | plan §2/§3 |
| Inference path | SSH local-forward tunnel `127.0.0.1:8082 → thor128-2:8081`; workers use `http://127.0.0.1:8082/v1`; bridge never sees inference traffic | harness `_worker()`; plan §3 |
| Model (actual, per job) | `thor2/qwen4-35b-a3b` — verified via per-job `model_used` telemetry on every perf job and on both t2 jobs | job DB `result` fields |
| Inference group | `qwen4-thor128-2`, `max_concurrent_jobs: 2` (experimental limit, decision D5 — not proven backend capacity) | `config/workers.yaml`; harness `GROUP` |
| Per-worker caps (E2E registries) | A: 1, B: 1 in paired scenarios; group cap 2 | harness `setup_ab`/`setup_a_only` |
| Primary OpenCode :4097 | Untouched throughout (harness never targets it; postflight asserts worker A MainPID unchanged) | harness docstring; `postflight()` |

**Backend parallelism constraint:** the harness note recorded in `results.json`
states the Qwen4 backend runs with `--parallel 1`, so inference requests
serialize regardless of job concurrency. The llama-swap configuration itself
was not captured in the run artifacts; this constraint is reported as recorded
by the harness, not independently re-verified here.

---

## 3. Integration-test results

Final run: `20261213-060002` (UTC run-directory name; scenario activity
01:00–01:26 local). Every scenario below returned a result record with no
`error` key, i.e. the harness recorded a pass.

### T2 — concurrent workers (PASS)

- Jobs: `job-23e06885327d` (worker A) and `job-66334bcb778c` (worker B), both
  COMPLETED; `max_running = 2` observed (results.json `t2`).
- Both jobs wrote only to their own per-worker worktree roots; the primary repo
  stayed clean (scenario assertion).

### T3 — both workers use the same inference endpoint (PASS, verified within T2)

- Per-job telemetry from the job databases: both t2 jobs report
  `model_used = thor2/qwen4-35b-a3b` with output tokens (A: 468 output /
  38,635 input; B: 395 output / 28,719 input). The scenario asserts
  `model_used` and `output_tokens` for both jobs.
- Both workers are tagged to group `qwen4-thor128-2` with endpoint
  `http://127.0.0.1:8082/v1`.

### T4 — different inference configurations (hermetic only, by decision D7)

- Deliberately not run against real workers. Covered hermetically by
  `tests/test_verify_config.py`, `tests/test_pool.py`,
  `tests/test_result_telemetry.py` (harness docstring). Full hermetic suite:
  **186 passed** (re-run 2026-12-13 during documentation preparation).

### T5 — worker-level concurrency cap (PASS)

- Two jobs pinned to capped worker A: `job-32367064c1bc`, `job-affd1250bcaa`.
- Second job QUEUED at submit; bridge log line captured:
  `job-affd1250bcaa: worker thor128-opencode-qwen4 at its concurrency cap (1); job stays queued`.
- Both COMPLETED; `max_running = 1`; queue wait for job2 = **21.74 s**
  (results.json `t5.queue_wait` = 21.741929054260254). Each job got exactly
  one session on A (no double dispatch by the sweep).

### T6 — shared inference group cap (PASS)

- Three jobs (caps of 2 per worker leave headroom, so the group cap is the only
  binding constraint): `job-d4d09f033532` (A), `job-c3156defadda` (B),
  `job-ae225549a0bc` (A).
- Third job QUEUED; bridge log line captured:
  `job-ae225549a0bc: inference group qwen4-thor128-2 at its cap (2); job stays queued`.
- All COMPLETED; `max_running = 2`; exactly one session per job across both
  workers.

### T7 — saturation and backpressure (PASS)

- Five jobs (pins A, B, A, B, A): `job-3db4ebd3a8f9`, `job-3cfa51826a71`,
  `job-7ae1beb18e97`, `job-28be71295080`, `job-51889c789380`.
- Early states: 2 RUNNING, 3 QUEUED (results.json `t7.early`).
- `max_running = 2` throughout (group cap never exceeded); all 5 COMPLETED;
  one session per job; the sustained status polling during saturation also
  demonstrates the bridge stayed responsive.

### T8 — independent cancellation (PASS)

- `job-8e9a5eeadc87` (A, short task) and `job-28a7548d28ad` (B, long essay
  task). Cancel accepted for B; B reached CANCELLED while A COMPLETED.
- Cancelled job's worktree persisted at
  `/tmp/agent-bridge-e2e-pool/20261213-060002/t8/worktrees/b/repo-fd452108/job-28a7548d28ad`.
- Worker B returned to available after cancellation.

### T9a — worker restart mid-job (PASS)

- Job `job-be4b827d4376` (B) was RUNNING when worker B's unit was stopped.
  It reached FAILED with explicit error:
  `opencode connection error: worker 'thor128-opencode-qwen4-b' unavailable: opencode server unreachable: All connection attempts failed`.
- After B was restarted and healthy, the interrupted job did **not** re-run
  (one session); resubmission `job-c1229f823486` COMPLETED with one session;
  the old job stayed FAILED.

### T9b — bridge restart (SIGKILL) mid-job (PASS)

- Job `job-d0dd81784f8b` (B) was RUNNING when the bridge process was SIGKILLed.
- A fresh bridge took over and reconciled: bridge2.log captured
  `reconciled orphaned opencode session ses_d91f90ed0ffeOsQ1zuyCldbk4V (job job-d0dd81784f8b)`
  and startup summary `{'reconciled': 1, 'recovered': 1, 'dispatched': 0}`.
- The interrupted job reached FAILED with error
  `interrupted by server restart; work lost, re-submit the task` (no silent
  retry); resubmission `job-04a00ee1eacb` COMPLETED with one session; old job
  stayed FAILED.

### T10 — unreachable endpoint handling (PASS)

- Disposable-registry worker `unreachable-test` pinned to a closed local port.
- Job `job-9b0e25a5d3e6` reached FAILED with error
  `dispatch failed: worker 'unreachable-test' unavailable: opencode server unreachable: All connection attempts failed`.
- Real worker A unaffected: `job-9575c63c9bd5` COMPLETED.
- T10 also passed in two earlier runs (`20261213-043800`, `20261213-055427`),
  each with its own job IDs and the same explicit failure mode.

### T12 — worktree isolation, review, explicit merge (PASS)

- `job-169af0f6ac87` (A: `add_ops.py` + tests) and `job-811fbb4b82ab`
  (B: `mul_ops.py` + tests), both COMPLETED.
- Worktrees under distinct per-worker roots:
  - A: `/tmp/agent-bridge-e2e-pool/20261213-060002/t12/worktrees/a/repo-fdff524f/job-169af0f6ac87`
  - B: `/tmp/agent-bridge-e2e-pool/20261213-060002/t12/worktrees/b/repo-fdff524f/job-811fbb4b82ab`
- Content isolation asserted: A's worktree contains `add_ops.py` (with
  `def add(`) and no `mul_ops.py`; B's contains `mul_ops.py` (with
  `def multiply(`) and no `add_ops.py`. Shared base commit; distinct branches.
- Explicit reviewer merge of both branches into the repo's main; merged tree
  passed `python -m unittest -v` with both test modules running; branches and
  worktrees preserved (never auto-cleaned).

### T1 / T11 — opt-in legacy re-runs (NOT run)

- T1 (`e2e_opencode_real.py` re-run) and T11 (`e2e_concurrent_real.py` re-run)
  are opt-in because their failure scenarios temporarily stop/restart worker
  A's unit (harness `scenario_t1`/`scenario_t11` warnings; excluded from
  `DEFAULT_SET`). No artifacts exist for them in the final run; they are
  reported as not run, not as passed.

### Run history (context)

- `20261213-044140` (earlier full attempt): t9a/t9b failed with
  `URLError: <urlopen error [Errno 111] Connection refused>`; t12 timed out at
  600 s (one job COMPLETED, one still RUNNING); perf timed out at 900 s.
- `20261213-055655`: t9a/t9b re-run, passed (job IDs
  `job-743873ffc79d`/`job-d756e6d80fe7`, `job-3b23c0adc382`/`job-0c36ce2ced1d`).
- `20261213-060002`: final full run — all default scenarios passed.

---

## 4. Performance comparison (§10.2 protocol)

**Design.** Baseline: worker A only (cap 1, sequential). Treatment: A + B
(cap 1 each, group cap 2, parallel). Identical bounded task set per rep
(FIB_TASK, GCD_TASK, REV_TASK — create module + unittest file, run tests, fix
failures), disposable repo per phase, 2 reps per phase
(`--reps 2`, the harness default). Each phase: abort orphan sessions, 20 s
idle bracket, submit 3 jobs, monitor to terminal, then aggregate.

**Sampling.** A background sampler (`MetricsSampler`, interval 5 s) scrapes
llama-swap `GET /metrics` (via the tunnel) every 5 s and samples worker
process stats (`ps`) and host RAM (`free -m`) on thor128. Per-phase windows:
work window = `[idle_end, work_end]`; idle window = the 20 s bracket. One-shot
`nvidia-smi` brackets on thor128-2 before (idle) and after (work) each phase.

**Units and provenance.**
- `gpu_util` (%), `gpu_temp_c` (°C), `gpu_power_w` (W): llama-swap gauges
  `gpu_util_percent`, `gpu_temperature_celsius`, `gpu_power_draw_watts`.
- `mem_used_bytes`: llama-swap `memory_used_bytes` — memory reported by
  llama-swap for the model on thor128-2. **Not dedicated GPU VRAM:** Thor is an
  integrated SoC with shared memory, and GPU VRAM reporting is unsupported
  (harness note: "GPU VRAM reports N/A on this integrated SoC").
- `host_mem_avail_mb`: `free -m` available MB on thor128 (the bridge/worker
  host), not thor128-2.
- `proc_a` / `proc_b`: `ps -o pcpu=,rss=` on the systemd MainPID of
  `agent-bridge-opencode-worker.service` (A) and
  `agent-bridge-opencode-worker2.service` (B) — i.e. the main `opencode serve`
  process of each worker on thor128. `pcpu` is `ps`'s lifetime-average CPU
  percent (not instantaneous); `rss_kb` is resident set size in KB.
- `gpu_idle_nvidia` / `gpu_work_nvidia`: one-shot `nvidia-smi
  --query-gpu=utilization.gpu,temperature.gpu,power.draw` via read-only SSH.
- `tokens_per_s_derived`: `output_tokens / run_s` from bridge DB timestamps —
  **derived**, from OpenCode message token counts; not a server-side inference
  throughput metric (harness note).
- `idle_gpu_util`: llama-swap `gpu_util_percent` during the idle bracket —
  characterizes background load on the shared backend (including the
  orchestrating session's own inference).

### Aggregate results (results.json `perf`)

| Metric | Baseline (A only) | Treatment (A+B) |
|---|---|---|
| Reps | 2 | 2 |
| Jobs | 6 | 6 |
| Total wall time | 228.3 s | 323.5 s |
| Wall per rep (s) | 115.2, 113.1 | 173.7, 149.8 |
| Jobs/hour | 94.61 | 66.77 |
| Output tokens total | 5,021 | 4,822 |
| Output tokens/hour | 79,174.8 | 53,660.6 |
| Mean run time per job (s) | 37.5 | 88.1 |
| Mean queue wait per job (s) | 36.1 | 33.5 |
| Max running per rep | 1, 1 | 2, 2 |
| GPU util mean (%) | 71.4 | 87.7 |
| **Throughput speedup (treatment/baseline)** | — | **0.71** |
| **Per-job latency inflation** | — | **+134.9%** |

### Per-rep detail

GPU util (llama-swap, work window), temperature, power, llama-swap memory,
host load, worker processes, host RAM availability:

| Phase/rep | wall (s) | gpu_util avg (min/max, n) | gpu_temp avg (min–max °C) | gpu_power avg (min–max W) | mem_used avg (bytes) | load_1m avg | proc_a pcpu_max / rss_max (KB) | proc_b pcpu_max / rss_max (KB) | host_mem_avail avg (MB, min) | idle_gpu_util |
|---|---|---|---|---|---|---|---|---|---|---|
| baseline r1 | 115.2 | 63.39 (0–98, n=23) | 59.78 (55–62) | 21.42 (2.36–32.31) | 58,534,430,097 (58,187,579,392–58,882,785,280) | 2.93 | 3.8 / 1,497,608 | 21.9 / 706,556 | 52,741.4 (45,003) | 0.0 (n=4) |
| baseline r2 | 113.1 | 79.45 (0–98, n=22) | 59.82 (56–61) | 22.75 (2.36–32.31) | 58,701,667,607 (58,454,966,272–59,184,775,168) | 3.78 | 4.1 / 1,653,500 | 15.4 / 729,820 | 56,853.5 (56,623) | 0.0 (n=4) |
| treatment r1 | 173.7 | 88.83 (0–98, n=35) | 61.29 (54–63) | 27.17 (2.36–32.71) | 58,326,231,099 (57,377,030,144–59,050,557,440) | 3.40 | 3.9 / 1,530,636 | 17.3 / 791,260 | 56,859.8 (56,762) | 0.0 (n=4) |
| treatment r2 | 149.8 | 86.55 (0–98, n=29) | 60.79 (54–62) | 26.81 (2.36–32.31) | 58,397,330,750 (57,448,333,312–58,963,525,632) | 3.37 | 4.2 / 1,623,680 | 14.2 / 849,176 | 56,770.2 (56,685) | 1.0 (0–4, n=4) |

`nvidia-smi` brackets (all four phases): idle util 0.0%, temp 56–58 °C, power
2.36 W; work util 0.0%, temp 56–58 °C, power 2.36 W. These readings are
inconsistent with the llama-swap metrics during work (avg util 63–89%, power
21–27 W) and with the observed load; on this integrated SoC the nvidia-smi
utilization/power reporting appears unreliable. **Interpretation of the
nvidia-smi brackets: unverified**; the llama-swap metrics are the working GPU
evidence.

### Per-job results (all COMPLETED; model_used `thor2/qwen4-35b-a3b` on all 12 jobs)

Baseline r1 (sequential on A):

| job | queue_wait (s) | run (s) | output tokens | tokens/s (derived) |
|---|---|---|---|---|
| job-cde5a7ed815a | 0.2 | 31.6 | 583 | 18.44 |
| job-e7a1792c92bc | 78.8 | 34.6 | 743 | 21.45 |
| job-a7e0055c8ed6 | 31.8 | 46.8 | 1,219 | 26.04 |

Baseline r2:

| job | queue_wait (s) | run (s) | output tokens | tokens/s (derived) |
|---|---|---|---|---|
| job-e314fb20b7da | 0.2 | 33.6 | 676 | 20.13 |
| job-040be4b9e339 | 71.8 | 40.7 | 974 | 23.94 |
| job-57c76ff22820 | 33.8 | 37.8 | 826 | 21.87 |

Treatment r1 (A+B parallel):

| job | worker | queue_wait (s) | run (s) | output tokens | tokens/s (derived) | input tokens |
|---|---|---|---|---|---|---|
| job-85d52a6f276e | A | 0.3 | 82.1 | 653 | 7.95 | 29,325 |
| job-c71992fa97bb | B | 0.2 | 124.7 | 651 | 5.22 | 29,227 |
| job-81cedb591b5d | A | 82.0 | 90.2 | 1,569 | 17.40 | 9,474 |

Treatment r2:

| job | worker | queue_wait (s) | run (s) | output tokens | tokens/s (derived) | input tokens |
|---|---|---|---|---|---|---|
| job-a20589148f23 | A | 0.4 | 117.8 | 785 | 6.67 | 29,064 |
| job-7e7bf4ec3f80 | B | 0.2 | 84.2 | 704 | 8.36 | 29,282 |
| job-8f882173b618 | A | 117.8 | 29.4 | 460 | 15.63 | 9,474 |

Observations (measured, no causal claims beyond the evidence):

- Every treatment job that overlapped another job ran 82.1–124.7 s with derived
  rates of 5.22–8.36 tokens/s; the third job in each rep (running after the
  overlap cleared) ran at 15.63–17.40 tokens/s. Baseline jobs (never
  overlapping) ran 29.4–46.8 s at 18.44–26.04 tokens/s — derived rates for
  overlapping jobs are roughly 2–5x lower than for non-overlapping jobs.
- Overlapping treatment jobs also accumulated ~29k input tokens each vs ~9.5k
  for non-overlapping jobs (job DB `result.input_tokens`). The artifacts do
  not explain this difference; it is recorded as an observation consistent
  with heavier interleaved request traffic, not as a proven mechanism.
- GPU utilization was higher on average in the treatment (87.7%) than baseline
  (71.4%) while wall time was longer — evidence consistent with an inference
  bottleneck, not proof of causation.
- Worker process footprints on thor128 were small in both phases: worker A
  MainPID RSS max 1.43–1.58 GiB, worker B 0.67–0.81 GiB; lifetime-average CPU
  3.8–4.2% (A) and 14.2–21.9% (B). Host available RAM on thor128 stayed
  45.0–57.0 GB. The bottleneck was not worker-host CPU/RAM.
- llama-swap memory (`mem_used_bytes`) stayed ~57.4–59.2 GB across all phases
  with no treatment-driven growth pattern; this is shared-memory usage on the
  SoC, not dedicated VRAM.

---

## 5. Interpretation

**The measured result is 0.71x baseline throughput, confirmed in
`results.json` (`throughput_speedup: 0.71`).** Two workers sharing the Qwen4
backend did not improve completed-work throughput; they reduced it by ~29%
while raising mean per-job run time by 134.9%.

Why (evidence-consistent explanation, distinguishing the four concepts):

1. **Job concurrency** (what the bridge schedules): the treatment ran up to 2
   jobs concurrently (`max_running = 2` in both reps). This worked as designed.
2. **Inference-request concurrency** (what the backend actually does): the
   harness note records the Qwen4 backend running with `--parallel 1`, so
   inference requests serialize. Two concurrent jobs do not produce two
   concurrent inference streams; they produce two jobs waiting on one
   serialized request path.
3. **Backend parallelism** (capacity): unchanged between phases — same
   machine, same llama-swap, same model, no configuration changes.
4. **Aggregate throughput**: with a serialized backend, splitting work across
    two workers adds scheduling/queueing overhead and per-job contention
   (visible as roughly 2–5x lower derived per-job token rates for overlapping
   jobs) without adding inference capacity. Result: fewer jobs and fewer
   output tokens per hour (66.77 vs 94.61 jobs/h; 53,660.6 vs 79,174.8
   tokens/h).

The higher treatment GPU utilization (87.7% vs 71.4% mean) is **evidence
consistent with the inference bottleneck** — the backend was busy at least as
much while doing less useful aggregate work — but utilization alone does not
prove causation. The nvidia-smi cross-check was unusable on this SoC
(section 4), so llama-swap metrics are the only GPU evidence.

**Conclusion for the architecture:** worker count scales *agent execution*
capacity, not inference capacity. Adding workers is only throughput-positive
when the inference backend can actually serve concurrent requests (or when
workers use different backends). With the current `--parallel 1` Qwen4
backend, the honest operating point is the measured one: one active worker
(maximum throughput), with the second worker providing availability,
isolation, and fault-tolerance benefits — not speed.

---

## 6. Caveats and limitations

Preserved from the harness notes (`results.json` `perf.notes`) and artifacts:

1. **Shared backend with the orchestrating session.** The orchestrating
   session's own inference shares the thor128-2 backend; idle brackets
   (`idle_gpu_util`) characterize background load. Measured idle utilization
   was 0.0% in three of four phases and 0–4% (avg 1.0%) in treatment r2 —
   background load was low but not guaranteed zero.
2. **Job concurrency ≠ inference-request concurrency.** Reported as separate
   quantities throughout (safeguard 4). True request-level concurrency and
   per-request latency are not measurable from the bridge (plan §5.3).
3. **Derived token rates.** `tokens_per_s_derived` = output_tokens / job run
   time from OpenCode message token counts; it is not a server-side throughput
   metric and includes non-inference time (tool calls, test runs, planning).
4. **Integrated-SoC GPU reporting.** GPU VRAM reports N/A on this SoC;
   `mem_used_bytes` is llama-swap's shared-memory accounting, not dedicated
   VRAM. The `nvidia-smi` bracket returned util 0.0% / 2.36 W even during
   heavy work — its interpretation is unverified and it was not used as
   evidence.
5. **Small sample.** 2 reps per phase, 3 jobs per rep, one task mix. The 0.71x
   figure is a measurement of this configuration, not a universal constant.
6. **`--parallel 1` provenance.** Recorded in the harness note and results
   notes; the llama-swap configuration on thor128-2 was not captured in the
   run artifacts and was not re-verified during documentation.
7. **Earlier failed attempts.** Run `20261213-044140` failed t9a/t9b
   (connection refused — worker B unreachable at the time), t12 (600 s
   timeout), and perf (900 s timeout). The final run passed all scenarios; the
   failures are preserved in the artifact history and were not re-run against
   the final code state beyond the recorded re-runs (t9a/t9b at 055655, t10 at
   043800/055427).
8. **T1/T11 not run** (opt-in; they restart worker A's unit). Single-worker
   regression coverage therefore rests on the earlier Phase 2/3A E2E runs, not
   on this artifact set.

---

## 7. Final conclusions

**Demonstrated (integration):**
- Two dedicated OpenCode workers execute jobs concurrently through one bridge
  with per-worker caps, a shared inference-group cap, QUEUED backpressure, and
  event-driven drain (t2, t5, t6, t7).
- Cancellation is independent per worker and preserves worktrees (t8).
- Worker restart and bridge restart produce explicit FAILED states with no
  duplicate execution; recovery reconciles orphans (t9a, t9b).
- Unreachable endpoints fail dispatch explicitly without affecting real
  workers (t10).
- Worktree isolation, disjoint diffs, and explicit reviewer merge work
  end-to-end (t12).
- Different-inference-configuration behavior is covered hermetically (T4/D7);
  186 hermetic tests pass.

**Measured (performance):**
- Baseline (1 worker): 94.61 jobs/h, 79,174.8 output tokens/h, mean run 37.5 s.
- Treatment (2 workers, shared backend): 66.77 jobs/h, 53,660.6 output
  tokens/h, mean run 88.1 s.
- **Throughput speedup 0.71x; per-job latency inflation +134.9%.** The second
  worker is a throughput *regression* under the current serialized-inference
  configuration, and is reported as such.

**Unproven / not claimed:**
- That two workers improve throughput under any configuration (not measured;
  the only measured configuration shows regression).
- That the group cap of 2 reflects true backend capacity (D5: experimental
  limit; backend `--parallel 1` serialization is the binding constraint per
  the harness note, not independently re-verified here).
- Request-level inference concurrency or per-request latency (not measurable
  from the bridge).
- GPU VRAM behavior (unsupported reporting on this SoC).
- T1/T11 single-worker regression (opt-in, not run in this artifact set).