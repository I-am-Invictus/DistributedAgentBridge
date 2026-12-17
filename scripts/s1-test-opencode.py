"""Unprivileged tests, with an optional real CLI talking only to a scripted local stub."""

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
BROKER = runpy.run_path(str(HERE / "s1-exec-broker.py"))
RUNNER = runpy.run_path(str(HERE / "s1-exec-runner.py"))
PROXY = runpy.run_path(str(HERE / "s1-inference-proxy.py"))


class ContractTests(unittest.TestCase):
    def test_broker_mounts_only_selected_route(self):
        identity = "a" * 32
        for verb, args, route in (("worker", [], None), ("verify", [], None), ("export", [], None),
                                  ("opencode", ["b"], "b"), ("opencode", ["a"], "a")):
            with (patch.object(sys, "argv", ["broker", verb, identity, *args]),
                  patch.object(os, "geteuid", return_value=0), patch.object(os, "execve") as execute):
                BROKER["main"]()
                cli = execute.call_args.args[1]
                self.assertIn("--property=PrivateNetwork=yes", cli)
                self.assertIn("--property=RestrictAddressFamilies=AF_UNIX" + (" AF_INET" if route else ""), cli)
                self.assertEqual(sum(".sock:/inference.sock" in arg for arg in cli), bool(route))
                for candidate in "ab":
                    self.assertEqual(any(f"/{candidate}.sock:/inference.sock" in arg for arg in cli),
                                     route == candidate)
        with (patch.object(sys, "argv", ["broker", "opencode", identity, "/tmp/other.sock"]),
              patch.object(os, "geteuid", return_value=0), patch.object(os, "execve") as execute):
            self.assertEqual(BROKER["main"](), 2)
            execute.assert_not_called()

    def test_payload_binds_role_and_route(self):
        data = dict(revision="a" * 40, instruction="review", role="chief_engineer", model="local", route="b")
        self.assertFalse(RUNNER["check_opencode"](data, "b"))
        for bad, route in ((data, "a"), ({**data, "pack": "eA=="}, "b"), ({**data, "role": "worker"}, "b")):
            with self.assertRaises(ValueError):
                RUNNER["check_opencode"](bad, route)

    def test_only_terminal_stop_text_is_returned(self):
        def events(text, reason="stop", suffix=b""):
            stream = [dict(type="step_start"), dict(type="text", part=dict(id="1", text="working")),
                      dict(type="step_finish", part=dict(reason="tool-calls")), dict(type="tool_use"),
                      dict(type="step_start"), dict(type="text", part=dict(id="2", text=text)),
                      dict(type="step_finish", part=dict(reason=reason))]
            return BytesIO(b"".join(json.dumps(event).encode() + b"\n" for event in stream) + suffix)

        self.assertEqual(RUNNER["final_text"](events("final result")), b"final result")
        for bad in (events("truncated", "length"), events("x" * 6001), events("ok", suffix=b'{"type":"error"}\n')):
            with self.assertRaises(ValueError):
                RUNNER["final_text"](bad)

    def test_proxy_validates_model_body_and_tokens(self):
        data = dict(model="local", messages=[dict(role="user", content="hello")], max_tokens=10000)
        self.assertEqual(json.loads(PROXY["chat_body"](json.dumps(data), {"local"}))["max_tokens"], 4096)
        for bad in ({**data, "model": "other"}, {**data, "baseURL": "http://elsewhere"},
                    {**data, "tools": [{"type": "mcp", "server_url": "http://elsewhere"}]},
                    {**data, "messages": [{"role": "user", "content": [{"type": "image_url"}]}]}):
            with self.assertRaises(ValueError):
                PROXY["chat_body"](json.dumps(bad), {"local"})

    def test_proxy_accepts_text_reasoning_in_worker_tool_history(self):
        call = dict(id="call_stub", type="function", function=dict(name="bash", arguments="{}"))
        assistant = dict(role="assistant", content=None, reasoning_content="Check the result.", tool_calls=[call])
        messages = [dict(role="user", content="Run the test."), assistant,
                    dict(role="tool", content="passed", tool_call_id="call_stub")]
        data = dict(model="local", messages=messages)
        self.assertEqual(json.loads(PROXY["chat_body"](json.dumps(data), {"local"}))["messages"], messages)
        for bad in ({**assistant, "reasoning_content": [{"type": "image_url"}]},
                    {**messages[0], "reasoning_content": "not assistant history"}):
            with self.assertRaises(ValueError):
                PROXY["chat_body"](json.dumps({**data, "messages": [bad]}), {"local"})


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, request))
        tool_messages = [msg for msg in request["messages"] if msg["role"] == "tool"]
        is_worker = "Make the test commit" in json.dumps(request["messages"])
        if is_worker and not tool_messages:
            args = dict(command="git commit --allow-empty -m 'Test isolated commit'", description="Create test commit")
            delta = {"tool_calls": [{"index": 0, "id": "call_stub", "type": "function",
                                     "function": {"name": "bash", "arguments": json.dumps(args)}}]}
            reason = "tool_calls"
        else:
            delta = {"content": "Final assistant text."}
            reason = "stop"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for choice in ({"delta": {"role": "assistant", **delta}, "finish_reason": None},
                       {"delta": {}, "finish_reason": reason}):
            event = dict(id="stub", object="chat.completion.chunk", model=request["model"], created=0,
                         choices=[{"index": 0, **choice}])
            self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")


