"""Opt-in Chromium acceptance against a disposable S1 runtime on the live test host."""

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from time import monotonic
from uuid import uuid4

import pytest
import yaml
from playwright.sync_api import sync_playwright


PROJECT = "live-trial"
ROOT = Path("/tmp/opencode")
RUNTIME = Path(os.environ.get("DAB_REAL_BROWSER_RUNTIME", ROOT / "dab-real-trial"))
DASHBOARD = Path(__file__).resolve().parents[2]


def browser_run(url, password, instruction, screenshots, db, repo):
    def shot(name):
        page.screenshot(path=screenshots / f"{name}.png", full_page=True, timeout=5000)

    def tab(name, heading):
        page.locator(f'[data-project-tab="{name}"]').click()
        page.get_by_role("heading", name=heading, exact=True).wait_for(timeout=10000)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000}, service_workers="block")
        page.on("pageerror", lambda error: print(f"Browser error: {error}", flush=True))
        page.goto(url + "/#projects", wait_until="domcontentloaded")
        page.locator("input[name=username]").fill("operator")
        page.locator("input[name=password]").fill(password)
        page.locator("#login-form button").click()
        page.locator("#login").wait_for(state="hidden", timeout=10000)
        page.locator(f'[data-project-open="{PROJECT}"]').click()
        page.get_by_role("heading", name="Current engineering objective", exact=True).wait_for(timeout=10000)
        shot("01-overview")
        page.locator('[data-project-tab="sessions"]').click()
        page.locator("[data-project-prompt]").fill(instruction, timeout=10000)
        with page.expect_response(lambda response: response.url.endswith("/api/v2/chief-turn"), timeout=15000) as sent:
            page.get_by_role("button", name="Start Chief turn", exact=True).click(timeout=10000)
        response = sent.value
        payload = response.json()
        print(f"Browser objective HTTP {response.status}: {payload}", flush=True)
        shot("02-chief-submitted")
        assert response.ok and payload["accepted"]
        page.get_by_text("Instruction delivered.", exact=False).wait_for(timeout=5000)
        assert page.locator("[data-project-prompt]").input_value() == ""
        tab("overview", "Current engineering objective")

        def rows(query):
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as connection:
                return connection.execute(query).fetchall()

        deadline = monotonic() + float(os.getenv("DAB_REAL_BROWSER_WAIT_SECONDS", "325"))
        wait_started = datetime.now(timezone.utc)
        previous = None
        captured_tasks = False
        while monotonic() < deadline:
            state = [rows(query) for query in (
                "select status from milestones",
                "select principal_id, endpoint_key, status from v2_activations order by created_at",
                "select principal_id, action_kind, status, error from v2_action_receipts",
                "select status, failure_class from integrations",
                "select a.origin_revision from v2_activations a join v2_action_receipts r "
                "on r.activation_id=a.activation_id where a.origin_id like 'correction:act-%' "
                "and a.origin_revision=2 and r.status='rejected'",
            )]
            if state != previous:
                print(f"Lifecycle: {json.dumps(state)}", flush=True)
                previous = state
            if not captured_tasks and rows("SELECT state FROM tasks WHERE state = 'RUNNING'"):
                tab("organization", "Engineering team")
                shot("03-active-roles")
                tab("tasks", "Tasks & deliverables")
                page.locator(".org-task").first.wait_for(timeout=10000)
                shot("04-board-in-progress")
                tab("overview", "Current engineering objective")
                shot("05-populated-overview")
                captured_tasks = True
            if state[0] == [("awaiting_operator_acceptance",)]:
                break
            if (any(row[2] in ("failed", "ambiguous", "stopped") for row in state[1])
                    or state[4]
                    or any(row[0] not in ("v2_requested", "v2_landing", "merged") for row in state[3])):
                break
            page.wait_for_timeout(750)
        observed = datetime.now(timezone.utc)
        last = rows("SELECT activation_id, principal_id, status, sent_at, completed_at FROM v2_activations "
                    "ORDER BY created_at DESC, activation_id DESC LIMIT 1")
        if last:
            activation_id, principal, status, sent_at, completed_at = last[0]
            elapsed = ((datetime.fromisoformat(completed_at) if completed_at else observed)
                       - datetime.fromisoformat(sent_at)).total_seconds() if sent_at else None
            print(f"Gate observation: {(observed - wait_started).total_seconds():.2f}s; "
                  f"last activation {activation_id} ({principal}, {status}), elapsed={elapsed}s", flush=True)

        for name, heading in (("overview", "Current engineering objective"), ("organization", "Engineering team"),
                              ("tasks", "Tasks & deliverables"), ("activity", "Engineering activity")):
            tab(name, heading)
            page.locator("details.cc-row").evaluate_all("rows => rows.forEach(row => row.open = true)")
            shot(name)
        page.locator('[data-project-tab="sessions"]').click()
        for role in ("chief_engineer", "engineering_manager", "worker_a", "worker_b"):
            page.locator(f'[data-session-role="{role}"]').click(timeout=10000)
            shot(role)

        tab("acceptance", "Product Owner acceptance")
        if state[0] != [("awaiting_operator_acceptance",)]:
            shot("acceptance-blocked")
            pytest.fail(f"Live runtime did not reach Product Owner acceptance: {state}")
        form = page.locator("form[data-org-accept]").first
        form.wait_for(timeout=15000)
        assert len(state[3]) == 2 and all(row[0] == "merged" for row in state[3])
        assert {row[0] for row in state[1]} == {"chief", "manager", "worker-a", "worker-b"}
        assert not rows("select 1 from milestone_acceptance_decisions")
        evidence_key = form.locator("xpath=ancestor::details[1]").get_attribute("data-preserve-key")
        evidence = page.locator(f'details[data-preserve-key="{evidence_key}"]')
        [(evidence_id, revision, target_tip, checks)] = rows(
            "SELECT evidence_id, evidence_revision, target_tip, checks FROM milestone_verification_evidence")
        assert evidence_key == f"evidence:{evidence_id}:{revision}"
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "delivery"], timeout=5).decode().strip() == target_tip
        [check] = json.loads(checks)
        assert check["status"] == "passed" and check["runtime"]["executor"] == "systemd-s1"
        assert check["runtime"]["exit_code"] == 0 and "checked: alpha.txt, beta.txt" in check["runtime"]["stdout"]
        shot("awaiting-acceptance")
        assert evidence.is_visible()
        assert not rows("SELECT 1 FROM milestone_acceptance_decisions")
        print(f"Browser confirmed evidence {evidence_id} revision {revision} awaiting acceptance for {target_tip}", flush=True)
        browser.close()


