"""Exercise the organization mount seam in Chromium without a runtime or model."""

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

STATIC = Path(__file__).resolve().parents[2] / "src/agent_bridge_dashboard/static"


@pytest.fixture
def workspace():
    pages = {}
    requests = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(service_workers="block", viewport={"width": 375, "height": 812})

        def serve(route):
            url = urlsplit(route.request.url)
            if url.path == "/":
                return route.fulfill(content_type="text/html", body='<main class="cc-workspace"><div id="root"></div></main>')
            assert url.path == "/api/organization" and route.request.method == "GET"
            query = parse_qs(url.query)
            key = query["section"][0], query.get("after", [""])[0]
            requests.append(query)
            response = pages.get(key, {"items": [], "next_cursor": None})
            if response is None:
                return route.fulfill(status=503, json={"message": "Fixture unavailable"})
            return route.fulfill(json={"project": {"project_id": "fixture"}, **response})

        page.route("**/*", serve)
        page.goto("http://organization.test/")
        page.add_style_tag(path=STATIC / "app.css")
        page.add_style_tag(path=STATIC / "organization.css")
        page.add_script_tag(path=STATIC / "organization.js")
        page.evaluate("""() => {
            window.mount = (view, agents = [], error = '', observation = {}, milestone) =>
                window.organizationView.mount(document.querySelector('#root'), 'fixture', view,
                    milestone, agents, error, observation);
        }""")
        yield page, pages, requests
        browser.close()


def task(task_id, title, state, **fields):
    return {"task": {"task_id": task_id, "title": title, "state": state, "milestone_id": "m"}, **fields}


@pytest.mark.parametrize("mode", ["new", "existing"])
def test_registration_shows_runtime_readiness(workspace, mode):
    page, _, _ = workspace
    page.route("**/api/session-mutation-token", lambda route: route.fulfill(json={"csrf_token": "fixture"}))
    root = "/approved"
    repository = f"{root}/repository" if mode == "existing" else "/runtime-managed/repository"
    browsed, submitted = [], []

    def browse(route):
        path = parse_qs(urlsplit(route.request.url).query).get("path", [root])[0]
        browsed.append(path)
        route.fulfill(json={"path": path, "entries": [{"name": "repository", "path": repository}] if path == root else []})

    def register(route):
        submitted.append(route.request.post_data_json)
        if mode == "existing" and len(submitted) == 1:
            return route.fulfill(status=409, json={"error": {"message": "Delivery branch has no committed revision"}})
        route.fulfill(json={"accepted": True, "project": {"project_id": "registered", "repo_path": repository, "metadata": {
            "repository_readiness": {"ready": True, "repository": repository, "delivery_branch": "refs/heads/delivery", "revision": "runtime-tip"},
        }}})

    page.route("**/api/registration/browse?*", browse)
    page.route("**/api/projects/register", register)
    page.evaluate("""() => {
        document.querySelector('main').id = 'app';
        document.body.insertAdjacentHTML('beforeend', '<button id="logout" hidden></button>');
        window.load = async () => {};
    }""")
    page.add_script_tag(path=STATIC / "control-center.js")
    page.evaluate("controlCenter.openProjectSetup()")
    dialog = page.get_by_role("dialog", name="Register project")
    dialog.get_by_label("Project name").fill("Example")
    submit = dialog.get_by_role("button", name="Register and provision")
    if mode == "existing":
        dialog.get_by_label("Use an existing Git repository").check()
        expect(dialog.get_by_label("Delivery branch")).to_have_value("delivery")
        dialog.get_by_role("button", name="Browse server directories").click()
        dialog.get_by_role("button", name="repository Directory").click()
        expect(dialog.get_by_text(repository, exact=True)).to_be_visible()
        dialog.get_by_role("button", name="Use this directory").click()
        submit.click()
        expect(dialog.get_by_role("status")).to_have_text("Delivery branch has no committed revision")
        dialog.get_by_label("Delivery branch").fill("releases/trial")
    else:
        expect(dialog.get_by_role("button", name="Browse server directories")).to_be_hidden()
    submit.click()
    expect(dialog.get_by_role("status")).to_contain_text(f"Repository: {repository}")
    expect(dialog.get_by_role("status")).to_contain_text("Revision: runtime-tip")
    expected = {"mode": "hierarchical", "name": "Example", "registration_mode": mode,
                "repo_path": repository if mode == "existing" else "",
                "delivery_branch": "releases/trial" if mode == "existing" else "refs/heads/delivery"}
    assert submitted == ([{**expected, "delivery_branch": "delivery"}, expected] if mode == "existing" else [expected])
    assert browsed == ([root, repository] if mode == "existing" else [])


