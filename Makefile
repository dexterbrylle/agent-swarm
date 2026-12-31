SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

UV ?= uv
# Parallel; capped because more workers slow the subprocess-heavy tests. Serial: make test PYTEST_FLAGS=-q
PYTEST_FLAGS ?= -q -n auto --maxprocesses=8
SKILL_NAME := agent-swarm-skill
SKILL_SRC := $(CURDIR)/skills/$(SKILL_NAME)
SKILL_DIRS := \
	$(HOME)/.claude/skills \
	$(HOME)/.codex/skills \
	$(HOME)/.gemini/config/skills \
	$(HOME)/.pi/agent/skills

.PHONY: help sync test test-v smoke build check-wheel check install install-skills uninstall-skills clean web-install web-build web-test web-e2e

help: ## Show available targets
	@awk 'BEGIN {FS = ":.*##"; printf "Usage: make <target>\n\nTargets:\n"} /^[a-zA-Z0-9_-]+:.*##/ {printf "  %-18s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

sync: ## Install development dependencies with uv
	$(UV) sync

test: ## Run the pytest suite in parallel (serial: PYTEST_FLAGS=-q)
	$(UV) run pytest $(PYTEST_FLAGS)

test-v: ## Run the pytest suite with verbose output
	$(UV) run pytest -v

smoke: ## Run CLI help and dry-run launcher checks
	$(UV) run asw --help >/dev/null
	$(UV) run agent-swarm --dry-run >/dev/null

build: ## Build wheel into dist/
	rm -rf dist
	$(UV) build --wheel

check-wheel: build ## Install the built wheel into an isolated temp venv and test entry points outside the repo
	@tmpdir="$$(mktemp -d)"; \
	trap 'rm -rf "$$tmpdir"' EXIT; \
	wheel="$$(ls -1 "$(CURDIR)"/dist/*.whl | head -n 1)"; \
	$(UV) venv --quiet "$$tmpdir/venv"; \
	$(UV) pip install --quiet --python "$$tmpdir/venv/bin/python" "$$wheel"; \
	(cd "$$tmpdir" && "$$tmpdir/venv/bin/asw" --help >/dev/null && "$$tmpdir/venv/bin/agent-swarm" --dry-run >/dev/null); \
	echo "Wheel entry-point check passed: $$wheel"

check: sync test smoke build ## Run sync, tests, CLI smoke checks, and package build

install: ## Install asw and agent-swarm globally in editable mode
	$(UV) tool install --editable . --force

install-skills: ## Symlink agent-swarm-skill into Claude, Codex, Antigravity, and Pi skill directories
	@for dir in $(SKILL_DIRS); do \
		mkdir -p "$$dir"; \
		ln -sfn "$(SKILL_SRC)" "$$dir/$(SKILL_NAME)"; \
		echo "Linked $$dir/$(SKILL_NAME) -> $(SKILL_SRC)"; \
	done

uninstall-skills: ## Remove agent-swarm-skill symlinks from agent CLI skill directories
	@for dir in $(SKILL_DIRS); do \
		if [ -L "$$dir/$(SKILL_NAME)" ]; then \
			rm -f "$$dir/$(SKILL_NAME)"; \
			echo "Removed $$dir/$(SKILL_NAME)"; \
		fi; \
	done

web-install: ## Install web dashboard dependencies from lockfile
	npm --prefix web ci

web-test: ## Typecheck and run Vitest for the web dashboard
	npm --prefix web run typecheck
	npm --prefix web run test

web-e2e: ## Smoke-test the built dashboard in Chromium (once: cd web && npx playwright install --no-shell chromium)
	npm --prefix web run e2e

web-build: ## Build the web dashboard assets into src/asw/data/web
	npm --prefix web run build

clean: ## Remove build, test, and Python cache artifacts
	rm -rf dist build .pytest_cache
	find src tests -type d -name "__pycache__" -prune -exec rm -rf {} +
	find src -type d -name "*.egg-info" -prune -exec rm -rf {} +
