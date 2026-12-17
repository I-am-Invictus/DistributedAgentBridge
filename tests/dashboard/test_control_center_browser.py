"""Opt-in Chromium coverage for the isolated V2 control-center fixture.

This module deliberately uses the running dashboard and its fixture-backed
records.  It does not fabricate engineering responses or send prompts.
"""

import json
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import sync_playwright


FIXTURE_ENV = "DAB_CC_FIXTURE"
URL_ENV = "DAB_CC_URL"
SCREENSHOTS_ENV = "DAB_CC_SCREENSHOTS"
PROJECT_ID = "control-center-fixture"
VIEWS = {
    "overview": "Current engineering objective",
    "roadmap": "Milestone roadmap",
    "organization": "Engineering organization",
    "tasks": "Tasks & deliverables",
    "activity": "Engineering activity",
    "acceptance": "Product Owner acceptance",
}


def _fixture_root() -> Path:
    root = Path(os.environ[FIXTURE_ENV]).resolve()
    assert root.is_dir() and root.parent == Path("/tmp/opencode") and root.name.startswith("control-center-fixture-")
    assert (root / "operator.json").is_file()
    return root


def _screenshot_dir() -> Path:
    directory = Path(os.getenv(SCREENSHOTS_ENV, "/tmp/opencode/control-center-screenshots")).resolve()
    assert directory.parent == Path("/tmp/opencode")
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _login(page, url: str, password: str) -> None:
    page.goto(url + "/#projects", wait_until="domcontentloaded")
    page.locator("input[name=username]").fill("operator")
    page.locator("input[name=password]").fill(password)
    page.locator("#login-form button").click()
    page.locator("#login").wait_for(state="hidden", timeout=15000)
    page.locator(f'[data-project-open="{PROJECT_ID}"]').click(timeout=15000)


@pytest.mark.skipif(not os.getenv(FIXTURE_ENV), reason="isolated V2 control-center fixture is opt-in")
def test_control_center_v2_views_documents_responsive_and_session_stability():
    """Exercise read-only V2 views against real fixture-backed records."""
    root = _fixture_root()
    url = os.getenv(URL_ENV, "http://127.0.0.1:46087")
    assert url.startswith("http://127.0.0.1:")
    credentials = json.loads((root / "operator.json").read_text())
    screenshots = _screenshot_dir()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000}, permissions=["clipboard-read", "clipboard-write"])
        _login(page, url, credentials["password"])

        for view, heading in VIEWS.items():
            page.locator(f'[data-project-tab="{view}"]').click()
            page.get_by_role("heading", name=heading, exact=True).wait_for(timeout=15000)
            page.screenshot(path=screenshots / f"{view}.png", full_page=True)

        page.locator('[data-project-tab="overview"]').click()
        page.get_by_text("Project details", exact=True).click()
        page.get_by_role("button", name="Open README.md", exact=True).click()
        page.locator("dialog.org-document").get_by_role("heading", name="README.md", exact=True).wait_for()
        page.get_by_role("button", name="Copy raw content").click()
        assert "# Control Center Fixture" in page.evaluate("navigator.clipboard.readText()")
        page.screenshot(path=screenshots / "document-README.md.png", full_page=True)
        page.locator("dialog.org-document").get_by_role("button", name="Close", exact=True).click()

        page.locator('[data-project-tab="tasks"]').click()
        page.get_by_role("heading", name="Tasks & deliverables", exact=True).wait_for()
        page.get_by_text("Write regression.txt", exact=True).click()
        page.get_by_text("Document the regression check and expected result.", exact=False).wait_for()
        page.screenshot(path=screenshots / "task-review.png", full_page=True)

        page.locator('[data-project-tab="sessions"]').click()
        page.locator("[data-session-role]").first.wait_for(timeout=15000)
        for role in ("chief_engineer", "engineering_manager", "worker_a", "worker_b"):
            page.locator(f'[data-session-role="{role}"]').click()
            page.locator(f'[data-session-role="{role}"].active').wait_for()
        page.locator('[data-session-role="chief_engineer"]').click()
        composer = page.locator("[data-project-prompt]")
        composer.wait_for(timeout=15000)
        draft = "preserve this first line\n" + ("historical polling draft\n" * 120)
        composer.fill(draft)
        composer.evaluate("el => { window.__ccComposer = el; el.focus(); el.setSelectionRange(9, 24); }")
        page.wait_for_timeout(5500)
        assert composer.input_value() == draft
        assert composer.evaluate(
            "el => el === window.__ccComposer && el === document.activeElement "
            "&& el.selectionStart === 9 && el.selectionEnd === 24"
        )
        page.screenshot(path=screenshots / "sessions.png", full_page=True)

        mobile = browser.new_page(viewport={"width": 375, "height": 812}, is_mobile=True)
        _login(mobile, url, credentials["password"])
        assert mobile.locator("body").evaluate("el => el.scrollWidth") <= 375
        mobile.locator('[data-project-tab="overview"]').click()
        mobile.get_by_role("heading", name="Current engineering objective", exact=True).wait_for()
        mobile.screenshot(path=screenshots / "overview-mobile.png", full_page=True)
        mobile.locator('[data-project-tab="sessions"]').click()
        mobile.locator("[data-project-prompt]").wait_for()
        assert mobile.locator("body").evaluate("el => el.scrollWidth") <= 375
        mobile.screenshot(path=screenshots / "sessions-mobile.png", full_page=True)
        mobile.close()
        empty = browser.new_page(viewport={"width": 1440, "height": 1000})
        _login(empty, url, credentials["password"])
        empty.goto(url + "/#project/control-center-empty/overview", wait_until="domcontentloaded")
        empty.get_by_text("No active milestone", exact=True).wait_for()
        empty.screenshot(path=screenshots / "overview-empty.png", full_page=True)
        browser.close()


