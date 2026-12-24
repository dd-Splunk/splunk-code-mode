"""Offline tests for app/bin/search_tools.py (no Splunk needed).

Run: make test   (or: python3 -m unittest discover -s tests -v)

The `splunk.*` modules only exist inside Splunk, so they are stubbed before the
handler is imported, and the registry reads are replaced by a fake registry.
"""
import json
import os
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app", "bin"))

# --- stub the Splunk SDK pieces the handler imports ---------------------------
splunk = types.ModuleType("splunk")
splunk_rest = types.ModuleType("splunk.rest")
splunk_persist = types.ModuleType("splunk.persistconn")
splunk_app = types.ModuleType("splunk.persistconn.application")


class _Base(object):
    def __init__(self, *args, **kwargs):
        pass


splunk_app.PersistentServerConnectionApplication = _Base
splunk.rest = splunk_rest
splunk.persistconn = splunk_persist
splunk_persist.application = splunk_app
for name, mod in (("splunk", splunk), ("splunk.rest", splunk_rest),
                  ("splunk.persistconn", splunk_persist),
                  ("splunk.persistconn.application", splunk_app)):
    sys.modules[name] = mod

import search_tools  # noqa: E402  (needs the stubs above)

REGISTRY = [
    {
        "name": "splunk_run_query",
        "title": "Run a SPL query",
        "description": "Execute a Splunk SPL search and return the results.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The SPL query to run."},
                "earliest_time": {"type": "string", "default": "-24h"},
                "row_limit": {"type": "integer", "minimum": 1, "maximum": 1000},
            },
            "required": ["query"],
        },
        "_meta": {"external_app_id": "splunk_mcp_app_builtin", "tags": ["search", "spl"],
                  "execution": {"type": "api"}},
    },
    {
        "name": "splunk_list_alerts",
        "description": "List the saved searches configured as alerts.",
        "inputSchema": {"type": "object", "properties": {}},
        "_meta": {"external_app_id": "splunk_mcp_app_builtin", "tags": ["alerts"]},
    },
    {
        "name": "splunk_get_indexes",
        "description": "List the indexes and their sizes.",
        "inputSchema": {"type": "object", "properties": {}},
        "_meta": {"external_app_id": "splunk_mcp_app_builtin", "tags": ["indexes"]},
    },
    {
        "name": "ess_get_notables",
        "description": "Return notable events for Enterprise Security.",
        "inputSchema": {"type": "object", "properties": {}},
        "_meta": {"external_app_id": "SplunkEnterpriseSecurity", "tags": ["notable", "security"]},
    },
]


def call(args):
    """Invoke the handler the way the MCP Server does (arguments in `payload`)."""
    handler = search_tools.SearchHandler()
    req = {"system_authtoken": "k", "payload": json.dumps(args)}
    reply = handler.handle(json.dumps(req))
    return reply["status"], json.loads(reply["payload"])


