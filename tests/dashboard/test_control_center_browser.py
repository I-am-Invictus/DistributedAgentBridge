"""Chromium regressions and opt-in acceptance for the V2 control center.

Local regressions use transport doubles and do not send prompts to the runtime.
"""

import json
import os
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from agent_bridge_dashboard.app import DashboardServer, DashboardState, RuntimeClient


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


def test_isolated_activation_history_preserves_exact_text_and_selection_on_poll(monkeypatch):
    state = DashboardState("mock", RuntimeClient("http://unused", "read"), session_config={
        "_v2_projects": [PROJECT_ID], "_v2_owner_token": "owner",
    })
    project = {**state.fixture["projects"][0], "project_id": PROJECT_ID}
    state.fixture["projects"] = [project]
    observed = 0
    reply = "Exact <reply>&\n  Indented second line."
    records = [
        {"activation_id": "turn-2", "status": "completed", "session_id": "session-2",
         "instruction": "Report progress", "outcome": json.dumps({"result": {"stdout": json.dumps({
             "type": "text", "part": {"type": "text", "text": reply},
         })}})},
        {"activation_id": "turn-1", "status": "failed", "session_id": None,
         "outcome": {"result": "no_output", "diagnostic": "Runner exited before producing a reply."}},
    ]

    def rpc(operation, params):
        nonlocal observed
        if operation == "v2_activation_list":
            observed += 1
            return {"result": {"activations": [dict(record, project_id=PROJECT_ID, principal_id="chief-1",
                role="chief_engineer", model="test/observed", endpoint_key="systemd-s1-opencode-a") for record in records]}}
        if operation == "v2_execution_roles":
            return {"result": {"roles": [{"principal_id": "chief-1", "role": "chief_engineer",
                "model": "test/configured", "endpoint_key": "systemd-s1-opencode-a", "inference_host": "host-a"}]}}
        assert operation == "v2_project_projection"
        return {"result": {"project": project, "items": []}}

    monkeypatch.setattr(state.v2_owner, "rpc", rpc)
    config = {"mode": "mock", "username": "operator", "password": "secret", "secret": "test-secret", "auth_disabled": False}
    with DashboardServer(("127.0.0.1", 0), state, config) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                page = browser.new_page(service_workers="block")
                monitor_requests = []
                page.on("request", lambda request: monitor_requests.append(request.url) if "/api/session-monitor" in request.url else None)
                _login(page, f"http://127.0.0.1:{server.server_port}", "secret")
                page.locator('[data-project-tab="sessions"]').click()
                box = page.locator("#project-conversation")
                model_text = box.locator("section", has_text="Recorded model reply").locator(".session-message-text")
                assert model_text.text_content() == reply
                assert box.get_by_text("Report progress", exact=True).is_visible()
                picker = page.get_by_label("Runtime activation history")
                picker.select_option("turn-1")
                assert box.get_by_text("Instruction not recorded in the public activation.").is_visible()
                assert box.get_by_text("Runner exited before producing a reply.").is_visible()
                assert model_text.count() == 0
                composer = page.locator("[data-project-prompt]")
                composer.fill("Preserve this draft")
                composer.evaluate("el => { el.focus(); el.setSelectionRange(2, 7); }")
                box.evaluate("el => { window.record = el.firstElementChild; }")
                before = observed
                with page.expect_response(lambda response: "/api/session-overview?" in response.url, timeout=15000):
                    pass
                assert observed > before
                assert picker.input_value() == "turn-1"
                assert box.evaluate("el => el.firstElementChild === window.record")
                assert composer.evaluate("el => el.value === 'Preserve this draft' && el === document.activeElement && el.selectionStart === 2 && el.selectionEnd === 7")
                assert monitor_requests == []
                browser.close()
        finally:
            server.shutdown()


