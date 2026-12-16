/* Keep project conversation initialization and the operator editor separate. */
(function () {
  const seenConversations = new WeakSet();
  let olderAnchor = null;
  let composer = null;
  let restoreKey = "";

  function projectSessionRoute() {
    const parts = location.hash.slice(1).split("/");
    return parts[0] === "project" && parts[2] === "sessions" ? decodeURIComponent(parts[1]) : "";
  }

  function savedSelection(project) {
    try { return JSON.parse(localStorage.getItem(`ecc:session-selection:${project}`) || "{}"); } catch (_) { return {}; }
  }

  function saveSelection(project, role, sessionId) {
    if (!project) return;
    try { localStorage.setItem(`ecc:session-selection:${project}`, JSON.stringify({role, sessionId})); } catch (_) {}
  }

  function restoreProjectSession() {
    const project = projectSessionRoute();
    if (!project) { restoreKey = ""; return; }
    const saved = savedSelection(project);
    if (!saved.role && !saved.sessionId) return;
    const role = saved.role || "chief_engineer";
    const roleButton = document.querySelector(`[data-session-role="${CSS.escape(role)}"]`);
    if (!roleButton) return;
    if (!roleButton.classList.contains("active")) {
      roleButton.dispatchEvent(new Event("change", {bubbles: true}));
      return;
    }
    const select = document.querySelector("[data-session-select]");
    if (!select || select.options.length < 2) return;
    const sessionId = [...select.options].some(option => option.value === saved.sessionId) ? saved.sessionId : select.options[1].value;
    const key = `${project}:${role}:${sessionId}`;
    if (select.value !== sessionId) select.value = sessionId;
    if (restoreKey !== key) {
      restoreKey = key;
      saveSelection(project, role, sessionId);
      select.dispatchEvent(new Event("change", {bubbles: true}));
    }
  }

  function projectConversation() {
    return document.querySelector("#project-conversation");
  }

  function preserveComposer() {
    const current = document.querySelector("[data-project-composer]");
    if (current) {
      composer = current;
      return;
    }
    if (composer && document.querySelector(".project-session-workspace") && document.querySelector(".session-role-tab.active")?.dataset.sessionRole === "chief_engineer") {
      document.querySelector(".project-session-workspace")?.append(composer);
    }
  }

  function stabilizeConversation() {
    const box = projectConversation();
    if (!box) return;
    if (!seenConversations.has(box)) {
      seenConversations.add(box);
      requestAnimationFrame(() => requestAnimationFrame(() => { box.scrollTop = box.scrollHeight; }));
    }
    if (olderAnchor && box !== olderAnchor.box) {
      const anchor = olderAnchor;
      olderAnchor = null;
      requestAnimationFrame(() => { box.scrollTop = anchor.top + (box.scrollHeight - anchor.height); });
    }
  }

  document.addEventListener("click", event => {
    if (event.target.closest?.("[data-project-older]")) {
      const box = projectConversation();
      if (box) olderAnchor = {box, top: box.scrollTop, height: box.scrollHeight};
    }
  }, true);

  document.addEventListener("click", event => {
    const role = event.target.closest?.("[data-session-role]");
    if (!role) return;
    if (role.closest(".project-session-workspace")) {
      const project = projectSessionRoute();
      restoreKey = "";
      saveSelection(project, role.dataset.sessionRole, "");
      setTimeout(() => document.querySelector(`.project-session-workspace [data-session-role="${CSS.escape(role.dataset.sessionRole)}"]`)?.dispatchEvent(new Event("change", {bubbles: true})), 0);
    }
    setTimeout(() => {
      const monitorSelect = document.querySelector("#session-id-select");
      if (monitorSelect && monitorSelect.options.length > 1 && typeof window.selectSessionId === "function") {
        window.selectSessionId(role.dataset.sessionRole, monitorSelect.options[1].value);
        return;
      }
      const select = document.querySelector("[data-session-select]");
      if (select && !select.value && select.options.length > 1) {
        select.value = select.options[1].value;
        select.dispatchEvent(new Event("change", {bubbles: true}));
      }
    }, 0);
  });

  document.addEventListener("change", event => {
    if (!event.target.matches?.("[data-session-select]")) return;
    const project = projectSessionRoute();
    const role = document.querySelector(".session-role-tab.active")?.dataset.sessionRole || "chief_engineer";
    saveSelection(project, role, event.target.value);
  });

  window.addEventListener("hashchange", () => { restoreKey = ""; setTimeout(restoreProjectSession, 0); });

  const observer = new MutationObserver(() => {
    preserveComposer();
    stabilizeConversation();
    restoreProjectSession();
  });
  observer.observe(document.body, {childList: true, subtree: true});
  setTimeout(() => { preserveComposer(); stabilizeConversation(); restoreProjectSession(); }, 0);
})();
