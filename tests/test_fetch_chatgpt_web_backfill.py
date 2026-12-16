"""Focused tests for ChatGPT web historical backfill."""

from __future__ import annotations

import argparse
import sys
from unittest.mock import MagicMock, patch

from mictlan.stagers.chatgpt_contract import format_list_path, list_collection_scopes
from mictlan.stagers.fetch_chatgpt_web import (
    BackfillInventory,
    BACKFILL_DETAIL_DELAY_MAX_SEC,
    BACKFILL_DETAIL_DELAY_MIN_SEC,
    DEFAULT_BACKFILL_BATCH_SIZE,
    WebAPIError,
    _classify_summary_for_backfill,
    load_terminal_skip_manifest,
    print_backfill_run_report,
    record_terminal_skip,
    run_backfill,
    scan_backfill_inventory,
    terminal_skip_manifest_path,
    validate_fetch_cli_args,
    validate_since_date,
)
from mictlan.stagers import fetch_chatgpt_web as mod


def _summary(conv_id: str, *, title: str = "title") -> dict:
    return {"id": conv_id, "title": title, "update_time": "2024-06-15T12:00:00Z"}


def _trivial_detail_payload(conv_id: str) -> dict:
    return {
        "conversation_id": conv_id,
        "title": "hi",
        "create_time": 1717200000.0,
        "update_time": 1717200100.0,
        "current_node": "assistant-1",
        "mapping": {
            "root": {
                "id": "root",
                "parent": None,
                "children": ["user-1"],
                "message": {
                    "id": "root",
                    "author": {"role": "system"},
                    "content": {"content_type": "text", "parts": [""]},
                },
            },
            "user-1": {
                "id": "user-1",
                "parent": "root",
                "children": ["assistant-1"],
                "message": {
                    "id": "user-1",
                    "author": {"role": "user"},
                    "content": {"content_type": "text", "parts": ["hi"]},
                    "create_time": 1717200000.0,
                },
            },
            "assistant-1": {
                "id": "assistant-1",
                "parent": "user-1",
                "children": [],
                "message": {
                    "id": "assistant-1",
                    "author": {"role": "assistant"},
                    "content": {"content_type": "text", "parts": ["hello"]},
                    "create_time": 1717200100.0,
                },
            },
        },
    }


