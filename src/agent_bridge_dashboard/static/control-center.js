/* V2 project shell and project-scoped session workspace. */
(() => {
  const tabs = {overview: "Overview", roadmap: "Roadmap", organization: "Organization", tasks: "Tasks", activity: "Activity", acceptance: "Acceptance", sessions: "Sessions"};
  const roles = {chief_engineer: "Chief Engineer", engineering_manager: "Engineering Manager", worker_a: "Worker A", worker_b: "Worker B"};
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const query = (path, params) => `/api/${path}?${new URLSearchParams(params)}`;
  const route = (id, view, role = "") => `#project/${encodeURIComponent(id)}/${view}${role ? `/${encodeURIComponent(role)}` : ""}`;
  const read = (key, fallback) => { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch (_) { return fallback; } };
  const save = (key, value) => { try { localStorage.setItem(key, JSON.stringify(value)); } catch (_) {} };
  const requestId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, "0")).join("");
  let active;
  const mounted = state => active === state && state.root.isConnected && state.hash === location.hash;
  const scrolls = new Map();

  async function request(url, options) {
    const response = await fetch(url, {cache: "no-store", credentials: "same-origin", ...options});
    const value = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(value.error?.message || `Request failed (${response.status})`);
    return value;
  }

  async function mutate(name, body, key = requestId()) {
    const {csrf_token} = await request("/api/session-mutation-token");
    return request(`/api/${name}`, {method: "POST", headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf_token, "Idempotency-Key": key}, body: JSON.stringify(body)});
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
      state.agents = view.agents || [];
      state.v2 = view.v2 === true;
      state.activations = view.activations || [];
      state.agentError = "";
      if (state.session) syncSession(state);
      else window.organizationView.mount(state.body, state.id, state.view, state.filter, state.agents);
    }).catch(error => {
      if (!mounted(state)) return;
      state.agentError = error.message;
      if (state.session) syncSession(state);
      else window.organizationView.mount(state.body, state.id, state.view, state.filter, state.agents, state.agentError);
    })];
    if (state.session) operations.push(observeExecution(state));
    await Promise.all(operations);
    state.observing = false;
  }

  async function observeExecution(state) {
    try {
      const result = await request(query("organization", {project_id: state.id, section: "roadmap"}));
      if (mounted(state)) observeProject(result.project);
    } catch (_) {
      if (mounted(state)) { state.projectError = true; syncHeader(state); }
    }
  }

  function mount(project, target) {
    if (active?.hash === location.hash && mounted(active)) return;
    const hash = location.hash, id = project.project_id, view = Object.hasOwn(tabs, target.view) ? target.view : "overview";
    const previous = active?.id === id ? active : null;
    const root = document.createElement("div");
    root.className = "cc-workspace";
     root.innerHTML = `<div class="cc-workspace-top"><header class="cc-project-header"><div class="cc-project-identity"><a href="#projects" class="cc-breadcrumb">Projects /</a><h2>${esc(project.name || id)}</h2></div><div class="cc-project-actions"><span class="pill" data-project-execution-status></span><span class="pill" data-cc-connection></span><button class="secondary" data-cc-activation disabled>Enable activation</button><button class="secondary" data-cc-suspension disabled>Suspend execution</button><details class="cc-project-menu"><summary class="secondary">Project details</summary><div><strong>Repository</strong><code>${esc(project.repo_path || "Not reported")}</code><button class="secondary" data-cc-document="README.md">Open README.md</button></div></details></div></header><nav class="cc-project-tabs" aria-label="Project sections">${Object.entries(tabs).map(([key, label]) => `<a href="${route(id, key)}" data-project-tab="${key}" ${key === view ? 'aria-current="page"' : ""}>${label}</a>`).join("")}</nav><p class="cc-notice" data-cc-action-status role="status" hidden></p></div><div class="cc-view"></div>`;
    document.querySelector("#content").replaceChildren(root);
    document.querySelector("#page-title").textContent = "Project workspace";
    const state = active = {id, hash, root, view, filter: target.milestone, project: previous?.project || project, projectObserved: previous?.projectObserved, agents: previous?.agents, body: root.querySelector(".cc-view")};
    syncHeader(state);
    root.addEventListener("click", async event => {
      const button = event.target.closest("button");
      if (!button) return;
      if (button.dataset.roleOpen && Object.hasOwn(roles, button.dataset.roleOpen)) {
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
  const draftKey = state => `ecc:cc-draft:${entryKey(state, state.session)}`;

  function mountSession(state) {
    const settingsKey = `ecc:cc-session:${state.id}`;
    const settings = read(settingsKey, {});
    const role = Object.hasOwn(roles, state.filter) ? state.filter : Object.hasOwn(roles, settings.role) ? settings.role : "chief_engineer";
    const session = state.session = {role, selected: settings[role], settings, settingsKey, messages: new Map(), editor: new Map()};
    state.body.innerHTML = `<section class="cc-chat" aria-label="Project conversation"><nav class="cc-role-nav" aria-label="Session roles">${Object.entries(roles).map(([key, name]) => `<button type="button" class="cc-segment" data-session-role="${key}">${name}</button>`).join("")}</nav><header class="cc-chat-header"><div><h3 data-cc-session-title></h3><small data-cc-session-model></small></div><div class="cc-chat-actions"><select data-session-select aria-label="Authorized session"></select><button class="secondary" data-cc-new>New draft</button><button class="secondary" data-cc-stop hidden>Stop agent</button><button class="secondary" data-cc-evidence aria-controls="cc-evidence-panel" aria-expanded="false">Evidence</button></div></header><p class="cc-notice" role="status" data-cc-history-status hidden></p><div class="cc-chat-main"><div class="cc-transcript"><div class="cc-chat-tools"><button class="secondary" data-project-older hidden>Load older messages</button><button class="secondary" data-project-new-activity hidden>New activity / Jump to latest</button></div><div id="project-conversation" class="project-conversation" role="log" aria-label="Conversation history" aria-live="off" tabindex="0"></div></div><aside id="cc-evidence-panel" class="cc-evidence" hidden><h4>Session evidence</h4><button class="secondary" data-cc-document="README.md">Open README.md</button><div data-cc-git></div></aside></div><form class="cc-composer" data-project-composer><label for="project-prompt">Chief Engineer instruction</label><textarea id="project-prompt" data-project-prompt rows="3" maxlength="20000" placeholder="Write an instruction. Enter adds a new line."></textarea><footer><p role="status" data-compose-status></p><select data-compose-model aria-label="Model"></select><button class="primary" data-send-project>Send instruction</button></footer></form><p class="cc-readonly" hidden>This role workspace is read-only.</p></section>`;
    const at = selector => state.body.querySelector(selector);
    Object.assign(session, {at, box: at("#project-conversation"), input: at("textarea"), model: at("[data-compose-model]"), select: at("[data-session-select]")});
    session.input.addEventListener("input", event => { event.stopPropagation(); save(draftKey(state), session.input.value); });
    session.box.addEventListener("scroll", () => {
      if (!session.loaded) return;
      scrolls.set(entryKey(state, session), {top: session.box.scrollTop, follow: nearLatest(session.box)});
      if (nearLatest(session.box)) at("[data-project-new-activity]").hidden = true;
    });
    session.select.addEventListener("change", () => selectSession(state, session.role, session.select.value));
    state.body.addEventListener("click", event => {
      const button = event.target.closest("button");
      if (!button) return;
      if (button.dataset.sessionRole && button.dataset.sessionRole !== session.role) selectSession(state, button.dataset.sessionRole, session.settings[button.dataset.sessionRole]);
      if (button.matches("[data-cc-new]")) selectSession(state, "chief_engineer", "");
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
    if (!initial) s.editor.set(entryKey(state, s), [s.input.selectionStart, s.input.selectionEnd, s.input.selectionDirection]);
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
    s.at("[data-project-older]").hidden = true;
    s.at("[data-compose-status]").textContent = "";
    s.input.value = read(draftKey(state), !selected && role === "chief_engineer" ? read(`ecc:project-state:${state.id}`, {}).text || "" : "");
    const selection = s.editor.get(entryKey(state, s));
    if (selection) s.input.setSelectionRange(...selection);
    syncSession(state);
    pollHistory(state);
  }

  function syncSession(state) {
     const s = state.session, agent = viewAgent(state), item = agent?.sessions?.find(session => session.id === s.selected);
     s.activation = [...(state.activations || []), ...(agent?.activations || [])].find(activation => activation.session_id === s.selected) || null;
    if (s.selected === undefined && agent?.sessions?.length) { selectSession(state, s.role, agent.sessions[0].id); return; }
    const chief = s.role === "chief_engineer", loadedSession = s.monitor?.session;
    for (const button of state.body.querySelectorAll("[data-session-role]")) {
      const selected = button.dataset.sessionRole === s.role;
      button.classList.toggle("active", selected);
      button.setAttribute("aria-pressed", String(selected));
    }
    s.at("[data-cc-session-title]").textContent = loadedSession?.title || item?.title || roles[s.role];
    s.at("[data-cc-session-model]").textContent = `${state.agentError ? "Endpoint observation stale" : endpointLabel(agent)} | Configured: ${agent?.configured_model || "not reported"} | Observed: ${loadedSession?.model || item?.model || "not reported"}`;
    const choices = [["", "No session selected"], ...(agent?.sessions || []).map(session => [session.id, session.title || session.id])];
    if (s.selected && !choices.some(([id]) => id === s.selected)) choices.push([s.selected, loadedSession?.title || s.selected]);
    setChoices(s.select, choices, s.selected || "");
    const models = (agent?.models || []).map(item => [item.id, item.name || item.id]);
    if (!models.length) models.push(["", "Model inventory unavailable"]);
    setChoices(s.model, models, s.model.value && models.some(([id]) => id === s.model.value) ? s.model.value : models.find(([id]) => id === (loadedSession?.model || agent?.default_model))?.[0] || models[0][0]);
    s.at("[data-project-composer]").hidden = !chief;
    s.at(".cc-readonly").hidden = chief;
    s.at("[data-cc-new]").hidden = !chief || !s.selected;
    const stop = s.at("[data-cc-stop]");
    stop.hidden = !s.selected || !s.loaded;
    stop.disabled = Boolean(s.stopping);
    const send = s.at("[data-send-project]");
    send.textContent = s.selected ? "Send instruction" : "Start & send";
     send.disabled = (state.v2 ? false : !s.model.value) || !!s.sending || state.project.metadata?.execution_suspended === true;
     if (state.v2) s.at("[data-compose-model]").hidden = true;
    if (!s.messages.size) {
      const text = s.selected ? s.loaded ? "No messages in this authorized session." : "Waiting for authorized session history." : state.agentError || agent?.status === "disconnected" ? "Session availability could not be verified." : chief ? "No session selected. Choose a session or start one by sending a Chief Engineer instruction." : "No authorized project session selected for this role.";
      if (s.box.firstElementChild?.textContent !== text) s.box.innerHTML = `<p class="cc-empty">${esc(text)}</p>`;
    }
  }

  function setChoices(select, choices, value) {
    const signature = JSON.stringify(choices);
    if (select.dataset.choices !== signature && select !== document.activeElement) {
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
    if (!s?.selected || s.inFlight || (older && !s.history?.has_older)) return;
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
    const s = state.session, context = s.context, status = s.at("[data-cc-history-status]"), button = s.at("[data-cc-stop]");
    if (!s.selected || s.stopping || !confirm(`Request a stop for this ${roles[s.role]} session?`)) return;
    s.stopping = button.disabled = true;
    try {
       const result = state.v2 && s.activation
         ? await mutate("v2/activation-stop", {project_id: state.id, activation_id: s.activation.activation_id})
         : await mutate("agents/stop", {role: s.role, session_id: s.selected, project_id: state.id});
      if (!mounted(state) || s.context !== context) return;
      status.hidden = false;
       const outcome = result.outcome || result.activation?.status;
       status.textContent = ["stopped", "STOPPED", "cancelled", "CANCELLED"].includes(outcome) ? "Stop confirmed." : "Stop requested; termination not confirmed.";
    } catch (error) { if (mounted(state) && s.context === context) { status.hidden = false; status.textContent = `${error.message}. Stop not confirmed.`; } }
    finally { s.stopping = false; if (mounted(state)) syncSession(state); }
  }

  async function sendInstruction(state) {
    const s = state.session, context = s.context, text = s.input.value, model = s.model.value;
    const status = s.at("[data-compose-status]"), uncertainty = `ecc:prompt-uncertain:${state.id}`, key = draftKey(state);
    const current = () => mounted(state) && s.context === context;
    if (s.sending || s.role !== "chief_engineer" || (!state.v2 && !model) || state.project.metadata?.execution_suspended) return;
    if (!text.trim()) { status.textContent = "Enter an instruction first."; return; }
    try {
      if (localStorage.getItem(uncertainty) && !confirm("A previous instruction may have been delivered. Check history before sending again. Send anyway?")) return;
      localStorage.setItem(uncertainty, "pending");
    } catch (_) { status.textContent = "Browser storage is needed to track delivery uncertainty."; return; }
    s.sending = true;
    syncSession(state);
    status.textContent = "Delivering instruction...";
    let sessionId = s.selected;
    try {
      if (!current()) { localStorage.removeItem(uncertainty); return; }
      const result = state.v2
        ? await mutate("v2/chief-turn", {project_id: state.id, instruction: text})
        : await (async () => {
            if (!sessionId) sessionId = (await mutate("chief-engineer/session", {project_id: state.id, model})).session.id;
            return mutate("chief-engineer/prompt", {project_id: state.id, session_id: sessionId, model, text});
          })();
      if (result.accepted !== true) throw new Error("Delivery not acknowledged");
      localStorage.removeItem(uncertainty);
      if (read(key, "") === text) save(key, "");
      if (current()) {
        if (!state.v2 && !s.selected) selectSession(state, "chief_engineer", sessionId);
        else if (s.input.value === text) s.input.value = "";
        status.textContent = "Instruction acknowledged.";
         if (state.v2) { status.textContent = result.activation?.status === "completed" ? "Chief activation completed." : "Chief activation accepted."; observe(state); }
         else pollHistory(state);
      }
    } catch (error) {
      if (current()) {
        if (!s.selected && sessionId) { save(`ecc:cc-draft:${state.id}:chief_engineer:${sessionId}`, s.input.value); selectSession(state, "chief_engineer", sessionId); }
        status.textContent = `${error.message}. Delivery not confirmed; check history before retrying. Draft preserved.`;
      }
    } finally { s.sending = false; if (mounted(state)) syncSession(state); }
  }

  setInterval(() => { if (active && mounted(active)) pollHistory(active); }, 5000);
  setInterval(() => { if (active && mounted(active)) observe(active); }, 12000);
  document.querySelector("#logout").addEventListener("click", () => { active = null; scrolls.clear(); });
  window.controlCenter = {mount, observeProject, updateChrome};
})();
