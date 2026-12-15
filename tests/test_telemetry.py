from agent_bridge.telemetry import (
    classify_stall,
    collect_worktree,
    parse_opencode_messages,
    parse_prometheus,
)
from agent_bridge.remote_telemetry import collect_remote_host


def test_opencode_parser_correlates_tools_without_exposing_content():
    messages = [{
        "info": {"role": "assistant", "providerID": "local", "modelID": "qwen",
                 "time": {"created": 1000}, "tokens": {"input": 4, "output": 7, "cache": 2}},
        "parts": [{"type": "tool", "tool": "apply_patch", "callID": "c1",
                   "state": {"status": "completed", "time": {"start": 1000, "end": 1250}}}],
    }]
    result = parse_opencode_messages(messages, session_id="s1", job_id="j1", worker_id="w1")
    assert result["correlation"] == "verified"
    assert result["tools"]["successful"] == 1
    assert result["tools"]["last_success"] is not None
    assert result["inference"]["output_tokens"] == 7
    assert "parts" not in result
    assert "input" not in result


def test_opencode_parser_reports_current_and_failed_tool_evidence():
    result = parse_opencode_messages([{
        "info": {"role": "assistant", "time": {"created": 1000}},
        "parts": [{"type": "tool", "tool": "cargo_test", "callID": "c2",
                   "state": {"status": "running", "time": {"start": 1000}}},
                  {"type": "tool", "tool": "read", "callID": "c3",
                   "state": {"status": "error", "time": {"start": 800, "end": 900}}}],
    }], session_id="s2", job_id="j2", worker_id="w2")
    assert result["tools"]["current"] == "cargo_test"
    assert result["tools"]["failed"] == 1
    assert result["tools"]["last_failure"] is not None


def test_prometheus_parser_and_stall_classifier_are_deterministic():
    metrics = parse_prometheus("# HELP x x\nllamacpp:requests_processing 2\nllamacpp:tokens_predicted_total 9\n")
    assert metrics["llamacpp:requests_processing"] == 2
    warning = classify_stall({"state": "RUNNING", "last_activity": "2020-01-01T00:00:00+00:00"}, {"last_activity": "2020-01-01T00:00:00+00:00", "tools": {"consecutive_failures": 3}}, now=1577840000)
    assert warning["kind"] == "potential_tool_loop"


def test_worktree_collector_is_bounded_and_reports_git_state(tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    result = collect_worktree(str(tmp_path))
    assert result["status"] == "ok"
    assert result["branch"]


def test_remote_collector_requires_explicit_authenticated_endpoint():
    assert collect_remote_host("", "")["status"] == "unconfigured"
