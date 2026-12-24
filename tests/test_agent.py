"""Offline tests for examples/agent.py (no Splunk, no LLM account needed).

The MCP server and the chat-completions API are replaced by tiny local HTTP stubs,
so the wire formats the agent speaks are exercised for real.
"""
import importlib.util
import json
import os
import socketserver
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("agent", os.path.join(ROOT, "examples", "agent.py"))
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)

SEARCH_RANKED = {"ok": True, "mode": "task", "tools": [
    {"name": "splunk_run_query", "score": 9, "matched": ["query"]},
    {"name": "splunk_get_index_info", "score": 6, "matched": ["index"]},
    {"name": "splunk_get_indexes", "score": 6, "matched": ["index"]}]}
DETAILS = {
    "splunk_get_index_info": {"arguments": {"index_name": {"type": "string", "required": True}}},
    "splunk_get_indexes": {"arguments": {"count": {"type": "integer", "required": False}}},
}


class FakeClient(object):
    """Behaves like McpClient.call(); records every call."""

    def __init__(self):
        self.calls = []

    def call(self, name, arguments=None):
        arguments = arguments or {}
        self.calls.append((name, arguments))
        if name == agent.SEARCH_TOOL:
            if arguments.get("detail"):
                return {"ok": True, "tool": DETAILS[arguments["detail"]]}
            return SEARCH_RANKED
        if name == "splunk_get_indexes":
            return {"results": [{"name": "main"}, {"name": "_audit"}]}
        raise AssertionError("unexpected call %s" % name)


class QuietHTTPServer(HTTPServer):
    """HTTPServer without the reverse-DNS lookup of server_bind() (slow behind a VPN)."""

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


class StubServer(object):
    """Local HTTP server answering with queued (status, content_type, body) tuples."""

    def __init__(self, replies):
        self.replies, self.requests = list(replies), []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                outer.requests.append({"path": self.path, "headers": dict(self.headers),
                                       "body": json.loads(self.rfile.read(length) or b"{}")})
                status, ctype, body = outer.replies.pop(0) if outer.replies else (200, "application/json", "")
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body.encode())))
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args):
                pass

        self.httpd = QuietHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01},
                         daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def rpc(result, rid=1):
    return json.dumps({"jsonrpc": "2.0", "id": rid, "result": result})


def text_result(obj, is_error=False):
    result = {"content": [{"type": "text", "text": obj if isinstance(obj, str) else json.dumps(obj)}]}
    if is_error:
        result["isError"] = True
    return result


