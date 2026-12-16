# R0 — local inference connectivity: diagnosis and observed results

Assignment R0 from `docs/v2-local-continuation.md`. Executed 2026-12-16 with
local inference only. No shared service, model, or configuration was changed;
no budget was increased; the full engineering trial was not started. The
deployed V2 runtime (`:4310`) and V2 dashboard (`:4390`) were not touched;
the isolated preview unit had already been retired at cutover
(`agent-bridge-cutover-20261216`).

## 1. The recorded preview session, read from the server-side log

The preview's single bounded browser Chief prompt
(`test_single_local_chief_connectivity` era) delivered `accepted` but produced
no assistant text within 45 seconds. The exact session was recovered from the
archived preview dashboard database
(`~/.local/state/agent-bridge-cutover-20261216/retired-preview/dashboard.sqlite3`,
tables `operator_sessions` / `operator_requests` / `operator_audit`) and its
message log read from the Chief endpoint's OpenCode storage
(`~/.local/share/agent-bridge-manager/opencode/opencode.db`, tables
`session` / `message` / `part` / `event`; OpenCode 1.18.27).

Session `ses_d801867bfffewlZG8CTACRfPuC` — role chief_engineer, project
`engineering-sandbox`, directory
`/tmp/opencode/engineering-sandbox-v2/repositories/EngineeringSandbox`,
agent `build`, model `thor2/qwen4-35b-a3b`.

