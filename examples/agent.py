#!/usr/bin/env python3
"""Example agent that uses the Splunk Code Mode `search()` tool.

It shows progressive tool discovery from the client side. Instead of loading the
schema of every tool of the Splunk MCP Server into the model context, the agent
only knows two meta tools:

    search(task | query | detail, ...)  ->  splunk_code_mode_search  (this app)
    call_tool(name, arguments)          ->  any tool found with search()

and works in three steps: find the tools for the task (`task=`), read the
arguments of the one it picks (`detail=<name>, schema=compact`), call it.

Two modes, no third-party dependency (standard library only):

  scripted  no LLM: a fixed discovery flow, to see the pattern and test the setup.
  llm       an LLM drives the same two tools. Any OpenAI-compatible chat API:
              OPENAI_API_KEY   API key (read from the environment only)
              LLM_MODEL        model name, e.g. the one your provider documents
              OPENAI_BASE_URL  default https://api.openai.com/v1
  auto      (default) llm when OPENAI_API_KEY and LLM_MODEL are set, else scripted.

Setup against the local dev stack: `make mcp-token` once (stores the bearer token in
~/.config/splunk-code-mode/headers, outside the repo), then:

    make agent TASK="which indexes exist and how big are they?"
    python3 examples/agent.py --mode scripted --insecure "list the indexes"

Safety: `call_tool` only runs tools whose name matches --allow (default: the
metadata tools splunk_get_* / splunk_list_* / splunk_find_*). Widen it on purpose,
for example --allow '^splunk_(get|list|find)_|^splunk_run_query$'. The token is read
from a file, never printed, and only sent over https (or to localhost).
"""
import argparse
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from urllib.parse import urlparse

SEARCH_TOOL = "splunk_code_mode_search"
DEFAULT_URL = "https://localhost:8089/services/mcp"
DEFAULT_HEADER_FILE = os.path.expanduser("~/.config/splunk-code-mode/headers")
DEFAULT_ALLOW = r"^splunk_(get|list|find)_"
DEFAULT_TASK = "Which indexes exist and how big are they?"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
CLIP = 6000  # characters of a tool result handed back to the model

SYSTEM_PROMPT = (
    "You are a Splunk assistant. You do not know the available tools in advance. "
    "Use `search` to discover them: start with search(task=<what you want to do>), "
    "then search(detail=<tool name>, schema=compact) to read the arguments of the tool "
    "you pick, then run it with call_tool(name, arguments). Only read-only tools are "
    "allowed. Be concise and base your answer on the tool results."
)

LLM_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search",
            "description": (
                "Discover the tools of the Splunk MCP Server without loading all their "
                "schemas. task=<goal in plain language> returns the most relevant tools; "
                "detail=<tool name> with schema=compact returns its arguments."),
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {"type": "string", "description": "Goal in plain language."},
                    "query": {"type": "string", "description": "Keywords (all must match)."},
                    "detail": {"type": "string", "description": "Tool name to describe."},
                    "schema": {"type": "string", "enum": ["full", "compact", "none"]},
                    "properties": {"type": "string",
                                   "description": "With detail: comma-separated arguments to keep."},
                    "limit": {"type": "integer", "description": "Maximum results."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "call_tool",
            "description": "Run a tool found with search, with the arguments of its schema.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Exact tool name."},
                    "arguments": {"type": "object", "description": "Tool arguments."},
                },
                "required": ["name"],
            },
        },
    },
]


class AgentError(Exception):
    pass


# ---------------------------------------------------------------------------
# MCP client (JSON-RPC over HTTP, what Splunk's /services/mcp speaks)
# ---------------------------------------------------------------------------

def read_headers(path):
    """Header lines ('Name: value', '#' comments) of the token file written by make mcp-token."""
    headers = {}
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line and not line.startswith("#") and ":" in line:
                    name, value = line.split(":", 1)
                    headers[name.strip()] = value.strip()
    except OSError as exc:
        raise AgentError("cannot read the token file %s (%s). Run: make mcp-token" % (path, exc.strerror))
    if "Authorization" not in headers:
        raise AgentError("no Authorization header in %s. Run: make mcp-token" % path)
    return headers


def tls_context(url, insecure=False, ca_file=None):
    parsed = urlparse(url)
    host = parsed.hostname or ""
    local = host in LOCAL_HOSTS
    if parsed.scheme not in ("http", "https"):
        raise AgentError("the MCP URL must be http(s): %s" % url)
    if parsed.scheme == "http" and not local:
        raise AgentError("refusing to send the token over plain http to %s" % host)
    if insecure and not local:
        raise AgentError("--insecure is only allowed for localhost (self-signed dev stack)")
    if parsed.scheme != "https":
        return None
    ctx = ssl.create_default_context(cafile=ca_file)
    if insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


