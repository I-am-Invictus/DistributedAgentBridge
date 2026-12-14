"""Scriptable fake of the OpenCode HTTP API for adapter tests.

Implements the subset of endpoints used by ``OpenCodeAdapter`` (OpenCode
1.18.x) with behavior switches — completion mode, abort, connection drop,
basic auth, health — so success, failure, interruption, and connection-loss
paths can be exercised without a real OpenCode server.

Not a test module: pytest does not collect ``fake_*`` files.
"""

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


class FakeOpenCode:
    """Shared state + control surface between the tests and the HTTP handler."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sessions: dict[str, dict] = {}
        self._session_counter = 0
        self._message_counter = 0

        self.require_auth: tuple[str, str] | None = None
        self.complete_after = 0.1
        self.complete_mode = "text"
        # Optional override for the assistant reply text (Phase 4D manager
        # tests need the session to return a structured decision JSON). None
        # preserves the default "worker completed task: ..." reply.
        self.reply_text: str | None = None
        # Dynamic reply hook (Phase 4F.2): ``reply_fn(session, body) -> str``
        # takes precedence over ``reply_text`` — used by the process-level
        # hierarchical simulation, where the scripted manager inspects the
        # rendered packet and answers per batch.
        self.reply_fn = None
        # Controlled-worker hook (Phase 4F.2): ``work_fn(session, body)``
        # runs on the success path *before* the assistant reply is produced
        # (e.g. real git commits inside ``session["directory"]``, the job's
        # worktree), so a simulated worker leaves deterministic repository
        # state with zero inference.
        self.work_fn = None
        self.error_name = "APIError"
        self.error_message = "upstream provider failed"
        self.wait_cap = 5.0
        self.health_healthy = True
        self.fail_session_creation = False
        # Simulates a dead server mid-poll: the next /message request has
        # its connection closed without a response. (fake.stop() alone is
        # not enough: orphaned daemon handler threads keep serving
        # established keep-alive connections.)
        self.drop_on_message = False

        self.last_prompt: tuple[str, dict] | None = None
        self.aborted_sessions: list[str] = []
        self.prompt_count = 0

        # R2: server configuration reported by GET /config/providers, and the
        # telemetry attached to assistant messages (info.model / info.tokens).
        # Shapes verified against the installed OpenCode 1.18.27 API.
        self.provider_id = "thor2"
        self.model_id = "qwen4-35b-a3b"
        self.base_url = "http://127.0.0.1:8082/v1"
        self.model_limits = {"context": 262144, "output": 32768}
        self.telemetry = True
        self.message_tokens = {"input": 1000, "output": 200, "reasoning": 50}

        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int | None = None

    # ------------------------------------------------------------ lifecycle

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> str:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._server.fake = self
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._thread.start()
        return self.url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    # --------------------------------------------------------------- helpers

    def create_session(self, directory: str, title: str, metadata: dict) -> str:
        with self.lock:
            self._session_counter += 1
            sid = f"ses_{self._session_counter:04d}"
            now = int(time.time() * 1000)
            self.sessions[sid] = {
                "id": sid,
                "directory": directory,
                "title": title,
                "metadata": metadata,
                "status": "idle",
                "messages": [],
                "diff": [],
                "aborted": False,
            }
            return sid

    def next_message_id(self) -> str:
        self._message_counter += 1
        return f"msg_{self._message_counter:04d}"

    def auth_header(self) -> str:
        user, password = self.require_auth or ("", "")
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        return f"Basic {token}"

    def providers_payload(self) -> dict:
        """GET /config/providers shape (verified against OpenCode 1.18.27):
        a list of Provider objects with ``options.baseURL`` and ``models``
        keyed by model id, each carrying its ``limit`` block."""
        return {
            "providers": [
                {
                    "id": self.provider_id,
                    "name": f"Fake {self.provider_id}",
                    "options": {"baseURL": self.base_url},
                    "models": {
                        self.model_id: {
                            "id": self.model_id,
                            "providerID": self.provider_id,
                            "name": f"Fake {self.model_id}",
                            "limit": dict(self.model_limits),
                        }
                    },
                }
            ],
            "default": {},
        }


class _Handler(BaseHTTPRequestHandler):
    """Routes the fake OpenCode API. State lives on ``self.server.fake``."""

    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------- plumbing

    def log_message(self, fmt, *args):
        pass

    @property
    def fake(self) -> FakeOpenCode:
        return self.server.fake

    def _authorized(self) -> bool:
        required = self.fake.require_auth
        if required is None:
            return True
        expected = self.fake.auth_header()
        return self.headers.get("Authorization", "") == expected

    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionError, OSError):
            self.close_connection = True

    def _send_empty(self, status: int) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (ConnectionError, OSError):
            self.close_connection = True

    def _read_json(self):
        body = getattr(self, "_body", b"")
        if not body:
            return {}
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return {}

    def _session(self, sid: str):
        with self.fake.lock:
            return self.fake.sessions.get(sid)

    # -------------------------------------------------------------- routing

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"})
            return

        if path == "/global/health":
            self._send_json(
                200, {"healthy": self.fake.health_healthy, "version": "1.18.27-fake"}
            )
            return

        if path == "/config/providers":
            self._send_json(200, self.fake.providers_payload())
            return

        if path == "/session/status":
            with self.fake.lock:
                payload = {
                    sid: {"type": s["status"]}
                    for sid, s in self.fake.sessions.items()
                }
            self._send_json(200, payload)
            return

        if path == "/session":
            with self.fake.lock:
                payload = [
                    {
                        "id": s["id"],
                        "directory": s["directory"],
                        "title": s["title"],
                        "metadata": s["metadata"],
                    }
                    for s in self.fake.sessions.values()
                ]
            self._send_json(200, payload)
            return

        if path == "/api/session":
            # Real shape: {"data": [SessionV2Info...], "cursor": ...} — lists
            # sessions across all projects; no metadata field. The adapter's
            # reconcile matches candidates by the "agent-bridge <job_id>"
            # title convention because of this.
            query = parse_qs(parsed.query)
            limit = int((query.get("limit") or ["200"])[0])
            with self.fake.lock:
                payload = {
                    "data": [
                        {
                            "id": s["id"],
                            "title": s["title"],
                            "projectID": "proj-1",
                            "location": {"directory": s["directory"]},
                        }
                        for s in list(self.fake.sessions.values())[:limit]
                    ],
                    "cursor": None,
                }
            self._send_json(200, payload)
            return

        parts = path.strip("/").split("/")
        # /session/<sid>/message  and  /session/<sid>/diff
        if len(parts) == 3 and parts[0] == "session":
            session = self._session(parts[1])
            if session is None:
                self._send_json(404, {"error": "session not found"})
                return
            if parts[2] == "message":
                if self.fake.drop_on_message:
                    self.close_connection = True
                    self.connection.close()
                    return
                self._send_json(200, session["messages"])
                return
            if parts[2] == "diff":
                self._send_json(200, session["diff"])
                return

        self._send_json(404, {"error": f"unknown route {path}"})

    def do_POST(self):
        # Always consume the request body before routing: with HTTP/1.1
        # keep-alive, unread body bytes would corrupt the next request line.
        length = int(self.headers.get("Content-Length") or 0)
        self._body = self.rfile.read(length) if length else b""

        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)

        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"})
            return

        if path == "/session":
            self._handle_create_session(query)
            return

        parts = path.strip("/").split("/")

        # /session/<sid>/prompt_async
        if len(parts) == 3 and parts[0] == "session" and parts[2] == "prompt_async":
            self._handle_prompt_async(parts[1])
            return

        # /session/<sid>/abort
        if len(parts) == 3 and parts[0] == "session" and parts[2] == "abort":
            self._handle_abort(parts[1])
            return

        # /api/session/<sid>/wait
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "session" and parts[3] == "wait":
            self._handle_wait(parts[2])
            return

        self._send_json(404, {"error": f"unknown route {path}"})

    # -------------------------------------------------------------- handlers

    def _handle_create_session(self, query):
        if self.fake.fail_session_creation:
            self._send_json(500, {"error": "session creation failed"})
            return
        body = self._read_json()
        directory = (query.get("directory") or [""])[0]
        sid = self.fake.create_session(
            directory=directory,
            title=body.get("title", ""),
            metadata=body.get("metadata") or {},
        )
        session = self._session(sid)
        self._send_json(200, session)

    def _handle_prompt_async(self, sid):
        body = self._read_json()
        session = self._session(sid)
        if session is None:
            self._send_json(404, {"error": "session not found"})
            return
        if not body.get("parts"):
            self._send_json(400, {"error": "parts required"})
            return

        with self.fake.lock:
            self.fake.prompt_count += 1
            user_id = self.fake.next_message_id()
            now = int(time.time() * 1000)
            session["messages"].append(
                {
                    "info": {
                        "id": user_id,
                        "sessionID": sid,
                        "role": "user",
                        "time": {"created": now},
                    },
                    "parts": body["parts"],
                }
            )
            session["status"] = "busy"
        self.fake.last_prompt = (sid, body)
        self._send_empty(204)

        threading.Thread(
            target=self._complete_job, args=(sid, body), daemon=True
        ).start()

    def _complete_job(self, sid, body):
        fake = self.fake
        time.sleep(fake.complete_after)
        with fake.lock:
            session = fake.sessions.get(sid)
            if session is None or session["status"] != "busy":
                return
            if fake.complete_mode == "hang":
                return
            assistant_id = fake.next_message_id()
            now = int(time.time() * 1000)
            info = {
                "id": assistant_id,
                "sessionID": sid,
                "role": "assistant",
                "time": {"created": now, "completed": now},
            }
            if fake.telemetry:
                # Real wire shape (OpenCode 1.18.27, verified against a live
                # server): flat modelID/providerID strings; tokens carry
                # total + cache alongside the three counters.
                t_in = fake.message_tokens.get("input", 0)
                t_out = fake.message_tokens.get("output", 0)
                t_rea = fake.message_tokens.get("reasoning", 0)
                info["modelID"] = fake.model_id
                info["providerID"] = fake.provider_id
                info["tokens"] = {
                    "total": t_in + t_out + t_rea,
                    "input": t_in,
                    "output": t_out,
                    "reasoning": t_rea,
                    "cache": {"read": 0, "write": 0},
                }
            if session["aborted"]:
                info["error"] = {
                    "name": "MessageAbortedError",
                    "data": {"message": "aborted by user"},
                }
                session["messages"].append({"info": info, "parts": []})
            elif fake.complete_mode == "error":
                info["error"] = {
                    "name": fake.error_name,
                    "data": {"message": fake.error_message},
                }
                session["messages"].append({"info": info, "parts": []})
            else:
                if fake.work_fn is not None:
                    fake.work_fn(session, body)
                if fake.reply_fn is not None:
                    reply = fake.reply_fn(session, body)
                elif fake.reply_text is not None:
                    reply = fake.reply_text
                else:
                    task_text = ""
                    for part in body.get("parts") or []:
                        if part.get("type") == "text":
                            task_text = part.get("text", "")
                            break
                    reply = f"worker completed task: {task_text[:80]}"
                session["messages"].append(
                    {
                        "info": info,
                        "parts": [
                            {
                                "type": "text",
                                "text": reply,
                            }
                        ],
                    }
                )
                session["diff"] = [
                    {
                        "file": "src/feature.py",
                        "patch": "+def feature(): ...",
                        "additions": 10,
                        "deletions": 2,
                        "status": "modified",
                    }
                ]
            session["status"] = "idle"

    def _handle_abort(self, sid):
        session = self._session(sid)
        if session is None:
            self._send_json(404, {"error": "session not found"})
            return
        with self.fake.lock:
            session["aborted"] = True
        self.fake.aborted_sessions.append(sid)
        self._send_json(200, True)

    def _handle_wait(self, sid):
        fake = self.fake
        session = self._session(sid)
        if session is None:
            self._send_json(404, {"error": "session not found"})
            return
        if session["status"] != "busy":
            # Real server: 503 when there is no active loop to wait on.
            self._send_empty(503)
            return
        deadline = time.monotonic() + fake.wait_cap
        while time.monotonic() < deadline:
            time.sleep(0.02)
            session = self._session(sid)
            if session is None or session["status"] != "busy":
                self._send_empty(204)  # loop finished while waiting
                return
        self._send_empty(204)  # wait_cap reached; stop waiting