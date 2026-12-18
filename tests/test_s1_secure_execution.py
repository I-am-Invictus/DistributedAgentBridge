"""Opt-in thor128 system-manager tests; no production resources or inference."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
import yaml

from agent_bridge import organization as org
from agent_bridge.models import Project
from agent_bridge.runtime.identity import EngineeringPrincipal
from agent_bridge.secure_execution import MAX_PACK, SecureExecution, SecureExecutionConfig, pack
from agent_bridge.integration import IntegrationPrecheckError
from agent_bridge.service import BridgeService
from agent_bridge.verified_git import VerifiedGit

OS = pytest.mark.skipif(os.environ.get("DAB_S1_OS") != "1", reason="requires disposable S1 system broker")


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "authoritative"
    subprocess.run(["git", "init", "-q", "--template=", "-b", "main", str(path)], check=True)
    git(path, "config", "user.name", "S1 Fixture")
    git(path, "config", "user.email", "fixture@example.invalid")
    (path / "source.txt").write_text("base\n")
    git(path, "add", "source.txt")
    git(path, "commit", "-qm", "base")
    git(path, "branch", "delivery")
    return path


def test_recover_worktree_without_mutating_or_submitting(repo, tmp_path, monkeypatch):
    state = tmp_path / "worker"
    subprocess.run(["git", "clone", "-q", str(repo), str(state / "repo")], check=True)
    work = state / "repo"
    (work / "source.txt").write_text("checkpoint\n")
    (work / "scratch.txt").write_text("outside scope\n")
    base = git(repo, "rev-parse", "HEAD")
    secure = SecureExecution(SecureExecutionConfig(tmp_path / "quarantine", ("/usr/bin/false",)))
    authoritative = VerifiedGit(repo, hardened=True)
    binding = {"activation": "act-test", "base": base, "files": ["source.txt", "not-yet-created"],
               "repo": authoritative.identity()}
    identity, journal = secure._journal("worker", binding)
    secure._save(journal, "failure.json", b"{}")

    def invoke(verb, worker, payload, limit):
        assert verb == "export" and worker == identity
        result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / "scripts/s1-exec-runner.py"), verb],
                                env=os.environ | {"STATE_DIRECTORY": str(state)}, input=json.dumps(payload).encode(),
                                capture_output=True, check=True)
        return result.returncode, result.stdout, result.stderr, None

    monkeypatch.setattr(secure, "_invoke", invoke)
    activation = SimpleNamespace(activation_id="act-test", session_id=identity)
    checkpoint = secure.checkpoint(authoritative, activation, binding, lambda: None)
    assert git(repo, "rev-parse", checkpoint + "^") == base
    assert git(repo, "show", checkpoint + ":source.txt") == "checkpoint"
    assert git(repo, "diff", "--name-only", base, checkpoint) == "source.txt"
    assert git(work, "rev-parse", "HEAD") == base
    assert git(work, "diff", "--cached", "--name-only") == ""
    assert git(repo, "for-each-ref", "refs/agent-bridge/candidates") == ""
    assert secure.checkpoint(authoritative, activation, binding, lambda: None) == checkpoint
    with pytest.raises(IntegrationPrecheckError, match="origin does not match"):
        secure.checkpoint(authoritative, activation, binding | {"files": ["scratch.txt"]}, lambda: None)


def denial_script(paths, repo):
    return f'''
import os, socket, subprocess, sys
from pathlib import Path
assert os.getuid() != {os.getuid()}
assert "DAB_S1_SECRET_ENV" not in os.environ
for name in {list(map(str, paths))!r}:
    p = Path(name)
    for op in (p.read_bytes, lambda: p.open("ab").close()):
        try:
            op()
        except OSError:
            pass
        else:
            raise AssertionError("unexpected host access: " + name)
assert subprocess.run(["git", "-C", {str(repo)!r}, "update-ref", "refs/heads/forbidden", "HEAD"],
                      capture_output=True).returncode != 0
try:
    socket.socket(socket.AF_INET, socket.SOCK_STREAM)
except OSError:
    pass
else:
    raise AssertionError("unexpected network socket")
'''


def keys(item, req):
    return dict(request_id=req, responsibility_id=item["responsibility_id"], expected_revision=item["revision"])


@OS
async def test_actual_secure_slice(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("DAB_S1_SECRET_ENV", "test-only")
    canaries = [tmp_path / name for name in ("runtime.credential", "dashboard.credential", "other-role.credential",
                                             "unrelated-host-file", "interactive-session")]
    unrelated = tmp_path / "unrelated-repo"
    subprocess.run(["git", "init", "-q", str(unrelated)], check=True)
    canaries.extend([unrelated / ".git/HEAD", repo / ".git/refs/heads/delivery"])
    for path in canaries[:5]:
        path.write_text("disposable canary\n")
        path.chmod(0o666)
    db = tmp_path / "runtime.db"
    deny = denial_script([*canaries, db], repo)
    worker = deny + '''
import json
instruction = json.load(sys.stdin)
record = instruction["responsibility_record"]
def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()
base = git("rev-parse", "HEAD")
assert base == instruction["base"]
assert git("rev-parse", "--git-common-dir") == ".git"
assert not Path(".git/objects/info/alternates").exists()
assert Path("source.txt").read_text() == "base\\n"
Path("source.txt").write_text("candidate\\n")
subprocess.run([sys.executable, "-c", 'assert open("source.txt").read() == "candidate\\\\n"'], check=True)
git("add", "source.txt")
git("commit", "-qm", "candidate")
print(json.dumps({"version":1, "kind":"submit_deliverable", "payload":{
    "artifact_ref":"git:"+git("rev-parse", "HEAD"), "git_base":base,
    "summary":"isolated worker uid="+str(os.getuid()), "responsibility_id":record["responsibility_id"]}}))
'''
    verify = shlex.join(["/usr/bin/python3", "-I", "-c", deny + '''
assert Path("source.txt").read_text() == "candidate\\n"
Path("/tmp/verification-temp").write_text("allowed")
print("confined verification uid=" + str(os.getuid()))
'''])
    quarantine = tmp_path / "quarantine"
    config = tmp_path / "workers.yaml"
    config.write_text(yaml.safe_dump({"workers": [], "secure_execution": {"backend": "systemd-s1",
        "quarantine_root": str(quarantine), "worker_principals": ["alice"],
        "worker_command": ["/usr/bin/python3", "-I", "-c", worker]}}))
    roles = dict(chief="chief_engineer", manager="engineering_manager", alice="worker", owner="product_owner")
    principals = {name: EngineeringPrincipal(name, role, frozenset({"p"})) for name, role in roles.items()}
    service = BridgeService(str(db), str(config), engineering_principals=tuple(principals.values()))
    save = service.secure_execution._save

    def interrupt_after_import(directory, name, data):
        if name == "validated.json":
            monkeypatch.setattr(service.secure_execution, "_save", save)
            raise InterruptedError("fixture interruption after import, before submission")
        save(directory, name, data)

    monkeypatch.setattr(service.secure_execution, "_save", interrupt_after_import)
    service.task_store.insert_project(Project(project_id="p", name="S1", repo_path=str(repo), metadata={
        "integration_target_branch": "refs/heads/delivery", "verification_command": verify, "activation_enabled": True,
    }))
    base = git(repo, "rev-parse", "delivery")

    def call(actor, op, model, **kwargs):
        return getattr(service.organization, op)(principals[actor], model(project_id="p", **kwargs))

    def ack(actor, item, req):
        return call(actor, "acknowledge_responsibility", org.ResponsibilityMutation, **keys(item, req))

    try:
        milestone = call("chief", "create_milestone", org.CreateMilestone, request_id="create", title="S1",
            objective="Verify secure execution", scope=["source"], required_deliverables=["source"],
            verification_requirements=["sandbox check"])["milestone"]
        mid = milestone["milestone_id"]
        ready = call("chief", "advance_milestone", org.AdvanceMilestone, request_id="ready", milestone_id=mid,
            expected_revision=milestone["revision"], target="ready", reason="fixture")["milestone"]
        plan = call("chief", "advance_milestone", org.AdvanceMilestone, request_id="plan", milestone_id=mid,
            expected_revision=ready["revision"], target="planning", reason="fixture", manager_id="manager")
        planning = ack("manager", plan["planning"], "ack-plan")
        started = call("manager", "start_execution", org.StartExecution, **keys(planning, "start"),
            expected_milestone_revision=plan["milestone"]["revision"], assignments=[dict(worker_id="alice",
            title="source change", spec="update source", acceptance_criteria=["candidate"], authorized_files=["source.txt"])])
        work = ack("alice", started["assignments"][0], "ack-work")
        # All preceding lifecycle operations were synchronous: only the acknowledged revision can launch.
        await service.live.scan_and_dispatch()
        activations = service.live.list(project_id="p")
        assert len(activations) == 1
        activation = activations[0]
        assert activation.status == "completed", activation.outcome
        action = json.loads(activation.outcome)["result"]
        assert not service.store.connection.execute("SELECT 1 FROM deliverable_submissions").fetchone()
        assert len(list(quarantine.glob("transfer-*/candidate.pack"))) == 1
        assert git(repo, "for-each-ref", "refs/agent-bridge/candidates")
        await service.shutdown()
        service = BridgeService(str(db), str(config), engineering_principals=tuple(principals.values()))
        submitted = service.live.actions.apply(activation.activation_id, action)
        assert submitted == service.live.actions.apply(activation.activation_id, action)
        with pytest.raises(ValueError, match="durable isolated Worker outcome"):
            service.live.actions.apply(activation.activation_id, action.replace("isolated", "substituted"))
        sid = submitted["submission"]["submission_id"]
        candidate = submitted["submission"]["artifact_ref"][4:]
        assert submitted["submission"]["git_base"] == base
        transfer, = quarantine.glob("transfer-*/validated.json")
        artifact = json.loads(transfer.read_bytes())
        assert artifact["candidate"] == candidate and artifact["bytes"] > 0
        assert git(repo, "rev-parse", "delivery") == base
        assert git(repo, "show", f"{candidate}:source.txt") == "candidate"
        assert work["responsibility_id"] == activation.responsibility_id
        review = ack("manager", submitted["review"], "ack-review")
        decided = call("manager", "review_deliverable", org.ReviewDeliverable, **keys(review, "review"),
                       submission_id=sid, verdict="accept", feedback="exact artifact")
        consolidation = ack("manager", decided["next_responsibility"], "ack-consolidation")
        package = call("manager", "consolidate_deliverables", org.ConsolidateDeliverables,
            **keys(consolidation, "package"), accepted_submission_ids=[sid], accepted_decision_ids=[sid],
            scope_coverage={"source": [sid]})
        review = ack("chief", package["handoff"], "ack-package")
        p = dict(package_id=package["package"]["package_id"], package_revision=package["package"]["package_revision"])
        approved = call("chief", "review_consolidation", org.ReviewConsolidation, **keys(review, "approve"),
                        **p, verdict="approve", feedback="exact package")
        binding = dict(milestone_id=mid, expected_revision=approved["milestone"]["revision"], **p,
                       package_decision_id=approved["decision"]["decision_id"])
        intent = call("chief", "request_integration", org.RequestIntegration, request_id="intent", **binding,
                      submission_id=sid, target_tip=base, source_base=base)
        result = call("chief", "run_integration", org.RunIntegration,
                      integration_id=intent["integration"]["integration_id"])
        assert result.integration.status == "merged", result.integration.verification
        tip = git(repo, "rev-parse", "delivery")
        assert git(repo, "rev-parse", f"{tip}^2") == candidate
        assert result.integration.verification["merge_commit"] == tip
        ready = call("chief", "verify_milestone", org.VerifyMilestone, request_id="verify", **binding,
                     product_owner_id="owner", checks=[dict(requirement="sandbox check", command=verify,
                     source="runtime", status="passed", revision=tip)])
        assert ready["milestone"]["status"] == "awaiting_operator_acceptance"
        assert ready["evidence"]["submission_ids"] == [sid]
        assert ready["evidence"]["target_tip"] == tip
        evidence = ready["evidence"]["checks"][0]["runtime"]
        assert evidence["executor"] == "systemd-s1" and evidence["exit_code"] == 0
        assert "confined verification uid=" in evidence["stdout"]
        print(json.dumps(dict(base=base, candidate=candidate, transfer=artifact, submission=sid,
            delivery=tip, integration=result.integration.integration_id, verification=evidence,
            worker=submitted["submission"]["summary"], acceptance=ready["milestone"]["status"])))
    finally:
        await service.shutdown()


@OS
def test_actual_verification_failure_and_limits(repo, tmp_path):
    secure = SecureExecution(SecureExecutionConfig(tmp_path / "journal", ("/usr/bin/true",)))
    g = VerifiedGit(repo, executor=secure)
    revision = git(repo, "rev-parse", "HEAD")
    failed = g.verify_revision("/usr/bin/false", revision, binding={"test": "failure"})
    assert failed["status"] == "failed" and failed["exit_code"] == 1
    limited = g.verify_revision(shlex.join(["/usr/bin/python3", "-c",
        "print('x' * 1000000)"]), revision, binding={"test": "output_limit"})
    assert limited["status"] == "failed" and limited["failure"] == "output_limit"
    task_limit = g.verify_revision(shlex.join(["/usr/bin/python3", "-c", '''
import errno, subprocess
children = []
try:
    for _ in range(80):
        children.append(subprocess.Popen(['/usr/bin/sleep', '10']))
except OSError as exc:
    assert exc.errno == errno.EAGAIN
else:
    raise AssertionError('TasksMax not enforced')
finally:
    for child in children:
        child.terminate()
        child.wait()
''']), revision, binding={"test": "tasks_limit"})
    assert task_limit["status"] == "passed", task_limit


@OS
def test_actual_timeout_and_cancellation(repo, tmp_path):
    secure = SecureExecution(SecureExecutionConfig(tmp_path / "journal", ("/usr/bin/true",)))
    g = VerifiedGit(repo, executor=secure)
    revision = git(repo, "rev-parse", "HEAD")
    with ThreadPoolExecutor() as pool:
        timed = pool.submit(g.verify_revision, "/usr/bin/sleep 60", revision, binding={"test": "timeout"})
        cancelled = pool.submit(g.verify_revision, "/usr/bin/sleep 60", revision, binding={"test": "cancel"})
        deadline = time.monotonic() + 8
        stopped = False
        while time.monotonic() < deadline and not stopped:
            for journal in secure.root.glob("verify-*"):
                manifest = json.loads((journal / "binding.json").read_text()) if (journal / "binding.json").exists() else {}
                if manifest.get("test") == "cancel" and (journal / "started").exists():
                    time.sleep(0.4)
                    stopped = secure.cancel("verify", journal.name.removeprefix("verify-"))
            if not stopped:
                time.sleep(0.05)
        assert stopped
        assert cancelled.result(5)["failure"] == "cancelled"
        failed = timed.result(25)
        assert failed["status"] == "failed" and failed["exit_code"] != 0, failed


def test_secure_journal_recovery_and_unavailable(repo, tmp_path, monkeypatch):
    import agent_bridge.secure_execution as module

    monkeypatch.setattr(module, "BROKER", "/nonexistent/dab-s1/broker")
    config = SecureExecutionConfig(tmp_path / "journal", ("/usr/bin/true",))
    secure = SecureExecution(config)
    g = VerifiedGit(repo, executor=secure)
    revision = git(repo, "rev-parse", "HEAD")
    failed = g.verify_revision("/usr/bin/true", revision, binding={"test": "unavailable"})
    assert failed["status"] == "failed" and failed["exit_code"] != 0
    restarted = SecureExecution(config)
    replayed = restarted.verify(g, "/usr/bin/true", revision, {"test": "unavailable"})
    assert replayed == failed
    result, = config.quarantine_root.glob("verify-*/result.json")
    result.unlink()
    assert restarted.verify(g, "/usr/bin/true", revision, {"test": "unavailable"})["failure"] == "unresolved"


@pytest.mark.parametrize("kind", ["scope", "symlink", "base", "merge", "malformed", "oversized", "substitution"])
def test_quarantine_rejects_bad_transfers(repo, tmp_path, kind):
    secure = SecureExecution(SecureExecutionConfig(tmp_path / "journal", ("/usr/bin/true",)))
    g = VerifiedGit(repo, hardened=True)
    base = git(repo, "rev-parse", "HEAD")
    independent = tmp_path / "candidate"
    subprocess.run(["git", "clone", "-q", "--no-local", str(repo), str(independent)], check=True)
    git(independent, "config", "user.name", "Fixture")
    git(independent, "config", "user.email", "fixture@example.invalid")
    if kind == "base":
        git(independent, "commit", "--allow-empty", "-qm", "different parent")
    if kind == "symlink":
        (independent / "source.txt").unlink()
        (independent / "source.txt").symlink_to("/etc/passwd")
    else:
        name = "out-of-scope" if kind == "scope" else "source.txt"
        (independent / name).write_text("change\n")
    git(independent, "add", ".")
    git(independent, "commit", "-qm", "candidate")
    tip = git(independent, "rev-parse", "HEAD")
    if kind == "merge":
        tip = git(independent, "commit-tree", "HEAD^{tree}", "-p", base, "-p", tip, "-m", "merge")
    raw = pack(independent, tip, base)
    asked = "f" * 40 if kind == "substitution" else tip
    binding = {"activation": "test", "base": base, "files": ["source.txt"]}
    identity = "1" * 32
    _, journal = secure._journal("transfer", {**binding, "candidate": asked, "worker": identity})
    candidate = journal / "candidate.pack"
    if kind == "oversized":
        with candidate.open("wb") as stream:
            stream.truncate(MAX_PACK + 1)
    else:
        candidate.write_bytes(b"PACK malformed" if kind == "malformed" else raw)
    with pytest.raises(IntegrationPrecheckError):
        secure.transfer(g, identity, binding, asked, lambda: pytest.fail("invalid artifact reached import"))
    assert not (journal / "validated.json").exists()
    assert git(repo, "rev-parse", "delivery") == base
    assert not git(repo, "for-each-ref", "refs/agent-bridge/candidates")


def test_secure_database_cannot_downgrade(tmp_path):
    config = tmp_path / "workers.yaml"
    config.write_text(yaml.safe_dump({"workers": [], "secure_execution": {"backend": "systemd-s1",
        "quarantine_root": str(tmp_path / "journal"), "worker_principals": ["alice"],
        "worker_command": ["/usr/bin/true"]}}))
    db = str(tmp_path / "runtime.db")
    service = BridgeService(db, str(config))
    service.store.close()
    config.write_text("workers: []\n")
    with pytest.raises(ValueError, match="missing or would retarget"):
        BridgeService(db, str(config))