@unittest.skipUnless(os.environ.get("DAB_TEST_OPENCODE"), "set DAB_TEST_OPENCODE to the installed CLI binary")
class LocalStubTests(unittest.TestCase):
    def test_real_cli_nonworker_and_worker_commit_export(self):
        with tempfile.TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Stub) as backend:
            root = Path(tmp)
            backend.requests = []
            pump = Thread(target=backend.serve_forever, daemon=True)
            pump.start()
            unix_path = root / "socket"
            # Start the proxy separately so its fork-per-request boundary does not fork a threaded process.
            code = """
import runpy, socket, sys
script, path, port = sys.argv[1:]
with socket.socket(socket.AF_UNIX) as listener:
    listener.bind(path)
    listener.listen(8)
    with runpy.run_path(script)['Gateway'](listener, int(port), {'stub'}) as server:
        print('ready', flush=True)
        server.serve_forever()
"""
            with subprocess.Popen([sys.executable, "-I", "-c", code, str(HERE / "s1-inference-proxy.py"),
                                   str(unix_path), str(backend.server_port)], stdout=subprocess.PIPE) as gateway:
                try:
                    self.assertEqual(gateway.stdout.readline(), b"ready\n")
                    self.exercise(root, unix_path)
                    self.assertTrue(backend.requests)
                    self.assertTrue(all(path == "/v1/chat/completions" and data["model"] == "stub"
                                        for path, data in backend.requests))
                    nonworker = [data for _, data in backend.requests
                                 if any(m["role"] == "user" and m["content"] == "Review" for m in data["messages"])]
                    self.assertEqual(len(nonworker), 2)
                    for request in nonworker:
                        self.assertFalse(request.get("tools"))
                        self.assertFalse(any(m["role"] == "assistant" for m in request["messages"]),
                                         "first turn has an injected assistant step-limit message")
                finally:
                    gateway.terminate()
                    backend.shutdown()

    def exercise(self, root, unix_path):
        source = root / "original"
        source.mkdir()

        def git(*args, cwd=source, data=None):
            return subprocess.run(["git", *args], cwd=cwd, input=data, capture_output=True, check=True).stdout

        git("init", "-q", "--template=")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "base")
        revision = git("rev-parse", "HEAD").decode().strip()
        pack = git("pack-objects", "--revs", "--stdout", data=f"{revision}\n".encode())
        code = """
import runpy, sys
script, binary, path, *args = sys.argv[1:]
runner = runpy.run_path(script)['main']
runner.__globals__.update(OPENCODE=binary, INFERENCE_SOCKET=path)
sys.argv = [script, *args]
sys.exit(runner())
"""

        def invoke(state, args, payload):
            state.mkdir(exist_ok=True)
            result = subprocess.run([sys.executable, "-I", "-c", code, str(HERE / "s1-exec-runner.py"),
                                     os.environ["DAB_TEST_OPENCODE"], str(unix_path), *args],
                                    env={"STATE_DIRECTORY": str(state), "PATH": "/usr/bin:/bin"},
                                    timeout=30, capture_output=True, input=json.dumps(payload).encode())
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            return result.stdout

        payload = dict(revision=revision, model="stub", route="a")
        for role in ("chief_engineer", "engineering_manager"):
            state = root / role
            self.assertEqual(invoke(state, ["opencode", "a"], {**payload, "role": role, "instruction": "Review"}),
                             b"Final assistant text.")
            self.assertFalse((state / "repo").exists())
        state = root / "worker"
        self.assertEqual(invoke(state, ["opencode", "a"], {**payload, "role": "worker",
                         "instruction": "Make the test commit", "pack": base64.b64encode(pack).decode()}),
                         b"Final assistant text.")
        candidate = git("rev-parse", "HEAD", cwd=state / "repo").decode().strip()
        self.assertNotEqual(candidate, revision)
        exported = invoke(state, ["export"], dict(revision=candidate, base=revision))
        git("index-pack", "--stdin", "--strict", data=exported)
        self.assertEqual(git("rev-parse", candidate + "^").decode().strip(), revision)


if __name__ == "__main__":
    unittest.main()