@pytest.mark.parametrize("view", ["tasks", "overview", "roadmap"])
def test_repository_block_and_confirmed_readiness_recheck(workspace, view):
    page, pages, requests = workspace
    page.route("**/api/session-mutation-token", lambda route: route.fulfill(json={"csrf_token": "fixture"}))
    repo = "/runtime/repo"
    diagnostics = {"repository": repo, "prerequisite": "delivery_branch", "reason": "Ref is missing",
                   "recommendation": "Restore refs/heads/delivery", "observed_at": "2026-12-19T10:00:00Z"}
    milestone = {"milestone_id": "m", "title": "Ship parser", "status": "executing"}
    blocked = {"milestone": milestone, "repository_readiness": {"ready": False, **diagnostics}}
    pages["roadmap", ""] = {"items": [blocked], "active_milestone": blocked}
    pages["tasks", ""] = {"items": [task("t", "Implement parser", "READY", activation=None,
                                           scheduling={"code": "repository_readiness", **diagnostics})]}
    sent = []

    def recheck(route):
        sent.append(route.request.post_data_json)
        assert route.request.headers["x-csrf-token"] == "fixture"
        assert route.request.headers["idempotency-key"]
        pages["roadmap", ""] = {"items": [{"milestone": milestone}], "active_milestone": {"milestone": milestone}}
        pages["tasks", ""] = {"items": [task("t", "Implement parser", "READY")]}
        route.fulfill(json={"ready": True, "repository": repo, "delivery_branch": "refs/heads/delivery",
                            "revision": "tip", "dispatch_requested": True})

    page.route("**/api/organization/readiness", recheck)
    page.evaluate("view => mount(view, [], '', {}, 'm')", view)
    if view == "tasks":
        page.get_by_text("Implement parser", exact=True).click()
        expect(page.get_by_text("Worker not started", exact=True)).to_be_visible()
    expect(page.get_by_text("Restore refs/heads/delivery", exact=False)).to_be_visible()
    page.get_by_role("button", name="Recheck Readiness").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text(repo)
    assert not sent
    prior_reads = len(requests)
    dialog.get_by_role("button", name="Confirm").click()
    expect(page.locator("[data-org-intervention-result]")).to_contain_text("Dispatch requested")
    expect(page.get_by_text("Restore refs/heads/delivery", exact=False)).to_have_count(0)
    assert sent == [{"project_id": "fixture"}]
    assert len(requests) > prior_reads


def test_kanban_counts_and_preserves_open_card_on_paging_and_refresh(workspace):
    page, pages, _ = workspace
    first = task("1", "Implement parser", "RUNNING", responsibility={
        "owner_id": "worker-1", "kind": "work", "state": "acknowledged",
    })
    last = task("2", "Write tests", "AWAITING_INTEGRATION", integrations=[{
        "status": "open", "candidate_commit": "candidate-sha",
    }])
    pages["tasks", ""] = {"items": [first], "next_cursor": "cursor"}
    pages["tasks", "cursor"] = {"items": [last], "next_cursor": None}
    page.evaluate("mount('tasks')")
    expect(page.get_by_text("1 task loaded; more available")).to_be_visible()
    running = page.get_by_role("region", name="In progress", exact=True)
    expect(running).to_contain_text("Live execution is not confirmed")
    summary = running.get_by_text("Implement parser", exact=True)
    summary.click()
    expect(running.get_by_text("Current responsibility", exact=True)).to_be_visible()
    page.get_by_role("button", name="Load more records").click()
    expect(page.get_by_text("2 tasks in scope")).to_be_visible()
    expect(running.get_by_text("Current responsibility", exact=True)).to_be_visible()
    page.get_by_text("Write tests", exact=True).click()
    expect(page.get_by_text("Candidate commit (not confirmed landed)")).to_be_visible()
    assert page.locator("body").evaluate("el => el.scrollWidth") <= 375
    page.set_viewport_size({"width": 1440, "height": 900})
    assert page.locator("body").evaluate("el => el.scrollWidth") <= 1440

    running.locator("summary").focus()
    first["task"]["state"] = "AWAITING_REVIEW"
    page.evaluate("organizationView.refresh(document.querySelector('#root'))")
    review = page.get_by_role("region", name="In review", exact=True)
    expect(review.get_by_text("Current responsibility", exact=True)).to_be_visible()
    expect(review.locator("summary")).to_be_focused()


