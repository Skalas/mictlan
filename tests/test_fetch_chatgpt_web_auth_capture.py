"""Regression tests for ChatGPT auth: session-derived headers and UI capture (--login)."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import pytest

from mictlan.stagers.chatgpt_contract import format_list_path
from mictlan.stagers.fetch_chatgpt_web import (
    AUTH_SESSION_URL,
    LoginProbeError,
    LoginTimeoutError,
    SessionAuthError,
    WebClient,
    _api_request_headers,
    _attach_ui_auth_listener,
    _auth_headers_from_session,
    _derive_auth_headers_from_session,
    _extract_ui_auth_headers,
    _is_main_conversations_list_url,
    _probe_login_with_headers,
    wait_for_login_authentication,
)
from mictlan.stagers import fetch_chatgpt_web as mod


def _list_payload() -> dict:
    return {"items": [{"id": "conv-redact-1111-2222-3333-444455556666"}]}


def _session_payload(
    *,
    access_token: object | None = "SECRET-ACCESS-TOKEN",
    account: object | None = None,
    account_id: object | None = "acct-secret-123",
) -> dict:
    if account is None:
        account = {
            "id": account_id,
            "name": "user@example.com",
            "email": "user@example.com",
        }
    return {
        "accessToken": access_token,
        "account": account,
        "sessionToken": "TOP-SECRET-SESSION",
        "user": {"email": "user@example.com", "name": "Secret User"},
    }


def _api_response(status: int, payload: object | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status = status
    resp.ok = 200 <= status < 300
    if payload is None:
        resp.json.side_effect = ValueError("no json")
    else:
        resp.json.return_value = payload
    return resp


def _ui_request(
    *,
    auth: str = "Bearer SECRET-TOKEN-VALUE",
    account_id: str = "acct-secret-123",
    url: str | None = None,
) -> MagicMock:
    request = MagicMock()
    request.url = url or (
        f"{mod.API_BASE}/backend-api/conversations"
        f"?offset=0&limit=28&order=updated&is_archived=false&is_starred=false"
    )
    request.headers = {
        "authorization": auth,
        "chatgpt-account-id": account_id,
        "cookie": "session=also-secret",
    }
    return request


def test_auth_headers_from_session_builds_allowlisted_headers():
    headers = _auth_headers_from_session(_session_payload())
    assert headers == {
        "authorization": "Bearer SECRET-ACCESS-TOKEN",
        "chatgpt-account-id": "acct-secret-123",
    }


_SECRET = "ULTRA-SECRET-VALUE-999"


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ([], "not an object"),
        ({"account": {"id": "x"}, "sessionToken": _SECRET}, "missing accessToken"),
        ({"accessToken": "", "account": {"id": "x"}}, "missing accessToken"),
        ({"accessToken": 123, "account": {"id": "x"}}, "missing accessToken"),
        ({"accessToken": _SECRET}, "missing account object"),
        (
            {"accessToken": "tok", "account": "bad", "user": {"email": "leak@example.com"}},
            "missing account object",
        ),
        ({"accessToken": "tok", "account": {"name": "leak"}}, "missing account id"),
        ({"accessToken": "tok", "account": {"id": ""}}, "missing account id"),
        ({"accessToken": "tok", "account": {"id": 123}}, "missing account id"),
    ],
)
def test_auth_headers_from_session_fail_closed_without_secrets(payload: object, match: str):
    with pytest.raises(SessionAuthError, match=match) as exc:
        _auth_headers_from_session(payload)
    err = str(exc.value)
    assert _SECRET not in err
    assert "sessionToken" not in err
    assert "leak@example.com" not in err


@pytest.mark.parametrize(
    ("setup", "match"),
    [
        ("transport", "transport error"),
        ("401", "HTTP 401"),
        ("403", "HTTP 403"),
        ("500", "HTTP 500"),
        ("bad_json", "not JSON"),
    ],
)
def test_derive_auth_headers_from_session_fail_closed(setup: str, match: str):
    context = MagicMock()
    secret_body = "LEAKED-SESSION-BODY"
    if setup == "transport":
        context.request.get.side_effect = RuntimeError(secret_body)
    elif setup == "bad_json":
        resp = _api_response(200, None)
        resp.json.side_effect = ValueError(secret_body)
        context.request.get.return_value = resp
    else:
        status = int(setup)
        context.request.get.return_value = _api_response(status, {"accessToken": secret_body})

    with pytest.raises(SessionAuthError, match=match) as exc:
        _derive_auth_headers_from_session(context)
    err = str(exc.value)
    assert secret_body not in err
    assert "accessToken" not in err
    context.request.get.assert_called_once_with(AUTH_SESSION_URL)


def test_derive_auth_headers_from_session_success():
    context = MagicMock()
    context.request.get.return_value = _api_response(200, _session_payload())
    headers = _derive_auth_headers_from_session(context)
    assert headers["authorization"] == "Bearer SECRET-ACCESS-TOKEN"
    assert headers["chatgpt-account-id"] == "acct-secret-123"


def test_webclient_launches_headless_derives_session_headers_without_navigation(tmp_path):
    state_root = tmp_path / "state"
    profile = mod.prepare_browser_profile_dirs(state_root)

    mock_context = MagicMock()
    mock_context.pages = []
    mock_pw = MagicMock()
    mock_pw.start.return_value.chromium.launch_persistent_context.return_value = mock_context

    def request_get(url, **kwargs):
        if url == AUTH_SESSION_URL:
            return _api_response(200, _session_payload())
        return _api_response(200, _list_payload())

    mock_context.request.get.side_effect = request_get

    with patch("playwright.sync_api.sync_playwright", return_value=mock_pw):
        client = WebClient(profile_dir=profile)
        try:
            launch_kwargs = mock_pw.start.return_value.chromium.launch_persistent_context.call_args.kwargs
            assert launch_kwargs["headless"] is True
            mock_context.on.assert_not_called()
            session_calls = [
                c for c in mock_context.request.get.call_args_list if c.args[0] == AUTH_SESSION_URL
            ]
            assert len(session_calls) == 1
            client.get(format_list_path(0, 1))
            api_calls = [
                c for c in mock_context.request.get.call_args_list if c.args[0] != AUTH_SESSION_URL
            ]
            assert api_calls[0].kwargs["headers"] == {
                "authorization": "Bearer SECRET-ACCESS-TOKEN",
                "chatgpt-account-id": "acct-secret-123",
            }
        finally:
            client.close()
            assert client._auth_headers == {}


def test_webclient_session_auth_failure_closes_and_clears_headers(tmp_path):
    state_root = tmp_path / "state"
    profile = mod.prepare_browser_profile_dirs(state_root)
    mock_context = MagicMock()
    mock_driver = MagicMock()
    mock_pw = MagicMock()
    mock_pw.start.return_value = mock_driver
    mock_driver.chromium.launch_persistent_context.return_value = mock_context
    mock_context.request.get.side_effect = RuntimeError("network down")

    with patch("playwright.sync_api.sync_playwright", return_value=mock_pw):
        with pytest.raises(SessionAuthError, match="transport error"):
            WebClient(profile_dir=profile)
    mock_context.close.assert_called_once()
    mock_driver.stop.assert_called_once()


def test_webclient_launch_failure_stops_driver_without_session_derivation(tmp_path):
    state_root = tmp_path / "state"
    profile = mod.prepare_browser_profile_dirs(state_root)
    mock_driver = MagicMock()
    mock_pw = MagicMock()
    mock_pw.start.return_value = mock_driver
    mock_driver.chromium.launch_persistent_context.side_effect = RuntimeError("launch failed")

    with patch("playwright.sync_api.sync_playwright", return_value=mock_pw):
        with patch.object(mod, "_derive_auth_headers_from_session") as mock_derive:
            with pytest.raises(RuntimeError, match="launch failed"):
                WebClient(profile_dir=profile)
            mock_derive.assert_not_called()
    mock_driver.stop.assert_called_once()


def test_format_list_path_matches_live_ui_query():
    path = format_list_path(0, 28)
    assert path.startswith("/conversations?")
    assert "offset=0" in path
    assert "limit=28" in path
    assert "order=updated" in path
    assert "is_archived=false" in path
    assert "is_starred=false" in path
    assert format_list_path(28, 28).startswith("/conversations?offset=28")


def test_extract_ui_auth_headers_allowlists_only_required_keys():
    captured = _extract_ui_auth_headers(_ui_request().headers)
    assert captured == {
        "authorization": "Bearer SECRET-TOKEN-VALUE",
        "chatgpt-account-id": "acct-secret-123",
    }
    assert "cookie" not in captured


def test_is_main_conversations_list_url_excludes_project_gizmos():
    assert _is_main_conversations_list_url(
        f"{mod.API_BASE}/backend-api/conversations?offset=0&limit=28"
    )
    assert not _is_main_conversations_list_url(
        f"{mod.API_BASE}/backend-api/gizmos/g-p-abc/conversations?offset=0&limit=28"
    )


def test_probe_with_headers_uses_exact_list_path_and_allowlisted_headers():
    context = MagicMock()
    context.request.get.return_value = _api_response(200, _list_payload())
    auth_headers = {
        "authorization": "Bearer SECRET-TOKEN-VALUE",
        "chatgpt-account-id": "acct-secret-123",
        "cookie": "ignored",
    }

    _probe_login_with_headers(context, auth_headers)

    expected_url = f"{mod.API_BASE}{format_list_path(0, 1)}"
    context.request.get.assert_called_once_with(
        expected_url,
        headers={
            "authorization": "Bearer SECRET-TOKEN-VALUE",
            "chatgpt-account-id": "acct-secret-123",
        },
    )


def test_wait_for_login_succeeds_after_ui_headers_then_valid_replay():
    context = MagicMock()
    page = MagicMock()
    page.title.return_value = "ChatGPT"
    auth_headers: dict[str, str] = {}
    capture_ready = threading.Event()

    def request_get(url, *, headers=None):
        if headers:
            return _api_response(200, _list_payload())
        return _api_response(200, {"items": []})

    context.request.get.side_effect = request_get

    _attach_ui_auth_listener(context, store=auth_headers, ready=capture_ready)
    context.on.call_args[0][1](_ui_request())

    wait_for_login_authentication(
        context,
        page,
        auth_headers=auth_headers,
        capture_ready=capture_ready,
        timeout_sec=30,
        poll_interval_sec=0,
        pump=lambda _page, _delay: None,
    )

    assert _api_request_headers(auth_headers) == {
        "authorization": "Bearer SECRET-TOKEN-VALUE",
        "chatgpt-account-id": "acct-secret-123",
    }


def test_wait_for_login_keeps_waiting_without_ui_headers_despite_raw_empty_200():
    context = MagicMock()
    page = MagicMock()
    auth_headers: dict[str, str] = {}
    capture_ready = threading.Event()
    context.request.get.return_value = _api_response(200, {"items": []})
    clock = [0.0]

    def mono() -> float:
        return clock[0]

    def advance(_page, delay: float) -> None:
        clock[0] += delay

    with pytest.raises(LoginTimeoutError):
        wait_for_login_authentication(
            context,
            page,
            auth_headers=auth_headers,
            capture_ready=capture_ready,
            timeout_sec=10,
            poll_interval_sec=5,
            monotonic=mono,
            pump=advance,
        )

    assert context.request.get.call_count == 0


def test_wait_for_login_fails_immediately_on_schema_drift_after_capture():
    context = MagicMock()
    page = MagicMock()
    auth_headers = {
        "authorization": "Bearer SECRET-TOKEN-VALUE",
        "chatgpt-account-id": "acct-secret-123",
    }
    capture_ready = threading.Event()
    capture_ready.set()
    secret = "TOP-SECRET-CONVERSATION-TEXT"
    context.request.get.return_value = _api_response(200, {"unexpected": secret})

    with pytest.raises(LoginProbeError) as exc:
        wait_for_login_authentication(
            context,
            page,
            auth_headers=auth_headers,
            capture_ready=capture_ready,
            timeout_sec=30,
            poll_interval_sec=0,
        )

    assert secret not in str(exc.value)
    assert "schema drift" in str(exc.value).lower()


def test_wait_for_login_pumps_playwright_events_not_time_sleep():
    context = MagicMock()
    page = MagicMock()
    auth_headers = {
        "authorization": "Bearer SECRET-TOKEN-VALUE",
        "chatgpt-account-id": "acct-secret-123",
    }
    capture_ready = threading.Event()
    capture_ready.set()
    pumped = []
    context.request.get.return_value = _api_response(200, _list_payload())

    with patch.object(mod.time, "sleep", side_effect=AssertionError("time.sleep must not be used")):
        wait_for_login_authentication(
            context,
            page,
            auth_headers=auth_headers,
            capture_ready=capture_ready,
            timeout_sec=30,
            poll_interval_sec=0,
            pump=lambda pg, delay: pumped.append(delay),
            monotonic=lambda: 0.0,
        )

    assert pumped == []


def test_playwright_pump_uses_page_wait_for_timeout():
    page = MagicMock()
    mod._playwright_pump(page, 0.25)
    page.wait_for_timeout.assert_called_once_with(250)
