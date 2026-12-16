"""Hermetic tests for the Phase 4C runtime HTTP transport.

Exercises :class:`RuntimeHttpServer` against a real in-process
:class:`BridgeService` (mock worker adapter) over loopback HTTP: auth,
health/ready, the RPC envelope, the closed error taxonomy end-to-end,
keep-alive, payload limits, and the request timeout.
"""

import asyncio
import json

import httpx2
import pytest
from pydantic import BaseModel

from agent_bridge.runtime.protocol import (
    OperationSpec,
    PROTOCOL_VERSION,
    RUNTIME_NAME,
)
from agent_bridge.runtime.transport import RuntimeHttpServer, is_loopback
from agent_bridge.service import BridgeService, OwnershipLostError

CONFIG = """
mock:
  delay_seconds: 0.05
workers:
  - worker_id: w1
    machine: local
    adapter: mock
    available: true
"""

TOKEN = "test-token-123"


class _Params(BaseModel):
    pass


@pytest.fixture()
async def service(tmp_path):
    config_path = tmp_path / "workers.yaml"
    config_path.write_text(CONFIG)
    svc = BridgeService(str(tmp_path / "jobs.db"), str(config_path))
    yield svc
    await svc.shutdown()


async def make_server(
    service, *, ready=True, token=TOKEN, **kwargs
) -> RuntimeHttpServer:
    server = RuntimeHttpServer(
        service, port=0, token=token, ready_getter=lambda: ready, **kwargs
    )
    await server.start()
    return server


def rpc_body(op, params=None, version=PROTOCOL_VERSION):
    return json.dumps(
        {"protocol_version": version, "op": op, "params": params or {}}
    ).encode()


async def rpc(client, op, params=None, version=PROTOCOL_VERSION):
    response = await client.post(
        "/v1/rpc",
        content=rpc_body(op, params, version),
        headers={"Content-Type": "application/json"},
    )
    return response


@pytest.fixture()
async def client_and_server(service):
    server = await make_server(service)
    base = f"http://127.0.0.1:{server.bound_port}"
    client = httpx2.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {TOKEN}"}
    )
    yield client, server
    await client.aclose()
    await server.stop()


async def test_is_loopback():
    assert is_loopback("127.0.0.1")
    assert is_loopback("localhost")
    assert not is_loopback("0.0.0.0")
    assert not is_loopback("10.0.0.5")


async def test_health_requires_token(client_and_server):
    client, server = client_and_server
    base = f"http://127.0.0.1:{server.bound_port}"
    async with httpx2.AsyncClient(base_url=base) as anon:
        response = await anon.get("/health")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


async def test_health_rejects_wrong_token(service):
    server = await make_server(service)
    base = f"http://127.0.0.1:{server.bound_port}"
    async with httpx2.AsyncClient(
        base_url=base, headers={"Authorization": "Bearer wrong"}
    ) as client:
        response = await client.get("/health")
    assert response.status_code == 401
    await server.stop()


async def test_server_requires_token(service):
    with pytest.raises(ValueError):
        RuntimeHttpServer(service, token="", ready_getter=lambda: True)
    with pytest.raises(ValueError):
        RuntimeHttpServer(service, token="   ", ready_getter=lambda: True)


async def test_principal_bound_project_operation(service):
    from agent_bridge.runtime.identity import EngineeringPrincipal

    project = service.create_project("authorized", "/tmp")
    other = service.create_project("other", "/tmp")
    bindings = {
        "chief-secret": EngineeringPrincipal("chief-1", "chief_engineer", frozenset({project.project_id})),
        "manager-secret": EngineeringPrincipal("manager-1", "engineering_manager", frozenset({project.project_id})),
        "worker-secret": EngineeringPrincipal("worker-1", "worker", frozenset({project.project_id})),
    }
    server = await make_server(service, principal_tokens=bindings)
    base = f"http://127.0.0.1:{server.bound_port}"
    try:
        async with httpx2.AsyncClient(base_url=base) as client:
            async def call(token, op, params):
                return await client.post("/v1/rpc", content=rpc_body(op, params), headers={"Authorization": f"Bearer {token}"} if token else {})

            response = await call("chief-secret", "v2_chief_roadmap", {"project_id": project.project_id})
            assert response.status_code == 200
            assert response.json()["result"]["project"]["project_id"] == project.project_id
            for token in ("manager-secret", "worker-secret", TOKEN, "invalid", ""):
                response = await call(token, "v2_chief_roadmap", {"project_id": project.project_id})
                assert response.status_code in (401, 403)
            assert (await call("chief-secret", "v2_chief_roadmap", {"project_id": other.project_id})).status_code == 403
            assert (await call("manager-secret", "v2_chief_roadmap", {"project_id": project.project_id, "role": "chief_engineer"})).status_code != 200
            assert (await call("manager-secret", "v2_manager_project", {"project_id": project.project_id})).status_code == 200
            assert (await call("worker-secret", "v2_manager_project", {"project_id": project.project_id, "role": "engineering_manager"})).status_code != 200
            assert (await call("worker-secret", "v2_manager_project", {"project_id": project.project_id})).status_code == 403
            assert (await call("worker-secret", "project_list", {})).status_code == 403
            assert (await call(TOKEN, "project_list", {})).status_code == 200
    finally:
        await server.stop()