def test_overview_uses_milestone_counts_and_shows_rejected_receipt_separately(workspace):
    page, pages, requests = workspace
    milestone = {"milestone_id": "m", "title": "Build a parser", "objective": "Parse the fixture", "status": "executing"}
    pages["roadmap", ""] = {
        "items": [{"milestone": milestone}], "next_cursor": None,
        "active_milestone": {"milestone": milestone, "task_counts": {"COMPLETED": 20, "READY": 3}},
    }
    pages["tasks", ""] = {"items": [task("t", "Add validation", "READY")], "next_cursor": "more"}
    pages["responsibilities", ""] = {"items": [{"responsibility": {
        "responsibility_id": "r", "owner_id": "worker-1", "state": "acknowledged", "kind": "work", "task_id": "t",
    }}], "next_cursor": None}
    agents = [{"role": "worker_a", "principal_id": "worker-1", "configured_model": "local-configured"}]
    observation = {"refreshedAt": "2026-12-17T12:02:07Z", "activations": [
        {"activation_id": "rejected", "role": "chief_engineer", "status": "completed", "created_at": "2026-12-17T12:01:00Z",
         "action_receipt": {"action_kind": "start_execution", "status": "rejected", "error": "Revision mismatch", "result": {"detail": "<not-markup>"}}},
        {"activation_id": "in-flight", "role": "worker", "principal_id": "worker-1", "responsibility_id": "r",
         "status": "sending", "created_at": "2026-12-17T11:59:00Z", "sent_at": "2026-12-17T12:00:00Z"},
    ]}
    page.evaluate("([agents, obs]) => mount('overview', agents, '', obs)", [agents, observation])
    expect(page.get_by_text("23 tasks in this milestone", exact=True)).to_be_visible()
    assert any(query["section"] == ["tasks"] and query["milestone_id"] == ["m"] for query in requests)
    worker = page.get_by_role("button", name="Worker A", exact=False)
    expect(worker).to_contain_text("1 acknowledged · 0 assigned · 0 open reviews")
    expect(worker).to_contain_text("Add validation")
    expect(worker).to_contain_text("2m 7s since dispatch at last observation")
    issue = page.locator(".org-issue")
    expect(issue).to_contain_text("Action rejected")
    expect(issue).to_contain_text("Revision mismatch")
    expect(issue).to_contain_text("verify the latest state before retrying")
    issue.get_by_text("Activation diagnostics", exact=True).click()
    expect(issue.get_by_text("<not-markup>", exact=False)).to_be_visible()
    page.evaluate("mount('overview', [], 'offline', {activations: []})")
    expect(page.get_by_text("Execution observation stale", exact=False)).to_be_visible()
    expect(issue.get_by_text("<not-markup>", exact=False)).to_be_visible()
    expect(worker).to_contain_text("2m 7s since dispatch at last observation")

    pages["responsibilities", ""] = None
    page.evaluate("organizationView.refresh(document.querySelector('#root'))")
    expect(worker).to_contain_text("in records shown; totals not confirmed")
    expect(page.get_by_text("23 tasks in this milestone", exact=True)).to_be_visible()

    del pages["roadmap", ""]["active_milestone"]["task_counts"]
    page.evaluate("organizationView.refresh(document.querySelector('#root'))")
    expect(page.get_by_text("1 task loaded; total not confirmed", exact=True)).to_be_visible()
    pages["tasks", ""]["next_cursor"] = None
    page.evaluate("organizationView.refresh(document.querySelector('#root'))")
    expect(page.get_by_text("1 task in this milestone", exact=True)).to_be_visible()


