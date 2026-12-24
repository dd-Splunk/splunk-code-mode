# Splunk Code Mode

Splunk app that exposes **a single MCP tool, `search()`** — as Cloudflare does —
to the Splunk MCP Server (Splunkbase app 7931). It is a first step towards a
Splunk-side "Code Mode": **progressive tool discovery**.

The tool is advertised under the prefixed name **`splunk_code_mode_search`**.

The app lives in [`app/`](app/). The rest of the repo is a local dev stack: a
Splunk Enterprise container with the Splunk MCP Server, which loads `app/` straight
from the working tree.

## Quick start

```bash
cp .env.example .env      # admin password + Splunkbase account; never commit .env
make up                   # start Splunk, wait until healthy, register the tool
make search ARGS='{"query": "index"}'
```

| URL | Use |
| --- | --- |
| `http://localhost:8000` | Splunk Web (HTTP) |
| `https://localhost:8089/services/mcp` | Splunk MCP Server |

The ports come from [`config.env`](config.env). The [splunk-mcp](../splunk-mcp) stack uses
the same defaults: stop it first, or change `SPLUNK_WEB_PORT` / `SPLUNK_MGMT_PORT`.
This stack uses its own Compose project (`splunk-code-mode`) and volumes, so it never
touches the `so1-*` volumes of splunk-mcp.

## Connecting Cursor

```bash
make mcp-token    # mint a token, write .cursor/mcp.json, then reload MCP servers in Cursor
make mcp-verify   # check the config and call tools/list with the token
make mcp-park     # remove the server from the config and delete the token
```

`.cursor/mcp.json` (gitignored; template in `.cursor/mcp.json.example`) declares the
`splunk-mcp-server` entry (the native Splunk MCP Server; this app only adds one tool to its list), which runs `npx mcp-remote` against
`https://localhost:8089/services/mcp`. The bearer token is stored only in
`~/.config/splunk-code-mode/headers` (mode 600, outside the repo). The config passes that
path with `--header-file`, so the token is neither in the repo nor in process arguments.
It is minted for `admin` (override with `SPLUNK_MCP_USER`); re-run `make mcp-token` after
`make clean` or when the token expires.

The server is defined only in this repo (project scope), never in `~/.cursor/mcp.json`.
While Splunk is down (`make restart`), Cursor's `mcp-remote` fails and stops retrying:
reload MCP servers in Cursor afterwards. `make mcp-verify` starts the server the way Cursor
does and tells you whether it will connect.

## Development loop

1. Edit files under `app/` (mounted at `/opt/splunk/etc/apps/splunk_code_mode`).
2. `make restart` — restarts Splunk so it reloads `.conf` files and the persistent
   Python handlers, then re-registers the tool.
3. `make search ARGS='{...}'` to call the handler, `make registry` to dump the raw
   MCP registry, `make check` for a Python syntax check and `btool check`, `make test`
   for the offline unit tests (no Splunk needed; the `splunk.*` modules are stubbed).
4. `make package` builds `dist/splunk_code_mode.spl` for installation elsewhere.

`make help` lists every target. `make clean` removes the containers and volumes (the
next `make up` downloads the MCP Server again).

An optional Splunk license goes in [`licenses/`](licenses/README.md).

## How it works

The Splunk MCP Server keeps a registry of all tools (its own plus those contributed
by installed apps). This app:

1. **registers itself** in that registry (a single tool, `search`), through the
   MCP Server's documented API: `autoregister.py` POSTs `default/mcp_tools.json` to
   `/services/mcp_tools` (batch replace), then enables the tool. A registered tool stays
   hidden from `tools/list` until it is enabled. This is the same flow as the SA-S4R app
   of the splunk-mcp repo;
2. declares the tool as an **`api` tool**: when an agent calls it, the MCP Server POSTs
   the arguments (`$param$` placeholders in `execution.body`) to the app's REST handler
   `/services/splunk_code_mode/search`, which **reads that same registry** and returns
   the entries matching the keywords, instead of loading every tool schema into the
   agent's context.

