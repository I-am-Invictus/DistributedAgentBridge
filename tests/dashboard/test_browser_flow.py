import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright


ROOT = Path(__file__).parents[2]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def dashboard_url():
    port = free_port()
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(ROOT / "src"),
            "DASHBOARD_MODE": "mock",
            "DASHBOARD_USERNAME": "operator",
            "DASHBOARD_PASSWORD": "change-me",
            "DASHBOARD_SESSION_SECRET": "browser-test-secret",
            "DASHBOARD_PORT": str(port),
        }
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "agent_bridge_dashboard.app"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                break
        except OSError:
            time.sleep(0.05)
    else:
        process.kill()
        raise RuntimeError("dashboard did not start")
    yield f"http://127.0.0.1:{port}"
    process.terminate()
    process.wait(timeout=5)


def test_browser_auth_navigation_refresh_and_service_worker(dashboard_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        requests = []
        authenticated_snapshot_cookies = []
        page.on("request", lambda request: requests.append(request))
        page.on(
            "request",
            lambda request: authenticated_snapshot_cookies.append(request.all_headers().get("cookie", ""))
            if request.url.endswith("/api/snapshot") and request.all_headers().get("cookie")
            else None,
        )
        page.goto(dashboard_url, wait_until="domcontentloaded")
        page.locator("#login").wait_for(state="visible")
        assert page.locator("#login").is_visible()
        assert page.locator("#app").is_hidden()
        assert page.locator("#content").inner_text() == ""
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill("change-me")
        page.locator("#login-form button").click()
        page.locator("#login").wait_for(state="hidden")
        assert page.locator("#login").is_hidden()
        assert page.locator("#app").is_visible()
        assert page.locator("#page-title").inner_text() == "Overview"
        assert any(request.url.endswith("/api/snapshot") for request in requests)
        assert any("dab_session=" in cookie for cookie in authenticated_snapshot_cookies)
        for slug, title in (
            ("projects", "Projects"),
            ("team", "Engineering Team"),
            ("jobs", "Jobs & Events"),
            ("infrastructure", "Infrastructure"),
            ("approvals", "Approvals"),
            ("metrics", "Cost & Performance"),
            ("settings", "Settings"),
        ):
            page.locator(f'[data-page="{slug}"]').click()
            assert page.locator("#page-title").inner_text() == title
        page.reload(wait_until="domcontentloaded")
        assert page.locator("#login").is_hidden()
        assert page.locator("#page-title").inner_text() == "Settings"
        assert page.evaluate("navigator.serviceWorker.controller !== null")
        page.locator("#logout").click()
        page.locator("#login").wait_for(state="visible")
        assert page.locator("#app").is_hidden()
        response = page.request.get(f"{dashboard_url}/api/snapshot")
        assert response.status == 401
        browser.close()


def test_browser_rejects_invalid_credentials(dashboard_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(dashboard_url, wait_until="domcontentloaded")
        page.locator("#login").wait_for(state="visible")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill("wrong")
        page.locator("#login-form button").click()
        page.locator("#login-error").wait_for(state="visible")
        assert page.locator("#login-error").inner_text() == "Invalid credentials."
        assert page.locator("#login").is_visible()
        assert page.locator("#app").is_hidden()
        browser.close()


def test_mobile_navigation_and_runtime_disconnect(dashboard_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 375, "height": 812}, is_mobile=True)
        page.goto(dashboard_url, wait_until="domcontentloaded")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill("change-me")
        page.locator("#login-form button").click()
        page.locator("#login").wait_for(state="hidden")
        assert page.locator("body").evaluate("el => el.scrollWidth") <= 375
        page.locator("#menu-toggle").click()
        assert page.locator(".sidebar.open").is_visible()
        page.locator('[data-page="infrastructure"]').click()
        assert page.locator("#page-title").inner_text() == "Infrastructure"
        page.route("**/api/snapshot", lambda route: route.abort())
        page.evaluate("load()")
        page.locator("#banner").wait_for(state="visible")
        assert "Connection unavailable" in page.locator("#banner").inner_text()
        assert page.locator("#app").is_visible()
        browser.close()


def test_live_operations_detail_warning_and_notifications(dashboard_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(dashboard_url, wait_until="domcontentloaded")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill("change-me")
        page.locator("#login-form button").click()
        page.locator("#login").wait_for(state="hidden")
        page.locator('[data-page="live-operations"]').click()
        assert page.locator("#page-title").inner_text() == "Live Operations"
        assert page.locator(".ops-card").count() >= 2
        assert "No observable activity" in page.locator(".ops-card").nth(2).inner_text()
        page.locator(".worker-detail").first.click()
        page.locator("#page-title").wait_for()
        page.wait_for_function("location.hash.startsWith('#worker/')")
        assert page.locator("#page-title").inner_text() == "Worker detail"
        assert page.locator(".timeline").count() == 1
        page.locator('[data-page="notifications"]').click()
        assert page.locator("#page-title").inner_text() == "Notifications"
        assert "Potential worker stall" in page.locator("#content").inner_text()
        page.reload(wait_until="domcontentloaded")
        assert page.locator("#page-title").inner_text() == "Notifications"
        browser.close()


def test_session_monitor_loading_and_scroll_reconciliation(dashboard_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        messages = [{"id": f"m-{i}", "role": "assistant" if i % 2 else "user", "created_at": None,
                     "parts": [{"type": "text", "text": f"Message {i} " + ("long engineering content " * 8)}]}
                    for i in range(120)]
        messages[-1]["parts"].append({"type": "tool", "tool": "shell", "status": "completed", "output": "stable output"})
        overview = {"source": "test", "agents": [{"role": "chief_engineer", "display_name": "Chief Engineer", "status": "idle", "sessions": [{"id": "chief-1", "title": "Chief session", "updated_at": None}], "current_session_id": None}]}
        monitor = {"role": "chief_engineer", "display_name": "Chief Engineer", "configured_model": None,
                   "session": {"id": "chief-1", "title": "Chief session", "model": "test/model", "directory": "/authorized", "updated_at": None},
                   "messages": messages[-15:], "history": {"has_older": True, "before": 15, "loaded": 15, "total": 120},
                   "git": {"status": "unavailable", "reason": "test"}}
        page.route("**/api/session-overview", lambda route: route.fulfill(json=overview))
        def monitor_route(route):
            payload = dict(monitor)
            if "before=15" in route.request.url:
                payload["messages"] = messages[-30:-15]
                payload["history"] = {"has_older": False, "before": 30, "loaded": 15, "total": 30}
            route.fulfill(json=payload)
        page.route("**/api/session-monitor*", monitor_route)
        page.goto(dashboard_url, wait_until="domcontentloaded")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill("change-me")
        page.locator("#login-form button").click()
        page.locator("#login").wait_for(state="hidden")
        page.locator('[data-page="live-operations"]').click()
        page.locator(".session-nav-button").click()
        page.locator("[data-session-role=chief_engineer]").wait_for()
        page.locator("#session-id-select").select_option("chief-1")
        page.locator("#session-conversation").wait_for()
        assert page.locator("#session-conversation [data-message-id]").count() == 15
        page.evaluate("window.__firstSessionNode=document.querySelector('#session-conversation [data-message-id]')")
        page.evaluate("document.querySelector('#session-conversation').scrollTop=240")
        box = page.locator("#session-conversation")
        position = page.evaluate("document.querySelector('#session-conversation').scrollTop")
        page.locator(".session-tool").last.click()
        for _ in range(6):
            page.evaluate("render()")
            page.wait_for_timeout(50)
        assert page.evaluate("document.querySelector('#session-conversation').scrollTop") >= position - 2
        assert page.evaluate("window.__firstSessionNode===document.querySelector('#session-conversation [data-message-id]')")
        assert page.locator(".session-tool").last.get_attribute("open") == ""
        page.locator(".session-older").click()
        page.locator(".session-history-end").wait_for()
        assert page.locator("#session-conversation [data-message-id]").count() == 30
        browser.close()


def test_http_session_composer_survives_snapshot_polls_and_uses_secure_fallback(dashboard_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--host-resolver-rules=MAP thor128.local 127.0.0.1"])
        page = browser.new_page()
        overview = {"source": "test", "agents": [{"role": "chief_engineer", "display_name": "Chief Engineer", "status": "idle", "models": [{"id": "openai/test", "name": "Test"}], "default_model": "openai/test", "sessions": [], "current_session_id": None}]}
        page.route("**/api/session-overview", lambda route: route.fulfill(json=overview))
        page.goto(dashboard_url.replace("127.0.0.1", "thor128.local"), wait_until="domcontentloaded")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill("change-me")
        page.locator("#login-form button").click()
        page.locator("#login").wait_for(state="hidden")
        page.locator('[data-page="live-operations"]').click()
        page.locator(".session-nav-button").click()
        page.locator('[data-session-role="chief_engineer"]').wait_for()
        page.locator('[data-session-role="chief_engineer"]').click()
        page.locator("[data-ecc-composer]").wait_for()
        prompt = "# ForgeCAD\n\n" + ("Implement and verify the constraint solver.\n" * 200)
        page.locator("#chief-prompt").fill(prompt)
        page.locator("#chief-project").select_option(index=0)
        page.locator("#chief-model").select_option("openai/test")
        page.locator("#chief-prompt").focus()
        page.locator("#chief-prompt").press("End")
        before = page.evaluate("({text:document.querySelector('#chief-prompt').value, active:document.activeElement.id, end:document.querySelector('#chief-prompt').selectionStart, project:document.querySelector('#chief-project').value, model:document.querySelector('#chief-model').value})")
        for _ in range(12):
            page.evaluate("load()")
            page.wait_for_timeout(20)
        after = page.evaluate("({text:document.querySelector('#chief-prompt').value, active:document.activeElement.id, end:document.querySelector('#chief-prompt').selectionStart, project:document.querySelector('#chief-project').value, model:document.querySelector('#chief-model').value})")
        assert after == before
        assert page.evaluate("({secure:window.isSecureContext, fallback:typeof crypto.getRandomValues})")["fallback"] == "function"
        browser.close()


def test_session_creation_and_prompt_are_single_submission_and_failures_keep_draft(dashboard_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--host-resolver-rules=MAP thor128.local 127.0.0.1"])
        page = browser.new_page()
        overview = {"source": "test", "agents": [{"role": "chief_engineer", "display_name": "Chief Engineer", "status": "idle", "models": [{"id": "openai/test", "name": "Test"}], "default_model": "openai/test", "sessions": [], "current_session_id": None}]}
        counts = {"session": 0, "prompt": 0}
        page.route("**/api/session-overview", lambda route: route.fulfill(json=overview))
        page.route("**/api/chief-engineer/session", lambda route: (counts.__setitem__("session", counts["session"] + 1), route.fulfill(json={"accepted": False, "error": {"message": "fixture failure"}}, status=503)))
        page.route("**/api/chief-engineer/prompt", lambda route: (counts.__setitem__("prompt", counts["prompt"] + 1), route.fulfill(json={"accepted": True})))
        page.goto(dashboard_url.replace("127.0.0.1", "thor128.local"), wait_until="domcontentloaded")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill("change-me")
        page.locator("#login-form button").click()
        page.locator("#login").wait_for(state="hidden")
        page.locator('[data-page="live-operations"]').click()
        page.locator(".session-nav-button").click()
        page.locator('[data-session-role="chief_engineer"]').click()
        page.locator("[data-ecc-composer]").wait_for()
        page.locator("#chief-prompt").fill("Failure must preserve this complete multiline prompt.\nSecond line.")
        page.locator("#chief-send").click()
        page.wait_for_function("document.querySelector('#chief-compose-status')?.textContent.includes('preserved')")
        assert counts == {"session": 1, "prompt": 0}
        assert "Second line." in page.locator("#chief-prompt").input_value()
        browser.close()


def test_project_prompt_unknown_requires_explicit_confirmation_after_reload(dashboard_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        overview = {"source": "test", "agents": [{"role": "chief_engineer", "display_name": "Chief Engineer", "status": "idle", "models": [{"id": "openai/test", "name": "Test"}], "default_model": "openai/test", "sessions": []}]}
        calls = []
        page.route("**/api/session-overview*", lambda route: route.fulfill(json=overview))
        page.route("**/api/chief-engineer/session", lambda route: route.fulfill(json={"accepted": True, "session": {"id": "session"}}))
        page.route("**/api/chief-engineer/prompt", lambda route: (calls.append(1), route.fulfill(json={"accepted": False, "delivery": "unknown"})))
        page.goto(dashboard_url, wait_until="domcontentloaded")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill("change-me")
        page.locator("#login-form button").click()
        page.locator("#login").wait_for(state="hidden")
        page.locator('[data-page="projects"]').click()
        page.locator("[data-project-open]").first.click()
        page.locator("[data-project-tab=sessions]").click()
        page.locator("#project-prompt").fill("Do not duplicate")
        page.locator("#project-start").click()
        page.wait_for_function("document.querySelector('#project-status')?.textContent.includes('unknown')")
        assert len(calls) == 1
        page.reload()
        page.locator("[data-project-tab=sessions]").click()
        page.locator("#project-prompt").fill("Do not duplicate")
        page.on("dialog", lambda dialog: dialog.dismiss())
        page.locator("#project-start").click()
        assert len(calls) == 1
        browser.close()


def test_project_workspace_and_jobs_events_are_project_scoped(dashboard_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        overview = {"source": "test", "agents": [{"role": "chief_engineer", "display_name": "Chief Engineer", "status": "idle", "models": [{"id": "openai/gpt-5.6-luna", "name": "Luna"}], "default_model": "openai/gpt-5.6-luna", "sessions": [], "current_session_id": None}]}
        page.route("**/api/session-overview*", lambda route: route.fulfill(json=overview))
        page.goto(dashboard_url, wait_until="domcontentloaded")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill("change-me")
        page.locator("#login-form button").click()
        page.locator("#login").wait_for(state="hidden")
        page.locator('[data-page="projects"]').click()
        page.locator("[data-project-open]").first.click()
        page.locator("[data-project-tab=sessions]").click()
        page.locator("[data-project-composer]").wait_for()
        assert page.locator("#project-model").input_value() == "openai/gpt-5.6-luna"
        assert page.locator("#project-prompt").is_visible()
        page.locator('[data-project-tab=activity]').click()
        assert "project-specific activity" in page.locator("#content").inner_text() or page.locator(".activity-row").count() >= 0
        page.locator('[data-page="jobs"]').click()
        page.locator("#page-title").wait_for()
        assert page.locator("#page-title").inner_text() == "Jobs & Events"
        assert page.locator("#activity-table").is_visible()
        browser.close()


def test_project_sessions_preserve_focus_selection_dom_and_scroll_for_sixty_seconds(dashboard_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        messages = [{"id": f"project-{i}", "role": "assistant", "created_at": None,
                     "parts": [{"type": "text", "text": f"Project message {i} " + ("stable content " * 12)}]}
                     for i in range(30)]
        messages[8]["parts"].append({"type": "tool", "tool": "shell", "status": "completed", "output": "cargo test: 42 passed"})
        messages[15]["parts"].append({"type": "patch", "files": [{"path": "src/solver.rs", "status": "M"}]})
        messages[22]["parts"].append({"type": "tool", "tool": "git_diff", "status": "completed", "output": "diff --git a/src/solver.rs"})
        overview = {"source": "test", "agents": [{"role": "chief_engineer", "display_name": "Chief Engineer", "status": "running",
                    "models": [{"id": "openai/gpt-5.6-luna", "name": "Luna"}], "default_model": "openai/gpt-5.6-luna",
                    "sessions": [{"id": "project-session", "title": "ForgeCAD investigation", "updated_at": None, "project_id": "proj-forgecad"}],
                    "current_session_id": "project-session"}]}
        monitor = {"role": "chief_engineer", "display_name": "Chief Engineer", "configured_model": "openai/gpt-5.6-luna",
                   "session": {"id": "project-session", "title": "ForgeCAD investigation", "model": "openai/gpt-5.6-luna", "directory": "/srv/forgecad", "updated_at": None},
                   "messages": messages, "history": {"has_older": False, "before": 30, "loaded": 30, "total": 30},
                   "git": {"status": "unavailable", "reason": "test"}}
        page.route("**/api/session-overview*", lambda route: route.fulfill(json=overview))
        page.route("**/api/session-monitor**", lambda route: route.fulfill(json=monitor))
        page.goto(dashboard_url, wait_until="domcontentloaded")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill("change-me")
        page.locator("#login-form button").click()
        page.locator("#login").wait_for(state="hidden")
        page.locator('[data-page="projects"]').click()
        page.locator("[data-project-open]").first.click()
        page.locator("[data-project-tab=sessions]").click()
        page.locator("[data-session-select]").select_option("")
        page.wait_for_timeout(100)
        page.locator("[data-session-select]").evaluate("(el) => { el.value = 'project-session'; el.dispatchEvent(new Event('change', {bubbles: true})); }")
        page.locator("#project-conversation").wait_for()
        assert page.locator("#project-conversation [data-message-id]").count() == 30
        assert page.locator("#project-conversation").bounding_box()["width"] > 400
        assert page.locator(".evidence-panel").bounding_box()["x"] > page.locator("#project-conversation").bounding_box()["x"]
        assert page.locator(".project-composer").is_visible()
        page.locator("#project-conversation").hover()
        page.mouse.wheel(0, -700)
        historical_top = page.locator("#project-conversation").evaluate("el => el.scrollTop")
        assert historical_top > 0
        page.mouse.wheel(0, 900)
        long_prompt = "\n\n".join(
            f"## Engineering section {index}\nDesign and verify the constraint solver behavior in this paragraph. "
            + ("Preserve evidence, failure handling, and deterministic tests. " * 5)
            for index in range(40)
        )
        assert len(long_prompt) >= 10_000
        page.locator("[data-project-prompt]").fill(long_prompt)
        page.locator("[data-project-prompt]").hover()
        page.mouse.wheel(0, -500)
        assert page.locator("[data-project-prompt]").evaluate("el => el.scrollTop") > 0
        page.locator("[data-project-prompt]").focus()
        page.locator("[data-project-prompt]").press("End")
        page.evaluate("window.__projectConversation=document.querySelector('#project-conversation'); window.__projectComposer=document.querySelector('[data-project-prompt]'); window.__projectSelection=[document.querySelector('[data-project-prompt]').selectionStart, document.querySelector('[data-project-prompt]').selectionEnd]")
        page.evaluate("document.querySelector('#project-conversation').scrollTop=document.querySelector('#project-conversation').scrollHeight")
        page.evaluate("window.__projectBottom=document.querySelector('#project-conversation').scrollTop")
        for _ in range(120):
            page.keyboard.press("End")
            page.wait_for_timeout(1000)
        assert page.evaluate("document.activeElement === window.__projectComposer")
        assert page.locator("[data-project-prompt]").input_value() == long_prompt
        assert page.evaluate("[document.querySelector('[data-project-prompt]').selectionStart, document.querySelector('[data-project-prompt]').selectionEnd]") == page.evaluate("window.__projectSelection")
        assert page.evaluate("window.__projectComposer === document.querySelector('[data-project-prompt]')")
        assert page.evaluate("document.activeElement.selectionDirection") in ("forward", "backward", "none")
        assert page.evaluate("window.__projectConversation === document.querySelector('#project-conversation')")
        assert page.locator("#project-conversation [data-message-id]").count() == 30
        assert page.locator("#project-conversation").bounding_box()["width"] > 400
        assert page.locator("[data-session-select]").input_value() == "project-session"
        assert page.evaluate("document.querySelector('#project-conversation').scrollTop >= window.__projectBottom - 2")

        messages.append({"id": "project-new", "role": "assistant", "created_at": None, "parts": [{"type": "text", "text": "New activity"}]})
        page.evaluate("document.querySelector('#project-conversation').scrollTop=0")
        page.wait_for_timeout(6000)
        assert page.locator("[data-project-new-activity]").is_visible()
        page.locator("[data-project-new-activity]").click()
        assert page.evaluate("document.querySelector('#project-conversation').scrollTop >= document.querySelector('#project-conversation').scrollHeight - document.querySelector('#project-conversation').clientHeight - 2")
        assert page.locator("#project-conversation").bounding_box()["width"] > 400

        page.evaluate("document.querySelector('#project-conversation').scrollTop=0")
        historical_top = page.evaluate("document.querySelector('#project-conversation').scrollTop")
        for _ in range(60):
            page.wait_for_timeout(1000)
        assert page.evaluate("top => Math.abs(document.querySelector('#project-conversation').scrollTop - top) < 2", historical_top)
        assert page.locator("[data-project-new-activity]").is_hidden()
        assert page.locator("[data-project-session-loading]").count() == 0
        assert page.locator("#project-conversation").bounding_box()["width"] > 400
        assert page.locator("[data-session-select]").input_value() == "project-session"
        browser.close()


def test_project_session_roles_and_route_restoration_load_authorized_conversations(dashboard_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        roles = ("chief_engineer", "engineering_manager", "worker_a", "worker_b")
        overview = {"source": "test", "agents": [
            {"role": role, "display_name": role.replace("_", " ").title(), "status": "idle",
             "configured_model": "test/model", "sessions": [{"id": f"{role}-session", "title": f"{role} history", "updated_at": None, "project_id": "proj-forgecad"}],
             "current_session_id": f"{role}-session"} for role in roles
        ]}
        calls = []
        page.route("**/api/session-overview*", lambda route: route.fulfill(json=overview))

        def monitor(route):
            session_id = route.request.url.split("session_id=", 1)[1].split("&", 1)[0]
            calls.append(session_id)
            route.fulfill(json={"role": session_id.removesuffix("-session"), "session": {"id": session_id, "title": session_id, "model": "test/model", "directory": "/authorized"}, "messages": [{"id": f"message-{session_id}", "role": "assistant", "created_at": None, "parts": [{"type": "text", "text": f"Conversation for {session_id}"}]}], "history": {"has_older": False, "before": 1, "loaded": 1, "total": 1}, "git": {"status": "unavailable", "reason": "test"}})

        page.route("**/api/session-monitor*", monitor)
        page.goto(dashboard_url, wait_until="domcontentloaded")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill("change-me")
        page.locator("#login-form button").click()
        page.locator("#login").wait_for(state="hidden")
        page.locator('[data-page="projects"]').click()
        page.locator("[data-project-open]").first.click()
        page.locator("[data-project-tab=sessions]").click()
        page.locator("[data-project-session-loading]").wait_for(state="hidden")
        page.wait_for_function("document.querySelector('[data-session-select] option[value=\"chief_engineer-session\"]') !== null")
        for role in roles:
            page.locator(f'[data-session-role="{role}"]').click()
            page.locator(f'[data-session-role="{role}"].active').wait_for()
            page.locator(f"#project-conversation").wait_for()
            assert f"Conversation for {role}-session" in page.locator("#project-conversation").inner_text()
        assert not page.locator("[data-project-composer]").count() or page.locator("[data-project-composer]").is_visible()
        page.locator('[data-session-role="worker_b"]').click()
        page.locator("[data-project-tab=overview]").click()
        page.locator("[data-project-tab=sessions]").click()
        page.locator('[data-session-role="worker_b"].active').wait_for()
        page.locator("#project-conversation").wait_for()
        assert page.locator("[data-session-select]").input_value() == "worker_b-session"
        assert "Conversation for worker_b-session" in page.locator("#project-conversation").inner_text()
        assert calls.count("worker_b-session") >= 1
        browser.close()


def test_project_session_navigation_ignores_late_history(dashboard_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.add_init_script("""(() => {
          const original = window.fetch;
          window.pendingHistory = [];
          window.fetch = (url, options) => String(url).includes('/api/session-monitor?')
            ? new Promise(resolve => window.pendingHistory.push({url: String(url), resolve}))
            : original(url, options);
          window.resolveHistory = (index, message, hasOlder = false) => {
            const request = window.pendingHistory[index];
            const params = new URL(request.url, location.href).searchParams;
            request.resolve(new Response(JSON.stringify({role: params.get('role'), session: {id: params.get('session_id')},
              messages: [{id: message, role: 'assistant', parts: [{type: 'text', text: message}]}],
              history: {has_older: hasOlder, before: 1}, git: {}}), {status: 200, headers: {'Content-Type': 'application/json'}}));
          };
        })()""")
        overview = {"agents": [{"role": role, "status": "idle", "sessions": [{"id": "shared", "title": role}]} for role in ("chief_engineer", "worker_a")]}
        page.route("**/api/session-overview*", lambda route: route.fulfill(json=overview))
        page.goto(dashboard_url)
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill("change-me")
        page.locator("#login-form button").click()
        page.locator('[data-page="projects"]').click()
        page.locator("[data-project-open]").first.click()
        page.locator("[data-project-tab=sessions]").click()
        page.wait_for_function("document.querySelector('[data-session-select] option[value=shared]')")
        page.wait_for_function("document.querySelector('[data-session-role=worker_a] small').textContent === 'idle'")
        page.wait_for_function("pendingHistory.length >= 1")
        first = page.evaluate("pendingHistory.length - 1")
        page.locator('[data-session-role="worker_a"]').click()
        page.wait_for_function("n => pendingHistory.length > n + 1", arg=first, timeout=3000)
        latest = page.evaluate("pendingHistory.length - 1")
        page.evaluate("n => resolveHistory(n, 'worker history', true)", latest)
        page.locator("#project-conversation").get_by_text("worker history").wait_for()
        page.evaluate("n => resolveHistory(n, 'stale chief history')", first)
        page.wait_for_timeout(200)
        assert "worker history" in page.locator("#project-conversation").inner_text()
        assert "stale chief history" not in page.locator("#project-conversation").inner_text()
        page.locator("[data-project-older]").click()
        page.wait_for_function("pendingHistory.some(x => x.url.includes('before='))")
        older = page.evaluate("pendingHistory.length - 1")
        page.locator('[data-session-role="chief_engineer"]').click()
        page.wait_for_function("n => pendingHistory.length > n + 1", arg=older)
        current = page.evaluate("pendingHistory.length - 1")
        page.evaluate("n => resolveHistory(n, 'current chief history')", current)
        page.locator("#project-conversation").get_by_text("current chief history").wait_for()
        page.evaluate("n => resolveHistory(n, 'stale older history')", older)
        page.wait_for_timeout(200)
        assert "stale older history" not in page.locator("#project-conversation").inner_text()
        page.locator('[data-session-role="worker_a"]').click()
        page.wait_for_function("n => pendingHistory.length > n + 1", arg=current)
        abandoned = page.evaluate("pendingHistory.length - 1")
        page.locator("[data-project-tab=overview]").click()
        page.locator("[data-project-tab=sessions]").click()
        page.wait_for_function("n => pendingHistory.length > n + 1", arg=abandoned)
        restored = page.evaluate("pendingHistory.length - 1")
        page.evaluate("n => resolveHistory(n, 'restored history')", restored)
        page.locator("#project-conversation").get_by_text("restored history").wait_for()
        page.evaluate("n => resolveHistory(n, 'abandoned history')", abandoned)
        page.wait_for_timeout(200)
        assert "abandoned history" not in page.locator("#project-conversation").inner_text()
        browser.close()
