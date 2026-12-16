"""Regression tests for interactive ChatGPT login authentication polling."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from mictlan.stagers.chatgpt_contract import format_list_path
from mictlan.stagers.fetch_chatgpt_web import (
    LoginProbeError,
    LoginTimeoutError,
    playwright_login,
    prepare_browser_profile_dirs,
)
from mictlan.stagers import fetch_chatgpt_web as mod


def _list_payload() -> dict:
    return {"items": [{"id": "conv-redact-1111-2222-3333-444455556666"}]}


def _api_response(status: int, payload: object | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status = status
    resp.ok = 200 <= status < 300
    if payload is None:
        resp.json.side_effect = ValueError("no json")
    else:
        resp.json.return_value = payload
    return resp


def _ui_request() -> MagicMock:
    request = MagicMock()
    request.url = f"{mod.API_BASE}{format_list_path(0, 28)}"
    request.headers = {
        "authorization": "Bearer SECRET-TOKEN-VALUE",
        "chatgpt-account-id": "acct-secret-123",
    }
    return request


def test_playwright_login_waits_for_ui_headers_then_valid_replay(tmp_path):
    state_root = tmp_path / "state"
    profile = prepare_browser_profile_dirs(state_root)

    context = MagicMock()
    page = MagicMock()
    context.pages = [page]

    def request_get(url, *, headers=None):
        if headers:
            return _api_response(200, _list_payload())
        return _api_response(200, {"items": []})

    context.request.get.side_effect = request_get

    pw = MagicMock()
    pw.chromium.launch_persistent_context.return_value = context

    with patch("playwright.sync_api.sync_playwright") as sp:
        sp.return_value.__enter__.return_value = pw

        def fake_wait(context_arg, page_arg, *, auth_headers, capture_ready, **kwargs):
            auth_headers.update(
                {
                    "authorization": "Bearer SECRET-TOKEN-VALUE",
                    "chatgpt-account-id": "acct-secret-123",
                }
            )
            capture_ready.set()
            mod._probe_login_with_headers(context_arg, auth_headers)

        with patch.object(mod, "wait_for_login_authentication", side_effect=fake_wait):
            result = playwright_login(profile_dir=profile)

    assert result == profile
    page.goto.assert_called_once_with(mod.BASE_URL)
    context.close.assert_called_once()


def test_playwright_login_timeout_keeps_browser_open_until_deadline(tmp_path):
    state_root = tmp_path / "state"
    profile = prepare_browser_profile_dirs(state_root)

    context = MagicMock()
    page = MagicMock()
    context.pages = [page]

    pw = MagicMock()
    pw.chromium.launch_persistent_context.return_value = context

    clock = [0.0]

    def mono() -> float:
        return clock[0]

    def advance(_page, delay: float) -> None:
        clock[0] += delay

    with patch("playwright.sync_api.sync_playwright") as sp:
        sp.return_value.__enter__.return_value = pw
        with patch.object(mod, "LOGIN_TIMEOUT_SEC", 10):
            with patch.object(mod, "_playwright_pump", advance):
                with patch.object(mod.time, "monotonic", mono):
                    with pytest.raises(LoginTimeoutError):
                        playwright_login(profile_dir=profile)

    context.close.assert_called_once()


def test_playwright_login_schema_drift_fails_without_secret_leak(tmp_path):
    state_root = tmp_path / "state"
    profile = prepare_browser_profile_dirs(state_root)
    secret = "TOP-SECRET-CONVERSATION-TEXT"

    context = MagicMock()
    page = MagicMock()
    context.pages = [page]
    context.request.get.return_value = _api_response(200, {"unexpected": secret})

    pw = MagicMock()
    pw.chromium.launch_persistent_context.return_value = context

    with patch("playwright.sync_api.sync_playwright") as sp:
        sp.return_value.__enter__.return_value = pw

        def fake_wait(context_arg, page_arg, *, auth_headers, capture_ready, **kwargs):
            auth_headers.update(
                {
                    "authorization": "Bearer SECRET-TOKEN-VALUE",
                    "chatgpt-account-id": "acct-secret-123",
                }
            )
            capture_ready.set()
            mod._probe_login_with_headers(context_arg, auth_headers)

        with patch.object(mod, "wait_for_login_authentication", side_effect=fake_wait):
            with pytest.raises(LoginProbeError) as exc:
                playwright_login(profile_dir=profile)

    assert secret not in str(exc.value)
