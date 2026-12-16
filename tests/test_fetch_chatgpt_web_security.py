"""Regression tests for ChatGPT fetcher security and resilience."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from mictlan.stagers.chatgpt_contract import ChatGPTSchemaError
from mictlan.stagers.fetch_chatgpt_web import (
    BrowserProfileError,
    SessionAuthError,
    WebAPIError,
    WebClient,
    ensure_browser_profile,
    fetch_full_conversation,
    prepare_browser_profile_dirs,
    staging_output_path,
    verify_auth,
)
from mictlan.stagers import fetch_chatgpt_web as mod


def _foreign_uid_stat(target: Path, foreign_uid: int = 99_999):
    real_stat = os.stat
    # realpath, not Path.resolve(): on Python 3.11 resolve() calls os.stat and recurses.
    target_path = os.path.realpath(target)

    def fake_stat(p, *args, **kwargs):
        st = real_stat(p, *args, **kwargs)
        if os.path.realpath(p) == target_path:
            return os.stat_result(
                (
                    st.st_mode,
                    st.st_ino,
                    st.st_dev,
                    st.st_nlink,
                    foreign_uid,
                    st.st_gid,
                    st.st_size,
                    st.st_atime,
                    st.st_mtime,
                    st.st_ctime,
                )
            )
        return st

    return fake_stat


def test_staging_output_path_rejects_traversal_ids(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    with pytest.raises(ChatGPTSchemaError):
        staging_output_path(staging, "../escape")


def test_staging_output_path_stays_under_staging(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    cid = "abcd1234-5678-90ab-cdef-abcdefabcdef"
    out = staging_output_path(staging, cid)
    assert out.parent.resolve() == staging.resolve()
    assert out.name == f"{cid}.json"


def test_prepare_browser_profile_dirs_only_chmods_created_root(tmp_path, monkeypatch):
    state_root = tmp_path / "custom-state"
    parent_mode_before = stat.S_IMODE(os.stat(tmp_path).st_mode)

    profile = prepare_browser_profile_dirs(state_root)

    assert profile == state_root / mod.PROFILE_DIRNAME
    assert profile.exists()
    assert stat.S_IMODE(os.stat(state_root).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(profile).st_mode) == 0o700
    # Parent of the dedicated state root must not be tightened.
    assert stat.S_IMODE(os.stat(tmp_path).st_mode) == parent_mode_before


def test_prepare_browser_profile_existing_root_not_rechmod(tmp_path):
    state_root = tmp_path / "existing"
    state_root.mkdir(mode=0o755)
    before = stat.S_IMODE(os.stat(state_root).st_mode)
    prepare_browser_profile_dirs(state_root)
    assert stat.S_IMODE(os.stat(state_root).st_mode) == before
    assert stat.S_IMODE(os.stat((state_root / mod.PROFILE_DIRNAME)).st_mode) == 0o700


def test_prepare_browser_profile_multi_level_missing_roots_are_private(tmp_path):
    state_root = tmp_path / "a" / "b" / "mictlan-state"
    parent_mode_before = stat.S_IMODE(os.stat(tmp_path).st_mode)

    profile = prepare_browser_profile_dirs(state_root)

    assert profile == state_root / mod.PROFILE_DIRNAME
    assert stat.S_IMODE(os.stat(tmp_path / "a").st_mode) == 0o700
    assert stat.S_IMODE(os.stat(tmp_path / "a" / "b").st_mode) == 0o700
    assert stat.S_IMODE(os.stat(state_root).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(profile).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(tmp_path).st_mode) == parent_mode_before


def test_prepare_browser_profile_rejects_symlink_state_root(tmp_path):
    target = tmp_path / "real"
    target.mkdir()
    link = tmp_path / "linked-state"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(BrowserProfileError):
        prepare_browser_profile_dirs(link)


def test_prepare_browser_profile_rejects_symlink_profile_dir(tmp_path):
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    target = tmp_path / "profile-target"
    target.mkdir(mode=0o700)
    (state_root / mod.PROFILE_DIRNAME).symlink_to(target, target_is_directory=True)
    with pytest.raises(BrowserProfileError):
        prepare_browser_profile_dirs(state_root)


def test_prepare_browser_profile_rehardens_owned_profile_on_reuse(tmp_path):
    state_root = tmp_path / "state"
    profile = prepare_browser_profile_dirs(state_root)
    os.chmod(profile, 0o755)
    prepare_browser_profile_dirs(state_root)
    assert stat.S_IMODE(os.stat(profile).st_mode) == 0o700


def test_prepare_browser_profile_rejects_foreign_owned_state_root(tmp_path, monkeypatch):
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    (state_root / mod.PROFILE_DIRNAME).mkdir(mode=0o700)
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(os, "stat", _foreign_uid_stat(state_root))

    with pytest.raises(BrowserProfileError, match="not owned"):
        prepare_browser_profile_dirs(state_root)


def test_prepare_browser_profile_rejects_foreign_owned_profile(tmp_path, monkeypatch):
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    profile = state_root / mod.PROFILE_DIRNAME
    profile.mkdir(mode=0o700)
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(os, "stat", _foreign_uid_stat(profile))

    with pytest.raises(BrowserProfileError, match="not owned"):
        prepare_browser_profile_dirs(state_root)


def test_ensure_browser_profile_default_rejects_foreign_owned_state_root(tmp_path, monkeypatch):
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    (state_root / mod.PROFILE_DIRNAME).mkdir(mode=0o700)
    monkeypatch.setenv("MICTLAN_STATE", str(state_root))
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(os, "stat", _foreign_uid_stat(state_root))

    with pytest.raises(BrowserProfileError, match="not owned"):
        ensure_browser_profile()


def test_ensure_browser_profile_default_creates_and_reuses_valid_profile(tmp_path, monkeypatch):
    state_root = tmp_path / "state"
    monkeypatch.setenv("MICTLAN_STATE", str(state_root))

    profile = ensure_browser_profile()
    assert profile == state_root / mod.PROFILE_DIRNAME
    assert stat.S_IMODE(os.stat(profile).st_mode) == 0o700

    os.chmod(profile, 0o755)
    ensure_browser_profile()
    assert stat.S_IMODE(os.stat(profile).st_mode) == 0o700


def _mock_playwright_persistent_context():
    mock_context = MagicMock()
    mock_pw = MagicMock()
    mock_pw.start.return_value.chromium.launch_persistent_context.return_value = mock_context
    return mock_pw, mock_context


def _mock_session_auth_headers():
    return {
        "authorization": "Bearer test-token",
        "chatgpt-account-id": "acct-test-123",
    }


def test_webclient_rehardens_loosened_existing_profile(tmp_path):
    state_root = tmp_path / "state"
    profile = prepare_browser_profile_dirs(state_root)
    os.chmod(profile, 0o755)

    mock_pw, mock_context = _mock_playwright_persistent_context()
    with patch("playwright.sync_api.sync_playwright", return_value=mock_pw):
        with patch.object(mod, "_derive_auth_headers_from_session", return_value=_mock_session_auth_headers()):
            client = WebClient(profile_dir=profile)
        try:
            assert stat.S_IMODE(os.stat(profile).st_mode) == 0o700
            mock_pw.start.return_value.chromium.launch_persistent_context.assert_called_once()
            launch_kwargs = mock_pw.start.return_value.chromium.launch_persistent_context.call_args.kwargs
            assert launch_kwargs["user_data_dir"] == str(profile)
        finally:
            client.close()


def test_webclient_default_path_rejects_foreign_owned_state_root(tmp_path, monkeypatch):
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    (state_root / mod.PROFILE_DIRNAME).mkdir(mode=0o700)
    monkeypatch.setenv("MICTLAN_STATE", str(state_root))
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(os, "stat", _foreign_uid_stat(state_root))

    mock_pw, _ = _mock_playwright_persistent_context()
    with patch("playwright.sync_api.sync_playwright", return_value=mock_pw):
        with pytest.raises(BrowserProfileError, match="not owned"):
            WebClient()
    mock_pw.start.assert_not_called()


def test_playwright_login_rejects_foreign_owned_profile(tmp_path, monkeypatch):
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    profile = state_root / mod.PROFILE_DIRNAME
    profile.mkdir(mode=0o700)
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(os, "stat", _foreign_uid_stat(profile))

    with patch("playwright.sync_api.sync_playwright") as mock_pw:
        with pytest.raises(BrowserProfileError, match="not owned"):
            mod.playwright_login(profile_dir=profile)
    mock_pw.assert_not_called()


def test_webclient_rejects_symlink_existing_profile(tmp_path):
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    target = tmp_path / "profile-target"
    target.mkdir(mode=0o700)
    profile = state_root / mod.PROFILE_DIRNAME
    profile.symlink_to(target, target_is_directory=True)

    mock_pw, _ = _mock_playwright_persistent_context()
    with patch("playwright.sync_api.sync_playwright", return_value=mock_pw):
        with pytest.raises(BrowserProfileError, match="symlink"):
            WebClient(profile_dir=profile)
    mock_pw.start.assert_not_called()


def test_main_validates_existing_profile_before_webclient_launch(tmp_path, monkeypatch):
    state_root = tmp_path / "state"
    profile = prepare_browser_profile_dirs(state_root)
    os.chmod(profile, 0o755)
    monkeypatch.setenv("MICTLAN_STATE", str(state_root))
    monkeypatch.setattr(sys, "argv", ["fetch_chatgpt_web", "--dry-run"])

    mock_pw, mock_context = _mock_playwright_persistent_context()
    with patch("playwright.sync_api.sync_playwright", return_value=mock_pw):
        with patch.object(mod, "_derive_auth_headers_from_session", return_value=_mock_session_auth_headers()):
            with patch.object(mod, "verify_auth"):
                with patch.object(mod, "list_conversations", return_value=[]):
                    rc = mod.main()

    assert rc == 0
    assert stat.S_IMODE(os.stat(profile).st_mode) == 0o700
    mock_pw.start.return_value.chromium.launch_persistent_context.assert_called_once()


def test_main_session_auth_failure_advises_login(tmp_path, monkeypatch, capsys):
    state_root = tmp_path / "state"
    prepare_browser_profile_dirs(state_root)
    monkeypatch.setenv("MICTLAN_STATE", str(state_root))
    monkeypatch.setattr(sys, "argv", ["fetch_chatgpt_web", "--dry-run"])

    mock_pw, _ = _mock_playwright_persistent_context()
    with patch("playwright.sync_api.sync_playwright", return_value=mock_pw):
        with patch.object(
            mod,
            "_derive_auth_headers_from_session",
            side_effect=SessionAuthError("auth session HTTP 401", status_code=401),
        ):
            rc = mod.main()

    assert rc == 1
    err = capsys.readouterr().err
    assert "auth session HTTP 401" in err
    assert "Re-run with --login" in err
    assert "acct-test-123" not in err


def test_main_rejects_replaced_symlink_profile(tmp_path, monkeypatch):
    state_root = tmp_path / "state"
    profile = prepare_browser_profile_dirs(state_root)
    profile.rmdir()
    target = tmp_path / "profile-target"
    target.mkdir(mode=0o700)
    profile.symlink_to(target, target_is_directory=True)
    monkeypatch.setenv("MICTLAN_STATE", str(state_root))
    monkeypatch.setattr(sys, "argv", ["fetch_chatgpt_web", "--dry-run"])

    mock_pw, _ = _mock_playwright_persistent_context()
    with patch("playwright.sync_api.sync_playwright", return_value=mock_pw):
        with pytest.raises(BrowserProfileError, match="symlink"):
            mod.main()
    mock_pw.start.assert_not_called()


def test_ensure_browser_profile_rehardens_without_chmodding_state_root(tmp_path):
    state_root = tmp_path / "existing"
    state_root.mkdir(mode=0o755)
    profile = prepare_browser_profile_dirs(state_root)
    os.chmod(profile, 0o755)
    state_mode_before = stat.S_IMODE(os.stat(state_root).st_mode)

    ensure_browser_profile(profile, state_root=state_root)

    assert stat.S_IMODE(os.stat(state_root).st_mode) == state_mode_before
    assert stat.S_IMODE(os.stat(profile).st_mode) == 0o700


def test_verify_auth_5xx_is_not_auth_failure():
    client = MagicMock()
    client.get.return_value = mod._Response(503, False, "http://x", None)
    with patch.object(mod.time, "sleep"):
        with pytest.raises(WebAPIError) as exc:
            verify_auth(client)
    assert exc.value.status_code == 503
    assert exc.value.auth_failure is False


def test_verify_auth_401_is_auth_failure():
    client = MagicMock()
    client.get.return_value = mod._Response(401, False, "http://x", None)
    with pytest.raises(WebAPIError) as exc:
        verify_auth(client)
    assert exc.value.auth_failure is True


def test_request_with_retry_transport_then_success():
    client = MagicMock()
    transport = WebAPIError("transport error: boom", retryable=True)
    good = mod._Response(200, True, "http://x", {"items": []})
    client.get.side_effect = [transport, good]

    with patch.object(mod.time, "sleep"):
        payload = mod._request_with_retry(
            client,
            "/conversations?offset=0&limit=1",
            schema=mod.CONVERSATION_LIST_SCHEMA,
            endpoint_name="conversations_list",
        )
    assert payload == {"items": []}
    assert client.get.call_count == 2


def test_fetch_full_conversation_rejects_list_detail_id_mismatch():
    client = MagicMock()
    list_id = "abcd1234-5678-90ab-cdef-abcdefabcdef"
    detail = {
        "conversation_id": "ffff1234-5678-90ab-cdef-abcdefabcdef",
        "mapping": {"root": {"parent": None, "children": [], "message": None}},
        "current_node": None,
    }
    client.get.return_value = mod._Response(200, True, "http://x", detail)

    with pytest.raises(ChatGPTSchemaError, match="mismatch"):
        fetch_full_conversation(client, list_id)
