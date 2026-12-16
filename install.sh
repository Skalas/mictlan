#!/usr/bin/env bash
# mictlan installer — engine + Dream skill, single-source for Claude Code and Codex.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLAUDE_CMDS="${CLAUDE_CMDS:-${HOME}/.claude/commands}"
CODEX_SKILLS="${CODEX_SKILLS:-${CODEX_HOME:-${HOME}/.codex}/skills}"

assert_link_destination() {
  local destination="$1"
  if [[ -e "$destination" && ! -L "$destination" ]]; then
    echo "!! refusing to replace non-symlink: ${destination}" >&2
    exit 1
  fi
}

link_skill() {
  local source="$1"
  local destination="$2"

  rm -f "$destination"
  ln -s "$source" "$destination"
}

echo "==> mictlan install from ${ROOT}"

# 1. Python engine (uv)
if command -v uv >/dev/null 2>&1; then
  ( cd "$ROOT" && uv sync )
else
  echo "!! uv not found — install uv first (https://docs.astral.sh/uv/)"; exit 1
fi

# 2. Dream skill -> both harnesses (symlinks keep the repo as source of truth)
mkdir -p "$CLAUDE_CMDS" "$CODEX_SKILLS"
assert_link_destination "${CLAUDE_CMDS}/dream.md"
assert_link_destination "${CODEX_SKILLS}/dream"
link_skill "${ROOT}/skills/dream/SKILL.md" "${CLAUDE_CMDS}/dream.md"
link_skill "${ROOT}/skills/dream" "${CODEX_SKILLS}/dream"
echo "==> linked Claude /dream -> ${ROOT}/skills/dream/SKILL.md"
echo "==> linked Codex \$dream -> ${ROOT}/skills/dream"

echo "==> Claude Code ready — type /dream."
echo "==> Codex ready in new sessions — invoke \$dream or ask to run the dream cycle."
echo "    Mac Mini (Hermes): run 'make install-hermes' on the mini."
