VAULT          ?= $(HOME)/Documents/Obsidian Vault
MINI           ?= macmini
CLAUDE_CMDS    ?= $(HOME)/.claude/commands
CODEX_HOME     ?= $(HOME)/.codex
CODEX_SKILLS   ?= $(CODEX_HOME)/skills
HERMES_SCRIPTS ?= $(HOME)/.hermes/scripts
REPO_PATH      ?= $(HOME)/github/skalas/mictlan

.PHONY: help install install-hermes link-skill deploy-mini test check compile-check graph-viz

help:
	@echo "mictlan — install targets:"
	@echo "  make install           Laptop: uv sync + link Dream for Claude Code and Codex"
	@echo "  make install-hermes    Hermes (Mac Mini): uv sync + symlink dream_cycle.py"
	@echo "  make deploy-mini       ssh the mini, git pull, reinstall Hermes there"
	@echo "  make graph-viz         export + serve the WebGL vault graph viewer"
	@echo "  make test / make check"

# Laptop: engine + the Dream skill for Claude Code and Codex.
install:
	uv sync
	$(MAKE) link-skill

# Single source for Dream: both harnesses point at the repo, not copies.
link-skill:
	mkdir -p "$(CLAUDE_CMDS)" "$(CODEX_SKILLS)"
	@if [ -e "$(CLAUDE_CMDS)/dream.md" ] && [ ! -L "$(CLAUDE_CMDS)/dream.md" ]; then \
		echo "refusing to replace non-symlink: $(CLAUDE_CMDS)/dream.md" >&2; exit 1; \
	fi
	@if [ -e "$(CODEX_SKILLS)/dream" ] && [ ! -L "$(CODEX_SKILLS)/dream" ]; then \
		echo "refusing to replace non-symlink: $(CODEX_SKILLS)/dream" >&2; exit 1; \
	fi
	rm -f "$(CLAUDE_CMDS)/dream.md" "$(CODEX_SKILLS)/dream"
	ln -s "$(CURDIR)/skills/dream/SKILL.md" "$(CLAUDE_CMDS)/dream.md"
	ln -s "$(CURDIR)/skills/dream" "$(CODEX_SKILLS)/dream"
	@echo "linked Claude /dream -> $(CURDIR)/skills/dream/SKILL.md"
	@echo "linked Codex \$$dream -> $(CURDIR)/skills/dream"

# Hermes (Mac Mini): the adapter imports `mictlan`, so the package MUST be installed here.
install-hermes:
	uv sync
	mkdir -p "$(HERMES_SCRIPTS)"
	ln -sf "$(CURDIR)/adapters/hermes/dream_cycle.py" "$(HERMES_SCRIPTS)/dream_cycle.py"
	@echo "linked dream_cycle.py -> $(CURDIR)/adapters/hermes/dream_cycle.py"
	@echo "run via: uv run --project $(CURDIR) python $(HERMES_SCRIPTS)/dream_cycle.py [YYYY-MM-DD]"

# From the laptop: fast-forward the mini's clone and reinstall Hermes on it.
deploy-mini:
	ssh $(MINI) 'cd $(REPO_PATH) && git pull --ff-only && make install-hermes'
	@echo "mini updated + Hermes reinstalled"

test:
	uv run --extra dev pytest -q

graph-viz:
	uv run python -m mictlan.graph_viz --vault "$(VAULT)" --serve --open

# The real gate — same three checks CI runs.
check:
	uv run --extra dev ruff check .
	uv run --extra dev mypy .
	uv run --extra dev pytest -q

# Syntax-only smoke pass (no deps needed); NOT a quality gate.
compile-check:
	python3 -m py_compile mictlan/*.py mictlan/stagers/*.py adapters/hermes/*.py
