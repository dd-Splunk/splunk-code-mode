"""Auto-registration of the splunk_code_mode app's MCP tools in the Splunk MCP Server,
fired by app.conf [triggers] when tools.conf is (re)loaded (install / enable / upgrade).

Cloud vs Enterprise aware:
  * Splunk Cloud (server/info instance_type == "cloud"): a native synced-apps
    registrar already registers MCP tools on install, so this no-ops.
  * Splunk Enterprise: register the tools through the MCP Server's documented API,
    from default/mcp_tools.json:
      1. POST /services/mcp_tools  {"external_app_id", "tools": [...]}   (batch replace)
      2. POST /services/mcp_tools  {"tool_id", "tool_name", "enabled": true, "override": true}
         for each tool, because a registered tool stays hidden until it is enabled.
    Both steps are idempotent.

Also callable directly (POST /services/splunk_code_mode/autoregister) as a one-shot.
Runs with passSystemAuth=true (system session key).

Same registration flow as the SA-S4R app of the splunk-mcp repo.
"""
import json
import os
import time

from splunk.persistconn.application import PersistentServerConnectionApplication

try:
    import splunk.rest as rest
except Exception:  # pragma: no cover - only importable inside splunkd
    rest = None

TOOLS_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "default", "mcp_tools.json")
REGISTRY = "/services/mcp_tools"
# A fresh install answers 503 "KV Store is initializing" for a while.
RETRIES = 6
RETRY_SECONDS = 5


def _status(resp):
    try:
        return int(getattr(resp, "status", resp.get("status") if isinstance(resp, dict) else 500))
    except Exception:
        return 500


def _instance_type(sk):
    resp, content = rest.simpleRequest(
        "/services/server/info?output_mode=json", sessionKey=sk, method="GET", raiseAllErrors=False)
    try:
        return (json.loads(content).get("entry") or [{}])[0].get("content", {}).get("instance_type")
    except Exception:
        return None


def _post(sk, doc):
    """POST a JSON document to the registry. Returns (http status, body text)."""
    try:
        resp, content = rest.simpleRequest(REGISTRY, sessionKey=sk, method="POST",
                                           jsonargs=json.dumps(doc), raiseAllErrors=False)
        if isinstance(content, bytes):
            content = content.decode("utf-8", "replace")
        return _status(resp), content or ""
    except Exception as exc:  # noqa: BLE001
        return 0, str(exc)


def _post_retry(sk, doc):
    status, body = _post(sk, doc)
    for _ in range(RETRIES):
        if status < 400 and status != 0:
            break
        if "initializing" not in body.lower() and status != 503:
            break
        time.sleep(RETRY_SECONDS)
        status, body = _post(sk, doc)
    return status, body


def mcp_name(app_id, tool):
    """Name advertised by the MCP server: <external_app_id>_<name>."""
    name = tool.get("name") or ""
    if app_id and not name.startswith(app_id + "_"):
        return app_id + "_" + name
    return name


def _register(sk):
    with open(TOOLS_FILE) as fh:
        payload = json.load(fh)
    app_id = payload["external_app_id"]

    status, body = _post_retry(sk, payload)
    result = {"batch_replace": status, "tools": []}
    if status >= 400 or status == 0:
        result["error"] = body[:500]
        return result

    for tool in payload.get("tools", []):
        name = mcp_name(app_id, tool)
        s, b = _post_retry(sk, {"tool_id": "%s:%s" % (app_id, name), "tool_name": name,
                                "enabled": True, "override": True})
        entry = {"name": name, "enable": s}
        if s >= 400 or s == 0:
            entry["error"] = b[:500]
        result["tools"].append(entry)
    return result


def _ok(result):
    if "error" in result:
        return False
    return all(t["enable"] < 400 and t["enable"] != 0 for t in result["tools"])


class AutoRegisterHandler(PersistentServerConnectionApplication):
    def __init__(self, command_line=None, command_arg=None):
        super(AutoRegisterHandler, self).__init__()

    def handle(self, in_string):
        try:
            req = json.loads(in_string) if in_string else {}
            sk = req.get("system_authtoken") or (req.get("session") or {}).get("authtoken")
            if rest is None or not sk:
                return {"payload": json.dumps({"ok": False, "error": "no system session key"}), "status": 200}
            itype = _instance_type(sk)
            if itype == "cloud":
                return {"payload": json.dumps({"ok": True, "instance_type": itype,
                        "action": "skipped (native Cloud synced-apps registrar handles it)"}), "status": 200}
            result = _register(sk)
            return {"payload": json.dumps({"ok": _ok(result), "instance_type": itype,
                    "action": "register_and_enable", "result": result}), "status": 200}
        except Exception as exc:  # noqa: BLE001 - never raise out of a reload trigger
            return {"payload": json.dumps({"ok": False, "error": str(exc)}), "status": 200}