async def test_principal_credential_cannot_equal_legacy_token(service):
    from agent_bridge.runtime.identity import EngineeringPrincipal

    with pytest.raises(ValueError, match="conflicting"):
        RuntimeHttpServer(service, token=TOKEN, ready_getter=lambda: True,
                          principal_tokens={TOKEN: EngineeringPrincipal("chief", "chief_engineer", frozenset({"p"}))})


async def test_health_reports_identity_and_protocol(client_and_server):
    client, _ = client_and_server
    response = await client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["protocol_version"] == PROTOCOL_VERSION
    assert data["runtime"] == RUNTIME_NAME
    assert data["ready"] is True
    assert data["pid"] > 0


async def test_ready_endpoint(client_and_server):
    client, _ = client_and_server
    response = await client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"ready": True, "protocol_version": PROTOCOL_VERSION}


async def test_ready_endpoint_when_not_ready(service):
    server = await make_server(service, ready=False)
    base = f"http://127.0.0.1:{server.bound_port}"
    async with httpx2.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {TOKEN}"}
    ) as client:
        response = await client.get("/ready")
    assert response.status_code == 503
    assert response.json()["ready"] is False
    await server.stop()


async def test_rpc_operations_refused_until_ready(service):
    server = await make_server(service, ready=False)
    base = f"http://127.0.0.1:{server.bound_port}"
    async with httpx2.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {TOKEN}"}
    ) as client:
        response = await rpc(client, "worker_list")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "runtime_not_ready"
    await server.stop()


async def test_rpc_worker_list(client_and_server):
    client, _ = client_and_server
    response = await rpc(client, "worker_list")
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["protocol_version"] == PROTOCOL_VERSION
    workers = data["result"]["workers"]
    assert any(w["worker_id"] == "w1" for w in workers)


async def test_rpc_full_job_lifecycle(client_and_server):
    client, _ = client_and_server
    started = (await rpc(client, "worker_start", {"task": "t", "repo_path": "/r"})).json()
    assert started["ok"] is True
    job_id = started["result"]["job_id"]
    status = (await rpc(client, "worker_status", {"job_id": job_id})).json()
    assert status["result"]["job_id"] == job_id
    # Wait for the mock worker to finish.
    for _ in range(100):
        status = (await rpc(client, "worker_status", {"job_id": job_id})).json()
        if status["result"]["is_terminal"]:
            break
        await asyncio.sleep(0.05)
    assert status["result"]["is_terminal"]
    result = (await rpc(client, "worker_result", {"job_id": job_id})).json()
    assert result["ok"] is True
    assert result["result"]["state"] == "COMPLETED"