async def serve(probe, work, screenshots):
    from agent_bridge import secure_execution
    from agent_bridge.models import Project
    from agent_bridge.runtime.daemon import RuntimeDaemon
    from agent_bridge.runtime.identity import EngineeringPrincipal
    from agent_bridge_dashboard.app import DashboardServer, DashboardState, RuntimeClient

    fixture = runpy.run_path(str(RUNTIME / "tests/test_real_trial_live.py"))
    git = fixture["git"]
    source = (RUNTIME / "tests/test_real_trial_live.py").read_text()
    [instruction] = re.findall(r'instruction="""(.*?)"""', source, re.S)
    [verify] = re.findall(r"^    verify = (shlex\.join\(.*?\]\))$", source, re.M | re.S)
    # Reuse the fixture's literal argv without importing its service or invoking its test.
    import ast
    import shlex
    verification = shlex.join(ast.literal_eval(ast.parse(verify, mode="eval").body.args[0]))
    secure_execution.BROKER = str(probe.ROOT / "broker")
    repo = work / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "--template=", "--object-format=sha1", "-b", "main")
    (repo / "README.txt").write_bytes(b"Disposable live trial\n")
    git(repo, "add", "README.txt")
    git(repo, "-c", "user.name=Trial", "-c", "user.email=trial@example.invalid", "commit", "-qm", "base")
    git(repo, "branch", "delivery")
    base = git(repo, "rev-parse", "main")
    roles = {"chief": ("chief_engineer", "a"), "manager": ("engineering_manager", "b"),
             "worker-a": ("worker", "a"), "worker-b": ("worker", "b"), "owner": ("product_owner", None)}
    tokens = {name: secrets.token_urlsafe(32) for name in roles}
    config = work / "workers.yaml"
    model = "qwen4-35b-a3b"
    config.write_text(yaml.safe_dump({"workers": [], "secure_execution": {
        "backend": "systemd-s1", "quarantine_root": str(work / "quarantine"),
        "worker_command": ["/usr/bin/false"], "worker_principals": ["worker-a", "worker-b"],
        "opencode_roles": [{"principal_id": name, "route": route, "model": model,
                            "inference_host": "127.0.0.1", **({"worker_slot": route} if role == "worker" else {})}
                           for name, (role, route) in roles.items() if route],
    }}))
    db = work / "runtime.sqlite3"
    dashboard_token = secrets.token_urlsafe(32)
    daemon = RuntimeDaemon(db_path=str(db), config_path=str(config), host="127.0.0.1", port=0,
                           token=dashboard_token, principal_tokens={tokens[name]: EngineeringPrincipal(
                               name, role, frozenset({PROJECT})) for name, (role, _) in roles.items()})
    daemon.service.task_store.insert_project(Project(project_id=PROJECT, name="Disposable V2 live trial",
         repo_path=str(repo), metadata={"activation_enabled": True, "autonomous_integration": True,
             "integration_target_branch": "refs/heads/delivery", "verification_command": verification}))
    faults = os.getenv("DAB_REAL_BROWSER_FAULTS") == "1"
    injected = []
    if faults:
        from dataclasses import replace

        process = daemon.service.live.process_execution_result

        def with_validation_faults(activation_id, observation, *, decision_prompt=None):
            if decision_prompt and observation.result:
                snapshot = json.loads(decision_prompt.split("\nContext (JSON):\n", 1)[1])
                kind = snapshot["action_kind"]
                if kind == "create_milestone" and not injected:
                    injected.append("malformed Chief JSON")
                    observation = replace(observation, result='{"version":1,"kind":"create_milestone","payload":{}')
                elif kind == "consolidate_deliverables" and len(injected) < 3:
                    first = len(injected) == 1
                    injected.append("invalid decision IDs" if first else "invalid verification field")
                    records = snapshot["accepted_deliverables"]
                    payload = {**snapshot["action_bindings"], "scope_coverage": {label: [row["task_id"] for row in records]
                        for label in snapshot["milestone"]["required_deliverables"]}}
                    if first:
                        payload.update(accepted_submission_ids=[row["submission_id"] for row in records],
                            accepted_decision_ids=[row["review_responsibility_id"] for row in records])
                    else:
                        payload["proposed_verification"] = {"steps": ["Check exact output"]}
                    observation = replace(observation, result=json.dumps({"version": 1, "kind": kind, "payload": payload}))
            return process(activation_id, observation, decision_prompt=decision_prompt)

        daemon.service.live.process_execution_result = with_validation_faults
    try:
        await daemon.start()
        runtime_url = f"http://127.0.0.1:{daemon.bound_port}"
        state = DashboardState("live", RuntimeClient(runtime_url, dashboard_token), session_config={
            "_operator_db": str(work / "operator.sqlite3"), "_v2_projects": [PROJECT],
            "_v2_owner_token": tokens["owner"], "_v2_chief_token": tokens["chief"],
            "_chief_projects": [{"project_id": PROJECT, "name": "Disposable V2 live trial", "directory": str(repo)}],
            "_bound_sessions_only": True,
        })
        password = secrets.token_urlsafe(32)
        with DashboardServer(("127.0.0.1", 0), state, {"mode": "live", "auth_disabled": False,
                "username": "operator", "password": password, "secret": secrets.token_urlsafe(32),
                "token": secrets.token_urlsafe(32)}) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{server.server_port}"
            print(f"Dashboard {url}; runtime {runtime_url}; evidence {screenshots}; namespace {probe.NAME}", flush=True)
            try:
                await asyncio.to_thread(browser_run, url, password, instruction, screenshots, db, repo)
                assert git(repo, "rev-parse", "main") == base
                assert git(repo, "diff", "--name-only", "main", "delivery").splitlines() == [b"alpha.txt", b"beta.txt"]
                assert git(repo, "show", "delivery:alpha.txt") == b"alpha\n"
                assert git(repo, "show", "delivery:beta.txt") == b"beta\n"
                with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as connection:
                    for table, count in (("tasks", 2), ("deliverable_submissions", 2), ("consolidated_packages", 1),
                                         ("milestone_verification_evidence", 1), ("milestone_acceptance_decisions", 0)):
                        assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (count,)
                    if faults:
                        assert len(injected) == 3
                        assert connection.execute("SELECT COUNT(*) FROM v2_action_receipts WHERE status='rejected'").fetchone() == (3,)
            finally:
                server.shutdown()
                thread.join()
                state.operator_store.connection.close()
    finally:
        try:
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("BEGIN")
                tables = ("milestones", "v2_activations", "v2_action_receipts", "engineering_responsibilities",
                          "tasks", "deliverable_submissions", "deliverable_decisions", "consolidated_packages",
                          "package_review_decisions", "integrations", "milestone_verification_evidence",
                          "milestone_acceptance_decisions")
                records = {name: [dict(row) for row in connection.execute(f"SELECT * FROM {name}")] for name in tables}
            (screenshots / "runtime-records.json").write_text(json.dumps(records, indent=2), encoding="utf-8")
        finally:
            await daemon.stop()


