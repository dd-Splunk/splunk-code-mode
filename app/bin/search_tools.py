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
  task                natural-language task: tools ranked by relevance (any word
                      may match; best first) instead of the strict `query` filter
  detail              name of one tool: its definition (schema included)
  schema              with `detail`: "full" (default), "compact" (argument names,
                      types, required flags, short descriptions) or "none"
                      (description and argument names only)
  properties          with `detail`: only these arguments (comma separated)
  refresh             true: bypass the registry cache for this call

The registry is cached in memory for CACHE_TTL seconds (the persistent handler
stays alive between calls); the `cache` field of the response says whether the
answer came from the cache.
"""
import json
import re
import time
from urllib.parse import parse_qsl

import splunk.rest as rest
from splunk.persistconn.application import PersistentServerConnectionApplication

REST = "/services/mcp_tools"
KV = "/servicesNS/nobody/Splunk_MCP_Server/storage/collections/data"
PREFER_REST = True
DEFAULT_LIMIT = 25
MAX_LIMIT = 100
CACHE_TTL = 30          # seconds; the registry changes rarely, searches come in bursts
SCHEMA_MODES = ("full", "compact", "none")
DESC_MAX = 160          # characters kept per description in task suggestions / compact schemas

# Registry cache (module level: the persistent handler process outlives requests).
# The registry is read with the system token, so it does not depend on the caller.
_CACHE = {"ts": 0.0, "value": None}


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


def _load_registry_cached(session_key, refresh=False):
    """_load_registry() behind a small TTL cache. Returns (*registry, cache_info).

    Only successful reads are cached: an error is retried on the next call.
    """
    now = time.time()
    value = _CACHE["value"]
    if not refresh and value is not None and now - _CACHE["ts"] < CACHE_TTL:
        return value + ({"hit": True, "age_s": round(now - _CACHE["ts"], 1),
                         "ttl_s": CACHE_TTL},)
    registry = _load_registry(session_key)
    if registry[3] is None:
        _CACHE["ts"], _CACHE["value"] = now, registry
    return registry + ({"hit": False, "age_s": 0.0, "ttl_s": CACHE_TTL},)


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


# ---------------------------------------------------------------------------
# Task-based suggestions
# ---------------------------------------------------------------------------

_STOPWORDS = frozenset((
    "a an and are as at be by can do for from get how i in into is it list me my "
    "of on or show so that the their then there these this to tool tools use used "
    "using want what when which with would you your please need find give make"
).split())


def _stem(word):
    """Very light stemming so 'alerts', 'alerting' and 'alert' meet.

    Both sides of a comparison are stemmed the same way, so it only has to be
    consistent: plural and -ing/-ed endings are dropped, then a final 'e', which
    makes 'size'/'sizes' and 'fire'/'fired' meet.
    """
    if len(word) > 4 and word.endswith("ies"):
        word = word[:-3] + "y"
    elif len(word) > 4 and word.endswith(("sses", "shes", "ches", "xes", "zes")):
        word = word[:-2]
    elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    if len(word) > 5 and word.endswith("ing"):
        word = word[:-3]
    elif len(word) > 4 and word.endswith("ed"):
        word = word[:-2]
    if len(word) > 3 and word.endswith("e"):
        word = word[:-1]
    return word


def _tokens(text):
    return [_stem(w) for w in re.findall(r"[a-z0-9]+", (text or "").lower())
            if w not in _STOPWORDS and len(w) > 1]


def _score_task(tool, terms):
    """Relevance of one tool for the task terms: (score, matched terms).

    Weights: name 3, tags 2, description 1, origin app 1; a term counts once per
    field. A term matches a token when equal or when one is a prefix of the other
    (length >= 4), so 'notable' meets 'notables'.
    """
    fields = (
        (3, set(_tokens((tool.get("name") or "").replace("_", " ")))),
        (2, set(_tokens(" ".join(_tags_of(tool))))),
        (1, set(_tokens(tool.get("description") or ""))),
        (1, set(_tokens(_app_of(tool).replace("_", " ")))),
    )
    score, matched = 0, []
    for term in terms:
        hit = False
        for weight, tokens in fields:
            if any(term == t or (len(term) >= 4 and len(t) >= 4
                                 and (t.startswith(term) or term.startswith(t)))
                   for t in tokens):
                score += weight
                hit = True
        if hit:
            matched.append(term)
    return score, matched


def _short(text, limit=DESC_MAX):
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "\u2026"


# ---------------------------------------------------------------------------
# Partial schemas
# ---------------------------------------------------------------------------

def _csv(value):
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = str(value or "").split(",")
    return [str(i).strip() for i in items if str(i).strip()]


def _input_schema(tool):
    schema = tool.get("inputSchema") or tool.get("input_schema") or {}
    return schema if isinstance(schema, dict) else {}


def _shape_tool(tool, enabled_names, schema_mode, wanted):
    """Definition of one tool, trimmed according to `schema` and `properties`.

    Returns (definition, unknown_properties).
    """
    schema = _input_schema(tool)
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = [r for r in (schema.get("required") or []) if isinstance(r, str)]
    unknown = [w for w in wanted if w not in props]
    if wanted:
        props = {k: v for k, v in props.items() if k in wanted}
        required = [r for r in required if r in wanted]

    if schema_mode == "full":
        full = dict(tool)
        if wanted:
            trimmed = dict(schema)
            trimmed["properties"] = props
            if "required" in schema:
                trimmed["required"] = required
            full["inputSchema"] = trimmed
        return full, unknown

    summary = _summary(tool, enabled_names, True)
    out = {"name": summary["name"], "title": tool.get("title") or "",
           "app": summary["app"], "tags": summary["tags"], "active": summary["active"],
           "description": tool.get("description") or ""}
    if schema_mode == "none":
        out["arguments"] = [{"name": k, "required": k in required} for k in props]
        return out, unknown

    arguments = {}
    for key, spec in props.items():
        spec = spec if isinstance(spec, dict) else {}
        entry = {"type": spec.get("type", "any"), "required": key in required}
        for attr in ("enum", "default", "minimum", "maximum"):
            if attr in spec:
                entry[attr] = spec[attr]
        if spec.get("description"):
            entry["description"] = _short(spec["description"], 100)
        arguments[key] = entry
    out["arguments"] = arguments
    return out, unknown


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

        refresh = _as_bool(arg("refresh", False), False)
        tools, enabled_names, source, error, cache = _load_registry_cached(
            session_key, refresh)
        if error:
            return self._reply({"ok": False, "error": error}, 500)

        # Detail mode: definition of a single tool, optionally with a partial schema.
        detail = arg("detail")
        if detail:
            schema_mode = str(arg("schema", "full") or "full").lower()
            if schema_mode not in SCHEMA_MODES:
                return self._reply({"ok": False, "error": "schema must be one of: %s"
                                    % ", ".join(SCHEMA_MODES)}, 400)
            for tool in tools:
                if detail in (_active_name(tool), tool.get("name"), tool.get("tool_id")):
                    shaped, unknown = _shape_tool(
                        tool, enabled_names, schema_mode, _csv(arg("properties")))
                    reply = {"ok": True, "source": source, "cache": cache,
                             "schema": schema_mode, "tool": shaped}
                    if unknown:
                        reply["unknown_properties"] = unknown
                    return self._reply(reply)
            return self._reply({"ok": False, "error": "tool not found: %s" % detail}, 404)

        query = str(arg("query", "") or "")
        task = str(arg("task", "") or "")
        app = str(arg("app", "") or "")
        tag = str(arg("tag", "") or "")
        active_only = _as_bool(arg("active_only", True), True)
        include_description = _as_bool(arg("include_description", True), True)
        limit = max(1, min(_as_int(arg("limit", DEFAULT_LIMIT), DEFAULT_LIMIT), MAX_LIMIT))
        offset = max(0, _as_int(arg("offset", 0), 0))

        # Task mode: rank by relevance (any term may match) instead of the AND filter.
        terms = list(dict.fromkeys(_tokens(task))) if task else []
        if task and not terms:
            return self._reply({"ok": False, "error": "task has no usable keyword"}, 400)

        selected = []
        for tool in tools:
            if not _matches(tool, "" if terms else query, app, tag):
                continue
            summary = _summary(tool, enabled_names, include_description)
            if active_only and not summary["active"]:
                continue
            if terms:
                score, matched = _score_task(tool, terms)
                if not score:
                    continue
                summary["score"] = score
                summary["matched"] = matched
                if include_description:
                    summary["description"] = _short(summary["description"])
            selected.append(summary)
        if terms:
            selected.sort(key=lambda t: (-t["score"], t["name"]))

        page = selected[offset:offset + limit]
        reply = {
            "ok": True,
            "source": source,
            "cache": cache,
            "total": len(selected),
            "offset": offset,
            "returned": len(page),
            "tools": page,
        }
        if terms:
            reply["mode"] = "task"
            reply["terms"] = terms
            reply["hint"] = ("Tools ranked by relevance to the task. Use detail=<name> "
                             "(schema=compact, properties=a,b to trim) for the arguments "
                             "of the one you pick.")
        else:
            reply["hint"] = ("Use detail=<name> for the schema of one tool (schema=compact "
                             "for a short one), task=<what you want to do> for ranked "
                             "suggestions, offset=<n> to paginate, "
                             "include_description=false for an ultra-compact list.")
        return self._reply(reply)
