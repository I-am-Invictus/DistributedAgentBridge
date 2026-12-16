/* Isolated repository document viewer; it owns only dialogs it creates. */
(function () {
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  let activeDialog;

  async function request(path) {
    const response = await fetch(path, {cache: "no-store", credentials: "same-origin"});
    let value;
    try { value = await response.json(); }
    catch (_) { throw new Error(`Request failed (${response.status})`); }
    if (!response.ok) throw new Error(value.error?.message || value.message || `Request failed (${response.status})`);
    return value;
  }

  function renderMarkdown(content) {
    let code = false;
    const output = [];
    for (const line of String(content ?? "").split("\n")) {
      if (line.startsWith("```")) {
        code = !code;
        output.push(code ? "<pre><code>" : "</code></pre>");
        continue;
      }
      if (code) {
        output.push(esc(line) + "\n");
        continue;
      }
      const heading = line.match(/^(#{1,6})\s+(.+)$/);
      const safeLine = esc(line)
        .replace(/`([^`]+)`/g, "<code>$1</code>")
        .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
      output.push(heading ? `<h${heading[1].length}>${esc(heading[2])}</h${heading[1].length}>` : line ? `<p>${safeLine}</p>` : "");
    }
    return output.join("") + (code ? "</code></pre>" : "");
  }

  function rememberFocus() {
    const element = document.activeElement;
    const selection = element && typeof element.selectionStart === "number" ? {
      start: element.selectionStart,
      end: element.selectionEnd,
      direction: element.selectionDirection,
    } : null;
    return {element, selection};
  }

  function restoreFocus(previous) {
    if (!previous.element || !previous.element.isConnected) return;
    previous.element.focus({preventScroll: true});
    if (previous.selection && typeof previous.element.setSelectionRange === "function") {
      previous.element.setSelectionRange(previous.selection.start, previous.selection.end, previous.selection.direction);
    }
  }

  async function copyRaw(content, status) {
    let clipboardError;
    if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(content);
        status.textContent = "Copied raw content.";
        return;
      } catch (error) { clipboardError = error; }
    }

    const fallback = document.createElement("textarea");
    const previous = rememberFocus();
    fallback.value = content;
    fallback.setAttribute("readonly", "");
    fallback.setAttribute("aria-hidden", "true");
    fallback.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0";
    const dialog = status.closest("dialog");
    dialog.append(fallback);
    fallback.focus({preventScroll: true});
    fallback.select();
    let copied = false;
    try { copied = document.execCommand("copy"); }
    catch (error) { clipboardError = error; }
    fallback.remove();
    restoreFocus(previous);
    if (copied) {
      status.textContent = "Copied raw content.";
      return;
    }
    const detail = clipboardError?.message ? ` (${clipboardError.message})` : "";
    throw new Error(`Clipboard unavailable${detail}. Select the raw content and copy it manually.`);
  }

  async function openDocument(project, path, role = "", sessionId = "") {
    const previousFocus = rememberFocus();
    const navigation = location.hash;
    if (activeDialog?.open) activeDialog.close();
    const dialog = document.createElement("dialog");
    activeDialog = dialog;
    dialog.className = "org-document";
    dialog.setAttribute("aria-labelledby", "cc-document-title");
    dialog.innerHTML = '<header class="cc-doc-header"><h3 id="cc-document-title">Repository document</h3><form method="dialog"><button type="submit" class="secondary">Close</button></form></header><div class="cc-doc-body"><p role="status">Loading document...</p><div data-doc-content></div></div>';
    document.body.append(dialog);
    const onHashChange = () => { if (navigation !== location.hash && dialog.open) dialog.close(); };
    const close = () => {
      if (activeDialog === dialog) activeDialog = null;
      window.removeEventListener("hashchange", onHashChange);
      if (dialog._objectUrl) URL.revokeObjectURL(dialog._objectUrl);
      dialog.remove();
      restoreFocus(previousFocus);
    };
    dialog.addEventListener("close", close, {once: true});
    window.addEventListener("hashchange", onHashChange, {once: true});
    dialog.showModal();
    const status = dialog.querySelector("[role=status]");
    try {
      const query = new URLSearchParams({project_id: project, path, role, session_id: sessionId});
      const data = await request(`/api/document?${query}`);
      if (!dialog.open || navigation !== location.hash) return;
      dialog.querySelector("h3").textContent = data.path;
      const body = dialog.querySelector("[data-doc-content]");
      body.innerHTML = `<p class="muted">${esc(data.directory)} @ <code>${esc(data.revision)}</code></p><div class="org-links"><button type="button" class="secondary" data-doc-copy>Copy raw content</button><a class="secondary" data-doc-download>Download</a></div>${data.format === "markdown" ? `<section aria-label="Rendered Markdown">${renderMarkdown(data.content)}</section>` : ""}<details ${data.format === "text" ? "open" : ""}><summary>Raw content</summary><pre>${esc(data.content)}</pre></details>`;
      dialog._objectUrl = URL.createObjectURL(new Blob([data.content], {type: "text/plain;charset=utf-8"}));
      const download = body.querySelector("[data-doc-download]");
      download.href = dialog._objectUrl;
      download.download = String(data.path).split("/").pop() || "document.txt";
      body.querySelector("[data-doc-copy]").onclick = async () => {
        try { await copyRaw(data.content, status); }
        catch (error) { status.textContent = error.message; }
      };
      status.textContent = "";
    } catch (error) {
      if (dialog.open) status.textContent = error.message || "Unable to load document.";
    }
  }

  window.controlCenterDocuments = {openDocument};
})();