Timeline (2026-12-16, UTC; server-side epoch milliseconds cross-checked
against the dashboard's own records):

| Time | Event | Source |
|---|---|---|
| 17:30:12.897 | Dashboard records `create_chief_session` request | dashboard `operator_requests` |
| 17:30:13.952 | Session created on the Chief endpoint | server `session.time_created` |
| 17:30:13.969 | Dashboard records `delivery: accepted` (prompt_async 204) | dashboard `operator_requests` |
| 17:30:14.905 | **User turn recorded** — text part is the exact connectivity prompt | server `message`/`part` |
| 17:30:15.387 | Assistant message created (`msg_27fe79ddb001c5ynHax9SuEOLo`) | server `message` |
| 17:30:15.988 | `step-start` part | server `part` |
| 17:30:15.992 | `reasoning` part starts; it contains the llama-swap banner *"llama-swap loading model: qwen4-35b-a3b … Done! (41.41s)"* — a **cold model load consumed ~41.4 s** | server `part` |
| 17:30:59.899 | Test's 45 s wait expires; stop requested | dashboard `operator_requests` |
| 17:30:59.967 | Assistant message completed with `MessageAbortedError: Aborted`; tokens 0/0; **no text part was ever produced** | server `message` |

Applying the assignment's four distinctions:

- **Accepted prompt** — yes. `prompt_async` returned 204; the dashboard
  recorded `delivery: accepted`.
- **Recorded user turn** — yes. The user message with the exact prompt text
  exists in the server-side log ~0.94 s after acceptance.
- **Assistant error/completion** — the assistant turn started (`step-start`,
  `reasoning`) and was aborted by the test's own stop before producing any
  text. There was **no inference error**; the only error object is the
  `MessageAbortedError` caused by the test stop. Zero tokens were consumed.
- **UI rendering** — **not a rendering failure**. The UI had no text to
  render because no text part existed. The 45-second UI window expired during
  the 41.41 s cold model load, before first-token latency could yield a reply.

**Root cause: cold-start model loading through llama-swap exceeded the test's
fixed 45-second wait.** This is neither a frontend defect nor an inference
outage. Corroboration: the other nine sessions on the same endpoint (V2
manager batches) all completed assistant turns with text and none carried an
error. The assignment's stop condition ("if inference is unavailable stop")
was not triggered — inference is available; the observed failure mode was
cold-load latency against a short fixed wait.

## 2. Live bounded probes — acceptance criteria

Method: one bounded no-tool prompt per configured endpoint
("R0 connectivity probe (<role>). Do not use tools or make changes. Reply
with exactly R0_CONNECTED_<ROLE>."), each in a disposable git directory under
`/tmp/opencode/r0-probe-<role>`, driven with the `session_driver.py`
protocol: `POST /session?directory=…` → `prompt_async` → poll
`GET /session/{id}/message` until settled (every assistant turn completed and
the newest carries text or error, stable for a 5 s quiet window), bounded wait
300 s, abort only on bounded-wait expiry. **No abort was necessary.**
Credentials were read from each endpoint's serve env file and are not present
in any evidence. HTTP Basic auth; server version 1.18.27 (`/global/health`).

Results (2026-12-16; `qwen4-35b-a3b` resident on all three backends):

| Endpoint | Backend | Session | Configured model | Observed model | Observed result | Elapsed | Tokens in/out (reasoning) | Tool parts |
|---|---|---|---|---|---|---|---|---|
| Chief `127.0.0.1:4100` | llama-swap `:8080` | `ses_d7feeab25ffe2etZBPKuR9dskx` | `thor2/qwen4-35b-a3b` | `thor2/qwen4-35b-a3b` | `R0_CONNECTED_CHIEF` | 8.0 s | 4/28 (0), 1992 cache read | none |
| Worker A `127.0.0.1:4098` | llama-server `:8083` | `ses_d7fee8b5effedrHS4w1KYTCGEm` | `thor2/qwen4-35b-a3b` | `thor2/qwen4-35b-a3b` | `R0_CONNECTED_WORKER_A` | 20.1 s | 9214/30 (0) | none |
| Worker B `127.0.0.1:4099` | ssh tunnel `:8082` | `ses_d7fee3c51ffemNMxsHJEEB7Do1` | `thor2/qwen4-35b-a3b` | `thor2/qwen4-35b-a3b` | `R0_CONNECTED_WORKER_B` | 18.1 s | 9214/42 (0) | none |

Configured vs. observed, recorded separately as required: each endpoint's
OpenCode config pins `"model": "thor2/qwen4-35b-a3b"`; the observed assistant
`providerID`/`modelID` matches on all three endpoints, and the dashboard's
pinned model matches the endpoint default. A user turn was recorded on every
endpoint; no tool parts appeared; no errors. **Local inference is available
and functional on all three configured endpoints.**

## 3. Focused verification

- Runtime hermetic adapter suite covering the session-driver engine
  (create/prompt/completion/failure/recovery/mapping against a fake OpenCode
  server): `tests/test_opencode_adapter.py` — **33 passed** (runtime
  worktree, `PYTHONPATH=src .venv/bin/python -m pytest -o addopts='' -q`).
- Dashboard `tests/dashboard/test_v2_live_preview.py` without opt-in env —
  **2 skipped**: the opt-in gating is intact, so the real-inference test can
  never run unattended and is never pointed at the deployed dashboard.
- `test_single_local_chief_connectivity` itself was not re-run against the
  deployed dashboard: it asserts an isolated `/tmp/opencode/engineering-sandbox-*`
  preview root and is by design not a production test. The preview it targets
  was retired at cutover; the server-side session log above is the
  authoritative record of what happened in that run.

## 4. Implications for the remaining assignments (observations only)

- R1/R2/R3: treat cold model load as first-class latency in activation
  ledger waits. Observed cold load ≈ 41.4 s; the session driver's 900 s stall
  timeout already exceeds it, but the browser test's fixed 45 s window does
  not.
- T1: fixtures should pre-warm the model or tolerate cold load; a 45 s UI
  wait is insufficient for a cold model.
- Worker sessions carry ≈ 9.2 k input tokens of workspace/system context even
  for trivial prompts; the Chief endpoint benefits from prompt caching (1992
  cache reads on the warm probe). Relevant to cost-first principle 12
  (usage linkage) and Economy Hybrid budgeting.
- Evidence preserved at `/tmp/opencode/r0-evidence/` (`probe-*.json`,
  `probe-summary.json`, `r0_probe.py`, and the archived preview database
  copies used for diagnosis). Scanned: no secrets. Probe sessions were left
  in place (all settled); probe directories are disposable.

## 5. Cost-first compliance within R0 scope

| Principle | Evidence |
|---|---|
| 2 (local models for routine work) | Probes and diagnosis used only the configured local `thor2` provider; no external inference invoked. |
| 5 / 14 (no paid path, no fallback) | No external route touched; endpoints are loopback-only; no config changed. |
| 13 (budget) | Three bounded prompts total; ≈ 100 output tokens; no budget or service changes. |
| 15 (regressions run) | Focused adapter suite and dashboard gating check recorded above; no code changed, so no new runtime regressions were introduced. |