class HandlerTest(unittest.TestCase):
    def setUp(self):
        self.reads = 0

        def fake_load(session_key):
            self.reads += 1
            return list(REGISTRY), set(), "rest", None

        self._orig = search_tools._load_registry
        search_tools._load_registry = fake_load
        search_tools._CACHE.update(ts=0.0, value=None)

    def tearDown(self):
        search_tools._load_registry = self._orig
        search_tools._CACHE.update(ts=0.0, value=None)

    # --- existing behaviour ---------------------------------------------------
    def test_query_requires_all_words(self):
        _, body = call({"query": "list alerts"})
        self.assertEqual([t["name"] for t in body["tools"]], ["splunk_list_alerts"])

    def test_placeholders_are_dropped(self):
        status, body = call({"query": "$query$", "limit": "$limit$", "task": "$task$"})
        self.assertEqual(status, 200)
        self.assertEqual(body["total"], len(REGISTRY))
        self.assertNotIn("mode", body)

    # --- task mode ------------------------------------------------------------
    def test_task_ranks_by_relevance(self):
        _, body = call({"task": "I want to investigate notable security events"})
        self.assertEqual(body["mode"], "task")
        self.assertEqual(body["tools"][0]["name"], "ess_get_notables")
        self.assertIn("notabl", body["tools"][0]["matched"][0])
        self.assertGreater(body["tools"][0]["score"], 0)

    def test_task_matches_plurals_and_any_word(self):
        _, body = call({"task": "which index sizes exist"})
        self.assertEqual(body["tools"][0]["name"], "splunk_get_indexes")

    def test_stemming_is_consistent(self):
        stem = search_tools._stem
        for a, b in (("size", "sizes"), ("fire", "fired"), ("alert", "alerting"),
                     ("index", "indexes"), ("sourcetype", "sourcetypes"),
                     ("query", "queries"), ("search", "searches"), ("notable", "notables")):
            self.assertEqual(stem(a), stem(b), (a, b))
        self.assertNotEqual(stem("alert"), stem("index"))

    def test_task_only_keeps_matching_tools(self):
        _, body = call({"task": "alerts"})
        self.assertEqual([t["name"] for t in body["tools"]], ["splunk_list_alerts"])

    def test_task_with_only_stopwords_is_rejected(self):
        # verbs such as get/show/list are filler in a task, not search terms
        status, body = call({"task": "show me the list"})
        self.assertEqual(status, 400)
        self.assertFalse(body["ok"])

    def test_task_respects_app_filter_and_compact_mode(self):
        _, body = call({"task": "alerts or notable events", "app": "builtin",
                         "include_description": False})
        self.assertEqual([t["name"] for t in body["tools"]], ["splunk_list_alerts"])
        for tool in body["tools"]:
            self.assertNotIn("description", tool)
            self.assertIn("builtin", tool["app"])

    # --- partial schemas ------------------------------------------------------
    def test_detail_full_is_unchanged(self):
        _, body = call({"detail": "splunk_run_query"})
        self.assertEqual(body["schema"], "full")
        self.assertEqual(body["tool"]["inputSchema"], REGISTRY[0]["inputSchema"])
        self.assertIn("_meta", body["tool"])

    def test_detail_compact(self):
        _, body = call({"detail": "splunk_run_query", "schema": "compact"})
        tool = body["tool"]
        self.assertNotIn("inputSchema", tool)
        self.assertNotIn("_meta", tool)
        self.assertEqual(tool["arguments"]["query"]["required"], True)
        self.assertEqual(tool["arguments"]["earliest_time"]["default"], "-24h")
        self.assertEqual(tool["arguments"]["row_limit"]["maximum"], 1000)
        self.assertEqual(tool["arguments"]["query"]["type"], "string")

    def test_detail_none(self):
        _, body = call({"detail": "splunk_run_query", "schema": "none"})
        names = {a["name"]: a["required"] for a in body["tool"]["arguments"]}
        self.assertEqual(names, {"query": True, "earliest_time": False, "row_limit": False})

    def test_detail_properties_subset(self):
        _, body = call({"detail": "splunk_run_query", "properties": "query, nope"})
        schema = body["tool"]["inputSchema"]
        self.assertEqual(list(schema["properties"]), ["query"])
        self.assertEqual(schema["required"], ["query"])
        self.assertEqual(body["unknown_properties"], ["nope"])
        # the registry itself must not be modified by the trimming
        self.assertIn("earliest_time", REGISTRY[0]["inputSchema"]["properties"])

    def test_detail_properties_as_list_with_compact(self):
        _, body = call({"detail": "splunk_run_query", "schema": "compact",
                        "properties": ["row_limit"]})
        self.assertEqual(list(body["tool"]["arguments"]), ["row_limit"])

    def test_detail_invalid_schema_mode(self):
        status, body = call({"detail": "splunk_run_query", "schema": "huge"})
        self.assertEqual(status, 400)
        self.assertFalse(body["ok"])

    def test_detail_unknown_tool(self):
        status, _ = call({"detail": "nope"})
        self.assertEqual(status, 404)

    # --- cache ----------------------------------------------------------------
    def test_registry_is_cached_and_refreshable(self):
        _, first = call({"query": "list"})
        _, second = call({"task": "indexes"})
        _, third = call({"detail": "splunk_list_alerts", "schema": "none"})
        self.assertEqual(self.reads, 1)
        self.assertFalse(first["cache"]["hit"])
        self.assertTrue(second["cache"]["hit"])
        self.assertTrue(third["cache"]["hit"])
        _, forced = call({"query": "list", "refresh": True})
        self.assertEqual(self.reads, 2)
        self.assertFalse(forced["cache"]["hit"])

    def test_cache_expires(self):
        call({"query": "list"})
        search_tools._CACHE["ts"] -= search_tools.CACHE_TTL + 1
        _, body = call({"query": "list"})
        self.assertFalse(body["cache"]["hit"])
        self.assertEqual(self.reads, 2)

    def test_errors_are_not_cached(self):
        calls = []

        def failing(session_key):
            calls.append(1)
            return None, set(), None, "boom"

        search_tools._load_registry = failing
        for _ in range(2):
            status, body = call({"query": "x"})
            self.assertEqual(status, 500)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