class McpClient(object):
    def __init__(self, url, headers, context=None, timeout=60):
        self.url, self.headers, self.context, self.timeout = url, headers, context, timeout
        self.session_id = None
        self._id = 0

    def _post(self, payload):
        headers = dict(self.headers)
        headers.update({"Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream"})
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        request = urllib.request.Request(
            self.url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout, context=self.context) as resp:
                self.session_id = resp.headers.get("Mcp-Session-Id") or self.session_id
                body = resp.read().decode("utf-8", "replace")
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            raise AgentError("MCP server answered HTTP %s (token expired? run: make mcp-token)" % exc.code)
        except (urllib.error.URLError, OSError) as exc:
            raise AgentError("cannot reach %s: %s" % (self.url, getattr(exc, "reason", exc)))
        if not body.strip():
            return None
        if "event-stream" in ctype:  # keep the last JSON-RPC message of an SSE answer
            events = [line[5:].strip() for line in body.splitlines() if line.startswith("data:")]
            body = events[-1] if events else ""
        try:
            return json.loads(body)
        except ValueError:
            raise AgentError("unexpected (non-JSON) answer from the MCP server")

    def request(self, method, params=None):
        self._id += 1
        message = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            message["params"] = params
        reply = self._post(message) or {}
        if reply.get("error"):
            raise AgentError("MCP error: %s" % reply["error"].get("message", reply["error"]))
        return reply.get("result") or {}

    def initialize(self):
        result = self.request("initialize", {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "splunk-code-mode-example-agent", "version": "0.1"}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return result

    def call(self, name, arguments=None):
        """Run a tool; returns the decoded result (dict/list/str). Raises on tool errors."""
        result = self.request("tools/call", {"name": name, "arguments": arguments or {}})
        return decode_result(result)


def decode_result(result):
    """Text of an MCP tools/call result, as JSON when possible.

    The Splunk MCP Server wraps the answer of an `api` tool (such as search) as
    {"results": [<response>]}: that element is returned when it is a handler response
    (it has an `ok` field), so a query that happens to return one row is left alone.
    A failed tool call raises AgentError.
    """
    text = "".join(part.get("text", "") for part in (result.get("content") or [])
                   if isinstance(part, dict) and part.get("type", "text") == "text")
    if result.get("isError"):
        raise AgentError(text or "the tool reported an error")
    try:
        data = json.loads(text)
    except ValueError:
        return text
    if (isinstance(data, dict) and isinstance(data.get("results"), list)
            and len(data["results"]) == 1 and isinstance(data["results"][0], dict)
            and "ok" in data["results"][0]):
        return data["results"][0]
    return data


# ---------------------------------------------------------------------------
# The two meta tools, shared by both modes
# ---------------------------------------------------------------------------

class Tools(object):
    def __init__(self, client, allow=DEFAULT_ALLOW):
        self.client = client
        self.allow = re.compile(allow)

    def search(self, **kwargs):
        args = {k: v for k, v in kwargs.items() if v not in (None, "")}
        reply = self.client.call(SEARCH_TOOL, args)
        if isinstance(reply, dict) and reply.get("ok") is False:
            raise AgentError(reply.get("error", "search failed"))
        return reply

    def allowed(self, name):
        return bool(self.allow.search(name or ""))

    def call_tool(self, name, arguments=None):
        if not self.allowed(name):
            raise AgentError("tool %r is not allowed by --allow %s" % (name, self.allow.pattern))
        return self.client.call(name, arguments or {})


def clip(value, limit=CLIP):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "...[truncated %d chars]" % (len(text) - limit)


# ---------------------------------------------------------------------------
# Mode 1: scripted discovery (no LLM)
# ---------------------------------------------------------------------------

def run_scripted(tools, task, out=print):
    out("task: %s" % task)
    out("\n1. search(task=...)")
    found = tools.search(task=task, limit=5)
    ranked = found.get("tools") or []
    for tool in ranked:
        out("   %-34s score=%-3s matched=%s" % (tool["name"], tool.get("score"), ",".join(tool.get("matched", []))))
    if not ranked:
        out("   no tool matches this task; try other words.")
        return 1
    candidates = [t["name"] for t in ranked if tools.allowed(t["name"])][:3]
    if not candidates:
        out("   no allowed tool among the matches (--allow %s)." % tools.allow.pattern)
        return 1

    # Read the (compact) arguments of the best allowed matches; a scripted flow can only
    # run a tool that needs no argument, so take the first of those.
    out("\n2. search(detail=<tool>, schema=compact) for the best allowed matches")
    pick = None
    for name in candidates:
        arguments = tools.search(detail=name, schema="compact")["tool"].get("arguments") or {}
        required = [k for k, v in arguments.items() if v.get("required")]
        out("   %-34s %s" % (name, ("needs " + ", ".join(required)) if required else "no required argument"))
        for key, spec in arguments.items():
            out("      %s: %s%s  %s" % (key, spec.get("type"), " (required)" if spec.get("required") else "",
                                        spec.get("description", "")))
        if not required:
            pick = name
            break
    if not pick:
        out("\n   every candidate needs arguments, which a scripted flow cannot invent: use --mode llm.")
        return 0

    out("\n3. call_tool(%s)" % pick)
    result = tools.call_tool(pick, {})
    rows = result.get("results") if isinstance(result, dict) else None
    if isinstance(rows, list):
        out("   %d row(s); first: %s" % (len(rows), clip(rows[0], 300) if rows else "-"))
    else:
        out("   %s" % clip(result, 600))
    return 0


# ---------------------------------------------------------------------------
# Mode 2: an LLM drives search() and call_tool()
# ---------------------------------------------------------------------------

class ChatLLM(object):
    """Minimal OpenAI-compatible /chat/completions client (tool calling)."""

    def __init__(self, api_key, model, base_url="https://api.openai.com/v1", timeout=120):
        self.api_key, self.model = api_key, model
        self.base_url, self.timeout = base_url.rstrip("/"), timeout
        parsed = urlparse(self.base_url)
        if parsed.scheme != "https" and parsed.hostname not in LOCAL_HOSTS:
            raise AgentError("refusing to send the LLM API key over plain http to %s" % parsed.hostname)

    def chat(self, messages, tools):
        payload = {"model": self.model, "messages": messages, "tools": tools}
        request = urllib.request.Request(
            self.base_url + "/chat/completions", data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.api_key},
            method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise AgentError("the LLM API answered HTTP %s" % exc.code)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise AgentError("LLM API call failed: %s" % getattr(exc, "reason", exc))
        try:
            return data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise AgentError("unexpected LLM API response")


def dispatch(tools, name, arguments):
    """Run one model-requested tool call; errors go back to the model, not up."""
    try:
        if name == "search":
            return tools.search(**{k: arguments.get(k) for k in
                                   ("task", "query", "detail", "schema", "properties", "limit")})
        if name == "call_tool":
            return tools.call_tool(arguments.get("name"), arguments.get("arguments"))
        return {"error": "unknown tool %r" % name}
    except AgentError as exc:
        return {"error": str(exc)}


def run_llm(tools, llm, task, max_steps=8, out=print):
    messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": task}]
    out("task: %s" % task)
    for step in range(1, max_steps + 1):
        message = llm.chat(messages, LLM_TOOLS)
        calls = message.get("tool_calls") or []
        if not calls:
            out("\nanswer:\n%s" % (message.get("content") or "").strip())
            return 0
        messages.append(message)
        for call in calls:
            function = call.get("function") or {}
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except ValueError:
                arguments = {}
            if not isinstance(arguments, dict):
                arguments = {}
            out("%d. %s(%s)" % (step, function.get("name"), clip(arguments, 200)))
            result = dispatch(tools, function.get("name"), arguments)
            messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": clip(result)})
    out("\nstopped after %d steps without a final answer." % max_steps)
    return 1


# ---------------------------------------------------------------------------

def parse_args(argv=None):
    env = os.environ.get
    parser = argparse.ArgumentParser(description="Example agent using the Splunk Code Mode search() tool.")
    parser.add_argument("task", nargs="?", default=DEFAULT_TASK, help="what to do, in plain language")
    parser.add_argument("--mode", choices=("auto", "scripted", "llm"), default="auto")
    parser.add_argument("--url", default=env("SPLUNK_MCP_URL", DEFAULT_URL))
    parser.add_argument("--header-file", default=env("MCP_HEADER_FILE", DEFAULT_HEADER_FILE))
    parser.add_argument("--insecure", action="store_true",
                        help="skip TLS verification (localhost self-signed dev stack only)")
    parser.add_argument("--ca-file", default=env("MCP_CA_FILE"), help="CA bundle to trust")
    parser.add_argument("--allow", default=DEFAULT_ALLOW,
                        help="regex of tool names call_tool may run (default: %(default)s)")
    parser.add_argument("--max-steps", type=int, default=8, help="llm mode: maximum tool-call rounds")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    api_key, model = os.environ.get("OPENAI_API_KEY"), os.environ.get("LLM_MODEL")
    mode = args.mode
    if mode == "auto":
        mode = "llm" if (api_key and model) else "scripted"
    try:
        if mode == "llm" and not (api_key and model):
            raise AgentError("llm mode needs OPENAI_API_KEY and LLM_MODEL in the environment")
        client = McpClient(args.url, read_headers(args.header_file),
                           tls_context(args.url, args.insecure, args.ca_file))
        client.initialize()
        tools = Tools(client, args.allow)
        print("mode: %s   allow: %s" % (mode, tools.allow.pattern))
        if mode == "scripted":
            return run_scripted(tools, args.task)
        llm = ChatLLM(api_key, model, os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"))
        return run_llm(tools, llm, args.task, args.max_steps)
    except AgentError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