@pytest.mark.skipif(
    os.getenv(FIXTURE_ENV) is None or os.getenv("DAB_CC_DESTRUCTIVE_FIXTURE") != "1",
    reason="acceptance mutations require explicit disposable-fixture opt-in",
)
def test_control_center_v2_acceptance_mutations_are_explicitly_opt_in():
    """Only an explicitly disposable fixture may acknowledge or decide evidence."""
    root = _fixture_root()
    url = os.getenv(URL_ENV, "http://127.0.0.1:46087")
    assert url.startswith("http://127.0.0.1:")
    credentials = json.loads((root / "operator.json").read_text())
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        _login(page, url, credentials["password"])
        page.locator('[data-project-tab="acceptance"]').click()
        page.get_by_role("heading", name="Product Owner acceptance", exact=True).wait_for()
        form = page.locator("form[data-org-accept]").first
        form.wait_for(timeout=15000)
        evidence_key = form.locator("xpath=ancestor::details[1]").get_attribute("data-preserve-key")
        evidence = page.locator(f'details[data-preserve-key="{evidence_key}"]')
        acknowledge = form.get_by_role("button", name="Acknowledge evidence", exact=True)
        if acknowledge.count() and acknowledge.is_visible():
            acknowledge.click()
        form.locator('textarea[name="feedback"]').fill("Disposable fixture acceptance check.")
        page.wait_for_timeout(10500)
        assert form.locator('textarea[name="feedback"]').input_value() == "Disposable fixture acceptance check."
        with page.expect_response(lambda response: response.url.endswith("/api/organization/accept")) as decision:
            form.get_by_role("button", name="Accept exact revision", exact=True).click()
        assert decision.value.ok
        payload = decision.value.request.post_data_json
        assert evidence_key == f'evidence:{payload["evidence_id"]}:{payload["evidence_revision"]}'
        evidence.locator("form").wait_for(state="detached")
        evidence.locator("summary").click()
        assert not evidence.evaluate("el => el.open")
        evidence.get_by_text("Decision: Accept", exact=True).wait_for(timeout=3000)

        projection = page.request.get(f"{url}/api/organization", params={"project_id": PROJECT_ID, "section": "evidence"})
        assert projection.ok
        exact = next(row for row in projection.json()["items"]
                     if row["evidence"]["evidence_id"] == payload["evidence_id"]
                     and row["evidence"]["evidence_revision"] == payload["evidence_revision"])
        assert exact["milestone"]["status"] == "accepted"
        assert exact["decision"]["verdict"] == "accept"
        assert exact["decision"]["feedback"] == "Disposable fixture acceptance check."
        page.screenshot(path=_screenshot_dir() / "acceptance-mutated.png", full_page=True)
        browser.close()


