"""Browser acceptance for the isolated runtime-owned R5 autonomous workflow."""

import json
import os
from pathlib import Path
import re

import pytest
from playwright.sync_api import sync_playwright


@pytest.mark.skipif(not os.getenv("DAB_D2_AUTONOMOUS_FIXTURE"), reason="isolated D2 autonomous fixture is opt-in")
def test_dashboard_drives_autonomous_workflow_without_intermediate_rpc():
    root = Path(os.environ["DAB_D2_AUTONOMOUS_FIXTURE"])
    url = os.environ["DAB_D2_AUTONOMOUS_URL"]
    credentials = json.loads((root / "operator.json").read_text())
    screenshots = Path(os.getenv("DAB_D2_SCREENSHOTS", "/tmp/opencode/d2-autonomous-screenshots"))
    screenshots.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.goto(url + "/#projects", wait_until="domcontentloaded")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill(credentials["password"])
        page.locator("#login-form button").click()
        page.locator("#login").wait_for(state="hidden", timeout=15000)
        page.locator('[data-project-open="p"]').click()
        page.get_by_role("heading", name="Current engineering objective", exact=True).wait_for(timeout=15000)
        page.screenshot(path=screenshots / "overview.png", full_page=True)

        page.locator('[data-project-tab="organization"]').click()
        page.get_by_role("heading", name="Engineering team", exact=True).wait_for(timeout=15000)
        page.screenshot(path=screenshots / "organization.png", full_page=True)

        page.locator('[data-project-tab="sessions"]').click()
        composer = page.locator("[data-project-prompt]")
        composer.wait_for(timeout=15000)
        composer.fill("Define and execute the complete bounded fixture milestone.")
        page.get_by_role("button", name=re.compile("send instruction|start & send", re.I)).click()
        page.get_by_text(re.compile("Chief activation (accepted|completed)"), exact=False).wait_for(timeout=30000)
        page.screenshot(path=screenshots / "chief-session.png", full_page=True)

        page.locator('[data-project-tab="tasks"]').click()
        page.get_by_role("heading", name="Tasks & deliverables", exact=True).wait_for(timeout=30000)
        for item in page.locator("details.cc-row").all():
            item.click()
        page.get_by_text("correct", exact=False).wait_for(timeout=30000)
        page.screenshot(path=screenshots / "task-corrections.png", full_page=True)

        page.locator('[data-project-tab="activity"]').click()
        page.get_by_role("heading", name="Engineering activity", exact=True).wait_for(timeout=30000)
        page.get_by_text("engineering handoff", exact=False).first.wait_for(timeout=30000)
        page.screenshot(path=screenshots / "communications.png", full_page=True)

        page.locator('[data-project-tab="sessions"]').click()
        for role, filename in (("engineering_manager", "manager-session.png"),
                               ("worker_a", "worker-a-execution.png"),
                               ("worker_b", "worker-b-execution.png")):
            page.locator(f'[data-session-role="{role}"]').click()
            page.screenshot(path=screenshots / filename, full_page=True)

        page.locator('[data-project-tab="acceptance"]').click()
        page.get_by_role("heading", name="Product Owner acceptance", exact=True).wait_for(timeout=30000)
        form = page.locator("form[data-org-accept]").first
        form.wait_for(timeout=30000)
        evidence_key = form.locator("xpath=ancestor::details[1]").get_attribute("data-preserve-key")
        evidence = page.locator(f'details[data-preserve-key="{evidence_key}"]')
        page.screenshot(path=screenshots / "awaiting-acceptance.png", full_page=True)
        acknowledge = form.get_by_role("button", name="Acknowledge evidence", exact=True)
        if acknowledge.is_visible():
            acknowledge.click()
        form.locator('textarea[name="feedback"]').fill("Reviewed exact delivery and runtime verification evidence.")
        form.get_by_role("button", name="Accept exact revision", exact=True).click()
        evidence.locator("summary").get_by_text("Decision: Accept", exact=True).wait_for(timeout=30000)
        page.screenshot(path=screenshots / "accepted.png", full_page=True)
        mobile = browser.new_page(viewport={"width": 375, "height": 812}, is_mobile=True)
        mobile.goto(url + "/#projects", wait_until="domcontentloaded")
        mobile.locator("input[name=username]").fill("operator")
        mobile.locator("input[name=password]").fill(credentials["password"])
        mobile.locator("#login-form button").click()
        mobile.locator("#login").wait_for(state="hidden", timeout=15000)
        mobile.locator('[data-project-open="p"]').click()
        mobile.get_by_role("heading", name="Current engineering objective", exact=True).wait_for(timeout=15000)
        assert mobile.locator("body").evaluate("el => el.scrollWidth") <= 375
        mobile.screenshot(path=screenshots / "accepted-mobile.png", full_page=True)
        mobile.close()
        browser.close()
