"""T3: ChatGPT conversation branch reconstruction."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mictlan.stagers.chatgpt_contract import ChatGPTSchemaError
from mictlan.stagers.chatgpt_web import parse_conversation, walk_active_branch

FIXTURE = Path(__file__).parent / "fixtures" / "chatgpt" / "conversation_branch.json"
HIDDEN_FIXTURE = Path(__file__).parent / "fixtures" / "chatgpt" / "conversation_hidden.json"


def _load() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_walk_active_branch_follows_current_node():
    conv = _load()
    path = walk_active_branch(conv)
    assert path == [
        "root",
        "user-a-edited",
        "assistant-b",
        "user-b",
        "assistant-c",
        "user-c",
        "assistant-d",
    ]


def test_execution_output_and_browsing_excluded_from_transcript():
    from mictlan.stagers.chatgpt_web import flatten_message_text

    for ctype in ("execution_output", "tether_browsing_display"):
        text, unsupported = flatten_message_text(
            {"content_type": ctype, "parts": ["raw tool output that must not land in transcript"]},
        )
        assert text == ""
        assert ctype in unsupported
        assert "raw tool output" not in unsupported


def test_parse_orders_visible_messages_and_metadata():
    unit = parse_conversation(_load())
    assert unit is not None
    assert unit["source"] == "chatgpt-web"
    assert unit["source_id"] == "conv-redact-1111-2222-3333-444455556666"
    roles = [t["role"] for t in unit["turns"]]
    assert roles == ["user", "assistant", "user", "assistant", "user", "assistant"]
    assert unit["turns"][0]["content"].startswith("How do we ingest ChatGPT")
    assert "inactive regenerated answer" not in json.dumps(unit)
    assert "unsupported_content_types" in unit
    assert "image_asset_pointer" in unit["unsupported_content_types"]
    assert "thoughts" not in unit.get("unsupported_content_types", [])


def test_parse_excludes_hidden_and_non_visible_recipient_messages():
    conv = json.loads(HIDDEN_FIXTURE.read_text(encoding="utf-8"))
    unit = parse_conversation(conv)
    assert unit is not None
    blob = json.dumps(unit)
    assert "hidden tool plumbing" not in blob
    assert unit.get("hidden_message_counts", {}).get("visually_hidden", 0) >= 1
    assert unit.get("hidden_message_counts", {}).get("non_visible_recipient", 0) >= 1


def test_walk_active_branch_detects_parent_cycle():
    conv = {
        "current_node": "a",
        "mapping": {
            "a": {"parent": "b", "message": None},
            "b": {"parent": "a", "message": None},
        },
    }
    with pytest.raises(ChatGPTSchemaError, match="parent cycle"):
        walk_active_branch(conv)


def test_walk_active_branch_detects_child_cycle():
    conv = {
        "mapping": {
            "root": {"parent": None, "children": ["a"], "message": None},
            "a": {"parent": "root", "children": ["b"], "message": None},
            "b": {"parent": "a", "children": ["a"], "message": None},
        },
    }
    with pytest.raises(ChatGPTSchemaError, match="child cycle"):
        walk_active_branch(conv)