@pytest.mark.skipif(not os.getenv(FIXTURE_ENV), reason="isolated V2 control-center fixture is opt-in")
def test_historical_scrolling_with_session_transport_double():
    """The runtime records are real; only the read-only OpenCode session transport is doubled."""
    root = _fixture_root()
    url = os.getenv(URL_ENV, "http://127.0.0.1:46087")
    assert url.startswith("http://127.0.0.1:")
    password = json.loads((root / "operator.json").read_text())["password"]
    session = {"id": "test-bound-session", "title": "Checklist conversation", "model": "fixture/model"}
    current_count = 15

    def monitor(route):
        params = parse_qs(urlsplit(route.request.url).query)
        assert params["project_id"] == [PROJECT_ID] and params["session_id"] == [session["id"]]
        older = "before" in params
        message_ids = range(-15, 0) if older else range(current_count)
        route.fulfill(json={"session": session, "messages": [
            {"id": str(i), "role": "assistant", "parts": [{"type": "text", "text": f"History entry {i}\n" + "Verification evidence line\n" * 10}]}
            for i in message_ids], "history": {"has_older": not older, "before": 15 if not older else 30}})

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000}, service_workers="block")
        page.route("**/api/session-overview?*", lambda route: route.fulfill(json={"agents": [
            {"role": "chief_engineer", "status": "available", "configured_model": "fixture/model", "sessions": [session],
             "models": [{"id": "fixture/model", "name": "Fixture model"}], "default_model": "fixture/model"}]}))
        page.route("**/api/session-monitor?*", monitor)
        _login(page, url, password)
        page.locator('[data-project-tab="sessions"]').click()
        box = page.locator("#project-conversation")
        box.locator('[data-message-id="14"]').wait_for()
        box.evaluate("el => { el.scrollTop = 200; }")
        current_count = 16
        box.locator('[data-message-id="15"]').wait_for(timeout=10000)
        assert box.evaluate("el => el.scrollTop") == 200
        page.locator("[data-project-new-activity]").wait_for()
        page.locator("[data-project-older]").click()
        box.locator('[data-message-id="-15"]').wait_for()
        assert box.evaluate("el => el.scrollTop") > 200
        page.get_by_role("button", name="Evidence", exact=True).click()
        page.get_by_role("button", name="Open README.md", exact=True).click()
        page.locator("dialog").get_by_role("heading", name="README.md").wait_for()
        position = box.evaluate("el => el.scrollTop")
        page.get_by_role("button", name="Close", exact=True).click()
        assert box.evaluate("el => el.scrollTop") == position
        page.screenshot(path=_screenshot_dir() / "sessions-history.png", full_page=True)
        browser.close()


@pytest.mark.skipif(not os.getenv(FIXTURE_ENV), reason="isolated V2 control-center fixture is opt-in")
def test_clipboard_fallback_on_plain_http():
    root = _fixture_root()
    local = urlsplit(os.environ.get(URL_ENV, "http://127.0.0.1:46087"))
    assert local.hostname == "127.0.0.1" and local.port is not None
    password = json.loads((root / "operator.json").read_text())["password"]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--host-resolver-rules=MAP cc-fixture.test 127.0.0.1", "--no-proxy-server"])
        page = browser.new_page()
        _login(page, f"http://cc-fixture.test:{local.port}", password)
        assert page.evaluate("!window.isSecureContext && !navigator.clipboard")
        page.get_by_text("Project details", exact=True).click()
        page.get_by_role("button", name="Open README.md").click()
        page.get_by_role("button", name="Copy raw content").click()
        page.get_by_text("Copied raw content.", exact=True).wait_for()
        browser.close()
