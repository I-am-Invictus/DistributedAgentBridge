# Real engineering trial evidence

**Disposition: blocked on production cutover, not on the demonstrated disposable workflow.**
No new production revision was deployed. Do not enable the existing production
EngineeringSandbox on this evidence alone.

## What ran

- Runtime worktree `/tmp/opencode/dab-real-trial`, branch `feature/real-engineering-trial`, based on `4af8b62`.
- Dashboard worktree `/tmp/opencode/dab-trial-dashboard`, branch `feature/trial-control-center`, based on `8bb75ca`.
- `768 passed, 4 skipped` in the runtime suite; `72 passed` in the focused OS, prompt, protocol and storage run. The live opt-in is separate from the offline count.
- Confined OpenCode probes and Worker candidate packs: `/tmp/opencode/dab-s1-thor128.RuClf6DH`.
- Real runtime milestone: `/tmp/opencode/dab-v2-live-evidence.n2740_nj/runtime.log`. Both candidates landed, confined checks passed, and the runtime waited for the owner.
- Authenticated Chromium: `/tmp/opencode/dab-real-browser-supervised.log` and `/tmp/opencode/dab-real-browser-wgm6y1yw/`. The disposable acceptance test passed in 270.24 seconds and recorded the exact evidence revision. Use `awaiting-acceptance.png`, `accepted.png`, and `runtime-records.json` for the before/after evidence. Earlier runs caught an ambiguous Chief transition prompt, a malformed Manager response, and a browser wait shorter than the observed full lifecycle.

All four roles used `qwen4-35b-a3b`. Chief and Worker A used `thor128`, loopback
8083. Manager and Worker B used `thor128-2` through the verified `thor128`
loopback 8082 SSH forward. All engineering tools and Git execution stayed on
`thor128`; only inference was distributed. No paid provider or fallback was used.

## Cutover status

The active LAN dashboard at `http://thor128.local:4390` is still `36b9a9e`;
the active loopback runtime is still `8f56c56`. The pretrial backup is
`/home/nmc220/.local/share/agent-bridge-backups/pretrial-20261217T194844Z`.
See its `BACKUP-NOTES.md` for exact paths and rollback. Both SQLite copies
passed integrity checks, the manifest and Git bundles verified, and a
disposable schema 13-to-16 migration preserved every row in pre-existing tables.
No live restore, deployment restart, or production database mutation was done.

Production still needs dedicated system identities and mounted bounded state
volumes. The scoped portfolio implementation (`DASHBOARD_V2_SCOPED=1`) drops
the legacy bearer for the isolated workspace; its dedicated-account browser
cutover still needs validation. See
[cutover](v2-s1-production-cutover.md) and [storage](v2-s1-bounded-storage.md).
The dashboard registration form can register a repository but does not provision
new V2 actor bindings. A disposable project with those bindings and the
authorized integration policy was used for the live run. Provision an equivalent
clean project without writing an objective or owner decision. On a verified
deployment, log in, select the clean project, enable engineering, and enter the
objective in Chief Engineer Sessions. Review the exact evidence and choose
acceptance or correction yourself. Those steps are not safe on the current build.

Interrupted stale-generation turns are exposed as unresolved; journaled results
and candidate packs are retained without automatic inference replay. There is no
general stale-daemon artifact adoption UI. Local model formatting and latency
vary, and a rejected action is not silently repaired or accepted. Advanced
retention, high availability, exhaustive restart matrices, and redesign are
deferred; they are not cutover requirements.

## Cost-first disposition

| Principle | Disposition and evidence |
| --- | --- |
| 1. Deterministic operations | Verified in runtime suite and fixture: scheduling, transfers, validation, landing and verification use existing deterministic boundaries. |
| 2. Local models | Verified on both physical inference hosts by live probes and fixture. |
| 3. Authorized external calls | No external path is added; only root-configured local proxy routes are available to confined roles. |
| 4. Credential independence | Offline suite and local probes run without paid credentials. Runtime authentication remains required. |
| 5. No default paid consumption | No paid provider in the runner or proxy. |
| 6. Event-driven decisions | Verified by lifecycle fixture; dashboard polling reads records and does not send prompts. |
| 7. Batching | Consolidation batches the accepted deliverables. Per-responsibility review and acknowledgements still use separate turns. |
| 8. Bounded context | Prompt renderer and proxy impose explicit bounds; focused tests exercise role context and exact action bindings. |
| 9. Duplicate prevention | Claims and journal start markers fence duplicates in tested paths. Interrupted daemon turns remain unresolved rather than redispatched. |
| 10. Provider interchange | Root-owned route/model config is separate from core; confined transport requires OpenAI-compatible chat streaming. |
| 11. Future lowest cost routing | Not exercised; routes are operator-selected. |
| 12. Usage tracking | Live transport does not yet surface model token counts. |
| 13. Spending budgets | Existing policy is unchanged. Proxy request/output limits are resource bounds, not spend accounting. |
| 14. No expensive fallback | Verified by single provider and route per launch; no automatic fallback was added. |
| 15. Verified quality | Live fixture checked scoped commits, both landings, confined verification, and exact human acceptance; model-output variation remains visible. |
