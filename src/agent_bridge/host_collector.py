"""Optional authenticated read-only host telemetry service.

It is intentionally a deployment template: binding defaults to loopback and
the service is never started by the bridge runtime. Operators may deploy one
on a registered remote host after reviewing its firewall boundary.
"""

from __future__ import annotations

import hmac
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .telemetry import collect_host


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + self.server.token):
            self.send_error(401)
            return
        if self.path.split("?", 1)[0] not in ("/health", "/v1/telemetry"):
            self.send_error(404)
            return
        import json
        payload = {"status": "ok"} if self.path.startswith("/health") else collect_host(self.server.hostname)
        body = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        return


def main() -> None:
    token = os.environ.get("HOST_TELEMETRY_TOKEN", "")
    if not token:
        raise SystemExit("HOST_TELEMETRY_TOKEN is required")
    server = ThreadingHTTPServer((os.environ.get("HOST_TELEMETRY_HOST", "127.0.0.1"), int(os.environ.get("HOST_TELEMETRY_PORT", "4480"))), Handler)
    server.token = token  # type: ignore[attr-defined]
    server.hostname = os.uname().nodename  # type: ignore[attr-defined]
    server.serve_forever()


if __name__ == "__main__":
    main()