class HelpersTest(unittest.TestCase):
    def test_decode_result_unwraps_only_handler_responses(self):
        wrapped = text_result({"results": [{"ok": True, "tools": []}]})
        self.assertEqual(agent.decode_result(wrapped), {"ok": True, "tools": []})
        one_row = text_result({"results": [{"name": "main"}]})
        self.assertEqual(agent.decode_result(one_row), {"results": [{"name": "main"}]})
        self.assertEqual(agent.decode_result(text_result("plain text")), "plain text")

    def test_decode_result_raises_on_tool_error(self):
        with self.assertRaises(agent.AgentError):
            agent.decode_result(text_result("boom", is_error=True))

    def test_read_headers_skips_comments(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("# comment\nAuthorization: Bearer abc.def\n")
        try:
            self.assertEqual(agent.read_headers(fh.name), {"Authorization": "Bearer abc.def"})
        finally:
            os.unlink(fh.name)

    def test_read_headers_errors_do_not_leak_the_token(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("X-Other: 1\n")
        try:
            with self.assertRaises(agent.AgentError) as ctx:
                agent.read_headers(fh.name)
            self.assertIn("make mcp-token", str(ctx.exception))
        finally:
            os.unlink(fh.name)
        with self.assertRaises(agent.AgentError):
            agent.read_headers("/nonexistent/headers")

    def test_transport_safety_rules(self):
        self.assertIsNone(agent.tls_context("http://localhost:8089/x"))
        self.assertIsNotNone(agent.tls_context("https://localhost:8089/x", insecure=True))
        with self.assertRaises(agent.AgentError):
            agent.tls_context("http://splunk.example.com/x")            # token over plain http
        with self.assertRaises(agent.AgentError):
            agent.tls_context("https://splunk.example.com/x", insecure=True)  # no TLS bypass off-box
        with self.assertRaises(agent.AgentError):
            agent.tls_context("file:///etc/passwd")

    def test_allow_guard(self):
        tools = agent.Tools(FakeClient())
        self.assertTrue(tools.allowed("splunk_get_indexes"))
        self.assertFalse(tools.allowed("splunk_run_query"))
        with self.assertRaises(agent.AgentError):
            tools.call_tool("splunk_run_query", {"query": "| delete"})
        self.assertEqual(tools.client.calls, [])  # refused before reaching the server
        widened = agent.Tools(FakeClient(), r"^splunk_run_query$")
        self.assertTrue(widened.allowed("splunk_run_query"))


class ScriptedTest(unittest.TestCase):
    def test_picks_first_allowed_tool_without_required_argument(self):
        client, lines = FakeClient(), []
        rc = agent.run_scripted(agent.Tools(client), "list indexes", out=lines.append)
        self.assertEqual(rc, 0)
        names = [c[0] for c in client.calls]
        self.assertEqual(names[0], agent.SEARCH_TOOL)
        self.assertEqual(names[-1], "splunk_get_indexes")
        self.assertNotIn("splunk_run_query", names)          # blocked by the allow-list
        self.assertTrue(any("2 row(s)" in line for line in lines))

    def test_stops_when_nothing_is_allowed(self):
        client, lines = FakeClient(), []
        rc = agent.run_scripted(agent.Tools(client, r"^nothing$"), "x", out=lines.append)
        self.assertEqual(rc, 1)
        self.assertEqual(len(client.calls), 1)               # only the discovery call

    def test_no_match(self):
        client = FakeClient()
        client.call = lambda name, arguments=None: {"ok": True, "tools": []}
        self.assertEqual(agent.run_scripted(agent.Tools(client), "zzz", out=lambda *_: None), 1)


class McpClientTest(unittest.TestCase):
    def test_initialize_and_call_over_json(self):
        server = StubServer([
            (200, "application/json", rpc({"protocolVersion": "x"})),
            (200, "application/json", ""),
            (200, "application/json", rpc(text_result({"results": [{"ok": True, "tools": [1]}]}), 2)),
        ])
        try:
            client = agent.McpClient(server.url, {"Authorization": "Bearer t0k3n"})
            client.initialize()
            reply = client.call(agent.SEARCH_TOOL, {"task": "alerts"})
        finally:
            server.close()
        self.assertEqual(reply, {"ok": True, "tools": [1]})
        methods = [r["body"].get("method") for r in server.requests]
        self.assertEqual(methods, ["initialize", "notifications/initialized", "tools/call"])
        self.assertEqual(server.requests[2]["body"]["params"],
                         {"name": agent.SEARCH_TOOL, "arguments": {"task": "alerts"}})
        self.assertEqual(server.requests[2]["headers"]["Authorization"], "Bearer t0k3n")

    def test_sse_answer_and_session_id(self):
        sse = "event: message\ndata: %s\n\n" % rpc(text_result("hello"))
        server = StubServer([(200, "text/event-stream", sse), (200, "text/event-stream", sse)])
        try:
            client = agent.McpClient(server.url, {"Authorization": "Bearer t"})
            self.assertEqual(client.call("t"), "hello")
        finally:
            server.close()

    def test_http_error_does_not_echo_the_token(self):
        server = StubServer([(401, "application/json", "{}")])
        try:
            client = agent.McpClient(server.url, {"Authorization": "Bearer SECRETVALUE"})
            with self.assertRaises(agent.AgentError) as ctx:
                client.call("t")
        finally:
            server.close()
        self.assertIn("401", str(ctx.exception))
        self.assertNotIn("SECRETVALUE", str(ctx.exception))

    def test_jsonrpc_error(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "bad args"}})
        server = StubServer([(200, "application/json", body)])
        try:
            with self.assertRaises(agent.AgentError) as ctx:
                agent.McpClient(server.url, {}).call("t")
        finally:
            server.close()
        self.assertIn("bad args", str(ctx.exception))


