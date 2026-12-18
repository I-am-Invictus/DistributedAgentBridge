"""Socket-activated S1 gateway. Each instance serves one operator-defined route."""

import http.client
from http.server import BaseHTTPRequestHandler
import json
import os
import re
import signal
import socket
from socketserver import ForkingMixIn, UnixStreamServer
import sys


PATH = "/v1/chat/completions"
MAX_BODY = 2 * 1024 * 1024
MAX_RESPONSE = 8 * 1024 * 1024
DECISION_MAX_TOKENS = 4096
WORKER_MAX_TOKENS = 16384
WORKER_REQUEST_TIMEOUT_SECONDS = 1250
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
CHAT_FIELDS = {
    "model", "messages", "stream", "stream_options", "tools", "tool_choice", "parallel_tool_calls",
    "max_tokens", "max_completion_tokens", "temperature", "top_p", "frequency_penalty", "presence_penalty",
    "seed", "stop",
}


def route_config(route):
    if route not in ("a", "b"):
        raise ValueError("unknown route")
    with open(f"/opt/dab-s1/inference/{route}.json", "rb") as stream:
        config = json.loads(stream.read(16384))
    if (set(config) != {"port", "models"} or type(config["port"]) is not int
            or not 1 <= config["port"] <= 65535 or not isinstance(config["models"], list)
            or not config["models"] or not all(MODEL.fullmatch(m) for m in config["models"])):
        raise ValueError("invalid operator route config")
    return config["port"], frozenset(config["models"])


def chat_body(raw, models, *, no_thinking=False):
    data = json.loads(raw)
    if (not isinstance(data, dict) or data.keys() - CHAT_FIELDS or data.get("model") not in models
            or not isinstance(data.get("messages"), list) or not data["messages"]):
        raise ValueError("unsupported chat request or model")
    tools = data.get("tools", [])
    if not isinstance(tools, list) or any(
        not isinstance(tool, dict) or tool.keys() != {"type", "function"} or tool["type"] != "function"
        or not isinstance(tool["function"], dict)
        or tool["function"].keys() - {"name", "description", "parameters", "strict"}
        for tool in tools
    ):
        raise ValueError("unsupported tool definition")
    # This is a text-only endpoint. Do not ask the backend to fetch attachments.
    for msg in data["messages"]:
        if (not isinstance(msg, dict)
                or msg.keys() - {"role", "content", "tool_calls", "tool_call_id", "name", "reasoning_content"}
                or msg.get("role") not in ("system", "developer", "user", "assistant", "tool")):
            raise ValueError("unsupported message")
        if "reasoning_content" in msg and (msg["role"] != "assistant" or not isinstance(msg["reasoning_content"], str)):
            raise ValueError("unsupported message reasoning content")
        content = msg.get("content")
        if (not isinstance(content, str) and not (content is None and msg["role"] == "assistant")
                and not (isinstance(content, list) and all(isinstance(part, dict)
                         and part.keys() == {"type", "text"} and part["type"] == "text"
                         and isinstance(part["text"], str) for part in content))):
            raise ValueError("unsupported message content")
    limits = {key for key in ("max_tokens", "max_completion_tokens") if key in data}
    if len(limits) > 1:
        raise ValueError("ambiguous token limit")
    max_tokens = DECISION_MAX_TOKENS if no_thinking else WORKER_MAX_TOKENS
    if not limits:
        data["max_tokens"] = max_tokens
    for key in limits:
        if type(data[key]) is not int or data[key] < 1:
            raise ValueError("invalid token limit")
        data[key] = min(data[key], max_tokens)
    if no_thinking:
        data["chat_template_kwargs"] = {"enable_thinking": False}
        # Decision-only turns (including Chief replies) use one JSON envelope.
        data["response_format"] = {"type": "json_object"}
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


class ChatHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        # No request can pin a child indefinitely by sending occasional bytes.
        signal.alarm(600)
        self.connection.settimeout(30)

    def log_message(self, *args):
        pass  # prompts, paths and model output do not belong in the journal

    def do_POST(self):
        self.close_connection = True
        if self.path != PATH:
            self.send_error(404)
            return
        lengths = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or "Content-Encoding" in self.headers or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,7}", lengths[0]) or not 1 <= int(lengths[0]) <= MAX_BODY):
            self.send_error(400, "invalid request framing")
            return
        try:
            length = int(lengths[0])
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("truncated request")
            body = chat_body(raw, self.server.models,
                             no_thinking=self.headers.get("X-DAB-Structured-Decision") == "1")
        except (ValueError, TypeError, RecursionError):
            self.send_error(400, "unsupported chat request or model")
            return

        conn = http.client.HTTPConnection("127.0.0.1", self.server.port,
                                          timeout=WORKER_REQUEST_TIMEOUT_SECONDS)
        try:
            try:
                conn.request("POST", PATH, body=body, headers={"Content-Type": "application/json"})
                response = conn.getresponse()
            except (OSError, http.client.HTTPException):
                self.send_error(502, "local inference unavailable")
                return
            if response.status != 200:
                self.send_error(502, "local inference rejected request")
                return
            content_type = response.headers.get_content_type()
            if (content_type not in ("application/json", "text/event-stream")
                    or response.getheader("Content-Encoding", "identity").lower() != "identity"):
                self.send_error(502, "unsupported inference response")
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            remaining = MAX_RESPONSE
            while chunk := response.read1(16384):
                remaining -= len(chunk)
                if remaining < 0:
                    return
                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            if not response.length:  # no success marker for truncated Content-Length responses
                self.wfile.write(b"0\r\n\r\n")
        except (OSError, http.client.HTTPException):
            pass  # client disconnected or stream failed; do not finish the chunked response
        finally:
            conn.close()


class Gateway(ForkingMixIn, UnixStreamServer):
    max_children = 4
    block_on_close = False

    def __init__(self, listener, port, models):
        super().__init__("", ChatHandler, bind_and_activate=False)
        self.socket.close()
        self.socket = listener
        self.port = port
        self.models = models


def main():
    if (os.geteuid() == 0 or len(sys.argv) != 2 or os.environ.get("LISTEN_PID") != str(os.getpid())
            or os.environ.get("LISTEN_FDS") != "1"):
        return 2
    route = sys.argv[1]
    port, models = route_config(route)
    with socket.socket(fileno=3) as listener:
        if (listener.family != socket.AF_UNIX or listener.type != socket.SOCK_STREAM
                or listener.getsockname() != f"/run/dab-s1-inference/{route}.sock"
                or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
            return 2
        with Gateway(listener, port, models) as gateway:
            gateway.serve_forever(poll_interval=0.2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
