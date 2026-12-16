/* Priority 0 session controls. Keep this layer independent from snapshot rendering. */
(function () {
  const nativeCrypto = window.crypto;
  if (nativeCrypto && typeof nativeCrypto.randomUUID !== "function" && typeof nativeCrypto.getRandomValues === "function") {
    nativeCrypto.randomUUID = function () {
      const bytes = new Uint8Array(16);
      nativeCrypto.getRandomValues(bytes);
      bytes[6] = (bytes[6] & 0x0f) | 0x40;
      bytes[8] = (bytes[8] & 0x3f) | 0x80;
      const hex = Array.from(bytes, value => value.toString(16).padStart(2, "0"));
      return `${hex.slice(0, 4).join("")}-${hex.slice(4, 6).join("")}-${hex.slice(6, 8).join("")}-${hex.slice(8, 10).join("")}-${hex.slice(10).join("")}`;
    };
  }

  let overview = null;
  let snapshot = null;
  let allowSessionRender = true;
  const draftKey = (project, session) => `ecc:draft:${project || "unknown"}:${session || "new"}`;
  const readDraft = (project, session) => {
    try { return JSON.parse(localStorage.getItem(draftKey(project, session)) || "null") || {}; } catch (_) { return {}; }
  };
  const readAnyDraft = session => {
    try {
      for (let index = 0; index < localStorage.length; index += 1) {
        const key = localStorage.key(index);
        if (key?.startsWith("ecc:draft:") && key.endsWith(`:${session || "new"}`)) return JSON.parse(localStorage.getItem(key) || "null") || {};
      }
    } catch (_) { /* storage may be disabled */ }
    return {};
  };
  const writeDraft = (project, session, value) => {
    try { localStorage.setItem(draftKey(project, session), JSON.stringify(value)); } catch (_) { /* storage may be disabled */ }
  };
  const clearDraft = (project, session) => { try { localStorage.removeItem(draftKey(project, session)); } catch (_) {} };
  const makeKey = () => {
    if (window.crypto && typeof window.crypto.randomUUID === "function") return window.crypto.randomUUID();
    const bytes = new Uint8Array(16);
    window.crypto.getRandomValues(bytes);
    return Array.from(bytes, value => value.toString(16).padStart(2, "0")).join("");
  };
  const chief = () => (overview?.agents || []).find(agent => agent.role === "chief_engineer") || {};
  const projectOptions = selected => (snapshot?.projects || []).map(project =>
    `<option value="${esc(project.project_id)}" ${project.project_id === selected ? "selected" : ""}>${esc(project.name || project.project_id)}</option>`
  ).join("") || `<option value="forgecad" ${selected === "forgecad" ? "selected" : ""}>ForgeCAD</option>`;

  const originalFetch = window.fetch.bind(window);
  window.fetch = async function (input, init) {
    const response = await originalFetch(input, init);
    const url = String(input);
    if (response.ok && url.includes("/api/session-overview")) overview = await response.clone().json().catch(() => overview);
    if (response.ok && url.includes("/api/snapshot")) snapshot = await response.clone().json().catch(() => snapshot);
    return response;
  };

  const originalRender = window.render;
  if (typeof originalRender === "function") {
    window.render = function () {
      if (location.hash === "#session-monitor" && document.querySelector(".session-shell") && !allowSessionRender) return;
      originalRender();
      window.setTimeout(ensure, 0);
    };
  }

  function submit(composer) {
    const project = composer.querySelector("#chief-project").value;
    const session = composer.dataset.session || "";
    const model = composer.querySelector("#chief-model").value;
    const input = composer.querySelector("#chief-prompt");
    const status = composer.querySelector("#chief-compose-status");
    const text = input.value;
    if (!text.trim()) { status.textContent = "Enter a prompt first."; input.focus(); return; }
    if (text.length > 20000) { status.textContent = "Prompt is limited to 20,000 characters. Your draft was preserved."; input.focus(); return; }
    const uncertaintyKey = `ecc:prompt-uncertain:${project}`;
    try {
      if (localStorage.getItem(uncertaintyKey) && !window.confirm("A previous instruction may have been delivered. Check the session before sending again. Send anyway?")) return;
    } catch (_) { status.textContent = "Cannot safely track delivery uncertainty. Enable browser storage before sending."; return; }
    status.textContent = "Submitting...";
    composer.querySelector("button").disabled = true;
    const draft = { text, project, model };
    writeDraft(project, session, draft);
    fetch("/api/session-mutation-token", { credentials: "same-origin" }).then(r => r.json()).then(token => {
      const headers = { "Content-Type": "application/json", "X-CSRF-Token": token.csrf_token, "Idempotency-Key": makeKey() };
      if (session) { localStorage.setItem(uncertaintyKey, session); return fetch("/api/chief-engineer/prompt", { method: "POST", credentials: "same-origin", headers, body: JSON.stringify({ session_id: session, project_id: project, model, text }) }); }
      return fetch("/api/chief-engineer/session", { method: "POST", credentials: "same-origin", headers, body: JSON.stringify({ project_id: project, model }) }).then(async response => {
        if (!response.ok) return response;
        const created = await response.clone().json();
        composer.dataset.session = created.session?.id || "";
        headers["Idempotency-Key"] = makeKey();
        localStorage.setItem(uncertaintyKey, composer.dataset.session);
        return fetch("/api/chief-engineer/prompt", { method: "POST", credentials: "same-origin", headers, body: JSON.stringify({ session_id: composer.dataset.session, project_id: project, model, text }) });
      });
    }).then(async response => {
      if (!response.ok) throw new Error((await response.json().catch(() => ({}))).error?.message || "Submission failed");
      const result = await response.json();
      if (result.accepted !== true) throw new Error("Delivery is unknown; the instruction may have been delivered. Check the session before sending again");
      localStorage.removeItem(uncertaintyKey);
      clearDraft(project, session);
      input.value = "";
      status.textContent = "Accepted by the dashboard.";
      composer.querySelector("button").disabled = false;
      input.focus();
      if (window.loadSessionOverview) window.loadSessionOverview();
    }).catch(error => {
      status.textContent = `${error.message || "Submission failed"}. Delivery may be unknown; check the session before sending again. Draft preserved.`;
      composer.querySelector("button").disabled = false;
      input.focus();
    });
  }

  function ensure() {
    if (location.hash !== "#session-monitor") return;
    const shell = document.querySelector(".session-shell");
    if (!shell) return;
    const chiefButton = shell.querySelector('[data-session-role="chief_engineer"]');
    if (chiefButton && !(overview?.agents || []).some(agent => agent.role === "chief_engineer")) {
      chiefButton.click();
      return;
    }
    const agent = chief();
    if (!agent || !shell.querySelector('[data-session-role="chief_engineer"].active')) return;
    shell.querySelectorAll("[data-chief-composer]").forEach(node => node.remove());
    let composer = shell.querySelector("[data-ecc-composer]");
    if (!composer) {
      const current = shell.querySelector("#session-id-select")?.value || "";
      const draft = readAnyDraft(current);
      composer = document.createElement("section");
      composer.className = "chief-composer";
      composer.dataset.eccComposer = "1";
      composer.dataset.session = current;
      const models = agent.models || [];
      composer.innerHTML = `<div><strong>Chief Engineer</strong><small>Authorized operator control · project and session context are explicit</small></div><div class="chief-compose-row"><select id="chief-project" aria-label="Project">${projectOptions(draft.project || "forgecad")}</select><select id="chief-model" aria-label="Model">${models.map(model => `<option value="${esc(model.id)}" ${model.id === (draft.model || agent.default_model) ? "selected" : ""}>${esc(model.name)} · ${esc(model.id)}</option>`).join("") || '<option value="">No authenticated models available</option>'}</select></div><textarea id="chief-prompt" rows="6" maxlength="20000" placeholder="Describe the engineering work...">${esc(draft.text || "")}</textarea><button class="primary" id="chief-send">${current ? "Send prompt" : "Start session and send prompt"}</button><p class="session-muted" id="chief-compose-status"></p>`;
      shell.append(composer);
      if (window.__eccFocus) {
        const input = composer.querySelector("#chief-prompt");
        input.focus();
        input.setSelectionRange(window.__eccFocus.start, window.__eccFocus.end);
      }
      const save = () => writeDraft(composer.querySelector("#chief-project").value, composer.dataset.session, { text: composer.querySelector("#chief-prompt").value, project: composer.querySelector("#chief-project").value, model: composer.querySelector("#chief-model").value });
      composer.querySelector("#chief-prompt").addEventListener("input", save);
      composer.querySelector("#chief-project").addEventListener("change", () => { save(); ensure(); });
      composer.querySelector("#chief-model").addEventListener("change", save);
      composer.querySelector("#chief-send").addEventListener("click", () => submit(composer));
    }
    let toolbar = shell.querySelector(".session-toolbar");
    if (toolbar && !toolbar.querySelector("[data-new-session]")) {
      const button = document.createElement("button");
      button.className = "secondary"; button.dataset.newSession = "1"; button.textContent = "New Session";
      button.onclick = () => { allowSessionRender = true; composer.dataset.session = ""; composer.querySelector("#chief-prompt").value = readDraft(composer.querySelector("#chief-project").value, "").text || ""; composer.querySelector("#chief-send").textContent = "Start session and send prompt"; composer.querySelector("#chief-prompt").focus(); };
      toolbar.append(button);
    }
  }

  document.addEventListener("click", event => {
    if (event.target.closest("[data-session-role], #session-id-select, [data-new-session]")) allowSessionRender = true;
  }, true);
  document.addEventListener("input", event => {
    if (event.target?.id === "chief-prompt") window.__eccFocus = { start: event.target.selectionStart, end: event.target.selectionEnd };
  }, true);
  const observer = new MutationObserver(() => window.setTimeout(ensure, 0));
  observer.observe(document.body, { childList: true, subtree: true });
  window.setInterval(() => { allowSessionRender = false; }, 5000);
  window.setTimeout(ensure, 0);
})();
