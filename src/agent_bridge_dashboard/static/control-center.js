/* V2 project shell and project-scoped session workspace. */
(() => {
  const tabs = {overview: "Overview", roadmap: "Roadmap", organization: "Organization", tasks: "Tasks", activity: "Activity", acceptance: "Acceptance", sessions: "Sessions"};
  const roles = {chief_engineer: "Chief Engineer", engineering_manager: "Engineering Manager", worker_a: "Worker A", worker_b: "Worker B"};
  const roleName = role => Object.hasOwn(roles, role) ? roles[role] : role === "worker" ? "Worker (slot not reported)" : role;
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const query = (path, params) => `/api/${path}?${new URLSearchParams(params)}`;
  const route = (id, view, role = "") => `#project/${encodeURIComponent(id)}/${view}${role ? `/${encodeURIComponent(role)}` : ""}`;
  const read = (key, fallback) => { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch (_) { return fallback; } };
  const save = (key, value) => { try { localStorage.setItem(key, JSON.stringify(value)); } catch (_) {} };
  const requestId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, "0")).join("");
  let active;
  const mounted = state => Boolean(state && active === state && state.root.isConnected && state.hash === location.hash);
  const scrolls = new Map();
  const sending = new Set();
  const uncertaintyKey = state => `ecc:prompt-uncertain:${state.id}`;

  async function request(url, options) {
    const response = await fetch(url, {cache: "no-store", credentials: "same-origin", ...options});
    const value = await response.json().catch(() => ({}));
    if (!response.ok) throw Object.assign(new Error(value.error?.message || `Request failed (${response.status})`), {status: response.status});
    return value;
  }

  async function mutate(name, body, key = requestId()) {
    const {csrf_token} = await request("/api/session-mutation-token");
    return request(`/api/${name}`, {method: "POST", headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf_token, "Idempotency-Key": key}, body: JSON.stringify(body)});
  }

  async function openRegistrationSetup() {
    if (document.querySelector("[data-cc-registration][open]")) return;
    const dialog = document.createElement("dialog");
    dialog.className = "org-document";
    dialog.dataset.ccRegistration = "";
    dialog.setAttribute("aria-labelledby", "cc-register-title");
    dialog.innerHTML = `<header class="cc-doc-header"><h3 id="cc-register-title">Register project</h3><button type="button" class="secondary">Close</button></header><form class="cc-doc-body cc-project-form"><label>Project name <input name="name" required maxlength="80"></label><fieldset><legend>Repository</legend><label><input type="radio" name="registration_mode" value="new" checked> Create a runtime-managed repository</label><label><input type="radio" name="registration_mode" value="existing"> Use an existing Git repository</label></fieldset><p data-managed-description>The runtime creates the repository in its managed location with the delivery branch <code>delivery</code>.</p><fieldset data-existing-repository hidden disabled><legend>Existing repository</legend><label>Selected server directory <input name="repo_path" readonly></label><button type="button" class="secondary" data-registration-browse>Browse server directories</button><div data-registration-browser hidden></div><label>Delivery branch <input name="delivery_branch" value="delivery" required></label></fieldset><p>Hierarchical orchestration is selected. Registration provisions the scoped engineering organization but does not start milestones, agents, or model inference.</p><button class="primary">Register and provision</button><p role="status" data-setup-status></p><a data-setup-link hidden>Open project</a></form>`;
    const form = dialog.querySelector("form"), status = form.querySelector("[data-setup-status]"), browser = form.querySelector("[data-registration-browser]"), close = dialog.querySelector("header button"), link = form.querySelector("[data-setup-link]");
    const existing = form.querySelector("[data-existing-repository]"), submit = form.querySelector("button.primary");
    let pending = false, registered = false, lastBody, key;
    const updateMode = () => {
      const managed = form.elements.registration_mode.value === "new";
      existing.hidden = managed;
      existing.disabled = managed || pending || registered;
      form.querySelector("[data-managed-description]").hidden = !managed;
    };
    for (const radio of form.elements.registration_mode) radio.onchange = updateMode;
    const browse = async path => {
      const value = await request(query("registration/browse", {path: path || ""}));
      browser.hidden = false; browser.dataset.path = value.path;
      browser.innerHTML = `<div class="registration-browser-head"><strong>${esc(value.path)}</strong><button type="button" class="secondary" data-select-registration>Use this directory</button>${value.parent ? `<button type="button" class="secondary" data-registration-path="${esc(value.parent)}">Parent</button>` : ""}</div>${value.roots?.length > 1 ? `<div class="org-links">${value.roots.map(root => `<button type="button" class="secondary" data-registration-path="${esc(root)}">${esc(root)}</button>`).join("")}</div>` : ""}<div class="registration-list">${(value.entries || []).map(item => `<button type="button" class="registration-entry" data-registration-path="${esc(item.path)}"><strong>${esc(item.name)}</strong><small>${item.repository ? "Git repository" : "Directory"}</small></button>`).join("") || '<p class="empty">No permitted subdirectories.</p>'}</div>`;
    };
    browser.addEventListener("click", async event => {
      const entry = event.target.closest("[data-registration-path]");
      try {
        if (entry) await browse(entry.dataset.registrationPath);
        if (event.target.closest("[data-select-registration]")) {
          form.elements.repo_path.value = browser.dataset.path;
          browser.hidden = true;
          status.textContent = "";
        }
      } catch (error) { status.textContent = error.message; }
    });
    form.querySelector("[data-registration-browse]").onclick = () => browse("").catch(error => { status.textContent = error.message; });
    close.onclick = () => dialog.close(); dialog.addEventListener("close", () => dialog.remove());
    dialog.addEventListener("cancel", event => { if (pending) event.preventDefault(); });
    link.onclick = () => dialog.close();
    form.onsubmit = async event => {
      event.preventDefault();
      if (pending || registered) return;
      const body = {mode: "hierarchical", ...Object.fromEntries(new FormData(form))};
      if (body.registration_mode === "new") { body.repo_path = ""; body.delivery_branch = "refs/heads/delivery"; }
      else if (!body.repo_path) { status.textContent = "Browse and select an approved server directory first."; return; }
      const serialized = JSON.stringify(body);
      if (serialized !== lastBody) { lastBody = serialized; key = requestId(); }
      pending = true;
      form.elements.name.disabled = close.disabled = submit.disabled = true;
      for (const radio of form.elements.registration_mode) radio.disabled = true;
      updateMode();
      status.textContent = "Registering and provisioning the engineering organization...";
      try {
        const {project} = await mutate("projects/register", body, key);
        registered = true;
        const readiness = project.metadata?.repository_readiness;
        status.textContent = ["Registered and provisioned. No engineering work was started.",
          readiness?.ready === true ? "Repository ready." : readiness?.ready === false ? "Repository readiness blocked." : "Repository readiness not reported.",
          `Repository: ${readiness?.repository || project.repo_path}`, readiness?.delivery_branch && `Delivery branch: ${readiness.delivery_branch}`,
          readiness?.revision && `Revision: ${readiness.revision}`, readiness?.prerequisite && `Prerequisite: ${readiness.prerequisite}`,
          readiness?.reason, readiness?.recommendation].filter(Boolean).join(" ");
        link.href = route(project.project_id, "overview"); link.hidden = false;
        await load();
      } catch (error) {
        if (!registered) status.textContent = error.message;
      } finally {
        pending = false;
        close.disabled = false;
        form.elements.name.disabled = submit.disabled = registered;
        for (const radio of form.elements.registration_mode) radio.disabled = registered;
        updateMode();
      }
    };
    document.querySelector("#app").append(dialog); dialog.showModal();
  }

  function openProjectSetup(projects) {
    if (!projects) { openRegistrationSetup(); return; }
    if (document.querySelector("[data-cc-project-setup][open]")) return;
    const dialog = document.createElement("dialog");
    dialog.className = "org-document";
    dialog.dataset.ccProjectSetup = "";
    dialog.setAttribute("aria-labelledby", "cc-project-setup-title");
    dialog.innerHTML = `<header class="cc-doc-header"><h3 id="cc-project-setup-title">Configure orchestration mode</h3><button type="button" class="secondary">Close</button></header><form class="cc-doc-body cc-project-form"><label>Project <select name="project_id" required></select></label><p data-current-mode></p><label>Orchestration mode <select name="mode"><option value="direct">Direct</option><option value="hierarchical">Hierarchical</option><option value="graph-autonomous">Graph-autonomous</option></select></label><button class="primary">Save mode</button><p role="status" data-setup-status></p><a data-setup-link hidden>Open project</a></form>`;
    const form = dialog.querySelector("form"), submit = form.querySelector("button"), close = dialog.querySelector("header button");
    const status = form.querySelector("[data-setup-status]"), link = form.querySelector("[data-setup-link]");
    let pending = false;
    const select = form.elements.project_id;
    select.replaceChildren(new Option("Choose a project", ""), ...projects.map(project => new Option(project.name || project.project_id, project.project_id)));
    select.onchange = () => {
      const mode = projects.find(project => project.project_id === select.value)?.metadata?.orchestration_mode;
      form.querySelector("[data-current-mode]").textContent = `Current mode: ${mode || "not reported"}`;
      if (mode) form.elements.mode.value = mode;
    };
    close.onclick = () => dialog.close();
    dialog.addEventListener("cancel", event => { if (pending) event.preventDefault(); });
    dialog.addEventListener("close", () => dialog.remove());
    link.onclick = () => dialog.close();
    form.onsubmit = async event => {
      event.preventDefault();
      if (pending || submit.disabled) return;
      const body = Object.fromEntries(new FormData(form));
      pending = true;
      for (const field of form.elements) field.disabled = true;
      close.disabled = true;
      status.textContent = "Saving mode…";
      let confirmed = false;
      try {
        const result = await mutate("projects/mode", body);
        if (!result.accepted || !result.project?.project_id) throw new Error("No project acknowledgement received");
        confirmed = true;
        status.textContent = "Orchestration mode saved.";
        await load();
        if (data?.projects?.some(project => project.project_id === result.project.project_id)) {
          link.href = route(result.project.project_id, "overview");
          link.hidden = false;
        } else status.textContent += " The refreshed portfolio does not list it yet.";
      } catch (error) {
        status.textContent = `${error.message}. Check the current mode before retrying.`;
      } finally {
        pending = false;
        close.disabled = false;
        if (!confirmed) for (const field of form.elements) field.disabled = false;
      }
    };
    document.querySelector("#app").append(dialog);
    dialog.showModal();
  }

  function updateChrome(snapshot) {
    document.querySelector("#nav-mode").textContent = snapshot.mode === "live" ? "Live mode" : snapshot.mode === "mock" ? "Mock mode" : "Mode unknown";
    document.querySelector("#freshness").textContent = snapshot.stale ? "Some sources stale" : snapshot.refreshed_at ? `Updated ${new Date(snapshot.refreshed_at).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"})}` : "No refresh observed";
    const project = location.hash.startsWith("#project/") && location.hash.split("/")[1];
    document.querySelector("#app").classList.toggle("cc-project-page", Boolean(project && snapshot.v2_projects?.some(id => encodeURIComponent(id) === project)));
    if (active && mounted(active)) syncHeader(active);
  }

  function syncHeader(state) {
    const metadata = state.project.metadata || {};
    const status = state.root.querySelector("[data-project-execution-status]");
    const revision = metadata.execution_revision;
    const known = typeof metadata.execution_suspended === "boolean" || state.projectObserved;
    const suspended = metadata.execution_suspended === true;
    status.textContent = suspended ? "Suspended" : known ? "Execution enabled" : "Execution not observed";
    status.className = `pill ${suspended ? "warn" : known ? "good" : ""}`;
    const live = state.root.querySelector("[data-cc-connection]");
     const connected = state.projectObserved === true && !state.projectError;
     live.textContent = state.projectError ? "Sources degraded" : connected ? "Runtime connected" : "Runtime status unknown";
     live.className = `pill ${state.projectError ? "warn" : connected ? "good" : ""}`;
     const button = state.root.querySelector("[data-cc-suspension]");
    button.textContent = suspended ? "Resume execution" : "Suspend execution";
     button.disabled = state.mutating || state.projectError || !state.projectObserved;
     button.dataset.revision = revision ?? 0;
     const activation = state.root.querySelector("[data-cc-activation]");
     if (activation) {
       const enabled = metadata.activation_enabled === true;
       activation.textContent = enabled ? "Disable activation" : "Enable activation";
       activation.disabled = state.mutating || state.projectError || !state.projectObserved;
       activation.dataset.enabled = String(enabled);
     }
  }

  function observeProject(project) {
    if (!active || !mounted(active) || active.id !== project?.project_id) return;
    active.project = project;
    active.projectObserved = true;
    active.projectError = false;
    syncHeader(active);
    if (active.session) syncSession(active);
  }

  async function observe(state) {
    if (state.observing) return;
    state.observing = true;
    const operations = [request(query("session-overview", {project_id: state.id})).then(view => {
      if (!mounted(state)) return;
      state.isolated = view.isolated === true;
      if (!view.activations_unavailable || !state.activations) {
        state.agents = view.agents || [];
        state.activations = view.activations || [];
      }
      state.chiefConfigured = view.chief_turn_configured;
      state.activationError = view.activations_unavailable === true;
      state.rolesError = view.execution_roles_unavailable === true;
      if (!state.activationError) state.activationRefresh = view.observed_at || new Date().toISOString();
      state.agentError = "";
      if (state.session) syncSession(state);
      else window.organizationView.mount(state.body, state.id, state.view, state.filter, state.agents,
        state.activationError ? "Activation history unavailable" : state.rolesError ? "Execution role configuration unavailable" : "",
        {activations: state.activations, refreshedAt: state.activationRefresh});
    }).catch(error => {
      if (!mounted(state)) return;
      state.agentError = error.message;
      if (state.session) syncSession(state);
      else window.organizationView.mount(state.body, state.id, state.view, state.filter, state.agents, state.agentError);
    })];
    if (state.session) operations.push(observeExecution(state), pollHistory(state));
    await Promise.all(operations);
    state.observing = false;
  }

  async function observeExecution(state) {
    try {
      const result = await request(query("organization", {project_id: state.id, section: "roadmap"}));
      if (mounted(state)) observeProject(result.project);
    } catch (_) {
      if (mounted(state)) { state.projectError = true; syncHeader(state); if (state.session) syncSession(state); }
    }
  }

  function mount(project, target) {
    if (active?.hash === location.hash && mounted(active)) return;
    const hash = location.hash, id = project.project_id, view = Object.hasOwn(tabs, target.view) ? target.view : "overview";
    const root = document.createElement("div");
    root.className = "cc-workspace";
     root.innerHTML = `<div class="cc-workspace-top"><header class="cc-project-header"><div class="cc-project-identity"><a href="#projects" class="cc-breadcrumb">Projects /</a><h2>${esc(project.name || id)}</h2></div><div class="cc-project-actions"><span class="pill" data-project-execution-status></span><span class="pill" data-cc-connection></span><button class="secondary" data-cc-activation disabled>Enable activation</button><button class="secondary" data-cc-suspension disabled>Suspend execution</button><details class="cc-project-menu"><summary class="secondary">Project details</summary><div><strong>Repository</strong><code>${esc(project.repo_path || "Not reported")}</code><button class="secondary" data-cc-document="README.md">Open README.md</button></div></details></div></header><nav class="cc-project-tabs" aria-label="Project sections">${Object.entries(tabs).map(([key, label]) => `<a href="${route(id, key)}" data-project-tab="${key}" ${key === view ? 'aria-current="page"' : ""}>${label}</a>`).join("")}</nav><p class="cc-notice" data-cc-action-status role="status" hidden></p></div><div class="cc-view"></div>`;
    document.querySelector("#content").replaceChildren(root);
    document.querySelector("#page-title").textContent = "Project workspace";
    const state = active = {id, hash, root, view, filter: target.milestone, project, isolated: true, body: root.querySelector(".cc-view")};
    syncHeader(state);
    root.addEventListener("click", async event => {
      const button = event.target.closest("button");
      if (!button) return;
      if (button.dataset.roleOpen) {
        event.stopPropagation();
        location.hash = route(id, "sessions", button.dataset.roleOpen);
      }
      if (button.dataset.ccDocument) window.controlCenterDocuments.openDocument(id, button.dataset.ccDocument, button.hasAttribute("data-session-document") ? state.session.role : "", button.hasAttribute("data-session-document") ? state.session.selected : "");
       if (!button.matches("[data-cc-suspension]")) return;
      const suspended = !state.project.metadata?.execution_suspended;
      const status = root.querySelector("[data-cc-action-status]");
      state.mutating = true;
      syncHeader(state);
      status.hidden = false;
      status.textContent = suspended ? "Requesting suspension..." : "Requesting resume...";
      try {
        await mutate("organization/suspension", {project_id: id, suspended, expected_revision: Number(button.dataset.revision), reason: `Product Owner ${suspended ? "suspended" : "resumed"} execution`});
        await observeExecution(state);
        if (mounted(state) && !state.session) window.organizationView.refresh(state.body);
        status.textContent = state.projectError ? "Request acknowledged; latest execution state could not be read." : suspended ? "Dispatch suspended. This action does not confirm agent termination." : "Dispatch resumed.";
      } catch (error) { status.textContent = `${error.message}. Check the current execution state before retrying.`; await observeExecution(state); }
      finally { state.mutating = false; if (mounted(state)) syncHeader(state); }
      });
     root.addEventListener("click", async event => {
       const button = event.target.closest("[data-cc-activation]");
       if (!button) return;
       const enabled = button.dataset.enabled !== "true";
       if (!confirm(`${enabled ? "Enable" : "Disable"} runtime activation for this project?`)) return;
       const status = root.querySelector("[data-cc-action-status]");
       state.mutating = true; syncHeader(state); status.hidden = false; status.textContent = "Updating activation policy...";
       try { await mutate("v2/activation-enabled", {project_id: id, enabled}); await observeExecution(state); status.textContent = "Activation policy updated."; }
       catch (error) { status.textContent = `${error.message}. Current runtime policy was not confirmed.`; }
       finally { state.mutating = false; if (mounted(state)) syncHeader(state); }
     });
    if (view === "sessions") mountSession(state);
    else window.organizationView.mount(state.body, id, view, target.milestone, state.agents);
    observe(state);
  }

  const endpointLabel = agent => agent?.endpoint_reachable === true || agent?.status === "available" ? "Endpoint reachable" : agent?.endpoint_reachable === false || agent?.status === "disconnected" ? "Endpoint unreachable" : "Endpoint not observed";
  const entryKey = (state, session) => `${state.id}:${session.role}:${session.selected || "new"}`;
  const viewAgent = state => state.agents?.find(agent => agent.role === state.session.role);
  const draftKey = state => `ecc:cc-chief-instruction:${state.id}`;

  function saveDraft(state, revision = requestId()) {
    const s = state.session;
    s.draftRevision = revision;
    save(draftKey(state), {text: s.input.value, revision});
  }

  function mountSession(state) {
    const settingsKey = `ecc:cc-session:${state.id}`;
    const settings = read(settingsKey, {});
    const role = state.filter || settings.role || "chief_engineer";
     const session = state.session = {role, selected: settings[role], settings, settingsKey, messages: new Map()};
    state.body.innerHTML = `<section class="cc-chat" aria-label="Project conversation"><nav class="cc-role-nav" aria-label="Session roles">${Object.entries(roles).map(([key, name]) => `<button type="button" class="cc-segment" data-session-role="${key}">${name}</button>`).join("")}</nav><header class="cc-chat-header"><div><h3 data-cc-session-title></h3><small data-cc-session-model></small></div><div class="cc-chat-actions"><select data-session-select aria-label="Authorized session"></select><button class="secondary" data-cc-new>New draft</button><button class="secondary" data-cc-stop hidden>Stop agent</button><button class="secondary" data-cc-evidence aria-controls="cc-evidence-panel" aria-expanded="false">Evidence</button></div></header><p class="cc-notice" role="status" data-cc-history-status hidden></p><div class="cc-chat-main"><div class="cc-transcript"><div class="cc-chat-tools"><button class="secondary" data-project-older hidden>Load older messages</button><button class="secondary" data-project-new-activity hidden>New activity / Jump to latest</button></div><div id="project-conversation" class="project-conversation" role="log" aria-label="Conversation history" aria-live="off" tabindex="0"></div></div><aside id="cc-evidence-panel" class="cc-evidence" hidden><h4>Session evidence</h4><button class="secondary" data-cc-document="README.md">Open README.md</button><div data-cc-git></div></aside></div><form class="cc-composer" data-project-composer><label for="project-prompt">Chief Engineer instruction</label><textarea id="project-prompt" data-project-prompt rows="3" maxlength="20000" placeholder="Write an instruction. Enter adds a new line."></textarea><footer><p role="status" data-compose-status></p><select data-compose-model aria-label="Model"></select><button class="primary" data-send-project>Send instruction</button></footer></form><p class="cc-readonly" hidden>This role workspace is read-only.</p></section>`;
    const at = selector => state.body.querySelector(selector);
    Object.assign(session, {at, box: at("#project-conversation"), input: at("textarea"), select: at("[data-session-select]")});
    at("[data-compose-model]").remove();
    at("[data-cc-new]").hidden = true;
    at("[data-project-composer] label").textContent = "New Chief Engineer turn (project-wide)";
    at("[data-compose-status]").insertAdjacentHTML("beforebegin", '<p data-compose-policy></p>');
    at("[data-cc-history-status]").insertAdjacentHTML("afterend", '<p class="cc-notice" role="status" data-cc-stop-status hidden></p>');
    session.input.maxLength = 12000;
    const draft = read(draftKey(state), read(`ecc:cc-draft:${entryKey(state, session)}`, read(`ecc:project-state:${state.id}`, {}).text || ""));
    session.input.value = typeof draft === "string" ? draft : draft.text ?? "";
    session.draftRevision = draft.revision;
    session.input.addEventListener("input", event => { event.stopPropagation(); saveDraft(state); });
    session.box.addEventListener("scroll", () => {
      if (!session.loaded) return;
      scrolls.set(entryKey(state, session), {top: session.box.scrollTop, follow: nearLatest(session.box)});
      if (nearLatest(session.box)) at("[data-project-new-activity]").hidden = true;
    });
    session.select.addEventListener("change", event => { event.stopPropagation(); selectSession(state, session.role, session.select.value); });
    session.select.addEventListener("blur", () => syncSession(state));
    state.body.addEventListener("click", event => {
      const button = event.target.closest("button");
      if (!button) return;
      if (button.dataset.sessionRole && button.dataset.sessionRole !== session.role) selectSession(state, button.dataset.sessionRole, session.settings[button.dataset.sessionRole]);
      if (button.matches("[data-cc-stop]")) stopSession(state);
      if (button.matches("[data-cc-evidence]")) { const panel = at(".cc-evidence"); panel.hidden = !panel.hidden; button.setAttribute("aria-expanded", String(!panel.hidden)); }
      if (button.matches("[data-project-older]")) { event.stopPropagation(); pollHistory(state, true); }
      if (button.matches("[data-project-new-activity]")) { event.stopPropagation(); session.box.scrollTop = session.box.scrollHeight; button.hidden = true; }
      if (button.matches("[data-send-project]")) event.stopPropagation();
    });
    at("form").addEventListener("submit", event => { event.preventDefault(); sendInstruction(state); });
    selectSession(state, role, session.selected, true);
  }

  function selectSession(state, role, selected, initial = false) {
    const s = state.session;
    if (!initial && s.role === role && s.selected === selected) return;
    s.role = role;
    s.selected = selected;
    s.settings.role = role;
    if (selected !== undefined) s.settings[role] = selected;
    save(s.settingsKey, s.settings);
    s.context = {};
    s.inFlight = false;
    s.loaded = false;
    s.monitor = null;
    s.history = null;
    s.messages.clear();
    s.box.replaceChildren();
    s.at("[data-project-new-activity]").hidden = true;
    s.at("[data-cc-history-status]").hidden = true;
    s.at("[data-cc-stop-status]").hidden = true;
    s.at("[data-cc-git]").replaceChildren();
    s.at("[data-cc-git]")._evidence = null;
    s.at("[data-project-older]").hidden = true;
    syncSession(state);
    pollHistory(state);
  }

  function syncSession(state) {
    const s = state.session, agent = viewAgent(state), item = agent?.sessions?.find(session => session.id === s.selected);
    const records = (agent?.activations || []).filter(record => record.activation_id);
    if (state.isolated && s.role === "chief_engineer" && records.some(record => record.activation_id === s.pendingActivation)) {
      const id = s.pendingActivation;
      s.pendingActivation = null;
      if (id !== s.selected) { selectSession(state, s.role, id); return; }
    }
    s.activation = s.selected ? (state.isolated ? records.find(record => record.activation_id === s.selected) : state.activations?.find(record => record.role === s.role && record.session_id === s.selected)) : null;
    if (state.isolated && records.length && (s.selected === undefined || (s.selected && !s.activation && !s.loaded && !state.activationError))) {
      selectSession(state, s.role, records[0].activation_id); return;
    }
    if (!state.isolated && s.selected === undefined && agent?.sessions?.length) { selectSession(state, s.role, agent.sessions[0].id); return; }
    const chief = s.role === "chief_engineer", loadedSession = s.monitor?.session;
    const nav = s.at(".cc-role-nav");
    const extraRoles = [...new Set([...(state.agents || []).map(item => item.role), s.role])].filter(role => !Object.hasOwn(roles, role));
    const signature = JSON.stringify(extraRoles);
    if (nav.dataset.extraRoles !== signature) {
      nav.querySelectorAll("[data-extra-role]").forEach(button => button.remove());
      for (const role of extraRoles) {
        const button = document.createElement("button");
        Object.assign(button, {type: "button", className: "cc-segment", textContent: roleName(role)});
        button.dataset.sessionRole = role;
        button.dataset.extraRole = "";
        nav.append(button);
      }
      nav.dataset.extraRoles = signature;
    }
    for (const button of state.body.querySelectorAll("[data-session-role]")) {
      const selected = button.dataset.sessionRole === s.role;
      button.classList.toggle("active", selected);
      button.setAttribute("aria-pressed", String(selected));
    }
    s.at("[data-cc-session-title]").textContent = loadedSession?.title || item?.title || roleName(s.role);
    s.at("[data-cc-session-model]").textContent = state.isolated
      ? "Runtime-recorded history; live model output is not streamed"
      : `${state.agentError ? "Endpoint observation stale" : endpointLabel(agent)} | Configured: ${agent?.configured_model || "not reported"} | Observed: ${loadedSession?.model || item?.model || "not reported"}`;
    const choices = state.isolated
      ? [["", "No activation selected"], ...records.map(record => [record.activation_id, `${record.created_at ? new Date(record.created_at).toLocaleString() : "Time not recorded"} · ${record.status || "unknown"}`])]
      : [["", "No session selected"], ...(agent?.sessions || []).map(session => [session.id, session.title || session.id])];
    if (s.selected && !choices.some(([id]) => id === s.selected)) choices.push([s.selected, loadedSession?.title || s.selected]);
    s.select.setAttribute("aria-label", state.isolated ? "Runtime activation history" : "Authorized session");
    setChoices(s.select, choices, s.selected || "");
    s.at("[data-project-composer]").hidden = !chief;
    s.at(".cc-readonly").hidden = chief;
    const stop = s.at("[data-cc-stop]");
    stop.hidden = !s.activation || !["claimed", "sending", "ambiguous"].includes(s.activation.status);
    stop.disabled = Boolean(s.stopping || state.agentError || state.activationError);
    const send = s.at("[data-send-project]");
    const blocked = chiefTurnBlock(state);
    send.textContent = "Start Chief turn";
    send.disabled = Boolean(blocked || sending.has(state.id));
    s.at("[data-compose-policy]").textContent = blocked || "Starts a new runtime turn, not a reply to the selected session.";
    const pending = read(uncertaintyKey(state), null);
    if (pending && !sending.has(state.id) && !state.agentError && !state.activationError) {
      const id = pending.id ?? pending;
      const activation = state.activations?.find(item => item.origin_id === id && (!pending.activationId || item.activation_id === pending.activationId));
      if (activation) {
        const delivered = activation.instruction != null && !["ambiguous", "stopped"].includes(activation.status)
          && finishChiefTurn(state, id);
        if (delivered) s.deliveredActivation = activation.activation_id;
        s.at("[data-compose-status]").textContent = chiefTurnStatus(activation, delivered);
      }
    } else if (s.deliveredActivation && !sending.has(state.id) && !state.activationError && !state.agentError) {
      const saved = state.activations?.find(item => item.activation_id === s.deliveredActivation);
      if (saved) s.at("[data-compose-status]").textContent = chiefTurnStatus(saved, true);
    }
    if (state.isolated) { syncActivationHistory(state); return; }
    if (!s.messages.size) {
      const text = s.selected ? s.loaded ? "No messages in this authorized session." : "Waiting for authorized session history." : state.agentError || agent?.status === "disconnected" ? "Session availability could not be verified." : chief ? "No session selected. Choose a session or start one by sending a Chief Engineer instruction." : "No authorized project session selected for this role.";
      if (s.box.firstElementChild?.textContent !== text) s.box.innerHTML = `<p class="cc-empty">${esc(text)}</p>`;
    }
  }

  function chiefTurnBlock(state) {
    if (!state.projectObserved || state.projectError || state.agentError) return "Current execution policy is unavailable.";
    if (state.project.metadata?.execution_suspended) return "Project execution is suspended.";
    if (state.project.metadata?.activation_enabled !== true) return "Activation is disabled for this project.";
    if (state.chiefConfigured !== true) return "Chief turn access is not configured or has not been observed.";
    if (state.activations?.some(item => item.role === "chief_engineer" && !item.responsibility_id && ["claimed", "sending"].includes(item.status))) return "A Chief instruction is already in flight. Wait for its recorded outcome before starting another turn.";
    return "";
  }

  const activationSummary = activation => activation?.status
    ? `Chief activation ${activation.status}.`
    : "Chief activation status was not confirmed.";
  const activationDiagnostic = activation => {
    let outcome = activation?.outcome;
    if (typeof outcome === "string") {
      try { outcome = JSON.parse(outcome); } catch (_) { return ""; }
    }
    return typeof outcome?.diagnostic === "string" ? outcome.diagnostic : "";
  };
  function actionSummary(activation) {
    const receipt = activation?.action_receipt;
    const kind = receipt?.action_kind?.replaceAll("_", " ");
    const correction = activation?.action_correction;
    if (correction) {
      const attempt = `Correction attempt ${correction.attempt} of ${correction.limit}.`;
      const rejection = receipt?.status === "rejected" ? ` Action rejected: ${receipt.error || "reason not recorded"}.` : "";
      if (correction.state === "correcting") return `Correcting engineering action. ${attempt}${rejection}`;
      if (correction.state === "successful") return `Correction successful. ${attempt}${rejection}`;
      const reason = correction.state === "exhausted" ? "Blocked after correction attempts exhausted."
        : correction.state === "execution_blocked" ? "Correction model execution did not complete." : "Engineering action correction blocked.";
      return `${reason} ${attempt}${rejection} Operator action required: inspect the rejection and latest attempt before sending new instructions.`;
    }
    if (receipt?.status === "rejected") return `Engineering action rejected${kind && kind !== "invalid" ? ` (${kind})` : ""}: ${receipt.error || "reason not recorded"}. No change was applied by this action. Review the evidence before sending a correction.`;
    if (receipt?.status === "applied") return kind === "create milestone"
      ? "Milestone created. Check Overview for planning and delegation."
      : `Engineering action applied (${kind || "kind not reported"}). Check Overview for the next step.`;
    return activation?.status === "completed" ? "Model execution completed. No applied engineering action is recorded for this turn." : "";
  }

  const chiefTurnStatus = (activation, delivered) => {
    const diagnostic = activation?.status === "failed" ? activationDiagnostic(activation) : "";
    const next = activation?.status === "sending" ? " Execution requested; waiting for recorded output." : activation?.status === "claimed" ? " Queued for execution." : "";
    return [delivered ? "Instruction delivered." : "", activationSummary(activation), diagnostic, next.trim(),
      actionSummary(activation), delivered ? "" : "Draft retained; check evidence before sending again."].filter(Boolean).join(" ");
  };

  function finishChiefTurn(state, id) {
    const uncertainty = uncertaintyKey(state), pending = read(uncertainty, null);
    if ((pending?.id ?? pending) !== id) return false;
    try { localStorage.removeItem(uncertainty); } catch (_) { return false; }
    const key = draftKey(state), draft = read(key, null);
    // A revision distinguishes the submitted draft from edits that restore the same text.
    if (draft?.revision === id) {
      save(key, "");
      const s = mounted(active) && active.id === state.id && active.session;
      if (s && s.draftRevision === id && s.input.value === draft.text) s.input.value = "";
    }
    return true;
  }

  function syncActivationHistory(state) {
    const s = state.session, activation = s.activation;
    const notice = s.at("[data-cc-history-status]");
    const error = state.activationError || state.agentError;
    const noticeText = error ? "Runtime activation history is unavailable. Showing the last successful observation if available." : "";
    notice.hidden = !noticeText;
    if (notice.textContent !== noticeText) notice.textContent = noticeText;
    const git = s.at("[data-cc-git]");
    const reason = "No OpenCode session server or live worktree evidence for isolated roles.";
    if (git.textContent !== reason) git.textContent = reason;

    const signature = JSON.stringify([s.role, activation]);
    if (s.activationSignature === signature && s.box.firstElementChild) return;
    s.activationSignature = signature;
    if (!activation) {
      s.box.innerHTML = `<p class="cc-empty">${s.selected ? "This activation is not in the runtime history shown." : "No runtime activation selected for this role."}</p>`;
      return;
    }
    let outcome = activation.outcome;
    if (typeof outcome === "string") {
      try { outcome = JSON.parse(outcome); } catch (_) { /* Preserve an unstructured outcome verbatim. */ }
    }
    const structured = outcome !== null && typeof outcome === "object" && !Array.isArray(outcome);
    const result = structured ? outcome.result : outcome;
    const output = structured ? outcome.output ?? outcome.stdout : null;
    let envelope = result;
    if (typeof result === "string") {
      try { envelope = JSON.parse(result); } catch (_) { /* Not a versioned envelope. */ }
    }
    const message = envelope?.version === 1 && envelope.kind === "reply" ? envelope.payload?.message : null;
    let reply = [message, outcome?.reply, outcome?.reply_text, outcome?.assistant_text, outcome?.model_text,
                   result?.reply, result?.reply_text, result?.assistant_text, result?.model_text]
      .find(value => typeof value === "string" && value.trim());
    if (!reply) {
      // OpenCode JSON output interleaves model text with non-conversation events.
      const stream = result?.stdout ?? result?.output ?? output ?? result;
      const events = typeof stream === "string" ? stream.split("\n").map(line => {
        try { return JSON.parse(line); } catch (_) { return null; }
      }) : Array.isArray(stream) ? stream : [stream];
      const parts = events.filter(event => event?.type === "text" && event.part?.type === "text" && typeof event.part.text === "string");
      if (parts.length) reply = parts.map(event => event.part.text).join("");
    }
    const block = (label, value) => `<section class="session-message cc-message"><header><strong>${esc(label)}</strong></header><div class="session-message-text">${esc(typeof value === "string" ? value : JSON.stringify(value, null, 2))}</div></section>`;
    const summary = [activation.status, activation.principal_id && `Principal: ${activation.principal_id}`,
      `Activation: ${activation.activation_id}`, `Session: ${activation.session_id || "not recorded"}`,
      activation.responsibility_id && `Responsibility: ${activation.responsibility_id}`].filter(Boolean).join("\n");
    const following = nearLatest(s.box), top = s.box.scrollTop;
    const saved = scrolls.get(entryKey(state, s));
    const previousDetails = s.box.querySelector("details")?.open && s.box.dataset.activationId === activation.activation_id;
    s.box.dataset.activationId = activation.activation_id;
    s.box.innerHTML = block("Execution state", activationSummary(activation))
       + (structured && outcome.diagnostic != null ? block("Runtime diagnostic", outcome.diagnostic) : "")
       + (s.role === "chief_engineer" ? block("Operator instruction", typeof activation.instruction === "string" && activation.instruction.trim() ? activation.instruction : "Instruction not recorded in the public activation.") : "")
       + (reply ? block("Recorded model reply", reply) : "")
       + (actionSummary(activation) ? block("Engineering action", actionSummary(activation)) : "")
       + `<details ${previousDetails ? "open" : ""}><summary>Technical evidence</summary>${block("Runtime activation", summary)}${result != null ? block("Runtime result", result) : ""}${output != null ? block("Runtime output", output) : ""}</details>`;
    s.box.scrollTop = s.loaded ? (following ? s.box.scrollHeight : top) : saved?.top || 0;
    s.loaded = true;
  }

  function setChoices(select, choices, value) {
    const signature = JSON.stringify(choices);
    if (select.dataset.choices !== signature && (select !== document.activeElement || !select.options.length)) {
      select.replaceChildren(...choices.map(([id, label]) => new Option(label, id)));
      select.dataset.choices = signature;
    }
    if (select.value !== value && [...select.options].some(option => option.value === value)) select.value = value;
  }

  const nearLatest = box => box.scrollHeight - box.clientHeight - box.scrollTop < 28;

  function messageNode(message, role) {
    const article = document.createElement("article");
    article.className = "session-message cc-message";
    article.dataset.messageId = message.id;
    article.innerHTML = `<header><strong>${esc(message.role === "assistant" ? roles[role] : message.role === "user" ? "Operator" : message.role)}</strong><time>${esc(message.created_at ? new Date(message.created_at).toLocaleString() : "")}</time></header>${(message.parts || []).map(part => part.type === "text" ? `<div class="session-message-text">${esc(part.text)}</div>` : part.type === "tool" ? `<details class="session-tool"><summary>${esc(part.tool || "Tool evidence")} / ${esc(part.status || "observed")}</summary><pre>${esc(part.output || "Output not provided")}</pre></details>` : part.type === "patch" ? `<details class="session-tool"><summary>Patch evidence</summary><ul>${(part.files || []).map(file => `<li>${esc(file.path)}</li>`).join("")}</ul></details>` : "").join("")}`;
    return article;
  }

  function mergeMessages(state, incoming, older) {
    const s = state.session, box = s.box, following = nearLatest(box), beforeHeight = box.scrollHeight, beforeTop = box.scrollTop;
    const saved = scrolls.get(entryKey(state, s));
    const additions = document.createDocumentFragment();
    for (const message of incoming) {
      const previous = s.messages.get(message.id), signature = JSON.stringify(message);
      if (previous?.signature === signature) continue;
      const node = messageNode(message, s.role);
      if (previous) {
        [...previous.node.querySelectorAll("details")].forEach((detail, i) => { if (detail.open) node.querySelectorAll("details")[i]?.setAttribute("open", ""); });
        previous.node.replaceWith(node);
      } else additions.append(node);
      s.messages.set(message.id, {node, signature});
    }
    const newMessages = !!additions.childNodes.length;
    if (s.messages.size) box.querySelector(".cc-empty")?.remove();
    if (older) { box.prepend(additions); box.scrollTop = beforeTop + box.scrollHeight - beforeHeight; }
    else {
      box.append(additions);
      if (!s.loaded) box.scrollTop = !saved || saved.follow ? box.scrollHeight : saved.top;
      else if (following) box.scrollTop = box.scrollHeight;
      else if (newMessages) s.at("[data-project-new-activity]").hidden = false;
    }
  }

  async function pollHistory(state, older = false) {
    const s = state.session;
    if (state.isolated !== false || !s?.selected || s.inFlight || (older && !s.history?.has_older)) return;
    const context = s.context, current = () => mounted(state) && context === s.context;
    const status = s.at("[data-cc-history-status]"), button = s.at("[data-project-older]");
    const params = {role: s.role, session_id: s.selected, project_id: state.id};
    if (older) params.before = s.history.before;
    s.inFlight = true;
    button.disabled = true;
    try {
      const result = await request(query("session-monitor", {...params, known: "0"}));
      if (!current()) return;
      if (!result.unchanged) mergeMessages(state, result.messages || [], older);
      s.loaded = true;
      s.monitor = result;
      if (older || !s.history || !s.history.has_older || s.history.before <= result.history?.before) s.history = result.history;
      else if (Number.isInteger(result.history?.total)) s.history = {...s.history, before: s.messages.size, has_older: s.messages.size < result.history.total};
      const git = result.git;
      const gitBody = s.at("[data-cc-git]");
      const evidence = `<p>${esc(git?.reason || [git?.branch, git?.commit].filter(Boolean).join(" / ") || "No worktree observation")}</p>${git?.files?.length ? `<ul>${git.files.map(file => `<li>${esc(file.status)} ${/\.(md|markdown|txt|rst)$/i.test(file.path) ? `<button type="button" class="cc-inline" data-session-document data-cc-document="${esc(file.path)}">${esc(file.path)}</button>` : esc(file.path)}</li>`).join("")}</ul>` : ""}${git?.diff ? `<details><summary>Read-only diff</summary><pre>${esc(git.diff)}</pre></details>` : ""}`;
      if (gitBody._evidence !== evidence) { gitBody.innerHTML = evidence; gitBody._evidence = evidence; }
      button.hidden = !s.history?.has_older;
      status.hidden = true;
      syncSession(state);
    } catch (error) {
      if (current()) { status.hidden = false; status.textContent = `${error.message}.${s.loaded ? " Showing the last successful history." : " Will retry automatically."}`; }
    } finally { if (current()) { s.inFlight = false; button.disabled = false; } }
  }

  async function stopSession(state) {
    const s = state.session, context = s.context, status = s.at("[data-cc-stop-status]"), button = s.at("[data-cc-stop]");
    if (!s.activation || button.hidden || button.disabled || !confirm(`Request a stop for this ${roleName(s.role)} activation?`)) return;
    s.stopping = button.disabled = true;
    try {
      const result = await mutate("v2/activation-stop", {project_id: state.id, activation_id: s.activation.activation_id});
      if (!mounted(state) || s.context !== context) return;
      status.hidden = false;
       const outcome = result.outcome || result.activation?.status;
      status.textContent = outcome === "stopped" ? "Runtime recorded the activation as stopped." : "Stop requested; termination not confirmed.";
      observe(state);
    } catch (error) { if (mounted(state) && s.context === context) { status.hidden = false; status.textContent = `${error.message}. Stop not confirmed.`; } }
    finally { s.stopping = false; if (mounted(state)) syncSession(state); }
  }

  async function sendInstruction(state) {
    const s = state.session, text = s.input.value, uncertainty = uncertaintyKey(state);
    const status = s.at("[data-compose-status]"), id = requestId();
    if (sending.has(state.id) || s.role !== "chief_engineer" || chiefTurnBlock(state)) return;
    if (!text.trim()) { status.textContent = "Enter an instruction first."; return; }
    try {
      if (localStorage.getItem(uncertainty) && !confirm("A previous turn may have been delivered. Check its evidence before starting a new turn. Continue?")) return;
      saveDraft(state, id);
      save(uncertainty, id);
      if (read(uncertainty, null) !== id) throw new Error("Storage unavailable");
    } catch (_) { status.textContent = "Browser storage is needed to track delivery uncertainty."; return; }
    sending.add(state.id);
    s.deliveredActivation = null;
    syncSession(state);
    status.textContent = "Requesting a Chief turn...";
    try {
      const result = await mutate("v2/chief-turn", {project_id: state.id, instruction: text}, id);
      const activation = result.activation;
      const delivered = result.accepted === true && activation?.activation_id && activation.origin_id === id
        && ["claimed", "sending", "completed", "failed"].includes(activation.status) && finishChiefTurn(state, id);
      if (delivered) s.deliveredActivation = activation.activation_id;
      status.textContent = chiefTurnStatus(activation, delivered);
      if (activation?.activation_id && mounted(state) && s.role === "chief_engineer") {
        // Select once the record appears in the project-scoped activation list.
        s.pendingActivation = activation.activation_id;
      }
    } catch (error) {
      status.textContent = `${error.message}. Delivery not confirmed; check evidence before retrying. Draft retained.`;
    } finally {
      sending.delete(state.id);
      if (active?.session && active.id === state.id && mounted(active)) { syncSession(active); observe(active); }
    }
  }

  setInterval(() => { if (active && mounted(active)) pollHistory(active); }, 5000);
  setInterval(() => { if (active && mounted(active)) observe(active); }, 12000);
  document.querySelector("#logout").addEventListener("click", () => { active = null; scrolls.clear(); });
  window.controlCenter = {mount, observeProject, updateChrome, openProjectSetup};
})();
