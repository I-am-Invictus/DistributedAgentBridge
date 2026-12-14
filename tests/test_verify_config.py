"""Tests for scripts/verify_worker_config.py (Phase 3B R2).

Covers the pure registry-vs-server comparison and the HTTP wrapper against
the fake OpenCode server: matching configuration, model mismatch, endpoint
mismatch, unhealthy server, unreachable server, missing URL, auth rejection,
and the no-expectations-declared case.
"""

import importlib.util
from pathlib import Path

import pytest

from agent_bridge.models import WorkerConfig

from fake_opencode import FakeOpenCode

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "verify_worker_config.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("verify_worker_config", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


script = _load_script()


def make_worker(
    worker_id="oc1",
    url="http://127.0.0.1:9",
    model="qwen4-35b-a3b",
    inference_endpoint="http://127.0.0.1:8082/v1",
):
    return WorkerConfig(
        worker_id=worker_id,
        machine="thor128",
        adapter="opencode",
        model=model,
        inference_endpoint=inference_endpoint,
        metadata={"opencode": {"url": url}},
    )


def healthy_health():
    return {"healthy": True, "version": "1.18.27"}


def providers_payload(base_url="http://127.0.0.1:8082/v1", model="qwen4-35b-a3b"):
    return {
        "providers": [
            {
                "id": "thor2",
                "name": "Thor128-2",
                "options": {"baseURL": base_url},
                "models": {
                    model: {
                        "id": model,
                        "providerID": "thor2",
                        "limit": {"context": 262144, "output": 32768},
                    }
                },
            }
        ],
        "default": {},
    }


# ------------------------------------------------------- pure verification


def test_matching_configuration_verifies_ok():
    report = script.verify_worker(
        make_worker(), healthy_health(), providers_payload()
    )
    assert report["verdict"] == "ok"
    assert report["model_found"] is True
    assert report["endpoint_match"] is True
    assert report["provider_id"] == "thor2"
    assert report["base_url"] == "http://127.0.0.1:8082/v1"
    assert report["limits"] == {"context": 262144, "output": 32768}


def test_model_not_offered_is_mismatch():
    report = script.verify_worker(
        make_worker(model="qwen4-35b-a3b"),
        healthy_health(),
        providers_payload(model="some-other-model"),
    )
    assert report["verdict"] == "mismatch"
    assert report["model_found"] is False
    assert any("not offered" in d for d in report["details"])


def test_endpoint_mismatch_is_reported_as_string_comparison():
    report = script.verify_worker(
        make_worker(inference_endpoint="http://elsewhere:1234/v1"),
        healthy_health(),
        providers_payload(base_url="http://127.0.0.1:8082/v1"),
    )
    assert report["verdict"] == "mismatch"
    assert report["model_found"] is True
    assert report["endpoint_match"] is None
    assert any("endpoint mismatch" in d for d in report["details"])


def test_unhealthy_server_is_unhealthy_verdict():
    report = script.verify_worker(
        make_worker(), {"healthy": False, "version": "1.18.27"}, providers_payload()
    )
    assert report["verdict"] == "unhealthy"


def test_nothing_declared_is_ok_with_note():
    worker = make_worker(model=None, inference_endpoint=None)
    report = script.verify_worker(worker, healthy_health(), providers_payload())
    assert report["verdict"] == "ok"
    assert any("nothing to verify" in d for d in report["details"])


def test_model_declared_without_endpoint_still_checks_model():
    worker = make_worker(inference_endpoint=None)
    report = script.verify_worker(worker, healthy_health(), providers_payload())
    assert report["verdict"] == "ok"
    assert report["model_found"] is True
    assert report["endpoint_match"] is None


def test_endpoint_without_model_anchor_matches_any_provider():
    worker = make_worker(model=None, inference_endpoint="http://127.0.0.1:8082/v1")
    report = script.verify_worker(worker, healthy_health(), providers_payload())
    assert report["verdict"] == "ok"
    assert report["endpoint_match"] is True


def test_endpoint_without_model_anchor_absent_is_mismatch():
    worker = make_worker(model=None, inference_endpoint="http://nowhere:1/v1")
    report = script.verify_worker(worker, healthy_health(), providers_payload())
    assert report["verdict"] == "mismatch"


# --------------------------------------------------------- HTTP wrapper


@pytest.fixture()
def fake():
    f = FakeOpenCode()
    f.start()
    yield f
    f.stop()


def test_check_worker_http_ok(fake):
    worker = make_worker(url=fake.url)
    report = script.check_worker(worker, timeout=2.0)
    assert report["verdict"] == "ok"
    assert report["healthy"] is True
    assert report["version"] == "1.18.27-fake"
    assert report["provider_id"] == fake.provider_id


def test_check_worker_http_endpoint_mismatch(fake):
    worker = make_worker(url=fake.url, inference_endpoint="http://wrong:1/v1")
    report = script.check_worker(worker, timeout=2.0)
    assert report["verdict"] == "mismatch"


def test_check_worker_http_model_mismatch(fake):
    worker = make_worker(url=fake.url, model="not-installed-model")
    report = script.check_worker(worker, timeout=2.0)
    assert report["verdict"] == "mismatch"
    assert report["model_found"] is False


def test_check_worker_unreachable(fake):
    fake.stop()  # connection refused on the (now closed) port
    worker = make_worker(url=fake.url)
    report = script.check_worker(worker, timeout=1.0)
    assert report["verdict"] == "unreachable"


def test_check_worker_missing_url():
    worker = make_worker()
    worker.metadata = {}
    report = script.check_worker(worker, timeout=1.0)
    assert report["verdict"] == "error"
    assert any("no metadata.opencode.url" in d for d in report["details"])


def test_check_worker_auth_rejection(fake, monkeypatch):
    fake.require_auth = ("user", "pass")
    monkeypatch.delenv("OPENCODE_SERVER_USERNAME", raising=False)
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    worker = make_worker(url=fake.url)
    report = script.check_worker(worker, timeout=2.0)
    assert report["verdict"] == "error"
    assert any("401" in d for d in report["details"])


def test_check_worker_auth_success(fake, monkeypatch):
    fake.require_auth = ("user", "pass")
    monkeypatch.setenv("OPENCODE_SERVER_USERNAME", "user")
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "pass")
    worker = make_worker(url=fake.url)
    report = script.check_worker(worker, timeout=2.0)
    assert report["verdict"] == "ok"


def test_basic_auth_header_uses_registry_env_names(monkeypatch):
    monkeypatch.setenv("MY_USER", "u1")
    monkeypatch.setenv("MY_PASS", "p1")
    worker = make_worker()
    worker.metadata["opencode"]["username_env"] = "MY_USER"
    worker.metadata["opencode"]["password_env"] = "MY_PASS"
    header = script.basic_auth_header(worker)
    assert header is not None
    import base64

    assert base64.b64decode(header).decode() == "u1:p1"


def test_basic_auth_header_absent_when_no_env(monkeypatch):
    monkeypatch.delenv("OPENCODE_SERVER_USERNAME", raising=False)
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    assert script.basic_auth_header(make_worker()) is None