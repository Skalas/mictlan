"""Regression tests for ChatGPT contract safety."""

from __future__ import annotations

import pytest

from jsonschema import ValidationError

from mictlan.stagers.chatgpt_contract import (
    ChatGPTSchemaError,
    CONVERSATION_LIST_SCHEMA,
    canonicalize_conversation_id,
    safe_validation_detail,
    validate_payload,
)


def test_canonicalize_rejects_path_traversal():
    with pytest.raises(ChatGPTSchemaError, match="path separators"):
        canonicalize_conversation_id("../../etc/passwd")
    with pytest.raises(ChatGPTSchemaError, match="path separators"):
        canonicalize_conversation_id("foo/bar")


def test_canonicalize_accepts_uuid_like_ids():
    cid = "conv-redact-1111-2222-3333-444455556666"
    assert canonicalize_conversation_id(cid) == cid


def test_validate_payload_detail_omits_instance_values():
    secret = "TOP-SECRET-CONVERSATION-TEXT"
    with pytest.raises(ChatGPTSchemaError) as exc:
        validate_payload("conversations_list", CONVERSATION_LIST_SCHEMA, secret)
    assert secret not in str(exc.value)
    assert secret not in exc.value.detail
    assert "validator=" in exc.value.detail


def test_safe_validation_detail_uses_schema_fields_only():
    err = ValidationError("leaked instance value should not appear here")
    err.validator = "type"
    err.validator_value = str
    err.schema_path = ["items", "items", "id"]
    err.path = ["items", 0, "id"]
    detail = safe_validation_detail(err)
    assert "leaked instance value" not in detail
    assert "validator='type'" in detail
