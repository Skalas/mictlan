"""T4/T5: ChatGPT collector auth, schema drift, and retry behavior."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from mictlan.stagers.chatgpt_contract import ChatGPTSchemaError
from mictlan.stagers.fetch_chatgpt_web import (
    WebAPIError,
    _request_with_retry,
    resolve_browser_profile,
    verify_auth,
)
from mictlan.stagers import fetch_chatgpt_web as mod


def test_verify_auth_fails_closed_on_401():
    client = MagicMock()
    client.get.return_value = mod._Response(401, False, "http://x", None)
    with pytest.raises(WebAPIError) as exc:
        verify_auth(client)
    assert exc.value.auth_failure is True


def test_verify_auth_schema_drift():
    client = MagicMock()
    client.get.return_value = mod._Response(200, True, "http://x", {"unexpected": True})
    with pytest.raises(WebAPIError) as exc:
        verify_auth(client)
    assert "schema drift" in str(exc.value)


def test_request_with_retry_on_429_then_success():
    client = MagicMock()
    bad = mod._Response(429, False, "http://x", None)
    good = mod._Response(200, True, "http://x", {"items": []})
    client.get.side_effect = [bad, good]

    with patch.object(mod.time, "sleep"):
        payload = _request_with_retry(
            client,
            "/conversations?offset=0&limit=1",
            schema=mod.CONVERSATION_LIST_SCHEMA,
            endpoint_name="conversations_list",
        )
    assert payload == {"items": []}


def test_request_with_retry_auth_does_not_retry():
    client = MagicMock()
    client.get.return_value = mod._Response(403, False, "http://x", None)
    with pytest.raises(WebAPIError) as exc:
        _request_with_retry(
            client,
            "/conversations?offset=0&limit=1",
            schema=mod.CONVERSATION_LIST_SCHEMA,
            endpoint_name="conversations_list",
        )
    assert exc.value.status_code == 403
    assert exc.value.auth_failure is True
    assert client.get.call_count == 1


def test_schema_error_message_has_no_conversation_body():
    err = ChatGPTSchemaError("conversation_detail", "missing mapping")
    assert "mapping" in err.detail
    assert "secret" not in err.detail.lower()


def test_browser_profile_lives_under_state_root(tmp_path, monkeypatch):
    monkeypatch.setenv("MICTLAN_STATE", str(tmp_path / "mictlan-state"))
    profile = resolve_browser_profile()
    assert profile.name == mod.PROFILE_DIRNAME
    assert profile.parent == tmp_path / "mictlan-state"