Two read sources, in order of preference:

1. **the documented REST API** `GET /services/mcp_tools`, which lists the built-in tools
   (`splunk_*`, `saia_*`) and every app's tools, enabled or not;
2. **as a fallback**, the `mcp_tools` and `mcp_tools_enabled` KV collections of the
   `Splunk_MCP_Server` app.

A tool is reported `active` when it is enabled, which is what `tools/list` shows. By
default `search` only returns active tools; `active_only=false` also lists the built-ins
nobody enabled yet. The `source` field of every response (`"rest"` or `"kv"`) tells which
source answered, to ease troubleshooting.

```
AI agent                          Splunk MCP Server                 this app
   |                                    |                              |
   |--- tools/call search({query}) ---->| --- POST /splunk_code_mode/search -> |
   |                                    |                              |-- GET /services/mcp_tools
   |<--------- compact list ------------| <-------- filtered summary --|   (fallback: KV mcp_tools)
   |                                    |                              |
   |--- tools/call search({task}) ----->| ---------------------------->|-- tools ranked by
   |<--------- best matches first ------| <----------------------------|   relevance to the task
   |                                    |                              |
   |--- tools/call search({detail}) --->| ---------------------------->|-- definition of a single
   |<--------- one tool's schema -------| <----------------------------|   tool (full or partial)
```

## Repository layout

```
.
├── app/                              # the Splunk app (packaged as splunk_code_mode)
│   ├── default/
│   │   ├── app.conf                  # metadata + [triggers] reload.tools
│   │   ├── mcp_tools.json            # the tool definition POSTed to /services/mcp_tools (schema, execution)
│   │   ├── tools.conf                # same tool for Splunk Cloud's native registrar
│   │   └── restmap.conf              # endpoints /splunk_code_mode/search and /autoregister
│   └── bin/
│       ├── search_tools.py           # handler: reads the registry (REST then KV, cached), filters, ranks, trims schemas
│       └── autoregister.py           # registers and enables the tool via /services/mcp_tools
├── compose.yml                       # Splunk Enterprise + MCP Server, app/ bind-mounted
├── config.env                        # image, timezone, ports (tracked, no secrets)
├── .env.example                      # template for the gitignored .env (secrets)
├── Makefile                          # dev targets (make help)
├── examples/agent.py                 # example agent: discovers tools with search(), then calls them
├── tests/                            # offline tests of the handler and of the agent (make test)
├── licenses/                         # optional splunk.lic (gitignored)
└── scripts/                          # compose-up, REST helper, env and license loaders
```