async def test_rpc_unknown_operation(client_and_server):
    client, _ = client_and_server
    response = await rpc(client, "shell_exec", {"cmd": "ls"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_operation"


async def test_rpc_protocol_version_mismatch(client_and_server):
    client, _ = client_and_server
    response = await rpc(client, "worker_list", version=99)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "protocol_version_mismatch"


async def test_rpc_invalid_params(client_and_server):
    client, _ = client_and_server
    response = await rpc(client, "worker_start", {"task": ""})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert "task" in error["message"]


async def test_rpc_unknown_job_is_404(client_and_server):
    client, _ = client_and_server
    response = await rpc(client, "worker_status", {"job_id": "nope"})
    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert "nope" in error["message"]


async def test_rpc_malformed_json(client_and_server):
    client, _ = client_and_server
    response = await client.post(
        "/v1/rpc", content=b"not json", headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "malformed_request"


async def test_rpc_empty_body(client_and_server):
    client, _ = client_and_server
    response = await client.post(
        "/v1/rpc", content=b"", headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "malformed_request"


async def test_rpc_envelope_rejects_extra_fields(client_and_server):
    client, _ = client_and_server
    body = json.dumps(
        {
            "protocol_version": PROTOCOL_VERSION,
            "op": "worker_list",
            "params": {},
            "sneaky": True,
        }
    ).encode()
    response = await client.post("/v1/rpc", content=body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "malformed_request"


async def test_method_not_allowed(client_and_server):
    client, _ = client_and_server
    response = await client.get("/v1/rpc")
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "method_not_allowed"


async def test_unknown_endpoint(client_and_server):
    client, _ = client_and_server
    response = await client.get("/admin")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_operation"


async def test_payload_too_large(service):
    server = await make_server(service, max_body_bytes=64)
    base = f"http://127.0.0.1:{server.bound_port}"
    async with httpx2.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {TOKEN}"}
    ) as client:
        response = await rpc(client, "worker_list", {"padding": "x" * 200})
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"
    await server.stop()


async def test_chunked_encoding_rejected(client_and_server):
    client, server = client_and_server
    reader, writer = await asyncio.open_connection("127.0.0.1", server.bound_port)
    writer.write(
        b"POST /v1/rpc HTTP/1.1\r\n"
        b"Host: 127.0.0.1\r\n"
        b"Authorization: Bearer " + TOKEN.encode() + b"\r\n"
        b"Transfer-Encoding: chunked\r\n"
        b"\r\n"
    )
    await writer.drain()
    response = await asyncio.wait_for(reader.read(4096), timeout=5)
    writer.close()
    assert b"400" in response
    assert b"chunked" in response


async def test_keep_alive_reuses_connection(client_and_server):
    client, server = client_and_server
    first = await rpc(client, "worker_list")
    second = await rpc(client, "worker_list")
    assert first.status_code == 200 and second.status_code == 200
    # Both requests were served on a single persistent connection.
    assert len(server._connections) == 1


async def test_request_timeout_returns_504(service):
    async def slow_handler(svc, params):
        await asyncio.sleep(30)
        return {}

    spec = OperationSpec("slow_op", _Params(), BaseModel, slow_handler)
    server = RuntimeHttpServer(
        service,
        port=0,
        token=TOKEN,
        ready_getter=lambda: True,
        request_timeout=0.3,
        operations={"slow_op": spec},
    )
    await server.start()
    base = f"http://127.0.0.1:{server.bound_port}"
    async with httpx2.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {TOKEN}"}
    ) as client:
        response = await rpc(client, "slow_op")
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "request_timeout"
    await server.stop()


async def test_ownership_lost_maps_to_503(service):
    async def fenced_handler(svc, params):
        raise OwnershipLostError("fenced by live peer")

    spec = OperationSpec("fenced", _Params(), BaseModel, fenced_handler)
    server = RuntimeHttpServer(
        service, port=0, token=TOKEN, ready_getter=lambda: True, operations={"fenced": spec}
    )
    await server.start()
    base = f"http://127.0.0.1:{server.bound_port}"
    async with httpx2.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {TOKEN}"}
    ) as client:
        response = await rpc(client, "fenced")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "ownership_lost"
    await server.stop()


async def test_internal_error_does_not_leak_details(service):
    async def broken_handler(svc, params):
        raise RuntimeError("secret database path /home/user/db")

    spec = OperationSpec("broken", _Params(), BaseModel, broken_handler)
    server = RuntimeHttpServer(
        service, port=0, token=TOKEN, ready_getter=lambda: True, operations={"broken": spec}
    )
    await server.start()
    base = f"http://127.0.0.1:{server.bound_port}"
    async with httpx2.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {TOKEN}"}
    ) as client:
        response = await rpc(client, "broken")
    assert response.status_code == 500
    body = response.json()
    assert body["error"]["code"] == "internal_error"
    assert body["error"]["message"] == "internal runtime error"
    assert "secret" not in response.text
    await server.stop()
