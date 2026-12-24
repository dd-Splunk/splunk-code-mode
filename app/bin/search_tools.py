"""
Splunk Code Mode - MCP tool `search` for the Splunk MCP Server.

First step towards a Splunk-side "Code Mode", modelled on Cloudflare:
instead of loading every tool schema into the model context, the agent
calls `search` with keywords and only gets back the relevant tools
(progressive discovery).

Registry sources (in order of preference):
  1. the MCP server's documented REST API: GET /services/mcp_tools
  2. as a fallback, the `mcp_tools` and `mcp_tools_enabled` KV collections
     of the Splunk_MCP_Server app (same source as the native tools/list).

The `source` field of the response tells which source answered ("rest" or
"kv"), to ease troubleshooting.

Tool arguments:
  query               keywords (all must match name/description/tags/app)
  app                 filter by origin app (external_app_id)
  tag                 filter by tag
  active_only         true (default): only enabled tools
  limit               maximum number of results (default 25, max 100)
  offset              number of results to skip (pagination, default 0)
  include_description false for an ultra-compact list (default true)
  detail              name of one tool: full definition (schema included)
"""
import json
import re
from urllib.parse import parse_qsl

import splunk.rest as rest
from splunk.persistconn.application import PersistentServerConnectionApplication

REST = "/services/mcp_tools"
KV = "/servicesNS/nobody/Splunk_MCP_Server/storage/collections/data"
PREFER_REST = True
DEFAULT_LIMIT = 25
MAX_LIMIT = 100


def _get_json(session_key, path):
    try:
        resp, content = rest.simpleRequest(
            path, sessionKey=session_key, method="GET", raiseAllErrors=False)
        status = int(getattr(resp, "status", 500))
    except Exception:
        return None, 0
    if status >= 400:
        return None, status
    try:
        return json.loads(content), status
    except ValueError:
        return None, status


# ---------------------------------------------------------------------------
# Registry reading
# ---------------------------------------------------------------------------

def _fetch_tools_rest(session_key):
    """GET /services/mcp_tools, accepting several response shapes.

    The exact shape varies with the MCP server version: plain JSON array,
    {"tools": [...]} object, or Splunk REST style {"entry": [{"content": {...}}]}.
    Returns None when the shape is not recognised (-> KV fallback).
    """
    data, status = _get_json(session_key, REST + "?output_mode=json")
    if data is None:
        return None, status
    docs = []
    if isinstance(data, list):
        docs = data
    elif isinstance(data, dict):
        if isinstance(data.get("tools"), list):
            docs = data["tools"]
        elif isinstance(data.get("entry"), list):
            for entry in data["entry"]:
                if not isinstance(entry, dict):
                    continue
                content = entry.get("content")
                if isinstance(content, dict):
                    doc = dict(content)
                    doc.setdefault("name", entry.get("name"))
                    docs.append(doc)
    tools = [d for d in docs
             if isinstance(d, dict) and (d.get("name") or d.get("tool_id"))]
    if not tools:
        return None, status
    return tools, status


def _fetch_tools_kv(session_key):
    tools, status = _get_json(session_key, KV + "/mcp_tools?output_mode=json")
    if not isinstance(tools, list):
        return None, status
    return [t for t in tools if isinstance(t, dict)], status


def _load_enabled(session_key):
    enabled, _ = _get_json(session_key, KV + "/mcp_tools_enabled?output_mode=json")
    names = set()
    if isinstance(enabled, list):
        for row in enabled:
            if isinstance(row, dict):
                name = row.get("name") or row.get("_key")
                # "__mcp_tools_seeded__" is the server's own bookkeeping row, not a tool.
                if name and not str(name).startswith("__"):
                    names.add(name)
    return names


def _load_registry(session_key):
    """Returns (tools, enabled_names, source, error)."""
    enabled_names = _load_enabled(session_key)
    if PREFER_REST:
        tools, _ = _fetch_tools_rest(session_key)
        if tools is not None:
            return tools, enabled_names, "rest", None
    tools, status = _fetch_tools_kv(session_key)
    if tools is None:
        return None, enabled_names, None, (
            "cannot read the tool registry (HTTP %s) via /services/mcp_tools "
            "nor via the KV collections. Check that the Splunk MCP Server is "
            "installed and that its app name is 'Splunk_MCP_Server'."
            % (status or "?"))
    return tools, enabled_names, "kv", None


# ---------------------------------------------------------------------------
# Normalisation and filters
# ---------------------------------------------------------------------------

def _tags_of(tool):
    # MCP Server 2.x stores a tool's tags in _meta; older documents had them at top level.
    tags = tool.get("tags") or (tool.get("_meta") or {}).get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    return [str(t) for t in tags]


def _app_of(tool):
    meta = tool.get("_meta") or {}
    return tool.get("external_app_id") or meta.get("external_app_id") or ""