def chat_reply(content=None, calls=()):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = [
            {"id": "c%d" % i, "type": "function",
             "function": {"name": name, "arguments": json.dumps(args)}}
            for i, (name, args) in enumerate(calls)]
    return 200, "application/json", json.dumps({"choices": [{"message": message}]})


class LlmModeTest(unittest.TestCase):
    def test_llm_loop_discovers_then_calls_then_answers(self):
        llm_server = StubServer([
            chat_reply(calls=[("search", {"task": "list indexes"})]),
            chat_reply(calls=[("search", {"detail": "splunk_get_indexes", "schema": "compact"})]),
            chat_reply(calls=[("call_tool", {"name": "splunk_get_indexes", "arguments": {}}),
                              ("call_tool", {"name": "splunk_run_query", "arguments": {"query": "x"}})]),
            chat_reply(content="You have 2 indexes."),
        ])
        client, lines = FakeClient(), []
        try:
            llm = agent.ChatLLM("sk-test", "some-model", llm_server.url)
            rc = agent.run_llm(agent.Tools(client), llm, "how many indexes?", out=lines.append)
        finally:
            llm_server.close()
        self.assertEqual(rc, 0)
        self.assertIn("You have 2 indexes.", "\n".join(lines))
        # the model only ever saw the two meta tools, never the Splunk tools themselves
        sent = llm_server.requests[0]["body"]
        self.assertEqual([t["function"]["name"] for t in sent["tools"]], ["search", "call_tool"])
        self.assertEqual(llm_server.requests[0]["headers"]["Authorization"], "Bearer sk-test")
        # the forbidden call went back to the model as an error and never reached Splunk
        self.assertNotIn("splunk_run_query", [c[0] for c in client.calls])
        last_tool_msgs = [m for m in llm_server.requests[-1]["body"]["messages"] if m["role"] == "tool"]
        self.assertIn("not allowed", last_tool_msgs[-1]["content"])
        self.assertEqual(len(llm_server.requests), 4)

    def test_llm_loop_gives_up_after_max_steps(self):
        llm_server = StubServer([chat_reply(calls=[("search", {"task": "x"})])] * 3)
        try:
            rc = agent.run_llm(agent.Tools(FakeClient()), agent.ChatLLM("k", "m", llm_server.url),
                               "x", max_steps=3, out=lambda *_: None)
        finally:
            llm_server.close()
        self.assertEqual(rc, 1)

    def test_llm_api_key_is_never_sent_over_remote_http(self):
        with self.assertRaises(agent.AgentError):
            agent.ChatLLM("k", "m", "http://llm.example.com/v1")

    def test_bad_tool_arguments_from_the_model(self):
        tools = agent.Tools(FakeClient())
        self.assertIn("error", agent.dispatch(tools, "nope", {}))
        self.assertIn("error", agent.dispatch(tools, "call_tool", {"name": "splunk_run_query"}))

    def test_clip(self):
        self.assertEqual(agent.clip("abc", 10), "abc")
        self.assertIn("truncated", agent.clip("x" * 50, 10))


class MainTest(unittest.TestCase):
    def test_llm_mode_without_credentials_is_a_clean_error(self):
        saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY", "LLM_MODEL")}
        try:
            self.assertEqual(agent.main(["--mode", "llm", "x"]), 2)
        finally:
            for key, value in saved.items():
                if value is not None:
                    os.environ[key] = value


if __name__ == "__main__":
    unittest.main()