@pytest.mark.skipif(os.getenv("DAB_REAL_BROWSER") != "1", reason="requires disposable S1 live host")
def test_real_trial_browser(monkeypatch):
    import importlib.util

    monkeypatch.syspath_prepend(str(DASHBOARD / "src"))
    monkeypatch.syspath_prepend(str(RUNTIME / "src"))
    import agent_bridge
    assert Path(agent_bridge.__file__).is_relative_to(RUNTIME), "set PYTHONPATH to the real runtime src"
    for key, value in {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_COUNT": "0"}.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location("disposable_probe", ROOT / "dab-s1-thor128.RuClf6DH/probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    probe.NAME = "dab-s1-live-" + uuid4().hex[:12]
    probe.ROOT = Path("/opt") / probe.NAME
    probe.RUNDIR = Path("/run") / (probe.NAME + "-inference")
    probe.UNIT = probe.NAME + "-inference@"
    probe.SCRIPTS = RUNTIME / "scripts"
    screenshots = Path(tempfile.mkdtemp(prefix="dab-real-browser-", dir=ROOT))
    work = screenshots / "state"
    work.mkdir()
    probe.LOG = work
    paths = [probe.ROOT, probe.RUNDIR, *(probe.SYSTEM / (probe.UNIT + "." + kind) for kind in ("service", "socket")),
             *(Path(parent) / probe.NAME for parent in ("/var/lib/private", "/var/lib"))]
    for path in paths:
        probe.root("test", "!", "-e", path)
        probe.root("test", "!", "-L", path)
    try:
        probe.setup()
        probe.routes((8083, 8082), ("qwen4-35b-a3b",) * 2)
        asyncio.run(serve(probe, work, screenshots))
    finally:
        with (screenshots / "proxy-systemd.log").open("w") as log:
            units = [probe.UNIT + route + "." + kind for route in "ab" for kind in ("service", "socket")]
            for command in (["systemctl", "status", "--no-pager", *units],
                            ["sudo", "-n", "journalctl", "--no-pager", "-o", "short-iso-precise",
                             *(argument for unit in units for argument in ("-u", unit))]):
                try:
                    subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=3, check=False)
                except (OSError, subprocess.TimeoutExpired) as error:
                    print(f"Proxy evidence unavailable: {error}", file=log, flush=True)
        probe.cleanup()
        for path in paths:
            probe.root("test", "!", "-e", path)
            probe.root("test", "!", "-L", path)
        assert not subprocess.check_output(["systemctl", "list-units", "--all", "--plain", "--no-legend",
                                            probe.NAME + "*"], text=True, timeout=5).strip()
        for failure in sorted((work / "quarantine").glob("*/failure.json")):
            print(f"{failure.name}: {failure.read_text()}", flush=True)
        shutil.rmtree(work)
        print(f"Cleanup verified; screenshots: {screenshots}", flush=True)