@pytest.mark.parametrize(("state", "title", "blocked"), [
    ("correcting", "Correcting engineering action", False),
    ("successful", "Correction successful", False),
    ("exhausted", "Blocked after correction attempts exhausted", True),
    ("execution_blocked", "Correction model execution did not complete", True),
])
def test_overview_distinguishes_correction_from_execution(workspace, state, title, blocked):
    page, _, _ = workspace
    activation = {"activation_id": "rejected", "role": "chief_engineer", "status": "completed",
        "action_receipt": {"action_kind": "invalid", "status": "rejected", "error": "Missing closing brace"},
        "action_correction": {"state": state, "attempt": 2, "limit": 2}}
    page.evaluate("a => mount('overview', [], '', {activations: [a]})", activation)
    expect(page.get_by_role("button", name="Chief Engineer", exact=False)).to_contain_text(f"{title} (attempt 2 of 2)")
    expect(page.locator(".org-issue")).to_have_count(int(blocked))
    if blocked:
        expect(page.locator(".org-issue")).to_contain_text("Operator action required")


@pytest.mark.parametrize(("option", "status", "button", "operation"), [
    ("supplement", "completed", "Provide supplemental instructions and retry", "retry"),
    ("retry", "failed", "Retry current responsibility", "retry"),
    ("checkpoint", "failed", "Try resuming from checkpoint", "retry"),
    ("reconcile", "ambiguous", "Check and reconcile ambiguous execution", "reconcile"),
])
def test_contextual_intervention_confirms_scope_and_shows_runtime_result(workspace, option, status, button, operation):
    page, pages, requests = workspace
    a = {"activation_id": "act-fixture", "role": "engineering_manager", "responsibility_id": "assignment-r",
         "expected_responsibility_revision": 3, "status": status,
         "recovery": {"actions": [option], "checkpoint": "export_may_be_available" if option == "checkpoint" else "not_observed"}}
    if status == "completed":
        a["action_receipt"] = {"status": "rejected", "error": "Invalid action payload"}
    page.route("**/api/session-mutation-token", lambda route: route.fulfill(json={"csrf_token": "fixture"}))
    sent = []

    def post(route):
        sent.append(route.request.post_data_json)
        assert route.request.headers["x-csrf-token"] == "fixture"
        assert route.request.headers["idempotency-key"]
        route.fulfill(json={"activation": {"activation_id": "runtime-result", "status": "stopped" if option == "reconcile" else "sending"}})

    page.route(f"**/api/organization/{operation}", post)
    page.evaluate("a => mount('overview', [], '', {activations: [a]})", a)
    issue = page.locator(".org-issue")
    issue.get_by_text("Intervene", exact=True).click()
    issue.get_by_role("button", name=button).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("assignment-r r3")
    assert not sent
    if option == "supplement":
        dialog.get_by_role("textbox").fill("Keep the approved scope; fix the action schema.")
        previous = len(requests)
        page.evaluate("organizationView.refresh(document.querySelector('#root'))")
        page.wait_for_timeout(100)
        assert len(requests) > previous
        expect(dialog.get_by_role("textbox")).to_have_value("Keep the approved scope; fix the action schema.")
    dialog.get_by_role("button", name="Confirm").click()
    expect(page.locator("[data-org-intervention-result]")).to_contain_text("runtime-result:")
    assert len(sent) == 1 and sent[0]["project_id"] == "fixture"
    assert sent[0]["activation_id"] == "act-fixture"
    if option == "reconcile":
        assert sent[0]["expected_responsibility_revision"] == 3
    else:
        assert sent[0]["recover_checkpoint"] is (option == "checkpoint")