@pytest.mark.parametrize(("accepted", "initial", "observed", "edit"), [
    (True, "sending", "completed", None),
    (True, "sending", "completed", "New draft"),
    (True, "sending", "completed", "Report progress"),
    (True, "sending", "failed", None),
    (True, "ambiguous", "completed", None),
    (False, "sending", "completed", None),
], ids=["completed", "edited", "edited-back", "failed", "ambiguous", "rejected"])
def test_chief_turn_reconciles_only_confirmed_completion_on_poll(accepted, initial, observed, edit):
    state = DashboardState("mock", RuntimeClient("http://unused", "read"), session_config={
        "_v2_projects": [PROJECT_ID],
    })
    project = {**state.fixture["projects"][0], "project_id": PROJECT_ID, "metadata": {"activation_enabled": True}}
    state.fixture["projects"] = [project]
    config = {"mode": "mock", "username": "operator", "password": "secret", "secret": "test-secret", "auth_disabled": False}
    instruction = "Report progress"
    activation = None

    def turn(route):
        nonlocal activation
        assert route.request.post_data_json == {"project_id": PROJECT_ID, "instruction": instruction}
        activation = {"activation_id": "turn-1", "origin_id": route.request.headers["idempotency-key"],
                      "project_id": PROJECT_ID, "role": "chief_engineer", "status": initial}
        route.fulfill(json={"accepted": accepted, "activation": activation})

    def overview(route):
        records = [activation] if activation else []
        route.fulfill(json={"isolated": True, "chief_turn_configured": True, "activations": records,
                            "agents": [{"role": "chief_engineer", "activations": records}]})

    with DashboardServer(("127.0.0.1", 0), state, config) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                page = browser.new_page(service_workers="block")
                page.clock.install()
                page.route("**/api/session-overview?*", overview)
                page.route("**/api/organization?*", lambda route: route.fulfill(json={"project": project, "items": []}))
                page.route("**/api/v2/chief-turn", turn)
                _login(page, f"http://127.0.0.1:{server.server_port}", "secret")
                page.locator('[data-project-tab="sessions"]').click()
                composer = page.locator("[data-project-prompt]")
                send = page.get_by_role("button", name="Start Chief turn")
                status = page.locator("[data-compose-status]")
                box = page.locator("#project-conversation")
                composer.fill(instruction)
                send.click()
                expect(status).to_contain_text(f"Chief activation {initial}.")
                delivered = accepted and initial == "sending"
                expect(status).to_contain_text("Instruction delivered" if delivered else "Draft retained")
                expect(composer).to_have_value("" if delivered else instruction)
                box.get_by_text("Technical evidence", exact=True).click()
                expect(box.get_by_text("Activation: turn-1", exact=False)).to_be_visible()
                if edit is not None:
                    composer.fill("Interim edit")
                    composer.fill(edit)
                composer.evaluate("el => { el.focus(); el.setSelectionRange(2, 7, 'backward'); }")
                activation = {**activation, "status": observed}
                if observed == "completed":
                    # The production wire format puts the versioned reply JSON inside outcome.result.
                    activation["outcome"] = {"result": r'{"version":1,"kind":"reply","payload":{"message":"Exact <reply>&\n  Indented second line."}}'}
                    if not accepted:
                        activation["instruction"] = instruction
                if observed == "failed":
                    activation["outcome"] = json.dumps({"diagnostic": "Model output token limit reached; narrow the objective."})
                page.clock.run_for(12000)
                expect(box.locator("section", has_text="Runtime activation").locator(".session-message-text")).to_contain_text(observed)
                delivered = delivered or not accepted
                if observed == "failed":
                    expect(status).to_contain_text("Model output token limit reached; narrow the objective.")
                else:
                    expect(status).to_contain_text("No applied engineering action is recorded")
                expect(status).to_contain_text("Instruction delivered" if delivered else "Draft retained")
                expected_draft = "" if delivered and edit is None else (edit or instruction)
                expect(composer).to_have_value(expected_draft)
                expect(composer).to_be_focused()
                if expected_draft:
                    assert composer.evaluate("el => [el.selectionStart, el.selectionEnd, el.selectionDirection]") == [2, 7, "backward"]
                assert page.evaluate("key => localStorage.getItem(key) === null", f"ecc:prompt-uncertain:{PROJECT_ID}") == delivered
                if observed == "completed":
                    reply = box.locator("section", has_text="Recorded model reply").locator(".session-message-text")
                    expect(reply).to_be_visible()
                    assert reply.text_content() == "Exact <reply>&\n  Indented second line."
                browser.close()
        finally:
            server.shutdown()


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
        task = page.locator("details[data-preserve-key^='task:'][open]")
        task.get_by_text("Landed commit", exact=True).wait_for()
        task.get_by_text("Current responsibility", exact=True).wait_for()
        page.screenshot(path=screenshots / "task-review.png", full_page=True)

        page.locator('[data-project-tab="activity"]').click()
        message = page.locator("[data-communication]").filter(has_text="The checklist is awaiting Product Owner acceptance.")
        message.get_by_text("Delivery", exact=True).wait_for()
        message.get_by_text("acknowledged by manager", exact=False).wait_for()

        page.locator('[data-project-tab="sessions"]').click()
        page.locator("[data-session-role]").first.wait_for(timeout=15000)
        for role in ("chief_engineer", "engineering_manager", "worker_a", "worker_b"):
            page.locator(f'[data-session-role="{role}"]').click()
            page.locator(f'[data-session-role="{role}"].active').wait_for()
        page.locator('[data-session-role="chief_engineer"]').click()
        composer = page.locator("[data-project-prompt]")
        composer.wait_for(timeout=15000)
        assert page.get_by_role("button", name="Start Chief turn").is_disabled()
        page.get_by_text("Activation is disabled for this project.", exact=True).wait_for()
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
    not os.getenv(FIXTURE_ENV) or os.getenv("DAB_CC_DESTRUCTIVE_FIXTURE") != "1",
    reason="registration mutations require explicit disposable-fixture opt-in",
)
def test_register_and_configure_project_through_portfolio():
    root = _fixture_root()
    url = os.environ[URL_ENV]
    assert urlsplit(url).hostname == "127.0.0.1"
    password = json.loads((root / "operator.json").read_text())["password"]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        _login(page, url, password)
        page.get_by_role("link", name="Projects /").click()
        page.get_by_role("button", name="Register Project", exact=True).click()
        dialog = page.get_by_role("dialog", name="Register project")
        dialog.get_by_label("Project name").fill("Trial registration")
        expect(dialog.get_by_role("button", name="Browse server directories")).to_be_hidden()
        page.wait_for_timeout(5200)
        assert dialog.get_by_label("Project name").input_value() == "Trial registration"
        with page.expect_response(lambda r: r.url.endswith("/api/projects/register")) as response:
            dialog.get_by_role("button", name="Register and provision", exact=True).click()
        assert response.value.ok, response.value.text()
        project_id = response.value.json()["project"]["project_id"]
        dialog.get_by_role("link", name="Open project").wait_for()
        dialog.get_by_role("button", name="Close").click()
        page.get_by_role("button", name="Configure mode").click()
        dialog = page.get_by_role("dialog", name="Configure orchestration mode")
        dialog.get_by_label("Project", exact=True).select_option(project_id)
        dialog.get_by_label("Orchestration mode").select_option("hierarchical")
        with page.expect_response(lambda r: r.url.endswith("/api/projects/mode")) as response:
            dialog.get_by_role("button", name="Save mode").click()
        assert response.value.ok, response.value.text()
        assert response.value.json()["project"]["metadata"]["orchestration_mode"] == "hierarchical"
        dialog.get_by_role("link", name="Open project").click()
        page.wait_for_url(f"**/#project/{project_id}/overview")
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
def test_chief_turn_keeps_draft_when_delivery_is_ambiguous():
    root = _fixture_root()
    url = os.environ[URL_ENV]
    assert urlsplit(url).hostname == "127.0.0.1"
    password = json.loads((root / "operator.json").read_text())["password"]
    turns = []

    def turn(route):
        turns.append(route.request.post_data_json)
        route.fulfill(json={"accepted": True, "activation": {"status": "ambiguous"}})

    def projection(route):
        response = route.fetch()
        payload = response.json()
        payload["project"]["metadata"]["activation_enabled"] = True
        route.fulfill(response=response, json=payload)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(service_workers="block")
        # No Chief POST can reach the runtime in this test.
        page.route("**/api/v2/chief-turn", turn)
        page.route("**/api/organization?*", projection)
        _login(page, url, password)
        page.locator('[data-project-tab="sessions"]').click()
        composer = page.locator("[data-project-prompt]")
        composer.fill("Check the trial workflow.")
        page.locator('[data-session-role="worker_a"]').click()
        page.locator('[data-session-role="chief_engineer"]').click()
        assert composer.input_value() == "Check the trial workflow."
        page.get_by_text("Starts a new runtime turn, not a reply to the selected session.").wait_for()
        assert turns == []
        page.get_by_role("button", name="Start Chief turn").click()
        page.get_by_text("Chief activation ambiguous. Draft retained", exact=False).wait_for()
        assert composer.input_value() == "Check the trial workflow."
        assert turns == [{"project_id": PROJECT_ID, "instruction": "Check the trial workflow."}]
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
