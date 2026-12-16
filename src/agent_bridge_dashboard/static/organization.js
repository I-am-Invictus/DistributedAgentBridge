/* Authoritative milestone views; the session workspace owns its own DOM. */
(function () {
  const sections = {overview: "roadmap", tasks: "tasks", roadmap: "roadmap", organization: "responsibilities", activity: "communications", acceptance: "evidence"};
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const label = value => esc(String(value ?? "").replaceAll("_", " "));
  const list = (items, render = esc) => items?.length ? `<ul>${items.map(x => `<li>${render(x)}</li>`).join("")}</ul>` : `<p class="muted">None recorded</p>`;
  const panel = (title, body) => `<section class="workspace-section org-section"><h3>${title}</h3>${body}</section>`;
  const route = (project, view, milestone = "") => `#project/${encodeURIComponent(project)}/${view}${milestone ? `/${encodeURIComponent(milestone)}` : ""}`;
  const link = (project, view, title, milestone) => `<a href="${route(project, view, milestone)}">${title}</a>`;
  const detail = (name, value) => `<p><strong>${name}</strong> ${esc(value || "Not recorded")}</p>`;
  const stamp = value => value ? new Date(value).toLocaleString() : "Not recorded";
  const doc = path => `<button type="button" class="secondary" data-org-document="${esc(path)}">Open ${esc(path)}</button>`;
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
      return `<details class="org-record" ${m.milestone_id === state.milestone ? "open" : ""}><summary><strong>${esc(m.title)}</strong> <span class="pill">${label(row.display_status || m.status)}</span> <small>Revision ${esc(m.revision)}</small></summary>
        ${detail("Objective", m.objective)}${detail("Waiting", row.waiting_reason)}${detail("Next action", row.next_action)}
        <h4>Scope</h4>${list(m.scope)}<h4>Exclusions</h4>${list(m.exclusions)}<h4>Dependencies</h4>${list(row.depends_on || m.depends_on, id => link(state.project, "roadmap", esc(id), id))}
        <h4>Required deliverables</h4>${list(m.required_deliverables)}<h4>Verification requirements</h4>${list(m.verification_requirements)}
        <p>Acceptance policy: ${label(m.acceptance_policy)}. Only the Product Owner can accept the current evidence.</p>
        <p class="org-links">${link(state.project, "tasks", "Tasks & deliverables", m.milestone_id)} ${link(state.project, "activity", "Communications", m.milestone_id)} ${link(state.project, "acceptance", "Review & verification evidence", m.milestone_id)}</p></details>`;
    }).join("") : '<p class="muted">No V2 milestones registered.</p>');
  }

  function responsibilities(state, rows) {
    const principals = state.principals || [];
    const roles = ["chief_engineer", "engineering_manager", "worker"];
    return panel("Engineering organization", `<label>Role <select data-org-role>${roles.map(role => `<option value="${role}" ${state.role === role ? "selected" : ""}>${label(role)}</option>`).join("")}</select></label>` +
      principals.filter(p => p.role === state.role).map(p => `<p><strong>${esc(p.principal_id)}</strong> <small>Configured principal</small></p>`).join("") +
      rows.filter(row => (row.responsibility || row).role === state.role || principals.some(p => p.role === state.role && p.principal_id === (row.responsibility || row).owner_id)).map(row => {
      const r = row.responsibility || row;
      return `<article class="org-record"><strong>${label(r.kind)} · ${esc(r.owner_id)}</strong> <span class="pill">${label(r.state)}</span><p>${esc(row.waiting_reason || "")}</p>${detail("Next action", row.next_action)}${detail("Task", row.task?.title || r.task_id)}<small>${esc(r.responsibility_id)} · revision ${esc(r.revision)}</small><p>${link(state.project, "tasks", "See task and decisions", r.milestone_id)}</p></article>`;
    }).join("") + `<p>${link(state.project, "sessions", "Open live and historical sessions")}</p>`);
  }

  function taskCards(state, rows) {
    return panel("Tasks & deliverables", rows.length ? rows.map(row => {
      const task = row.task || row;
      const submissions = row.submissions || [];
      const decisions = row.decisions || row.reviews || [];
      return `<details class="org-record"><summary><strong>${esc(task.title)}</strong> <span class="pill">${label(task.state)}</span></summary><p>${esc(task.spec)}</p><small>${esc(task.task_id)}</small>
        ${detail("Assigned to", row.responsibility?.owner_id || row.current_responsibility?.owner_id)}${detail("Waiting", row.waiting_reason)}${detail("Next action", row.next_action)}
        <h4>Acceptance criteria</h4>${list(task.acceptance_criteria)}<h4>Authorized files</h4>${list(task.authorized_files, file => /\.(md|markdown|txt|rst)$/i.test(file) ? doc(file) : esc(file))}
        <h4>Submissions</h4>${list(submissions, item => { const s = item.submission || item; return `${esc(s.summary)} <code>${esc(s.artifact_ref)}</code><br><small>${esc(s.submission_id)} · revision ${esc(s.revision)}</small>`; })}
        <h4>Manager decisions</h4>${list(decisions, d => `${label(d.verdict)}: ${esc(d.feedback)} <small>${esc(d.submission_id)}</small>`)}
        <h4>Git integration</h4>${list(row.integrations, i => { const result = i.integration || i; return `${label(result.status)} <code>${esc(result.merged_commit || i.candidate_commit || result.integration_id)}</code>`; })}
        <p>${link(state.project, "acceptance", "Milestone verification and acceptance", task.milestone_id)}</p></details>`;
    }).join("") : '<p class="muted">No milestone tasks recorded.</p>');
  }

  function activity(rows) {
    return panel("Engineering activity", rows.length ? rows.map(row => {
      const c = row.communication || row;
      return `<article class="session-message org-record"><header><strong>${esc(c.sender_id)} to ${esc(c.recipient_id)}</strong> <span class="pill">${label(c.delivery_status || c.delivery_state || c.status)}</span> <time>${esc(stamp(c.created_at))}</time></header><p>${label(c.communication_type)}</p><div class="session-message-text">${esc(c.content)}</div><p class="muted">${[c.milestone_id, c.task_id, c.evidence_id].filter(Boolean).map(esc).join(" · ")}</p><small>Receipt ${c.receipt_acknowledged_at ? "acknowledged" : "not acknowledged"} · Source ${esc(c.related_event_id)}</small></article>`;
    }).join("") : '<p class="muted">No durable engineering communications recorded. Runtime events are not conversations.</p>');
  }

  function acceptance(state, rows) {
    return panel("Product Owner acceptance", rows.length ? rows.map((row, index) => {
      const e = row.evidence || row;
      const p = row.package || {};
      const r = row.responsibility || row.acceptance_responsibility;
      const m = row.milestone || state.active?.milestone || state.active || {};
      const current = r && ["assigned", "acknowledged"].includes(r.state) && r.evidence_id === e.evidence_id && r.evidence_revision === e.evidence_revision;
      return `<article class="org-record"><h4>${esc(m.title || "Verification evidence")} · revision ${esc(e.evidence_revision)}</h4>${detail("Objective", m.objective)}${detail("Integrated revision", e.target_tip)}${detail("Delivery ref", e.target_ref)}
        <h4>Delivered functionality</h4>${list(Object.entries(p.scope_coverage || {}), ([requirement, submissions]) => `${esc(requirement)}: ${submissions.map(esc).join(", ")}`)}
        <h4>Verification results</h4>${list(e.checks, check => `${esc(check.name)} · ${esc(check.runtime?.status || check.status)} <code>${esc(check.command)}</code><pre>${esc(check.runtime?.output_tail || check.result)}</pre>`)}
        <h4>Manual checks</h4>${list(e.manual_tests, check => `${esc(check.name)} · ${esc(check.status)} · ${esc(check.result)}`)}<h4>Known limitations</h4>${list(p.known_limitations)}
        <h4>Exact deliverables</h4>${list(Object.entries(e.submission_revisions || {}), ([id, revision]) => `${esc(id)} · revision ${esc(revision)}`)}
        ${row.decision ? detail("Prior decision", row.decision.verdict) : ""}${current ? `<form data-org-accept="${index}"><p>Decision applies to ${esc(e.evidence_id)} at evidence revision ${esc(e.evidence_revision)}.</p>${r.state === "assigned" ? '<button class="secondary" name="action" value="acknowledge">Acknowledge evidence</button>' : `<label>Decision notes <textarea name="feedback" rows="3" required maxlength="4000"></textarea></label><label>Task IDs to reopen (correction only; comma-separated) <input name="tasks"></label><div class="org-links"><button class="primary" name="action" value="accept">Accept exact revision</button><button class="secondary" name="action" value="correct">Request correction</button></div>`}<p role="status" data-org-result></p></form>` : '<p class="muted">No open acceptance responsibility for this evidence.</p>'}</article>`;
    }).join("") : '<p class="muted">No verified milestone evidence is awaiting acceptance.</p>');
  }

  function draw(state) {
    const rows = state.rows;
    const active = state.active?.milestone || state.active;
    const metadata = state.projectData?.metadata || {};
    const projectStatus = state.view === "overview" ? panel("Current engineering objective", `<p class="eyebrow">ISOLATED V2 WORKSPACE</p><h4>${esc(active?.title || "No active milestone")}</h4>${detail("Objective", active?.objective)}${detail("Lifecycle", state.active?.display_status || active?.status)}${detail("Waiting", state.active?.waiting_reason || metadata.suspension_reason)}${detail("Next action", state.active?.next_action || "Open Sessions to direct the Chief Engineer")}
      <div class="org-links"><button type="button" class="${metadata.execution_suspended ? "primary" : "secondary"}" data-org-suspension>${metadata.execution_suspended ? "Resume execution" : "Suspend execution"}</button>${doc("README.md")}</div><p role="status" data-org-control-result></p>`) : "";
    const agents = state.view === "overview" ? panel("Model configuration & observed activity", (state.agents || []).map(a => `<article class="org-record"><strong>${esc(a.display_name)}</strong>${detail("Configured model", a.configured_model)}${detail("Endpoint observation", a.status)}${detail("Latest project session", a.sessions?.[0]?.title)}${link(state.project, "sessions", "View sessions")}</article>`).join("") || '<p class="muted">No configured agents observed.</p>') : "";
    const views = {overview: () => roadmap(state, rows), roadmap: () => roadmap(state, rows), tasks: () => taskCards(state, rows), organization: () => responsibilities(state, rows), activity: () => activity(rows), acceptance: () => acceptance(state, rows)};
    state.body.innerHTML = projectStatus + agents + views[state.view]() + (state.cursor ? '<button type="button" class="secondary" data-org-more>Load more</button>' : "");
  }

  async function load(state, append = false) {
    if (state.loading) return;
    state.loading = true;
    state.status.textContent = "Loading engineering records…";
    try {
      const query = new URLSearchParams({project_id: state.project, section: sections[state.view]});
      if (state.milestone) query.set("milestone_id", state.milestone);
      if (append && state.cursor) query.set("after", state.cursor);
      const requests = [request(`/api/organization?${query}`)];
      if (state.view === "organization" && !state.principals) requests.push(request(`/api/organization?project_id=${encodeURIComponent(state.project)}&section=principals`));
      const [data, principals] = await Promise.all(requests);
      if (current !== state || !state.root.isConnected) return;
      state.projectData = data.project;
      state.active = data.active_milestone;
      state.rows = append ? state.rows.concat(data.items) : data.items;
      state.cursor = data.next_cursor;
      if (principals) state.principals = principals.items;
      draw(state);
      state.status.textContent = "";
    } catch (error) {
      if (current === state && state.root.isConnected) state.status.textContent = `Engineering records unavailable: ${error.message}`;
    } finally { state.loading = false; }
  }

  async function action(state, name, payload) {
    const {csrf_token} = await request("/api/session-mutation-token");
    const key = JSON.stringify([name, payload]);
    const requestId = state.pending.get(key) || Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join("");
    state.pending.set(key, requestId);
    await request(`/api/organization/${name}`, {method: "POST", headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf_token, "Idempotency-Key": requestId}, body: JSON.stringify({project_id: state.project, ...payload})});
    state.pending.delete(key);
  }

  function renderMarkdown(content) {
    // Text is always HTML-escaped; no embedded HTML, remote images, or active links.
    let code = false;
    const output = [];
    for (const line of content.split("\n")) {
      if (line.startsWith("```")) { code = !code; output.push(code ? "<pre><code>" : "</code></pre>"); continue; }
      if (code) { output.push(esc(line) + "\n"); continue; }
      const heading = line.match(/^(#{1,6})\s+(.+)$/);
      output.push(heading ? `<h${heading[1].length}>${esc(heading[2])}</h${heading[1].length}>` : line ? `<p>${esc(line).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")}</p>` : "");
    }
    return output.join("") + (code ? "</code></pre>" : "");
  }

  async function openDocument(project, path, role = "", sessionId = "") {
    const navigation = location.hash;
    const dialog = document.createElement("dialog");
    dialog.className = "org-document";
    dialog.innerHTML = '<form method="dialog"><button class="secondary">Close</button></form><h3>Repository document</h3><p role="status">Loading document…</p><div data-doc-content></div>';
    document.querySelectorAll("dialog.org-document").forEach(item => item.close());
    document.body.append(dialog);
    dialog.addEventListener("close", () => dialog.remove());
    window.addEventListener("hashchange", () => { if (dialog.open) dialog.close(); }, {once: true});
    dialog.showModal();
    const status = dialog.querySelector("[role=status]");
    try {
      const query = new URLSearchParams({project_id: project, path, role, session_id: sessionId});
      const data = await request(`/api/document?${query}`);
      if (!dialog.open || navigation !== location.hash) return;
      dialog.querySelector("h3").textContent = data.path;
      const body = dialog.querySelector("[data-doc-content]");
      body.innerHTML = `<p class="muted">${esc(data.directory)} @ <code>${esc(data.revision)}</code></p><div class="org-links"><button class="secondary" data-doc-copy>Copy raw content</button><a class="secondary" data-doc-download>Download</a></div>${data.format === "markdown" ? `<section aria-label="Rendered Markdown">${renderMarkdown(data.content)}</section>` : ""}<details ${data.format === "text" ? "open" : ""}><summary>Raw content</summary><pre>${esc(data.content)}</pre></details>`;
      const url = URL.createObjectURL(new Blob([data.content], {type: "text/plain;charset=utf-8"}));
      dialog.addEventListener("close", () => URL.revokeObjectURL(url), {once: true});
      const download = body.querySelector("[data-doc-download]");
      download.href = url;
      download.download = data.path.split("/").pop();
      body.querySelector("[data-doc-copy]").onclick = async () => {
        try { await navigator.clipboard.writeText(data.content); status.textContent = "Copied raw content."; }
        catch (_) { status.textContent = "Clipboard unavailable. Open Raw content to select and copy."; }
      };
      status.textContent = "";
    } catch (error) { if (dialog.open) status.textContent = error.message; }
  }

  window.organizationView = {
    supports: view => Boolean(sections[view]), openDocument,
    mount(root, project, view, milestone, agents) {
      if (current?.root === root) {
        if (agents && current.agents !== agents) {
          current.agents = agents;
          if (view === "overview" && current.projectData) draw(current);
        }
        return;
      }
      root.innerHTML = '<div class="org-links"><button class="secondary" data-org-reload>Refresh engineering records</button></div><p role="status" data-org-status></p><div data-org-body></div>';
      const state = current = {root, project, view, milestone, agents, rows: [], role: "chief_engineer", pending: new Map(), body: root.querySelector("[data-org-body]"), status: root.querySelector("[data-org-status]")};
      root.addEventListener("change", event => { if (event.target.matches("[data-org-role]")) { state.role = event.target.value; draw(state); root.querySelector("[data-org-role]")?.focus(); } });
      root.addEventListener("click", async event => {
        const target = event.target.closest("button");
        if (!target) return;
        if (target.matches("[data-org-reload], [data-org-more]")) load(state, target.hasAttribute("data-org-more"));
        if (target.hasAttribute("data-org-document")) openDocument(project, target.dataset.orgDocument);
        if (target.hasAttribute("data-org-suspension")) {
          const metadata = state.projectData.metadata || {};
          const suspended = !metadata.execution_suspended;
          const status = root.querySelector("[data-org-control-result]");
          target.disabled = true;
          try { await action(state, "suspension", {suspended, expected_revision: metadata.execution_revision || 0, reason: suspended ? "Product Owner suspended execution" : "Product Owner resumed execution"}); await load(state); }
          catch (error) { status.textContent = `${error.message}. Refresh before retrying.`; }
          finally { target.disabled = false; }
        }
      });
      root.addEventListener("submit", async event => {
        const form = event.target;
        if (!form.matches("[data-org-accept]")) return;
        event.preventDefault();
        const row = state.rows[Number(form.dataset.orgAccept)];
        const e = row.evidence || row, r = row.responsibility || row.acceptance_responsibility;
        const name = event.submitter?.value;
        if (!["acknowledge", "accept", "correct"].includes(name)) return;
        const payload = {responsibility_id: r.responsibility_id, expected_revision: r.revision};
        if (name !== "acknowledge") Object.assign(payload, {evidence_id: e.evidence_id, evidence_revision: e.evidence_revision, feedback: form.elements.feedback.value});
        if (name === "correct") payload.reopen_task_ids = form.elements.tasks.value.split(",").map(s => s.trim()).filter(Boolean);
        const status = form.querySelector("[data-org-result]");
        const buttons = [...form.querySelectorAll("button")];
        buttons.forEach(b => b.disabled = true);
        try { await action(state, name, payload); await load(state); }
        catch (error) { status.textContent = `${error.message}. No decision is shown as confirmed; refresh the evidence before retrying.`; }
        finally { buttons.forEach(b => b.disabled = false); }
      });
      load(state);
    },
  };
})();
