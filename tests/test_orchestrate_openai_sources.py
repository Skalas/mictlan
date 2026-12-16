"""T6: Pipeline integration for OpenAI sources."""

from __future__ import annotations

import json

from mictlan.orchestrate import discover_pending, ledger_key, staging_dirs


def test_staging_dirs_include_openai_sources(tmp_path):
    vault = tmp_path / "vault"
    dirs = {d.name for d in staging_dirs(vault)}
    assert "codex-code" in dirs
    assert "chatgpt-web" in dirs
    assert "claude-code" in dirs


def test_chatgpt_pending_discovered(tmp_path):
    vault = tmp_path / "vault"
    staging = vault / "_system" / "ingestion" / "staging" / "chatgpt-web"
    staging.mkdir(parents=True)
    unit = {
        "source": "chatgpt-web",
        "source_id": "conv-redact-1111-2222-3333-444455556666",
        "title": "t",
        "turns": [{"role": "user", "content": "hello"}],
    }
    (staging / "conv.json").write_text(json.dumps(unit), encoding="utf-8")
    pending = discover_pending(vault)
    assert len(pending) == 1
    assert ledger_key(unit["source"], unit["source_id"]).startswith("chatgpt-web:")
