/* Project-centric workspace layered on the accepted monitoring viewer. */
(function () {
  let snapshot = null;
  let scopedOverview = null;
  let operationalHistory = null;
  let projectRoute = null;
  let baseRender = window.render;
  let customPage = false;
  const escText = value => String(value ?? "Unavailable").replace(/[&<>"']/g, char => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[char]));
  const fmtText = value => value ? new Date(value).toLocaleString([], {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"}) : "Unavailable";
  const stateKey = project => `ecc:project-state:${project}`;
  const projectState = project => { try { return JSON.parse(localStorage.getItem(stateKey(project)) || "{}") || {}; } catch (_) { return {}; } };
  const saveProjectState = (project, patch) => { try { localStorage.setItem(stateKey(project), JSON.stringify({...projectState(project), ...patch})); } catch (_) {} };
  const route = () => {
    const parts = location.hash.slice(1).split("/");
    return parts[0] === "project" && parts[1] ? {id: decodeURIComponent(parts[1]), view: parts[2] || "overview"} : null;
  };
  const currentProject = () => (snapshot?.projects || []).find(project => project.project_id === projectRoute?.id);
  const jobsEvents = () => [...(snapshot?.jobs || []).map(job => ({kind: "job", ts: job.created_at, id: job.job_id, project_id: job.project_id, label: job.task || job.description || job.job_id, status: job.state})), ...(snapshot?.events || []).map(event => ({kind: "event", ts: event.ts, id: event.id, project_id: event.project_id, label: event.description || event.kind, status: event.severity}))].sort((a, b) => String(b.ts || "").localeCompare(String(a.ts || "")));

  const projectFetchBase = window.fetch.bind(window);
  window.fetch = async function (input, init) {
    let request = input;
    const activeProject = localStorage.getItem("ecc:active-project");
    if (activeProject && typeof input === "string" && (input.includes("/api/session-overview") || input.includes("/api/session-monitor")) && !input.includes("project_id=")) request = `${input}${input.includes("?") ? "&" : "?"}project_id=${encodeURIComponent(activeProject)}`;
    const response = await projectFetchBase(request, init);
    const url = String(request);
    if (response.ok && url.includes("/api/snapshot")) snapshot = await response.clone().json().catch(() => snapshot);
    if (response.ok && url.includes("/api/session-overview")) scopedOverview = await response.clone().json().catch(() => scopedOverview);
    return response;
  };

  function projectsView() {
    const projects = snapshot?.projects || [];
    return `<div class="section-head"><div><h2>Projects</h2><p>Registered engineering projects and authoritative runtime evidence.</p></div><span class="pill">${projects.length} registered</span></div><div class="grid two-col">${projects.map(project => {
      const tasks = (snapshot.tasks || []).filter(task => task.project_id === project.project_id);
      const jobs = (snapshot.jobs || []).filter(job => job.project_id === project.project_id);
      const approvals = (snapshot.approvals || []).filter(item => item.project_id === project.project_id);
      return `<article class="card project-card"><div class="panel-title"><div><h3>${escText(project.name || project.project_id)}</h3><div class="meta mono">${escText(project.project_id)}</div></div><span class="pill">${tasks.length} tasks</span></div><p class="muted">${escText(project.repo_path || "Repository unavailable")}</p><div class="metric-line"><span>Current milestone</span><b>${escText(project.milestone || "Unavailable")}</b></div><div class="metric-line"><span>Active jobs</span><b>${jobs.filter(job => job.state === "RUNNING").length}</b></div><div class="metric-line"><span>Pending approvals</span><b>${approvals.length}</b></div><button class="primary" data-project-open="${escText(project.project_id)}">Open project workspace</button></article>`;
    }).join("") || '<div class="card empty">No registered projects were returned by the runtime.</div>'}</div>`;
  }

  function sessionComposer(project, models) {
    const saved = projectState(project.project_id);
    const luna = models.find(model => model.id === "openai/gpt-5.6-luna");
    const defaultModel = saved.model || luna?.id || models[0]?.id || "";
    return `<section class="card chief-composer" data-project-composer><div><strong>New Chief Engineer Session</strong><small>${escText(project.name)} is bound to ${escText(project.repo_path || "the registered repository")}</small></div><div class="chief-compose-row"><label>Model<select id="project-model">${models.map(model => `<option value="${escText(model.id)}" ${model.id === defaultModel ? "selected" : ""}>${escText(model.name)} · ${escText(model.id)}</option>`).join("") || '<option value="">No authorized models available</option>'}</select></label><label>Session name <input id="project-title" maxlength="200" value="${escText(saved.title || "")}" placeholder="Optional session name"></label></div><p class="session-muted">Execution mode: configured Chief Engineer OpenCode session</p><textarea id="project-prompt" rows="8" maxlength="20000" placeholder="Describe the engineering work...">${escText(saved.text || "")}</textarea><button class="primary" id="project-start">Start Session</button><p class="session-muted" id="project-status"></p></section>`;
  }

  function projectView() {
    const project = currentProject();
    if (!project) return '<div class="card empty">This project is not registered or is no longer available.</div>';
    const view = projectRoute.view;
    const roles = scopedOverview?.agents || [];
    const chief = roles.find(agent => agent.role === "chief_engineer") || {};
    const sessions = chief.sessions || [];
    const tasks = (snapshot?.tasks || []).filter(task => task.project_id === project.project_id);
    const jobs = (snapshot?.jobs || []).filter(job => job.project_id === project.project_id);
    const events = (snapshot?.events || []).filter(event => event.project_id === project.project_id);
    const tabs = ["overview", "sessions", "tasks", "activity"].map(tab => `<button class="secondary ${view === tab ? "active" : ""}" data-project-tab="${tab}">${tab === "tasks" ? "Milestones and Tasks" : tab[0].toUpperCase() + tab.slice(1)}</button>`).join("");
    let body = `<div class="grid kpis"><div class="card kpi"><div class="kpi-label">Repository</div><div class="kpi-value mono">${escText(project.repo_path || "Unavailable")}</div></div><div class="card kpi"><div class="kpi-label">Current milestone</div><div class="kpi-value">${escText(project.milestone || "Unavailable")}</div></div><div class="card kpi"><div class="kpi-label">Active jobs</div><div class="kpi-value">${jobs.filter(job => job.state === "RUNNING").length}</div></div><div class="card kpi"><div class="kpi-label">Known blockers</div><div class="kpi-value">${tasks.filter(task => task.state === "BLOCKED").length}</div></div></div>`;
    if (view === "sessions") body += `${sessionComposer(project, chief.models || [])}<div class="section-head"><div><h3>Chief Engineer sessions</h3><p>Only sessions with an explicit project association are shown.</p></div></div><div class="card">${sessions.map(session => `<button class="worker-row" data-session-open="${escText(session.id)}"><div class="grow"><strong>${escText(session.title)}</strong><small>${escText(session.id)} · ${fmtText(session.updated_at)}</small></div><span class="pill">${escText(session.model || "Model unavailable")}</span></button>`).join("") || '<div class="empty">No Chief Engineer sessions are associated with this project.</div>'}</div>`;
    else if (view === "tasks") body += `<div class="grid two-col">${tasks.map(task => `<article class="card"><div class="panel-title"><h3>${escText(task.title)}</h3><span class="pill">${escText(task.state)}</span></div><p>${escText(task.spec)}</p><small>${escText(task.worker_id || "No assigned worker")}</small></article>`).join("") || '<div class="card empty">No tasks are registered for this project.</div>'}</div>`;
    else if (view === "activity") body += `<div class="card">${events.map(event => `<div class="activity-row"><span class="pill">${escText(event.severity || event.kind)}</span><div class="grow"><strong>${escText(event.description || event.kind)}</strong><small>${fmtText(event.ts)} · ${escText(event.entity_id)}</small></div></div>`).join("") || '<div class="empty">No project-specific activity is available.</div>'}</div>`;
    else body += `<div class="grid two-col"><div class="card"><h3>Engineering status</h3><p class="muted">Status is limited to authoritative task, job, approval, and event records.</p><div class="metric-line"><span>Registered tasks</span><b>${tasks.length}</b></div><div class="metric-line"><span>Assigned resources</span><b>${new Set(tasks.map(task => task.worker_id).filter(Boolean)).size || "Unavailable"}</b></div></div><div class="card"><h3>Recent project activity</h3>${events.slice(0, 8).map(event => `<div class="activity-row"><span class="pill">${escText(event.severity || event.kind)}</span><div class="grow"><strong>${escText(event.description || event.kind)}</strong><small>${fmtText(event.ts)}</small></div></div>`).join("") || '<div class="empty">No project-specific activity is available.</div>'}</div></div>`;
    return `<button class="back-link" data-page="projects">← Projects</button><div class="section-head"><div><p class="eyebrow">PROJECT WORKSPACE</p><h2>${escText(project.name)}</h2><p>${escText(project.project_id)} · ${escText(project.repo_path || "Repository unavailable")}</p></div><span class="pill">${escText(project.metadata?.orchestration_mode || "status unavailable")}</span></div><div class="toolbar project-tabs">${tabs}</div>${body}`;
  }

  function jobsEventsView() {
    const source = operationalHistory || snapshot || {};
    const rows = [...(source.jobs || []).map(job => ({kind: "job", ts: job.created_at, id: job.job_id, project_id: job.project_id, label: job.task || job.description || job.job_id, status: job.state})), ...(source.events || []).map(event => ({kind: "event", ts: event.ts, id: event.id, project_id: event.project_id, label: event.description || event.kind, status: event.severity}))].sort((a, b) => String(b.ts || "").localeCompare(String(a.ts || "")));
    const unavailable = source.unavailable || [];
    return `<div class="section-head"><div><h2>Jobs & Events</h2><p>Authoritative runtime history, fetched independently from slower telemetry sources.</p></div><span class="pill ${unavailable.length ? "warn" : "good"}">${unavailable.length ? `Unavailable: ${unavailable.join(", ")}` : `${rows.length} records`}</span></div><div class="toolbar"><select id="activity-project"><option value="">All projects</option>${(snapshot?.projects || []).map(project => `<option value="${escText(project.project_id)}">${escText(project.name)}</option>`).join("")}</select><select id="activity-kind"><option value="">Jobs and events</option><option value="job">Jobs</option><option value="event">Events</option></select></div><div class="card" id="activity-table">${rows.map(row => `<div class="activity-row" data-project="${escText(row.project_id || "")}" data-kind="${row.kind}"><span class="pill">${row.kind === "job" ? escText(row.status) : "EVENT"}</span><div class="grow"><strong>${escText(row.label)}</strong><small>${escText(row.id)} · ${fmtText(row.ts)} · ${escText(row.project_id || "Unassigned")}</small></div></div>`).join("") || `<div class="empty">${unavailable.length ? "History is currently unavailable; no replacement records were created." : "No jobs or events have been recorded."}</div>`}</div>`;
  }

  function renderCustom() {
    const hash = location.hash.slice(1);
    projectRoute = route();
    if (hash === "projects") { customPage = true; document.querySelector("#page-title").textContent = "Projects"; document.querySelector("#content").innerHTML = projectsView(); return; }
    if (projectRoute) {
      customPage = true;
      document.querySelector("#page-title").textContent = `${currentProject()?.name || "Project"} Workspace`;
      document.querySelector("#content").innerHTML = projectView();
      if (!scopedOverview) fetch(`/api/session-overview?project_id=${encodeURIComponent(projectRoute.id)}`, {credentials: "same-origin"}).then(response => response.ok ? response.json() : null).then(value => { if (value && projectRoute?.id === route()?.id) { scopedOverview = value; renderCustom(); } });
      return;
    }
    if (hash === "jobs-events") { customPage = true; document.querySelector("#page-title").textContent = "Jobs & Events"; document.querySelector("#content").innerHTML = jobsEventsView(); if (!operationalHistory) fetch("/api/jobs-events", {credentials: "same-origin", cache: "no-store"}).then(response => response.ok ? response.json() : null).then(value => { if (value && location.hash === "#jobs-events") { operationalHistory = value; renderCustom(); } }); return; }
    customPage = false;
  }

  if (typeof baseRender === "function") {
    window.render = function () {
      const hash = location.hash.slice(1);
      if (hash === "projects" || hash.startsWith("project/") || hash === "jobs-events") { if (snapshot && !customPage) renderCustom(); return; }
      baseRender();
      if (hash === "projects") renderCustom();
    };
  }
  window.addEventListener("hashchange", () => { projectRoute = route(); if (projectRoute || location.hash === "#projects" || location.hash === "#jobs-events") { scopedOverview = null; renderCustom(); } });
  document.addEventListener("click", event => {
    const jobsButton = event.target.closest?.('[data-page="jobs"]');
    if (jobsButton) { event.preventDefault(); event.stopPropagation(); location.hash = "jobs-events"; renderCustom(); }
  }, true);
  document.addEventListener("click", event => {
    const projectButton = event.target.closest?.("[data-project-open]");
    if (projectButton) { location.hash = `project/${encodeURIComponent(projectButton.dataset.projectOpen)}/overview`; return; }
    const sessionButton = event.target.closest?.("[data-session-open]");
    if (sessionButton && projectRoute) { localStorage.setItem("ecc:active-project", projectRoute.id); localStorage.setItem("ecc:active-session", sessionButton.dataset.sessionOpen); location.hash = "session-monitor"; return; }
    const tab = event.target.closest?.("[data-project-tab]");
    if (tab && projectRoute) { location.hash = `project/${encodeURIComponent(projectRoute.id)}/${tab.dataset.projectTab}`; return; }
    if (event.target.closest?.('[data-page="projects"]')) { location.hash = "projects"; return; }
    if (event.target.closest?.('[data-page="jobs"]')) { location.hash = "jobs-events"; return; }
    const start = event.target.closest?.("#project-start");
    if (start) startProjectSession();
  });
  document.addEventListener("change", event => {
    if (event.target.id === "activity-project" || event.target.id === "activity-kind") {
      const project = document.querySelector("#activity-project").value, kind = document.querySelector("#activity-kind").value;
      document.querySelectorAll("#activity-table [data-project]").forEach(row => { row.hidden = Boolean((project && row.dataset.project !== project) || (kind && row.dataset.kind !== kind)); });
    }
    if (event.target.id === "project-model" && projectRoute) saveProjectState(projectRoute.id, {model: event.target.value});
  });
  document.addEventListener("input", event => {
    if (projectRoute && event.target.id === "project-prompt") saveProjectState(projectRoute.id, {text: event.target.value});
    if (projectRoute && event.target.id === "project-title") saveProjectState(projectRoute.id, {title: event.target.value});
    if (projectRoute && event.target.id === "project-prompt") window.__projectComposerFocus = {start: event.target.selectionStart, end: event.target.selectionEnd};
  });
  async function startProjectSession() {
    const project = currentProject(), prompt = document.querySelector("#project-prompt"), model = document.querySelector("#project-model"), title = document.querySelector("#project-title"), status = document.querySelector("#project-status");
    if (!project || !prompt || !model || !status) return;
    if (!prompt.value.trim()) { status.textContent = "Enter a prompt first. Draft preserved."; prompt.focus(); return; }
    status.textContent = "Validating project and model...";
    try {
      const check = await fetch(`/api/chief-engineer/preflight?project_id=${encodeURIComponent(project.project_id)}&model=${encodeURIComponent(model.value)}`, {credentials: "same-origin"});
      if (!check.ok) throw new Error((await check.json().catch(() => ({}))).error?.message || "Authorization preflight failed");
      const token = await fetch("/api/session-mutation-token", {credentials: "same-origin"}).then(response => response.json());
      const headers = {"Content-Type": "application/json", "X-CSRF-Token": token.csrf_token, "Idempotency-Key": crypto.randomUUID ? crypto.randomUUID() : makeFallbackId()};
      const createdResponse = await fetch("/api/chief-engineer/session", {method: "POST", credentials: "same-origin", headers, body: JSON.stringify({project_id: project.project_id, model: model.value, title: title.value})});
      if (!createdResponse.ok) throw new Error((await createdResponse.json().catch(() => ({}))).error?.message || "Session creation failed");
      const created = await createdResponse.json();
      headers["Idempotency-Key"] = crypto.randomUUID ? crypto.randomUUID() : makeFallbackId();
      const promptResponse = await fetch("/api/chief-engineer/prompt", {method: "POST", credentials: "same-origin", headers, body: JSON.stringify({session_id: created.session.id, project_id: project.project_id, model: model.value, text: prompt.value})});
      if (!promptResponse.ok) throw new Error((await promptResponse.json().catch(() => ({}))).error?.message || "Initial prompt was not accepted");
      saveProjectState(project.project_id, {text: "", title: title.value, model: model.value, session_id: created.session.id});
      status.textContent = "Session and initial prompt accepted.";
      if (window.loadSessionOverview) window.loadSessionOverview();
       localStorage.setItem("ecc:active-project", project.project_id);
       localStorage.setItem("ecc:active-session", created.session.id);
       scopedOverview = null;
       location.hash = "session-monitor";
    } catch (error) { status.textContent = `${error.message || "Submission failed"}. Draft preserved.`; }
  }
  function makeFallbackId() { const bytes = new Uint8Array(16); crypto.getRandomValues(bytes); return [...bytes].map(value => value.toString(16).padStart(2, "0")).join(""); }
  const projectObserver = new MutationObserver(() => {
    const hash = location.hash.slice(1);
    const activeProject = localStorage.getItem("ecc:active-project");
     if (hash === "projects" || hash.startsWith("project/") || hash === "jobs-events") { if (!customPage && snapshot) renderCustom(); }
    const jobs = document.querySelector('[data-page="jobs"]'); if (jobs && jobs.textContent !== "▤Jobs & Events") { jobs.textContent = "▤Jobs & Events"; }
    const events = document.querySelector('[data-page="events"]'); if (events) events.hidden = true;
    if (location.hash === "#session-monitor" && activeProject) {
      const projectSelect = document.querySelector("#chief-project");
      if (projectSelect) { projectSelect.value = activeProject; projectSelect.disabled = true; }
    }
    if (projectRoute && window.__projectComposerFocus) {
      const prompt = document.querySelector("#project-prompt");
      if (prompt && document.activeElement !== prompt) { prompt.focus(); prompt.setSelectionRange(window.__projectComposerFocus.start, window.__projectComposerFocus.end); }
    }
  });
  projectObserver.observe(document.body, {childList: true, subtree: true});
})();