def _namespace(**kwargs) -> argparse.Namespace:
    defaults = {
        "backfill": False,
        "since": None,
        "limit": None,
        "clean": False,
        "batch_size": None,
        "max_detail_attempts": None,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


def test_validate_fetch_cli_args_rejects_incompatible_backfill_flags():
    args = _namespace(backfill=True, since="2026-01-01", batch_size=100)
    assert validate_fetch_cli_args(args) == "--backfill cannot be used with --since"

    args = _namespace(backfill=True, limit=50, batch_size=100)
    assert validate_fetch_cli_args(args) == "--backfill cannot be used with --limit"

    args = _namespace(backfill=True, clean=True, batch_size=100)
    assert validate_fetch_cli_args(args) == "--backfill cannot be used with --clean"


def test_validate_fetch_cli_args_rejects_batch_size_without_backfill():
    args = _namespace(batch_size=50)
    assert validate_fetch_cli_args(args) == "--batch-size requires --backfill"


def test_validate_fetch_cli_args_rejects_max_detail_attempts_without_backfill():
    args = _namespace(max_detail_attempts=50)
    assert validate_fetch_cli_args(args) == "--max-detail-attempts requires --backfill"


def test_validate_fetch_cli_args_rejects_non_positive_batch_size():
    args = _namespace(backfill=True, batch_size=0)
    assert validate_fetch_cli_args(args) == "--batch-size must be a positive integer"


def test_validate_fetch_cli_args_rejects_non_positive_max_detail_attempts():
    args = _namespace(backfill=True, batch_size=10, max_detail_attempts=0)
    assert validate_fetch_cli_args(args) == "--max-detail-attempts must be a positive integer"


def test_validate_fetch_cli_args_allows_normal_incremental_run():
    args = _namespace(since="2026-01-01", limit=200)
    assert validate_fetch_cli_args(args) is None


def test_validate_since_date_rejects_time_and_timezone_suffixes():
    assert validate_since_date("2026-01-01T00:00:00Z") is not None
    assert validate_since_date("2026-01-01T00:00:00+00:00") is not None
    assert validate_since_date("2026-1-1") is not None
    assert validate_since_date("2026-13-40") is not None
    assert validate_since_date("2026-01-01") is None


def test_validate_fetch_cli_args_rejects_invalid_since_on_incremental_run():
    args = _namespace(since="2026-01-01T00:00:00Z")
    assert validate_fetch_cli_args(args) == validate_since_date("2026-01-01T00:00:00Z")


def test_list_collection_scopes_default_and_optional_variants():
    assert list_collection_scopes() == [(False, False)]
    assert list_collection_scopes(include_archived=True) == [(False, False), (True, False)]
    assert list_collection_scopes(include_starred=True) == [(False, False), (False, True)]
    assert list_collection_scopes(include_archived=True, include_starred=True) == [
        (False, False),
        (True, False),
        (False, True),
        (True, True),
    ]


def test_format_list_path_collection_query_variants():
    active = format_list_path(0, 28, is_archived=False, is_starred=False)
    archived = format_list_path(0, 28, is_archived=True, is_starred=False)
    starred = format_list_path(0, 28, is_archived=False, is_starred=True)
    assert "is_archived=false&is_starred=false" in active
    assert "is_archived=true&is_starred=false" in archived
    assert "is_archived=false&is_starred=true" in starred


def test_classify_summary_for_backfill_states(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    conv_id = "aaaa1111-2222-3333-4444-555566667777"
    ledger_keys: set[str] = set()

    assert _classify_summary_for_backfill(_summary(conv_id), staging=staging, ledger_keys=ledger_keys)[0] == "eligible"

    record_terminal_skip(staging, conv_id, reason="trivial")
    assert _classify_summary_for_backfill(_summary(conv_id), staging=staging, ledger_keys=ledger_keys)[0] == "terminal"

    manifest_path = terminal_skip_manifest_path(staging)
    manifest_path.unlink()
    (staging / f"{conv_id}.json").write_text("{}", encoding="utf-8")
    assert _classify_summary_for_backfill(_summary(conv_id), staging=staging, ledger_keys=ledger_keys)[0] == "existing"

    (staging / f"{conv_id}.json").unlink()
    ledger_keys.add("chatgpt-web:aaaa1111")
    assert _classify_summary_for_backfill(_summary(conv_id), staging=staging, ledger_keys=ledger_keys)[0] == "ledgered"


def test_scan_backfill_inventory_dedupes_across_collections(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    shared = _summary("bbbb2222-3333-4444-5555-666677778888")
    active_page = {"items": [shared]}
    starred_page = {"items": [shared, _summary("cccc3333-4444-5555-6666-777788889999")]}

    client = MagicMock()

    def fake_request(_client, path, **_kwargs):
        if "is_starred=true" in path:
            return starred_page
        return active_page

    with patch.object(mod, "_request_with_retry", side_effect=fake_request):
        inventory = scan_backfill_inventory(
            client,
            staging=staging,
            ledger_keys=set(),
            include_starred=True,
            sleep_sec=0,
        )

    assert inventory.summaries_inspected == 3
    assert inventory.eligible_unseen == 2
    assert inventory.skipped_terminal == 0
    assert [item["id"] for item in inventory.eligible] == [
        "bbbb2222-3333-4444-5555-666677778888",
        "cccc3333-4444-5555-6666-777788889999",
    ]


def test_run_backfill_skips_existing_and_ledgered_to_fill_batch(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    existing_id = "dddd4444-5555-6666-7777-888899990000"
    ledger_id = "eeee5555-6666-7777-8888-999900001111"
    trivial_id = "ffff6666-7777-8888-9999-000011112222"
    fresh_ids = [
        "11112222-3333-4444-5555-666677778888",
        "22223333-4444-5555-6666-777788889999",
        "33334444-5555-6666-7777-888899990000",
    ]

    (staging / f"{existing_id}.json").write_text("{}", encoding="utf-8")
    ledger_keys = {"chatgpt-web:eeee5555"}

    pages = {
        format_list_path(0, mod.LIST_PAGE_SIZE, is_archived=False, is_starred=False): {
            "items": [
                _summary(existing_id),
                _summary(ledger_id),
                _summary(trivial_id),
                _summary(fresh_ids[0]),
                _summary(fresh_ids[1]),
                _summary(fresh_ids[2]),
            ]
        }
    }

    def fake_request(_client, path, **_kwargs):
        return pages[path]

    def fake_stage(_client, summary, **_kwargs):
        conv_id = summary["id"]
        if conv_id == trivial_id:
            return "trivial", conv_id, False, False
        return "staged", conv_id, False, False

    client = MagicMock()
    with patch.object(mod, "_request_with_retry", side_effect=fake_request):
        with patch.object(mod, "_stage_one_conversation", side_effect=fake_stage):
            with patch.object(mod, "record_terminal_skip") as record_mock:
                with patch.object(mod.random, "uniform", return_value=2.0):
                    with patch.object(mod.time, "sleep"):
                        stats = run_backfill(
                            client,
                            staging=staging,
                            ledger_keys=ledger_keys,
                            batch_size=2,
                            dry_run=False,
                            aliases={},
                            slugs=set(),
                        )

    record_mock.assert_called_once_with(staging, trivial_id, reason="trivial")
    assert stats.inventory.skipped_existing == 1
    assert stats.inventory.skipped_ledgered == 1
    assert stats.staged == 2
    assert stats.skipped_trivial == 1
    assert stats.errors == 0
    assert stats.detail_attempts == 3
    assert stats.remaining_lower_bound == 1


def test_run_backfill_two_runs_skip_terminal_trivial_without_second_fetch(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    trivial_id = "ffff6666-7777-8888-9999-000011112222"
    pages = {
        format_list_path(0, mod.LIST_PAGE_SIZE, is_archived=False, is_starred=False): {
            "items": [_summary(trivial_id)]
        }
    }

    def fake_request(_client, path, **_kwargs):
        return pages[path]

    fetch_calls: list[str] = []

    def fake_fetch(_client, conv_id: str) -> dict:
        fetch_calls.append(conv_id)
        return _trivial_detail_payload(conv_id)

    client = MagicMock()
    with patch.object(mod, "_request_with_retry", side_effect=fake_request):
        with patch.object(mod, "fetch_full_conversation", side_effect=fake_fetch):
            with patch.object(mod.random, "uniform", return_value=2.0):
                with patch.object(mod.time, "sleep"):
                    stats1 = run_backfill(
                        client,
                        staging=staging,
                        ledger_keys=set(),
                        batch_size=10,
                        dry_run=False,
                        aliases={},
                        slugs=set(),
                    )

    assert stats1.skipped_trivial == 1
    assert stats1.staged == 0
    manifest = load_terminal_skip_manifest(staging)
    assert trivial_id in manifest["entries"]
    assert manifest["entries"][trivial_id]["reason"] == "trivial"
    assert fetch_calls == [trivial_id]

    fetch_calls.clear()
    with patch.object(mod, "_request_with_retry", side_effect=fake_request):
        with patch.object(mod, "fetch_full_conversation", side_effect=fake_fetch) as fetch_mock:
            with patch.object(mod.random, "uniform", return_value=2.0):
                with patch.object(mod.time, "sleep"):
                    stats2 = run_backfill(
                        client,
                        staging=staging,
                        ledger_keys=set(),
                        batch_size=10,
                        dry_run=False,
                        aliases={},
                        slugs=set(),
                    )

    fetch_mock.assert_not_called()
    assert stats2.inventory.skipped_terminal == 1
    assert stats2.inventory.eligible_unseen == 0
    assert stats2.detail_attempts == 0


def test_run_backfill_stops_at_detail_attempt_cap(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    ids = [
        "11112222-3333-4444-5555-666677778888",
        "22223333-4444-5555-6666-777788889999",
        "33334444-5555-6666-7777-888899990000",
    ]
    pages = {
        format_list_path(0, mod.LIST_PAGE_SIZE, is_archived=False, is_starred=False): {
            "items": [_summary(conv_id) for conv_id in ids]
        }
    }

    def fake_request(_client, path, **_kwargs):
        return pages[path]

    def fake_stage(_client, summary, **_kwargs):
        return "error", summary["id"], False, False

    client = MagicMock()
    with patch.object(mod, "_request_with_retry", side_effect=fake_request):
        with patch.object(mod, "_stage_one_conversation", side_effect=fake_stage):
            with patch.object(mod.random, "uniform", return_value=2.0):
                with patch.object(mod.time, "sleep"):
                    stats = run_backfill(
                        client,
                        staging=staging,
                        ledger_keys=set(),
                        batch_size=10,
                        max_detail_attempts=2,
                        dry_run=False,
                        aliases={},
                        slugs=set(),
                    )

    assert stats.detail_attempts == 2
    assert stats.stopped_at_attempt_cap is True
    assert stats.errors == 2
    assert stats.staged == 0
    assert stats.remaining_lower_bound == 3


def test_run_backfill_dry_run_does_not_stage_or_mutate_terminal_manifest(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    eligible = _summary("aaaa1111-2222-3333-4444-555566667777")

    client = MagicMock()
    with patch.object(
        mod,
        "scan_backfill_inventory",
        return_value=BackfillInventory(
            summaries_inspected=1,
            skipped_existing=0,
            skipped_ledgered=0,
            skipped_terminal=0,
            skipped_invalid_id=0,
            eligible=[eligible],
        ),
    ):
        with patch.object(mod, "_stage_one_conversation") as stage_mock:
            with patch.object(mod, "record_terminal_skip") as record_mock:
                stats = run_backfill(
                    client,
                    staging=staging,
                    ledger_keys=set(),
                    batch_size=DEFAULT_BACKFILL_BATCH_SIZE,
                    dry_run=True,
                )

    stage_mock.assert_not_called()
    record_mock.assert_not_called()
    assert stats.staged == 0
    assert not terminal_skip_manifest_path(staging).exists()


def test_run_backfill_stops_on_rate_limit_without_next_detail_attempt(tmp_path, capsys):
    staging = tmp_path / "staging"
    staging.mkdir()
    rate_limited_id = "11112222-3333-4444-5555-666677778888"
    next_id = "22223333-4444-5555-6666-777788889999"
    pages = {
        format_list_path(0, mod.LIST_PAGE_SIZE, is_archived=False, is_starred=False): {
            "items": [_summary(rate_limited_id), _summary(next_id)]
        }
    }

    def fake_request(_client, path, **_kwargs):
        return pages[path]

    fetch_calls: list[str] = []

    def fake_fetch(_client, conv_id: str) -> dict:
        fetch_calls.append(conv_id)
        if conv_id == rate_limited_id:
            raise WebAPIError("HTTP 429 after retries", 429, retryable=True)
        return _trivial_detail_payload(conv_id)

    client = MagicMock()
    with patch.object(mod, "_request_with_retry", side_effect=fake_request):
        with patch.object(mod, "fetch_full_conversation", side_effect=fake_fetch):
            with patch.object(mod, "record_terminal_skip") as record_mock:
                with patch.object(mod.random, "uniform", return_value=2.0):
                    with patch.object(mod.time, "sleep"):
                        stats = run_backfill(
                            client,
                            staging=staging,
                            ledger_keys=set(),
                            batch_size=10,
                            dry_run=False,
                            aliases={},
                            slugs=set(),
                        )

    assert fetch_calls == [rate_limited_id]
    assert stats.detail_attempts == 1
    assert stats.stopped_on_rate_limit is True
    assert stats.stopped_on_auth_failure is False
    assert stats.errors == 1
    assert stats.staged == 0
    record_mock.assert_not_called()
    assert rate_limited_id not in load_terminal_skip_manifest(staging).get("entries", {})

    print_backfill_run_report(stats)
    out = capsys.readouterr().out
    assert "backfill stopped (rate limited)" in out
    assert "stopped_on_rate_limit=True" in out


def test_main_backfill_returns_nonzero_on_rate_limited_partial_batch(tmp_path, monkeypatch):
    state_root = tmp_path / "state"
    mod.prepare_browser_profile_dirs(state_root)
    monkeypatch.setenv("MICTLAN_STATE", str(state_root))
    monkeypatch.setattr(sys, "argv", ["fetch_chatgpt_web", "--backfill", "--batch-size", "10"])
    monkeypatch.setattr(mod, "STAGING", tmp_path / "staging")
    monkeypatch.setattr(mod, "VAULT", tmp_path)

    inventory = BackfillInventory(
        summaries_inspected=2,
        skipped_existing=0,
        skipped_ledgered=0,
        skipped_terminal=0,
        skipped_invalid_id=0,
        eligible=[_summary("11112222-3333-4444-5555-666677778888")],
    )
    stats = mod.BackfillRunStats(
        inventory=inventory,
        staged=3,
        skipped_trivial=0,
        errors=1,
        detail_attempts=4,
        stopped_at_attempt_cap=False,
        stopped_on_rate_limit=True,
        stopped_on_auth_failure=False,
    )

    mock_context = MagicMock()
    mock_pw = MagicMock()
    mock_pw.start.return_value.chromium.launch_persistent_context.return_value = mock_context
    session_headers = {
        "authorization": "Bearer test-token",
        "chatgpt-account-id": "acct-test-123",
    }

    with patch("playwright.sync_api.sync_playwright", return_value=mock_pw):
        with patch.object(mod, "_derive_auth_headers_from_session", return_value=session_headers):
            with patch.object(mod, "verify_auth"):
                with patch.object(mod, "run_backfill", return_value=stats):
                    rc = mod.main()

    assert rc == 1


def test_run_backfill_detail_delay_uses_bounded_jitter_between_attempts(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    ids = [
        "11112222-3333-4444-5555-666677778888",
        "22223333-4444-5555-6666-777788889999",
    ]
    pages = {
        format_list_path(0, mod.LIST_PAGE_SIZE, is_archived=False, is_starred=False): {
            "items": [_summary(conv_id) for conv_id in ids]
        }
    }

    def fake_request(_client, path, **_kwargs):
        return pages[path]

    def fake_stage(_client, summary, **_kwargs):
        return "staged", summary["id"], False, False

    sleep_calls: list[float] = []

    client = MagicMock()
    with patch.object(mod, "_request_with_retry", side_effect=fake_request):
        with patch.object(mod, "_stage_one_conversation", side_effect=fake_stage):
            with patch.object(mod.random, "uniform", return_value=2.25) as uniform_mock:
                with patch.object(mod.time, "sleep", side_effect=lambda sec: sleep_calls.append(sec)):
                    stats = run_backfill(
                        client,
                        staging=staging,
                        ledger_keys=set(),
                        batch_size=2,
                        dry_run=False,
                        aliases={},
                        slugs=set(),
                    )

    uniform_mock.assert_called_with(BACKFILL_DETAIL_DELAY_MIN_SEC, BACKFILL_DETAIL_DELAY_MAX_SEC)
    assert stats.detail_attempts == 2
    assert sleep_calls == [2.25, 2.25]
