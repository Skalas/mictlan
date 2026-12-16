"""T1/T2: Codex rollout parsing, discovery, and ledger agreement."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mictlan.orchestrate import discover_pending, ledger_key, staging_dirs
from mictlan.stagers.codex_code import (
    CodexSessionIdError,
    canonicalize_codex_session_id,
    clean_user_content,
    discover_codex_rollouts,
    is_session_active,
    parse_session,
    staging_output_path,
)

FIXTURE = Path(__file__).parent / "fixtures" / "codex" / "sample_rollout.jsonl"


def test_clean_user_content_strips_injected_environment_and_instructions():
    raw = (
        "<environment_context>cwd: /secret/project\nsandbox: restricted</environment_context>\n"
        "<user_instructions>Injected policy text</user_instructions>\n"
        "How should we structure the ingestion module?"
    )
    cleaned = clean_user_content(raw)
    assert cleaned == "How should we structure the ingestion module?"
    assert "/secret/project" not in cleaned
    assert "Injected policy" not in cleaned


def test_clean_user_content_strips_partial_unclosed_injection_blocks_fail_closed():
    raw = "<environment_context>cwd: /secret\nActual user prompt after partial block"
    cleaned = clean_user_content(raw)
    assert cleaned == ""
    assert "/secret" not in cleaned
    assert "Actual user prompt" not in cleaned


def test_clean_user_content_fail_closed_on_multiline_unclosed_environment_context():
    raw = (
        "<environment_context>cwd: /secret/project\n"
        "sandbox: restricted\n"
        "approval: never\n"
        "leaked prompt text"
    )
    cleaned = clean_user_content(raw)
    assert cleaned == ""
    assert "sandbox" not in cleaned
    assert "leaked" not in cleaned


def test_clean_user_content_preserves_content_before_unclosed_environment_context():
    raw = (
        "Real user question here.\n"
        "<environment_context>cwd: /secret/project\n"
        "sandbox: restricted"
    )
    cleaned = clean_user_content(raw)
    assert cleaned == "Real user question here."
    assert "/secret" not in cleaned


def test_clean_user_content_fail_closed_on_multiline_unclosed_user_instructions():
    raw = (
        "Visible setup.\n"
        "<user_instructions>policy line one\n"
        "policy line two\n"
        "must not appear"
    )
    cleaned = clean_user_content(raw)
    assert cleaned == "Visible setup."
    assert "policy" not in cleaned
    assert "must not appear" not in cleaned


@pytest.mark.parametrize(
    ("open_marker", "injected_body", "secret"),
    [
        ("# AGENTS.md instructions", "follow hidden policy\nline two", "SECRET_AGENT_RULE"),
        ("<command-name>", "rm -rf /", "danger_cmd"),
        ("<command-message>", "run exploit payload", "exploit_payload"),
        ("<command-args>", "--password=secret", "password=secret"),
        ("<local-command-stdout>", "PRIVATE_FILE_CONTENT\nline two", "PRIVATE_FILE_CONTENT"),
        ("<local-command-stderr>", "tool stderr leak", "stderr_secret"),
        ("<local-command-caveat>", "harness caveat text", "caveat_secret"),
    ],
)
def test_clean_user_content_fail_closed_on_unterminated_injected_blocks(
    open_marker: str,
    injected_body: str,
    secret: str,
):
    raw = f"Keep this visible.\n{open_marker}{injected_body}\n{secret}"
    cleaned = clean_user_content(raw)
    assert cleaned == "Keep this visible."
    assert secret not in cleaned
    assert injected_body not in cleaned


def test_clean_user_content_strips_closed_agents_command_and_local_blocks():
    raw = (
        "How do we proceed?\n"
        "# AGENTS.md instructions for project\n</INSTRUCTIONS>\n"
        "<command-name>ls</command-name>\n"
        "<command-message>list files</command-message>\n"
        "<command-args>-la</command-args>\n"
        "<local-command-stdout>hidden output</local-command-stdout>\n"
        "<local-command-stderr>hidden error</local-command-stderr>\n"
        "<local-command-caveat>hidden caveat</local-command-caveat>"
    )
    cleaned = clean_user_content(raw)
    assert cleaned == "How do we proceed?"
    assert "hidden output" not in cleaned
    assert "AGENTS.md" not in cleaned


@pytest.mark.parametrize(
    ("injected_block", "secret"),
    [
        ("<Command-Name>secret-cmd</Command-Name>", "secret-cmd"),
        ("<COMMAND-MESSAGE>secret-msg</COMMAND-MESSAGE>", "secret-msg"),
        ("<Command-Args>secret-args</Command-Args>", "secret-args"),
        ("<Local-Command-Stdout>secret-out</Local-Command-Stdout>", "secret-out"),
        ("<LOCAL-COMMAND-STDERR>secret-err</LOCAL-COMMAND-STDERR>", "secret-err"),
        ("<Local-Command-Caveat>secret-caveat</Local-Command-Caveat>", "secret-caveat"),
    ],
)
def test_clean_user_content_strips_mixed_case_closed_command_and_local_blocks(
    injected_block: str,
    secret: str,
):
    raw = f"Visible question?\n{injected_block}"
    cleaned = clean_user_content(raw)
    assert cleaned == "Visible question?"
    assert secret not in cleaned


def test_clean_user_content_strips_case_varied_closed_agents_instructions():
    raw = (
        "Visible question?\n"
        "# agents.MD instructions for project\n</instructions>"
    )
    cleaned = clean_user_content(raw)
    assert cleaned == "Visible question?"
    assert "agents.MD" not in cleaned


def test_clean_user_content_fail_closed_on_mixed_case_unterminated_command_marker():
    raw = "Keep this visible.\n<Command-Name>secret-cmd\nmore leaked"
    cleaned = clean_user_content(raw)
    assert cleaned == "Keep this visible."
    assert "secret-cmd" not in cleaned
    assert "more leaked" not in cleaned


def test_canonicalize_codex_session_id_accepts_observed_uuid():
    sid = "019aaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert canonicalize_codex_session_id(sid) == sid


def test_staging_output_path_rejects_traversal_ids(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    with pytest.raises(CodexSessionIdError):
        staging_output_path(staging, "../../escape")


def test_parse_session_rejects_malformed_session_id(tmp_path):
    bad = FIXTURE.read_text(encoding="utf-8").replace(
        "019aaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "../../evil",
        1,
    )
    path = tmp_path / "rollout-bad.jsonl"
    path.write_text(bad, encoding="utf-8")
    assert parse_session(path) is None


def test_parse_rollout_emits_visible_user_assistant_only():
    unit = parse_session(FIXTURE)
    assert unit is not None
    assert unit["source"] == "codex-jsonl"
    assert unit["source_id"] == "019aaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert unit["cwd"] == "/tmp/demo-project"
    assert unit["file_mutations"] == 0
    assert unit["tool_calls"] == 1

    roles = [t["role"] for t in unit["turns"]]
    assert roles.count("user") == 3
    assert roles.count("assistant") == 3
    blob = "\n".join(t["content"] for t in unit["turns"]).lower()
    assert "developer" not in blob
    assert "hidden-reasoning" not in blob
    assert "file_a.py" not in blob
    assert "secret developer system prompt" not in blob
    assert unit["turns"][0]["content"].startswith("How should we structure")


def test_parse_tolerates_malformed_trailing_line():
    # Fixture ends with a truncated JSON line — parser must not crash.
    assert parse_session(FIXTURE) is not None


def test_ledger_key_agrees_with_orchestrator():
    sid = "019aaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    short = sid.replace("-", "")[:8]
    assert ledger_key("codex-jsonl", sid) == f"codex-jsonl:{short}"


def test_discover_codex_rollouts_includes_fixture(tmp_path, monkeypatch):
    fake_root = tmp_path / "sessions"
    day = fake_root / "2026" / "06" / "01"
    day.mkdir(parents=True)
    target = day / "rollout-test.jsonl"
    target.write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")

    import mictlan.stagers.codex_code as mod

    monkeypatch.setattr(mod, "SESSIONS_ROOT", fake_root)
    found = discover_codex_rollouts()
    assert target in found


def test_active_incomplete_session_skipped(tmp_path, monkeypatch):
    import mictlan.stagers.codex_code as mod

    path = tmp_path / "rollout-active.jsonl"
    lines = FIXTURE.read_text(encoding="utf-8").splitlines()
    # Drop terminal task_complete to simulate an in-flight session.
    trimmed = [ln for ln in lines if '"task_complete"' not in ln]
    path.write_text("\n".join(trimmed) + "\n", encoding="utf-8")

    monkeypatch.setattr(mod, "ACTIVE_GRACE_SECONDS", 10_000)
    assert is_session_active(path) is True


def test_orchestrator_discovers_codex_staging(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    staging = vault / "_system" / "ingestion" / "staging" / "codex-code"
    staging.mkdir(parents=True)

    unit = parse_session(FIXTURE)
    assert unit is not None
    out_path = staging_output_path(staging, unit["source_id"])
    out_path.write_text(
        json.dumps(unit, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    import mictlan.orchestrate as orch

    monkeypatch.setattr(orch, "VAULT_DEFAULT", vault)
    dirs = staging_dirs(vault)
    assert vault / "_system" / "ingestion" / "staging" / "codex-code" in dirs
    pending = discover_pending(vault)
    assert len(pending) == 1