def _active_name(tool):
    """Name as advertised by the MCP server's tools/list.

    MCP Server 2.x already stores the final name (splunk_get_info,
    splunk_code_mode_search, ...), so it is returned as is. Only an explicit
    _meta.name_prefix is applied, for older registry documents.
    """
    meta = tool.get("_meta") or {}
    prefix = (meta.get("name_prefix") or "").strip()
    name = tool.get("name") or ""
    if prefix and not name.startswith(prefix + "_"):
        return prefix + "_" + name
    return name


def _doc_active(tool):
    """Enabled state carried by the document itself, when present."""
    for key in ("enabled", "active"):
        if isinstance(tool.get(key), bool):
            return tool[key]
    if isinstance(tool.get("disabled"), bool):
        return not tool["disabled"]
    return None


def _matches(tool, query, app, tag):
    if app and app.lower() not in _app_of(tool).lower():
        return False
    tags = _tags_of(tool)
    if tag and tag.lower() not in [t.lower() for t in tags]:
        return False
    if query:
        haystack = " ".join(
            [tool.get("name") or "", tool.get("description") or "", _app_of(tool)] + tags
        ).lower()
        if not all(word in haystack for word in query.lower().split()):
            return False
    return True


def _summary(tool, enabled_names, include_description):
    name = _active_name(tool)
    active = _doc_active(tool)
    if active is None:
        active = ((not enabled_names) or (name in enabled_names)
                  or (tool.get("name") in enabled_names))
    summary = {
        "name": name,
        "app": _app_of(tool),
        "tags": _tags_of(tool),
        "active": active,
    }
    if include_description:
        summary["description"] = tool.get("description") or ""
    return summary


def _as_bool(value, default=True):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() not in ("false", "0", "no")
    return bool(value)


def _as_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


_PLACEHOLDER = re.compile(r"^\$\w+\$$")


def _pairs(value):
    """[[k, v], ...] as sent by splunkd for the query string and form fields."""
    out = {}
    if isinstance(value, list):
        for item in value:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                out[str(item[0])] = item[1]
    return out


def _parse_args(req):
    """Collect the tool arguments from a splunkd persistent-handler request.

    Beware that the request has its own top-level `query` key: it holds the URL
    query-string pairs, not our `query` argument. The arguments are therefore read
    only from the places that can carry them, later sources winning:
      1. the URL query string  (req["query"], list of pairs)
      2. form fields           (req["form"], list of pairs)
      3. the request payload   (req["payload"]: raw JSON or urlencoded string, or a dict)
    Values that are still an unsubstituted "$name$" placeholder (the MCP Server did not
    get an argument for them) are dropped.
    """
    args = {}
    args.update(_pairs(req.get("query")))
    args.update(_pairs(req.get("form")))
    payload = req.get("payload")
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", "replace")
    if isinstance(payload, str) and payload.strip():
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = dict(parse_qsl(payload))
    if isinstance(payload, dict):
        args.update(payload)
    return {k: v for k, v in args.items()
            if not (isinstance(v, str) and _PLACEHOLDER.match(v.strip()))}


class SearchHandler(PersistentServerConnectionApplication):
    def __init__(self, command_line=None, command_arg=None):
        super(SearchHandler, self).__init__()

    def _reply(self, obj, status=200):
        return {"payload": json.dumps(obj), "status": status}

    def handle(self, in_string):
        try:
            req = json.loads(in_string) if in_string else {}
        except ValueError:
            req = {}
        if not isinstance(req, dict):
            req = {}

        session_key = req.get("system_authtoken") or (req.get("session") or {}).get("authtoken")
        if not session_key:
            return self._reply({"ok": False, "error": "missing session key"}, 401)

        args = _parse_args(req)

        def arg(name, default=None):
            val = args.get(name)
            return default if val is None else val

        tools, enabled_names, source, error = _load_registry(session_key)
        if error:
            return self._reply({"ok": False, "error": error}, 500)

        # Detail mode: full definition of a single tool (input schema included).
        detail = arg("detail")
        if detail:
            for tool in tools:
                if detail in (_active_name(tool), tool.get("name"), tool.get("tool_id")):
                    return self._reply({"ok": True, "source": source, "tool": tool})
            return self._reply({"ok": False, "error": "tool not found: %s" % detail}, 404)

        query = str(arg("query", "") or "")
        app = str(arg("app", "") or "")
        tag = str(arg("tag", "") or "")
        active_only = _as_bool(arg("active_only", True), True)
        include_description = _as_bool(arg("include_description", True), True)
        limit = max(1, min(_as_int(arg("limit", DEFAULT_LIMIT), DEFAULT_LIMIT), MAX_LIMIT))
        offset = max(0, _as_int(arg("offset", 0), 0))

        selected = []
        for tool in tools:
            if not _matches(tool, query, app, tag):
                continue
            summary = _summary(tool, enabled_names, include_description)
            if active_only and not summary["active"]:
                continue
            selected.append(summary)

        page = selected[offset:offset + limit]
        return self._reply({
            "ok": True,
            "source": source,
            "total": len(selected),
            "offset": offset,
            "returned": len(page),
            "tools": page,
            "hint": "Use detail=<name> for the full schema of one tool, "
                    "offset=<n> to paginate, include_description=false for an "
                    "ultra-compact list.",
        })
