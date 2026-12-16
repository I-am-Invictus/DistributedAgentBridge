"""Opt-in browser smoke against the isolated preview, never production."""

import json
import os
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright


@pytest.mark.skipif(not os.getenv("DAB_PREVIEW_ROOT"), reason="isolated preview is opt-in")
def test_live_preview_views_and_controls():
    root = Path(os.environ["DAB_PREVIEW_ROOT"]).resolve()
    assert root.parent == Path("/tmp/opencode") and root.name.startswith("engineering-sandbox-")
    url = "http://127.0.0.1:" + os.getenv("DAB_PREVIEW_PORT", "14390")
    password = json.loads((root / "operator.json").read_text())["password"]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000}, permissions=["clipboard-read", "clipboard-write"])
        assert page.request.get(url + "/api/document?project_id=engineering-sandbox&path=README.md").status == 401
        page.goto(url + "/#projects", wait_until="domcontentloaded")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill(password)
        page.locator("#login-form button").click()
        page.locator('[data-project-open="engineering-sandbox"]').click(timeout=15000)
        page.get_by_text("Current engineering objective", exact=True).wait_for(timeout=15000)
        page.screenshot(path=root / "overview.png", full_page=True)
        page.get_by_role("button", name="Open README.md").click()
        page.get_by_role("heading", name="EngineeringSandbox", exact=True).last.wait_for()
        page.get_by_role("button", name="Copy raw content").click()
        page.get_by_text("Copied raw content.").wait_for()
        assert page.evaluate("navigator.clipboard.readText()") == "# EngineeringSandbox\n\nDisposable milestone trial. No production code.\n"
        page.screenshot(path=root / "document.png", full_page=True)
        page.get_by_role("button", name="Close", exact=True).click()
        for selector, heading in [("roadmap", "Milestone roadmap"), ("organization", "Engineering organization"),
                                  ("tasks", "Tasks & deliverables"), ("activity", "Engineering activity"),
                                  ("acceptance", "Product Owner acceptance")]:
            page.locator(f"[data-project-tab={selector}]").click()
            page.get_by_role("heading", name=heading, exact=True).wait_for()
        page.locator("[data-project-tab=overview]").click()
        page.get_by_role("button", name="Suspend execution").click()
        page.get_by_role("button", name="Resume execution").wait_for()
        page.get_by_role("button", name="Resume execution").click()
        page.get_by_role("button", name="Suspend execution").wait_for()
        page.locator("[data-project-tab=sessions]").click()
        draft = ("keep this multiline draft\n" * 400).strip()
        composer = page.locator("[data-project-prompt]")
        composer.fill(draft)
        composer.evaluate("el => { window.previewComposer = el; el.focus(); el.setSelectionRange(7, 22); }")
        page.wait_for_timeout(5500)
        assert composer.input_value() == draft
        assert composer.evaluate("el => el === window.previewComposer && el === document.activeElement && el.selectionStart === 7 && el.selectionEnd === 22")
        page.screenshot(path=root / "sessions.png", full_page=True)
        browser.close()


@pytest.mark.skipif(os.getenv("DAB_PREVIEW_PROMPT") != "1", reason="real local inference requires explicit opt-in")
def test_single_local_chief_connectivity():
    root = Path(os.environ["DAB_PREVIEW_ROOT"]).resolve()
    assert root.parent == Path("/tmp/opencode") and root.name.startswith("engineering-sandbox-")
    url = "http://127.0.0.1:" + os.getenv("DAB_PREVIEW_PORT", "14390")
    password = json.loads((root / "operator.json").read_text())["password"]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.goto(url + "/#project/engineering-sandbox/sessions", wait_until="domcontentloaded")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill(password)
        page.locator("#login-form button").click()
        page.locator('[data-compose-model] option[value="thor2/qwen4-35b-a3b"]').wait_for(state="attached", timeout=20000)
        page.locator("[data-project-prompt]").fill("Connectivity check only. Do not use tools or make changes. Reply with exactly SANDBOX_CONNECTED.")
        csrf = page.request.get(url + "/api/session-mutation-token").json()["csrf_token"]
        session_id = None
        try:
            with page.expect_response(lambda response: response.url.endswith("/api/chief-engineer/prompt"), timeout=20000) as event:
                page.locator("[data-send-project]").click()
            reply = event.value.json()
            session_id = reply.get("session_id")
            assert reply.get("accepted") is True, reply
            page.locator("#project-conversation .session-message-text").get_by_text("SANDBOX_CONNECTED", exact=True).wait_for(timeout=45000)
            page.screenshot(path=root / "chief-connectivity.png", full_page=True)
        finally:
            if session_id:
                page.request.post(url + "/api/agents/stop", headers={"X-CSRF-Token": csrf, "Idempotency-Key": "preview-smoke-stop-" + session_id},
                                  data={"project_id": "engineering-sandbox", "role": "chief_engineer", "session_id": session_id}, timeout=10000)
            browser.close()
