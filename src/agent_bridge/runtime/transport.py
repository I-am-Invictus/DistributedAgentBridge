"""Loopback HTTP transport for the persistent runtime daemon (Phase 4C).

A deliberately small HTTP/1.1 server built on :func:`asyncio.start_server`
— no web framework, no new dependencies, no message broker. It serves
exactly three endpoints:

* ``GET /health``  — liveness, protocol version, readiness flag, uptime.
* ``GET /ready``   — 200 once startup recovery completed, 503 before.
* ``POST /v1/rpc`` — the operation registry from :mod:`.protocol`.

Security boundaries (Phase 4C brief §6/§13):

* binds loopback by default (``127.0.0.1``); non-loopback binding is an
  explicit, loudly-warned operator choice;
* every endpoint requires ``Authorization: Bearer <token>`` (constant-time
  compare) — loopback is shared across local users, so the token is the
  trust boundary;
* request bodies are size-capped; chunked encoding is rejected;
* every request handler runs under a bounded timeout;
* error responses use the closed taxonomy — no stack traces, no credentials;
* there is no inference proxying and no shell execution endpoint.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
from http import HTTPStatus
from typing import Any, Callable, Optional

from pydantic import BaseModel, ValidationError

from .. import __version__
from .protocol import (
    ERROR_INTERNAL_ERROR,
    ERROR_INVALID_REQUEST,
    ERROR_MALFORMED_REQUEST,
    ERROR_METHOD_NOT_ALLOWED,
    ERROR_PAYLOAD_TOO_LARGE,
    ERROR_PROTOCOL_VERSION_MISMATCH,
    ERROR_REQUEST_TIMEOUT,
    ERROR_RUNTIME_NOT_READY,
    ERROR_UNAUTHORIZED,
    ERROR_UNKNOWN_OPERATION,
    HTTP_STATUS_BY_ERROR_CODE,
    OPERATIONS,
    PROTOCOL_VERSION,
    RUNTIME_NAME,
    HealthResponse,
    OperationSpec,
    RpcRequest,
    map_operation_exception,
    validation_message,
)

logger = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4310
DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024
DEFAULT_REQUEST_TIMEOUT = 60.0
DEFAULT_MAX_CONCURRENT_REQUESTS = 64

#: Seconds an idle keep-alive connection waits for the next request.
_CONNECTION_IDLE_TIMEOUT = 30.0
#: Safety cap on requests per connection (prevents unbounded connection age).
_MAX_REQUESTS_PER_CONNECTION = 1000
#: Hard cap on a single header line / header block (stream reader limit is
#: 64 KiB by default, which also bounds slowloris-style header floods).
_MAX_HEADER_LINE_BYTES = 16 * 1024

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class _BadHead(Exception):
    """The request line or headers could not be parsed."""


def is_loopback(host: str) -> bool:
    """True for the local-only default binding."""
    return host in _LOOPBACK_HOSTS


class RuntimeHttpServer:
    """Serves the runtime operation surface over loopback HTTP."""

    def __init__(
        self,
        service: Any,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        token: str,
        ready_getter: Callable[[], bool],
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS,
        operations: Optional[dict[str, OperationSpec]] = None,
        protocol_version: int = PROTOCOL_VERSION,
        principal_tokens: Optional[dict[str, Any]] = None,
    ) -> None:
        if not isinstance(token, str) or not token.strip():
            raise ValueError(
                "runtime token is required: the loopback API is shared across "
                "local users and must not be unauthenticated"
            )
        if not isinstance(host, str) or not host.strip():
            raise ValueError("host must be a non-empty string")
        if not isinstance(port, int) or port < 0 or port > 65535:
            raise ValueError("port must be an integer in 0..65535")
        self._service = service
        self._host = host.strip()
        self._port = int(port)
        self._token = token
        from .identity import EngineeringPrincipal
        self._principal_tokens = dict(principal_tokens or {})
        if any(not isinstance(key, str) or not key.isascii() or not key.strip() or key != key.strip()
               or not isinstance(value, EngineeringPrincipal)
               or hmac.compare_digest(key, token)
               for key, value in self._principal_tokens.items()):
            raise ValueError("invalid or conflicting principal credential binding")
        if len({value.principal_id for value in self._principal_tokens.values()}) != len(self._principal_tokens):
            raise ValueError("principal identifiers must be unique")
        self._ready_getter = ready_getter
        self._request_timeout = float(request_timeout)
        self._max_body_bytes = int(max_body_bytes)
        self._max_concurrent_requests = int(max_concurrent_requests)
        self._operations = dict(operations) if operations is not None else dict(OPERATIONS)
        self._protocol_version = int(protocol_version)
        if not is_loopback(self._host):
            logger.warning(
                "runtime transport is binding to non-loopback host %s; the "
                "trust model assumes a local-only deployment — the bearer "
                "token is the only access control",
                self._host,
            )
        self._server: Optional[asyncio.AbstractServer] = None
        self._connections: set[asyncio.Task[None]] = set()
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._started_at: Optional[float] = None
        self._bound_port = self._port

    # ------------------------------------------------------------- lifecycle

    @property
    def host(self) -> str:
        return self._host

    @property
    def bound_port(self) -> int:
        """The actual bound port (differs from the configured one for 0)."""
        return self._bound_port

    async def start(self) -> int:
        self._semaphore = asyncio.Semaphore(self._max_concurrent_requests)
        self._server = await asyncio.start_server(
            self._handle_connection, self._host, self._port
        )
        sockets = self._server.sockets or []
        if sockets:
            self._bound_port = int(sockets[0].getsockname()[1])
        self._started_at = time.monotonic()
        logger.info(
            "runtime transport listening on http://%s:%s (protocol v%d)",
            self._host,
            self._bound_port,
            self._protocol_version,
        )
        return self._bound_port

    async def stop(self, drain_timeout: float = 5.0) -> None:
        """Stop accepting, briefly drain, then close any open connections."""
        if self._server is None:
            return
        self._server.close()
        try:
            await asyncio.wait_for(self._server.wait_closed(), timeout=drain_timeout)
        except (asyncio.TimeoutError, OSError):
            pass
        for task in list(self._connections):
            task.cancel()
        if self._connections:
            await asyncio.gather(*self._connections, return_exceptions=True)
        self._connections.clear()
        self._server = None

    # ----------------------------------------------------------- connections

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._connections.add(task)
        try:
            await self._serve_connection(reader, writer)
        except (ConnectionError, asyncio.CancelledError):
            raise
        except Exception:
            logger.exception("runtime transport connection error")
        finally:
            if task is not None:
                self._connections.discard(task)
            try:
                writer.close()
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def _serve_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        served = 0
        while served < _MAX_REQUESTS_PER_CONNECTION:
            try:
                head = await asyncio.wait_for(
                    reader.readuntil(b"\r\n\r\n"), timeout=_CONNECTION_IDLE_TIMEOUT
                )
            except (
                asyncio.TimeoutError,
                asyncio.IncompleteReadError,
                asyncio.LimitOverrunError,
                ValueError,
            ):
                return
            try:
                method, path, headers, version = _parse_head(head)
            except _BadHead:
                await self._respond(
                    writer,
                    400,
                    self._error_payload(
                        ERROR_MALFORMED_REQUEST, "malformed request line or headers"
                    ),
                    keep_alive=False,
                )
                return

            transfer_encoding = headers.get("transfer-encoding", "").strip().lower()
            if transfer_encoding and transfer_encoding != "identity":
                await self._respond(
                    writer,
                    400,
                    self._error_payload(
                        ERROR_MALFORMED_REQUEST,
                        "chunked transfer encoding is not supported; send "
                        "Content-Length with the full body",
                    ),
                    keep_alive=False,
                )
                return

            body = b""
            length_header = headers.get("content-length")
            if length_header is not None:
                try:
                    content_length = int(length_header)
                except ValueError:
                    await self._respond(
                        writer,
                        400,
                        self._error_payload(
                            ERROR_MALFORMED_REQUEST, "invalid Content-Length header"
                        ),
                        keep_alive=False,
                    )
                    return
                if content_length < 0:
                    await self._respond(
                        writer,
                        400,
                        self._error_payload(
                            ERROR_MALFORMED_REQUEST, "invalid Content-Length header"
                        ),
                        keep_alive=False,
                    )
                    return
                if content_length > self._max_body_bytes:
                    # Body unread: the connection cannot stay consistent.
                    await self._respond(
                        writer,
                        HTTP_STATUS_BY_ERROR_CODE[ERROR_PAYLOAD_TOO_LARGE],
                        self._error_payload(
                            ERROR_PAYLOAD_TOO_LARGE,
                            f"request body exceeds the {self._max_body_bytes} byte limit",
                        ),
                        keep_alive=False,
                    )
                    return
                try:
                    body = await asyncio.wait_for(
                        reader.readexactly(content_length),
                        timeout=self._request_timeout,
                    )
                except (asyncio.TimeoutError, asyncio.IncompleteReadError):
                    return

            status, payload = await self._dispatch(method, path, headers, body)
            # The body is fully consumed by this point (oversized bodies are
            # rejected with a close before dispatch), so keep-alive is safe
            # whenever the protocol permits it.
            keep_alive = _wants_keep_alive(headers, version)
            await self._respond(writer, status, payload, keep_alive=keep_alive)
            served += 1
            if not keep_alive:
                return

    # -------------------------------------------------------------- dispatch

    async def _dispatch(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, Any]]:
        authenticated = self._authenticate(headers)
        if authenticated is None:
            return (
                HTTP_STATUS_BY_ERROR_CODE[ERROR_UNAUTHORIZED],
                self._error_payload(
                    ERROR_UNAUTHORIZED, "missing or invalid bearer token"
                ),
            )
        if method == "GET" and path == "/health":
            return 200, self._health_payload().model_dump(mode="json")
        if method == "GET" and path == "/ready":
            ready = bool(self._ready_getter())
            return (
                200 if ready else 503,
                {"ready": ready, "protocol_version": self._protocol_version},
            )
        if method == "POST" and path == "/v1/rpc":
            return await self._handle_rpc(body, authenticated)
        if path in ("/health", "/ready", "/v1/rpc"):
            return (
                HTTP_STATUS_BY_ERROR_CODE[ERROR_METHOD_NOT_ALLOWED],
                self._error_payload(
                    ERROR_METHOD_NOT_ALLOWED,
                    f"{method} is not allowed on {path}",
                ),
            )
        return (
            HTTP_STATUS_BY_ERROR_CODE[ERROR_UNKNOWN_OPERATION],
            self._error_payload(ERROR_UNKNOWN_OPERATION, f"unknown endpoint: {path}"),
        )

    async def _handle_rpc(self, body: bytes, authenticated: Any) -> tuple[int, dict[str, Any]]:
        if not body:
            return (
                HTTP_STATUS_BY_ERROR_CODE[ERROR_MALFORMED_REQUEST],
                self._error_payload(ERROR_MALFORMED_REQUEST, "empty request body"),
            )
        try:
            raw = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return (
                HTTP_STATUS_BY_ERROR_CODE[ERROR_MALFORMED_REQUEST],
                self._error_payload(ERROR_MALFORMED_REQUEST, "body is not valid JSON"),
            )
        if not isinstance(raw, dict):
            return (
                HTTP_STATUS_BY_ERROR_CODE[ERROR_MALFORMED_REQUEST],
                self._error_payload(
                    ERROR_MALFORMED_REQUEST, "request body must be a JSON object"
                ),
            )
        try:
            request = RpcRequest.model_validate(raw)
        except ValidationError as exc:
            return (
                HTTP_STATUS_BY_ERROR_CODE[ERROR_MALFORMED_REQUEST],
                self._error_payload(
                    ERROR_MALFORMED_REQUEST,
                    f"invalid request envelope: {validation_message(exc)}",
                ),
            )
        if request.protocol_version != self._protocol_version:
            return (
                HTTP_STATUS_BY_ERROR_CODE[ERROR_PROTOCOL_VERSION_MISMATCH],
                self._error_payload(
                    ERROR_PROTOCOL_VERSION_MISMATCH,
                    f"client speaks protocol v{request.protocol_version}; "
                    f"runtime serves v{self._protocol_version}",
                ),
            )
        if not self._ready_getter():
            return (
                HTTP_STATUS_BY_ERROR_CODE[ERROR_RUNTIME_NOT_READY],
                self._error_payload(
                    ERROR_RUNTIME_NOT_READY,
                    "runtime is starting up; startup recovery in progress",
                ),
            )
        spec = self._operations.get(request.op)
        if spec is None:
            return (
                HTTP_STATUS_BY_ERROR_CODE[ERROR_UNKNOWN_OPERATION],
                self._error_payload(
                    ERROR_UNKNOWN_OPERATION, f"unknown operation: {request.op}"
                ),
            )
        if spec.principal_bound == (authenticated == "legacy"):
            return 403, self._error_payload(ERROR_UNAUTHORIZED, "credential not authorized for this operation")
        try:
            params = spec.params_model.model_validate(
                request.params if isinstance(request.params, dict) else {}
            )
        except ValidationError as exc:
            return (
                HTTP_STATUS_BY_ERROR_CODE[ERROR_INVALID_REQUEST],
                self._error_payload(
                    ERROR_INVALID_REQUEST, validation_message(exc)
                ),
            )
        assert self._semaphore is not None
        async with self._semaphore:
            try:
                result = await asyncio.wait_for(
                    (spec.handler(self._service, params, authenticated) if spec.principal_bound
                     else spec.handler(self._service, params)),
                    timeout=self._request_timeout,
                )
            except asyncio.TimeoutError:
                logger.error(
                    "operation %s exceeded the %.1fs runtime request timeout",
                    request.op,
                    self._request_timeout,
                )
                return (
                    HTTP_STATUS_BY_ERROR_CODE[ERROR_REQUEST_TIMEOUT],
                    self._error_payload(
                        ERROR_REQUEST_TIMEOUT,
                        f"operation {request.op} exceeded the runtime request timeout",
                    ),
                )
            except PermissionError:
                return 403, self._error_payload(ERROR_UNAUTHORIZED, "principal not authorized for this operation")
            except Exception as exc:
                code, message = map_operation_exception(exc)
                if code == ERROR_INTERNAL_ERROR:
                    # Log the full traceback server-side; the client only ever
                    # sees the safe generic message (never stack traces).
                    logger.exception("operation %s failed", request.op)
                else:
                    logger.info(
                        "operation %s refused: [%s] %s", request.op, code, message
                    )
                return (
                    HTTP_STATUS_BY_ERROR_CODE.get(code, 500),
                    self._error_payload(code, message),
                )
        if isinstance(result, BaseModel):
            result = result.model_dump(mode="json")
        return (
            200,
            {
                "ok": True,
                "protocol_version": self._protocol_version,
                "result": result,
            },
        )

    # --------------------------------------------------------------- helpers

    def _authenticate(self, headers: dict[str, str]) -> Any:
        auth = headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return None
        presented = auth[7:].strip()
        if not presented.isascii():
            return None
        if hmac.compare_digest(presented, self._token):
            return "legacy"
        for credential, principal in self._principal_tokens.items():
            if hmac.compare_digest(presented, credential):
                return principal
        return None

    def _health_payload(self) -> HealthResponse:
        now = time.monotonic()
        uptime = round(now - (self._started_at if self._started_at is not None else now), 3)
        return HealthResponse(
            protocol_version=self._protocol_version,
            runtime=RUNTIME_NAME,
            version=__version__,
            pid=os.getpid(),
            ready=bool(self._ready_getter()),
            uptime_seconds=uptime,
        )

    @staticmethod
    def _error_payload(code: str, message: str) -> dict[str, Any]:
        return {
            "ok": False,
            "protocol_version": PROTOCOL_VERSION,
            "error": {"code": code, "message": message},
        }

    @staticmethod
    async def _respond(
        writer: asyncio.StreamWriter,
        status: int,
        payload: dict[str, Any],
        *,
        keep_alive: bool,
    ) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        try:
            reason = HTTPStatus(status).phrase
        except ValueError:
            reason = "Error"
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: {'keep-alive' if keep_alive else 'close'}\r\n"
            f"\r\n"
        ).encode("ascii")
        writer.write(head + body)
        await writer.drain()


def _wants_keep_alive(headers: dict[str, str], version: str) -> bool:
    connection = headers.get("connection", "").lower()
    if version == "HTTP/1.0":
        return "keep-alive" in connection
    return "close" not in connection


def _parse_head(head: bytes) -> tuple[str, str, dict[str, str], str]:
    """Parse the request line + header block into ``(method, path, headers,
    version)``. Raises :class:`_BadHead` on anything malformed."""
    try:
        text = head.decode("latin-1")
    except UnicodeDecodeError:
        raise _BadHead from None
    lines = text.split("\r\n")
    if not lines or not lines[0].strip():
        raise _BadHead
    parts = lines[0].split(" ")
    if len(parts) != 3:
        raise _BadHead
    method, target, version = parts
    if not version.upper().startswith("HTTP/"):
        raise _BadHead
    if len(lines[0].encode("latin-1")) > _MAX_HEADER_LINE_BYTES:
        raise _BadHead
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        if ":" not in line:
            raise _BadHead
        name, _, value = line.partition(":")
        name = name.strip().lower()
        if not name:
            raise _BadHead
        headers[name] = value.strip()
    path = target.split("?", 1)[0]
    if not path.startswith("/"):
        raise _BadHead
    return method.upper(), path, headers, version.upper()
