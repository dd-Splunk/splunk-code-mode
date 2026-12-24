SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c

.DEFAULT_GOAL := help

DC ?= docker compose
APP_ID := splunk_code_mode
CONTAINER := scm-so1
DIST := dist

include config.env
export DC SPLUNK_IMAGE TZ SPLUNK_WEB_PORT SPLUNK_MGMT_PORT

# Default arguments for make search (JSON body of the search tool)
ARGS ?= {"query": "", "limit": 10}

.PHONY: help up down restart logs status clean clean-y register search registry check test agent package \
	mcp-token mcp-verify mcp-park

help: ## Show targets
	@awk 'BEGIN {FS = ":.*##"; printf "Splunk Code Mode — local dev stack\n\n"} \
		/^[$$()% a-zA-Z_-]+:.*?##/ { printf "  make %-12s %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

up: ## Start Splunk with app/ mounted, wait until healthy, register the MCP tool
	@./scripts/compose-up.sh
	@echo ""
	@echo "Splunk Web UI:  http://localhost:$(SPLUNK_WEB_PORT)"
	@echo "Splunk MCP API: https://localhost:$(SPLUNK_MGMT_PORT)/services/mcp"

down: ## Stop containers (volumes kept)
	@$(DC) down

restart: ## Restart Splunk to pick up app/ changes, then re-register the tool
	@$(DC) restart so1
	@$(DC) up -d --wait --wait-timeout 600 so1
	@./scripts/splunk-rest.sh register
	@echo "Cursor drops the MCP server while Splunk is down: reload MCP servers in Cursor (make mcp-verify checks it)."

logs: ## Follow Splunk logs
	@docker logs -f $(CONTAINER)

status: ## Container status and health
	@docker ps -a --filter name=^$(CONTAINER)$$ --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}'

clean: ## Remove containers and volumes (destructive; make clean-y skips the prompt)
	@if [[ -z "$(CLEAN_YES)" ]]; then \
		read -p "Remove containers and volumes? [y/N] " -n 1 -r; echo; \
		[[ $$REPLY =~ ^[Yy]$$ ]] || { echo "Cancelled."; exit 0; }; \
	fi; \
	$(DC) down -v; echo "Cleanup complete."

clean-y: CLEAN_YES=1
clean-y: clean ## Same as clean without prompt

register: ## Register and enable the tool in the MCP Server (POST /services/splunk_code_mode/autoregister)
	@./scripts/splunk-rest.sh register

search: ## Call the search handler directly (ARGS='{"query": "alert"}')
	@./scripts/splunk-rest.sh search '$(ARGS)'

registry: ## Dump the raw MCP tool registry (GET /services/mcp_tools)
	@./scripts/splunk-rest.sh registry

mcp-token: ## Mint an MCP token (stored outside the repo) and write the local .cursor/mcp.json
	@./scripts/mcp-cursor.sh update

mcp-verify: ## Check .cursor/mcp.json and call tools/list on the MCP Server with the token
	@./scripts/mcp-cursor.sh verify

mcp-park: ## Remove the server from .cursor/mcp.json and delete the token file
	@./scripts/mcp-cursor.sh park

check: ## Syntax-check the Python handlers and btool-check the app in the container
	@python3 -m py_compile app/bin/*.py && echo "Python: OK"
	@docker exec -u splunk $(CONTAINER) /opt/splunk/bin/splunk btool check --app=$(APP_ID) && echo "btool: OK"

agent: ## Run the example agent (TASK="..." ; needs make mcp-token; AGENT_ARGS="--mode llm" etc.)
	@python3 examples/agent.py --insecure $(AGENT_ARGS) $(if $(TASK),"$(TASK)")

test: ## Offline unit tests of the search handler (no Splunk needed)
	@PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v

package: ## Build dist/splunk_code_mode.spl from app/
	@mkdir -p $(DIST)
	@stage="$$(mktemp -d)"; trap 'rm -rf "$$stage"' EXIT; \
	cp -R app "$$stage/$(APP_ID)"; \
	COPYFILE_DISABLE=1 tar -C "$$stage" -czf $(DIST)/$(APP_ID).spl \
		--exclude='local' --exclude='local.meta' --exclude='__pycache__' --exclude='*.pyc' --exclude='.DS_Store' \
		$(APP_ID)
	@echo "Built $(DIST)/$(APP_ID).spl"
