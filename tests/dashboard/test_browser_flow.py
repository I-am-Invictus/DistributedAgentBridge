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
            ("jobs", "Jobs"),
            ("infrastructure", "Infrastructure"),
            ("approvals", "Approvals"),
            ("events", "Events"),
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
