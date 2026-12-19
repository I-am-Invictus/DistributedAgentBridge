/* Authoritative V2 project views; the session workspace owns its own DOM. */
(function () {
  const sections = {overview: "roadmap", roadmap: "roadmap", organization: "responsibilities", tasks: "tasks", activity: "communications", acceptance: "evidence"};
  const roles = ["chief_engineer", "engineering_manager", "worker_a", "worker_b"];
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const label = value => esc(String(value ?? "").replaceAll("_", " "));
  const stamp = value => value ? new Date(value).toLocaleString() : "Not recorded";
  const empty = text => `<p class="cc-empty muted">${esc(text)}</p>`;
  const panel = (title, body, extra = "") => `<section class="cc-panel org-section ${extra}"><h3>${title}</h3>${body}</section>`;
  const route = (project, view, milestone = "") => `#project/${encodeURIComponent(project)}/${view}${milestone ? `/${encodeURIComponent(milestone)}` : ""}`;
  const link = (project, view, title, milestone) => `<a href="${route(project, view, milestone)}">${title}</a>`;
  const detail = (name, value) => `<p><strong>${esc(name)}</strong> ${esc(value || "Not recorded")}</p>`;
  const doc = path => `<button type="button" class="secondary" data-org-document="${esc(path)}">Open ${esc(path)}</button>`;
  const list = (items, render = esc) => items?.length ? `<ul>${items.map(x => `<li>${render(x)}</li>`).join("")}</ul>` : empty("None recorded");
  const statusClass = value => { const text = String(value || "").toLowerCase(); return /complete|^accepted$|^healthy$|^applied$/.test(text) ? "good" : /block|fail|suspend|reject/.test(text) ? "bad" : /wait|review|assigned|ambiguous|uncertain|stale/.test(text) ? "warn" : ""; };
  const pill = value => `<span class="pill ${statusClass(value)}">${label(value || "Not recorded")}</span>`;
  const roleLabel = role => ({chief_engineer: "Chief Engineer", engineering_manager: "Engineering Manager", worker_a: "Worker A", worker_b: "Worker B", worker: "Worker (slot not reported)"}[role] || String(role || "Role not recorded").replaceAll("_", " "));
  const responsibility = row => row.responsibility || row;
  const isOpen = row => ["assigned", "acknowledged"].includes(responsibility(row).state);
  const lanes = {todo: "To do", progress: "In progress", review: "In review", integration: "Integration", done: "Done", attention: "Blocked", closed: "Cancelled", unknown: "Unclassified"};
  const taskStages = {
    PENDING_DEPS: ["todo", "Waiting for dependencies", "Resolve the task's dependencies before work can start."],
    READY: ["todo", "Ready (not queued)", "No execution is confirmed by this state."],
    QUEUED: ["todo", "Queued (not running)", "Waiting for execution capacity."],
    RUNNING: ["progress", "Work in progress", "Live execution is not confirmed by the task lifecycle."],
    CHANGES_REQUESTED: ["progress", "Changes requested", "Review the feedback and submit a corrected deliverable."],
    AWAITING_REVIEW: ["review", "Awaiting review", "Review the submitted deliverable; it is not accepted yet."],
    AWAITING_INTEGRATION: ["integration", "Awaiting Git integration", "Manager review is not confirmation that Git landing succeeded."],
    COMPLETED: ["done", "Task complete", "Task completion is not Product Owner acceptance."],
    BLOCKED: ["attention", "Blocked", "Check the task's dependencies and assigned responsibility."],
    FAILED_ATTEMPTS: ["attention", "Attempts exhausted", "Review the failed attempts before deciding whether to retry."],
    ESCALATED: ["attention", "Escalated", "An engineering decision is needed before work proceeds."],
    CANCELLED: ["closed", "Cancelled", "No further work is expected for this task."],
  };
  const taskStage = status => Object.hasOwn(taskStages, status) ? taskStages[status] : ["unknown", status || "State not recorded", "No work status can be inferred."];
  const countText = (count, noun) => `${count} ${noun}${count === 1 ? "" : "s"}`;
  const sectionLink = (state, view, title) => link(state.project, view, title);
  const firstLine = value => String(value || "").split(/\n+/).map(line => line.trim()).find(Boolean) || "Not reported";
  const recorded = (value, fallback = "Not reported") => value == null || value === "" ? fallback : String(value);
  const outcomeText = row => {
    const submission = row.submissions?.[0], decision = row.decisions?.[0], integration = row.integrations?.[0];
    return firstLine(integration?.status && `Integration ${integration.status}` || decision?.feedback || submission?.summary || "");
  };
  const milestoneEvidence = (state, milestoneId) => (state.evidence || []).find(item =>
    (item.milestone || {}).milestone_id === milestoneId);
  const roleState = (active, issue, work, records, queuesKnown) => {
    if (issue?.action_correction?.state === "correcting") return "Correcting";
    if (issue) return "Blocked";
    if (active) return active.status === "running" ? "Executing" : "Executing";
    if (work?.kind === "review" || work?.kind === "package_review" || work?.kind === "acceptance") return "Reviewing";
    if (records[0]?.status === "completed" && !work) return "Completed";
    return queuesKnown ? "Idle" : "Status not observed";
  };
  const activationLabels = {claimed: "Claimed; dispatch not confirmed", sending: "Dispatch in flight; live execution not confirmed", ambiguous: "Delivery uncertain", completed: "Activation completed", failed: "Activation failed", stopped: "Activation stopped", superseded: "Activation superseded", running: "Execution reported running", rejected: "Activation rejected"};
  const correctionLabel = a => {
    const c = a?.action_correction;
    const title = {correcting: "Correcting engineering action", successful: "Correction successful",
      exhausted: "Blocked after correction attempts exhausted", blocked: "Engineering action correction blocked",
      execution_blocked: "Correction model execution did not complete"}[c?.state];
    return title ? `${title} (attempt ${c.attempt} of ${c.limit})` : "";
  };
  const activationLabel = a => correctionLabel(a) || (Object.hasOwn(activationLabels, a?.status) ? activationLabels[a.status] : a?.status || "No activation observed");
  const isActive = a => ["claimed", "sending", "ambiguous", "running"].includes(a.status);
  const activationRole = (state, a) => state.agents?.find(agent => (agent.principal_id && agent.principal_id === a.principal_id) || agent.activations?.some(item => item.activation_id === a.activation_id))?.role || (["a", "b"].includes(a.worker_slot) ? `worker_${a.worker_slot}` : a.role);
  const newestFirst = (a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")) || String(b.activation_id || "").localeCompare(String(a.activation_id || ""));
  const timestamp = value => value == null || value === "" ? NaN : new Date(value).getTime();
  let current;

  function control(name, title, subject, consequence, payload, field = "", max = 4000) {
    const data = {name, title, subject, consequence, payload, field, max};
    return `<button type="button" class="secondary" data-org-intervene="${esc(JSON.stringify(data))}">${esc(title)}</button>`;
  }

  const menu = (key, controls) => controls ? `<details data-preserve-key="${esc(key)}" class="org-diagnostic"><summary>Intervene</summary><div class="org-links">${controls}</div></details>` : "";

  function executionControls(state, a) {
    if (state.agentError || !a?.recovery) return "";
    const subject = `${roleLabel(activationRole(state, a))} · ${a.responsibility_id || "unbound execution"}${a.expected_responsibility_revision != null ? ` r${a.expected_responsibility_revision}` : ""} · ${a.activation_id}`;
    return a.recovery.actions.map(option => {
      const data = {activation_id: a.activation_id};
      if (option === "reconcile") return control("reconcile", "Check and reconcile ambiguous execution", subject,
        "The runtime checks the isolated execution and its durable evidence. Only if the checks pass will it retire this execution. Nothing is retried automatically.",
        {...data, authorization: "retire_ambiguous", expected_status: a.status, responsibility_id: a.responsibility_id ?? null, expected_responsibility_revision: a.expected_responsibility_revision ?? null});
      if (option === "stop") return control("v2/activation-stop", "Cancel this execution", subject,
        "Ask the runtime to stop this turn. It does not cancel the assignment, discard evidence, or mark the task complete.", data);
      const title = {retry: "Retry current responsibility", supplement: "Provide supplemental instructions and retry", checkpoint: "Try resuming from checkpoint"}[option];
      if (!title) return "";
      const consequence = option === "checkpoint" ? "The runtime must validate a checkpoint against the current assignment before dispatch; if export or validation fails, no replacement run starts."
        : "Use the one manual retry for this responsibility revision. Existing assignments, submissions, and review gates remain in force. If a checkpoint may exist, prefer checkpoint recovery.";
      return control("retry", title, subject, consequence, {...data, operator_note: "", recover_checkpoint: option === "checkpoint"}, option !== "retry" && a.recovery.actions.includes("supplement") ? "operator_note" : "", 1800);
    }).join("");
  }

  function responsibilityControls(state, row, key) {
    const r = row.responsibility, a = state.activationIndex.get(row.activation?.activation_id) || row.activation;
    const labels = {revision: "Request assignment revision", escalation: "Return issue to supervisor", cancellation: "Request cancellation of assignment"};
    const referrals = r ? Object.entries(row.referrals || {}).map(([intent, recipient]) => control("refer", labels[intent],
      `${r.kind} · ${r.responsibility_id} r${r.revision}`, `Send a durable request to ${recipient}. This does not change the assignment, start a run, or bypass engineering review.`,
      {responsibility_id: r.responsibility_id, expected_revision: r.revision, intent}, "instructions")).join("") : "";
    return menu(key, executionControls(state, a) + referrals);
  }

  function projectControls(state, key) {
    const metadata = state.projectData?.metadata;
    if (state.primaryStale || !metadata) return "";
    const suspended = !metadata.execution_suspended;
    return menu(key, control("suspension", suspended ? "Suspend project dispatch" : "Resume project dispatch", state.project,
      suspended ? "Pause new dispatch for this entire project. It does not stop in-flight turns." : "Release the project dispatch gate. Eligible pending work may start; previously failed execution is not retried by this control.",
      {suspended, expected_revision: metadata.execution_revision || 0}, "reason"));
  }

  function deliveryControls(row, key) {
    const m = row?.milestone, failure = row?.delivery_failure;
    if (!m || !failure) return "";
    const controls = failure.retry_available ? control("retry-delivery", "Authorize delivery verification retry", `${m.title} · ${m.milestone_id} r${m.revision} · ${failure.package_id} r${failure.package_revision}`,
      "Retry delivery of this exact Chief-approved package once, under the existing Git and verification gates. Product Owner acceptance is still required.",
      {milestone_id: m.milestone_id, expected_revision: m.revision, failure_event_id: failure.failure_event_id}, "reason") : "";
    return detail("Delivery failure", failure.reason) + detail("Responsible engineer", failure.chief_id) + menu(key, controls);
  }

  const taskReadiness = row => row.scheduling?.code === "repository_readiness" ? row.scheduling : null;
  const blockedReadiness = value => value && (value.ready === false || (value.ready == null && value.prerequisite)) ? value : null;
  const milestoneReadiness = row => blockedReadiness(row?.repository_readiness);
  const projectReadiness = state => blockedReadiness(state.projectData?.metadata?.repository_readiness);

  function readinessDiagnostics(state, readiness, workerNotStarted = false) {
    if (!readiness) return "";
    const recheck = state.primaryStale ? "" : control("readiness", "Recheck Readiness", readiness.repository || state.project,
      "Ask the runtime to check the registered repository and delivery branch again. If ready, it may request normal dispatch; this does not bypass any execution gate.", {});
    return `<div class="org-problem"><h4>Repository readiness blocked</h4>${workerNotStarted ? "<p>Worker not started</p>" : ""}${detail("Repository", readiness.repository)}${readiness.delivery_branch ? detail("Delivery branch", readiness.delivery_branch) : ""}${readiness.revision ? detail("Revision", readiness.revision) : ""}${detail("Prerequisite", readiness.prerequisite)}${detail("Reason", readiness.reason)}${detail("Recommendation", readiness.recommendation)}${readiness.observed_at ? detail("Observed", stamp(readiness.observed_at)) : ""}${recheck}</div>`;
  }

  function activationProblem(a) {
    if (!a) return null;
    const receipt = a.action_receipt;
    let outcome = a.outcome;
    if (typeof outcome === "string") {
      try { outcome = JSON.parse(outcome); } catch (_) { /* Unstructured outcomes are available in diagnostics. */ }
    }
    const correction = a.action_correction;
    if (correction?.state === "correcting" || correction?.state === "successful") return null;
    if (correction) return {
      title: correctionLabel(a), message: receipt?.error || outcome?.diagnostic,
      next: "Operator action required: inspect the original rejection and latest attempt before issuing new instructions. Do not rerun completed work.",
    };
    if (["rejected", "failed"].includes(receipt?.status)) return {
      title: receipt.status === "rejected" ? "Action rejected" : "Action failed",
      message: receipt.error || outcome?.diagnostic,
      next: "Check the receipt and current responsibility. Correct the cause and verify the latest state before retrying.",
    };
    if (["failed", "rejected", "ambiguous"].includes(a.status)) return {
      title: activationLabel(a), message: outcome?.diagnostic,
      next: a.status === "ambiguous" ? "Check the bound session and task evidence before sending again." : "Inspect the diagnostic and current work state before deciding whether to retry.",
    };
    return null;
  }

  function activationDetails(a, key) {
    const receipt = a.action_receipt;
    const block = (title, value) => value != null && value !== "" ? `<h4>${title}</h4><pre>${esc(typeof value === "string" ? value : JSON.stringify(value, null, 2))}</pre>` : "";
    return `<details class="org-diagnostic" data-preserve-key="${esc(key)}"><summary>Activation diagnostics</summary>${detail("Activation", a.activation_id)}${detail("Runtime status", a.status)}${detail("Principal", a.principal_id)}${detail("Responsibility", a.responsibility_id)}${detail("Session", a.session_id)}${detail("Endpoint", a.endpoint_key)}${detail("Observed model", a.model)}${detail("Claimed", stamp(a.created_at))}${a.sent_at ? detail("Dispatch recorded", stamp(a.sent_at)) : ""}${a.completed_at ? detail("Ended", stamp(a.completed_at)) : ""}${detail("Engineering action validation", receipt ? [receipt.action_kind, receipt.status].filter(Boolean).join(" · ") : "No action receipt recorded")}${a.action_correction ? detail("Correction", correctionLabel(a)) : ""}${block("Retry availability", a.recovery?.retry_unavailable)}${block("Reconciliation", a.reconciliation)}${block("Receipt error", receipt?.error)}${block("Receipt result", receipt?.result)}${block("Runtime outcome", a.outcome)}</details>`;
  }

  function activeElapsed(state, a) {
    const end = timestamp(state.refreshedAt);
    const start = timestamp(a?.sent_at || a?.created_at);
    if (!a || !isActive(a) || !Number.isFinite(end - start) || end < start) return "";
    const seconds = Math.floor((end - start) / 1000);
    const duration = seconds < 60 ? `${seconds}s` : seconds < 3600 ? `${Math.floor(seconds / 60)}m ${seconds % 60}s` : `${Math.floor(seconds / 3600)}h ${Math.floor(seconds / 60) % 60}m`;
    return `${duration} since ${a.sent_at ? "dispatch" : "claim"} at last observation`;
  }

  function observeActivations(state, agents, agentError, {activations, refreshedAt} = {}) {
    // On a failed read keep the last timestamp and records, not an empty fresh-looking snapshot.
    if (!agentError || !state.activationIndex) {
      const records = new Map();
      for (const a of [...(agents || []).flatMap(agent => agent.activations || []), ...(activations || [])]) {
        if (a?.activation_id) records.set(a.activation_id, {...records.get(a.activation_id), ...a});
      }
      Object.assign(state, {agents, refreshedAt, activationIndex: records, activations: [...records.values()].sort(newestFirst)});
    }
    state.agentError = agentError;
  }

  function freshnessText(state) {
    const observed = Number.isFinite(timestamp(state.refreshedAt)) ? stamp(state.refreshedAt) : "";
    return state.agentError ? `Execution observation stale${observed ? `; last read ${observed}` : " or unavailable"}.` : observed ? `Execution observed ${observed}` : "Execution observation time not reported.";
  }

  async function request(path, options) {
    const response = await fetch(path, {cache: "no-store", credentials: "same-origin", ...options});
    const value = await response.json();
    if (!response.ok) throw new Error(value.error?.message || value.message || `Request failed (${response.status})`);
    return value;
  }

  function roadmap(state, rows) {
    const fallback = rows.some(milestoneReadiness) ? null : milestoneReadiness(state.active) || projectReadiness(state);
    return panel("Milestone roadmap", readinessDiagnostics(state, fallback) + (rows.length ? rows.map(row => {
      const m = row.milestone || row;
      const dependencies = row.depends_on || m.depends_on || [];
      const evidence = milestoneEvidence(state, m.milestone_id), coverage = evidence?.package?.scope_coverage || evidence?.scope_coverage;
      const capabilities = m.delivered_capabilities || m.capabilities || evidence?.package?.delivered_capabilities;
      const verification = evidence ? (evidence.evidence?.checks?.length ? `${evidence.evidence.checks.length} verification checks recorded` : "Verification evidence recorded") : "Not reported";
      const readiness = milestoneReadiness(row);
      const blocker = readiness ? "Repository readiness blocked" : row.waiting_reason || (m.status === "accepted" ? "None recorded" : "No blocker recorded");
      return `<details class="cc-row org-record" data-preserve-key="milestone:${esc(m.milestone_id)}" ${m.milestone_id === state.milestone ? "open" : ""}><summary><span><strong>${esc(m.title)}</strong><small>${esc(firstLine(m.objective || "Objective not recorded"))}</small><small>Deliverables: ${esc(recorded(m.deliverable_completion || m.completion_summary || (coverage ? `${Object.keys(coverage).length} covered` : "Not reported")))} · Verification: ${esc(verification)}</small><small>Outstanding: ${esc(blocker)}</small></span>${pill(row.display_status || m.status)}</summary><div class="cc-stack">${readinessDiagnostics(state, readiness)}${detail("Lifecycle", m.status)}${detail("Revision", m.revision)}${detail("Waiting", row.waiting_reason)}${detail("Next action", row.next_action)}${detail("Acceptance progress", m.status === "accepted" ? "Milestone accepted by the Product Owner" : "No Product Owner acceptance for this milestone")}${capabilities ? `<h4>Delivered capabilities</h4>${list(Array.isArray(capabilities) ? capabilities : Object.keys(capabilities))}` : ""}<h4>Scope</h4>${list(m.scope)}<h4>Exclusions</h4>${list(m.exclusions)}<h4>Dependencies</h4>${list(dependencies, id => link(state.project, "roadmap", esc(state.milestones?.get(id) || id), id))}<h4>Required deliverables</h4>${list(m.required_deliverables)}<h4>Verification requirements</h4>${list(m.verification_requirements)}<p>Acceptance policy: ${label(m.acceptance_policy)}. Only the Product Owner can accept current evidence.</p><p class="org-links">${link(state.project, "tasks", "Tasks & deliverables", m.milestone_id)} ${link(state.project, "activity", "Communications", m.milestone_id)} ${link(state.project, "acceptance", "Review evidence", m.milestone_id)}</p></div></details>`;
    }).join("") : empty("No V2 milestones registered.")));
  }

  function overview(state, rows) {
    const active = state.active?.milestone || state.active;
    const recent = !active ? rows.map(row => row.milestone || row).find(milestone => ["accepted", "completed"].includes(milestone.status)) : null;
    const displayMilestone = active || recent;
    const metadata = state.projectData?.metadata || {};
    const id = displayMilestone?.milestone_id;
    const evidence = id && state.evidence?.find(item => item.milestone?.milestone_id === id && isOpen(item) && item.responsibility?.evidence_id === item.evidence?.evidence_id && item.responsibility?.evidence_revision === item.evidence?.evidence_revision);
    const pending = (state.responsibilities || []).filter(row => isOpen(row) && ["review", "acceptance"].includes(responsibility(row).kind));
    const tasks = state.overviewTaskMilestone === id ? state.tasks : undefined;
    const blockedTask = !state.staleSections.has("tasks") && tasks?.find(taskReadiness);
    const readiness = milestoneReadiness(state.active) || milestoneReadiness(rows.find(row => row.milestone?.milestone_id === id)) || (blockedTask && taskReadiness(blockedTask)) || projectReadiness(state);
    const counts = state.active?.task_counts || tasks?.reduce((result, {task}) => {
      result[task.state] = (result[task.state] || 0) + 1;
      return result;
    }, Object.create(null));
    const countsExact = Boolean(state.active?.task_counts || (tasks && !state.cursors.tasks && !state.staleSections.has("tasks")));
    const totals = Object.fromEntries(Object.keys(lanes).map(key => [key, 0]));
    for (const [status, count] of Object.entries(counts || {})) totals[taskStage(status)[0]] += count;
    const total = Object.values(totals).reduce((sum, count) => sum + count, 0);
    const priority = ["attention", "review", "integration", "progress", "todo"];
    const work = (tasks || []).filter(({task}) => priority.includes(taskStage(task.state)[0])).sort((a, b) => priority.indexOf(taskStage(a.task.state)[0]) - priority.indexOf(taskStage(b.task.state)[0]));
    const latest = new Map();
    for (const a of state.activations) {
      const key = a.responsibility_id ? `responsibility:${a.responsibility_id}` : `role:${activationRole(state, a) || a.principal_id || a.activation_id}`;
      if (!latest.has(key)) latest.set(key, a);
    }
    const issues = [...latest.values()].filter(activationProblem);
    const chief = state.activations.find(a => a.role === "chief_engineer" && !a.responsibility_id);
    const instruction = state.activations.find(a => a.role === "chief_engineer" && !a.responsibility_id && a.instruction)?.instruction;
    const noMilestone = rows.length ? "No milestone is currently active; see the roadmap." : !chief ? "No Chief instruction or milestone has been observed. Submit an objective to the Chief Engineer to start." : chief.action_correction?.state === "correcting" ? "The Chief is correcting a rejected engineering action. No milestone has been recorded yet." : chief.status === "completed"
      ? chief.action_receipt?.status === "rejected" ? "The Chief model finished, but its engineering action was rejected. No milestone was created. Review the failure before sending a correction."
        : chief.action_receipt?.status === "applied" ? "An applied action was recorded, but no milestone is visible in this read. Check the roadmap and refresh status."
        : "The Chief model finished without a recorded milestone creation. Review the turn before sending another instruction."
      : activationProblem(chief) ? "The Chief turn did not produce a milestone. Review the failure before retrying." : isActive(chief) ? "The Chief instruction is in flight. No milestone has been recorded yet." : "The latest Chief turn did not result in a recorded milestone.";
    const status = state.active?.display_status || active?.status;
    const acceptanceProgress = evidence ? `${countText(Object.keys(evidence.evidence.submission_revisions || {}).length, "deliverable revision")} in the evidence awaiting Product Owner decision` : active?.status === "awaiting_operator_acceptance" ? "Product Owner decision pending; the bound evidence was not found in the records shown." : "Milestone has not reached Product Owner acceptance.";
    const objective = `<div class="cc-heading-row"><h4>${esc(displayMilestone?.title || "No active milestone")}</h4>${displayMilestone ? pill(active ? status : "Recently completed") : ""}</div><p>${esc(active?.objective || (recent ? `Most recently completed milestone: ${recent.objective || "Objective not recorded"}` : noMilestone))}</p>${instruction ? `<details data-preserve-key="operator-objective"><summary>Latest Product Owner instruction</summary><div class="session-message-text">${esc(instruction)}</div></details>${!active ? `<p>${esc(instruction.split(/\n\s*\n/).slice(0, 2).join(" ").slice(0, 420))}</p>` : ""}` : ""}${state.active?.waiting_reason || metadata.execution_suspension_reason ? detail("Waiting", state.active?.waiting_reason || metadata.execution_suspension_reason) : ""}${state.active?.next_action && state.active.next_action !== "None" ? detail("Next action", state.active.next_action) : ""}${displayMilestone ? `${detail("Acceptance", acceptanceProgress)}<div class="org-links">${link(state.project, "roadmap", "Milestone scope", id)} ${link(state.project, "acceptance", "Verification and acceptance", id)}</div>` : ""}<div class="org-links">${link(state.project, "sessions", chief ? "Inspect or send a Chief instruction" : "Submit objective", "chief_engineer")}</div>`;
    const progress = !active ? empty("Select a milestone on the roadmap to inspect its work.") : `${counts ? `<p class="org-coverage">${countText(total, "task")} ${countsExact ? "in this milestone" : "loaded; total not confirmed"}</p><div class="org-totals">${Object.entries(lanes).filter(([key]) => totals[key] > 0 || ["todo", "progress", "review", "integration", "done"].includes(key)).map(([key, title]) => `<div><strong>${totals[key]}</strong><span>${title}</span></div>`).join("")}</div>` : empty("Milestone task counts not observed.")}${work.slice(0, 4).map(({task, next_action, waiting_reason}) => `<div class="cc-mini"><span><strong>${esc(task.title)}</strong><small>${esc(next_action && next_action !== "None" ? next_action : waiting_reason || taskStage(task.state)[2])}</small></span>${pill(taskStage(task.state)[1])}</div>`).join("")}${state.staleSections.has("tasks") ? '<p class="muted">Task details could not be refreshed.</p>' : work.length > 4 || state.cursors.tasks ? '<p class="muted">Work list is a preview; see the board for task details.</p>' : ""}<div class="org-links">${link(state.project, "tasks", "Open task board", id)}</div>`;
    const reviewsPartial = state.cursors.responsibilities || state.staleSections.has("responsibilities") || state.primaryStale;
    const reviewCount = state.responsibilities ? `<p class="org-coverage">${countText(pending.length, "open review or acceptance decision")}${reviewsPartial ? " in records shown; total not confirmed" : ""}</p>` : empty("Review records not observed.");
    const attention = `${issues.length ? `<p class="org-coverage">Latest issues in the activation records shown${state.agentError ? " (stale)" : ""}</p>${issues.slice(0, 5).map(a => `<article class="org-issue"><strong>${esc(roleLabel(activationRole(state, a)))}</strong>${problemSummary(a)}${activationDetails(a, `attention:${a.activation_id}`)}</article>`).join("")}${issues.length > 5 ? '<p class="muted">More issues in activation history.</p>' : ""}` : ""}${metadata.execution_suspended ? empty("Dispatch is suspended. This does not confirm any in-flight activation stopped.") : ""}${reviewCount}${pending.slice(0, 5).map(item => { const r = responsibility(item); return `<div class="cc-mini"><span><strong>${link(state.project, r.kind === "acceptance" ? "acceptance" : "tasks", r.kind === "acceptance" ? "Product Owner decision" : "Deliverable review", r.milestone_id)}</strong><small>${esc(item.next_action || r.owner_id)}</small></span>${pill(r.state)}</div>`; }).join("")}${pending.length > 5 || reviewsPartial ? `<div class="org-links">${sectionLink(state, "organization", "See responsibilities")}</div>` : ""}`;
    const communications = (state.communications || []).slice(-3).reverse();
    return `${panel("Current engineering objective", objective, "cc-objective")}<div class="cc-columns">${panel("Milestone work", progress)}${panel("Operator attention", readinessDiagnostics(state, readiness, Boolean(blockedTask && !blockedTask.activation?.activation_id)) + attention)}</div>${agents(state)}<div class="cc-columns">${panel("Roadmap summary", rows.slice(0, 5).map(row => `<div class="cc-mini">${link(state.project, "roadmap", esc(row.milestone.title), row.milestone.milestone_id)}${pill(row.display_status || row.milestone.status)}</div>`).join("") || empty("No milestones registered."))}${panel("Engineering activity", communications.map(row => `<div class="cc-mini"><span><strong>${esc(row.sender_id)} → ${esc(row.recipient_id)}</strong><small>${esc(row.content)}</small></span>${pill(row.communication_type)}</div>`).join("") || empty(state.communications ? "No engineering communications recorded." : "Communications not observed."))}</div>`;
  }

  function problemSummary(activation) {
    const problem = activationProblem(activation);
    if (!problem) return "";
    const message = typeof problem.message === "string" ? problem.message : problem.message ? JSON.stringify(problem.message) : "";
    const checkpoint = {recorded: "Checkpoint recorded; runtime validation still required", export_may_be_available: "Runner outcome retained; exportable changes not yet confirmed", not_observed: "No checkpoint observed"}[activation.recovery?.checkpoint];
    const lastStep = activation.action_receipt ? "Model response recorded; action did not land" : activation.sent_at ? "Dispatch recorded" : "Claim recorded";
    return `<div class="org-problem">${pill(problem.title)}${message ? `<p>${esc(message.length > 240 ? `${message.slice(0, 240)}…` : message)}</p>` : ""}${detail("Last recorded step", lastStep)}${checkpoint ? detail("Implementation", checkpoint) : ""}<p><strong>Next:</strong> ${esc(problem.next)}</p></div>`;
  }

  function agents(state) {
    const observedRoles = [...new Set([...roles, ...(state.agents || []).map(agent => agent.role), ...state.activations.map(a => activationRole(state, a)).filter(Boolean)])];
    return panel("Engineering team", `<p class="org-coverage">${esc(freshnessText(state))}</p><div class="cc-team">${observedRoles.map(role => {
      const agent = state.agents?.find(item => item.role === role);
      const associated = new Set((agent?.activations || []).map(a => a.activation_id));
      const records = state.activations.filter(a => associated.has(a.activation_id) || activationRole(state, a) === role);
      const active = records.filter(isActive);
      const activation = active[0] || records[0];
      const issue = [records[0], activation].find(activationProblem);
      const principals = agent?.principal_id ? [agent.principal_id] : (state.principals || []).filter(p => p.role === role && !role.startsWith("worker")).map(p => p.principal_id);
      const rows = (state.responsibilities || []).filter(row => isOpen(row) && principals.includes(responsibility(row).owner_id));
      const queuesKnown = principals.length && state.responsibilities && !state.cursors.responsibilities && !state.staleSections.has("responsibilities") && !state.primaryStale && (agent?.principal_id || (!state.cursors.principals && !state.staleSections.has("principals")));
      const work = rows.find(row => responsibility(row).responsibility_id && responsibility(row).responsibility_id === activation?.responsibility_id) || rows.find(row => row.activation?.activation_id && row.activation?.activation_id === activation?.activation_id) || rows.find(row => responsibility(row).state === "acknowledged") || rows[0];
      const r = work && responsibility(work);
      const endpoint = [agent?.endpoint_key || activation?.endpoint_key, agent?.inference_host].filter(Boolean).join(" · ");
      const elapsed = activeElapsed(state, activation);
      const queue = `${rows.filter(row => responsibility(row).state === "acknowledged").length} acknowledged · ${rows.filter(row => responsibility(row).state === "assigned").length} assigned · ${rows.filter(row => ["review", "acceptance"].includes(responsibility(row).kind)).length} open reviews`;
      const subject = (r?.task_id && state.taskTitles?.get(r.task_id)) || (r?.milestone_id && state.milestones?.get(r.milestone_id));
      const objective = {planning: "Plan and delegate milestone work", work: "Implement and submit the deliverable", review: "Review the submitted deliverable", consolidation: "Consolidate accepted deliverables", package_review: "Review the consolidated package"};
      const workText = r ? `${objective[r.kind] || label(r.kind)}${subject ? `: ${subject}` : ""}` : activation?.instruction ? activation.instruction.split(/\n+/).find(line => line.trim())?.slice(0, 160) : queuesKnown ? "Idle: no open assignment" : "No linked open responsibility in records shown";
      const stateLabel = roleState(active[0], issue, r, records, queuesKnown);
      return `<article class="org-role-card${issue ? " org-role-issue" : ""}"><button class="cc-role" type="button" data-role-open="${esc(role)}"><span class="cc-role-title"><strong>${esc(roleLabel(role))}</strong><span aria-hidden="true">↗</span></span><span class="cc-role-status">${esc(stateLabel)}</span><span>${esc(workText)}</span>${work?.next_action ? `<small>Next: ${esc(work.next_action)}</small>` : ""}<small>${queuesKnown ? queue : role.startsWith("worker") && !principals.length ? "Worker principal mapping not reported" : principals.length && state.responsibilities ? `${queue} in records shown; totals not confirmed` : "Queue totals not observed"}</small><small>${state.agentError ? "Last known: " : ""}${esc(activationLabel(activation))}${active.length > 1 ? ` · ${active.length} active records shown` : ""}</small>${elapsed ? `<small>${esc(elapsed)}</small>` : ""}</button>${issue ? problemSummary(issue) : ""}<details class="org-diagnostic" data-preserve-key="role:${esc(role)}"><summary>Role details</summary>${detail("Configured model", agent?.configured_model)}${detail("Configured endpoint / host", endpoint)}${detail("Mapped principals", principals.join(", "))}${[...new Set([activation, issue].filter(Boolean))].map(a => activationDetails(a, `role-activation:${role}:${a.activation_id}`)).join("") || empty("No activation details observed.")}</details></article>`;
    }).join("")}</div>`);
  }

  function organization(state, rows) {
    const owners = [...new Set(rows.map(row => responsibility(row).owner_id))];
    return agents(state) + panel("Engineering organization", owners.length ? owners.map(owner => {
      const own = rows.filter(row => responsibility(row).owner_id === owner);
      return `<details class="cc-row org-record" data-preserve-key="owner:${esc(owner)}" ${own.some(isOpen) ? "open" : ""}><summary><span><strong>${esc(owner)}</strong><small>${label(responsibility(own[0]).owner_role)}</small></span>${pill(own.some(isOpen) ? "Open responsibility" : "History")}</summary><div class="cc-stack">${own.map(row => { const r = responsibility(row); return `<div class="cc-mini"><span><strong>${label(r.kind)} · r${esc(r.revision)}</strong><small>${esc(row.next_action || row.waiting_reason)}${r.milestone_id ? ` · ${esc(state.milestones?.get(r.milestone_id) || r.milestone_id)}` : ""}</small>${r.task_id ? link(state.project, "tasks", esc(r.task_id), r.milestone_id) : ""}</span>${pill(r.state)}</div>`; }).join("")}</div></details>`;
    }).join("") : empty("No responsibilities recorded."));
  }

  function taskCards(state, rows) {
    const grouped = Object.fromEntries(Object.keys(lanes).map(key => [key, []]));
    for (const row of rows) {
      const {task, responsibility: assigned, submissions, decisions, integrations} = row;
      const activation = state.activationIndex.get(row.activation?.activation_id) || row.activation;
      const readiness = taskReadiness(row);
      const problem = activationProblem(activation);
      const [lane, stage, explanation] = taskStage(task.state);
      const submissionLimit = task.metadata?.max_deliverable_revisions;
      const submissionRevision = submissions?.[0]?.revision || 0;
      const budget = Number.isInteger(submissionLimit) ? `${submissionRevision} of ${submissionLimit} submission revisions used${submissionRevision >= submissionLimit && task.state === "AWAITING_REVIEW" ? "; correction budget exhausted. If another correction is needed, operator action is required." : ""}${task.metadata?.operator_correction_granted ? " (includes one operator-authorized revision)" : ""}` : "";
      const next = row.next_action && row.next_action !== "None" ? row.next_action : "";
      const milestone = state.milestones?.get(task.milestone_id) || task.milestone_id;
      const owner = assigned?.owner_id || submissions?.[0]?.worker_id;
      const role = state.agents?.find(a => owner && a.principal_id === owner)?.role || assigned?.owner_role || (owner ? "worker" : "");
        grouped[lane].push(`<details class="cc-row org-record org-task" data-preserve-key="task:${esc(task.task_id)}"><summary><span><strong>${esc(task.title)}</strong>${milestone ? `<small>${esc(milestone)}</small>` : ""}<small>${esc(role ? roleLabel(role) : "Unassigned")} · ${esc(stage)}</small><small>Revisions: ${esc(budget || "Not reported")} · Outcome: ${esc(outcomeText(row))}</small><small>Outstanding: ${esc(readiness ? "Repository readiness blocked" : next || row.waiting_reason || (problem ? problem.title : "None recorded"))}</small>${problem ? pill(problem.title) : ""}</span></summary><div class="cc-stack">
        ${readinessDiagnostics(state, readiness, !activation?.activation_id)}
        ${detail("Specification", task.spec)}${detail("Task ID", task.task_id)}
        ${detail("Task lifecycle", task.state)}${!activation && !readiness ? detail("Execution", explanation) : ""}${detail("Current responsibility", assigned ? `${assigned.owner_id} / ${assigned.kind} / ${assigned.state}` : "No open responsibility reported")}
         ${activation ? `${detail("Runtime activation", activationLabel(activation))}${problem ? problemSummary(activation) : ""}${activationDetails(activation, `task-activation:${task.task_id}`)}` : readiness ? "" : detail("Runtime activation", "Not observed")}
        ${detail("Waiting", row.waiting_reason)}${detail("Next action", next)}${budget ? detail("Correction budget", budget) : ""}
        <h4>Acceptance criteria</h4>${list(task.acceptance_criteria)}<h4>Authorized files</h4>${list(task.authorized_files, file => /\.(md|markdown|txt|rst)$/i.test(file) ? doc(file) : esc(file))}
        <h4>Submissions</h4>${list(submissions, s => `${esc(s.summary)} <code>${esc(s.artifact_ref)}</code><br><small>${esc(s.submission_id)} · revision ${esc(s.revision)}</small>`)}
        <h4>Manager decisions</h4>${list(decisions, d => `${label(d.verdict)}: ${esc(d.feedback)} <small>${esc(d.submission_id)}</small>`)}
        <h4>Git integration</h4>${list(integrations, i => `${pill(i.status)} <small>${esc(i.integration_id)} · submission ${esc(i.submission_id)}</small>${i.merged_commit && i.status === "merged" ? detail("Landed commit", i.merged_commit) : i.candidate_commit ? detail("Candidate commit (not confirmed landed)", i.candidate_commit) : ""}`)}
         <p>${link(state.project, "acceptance", "Milestone verification and Product Owner acceptance", task.milestone_id)}</p></div></details>`);
    }
    const coverage = `${countText(rows.length, "task")} ${state.cursor ? "loaded; more available" : "in scope"}`;
    return panel("Tasks & deliverables", `<div class="org-links"><span class="org-coverage">${coverage}${state.primaryStale ? " (last read)" : ""}</span>${state.milestone ? `${esc(state.milestones?.get(state.milestone) || state.milestone)} · ${sectionLink(state, "tasks", "Show all milestones")}` : ""}</div>${state.agentError ? `<p class="org-coverage">${esc(freshnessText(state))}</p>` : ""}${rows.length ? `<div class="org-board" role="region" aria-label="Task Kanban" tabindex="0">${Object.entries(lanes).filter(([key]) => !["closed", "unknown"].includes(key) || grouped[key].length).map(([key, title]) => `<section class="org-lane" data-lane="${key}" aria-label="${title}"><h4>${title} <span class="org-count">${grouped[key].length}${state.cursor ? " loaded" : ""}</span></h4>${grouped[key].join("") || empty(state.cursor ? "None loaded" : "No tasks")}</section>`).join("")}</div>` : empty("No milestone tasks recorded.")}`);
  }

  function activity(state, rows) {
    const role = state.activityRole || "";
    const milestone = state.activityMilestone || "";
    const principalRole = id => state.principals?.find(item => item.principal_id === id)?.role;
    const filtered = rows.filter(row => { const c = row.communication || row; return (!role || principalRole(c.sender_id) === role || principalRole(c.recipient_id) === role) && (!milestone || c.milestone_id === milestone); });
    const milestones = [...new Set(rows.map(row => (row.communication || row).milestone_id).filter(Boolean))];
    return panel("Engineering activity", `<div class="org-links"><label>Role <select data-org-activity-role><option value="">All roles</option>${[...new Set((state.principals || []).map(item => item.role))].map(item => `<option value="${esc(item)}" ${role === item ? "selected" : ""}>${roleLabel(item)}</option>`).join("")}</select></label>${state.milestone ? link(state.project, "activity", "Clear milestone scope") : `<label>Milestone <select data-org-activity-milestone><option value="">All milestones shown</option>${milestones.map(item => `<option value="${esc(item)}" ${milestone === item ? "selected" : ""}>${esc(state.milestones?.get(item) || item)}</option>`).join("")}</select></label>`}<a href="#jobs-events">Raw jobs & events</a></div>
      ${state.milestone ? detail("Milestone scope", state.milestones?.get(state.milestone) || state.milestone) : ""}${state.cursor ? empty("Filters apply to loaded records. Load more to search the next page.") : ""}
      <div class="cc-feed">${filtered.length ? filtered.map(c => `<article class="cc-row org-record" data-communication="${esc(c.communication_type)}"><header><strong>${esc(c.sender_id)} <small>${label(principalRole(c.sender_id) || "role unknown")}</small> → ${esc(c.recipient_id)} <small>${label(principalRole(c.recipient_id) || "role unknown")}</small></strong><time>${esc(stamp(c.created_at))}</time></header>
         <p>${pill(c.communication_type)}</p><div class="session-message-text">${esc(c.content)}</div>
         <details class="org-diagnostic"><summary>Delivery record</summary>${detail("Delivery", `${c.delivery_state || "not reported"}${c.delivered_at ? ` at ${stamp(c.delivered_at)}` : ""}`)}${detail("Receipt", c.receipt_acknowledged_at ? `acknowledged by ${c.receipt_acknowledged_by || "unreported recipient"} at ${stamp(c.receipt_acknowledged_at)}` : "not acknowledged")}${c.last_error ? detail("Last delivery error", c.last_error) : ""}<small>${[state.milestones?.get(c.milestone_id) || c.milestone_id, c.task_id, c.evidence_id, `Event ${c.related_event_id}`].filter(Boolean).map(esc).join(" · ")}</small></details></article>`).join("") : empty("No loaded communications match these filters.")}</div>`);
  }

  function acceptance(state, rows) {
    return panel("Product Owner acceptance", rows.length ? rows.map((row, index) => {
      const e = row.evidence || row, p = row.package || {}, r = row.responsibility || row.acceptance_responsibility;
      const m = row.milestone || state.active?.milestone || state.active || {};
      const open = r && ["assigned", "acknowledged"].includes(r.state) && r.evidence_id === e.evidence_id && r.evidence_revision === e.evidence_revision;
      const decision = row.decision && row.decision.evidence_id === e.evidence_id && row.decision.evidence_revision === e.evidence_revision ? row.decision : null;
      return `<article class="cc-row org-record"><details data-preserve-key="evidence:${esc(e.evidence_id)}:${esc(e.evidence_revision)}">
         <summary><span><strong>${esc(m.title || "Verification evidence")}</strong><small>Delivered: ${esc(recorded(e.target_tip || e.target_ref))} · Verification: ${esc(e.checks?.length ? `${e.checks.length} checks recorded` : "Not reported")}</small><small>Outstanding: ${esc(decision ? "None recorded" : open ? "Product Owner decision required" : "Acceptance outcome not recorded")}</small></span> ${pill(e.evidence_revision ? `Revision ${e.evidence_revision}` : "Revision unavailable")}${decision ? ` ${pill(`Decision: ${{accept: "Accept", correct: "Request correction"}[decision.verdict] || decision.verdict}`)}` : ""}</summary>
        ${detail("Objective", m.objective)}${detail("Integrated revision", e.target_tip)}${detail("Delivery ref", e.target_ref)}
        <h4>Delivered functionality</h4>${list(Object.entries(p.scope_coverage || {}), ([requirement, submissions]) => `${esc(requirement)}: ${submissions.map(esc).join(", ")}`)}
        <h4>Verification results</h4>${list(e.checks, check => `${esc(check.name)} · ${esc(check.runtime?.status || check.status)} <code>${esc(check.command)}</code><pre>${esc(check.runtime?.output_tail || check.result)}</pre>`)}
        <h4>Manual checks</h4>${list(e.manual_tests, check => `${esc(check.name)} · ${esc(check.status)} · ${esc(check.result)}`)}
        <h4>Known limitations</h4>${list(p.known_limitations)}
        <h4>Exact deliverables</h4>${list(Object.entries(e.submission_revisions || {}), ([id, revision]) => `${esc(id)} · revision ${esc(revision)}`)}
        ${decision ? detail("Decision notes", decision.feedback) : ""}
        ${open ? `<form data-org-accept="${index}"><p>Decision applies to ${esc(e.evidence_id)} at evidence revision ${esc(e.evidence_revision)}.</p>${r.state === "assigned" ? '<button class="secondary" name="action" value="acknowledge">Acknowledge evidence</button>' : `<label>Decision notes <textarea name="feedback" rows="3" required maxlength="4000"></textarea></label><label>Task IDs to reopen (correction only; comma-separated) <input name="tasks"></label><div class="org-links"><button class="primary" name="action" value="accept">Accept exact revision</button><button class="secondary" name="action" value="correct">Request correction</button></div>`}<p role="status" data-org-result></p></form>` : empty("No open acceptance responsibility for this evidence.")}</details></article>`;
    }).join("") : empty("No verified milestone evidence is awaiting acceptance."));
  }

  function draw(state, force = false) {
    if (!force && (state.submitting || state.dialog.open || state.body.querySelector("form[data-org-accept]:focus-within, form[data-dirty]"))) return;
    const {rows, view} = state;
    const content = view === "overview" ? overview(state, rows) : view === "roadmap" ? roadmap(state, rows) : view === "organization" ? organization(state, rows) : view === "tasks" ? taskCards(state, rows) : view === "activity" ? activity(state, rows) : acceptance(state, rows);
    const html = content + (state.cursor ? '<button type="button" class="secondary" data-org-more>Load more records</button>' : "");
    const controls = new Map();
    if (view === "overview") {
      controls.set(".cc-objective", projectControls(state, "project-intervention") + (!state.primaryStale ? deliveryControls(state.active, "overview-delivery") : ""));
      for (const a of state.activations) {
        const r = (state.responsibilities || []).find(row => row.activation?.activation_id === a.activation_id);
        controls.set(`attention:${a.activation_id}`, r && !state.staleSections.has("responsibilities") ? responsibilityControls(state, r, `attention-intervention:${a.activation_id}`) : menu(`attention-intervention:${a.activation_id}`, executionControls(state, a)));
      }
    }
    if (view === "roadmap" && !state.primaryStale) {
      for (const row of rows) {
        const m = row.milestone;
        const scoped = state.staleSections.has("responsibilities") ? [] : (state.responsibilities || []).filter(row => row.responsibility.milestone_id === m.milestone_id && isOpen(row));
        controls.set(`milestone:${m.milestone_id}`, scoped.map(row => `<div>${detail("Responsibility", `${row.responsibility.kind} · ${row.responsibility.owner_id}`)}${responsibilityControls(state, row, `milestone-intervention:${row.responsibility.responsibility_id}`)}</div>`).join("") +
          (!['accepted', 'cancelled', 'completed'].includes(m.status) ? projectControls(state, `milestone-dispatch:${m.milestone_id}`) : "") + deliveryControls(row, `milestone-delivery:${m.milestone_id}`));
      }
    }
    if (view === "organization" && !state.primaryStale) {
      for (const row of rows.filter(isOpen)) {
        const r = row.responsibility;
        const key = `owner:${r.owner_id}`, actions = responsibilityControls(state, row, `responsibility-intervention:${r.responsibility_id}`);
        if (actions) controls.set(key, (controls.get(key) || "") + `<div>${detail("Responsibility", `${r.kind} · ${r.responsibility_id}`)}${actions}</div>`);
      }
    }
    if (view === "tasks" && !state.primaryStale) {
      for (const row of rows) {
        const {task, correction_grant: submission_id} = row;
        const grant = submission_id ? control("grant-correction", "Authorize one more deliverable revision", `${task.title} · ${task.task_id} · ${submission_id}`,
          "Increase this task's revision limit by one. The Manager must still decide the current review and request any correction.", {task_id: task.task_id, submission_id}, "reason") : "";
        const failed = row.integrations?.find(i => ["verification_failed", "failed", "conflict", "v2_unknown"].includes(i.status));
        const diagnostics = failed ? `<details data-preserve-key="integration:${esc(failed.integration_id)}"><summary>Latest failed integration record</summary>${detail("Failure", failed.conflict_notes || failed.failure_class || failed.status)}${detail("Integration", failed.integration_id)}${state.active?.milestone?.milestone_id === task.milestone_id ? deliveryControls(state.active, `task-delivery:${task.task_id}`) : ""}</details>` : "";
        controls.set(`task:${task.task_id}`, responsibilityControls(state, row, `task-intervention:${task.task_id}`) + menu(`task-review-intervention:${task.task_id}`, grant) + diagnostics);
      }
    }
    if (["overview", "organization"].includes(view)) {
      for (const a of state.activations) controls.set(`role-activation:${activationRole(state, a)}:${a.activation_id}`, menu(`role-intervention:${a.activation_id}`, executionControls(state, a)));
    }
    const fingerprint = html + JSON.stringify([...controls]);
    if (!force && fingerprint === state.lastHtml) return;
    const open = new Map([...state.body.querySelectorAll("details[data-preserve-key]")].map(item => [item.dataset.preserveKey, item.open]));
    const focused = document.activeElement;
    const focusAttrs = ["data-org-intervene", "data-org-activity-role", "data-org-activity-milestone", "data-org-more", "data-role-open", "data-org-document", "href"];
    const focusAttr = focusAttrs.find(name => focused?.hasAttribute(name));
    const focusRecord = focused?.closest("details[data-preserve-key]")?.dataset.preserveKey;
    const hadFocus = state.body.contains(focused);
     const boardScroll = state.body.querySelector(".org-board")?.scrollLeft;
     const pageScroll = window.scrollY;
    state.body.innerHTML = html;
    state.lastHtml = fingerprint;
    for (const record of state.body.querySelectorAll(".cc-objective, details[data-preserve-key]")) {
      const extra = controls.get(record.dataset.preserveKey || ".cc-objective");
      if (extra) record.insertAdjacentHTML(record.classList.contains("org-diagnostic") ? "afterend" : "beforeend", extra);
    }
    // Bind the visible controls to the exact response that rendered them.
    state.body.querySelectorAll("form[data-org-accept]").forEach(form => { form._evidenceRow = rows[Number(form.dataset.orgAccept)]; });
    state.body.querySelectorAll("details[data-preserve-key]").forEach(item => { if (open.has(item.dataset.preserveKey)) item.open = open.get(item.dataset.preserveKey); else if (item.querySelector("form[data-org-accept]")) item.open = true; });
    const board = state.body.querySelector(".org-board");
    if (board && boardScroll != null) board.scrollLeft = boardScroll;
     window.scrollTo({top: pageScroll, behavior: "auto"});
    if (hadFocus) {
      const record = focusRecord ? [...state.body.querySelectorAll("details[data-preserve-key]")].find(item => item.dataset.preserveKey === focusRecord) : state.body;
      const target = focusAttr ? [...(record?.querySelectorAll(`[${focusAttr}]`) || [])].find(item => item.getAttribute(focusAttr) === focused.getAttribute(focusAttr)) : focused.matches("summary") ? record?.querySelector(":scope > summary") : focused.matches(".org-board") ? board : null;
      (target || (focused.hasAttribute("data-org-more") ? board : null))?.focus({preventScroll: true});
    }
  }

  async function load(state, append = false) {
    if (state.loading) { await state.loading; if (append) return; }
    if (!valid(state)) return;
    state.loading = loadRecords(state, append);
    try { await state.loading; } finally { state.loading = null; }
  }

  const valid = state => current === state && state.root.isConnected && location.hash === state.hash;
  async function projectSection(state, section, after = "", milestone = "") {
    const params = new URLSearchParams({project_id: state.project, section});
    if (after) params.set("after", after);
    if (milestone) params.set("milestone_id", milestone);
    return request(`/api/organization?${params}`);
  }

  async function loadRecords(state, append) {
    if (!state.projectData) state.status.textContent = "Reading engineering records...";
    try {
      const section = sections[state.view];
      const extra = ({overview: ["principals", "responsibilities", "communications", "evidence"], organization: ["principals", "roadmap"], activity: ["principals", "roadmap"], tasks: ["roadmap"], roadmap: ["evidence", "responsibilities"]}[state.view] || []);
      const supplementary = extra.map(name => projectSection(state, name, "", name === "responsibilities" ? state.milestone : ""));
      // Attach rejection handlers before awaiting the primary projection.
      const related = Promise.allSettled(supplementary);
      const pages = state.pages + (append && state.cursor ? 1 : 0);
      let data = await projectSection(state, section, "", state.milestone);
      const primary = data;
      const rows = [...data.items];
      for (let page = 1; page < pages && data.next_cursor && valid(state); page++) {
        data = await projectSection(state, section, data.next_cursor, state.milestone);
        rows.push(...data.items);
      }
      const taskMilestone = state.view === "overview" && (primary.active_milestone?.milestone || primary.active_milestone)?.milestone_id;
      const scopedTasks = taskMilestone ? Promise.allSettled([projectSection(state, "tasks", "", taskMilestone)]) : [];
      const [extras, [taskResult]] = await Promise.all([related, scopedTasks]);
      if (!valid(state)) return;
      state.primaryStale = false;
      state.projectData = primary.project;
      state.active = primary.active_milestone;
      state.rows = rows;
      state.pages = pages;
      state.cursor = data.next_cursor;
      if (section === "responsibilities") { state.responsibilities = rows; state.cursors.responsibilities = data.next_cursor; }
      if (section === "roadmap") state.milestones = new Map(rows.map(row => [row.milestone.milestone_id, row.milestone.title]));
      extras.forEach((item, index) => {
        const name = extra[index];
        if (item.status !== "fulfilled") { state.staleSections.add(name); return; }
        state.staleSections.delete(name);
        state.cursors[name] = item.value.next_cursor;
        if (name === "roadmap") state.milestones = new Map(item.value.items.map(row => [row.milestone.milestone_id, row.milestone.title]));
        else state[name] = item.value.items;
      });
      if (state.view === "overview") {
        if (state.overviewTaskMilestone !== taskMilestone) {
          state.tasks = undefined;
          state.cursors.tasks = undefined;
          state.taskTitles = undefined;
        }
        state.overviewTaskMilestone = taskMilestone;
        if (taskResult?.status === "fulfilled") {
          state.tasks = taskResult.value.items;
          state.cursors.tasks = taskResult.value.next_cursor;
          state.taskTitles = new Map(state.tasks.map(({task}) => [task.task_id, task.title]));
        }
        if (taskResult?.status === "rejected") state.staleSections.add("tasks");
        else state.staleSections.delete("tasks");
      }
      window.controlCenter?.observeProject(primary.project);
      draw(state);
      state.status.textContent = state.staleSections.size ? "Some related records could not be refreshed. Any earlier observations shown are stale." : "";
    } catch (error) {
      if (!valid(state)) return;
      state.primaryStale = true;
      if (state.projectData) draw(state);
      state.status.textContent = state.projectData ? `Engineering records are stale: ${error.message}. Showing the last successful read.` : `Engineering records unavailable: ${error.message}`;
    }
  }

  async function action(state, name, payload) {
    const {csrf_token} = await request("/api/session-mutation-token"); const key = JSON.stringify([name, payload]); const requestId = state.pending.get(key) || Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join(""); state.pending.set(key, requestId);
    const result = await request(`${name.startsWith("v2/") ? "/api/" : "/api/organization/"}${name}`, {method: "POST", headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf_token, "Idempotency-Key": requestId}, body: JSON.stringify({project_id: state.project, ...payload})});
    state.pending.delete(key);
    return result;
  }

  function openIntervention(state, encoded) {
    const {name, title, subject, consequence, payload, field, max} = JSON.parse(encoded);
    const dialog = state.dialog;
    dialog.innerHTML = `<form><h3 id="org-intervention-title">${esc(title)}</h3>${detail("Affects", subject)}<p>${esc(consequence)}</p>${field ? `<label>${field === "reason" ? "Reason" : "Instructions"}<textarea name="note" rows="4" maxlength="${max}" ${payload.recover_checkpoint ? "" : "required"}></textarea></label>` : ""}<div class="org-links"><button type="submit" class="primary">Confirm</button><button type="button" class="secondary">Back</button></div><p role="status" data-result></p></form>`;
    const form = dialog.querySelector("form"), note = form.elements.note, status = form.querySelector("[data-result]");
    const buttons = [...form.querySelectorAll("button")];
    if (note) {
      note.value = state.drafts.get(encoded) || "";
      note.oninput = () => state.drafts.set(encoded, note.value);
    }
    buttons[1].onclick = () => dialog.close();
    dialog.oncancel = event => { if (state.submitting) event.preventDefault(); };
    dialog.onclose = () => { if (valid(state)) draw(state); };
    form.onsubmit = async event => {
      event.preventDefault();
      if (state.submitting) return;
      if (field && note.required && !note.value.trim()) { status.textContent = "Enter instructions or a reason."; return; }
      state.submitting = true;
      buttons.forEach(button => button.disabled = true);
      if (note) note.readOnly = true;
      status.textContent = "Waiting for runtime confirmation…";
      try {
        const result = await action(state, name, field ? {...payload, [field]: note.value.trim()} : payload);
        if (!valid(state)) return;
        state.drafts.delete(encoded);
        state.intervention = {title, result};
        dialog.close();
        await load(state);
      } catch (error) {
        status.textContent = `${error.message}. The requested result was not confirmed.`;
      } finally {
        state.submitting = false;
        buttons.forEach(button => button.disabled = false);
        if (note) note.readOnly = false;
        if (valid(state)) { interventionResult(state); draw(state); }
      }
    };
    dialog.showModal();
  }

  function interventionResult(state) {
    if (!state.intervention) return;
    const {title, result} = state.intervention;
    const activation = state.activationIndex.get(result.activation?.activation_id) || result.activation;
    const summary = typeof result.ready === "boolean" ? [result.ready ? "Repository ready" : "Repository readiness still blocked",
      result.repository, result.delivery_branch, result.revision, result.prerequisite, result.reason, result.recommendation,
      result.dispatch_requested === true ? "Dispatch requested; worker start not confirmed" : result.dispatch_requested === false ? "Dispatch not requested" : ""].filter(Boolean).join(" · ")
      : activation ? `${activation.activation_id}: ${activation.status}${result.reconciliation?.outcome ? ` (${result.reconciliation.outcome})` : ""}`
      : result.communication_id ? `${result.communication_id}: ${result.delivery_state}; addressed to ${result.recipient_id}`
      : result.retry_event_id ? `Delivery request ${result.retry_event_id}: ${state.active?.milestone?.status === "awaiting_operator_acceptance" ? "verified; awaiting Product Owner acceptance" : state.active?.delivery_failure?.source_event_id === result.retry_event_id ? "failed; inspect delivery evidence" : result.status}`
      : result.task_id ? `${result.task_id}: submission limit ${result.metadata?.max_deliverable_revisions}`
      : result.metadata ? `Dispatch ${result.metadata.execution_suspended ? "suspended" : "resumed"}` : "Runtime request recorded";
    state.root.querySelector("[data-org-intervention-result]").textContent = `${title}: ${summary}`;
  }

  window.organizationView = {
    supports: view => Boolean(sections[view]), openDocument: (...args) => window.controlCenterDocuments.openDocument(...args),
    refresh(root) { if (current?.root === root) load(current); },
    mount(root, project, view, milestone, agents, agentError = "", observation = {}) {
      if (current?.root === root) {
        observeActivations(current, agents, agentError, observation);
        interventionResult(current);
        if (current.projectData && ["overview", "organization", "tasks", "roadmap"].includes(view)) draw(current);
        return;
      }
      root.innerHTML = '<p class="cc-notice" role="status" data-org-status></p><p class="cc-notice" role="status" data-org-intervention-result></p><div data-org-body></div><dialog aria-labelledby="org-intervention-title" class="cc-panel" data-org-dialog></dialog>';
      const state = current = {root, project, view, milestone, hash: location.hash, rows: [], pages: 1, cursors: {}, staleSections: new Set(), pending: new Map(), drafts: new Map(), dialog: root.querySelector("[data-org-dialog]"), body: root.querySelector("[data-org-body]"), status: root.querySelector("[data-org-status]")};
      observeActivations(state, agents, agentError, observation);
      root.addEventListener("change", event => { if (event.target.matches("[data-org-activity-role]")) { state.activityRole = event.target.value; draw(state); } if (event.target.matches("[data-org-activity-milestone]")) { state.activityMilestone = event.target.value; draw(state); } });
      root.addEventListener("input", event => event.target.closest("form[data-org-accept]")?.setAttribute("data-dirty", ""));
      root.addEventListener("click", event => {
        const target = event.target.closest("button");
        if (target?.matches("[data-org-more]")) load(state, true);
        if (target?.hasAttribute("data-org-document")) window.controlCenterDocuments.openDocument(project, target.dataset.orgDocument);
        if (target?.matches("[data-org-intervene]")) openIntervention(state, target.dataset.orgIntervene);
      });
      root.addEventListener("submit", async event => {
        const form = event.target;
        if (!form.matches("[data-org-accept]")) return;
        event.preventDefault();
        const row = form._evidenceRow, name = event.submitter?.value;
        if (state.submitting || !row?.responsibility || !["acknowledge", "accept", "correct"].includes(name)) return;
        const {evidence: e, responsibility: r} = row;
        const payload = {responsibility_id: r.responsibility_id, expected_revision: r.revision};
        if (name !== "acknowledge") Object.assign(payload, {evidence_id: e.evidence_id, evidence_revision: e.evidence_revision, feedback: form.elements.feedback.value});
        if (name === "correct") payload.reopen_task_ids = form.elements.tasks.value.split(",").map(s => s.trim()).filter(Boolean);
        const status = form.querySelector("[data-org-result]"), buttons = [...form.querySelectorAll("button")];
        state.submitting = true;
        buttons.forEach(button => button.disabled = true);
        try {
          await action(state, name, payload);
          await load(state);
          if (!valid(state)) return;
          form.removeAttribute("data-dirty");
          draw(state, true);
          state.status.textContent ||= "Decision recorded.";
        } catch (error) { status.textContent = `${error.message}. Decision not confirmed; reopen Acceptance to check the latest evidence before retrying.`; }
        finally { state.submitting = false; buttons.forEach(button => button.disabled = false); }
      });
      load(state);
    }
  };
  setInterval(() => { if (current && valid(current) && !current.loading && !current.submitting) load(current); }, 10000);
})();
