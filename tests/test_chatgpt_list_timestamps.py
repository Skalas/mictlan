"""Regression tests for ChatGPT list timestamp parsing and --since filtering."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from mictlan.stagers.chatgpt_contract import (
    CONVERSATION_LIST_SCHEMA,
    format_conversation_list_timestamp,
    parse_conversation_list_timestamp,
    validate_payload,
)
from mictlan.stagers.fetch_chatgpt_web import list_conversations
from mictlan.stagers import fetch_chatgpt_web as mod


def test_list_schema_accepts_iso_and_epoch_timestamps():
    payload = {
        "items": [
            {
                "id": "conv-redact-1111-2222-3333-444455556666",
                "update_time": "2024-06-15T10:30:00Z",
                "create_time": 1717200000.0,
            }
        ],
        "total": 1,
        "limit": 28,
        "offset": 0,
    }
    validate_payload("conversations_list", CONVERSATION_LIST_SCHEMA, payload)


def test_parse_conversation_list_timestamp_iso_z():
    parsed = parse_conversation_list_timestamp("2024-06-15T10:30:00Z")
    assert parsed == datetime(2024, 6, 15, 10, 30, 0)


def test_parse_conversation_list_timestamp_iso_with_offset():
    parsed = parse_conversation_list_timestamp("2024-06-15T05:30:00-05:00")
    assert parsed == datetime(2024, 6, 15, 10, 30, 0)


def test_parse_conversation_list_timestamp_epoch():
    parsed = parse_conversation_list_timestamp(1717200000.0)
    assert parsed == datetime(2024, 6, 1, 0, 0, 0)


@pytest.mark.parametrize("raw", [None, "", "not-a-timestamp", {"bad": True}])
def test_parse_conversation_list_timestamp_invalid_returns_none(raw):
    assert parse_conversation_list_timestamp(raw) is None


def test_format_conversation_list_timestamp_from_iso_and_epoch():
    assert format_conversation_list_timestamp("2024-06-15T10:30:00Z") == "2024-06-15"
    assert format_conversation_list_timestamp(1717200000.0) == "2024-06-01"
    assert format_conversation_list_timestamp(None) == ""


def test_since_cutoff_datetime_matches_naive_parsed_timestamps():
    cutoff = mod.since_cutoff_datetime("2024-06-01")
    assert cutoff.tzinfo is None
    newer = parse_conversation_list_timestamp("2024-06-15T12:00:00Z")
    older = parse_conversation_list_timestamp("2024-05-01T00:00:00Z")
    assert newer is not None and older is not None
    assert newer >= cutoff
    assert older < cutoff


def test_list_conversations_since_filters_iso_timestamps():
    newer = {
        "id": "bbbb2222-3333-4444-5555-666677778888",
        "update_time": "2024-06-15T12:00:00Z",
    }
    older = {
        "id": "aaaa1111-2222-3333-4444-555566667777",
        "update_time": "2024-05-01T00:00:00Z",
    }
    client = MagicMock()

    with patch.object(mod, "_request_with_retry", return_value={"items": [newer, older]}):
        result = list_conversations(client, since="2024-06-01")

    assert [item["id"] for item in result] == [newer["id"]]


def test_ts_from_summary_prefers_update_time_iso():
    item = {
        "update_time": "2024-06-15T10:30:00Z",
        "create_time": "2024-01-01T00:00:00Z",
    }
    assert mod._ts_from_summary(item) == datetime(2024, 6, 15, 10, 30, 0)