The registration flow follows *Managing custom tools in Splunk MCP Server*
(help.splunk.com) and the SA-S4R app of the splunk-mcp repo. The `tools.conf` +
`restmap.conf` + reload-trigger layout is adapted from
[livehybrid/ucc-app-builder](https://github.com/livehybrid/ucc-app-builder).

## Installing on another Splunk

1. `make package`, then install `dist/splunk_code_mode.spl` (or copy `app/` to
   `$SPLUNK_HOME/etc/apps/splunk_code_mode/`).
2. Restart Splunk (the `reload.tools` trigger calls `/splunk_code_mode/autoregister`).
   - **Splunk Cloud**: the native "synced-apps" registrar reads `tools.conf` on its own;
     `autoregister.py` does nothing.
   - **Splunk Enterprise**: `autoregister.py` registers and enables the tool through
     `/services/mcp_tools`. Run `make register` (or POST the endpoint) to redo it by hand.
3. In the Splunk MCP Server app, **Tools** tab, check that `splunk_code_mode_search`
   is listed and enabled. The user running the agent needs the `mcp_tool_execute`
   capability.

> If you had installed the old version (`mcp_tool_search` / tool `find`): uninstall the
> old app and delete its registry entry to avoid duplicates.

## Manual testing against any instance

```bash
# Raw shape of the REST API (to validate the handler's normalisation)
curl -k -u admin "https://localhost:8089/services/mcp_tools?output_mode=json"

# Registry via the KV collections (fallback source)
curl -k -u admin \
  "https://localhost:8089/servicesNS/nobody/Splunk_MCP_Server/storage/collections/data/mcp_tools?output_mode=json"

# Call the handler directly
curl -k -u admin -X POST "https://localhost:8089/services/splunk_code_mode/search" \
  -d '{"query": "alert", "limit": 10}'

# Re-register the tool by hand if needed
curl -k -u admin -X POST "https://localhost:8089/services/splunk_code_mode/autoregister"
```

`-u admin` without a password makes curl prompt for it. Against the local stack,
prefer `make registry`, `make search` and `make register`, which keep the password
out of the process list.

## `search()` arguments

| Argument | Default | Purpose |
|---|---|---|
| `query` | "" | Keywords; all must match name/description/tags/app |
| `task` | "" | A task in plain language: tools **ranked by relevance** (any word may match), best first. Replaces `query`; combine with `app`/`tag` |
| `app` | "" | Filter by origin app (`external_app_id`) |
| `tag` | "" | Filter by tag |
| `active_only` | true | Only enabled tools |
| `limit` | 25 | Max 100 |
| `offset` | 0 | Results to skip (pagination) |
| `include_description` | true | `false` for an ultra-compact list (name, app, tags, active) |
| `detail` | "" | Name of a tool: its definition (schema included) instead of the list |
| `schema` | full | With `detail`: `full` (stored definition), `compact` (argument names, types, required flags, enum/default, one-line descriptions) or `none` (description and argument names only) |
| `properties` | "" | With `detail`: comma-separated arguments to keep; unknown names come back in `unknown_properties` |
| `refresh` | false | Bypass the registry cache for this call |

By default the response is **compact**: that is where the token savings are.
A tool's input schema is only fetched on demand, via `detail`, and can be trimmed
further. For `splunk_run_query` (9 arguments) the answer is about 5.7 KB with
`schema=full`, 2.9 KB with `compact` and 1.7 KB with `none`; `properties=query` keeps
just that argument.

### Task-based suggestions

`task` is for an agent that knows its goal but not the tool names: `{"task": "which
alerts fired recently"}`. Words are lower-cased, filler words (`the`, `show`, `list`, `get`,
...) are dropped and the rest is lightly stemmed (`alerts`/`alerting`, `size`/`sizes`,
`fired`/`fire`). A tool scores 3 per term found in its name, 2 in its tags, 1 in its
description and 1 in its app id; tools with no match are left out. Each result carries
its `score` and the `matched` terms, and the response lists the `terms` used. This is
keyword scoring, not semantic search: a task phrased with words absent from the tool
metadata finds nothing, in which case fall back to `query` or a wider list. A task that
mixes two goals ranks the tool family with more matching words first; ask for a larger
`limit` or split the task.

### Cache

The persistent handler keeps the registry in memory for 30 seconds (`CACHE_TTL` in
`search_tools.py`), so a burst of `search` / `detail` calls costs one read of
`/services/mcp_tools` instead of three requests each. Every response has
`cache: {hit, age_s, ttl_s}`. A tool enabled or registered in the last 30 seconds may be
missing from the answer: pass `refresh=true`. Errors are never cached. The cache is
per process and the registry is read with the system token, so it does not depend on the
caller.

## Example agent

[`examples/agent.py`](examples/agent.py) is a small client that uses `search()` the way
the tool is meant to be used: it does **not** load the Splunk MCP Server's tool list. It
only knows two meta tools, `search` (this app's tool) and `call_tool(name, arguments)`,
and works in three steps: find the tools for a task, read the arguments of the one it
picks (`schema=compact`), call it. Standard library only (Python 3.9+).

```bash
make mcp-token                                        # once: token stored outside the repo
make agent TASK="which indexes exist and how big are they?"
make agent TASK="..." AGENT_ARGS="--mode llm"         # or call examples/agent.py directly
```

| Mode | What drives it |
|---|---|
| `scripted` | No LLM: a fixed flow that ranks the tools for the task, reads the compact schema of the best allowed matches and runs the first one that needs no argument. Good to see the pattern and to check the setup. |
| `llm` | An LLM calls `search` and `call_tool` itself. Any OpenAI-compatible chat API with tool calling: set `OPENAI_API_KEY` and `LLM_MODEL` (and `OPENAI_BASE_URL` for another provider) in the environment. |
| `auto` (default) | `llm` when both variables are set, otherwise `scripted`. |

The model only ever sees the two meta tools, so its context stays small however many
tools the MCP Server has. Safety defaults of the example:

- `call_tool` only runs tools matching `--allow` (default `^splunk_(get|list|find)_`, the
  metadata tools). `splunk_run_query` and the rest are refused **before** reaching
  Splunk, and the refusal is returned to the model as an error. Widen it on purpose, for
  example `--allow '^splunk_(get|list|find)_|^splunk_run_query$'`: the tools have no
  read-only annotation (see Known limits), so the regex is the only guard.
- The bearer token comes from `~/.config/splunk-code-mode/headers`, is never printed and
  is only sent over https (or to localhost). `--insecure` (self-signed local cert) is
  refused for any other host. The LLM API key is read from the environment only.
- `--max-steps` (default 8) bounds the loop; results handed to the model are truncated.

`make test` covers the agent offline against local HTTP stubs of the MCP server and of
the chat API. The scripted mode was run against the local stack; the `llm` mode was
exercised end to end with a stub that replays scripted model replies, **not** with a real
model, so check the prompt and the tool-calling format with your own provider.

## Verified behaviour

Tested end to end on Splunk Enterprise 10.6.1 with Splunk MCP Server 2.2.0, through
`tools/call` on `/services/mcp` (`make mcp-verify` for the quick check):

- `GET /services/mcp_tools` answers `{"tools": [...], "total": n}`; each entry has `name`
  (already the final MCP name), `tool_id` (`<app>:<name>`), `inputSchema` and `_meta`
  (`external_app_id`, `tags`, `execution`). The handler also accepts a plain array or
  Splunk REST `entry` style, for other versions.
- The MCP Server sends a persistent REST handler the arguments as a JSON string in
  `payload`. The request also has its own top-level `query` key (the URL query-string
  pairs), which is **not** the tool's `query` argument: `_parse_args()` in
  `search_tools.py` only reads the places that can carry arguments.
- Arguments the agent leaves out reach the handler as unsubstituted `$name$` placeholders;
  they are dropped, so the defaults apply.
- An error reply (`ok: false`, HTTP 404 for an unknown `detail`) comes back to the agent as
  an MCP error carrying the message.
- The MCP Server validates the arguments against `inputSchema` before calling the handler
  (for example `schema=huge` is refused with `'huge' is not one of ['full', 'compact',
  'none']`), and wraps the handler's answer as `{"results": [<response>]}`.
- Splunk keeps persistent handlers running: after editing `app/bin/*.py`, run
  `make restart` to load the new code (the registry cache is lost on restart too).

## Known limits (first step)

- **Redundant with the native `tools/list`**: the MCP client fetches the tool list on
  connect anyway. The token gain therefore depends on the client (some load
  everything, others can be configured to expose only `search`).
- **Read-only**: `search()` only discovers, it executes nothing.
- No `execute()` yet: that is step 3 of the roadmap (chaining tool calls in a sandbox), which
  needs more security and audit work — and would complete Cloudflare's
  `search()` / `execute()` pair.

## Next steps (Code Mode roadmap)

1. ~~`search()`: progressive discovery of the registry~~ (this app).
2. ~~Refine: partial schemas (`schema`, `properties`), task-based suggestions (`task`),
   registry cache~~ (this app).
3. `execute()`: a second tool that chains several calls in a restricted sandbox
   (the real Code Mode), with logging to the Splunk audit trail.
