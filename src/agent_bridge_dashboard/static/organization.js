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
  const statusClass = value => { const text = String(value || "").toLowerCase(); return text.includes("complete") || text === "accepted" || text === "healthy" ? "good" : text.includes("block") || text.includes("fail") || text.includes("suspend") ? "bad" : text.includes("wait") || text.includes("review") || text.includes("assigned") ? "warn" : ""; };
  const pill = value => `<span class="pill ${statusClass(value)}">${label(value || "Not recorded")}</span>`;
  const roleLabel = role => ({chief_engineer: "Chief Engineer", engineering_manager: "Engineering Manager", worker_a: "Worker A", worker_b: "Worker B"}[role] || label(role));
  const responsibility = row => row.responsibility || row;
  const isOpen = row => ["assigned", "acknowledged"].includes(responsibility(row).state);
  const kind = task => ({RUNNING: "Active work", READY: "Ready & queued", QUEUED: "Ready & queued", PENDING_DEPS: "Waiting", AWAITING_REVIEW: "Pending review", AWAITING_INTEGRATION: "Waiting", BLOCKED: "Blocked", COMPLETED: "Completed"}[task.state] || label(task.state));
  const sectionLink = (state, view, title) => link(state.project, view, title);
  let current;

  async function request(path, options) {
    const response = await fetch(path, {cache: "no-store", credentials: "same-origin", ...options});
    const value = await response.json();
    if (!response.ok) throw new Error(value.error?.message || value.message || `Request failed (${response.status})`);
    return value;
  }

  function roadmap(state, rows) {
    return panel("Milestone roadmap", rows.length ? rows.map(row => {
      const m = row.milestone || row;
      const dependencies = row.depends_on || m.depends_on || [];
      return `<details class="cc-row org-record" data-preserve-key="milestone:${esc(m.milestone_id)}" ${m.milestone_id === state.milestone ? "open" : ""}><summary><span><strong>${esc(m.title)}</strong><small>${esc(m.objective || "Objective not recorded")}</small></span>${pill(row.display_status || m.status)}</summary><div class="cc-stack">${detail("Lifecycle", m.status)}${detail("Revision", m.revision)}${detail("Waiting", row.waiting_reason)}${detail("Next action", row.next_action)}${detail("Acceptance progress", m.status === "accepted" ? "Milestone accepted by the Product Owner" : "No Product Owner acceptance for this milestone")}<h4>Scope</h4>${list(m.scope)}<h4>Exclusions</h4>${list(m.exclusions)}<h4>Dependencies</h4>${list(dependencies, id => link(state.project, "roadmap", esc(state.milestones?.get(id) || id), id))}<h4>Required deliverables</h4>${list(m.required_deliverables)}<h4>Verification requirements</h4>${list(m.verification_requirements)}<p>Acceptance policy: ${label(m.acceptance_policy)}. Only the Product Owner can accept current evidence.</p><p class="org-links">${link(state.project, "tasks", "Tasks & deliverables", m.milestone_id)} ${link(state.project, "activity", "Communications", m.milestone_id)} ${link(state.project, "acceptance", "Review evidence", m.milestone_id)}</p></div></details>`;
    }).join("") : empty("No V2 milestones registered."));
  }

  function overview(state, rows) {
    const active = state.active?.milestone || state.active;
    const metadata = state.projectData?.metadata || {};
    const evidence = state.evidence?.find(item => item.milestone?.milestone_id === active?.milestone_id && isOpen(item));
    const pending = (state.responsibilities || []).filter(row => isOpen(row) && ["review", "acceptance"].includes(responsibility(row).kind));
    const verified = evidence && Object.keys(evidence.evidence.submission_revisions || {}).length;
    const communications = (state.communications || []).slice(-3).reverse();
     return `<div class="cc-columns">${panel("Current engineering objective", `<div class="cc-heading-row"><h4>${esc(active?.title || "No active milestone")}</h4>${active ? pill(state.active.display_status || active.status) : ""}</div><p>${esc(active?.objective || "No active milestone objective has been recorded.")}</p>${active || metadata.suspension_reason ? detail("Waiting", state.active?.waiting_reason || metadata.suspension_reason) : ""}${active ? detail("Next action", state.active?.next_action) : ""}${verified != null ? detail("Verification", `${verified} deliverable revisions in the current evidence; Product Owner acceptance pending`) : ""}`, "cc-objective")}${panel("Operator attention", `${pending.map(item => { const r = responsibility(item); return `<div class="cc-mini"><strong>${label(r.kind)}</strong><span>${esc(r.owner_id)} · ${label(r.state)}</span></div>`; }).join("") || empty(state.responsibilities ? "No open reviews in the records shown." : "Review records not observed.")}${state.cursors?.responsibilities ? '<p class="muted">Showing a bounded slice of responsibilities.</p>' : ""}${sectionLink(state, "acceptance", "Review acceptance evidence")}`)}</div>${agents(state)}${activationPanel(state)}<div class="cc-columns">${panel("Roadmap summary", rows.slice(0, 5).map(row => `<div class="cc-mini">${link(state.project, "roadmap", esc(row.milestone.title), row.milestone.milestone_id)}${pill(row.display_status || row.milestone.status)}</div>`).join("") || empty("No milestones registered."))}${panel("Engineering activity", communications.map(row => `<div class="cc-mini"><span><strong>${esc(row.sender_id)} → ${esc(row.recipient_id)}</strong><small>${esc(row.content)}</small></span>${pill(row.communication_type)}</div>`).join("") || empty(state.communications ? "No engineering communications recorded." : "Communications not observed."))}</div>`;
  }

  function activationPanel(state) {
    const rows = state.activations || [];
    if (!rows.length) return panel("Activation diagnostics", empty("No activation records observed."));
    return panel("Activation diagnostics", rows.slice(0, 12).map((a, i) => {
      const checks = a.reconciliation?.checks || {};
      const checkText = Object.keys(checks).length ? Object.entries(checks).map(([k, v]) => `${label(k)}: ${v ? "passed" : "failed"}`).join(" · ") : "Reconciliation checks not run";
      const eligible = a.status === "ambiguous" && Object.keys(checks).length === 0;
      const retry = a.status === "stopped" && a.outcome === "operator-authorized ambiguous execution reconciliation";
      return `<article class="cc-row org-record"><div class="cc-heading-row"><strong>${esc(a.principal_id)} · ${esc(a.activation_id)}</strong>${pill(a.status)}</div><small>${esc(a.outcome || "No terminal outcome")}</small><p class="muted">${esc(checkText)}</p>${eligible ? `<button type="button" class="secondary" data-org-activation-reconcile="${i}">Authorize retirement</button>` : ""}${retry ? `<button type="button" class="secondary" data-org-activation-retry="${i}">Retry responsibility</button>` : ""}</article>`;
    }).join(""));
  }

  function agents(state) {
    return panel("Engineering team", `<div class="cc-team">${roles.map(role => {
      const agent = state.agents?.find(item => item.role === role);
      const activation = [...(state.activations || []), ...(agent?.activations || [])].filter(item => item.role === role).sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")))[0];
      const people = (state.principals || []).filter(p => p.role === role && !role.startsWith("worker_"));
      const rows = (state.responsibilities || []).filter(row => isOpen(row) && people.some(p => p.principal_id === responsibility(row).owner_id));
      const queuesKnown = people.length && state.responsibilities && !state.cursors?.responsibilities;
      const endpoint = state.agentError ? "Observation stale" : agent?.endpoint_reachable === true || agent?.status === "available" ? "Endpoint reachable" : agent?.endpoint_reachable === false || agent?.status === "disconnected" ? "Endpoint unreachable" : "Endpoint not observed";
       return `<button class="cc-role" type="button" data-role-open="${role}"><span class="cc-role-title"><strong>${roleLabel(role)}</strong><span aria-hidden="true">↗</span></span><small>${esc(agent?.configured_model || activation?.model || "Configured model not reported")}</small><span>${esc(endpoint)}</span><small>Execution: ${esc(activation?.status || "not observed")}</small><small>${activation?.session_id ? `Activation ${esc(activation.activation_id)} · session ${esc(activation.session_id)}` : agent?.sessions?.length ? "Authorized session available" : endpoint === "Endpoint reachable" ? "No bound session" : "Session availability unknown"}</small>${rows[0] ? `<small>${label(responsibility(rows[0]).kind)} · ${esc(responsibility(rows[0]).owner_id)}</small>` : ""}<small>${queuesKnown ? `${rows.filter(row => responsibility(row).state === "acknowledged").length} acknowledged · ${rows.filter(row => responsibility(row).state === "assigned").length} assigned · ${rows.filter(row => responsibility(row).kind === "review").length} open reviews` : role.startsWith("worker_") ? "Worker principal mapping not reported" : "Queue totals not observed"}</small></button>`;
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
    return panel("Tasks & deliverables", rows.length ? rows.map((row, index) => { const task = row.task || row; const decisions = row.decisions || row.reviews || []; return `<details class="cc-row org-record" data-preserve-key="task:${esc(task.task_id || index)}"><summary><strong>${esc(task.title)}</strong> ${pill(task.state)}</summary><div class="cc-stack">${detail("Specification", task.spec)}<small>${esc(task.task_id)}</small>${detail("Assigned to", row.responsibility?.owner_id || row.current_responsibility?.owner_id)}${detail("Waiting", row.waiting_reason)}${detail("Next action", row.next_action)}<h4>Acceptance criteria</h4>${list(task.acceptance_criteria)}<h4>Authorized files</h4>${list(task.authorized_files, file => /\.(md|markdown|txt|rst)$/i.test(file) ? doc(file) : esc(file))}<h4>Submissions</h4>${list(row.submissions, item => { const s = item.submission || item; return `${esc(s.summary)} <code>${esc(s.artifact_ref)}</code><br><small>${esc(s.submission_id)} · revision ${esc(s.revision)}</small>`; })}<h4>Manager decisions</h4>${list(decisions, d => `${label(d.verdict)}: ${esc(d.feedback)} <small>${esc(d.submission_id)}</small>`)}<h4>Git integration</h4>${list(row.integrations, item => { const result = item.integration || item; return `${label(result.status)} <code>${esc(result.merged_commit || item.candidate_commit || result.integration_id)}</code>`; })}<p>${link(state.project, "acceptance", "Milestone verification and acceptance", task.milestone_id)}</p></div></details>`; }).join("") : empty("No milestone tasks recorded."));
  }

  function activity(state, rows) {
    const role = state.activityRole || "";
    const milestone = state.activityMilestone || "";
    const principalRole = id => state.principals?.find(item => item.principal_id === id)?.role;
    const filtered = rows.filter(row => { const c = row.communication || row; return (!role || principalRole(c.sender_id) === role || principalRole(c.recipient_id) === role) && (!milestone || c.milestone_id === milestone); });
    const milestones = [...new Set(rows.map(row => (row.communication || row).milestone_id).filter(Boolean))];
    return panel("Engineering activity", `<div class="org-links"><label>Role <select data-org-activity-role><option value="">All roles</option>${[...new Set((state.principals || []).map(item => item.role))].map(item => `<option value="${esc(item)}" ${role === item ? "selected" : ""}>${roleLabel(item)}</option>`).join("")}</select></label><label>Milestone <select data-org-activity-milestone><option value="">All milestones shown</option>${milestones.map(item => `<option value="${esc(item)}" ${milestone === item ? "selected" : ""}>${esc(state.milestones?.get(item) || item)}</option>`).join("")}</select></label><a href="#jobs-events">Raw jobs & events</a></div><div class="cc-feed">${filtered.length ? filtered.map(row => { const c = row.communication || row; return `<article class="cc-row org-record" data-communication="${esc(c.communication_type)}"><header><strong>${esc(c.sender_id)} <small>${label(principalRole(c.sender_id) || "role unknown")}</small> → ${esc(c.recipient_id)} <small>${label(principalRole(c.recipient_id) || "role unknown")}</small></strong><time>${esc(stamp(c.created_at))}</time></header><p>${pill(c.communication_type)} ${pill(c.delivery_state)}</p><div class="session-message-text">${esc(c.content)}</div><small>${[state.milestones?.get(c.milestone_id) || c.milestone_id, c.task_id, c.evidence_id].filter(Boolean).map(esc).join(" · ")} · Event ${esc(c.related_event_id)} · Receipt ${c.receipt_acknowledged_at ? "acknowledged" : "not acknowledged"}</small></article>`; }).join("") : empty("No durable communications match these filters.")}</div>`);
  }

  function acceptance(state, rows) {
    return panel("Product Owner acceptance", rows.length ? rows.map((row, index) => {
      const e = row.evidence || row, p = row.package || {}, r = row.responsibility || row.acceptance_responsibility;
      const m = row.milestone || state.active?.milestone || state.active || {};
      const open = r && ["assigned", "acknowledged"].includes(r.state) && r.evidence_id === e.evidence_id && r.evidence_revision === e.evidence_revision;
      const decision = row.decision && row.decision.evidence_id === e.evidence_id && row.decision.evidence_revision === e.evidence_revision ? row.decision : null;
      return `<article class="cc-row org-record"><details data-preserve-key="evidence:${esc(e.evidence_id)}:${esc(e.evidence_revision)}">
        <summary><strong>${esc(m.title || "Verification evidence")}</strong> ${pill(e.evidence_revision ? `Revision ${e.evidence_revision}` : "Revision unavailable")}${decision ? ` ${pill(`Decision: ${{accept: "Accept", correct: "Request correction"}[decision.verdict] || decision.verdict}`)}` : ""}</summary>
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
    if (!force && (state.submitting || state.body.querySelector("form[data-org-accept]:focus-within, form[data-dirty]"))) return;
    const {rows, view} = state;
    const content = view === "overview" ? overview(state, rows) : view === "roadmap" ? roadmap(state, rows) : view === "organization" ? organization(state, rows) : view === "tasks" ? taskCards(state, rows) : view === "activity" ? activity(state, rows) : acceptance(state, rows);
    const html = content + (state.cursor ? '<button type="button" class="secondary" data-org-more>Load more records</button>' : "");
    if (!force && html === state.lastHtml) return;
    const open = new Map([...state.body.querySelectorAll("details[data-preserve-key]")].map(item => [item.dataset.preserveKey, item.open]));
    const focused = document.activeElement;
    const filter = ["data-org-activity-role", "data-org-activity-milestone"].find(name => focused?.hasAttribute(name));
    state.body.innerHTML = html;
    state.lastHtml = html;
    // Bind the visible controls to the exact response that rendered them.
    state.body.querySelectorAll("form[data-org-accept]").forEach(form => { form._evidenceRow = rows[Number(form.dataset.orgAccept)]; });
    state.body.querySelectorAll("details[data-preserve-key]").forEach(item => { if (open.has(item.dataset.preserveKey)) item.open = open.get(item.dataset.preserveKey); else if (item.querySelector("form[data-org-accept]")) item.open = true; });
    if (filter) state.body.querySelector(`[${filter}]`)?.focus({preventScroll: true});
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
      const extra = ({overview: ["principals", "responsibilities", "communications", "evidence"], organization: ["principals", "roadmap"], activity: ["principals", "roadmap"], tasks: ["roadmap"], roadmap: ["evidence"]}[state.view] || []);
      const supplementary = Promise.allSettled(extra.map(name => projectSection(state, name)));
       let data = await projectSection(state, section, append ? state.cursor : "", state.milestone);
       const activations = await request(`/api/v2/activations?project_id=${encodeURIComponent(state.project)}`).catch(() => ({activations: []}));
      const primary = data;
      let rows = append ? [...state.rows, ...data.items] : [...data.items];
      if (append) state.pages++;
      else for (let page = 1; page < state.pages && data.next_cursor && valid(state); page++) {
        data = await projectSection(state, section, data.next_cursor, state.milestone);
        rows.push(...data.items);
      }
      const extras = await supplementary;
      if (!valid(state)) return;
       state.projectData = primary.project;
       state.activations = activations.activations || [];
      state.active = primary.active_milestone;
      state.rows = rows;
      state.cursor = data.next_cursor;
      if (section === "responsibilities") { state.responsibilities = rows; state.cursors.responsibilities = data.next_cursor; }
      if (section === "roadmap") state.milestones = new Map(rows.map(row => [row.milestone.milestone_id, row.milestone.title]));
      extras.forEach((item, index) => {
        if (item.status !== "fulfilled") return;
        const name = extra[index];
        state.cursors[name] = item.value.next_cursor;
        if (name === "roadmap") state.milestones = new Map(item.value.items.map(row => [row.milestone.milestone_id, row.milestone.title]));
        else state[name] = item.value.items;
      });
      window.controlCenter?.observeProject(primary.project);
      draw(state);
      state.status.textContent = extras.some(item => item.status === "rejected") ? "Some related records are unavailable; earlier observations are retained." : "";
    } catch (error) { if (valid(state)) state.status.textContent = `Engineering records unavailable: ${error.message}`; }
  }

  async function action(state, name, payload) {
    const {csrf_token} = await request("/api/session-mutation-token"); const key = JSON.stringify([name, payload]); const requestId = state.pending.get(key) || Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join(""); state.pending.set(key, requestId);
    await request(`/api/organization/${name}`, {method: "POST", headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf_token, "Idempotency-Key": requestId}, body: JSON.stringify({project_id: state.project, ...payload})}); state.pending.delete(key);
  }

  window.organizationView = {
    supports: view => Boolean(sections[view]), openDocument: (...args) => window.controlCenterDocuments.openDocument(...args),
    refresh(root) { if (current?.root === root) load(current); },
    mount(root, project, view, milestone, agents, agentError = "") {
      if (current?.root === root) { Object.assign(current, {agents, agentError}); if (current.projectData && ["overview", "organization"].includes(view)) draw(current); return; }
      root.innerHTML = '<p class="cc-notice" role="status" data-org-status></p><div data-org-body></div>';
      const state = current = {root, project, view, milestone, agents, agentError, hash: location.hash, rows: [], pages: 1, cursors: {}, pending: new Map(), body: root.querySelector("[data-org-body]"), status: root.querySelector("[data-org-status]")};
      root.addEventListener("change", event => { if (event.target.matches("[data-org-activity-role]")) { state.activityRole = event.target.value; draw(state); } if (event.target.matches("[data-org-activity-milestone]")) { state.activityMilestone = event.target.value; draw(state); } });
      root.addEventListener("input", event => event.target.closest("form[data-org-accept]")?.setAttribute("data-dirty", ""));
       root.addEventListener("click", async event => { const target = event.target.closest("button"); if (target?.matches("[data-org-more]")) load(state, true); if (target?.hasAttribute("data-org-document")) window.controlCenterDocuments.openDocument(project, target.dataset.orgDocument); const reconcile = target?.dataset.orgActivationReconcile; const retry = target?.dataset.orgActivationRetry; if (reconcile != null || retry != null) { const activation = state.activations[Number(reconcile ?? retry)]; if (!activation || state.submitting) return; state.submitting = true; target.disabled = true; try { if (reconcile != null) await request("/api/v2/activation-reconcile", {method: "POST", headers: {"Content-Type": "application/json", "X-CSRF-Token": (await request("/api/session-mutation-token")).csrf_token, "Idempotency-Key": crypto.randomUUID()}, body: JSON.stringify({project_id: state.project, activation_id: activation.activation_id})}); else await request("/api/v2/activation-retry", {method: "POST", headers: {"Content-Type": "application/json", "X-CSRF-Token": (await request("/api/session-mutation-token")).csrf_token, "Idempotency-Key": crypto.randomUUID()}, body: JSON.stringify({project_id: state.project, activation_id: activation.activation_id})}); await load(state); } catch (error) { state.status.textContent = `Recovery not confirmed: ${error.message}`; } finally { state.submitting = false; target.disabled = false; } } });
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
