#!/usr/bin/env python3
"""Fetch ChatGPT conversations via Playwright auth + backend-api.

Uses Playwright to log in once and persist session state. Normal collection runs
reuse the persistent browser profile headlessly, derive API headers from
/api/auth/session in memory, and call the backend-api without page navigation.
Only --login opens a visible browser for interactive authentication.

Usage:
    uv run --extra web python -m mictlan.stagers.fetch_chatgpt_web --login
    uv run --extra web python -m mictlan.stagers.fetch_chatgpt_web --since 2026-05-01
    uv run --extra web python -m mictlan.stagers.fetch_chatgpt_web --limit 10 --dry-run
    uv run --extra web python -m mictlan.stagers.fetch_chatgpt_web --backfill --batch-size 100
    uv run --extra web python -m mictlan.stagers.fetch_chatgpt_web --backfill --max-detail-attempts 300
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from mictlan.analyzer import list_existing_aliases, list_existing_slugs
from mictlan.orchestrate import ledger_key
from mictlan.paths import VAULT
from mictlan.stagers._common import pre_grep_entities
from mictlan.stagers.chatgpt_contract import (
    API_BASE,
    BASE_URL,
    CONVERSATION_DETAIL_SCHEMA,
    CONVERSATION_LIST_SCHEMA,
    LIST_PAGE_SIZE,
    MAX_RETRIES,
    RETRY_BASE_DELAY_SEC,
    ChatGPTSchemaError,
    canonicalize_conversation_id,
    detail_conversation_id,
    format_detail_path,
    format_list_path,
    list_collection_scopes,
    parse_conversation_list_timestamp,
    format_conversation_list_timestamp,
    shape_summary,
    validate_payload,
)
from mictlan.stagers.chatgpt_web import parse_conversation

import mictlan.ledger as _ledger

STAGING = VAULT / "_system" / "ingestion" / "staging" / "chatgpt-web"
PROFILE_DIRNAME = "chatgpt-web-browser"
LOGIN_POLL_INTERVAL_SEC = 2.0
LOGIN_TIMEOUT_SEC = 300.0
PLAYWRIGHT_PUMP_SLICE_MS = 250
LOGIN_LIST_PROBE_PATH = format_list_path(0, 1)
AUTH_SESSION_URL = f"{BASE_URL}/api/auth/session"
UI_AUTH_HEADER_ALLOWLIST = ("authorization", "chatgpt-account-id")
DEFAULT_BACKFILL_BATCH_SIZE = 100
DEFAULT_DETAIL_ATTEMPTS_MULTIPLIER = 3
BACKFILL_DETAIL_DELAY_MIN_SEC = 1.5
BACKFILL_DETAIL_DELAY_MAX_SEC = 3.0
TERMINAL_SKIP_MANIFEST_NAME = "_terminal_skip.json"
TERMINAL_SKIP_SCHEMA_VERSION = 1
SINCE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class BrowserProfileError(RuntimeError):
    """Refuse unsafe browser profile/state paths."""


class LoginTimeoutError(RuntimeError):
    """Interactive login window expired without a confirmed authenticated session."""

    def __init__(self) -> None:
        super().__init__(
            "ChatGPT login timed out after 5 minutes without a confirmed authenticated session. "
            "Complete sign-in (including MFA) in the browser window, then re-run with --login."
        )


class LoginProbeError(RuntimeError):
    """Login probe failed with a non-retryable HTTP or schema contract error."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class SessionAuthError(RuntimeError):
    """Auth session probe failed without exposing session payload contents."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class _LoginProbeRetryable(Exception):
    """Login probe should keep waiting within the interactive login window."""


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise BrowserProfileError(f"refusing symlink state path: {path}")


def _ensure_private_directory(path: Path) -> bool:
    """Create one directory level at a time with 0700. Returns True if created."""
    _reject_symlink(path)
    if path.exists():
        return False
    parent = path.parent
    if not parent.exists():
        _ensure_private_directory(parent)
    elif parent.is_symlink():
        raise BrowserProfileError(f"refusing symlink parent path: {parent}")
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)
    return True


def _validate_owned_directory(path: Path, *, label: str) -> None:
    _reject_symlink(path)
    if not path.exists():
        raise BrowserProfileError(f"missing {label}: {path}")
    if not path.is_dir():
        raise BrowserProfileError(f"{label} is not a directory: {path}")
    if path.stat().st_uid != os.getuid():
        raise BrowserProfileError(f"{label} is not owned by current user: {path}")


def _finalize_browser_profile_tree(root: Path, profile: Path, *, created_root: bool) -> Path:
    """Validate ownership and permissions for an existing or freshly created profile tree."""
    _reject_symlink(root)
    _reject_symlink(profile)
    if root.exists():
        _validate_owned_directory(root, label="state root")
    if profile.exists():
        _validate_owned_directory(profile, label="browser profile")
    if created_root:
        os.chmod(root, 0o700)
    if profile.exists():
        os.chmod(profile, 0o700)
    return profile


def ensure_browser_profile(profile_dir: Path | None = None, state_root: Path | None = None) -> Path:
    """Create or validate browser profile paths before any Playwright launch."""
    if profile_dir is None:
        return prepare_browser_profile_dirs(state_root)

    state = state_root or profile_dir.parent
    return _finalize_browser_profile_tree(state, profile_dir, created_root=False)


def prepare_browser_profile_dirs(state_root: Path | None = None) -> Path:
    """Create the dedicated browser profile tree with owner-only permissions."""
    raw_root = (
        state_root
        if state_root is not None
        else Path(os.path.expanduser(os.environ.get("MICTLAN_STATE", "~/.mictlan")))
    )
    _reject_symlink(raw_root)
    root = raw_root.resolve()
    profile = root / PROFILE_DIRNAME
    _reject_symlink(profile)

    created_root = _ensure_private_directory(root) if not root.exists() else False
    if not profile.exists():
        _ensure_private_directory(profile)

    return _finalize_browser_profile_tree(root, profile, created_root=created_root)


def resolve_state_root() -> Path:
    return Path(os.path.expanduser(os.environ.get("MICTLAN_STATE", "~/.mictlan"))).resolve()


def resolve_browser_profile(state_root: Path | None = None) -> Path:
    root = state_root or resolve_state_root()
    return root / PROFILE_DIRNAME


def staging_output_path(staging: Path, conversation_id: str) -> Path:
    """Resolve a staging file path that must remain under staging."""
    safe_id = canonicalize_conversation_id(conversation_id, endpoint="conversations_list")
    staging_resolved = staging.resolve()
    out_path = (staging_resolved / f"{safe_id}.json").resolve()
    if out_path.parent != staging_resolved:
        raise ChatGPTSchemaError("conversations_list", "resolved staging path escapes staging dir")
    return out_path


# Module-level default for tests and CLI; created lazily via prepare_browser_profile_dirs().
BROWSER_DATA = resolve_browser_profile()


class WebAPIError(RuntimeError):
    """API call failed. Carries the HTTP status when there is one."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        *,
        auth_failure: bool = False,
        retryable: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.auth_failure = auth_failure
        self.retryable = retryable


class _Response:
    def __init__(self, status_code: int, ok: bool, url: str, payload: Any):
        self.status_code = status_code
        self._ok = ok
        self._url = url
        self._payload = payload

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if not self._ok:
            raise WebAPIError(f"HTTP {self.status_code} for {self._url}", self.status_code)


def _normalize_request_headers(headers: Any) -> dict[str, str]:
    if headers is None:
        return {}
    items = headers.items() if isinstance(headers, dict) else headers
    return {str(key).lower(): str(value) for key, value in items}


def _extract_ui_auth_headers(headers: Any) -> dict[str, str] | None:
    normalized = _normalize_request_headers(headers)
    auth = normalized.get("authorization", "").strip()
    account_id = normalized.get("chatgpt-account-id", "").strip()
    if not auth or not account_id:
        return None
    return {"authorization": auth, "chatgpt-account-id": account_id}


def _api_request_headers(auth_headers: dict[str, str]) -> dict[str, str]:
    return {name: auth_headers[name] for name in UI_AUTH_HEADER_ALLOWLIST if name in auth_headers}


def _is_main_conversations_list_url(url: str) -> bool:
    if "/backend-api/gizmos/" in url:
        return False
    return "/backend-api/conversations" in url


def _attach_ui_auth_listener(
    context: Any,
    *,
    store: dict[str, str],
    ready: threading.Event,
) -> None:
    def on_request(request: Any) -> None:
        if ready.is_set():
            return
        if not _is_main_conversations_list_url(request.url):
            return
        captured = _extract_ui_auth_headers(request.headers)
        if captured is None:
            return
        store.clear()
        store.update(captured)
        ready.set()

    context.on("request", on_request)


def _page_blocked_by_cloudflare(page: Any) -> bool:
    try:
        return "just a moment" in (page.title() or "").lower()
    except Exception:
        return False


def _playwright_pump(page: Any, delay_sec: float) -> None:
    page.wait_for_timeout(max(1, int(delay_sec * 1000)))


def _pump_playwright_until(
    page: Any,
    *,
    deadline: float,
    monotonic: Any,
    pump: Any,
    interval_sec: float,
) -> None:
    slice_sec = PLAYWRIGHT_PUMP_SLICE_MS / 1000
    end = min(deadline, monotonic() + interval_sec)
    while monotonic() < end:
        remaining = end - monotonic()
        if remaining <= 0:
            break
        pump(page, min(slice_sec, remaining))


def _auth_headers_from_session(payload: object) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise SessionAuthError("auth session response is not an object")
    access_token = payload.get("accessToken")
    if not isinstance(access_token, str) or not access_token.strip():
        raise SessionAuthError("auth session missing accessToken")
    account = payload.get("account")
    if not isinstance(account, dict):
        raise SessionAuthError("auth session missing account object")
    account_id = account.get("id")
    if not isinstance(account_id, str) or not account_id.strip():
        raise SessionAuthError("auth session missing account id")
    return {
        "authorization": f"Bearer {access_token.strip()}",
        "chatgpt-account-id": account_id.strip(),
    }


def _derive_auth_headers_from_session(context: Any) -> dict[str, str]:
    try:
        resp = context.request.get(AUTH_SESSION_URL)
    except Exception as e:
        raise SessionAuthError("auth session transport error") from e
    if resp.status in (401, 403):
        raise SessionAuthError(f"auth session HTTP {resp.status}", status_code=resp.status)
    if not resp.ok:
        raise SessionAuthError(f"auth session HTTP {resp.status}", status_code=resp.status)
    try:
        payload = resp.json()
    except Exception as e:
        raise SessionAuthError("auth session response is not JSON") from e
    return _auth_headers_from_session(payload)


class WebClient:
    """API client backed by Playwright's persistent request context."""

    def __init__(self, profile_dir: Path | None = None):
        from playwright.sync_api import sync_playwright

        self._profile_dir = ensure_browser_profile(profile_dir)
        self._auth_headers: dict[str, str] = {}
        self._pw: Any = None
        self._context: Any = None
        self._pw = sync_playwright().start()
        try:
            self._context = self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self._profile_dir),
                headless=True,
                channel="chromium",
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception:
            self._stop_driver()
            raise
        try:
            self._auth_headers = _derive_auth_headers_from_session(self._context)
        except SessionAuthError:
            self.close()
            raise

    def get(self, path: str, params: dict | None = None) -> _Response:
        if not self._auth_headers:
            raise WebAPIError("missing auth headers", auth_failure=True)
        if self._context is None:
            raise WebAPIError("browser context closed", auth_failure=True)
        url = f"{API_BASE}{path}" if path.startswith("/") else path
        headers = _api_request_headers(self._auth_headers)
        try:
            resp = self._context.request.get(url, params=params or {}, headers=headers)
        except Exception as e:
            raise WebAPIError(f"transport error: {e}", retryable=True) from e
        payload: object = None
        if resp.ok:
            try:
                payload = resp.json()
            except Exception:
                payload = None
        return _Response(resp.status, resp.ok, url, payload)

    def close(self) -> None:
        self._auth_headers.clear()
        context = self._context
        self._context = None
        if context is not None:
            try:
                context.close()
            finally:
                self._stop_driver()

    def _stop_driver(self) -> None:
        pw = self._pw
        self._pw = None
        if pw is not None:
            pw.stop()


def _login_probe_url() -> str:
    return f"{API_BASE}{LOGIN_LIST_PROBE_PATH}"


def _probe_login_with_headers(context: Any, auth_headers: dict[str, str]) -> None:
    """Validate login via headered list replay. Raises _LoginProbeRetryable to keep waiting."""
    url = _login_probe_url()
    headers = _api_request_headers(auth_headers)
    try:
        resp = context.request.get(url, headers=headers)
    except Exception:
        raise _LoginProbeRetryable from None
    if resp.status in (401, 403):
        raise _LoginProbeRetryable
    if resp.status == 429 or resp.status >= 500:
        raise _LoginProbeRetryable
    if not resp.ok:
        raise LoginProbeError(f"login probe HTTP {resp.status}", status_code=resp.status)
    try:
        payload = resp.json()
    except Exception as e:
        raise LoginProbeError("login probe response is not JSON") from e
    try:
        validate_payload("conversations_list", CONVERSATION_LIST_SCHEMA, payload)
    except ChatGPTSchemaError as e:
        raise LoginProbeError(
            f"login probe schema drift: {e.detail}; shape={shape_summary(payload)}"
        ) from e


def wait_for_login_authentication(
    context: Any,
    page: Any,
    *,
    auth_headers: dict[str, str],
    capture_ready: threading.Event,
    timeout_sec: float = LOGIN_TIMEOUT_SEC,
    poll_interval_sec: float = LOGIN_POLL_INTERVAL_SEC,
    monotonic: Any = None,
    pump: Any = None,
) -> None:
    """Wait for UI auth headers, then validate via headered list replay."""
    mono = time.monotonic if monotonic is None else monotonic
    pumper = _playwright_pump if pump is None else pump
    deadline = mono() + timeout_sec
    printed_waiting = False
    while mono() < deadline:
        if not capture_ready.is_set():
            if not printed_waiting:
                print("waiting for authentication...")
                printed_waiting = True
            elif _page_blocked_by_cloudflare(page):
                pass
            _pump_playwright_until(
                page,
                deadline=deadline,
                monotonic=mono,
                pump=pumper,
                interval_sec=poll_interval_sec,
            )
            continue
        try:
            _probe_login_with_headers(context, auth_headers)
            return
        except _LoginProbeRetryable:
            _pump_playwright_until(
                page,
                deadline=deadline,
                monotonic=mono,
                pump=pumper,
                interval_sec=poll_interval_sec,
            )
    raise LoginTimeoutError()


def playwright_login(profile_dir: Path | None = None) -> Path:
    from playwright.sync_api import sync_playwright

    profile = ensure_browser_profile(profile_dir)

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            headless=False,
            channel="chromium",
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            auth_headers: dict[str, str] = {}
            capture_ready = threading.Event()
            _attach_ui_auth_listener(context, store=auth_headers, ready=capture_ready)
            page.goto(BASE_URL)

            print("Log in to chatgpt.com in the browser window.")
            print("Waiting for successful authentication (up to 5 min)...")

            wait_for_login_authentication(
                context,
                page,
                auth_headers=auth_headers,
                capture_ready=capture_ready,
                timeout_sec=LOGIN_TIMEOUT_SEC,
            )
        finally:
            context.close()
    print(f"Saved browser profile to {profile}")
    return profile


def _is_retryable_status(status_code: int | None) -> bool:
    return status_code == 429 or (status_code is not None and status_code >= 500)


def _request_with_retry(client: WebClient, path: str, *, schema: dict, endpoint_name: str) -> Any:
    delay = RETRY_BASE_DELAY_SEC
    last_err: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = client.get(path)
        except WebAPIError as e:
            if e.retryable and attempt < MAX_RETRIES:
                time.sleep(delay)
                delay *= 2
                last_err = e
                continue
            raise
        if resp.status_code in (401, 403):
            raise WebAPIError("authentication failed", resp.status_code, auth_failure=True)
        if _is_retryable_status(resp.status_code):
            if attempt < MAX_RETRIES:
                time.sleep(delay)
                delay *= 2
                continue
            raise WebAPIError(
                f"HTTP {resp.status_code} after retries",
                resp.status_code,
                retryable=True,
            )
        resp.raise_for_status()
        try:
            payload = resp.json()
            validate_payload(endpoint_name, schema, payload)
            return payload
        except ChatGPTSchemaError:
            raise
        except Exception as e:
            last_err = e
            raise WebAPIError(f"invalid JSON for {endpoint_name}") from e
    if last_err:
        raise last_err
    raise WebAPIError(f"failed to fetch {endpoint_name}", retryable=True)


def _ts_from_summary(item: dict) -> datetime | None:
    raw = item.get("update_time") or item.get("create_time")
    return parse_conversation_list_timestamp(raw)


def list_conversations(
    client: WebClient,
    since: str | None = None,
    limit: int | None = None,
) -> list[dict]:
    conversations: list[dict] = []
    offset = 0
    cutoff = since_cutoff_datetime(since) if since else None

    while True:
        path = format_list_path(offset, LIST_PAGE_SIZE)
        page = _request_with_retry(
            client,
            path,
            schema=CONVERSATION_LIST_SCHEMA,
            endpoint_name="conversations_list",
        )
        items = page.get("items") or []
        if not items:
            break

        for item in items:
            try:
                canonicalize_conversation_id(item.get("id"), endpoint="conversations_list")
            except ChatGPTSchemaError:
                continue
            if cutoff:
                updated = _ts_from_summary(item)
                if updated and updated < cutoff:
                    return conversations
            conversations.append(item)
            if limit and len(conversations) >= limit:
                return conversations

        if len(items) < LIST_PAGE_SIZE:
            break
        offset += len(items)
        time.sleep(0.3)

    return conversations


@dataclass(frozen=True)
class BackfillInventory:
    summaries_inspected: int
    skipped_existing: int
    skipped_ledgered: int
    skipped_terminal: int
    skipped_invalid_id: int
    eligible: list[dict]

    @property
    def eligible_unseen(self) -> int:
        return len(self.eligible)


@dataclass(frozen=True)
class BackfillRunStats:
    inventory: BackfillInventory
    staged: int
    skipped_trivial: int
    errors: int
    detail_attempts: int
    stopped_at_attempt_cap: bool
    stopped_on_rate_limit: bool = False
    stopped_on_auth_failure: bool = False

    @property
    def remaining_lower_bound(self) -> int:
        return max(0, self.inventory.eligible_unseen - self.staged - self.skipped_trivial)


def terminal_skip_manifest_path(staging: Path) -> Path:
    return staging / TERMINAL_SKIP_MANIFEST_NAME


def load_terminal_skip_manifest(staging: Path) -> dict[str, Any]:
    path = terminal_skip_manifest_path(staging)
    if not path.exists():
        return {"version": TERMINAL_SKIP_SCHEMA_VERSION, "entries": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": TERMINAL_SKIP_SCHEMA_VERSION, "entries": {}}
    if not isinstance(raw, dict):
        return {"version": TERMINAL_SKIP_SCHEMA_VERSION, "entries": {}}
    entries = raw.get("entries")
    if not isinstance(entries, dict):
        entries = {}
    version = raw.get("version", TERMINAL_SKIP_SCHEMA_VERSION)
    return {"version": version, "entries": entries}


def load_terminal_skip_ids(staging: Path) -> set[str]:
    entries = load_terminal_skip_manifest(staging).get("entries") or {}
    return {conv_id for conv_id in entries if isinstance(conv_id, str)}


def record_terminal_skip(
    staging: Path,
    conv_id: str,
    *,
    reason: str,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Persist a terminal skip entry (canonical id + reason only; no bodies/auth)."""
    safe_id = canonicalize_conversation_id(conv_id, endpoint="conversations_list")
    staging.mkdir(parents=True, exist_ok=True)
    manifest = load_terminal_skip_manifest(staging)
    entries = manifest.setdefault("entries", {})
    if not isinstance(entries, dict):
        entries = {}
        manifest["entries"] = entries
    entry: dict[str, Any] = {"reason": reason}
    if metadata:
        entry.update(metadata)
    entries[safe_id] = entry
    manifest["version"] = TERMINAL_SKIP_SCHEMA_VERSION
    path = terminal_skip_manifest_path(staging)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def default_max_detail_attempts(batch_size: int) -> int:
    return batch_size * DEFAULT_DETAIL_ATTEMPTS_MULTIPLIER


def validate_since_date(since: str) -> str | None:
    """Return an error message when --since is not an exact YYYY-MM-DD calendar date."""
    if not SINCE_DATE_RE.fullmatch(since):
        return "--since must be an exact calendar date in YYYY-MM-DD form (no time or timezone)"
    try:
        date.fromisoformat(since)
    except ValueError:
        return "--since must be an exact calendar date in YYYY-MM-DD form (no time or timezone)"
    return None


def since_cutoff_datetime(since: str) -> datetime:
    return datetime.combine(date.fromisoformat(since), datetime.min.time())


def validate_fetch_cli_args(args: argparse.Namespace, *, argv: list[str] | None = None) -> str | None:
    """Return an error message when CLI flag combinations are invalid."""
    argv = argv if argv is not None else sys.argv
    if args.batch_size is not None and not args.backfill:
        return "--batch-size requires --backfill"
    max_detail_attempts = getattr(args, "max_detail_attempts", None)
    if max_detail_attempts is not None and not args.backfill:
        return "--max-detail-attempts requires --backfill"
    if args.since and not args.backfill:
        since_error = validate_since_date(args.since)
        if since_error:
            return since_error
    if args.backfill:
        if args.since:
            return "--backfill cannot be used with --since"
        if args.limit is not None:
            return "--backfill cannot be used with --limit"
        if args.clean:
            return "--backfill cannot be used with --clean"
        batch_size = args.batch_size if args.batch_size is not None else DEFAULT_BACKFILL_BATCH_SIZE
        if batch_size <= 0:
            return "--batch-size must be a positive integer"
        if max_detail_attempts is not None and max_detail_attempts <= 0:
            return "--max-detail-attempts must be a positive integer"
    elif "--batch-size" in argv and args.batch_size is None:
        return "--batch-size requires a positive integer"
    elif "--max-detail-attempts" in argv and max_detail_attempts is None:
        return "--max-detail-attempts requires a positive integer"
    return None


def _classify_summary_for_backfill(
    summary: dict,
    *,
    staging: Path,
    ledger_keys: set[str],
    terminal_skip_ids: set[str] | None = None,
) -> tuple[str, str | None]:
    """Classify a list summary for backfill inventory.

    Returns (status, conv_id) where status is one of:
    eligible, existing, ledgered, terminal, invalid_id.
    """
    terminal_skip_ids = (
        load_terminal_skip_ids(staging)
        if terminal_skip_ids is None
        else terminal_skip_ids
    )
    try:
        conv_id = canonicalize_conversation_id(summary.get("id"), endpoint="conversations_list")
    except ChatGPTSchemaError:
        return "invalid_id", None
    try:
        out_path = staging_output_path(staging, conv_id)
    except ChatGPTSchemaError:
        return "invalid_id", None
    if conv_id in terminal_skip_ids:
        return "terminal", conv_id
    if out_path.exists():
        return "existing", conv_id
    if ledger_key("chatgpt-web", conv_id) in ledger_keys:
        return "ledgered", conv_id
    return "eligible", conv_id


def scan_backfill_inventory(
    client: WebClient,
    *,
    staging: Path,
    ledger_keys: set[str],
    include_archived: bool = False,
    include_starred: bool = False,
    sleep_sec: float = 0.3,
) -> BackfillInventory:
    """Paginate requested collections, dedupe ids, and classify summaries."""
    summaries_inspected = 0
    skipped_existing = 0
    skipped_ledgered = 0
    skipped_terminal = 0
    skipped_invalid_id = 0
    seen_ids: set[str] = set()
    eligible: list[dict] = []
    terminal_skip_ids = load_terminal_skip_ids(staging)

    for is_archived, is_starred in list_collection_scopes(
        include_archived=include_archived,
        include_starred=include_starred,
    ):
        offset = 0
        while True:
            path = format_list_path(
                offset,
                LIST_PAGE_SIZE,
                is_archived=is_archived,
                is_starred=is_starred,
            )
            page = _request_with_retry(
                client,
                path,
                schema=CONVERSATION_LIST_SCHEMA,
                endpoint_name="conversations_list",
            )
            items = page.get("items") or []
            if not items:
                break

            for item in items:
                summaries_inspected += 1
                status, conv_id = _classify_summary_for_backfill(
                    item,
                    staging=staging,
                    ledger_keys=ledger_keys,
                    terminal_skip_ids=terminal_skip_ids,
                )
                if status == "invalid_id":
                    skipped_invalid_id += 1
                    continue
                assert conv_id is not None
                if conv_id in seen_ids:
                    continue
                seen_ids.add(conv_id)
                if status == "existing":
                    skipped_existing += 1
                    continue
                if status == "ledgered":
                    skipped_ledgered += 1
                    continue
                if status == "terminal":
                    skipped_terminal += 1
                    continue
                eligible.append(item)

            if len(items) < LIST_PAGE_SIZE:
                break
            offset += len(items)
            time.sleep(sleep_sec)

    return BackfillInventory(
        summaries_inspected=summaries_inspected,
        skipped_existing=skipped_existing,
        skipped_ledgered=skipped_ledgered,
        skipped_terminal=skipped_terminal,
        skipped_invalid_id=skipped_invalid_id,
        eligible=eligible,
    )


def _stage_one_conversation(
    client: WebClient,
    summary: dict,
    *,
    staging: Path,
    aliases: dict[str, str],
    slugs: set[str],
) -> tuple[str, str | None, bool, bool]:
    """Fetch, parse, and stage one conversation.

    Returns (outcome, conv_id, auth_failure, rate_limit_failure) where outcome is
    staged, trivial, or error.
    """
    try:
        conv_id = canonicalize_conversation_id(summary.get("id"), endpoint="conversations_list")
    except ChatGPTSchemaError as e:
        print(f"  [invalid-id] skipped: {e.detail}", file=sys.stderr)
        return "error", None, False, False
    try:
        out_path = staging_output_path(staging, conv_id)
    except ChatGPTSchemaError as e:
        print(f"  [{conv_id[:8]}] staging path rejected: {e.detail}", file=sys.stderr)
        return "error", conv_id, False, False

    try:
        full = fetch_full_conversation(client, conv_id)
    except WebAPIError as e:
        rate_limit_failure = e.status_code == 429
        print(f"  [{conv_id[:8]}] fetch error: status={e.status_code}", file=sys.stderr)
        if e.auth_failure:
            print("Session expired. Re-run with --login.", file=sys.stderr)
        elif rate_limit_failure:
            print(
                "Rate limited on conversation detail fetch. "
                "Stopping backfill; re-run later to continue.",
                file=sys.stderr,
            )
        return "error", conv_id, e.auth_failure, rate_limit_failure
    except ChatGPTSchemaError as e:
        print(f"  [{conv_id[:8]}] schema drift: {e.detail}", file=sys.stderr)
        return "error", conv_id, False, False

    try:
        unit = parse_conversation(full)
    except ChatGPTSchemaError as e:
        print(f"  [{conv_id[:8]}] parse schema error: {e.detail}", file=sys.stderr)
        return "error", conv_id, False, False

    if not unit:
        return "trivial", conv_id, False, False
    if unit["source_id"] != conv_id:
        print(
            f"  [{conv_id[:8]}] source_id mismatch list={conv_id} parsed={unit['source_id']}",
            file=sys.stderr,
        )
        return "error", conv_id, False, False

    if unit["total_chars"] > 500_000:
        unit["oversized"] = True
    unit["candidate_entities"] = pre_grep_entities(unit, aliases, slugs)
    out_path.write_text(json.dumps(unit, ensure_ascii=False, indent=2), encoding="utf-8")
    return "staged", conv_id, False, False


def run_backfill(
    client: WebClient,
    *,
    staging: Path,
    ledger_keys: set[str],
    batch_size: int,
    max_detail_attempts: int | None = None,
    include_archived: bool = False,
    include_starred: bool = False,
    dry_run: bool = False,
    aliases: dict[str, str] | None = None,
    slugs: set[str] | None = None,
) -> BackfillRunStats:
    attempt_cap = (
        max_detail_attempts
        if max_detail_attempts is not None
        else default_max_detail_attempts(batch_size)
    )
    inventory = scan_backfill_inventory(
        client,
        staging=staging,
        ledger_keys=ledger_keys,
        include_archived=include_archived,
        include_starred=include_starred,
    )
    staged = 0
    skipped_trivial = 0
    errors = 0
    detail_attempts = 0
    stopped_at_attempt_cap = False
    stopped_on_rate_limit = False
    stopped_on_auth_failure = False

    if dry_run:
        return BackfillRunStats(
            inventory=inventory,
            staged=0,
            skipped_trivial=0,
            errors=0,
            detail_attempts=0,
            stopped_at_attempt_cap=False,
            stopped_on_rate_limit=False,
            stopped_on_auth_failure=False,
        )

    aliases = aliases if aliases is not None else list_existing_aliases()
    slugs = slugs if slugs is not None else list_existing_slugs()
    staging.mkdir(parents=True, exist_ok=True)

    for summary in inventory.eligible:
        if staged >= batch_size:
            break
        if detail_attempts >= attempt_cap:
            stopped_at_attempt_cap = True
            break
        detail_attempts += 1
        outcome, conv_id, auth_failure, rate_limit_failure = _stage_one_conversation(
            client,
            summary,
            staging=staging,
            aliases=aliases,
            slugs=slugs,
        )
        if outcome == "staged":
            staged += 1
        elif outcome == "trivial":
            skipped_trivial += 1
            if conv_id:
                record_terminal_skip(staging, conv_id, reason="trivial")
        else:
            errors += 1
            if auth_failure:
                stopped_on_auth_failure = True
                break
            if rate_limit_failure:
                stopped_on_rate_limit = True
                break
        time.sleep(
            random.uniform(BACKFILL_DETAIL_DELAY_MIN_SEC, BACKFILL_DETAIL_DELAY_MAX_SEC)
        )

    return BackfillRunStats(
        inventory=inventory,
        staged=staged,
        skipped_trivial=skipped_trivial,
        errors=errors,
        detail_attempts=detail_attempts,
        stopped_at_attempt_cap=stopped_at_attempt_cap,
        stopped_on_rate_limit=stopped_on_rate_limit,
        stopped_on_auth_failure=stopped_on_auth_failure,
    )


def print_backfill_inventory_report(
    inventory: BackfillInventory,
    *,
    batch_size: int,
    dry_run: bool,
) -> None:
    print(
        "backfill inventory: "
        f"summaries_inspected={inventory.summaries_inspected} "
        f"eligible_unseen={inventory.eligible_unseen} "
        f"skipped_existing={inventory.skipped_existing} "
        f"skipped_ledgered={inventory.skipped_ledgered} "
        f"skipped_terminal={inventory.skipped_terminal} "
        f"skipped_invalid_id={inventory.skipped_invalid_id}"
    )
    remaining = inventory.eligible_unseen
    if dry_run:
        print(f"dry-run: would stage up to {batch_size} of {inventory.eligible_unseen} eligible")
        for summary in inventory.eligible[:batch_size]:
            try:
                conv_id = canonicalize_conversation_id(summary.get("id"), endpoint="conversations_list")
            except ChatGPTSchemaError:
                continue
            title = summary.get("title") or "(untitled)"
            updated = format_conversation_list_timestamp(summary.get("update_time") or summary.get("create_time"))
            print(f"  {conv_id[:8]}  {updated}  {title[:80]}")
        print(f"remaining_candidates_lower_bound={remaining}")
        return
    print(f"remaining_candidates_lower_bound={remaining}")


def print_backfill_run_report(stats: BackfillRunStats) -> None:
    inv = stats.inventory
    if stats.stopped_on_rate_limit:
        headline = "backfill stopped (rate limited)"
    elif stats.stopped_on_auth_failure:
        headline = "backfill stopped (auth failure)"
    else:
        headline = "backfill complete"
    print(
        f"\n{headline}: "
        f"summaries_inspected={inv.summaries_inspected} "
        f"eligible_unseen={inv.eligible_unseen} "
        f"staged={stats.staged} "
        f"skipped_existing={inv.skipped_existing} "
        f"skipped_ledgered={inv.skipped_ledgered} "
        f"skipped_terminal={inv.skipped_terminal} "
        f"skipped_trivial={stats.skipped_trivial} "
        f"errors={stats.errors} "
        f"detail_attempts={stats.detail_attempts} "
        f"stopped_at_attempt_cap={stats.stopped_at_attempt_cap} "
        f"stopped_on_rate_limit={stats.stopped_on_rate_limit} "
        f"stopped_on_auth_failure={stats.stopped_on_auth_failure} "
        f"remaining_candidates_lower_bound={stats.remaining_lower_bound}"
    )


def fetch_full_conversation(client: WebClient, conv_id: str) -> dict:
    safe_id = canonicalize_conversation_id(conv_id, endpoint="conversations_list")
    path = format_detail_path(safe_id)
    payload = _request_with_retry(
        client,
        path,
        schema=CONVERSATION_DETAIL_SCHEMA,
        endpoint_name="conversation_detail",
    )
    detail_id = detail_conversation_id(payload)
    if detail_id != safe_id:
        raise ChatGPTSchemaError(
            "conversation_detail",
            "conversation_id mismatch between list and detail payloads",
        )
    return payload


def verify_auth(client: WebClient) -> None:
    try:
        _request_with_retry(
            client,
            format_list_path(0, 1),
            schema=CONVERSATION_LIST_SCHEMA,
            endpoint_name="conversations_list",
        )
    except WebAPIError as e:
        if e.auth_failure:
            raise
        if e.status_code and e.status_code >= 500:
            raise WebAPIError(
                f"auth probe server error HTTP {e.status_code}",
                e.status_code,
                retryable=True,
            ) from e
        raise
    except ChatGPTSchemaError as e:
        raise WebAPIError(f"auth probe schema drift: {e.detail}") from e


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--login", action="store_true", help="Force interactive login via Playwright")
    ap.add_argument("--since", type=str, default=None, help="Only fetch conversations updated after YYYY-MM-DD")
    ap.add_argument("--limit", type=int, default=None, help="Max conversations to fetch")
    ap.add_argument("--clean", action="store_true", help="Remove existing staged files before writing")
    ap.add_argument("--dry-run", action="store_true", help="List conversations without staging")
    ap.add_argument(
        "--backfill",
        action="store_true",
        help="Historical backfill: paginate summaries and stage N new conversations per run",
    )
    ap.add_argument(
        "--batch-size",
        type=int,
        default=None,
        metavar="N",
        help=f"With --backfill, stop after staging N new conversations (default {DEFAULT_BACKFILL_BATCH_SIZE})",
    )
    ap.add_argument(
        "--include-archived",
        action="store_true",
        help="With --backfill, also scan archived conversations",
    )
    ap.add_argument(
        "--include-starred",
        action="store_true",
        help="With --backfill, also scan starred conversations",
    )
    ap.add_argument(
        "--max-detail-attempts",
        type=int,
        default=None,
        metavar="N",
        help=(
            "With --backfill, cap detail API fetches per run "
            f"(default {DEFAULT_DETAIL_ATTEMPTS_MULTIPLIER}× --batch-size)"
        ),
    )
    args = ap.parse_args()

    cli_error = validate_fetch_cli_args(args)
    if cli_error:
        print(cli_error, file=sys.stderr)
        return 2

    batch_size = args.batch_size if args.batch_size is not None else DEFAULT_BACKFILL_BATCH_SIZE
    max_detail_attempts = (
        args.max_detail_attempts
        if args.max_detail_attempts is not None
        else default_max_detail_attempts(batch_size)
    )

    profile_dir = resolve_browser_profile()
    if args.login or not profile_dir.exists():
        if not args.login and not profile_dir.exists():
            print("No saved browser profile found. Opening browser for login...")
        try:
            profile_dir = playwright_login()
        except LoginTimeoutError as e:
            print(str(e), file=sys.stderr)
            return 1
        except LoginProbeError as e:
            print(str(e), file=sys.stderr)
            return 1

    client: WebClient | None = None
    try:
        client = WebClient(profile_dir=profile_dir)
    except SessionAuthError as e:
        print(str(e), file=sys.stderr)
        print("Re-run with --login to refresh the browser session.", file=sys.stderr)
        return 1

    try:
        verify_auth(client)
    except WebAPIError as e:
        if e.auth_failure:
            print(f"Auth failed ({e}). Re-run with --login to refresh the browser session.", file=sys.stderr)
        else:
            print(f"Auth probe failed ({e}).", file=sys.stderr)
        client.close()
        return 1

    if args.backfill:
        print(
            "backfill scan"
            f" (batch_size={batch_size}"
            f"{', include_archived' if args.include_archived else ''}"
            f"{', include_starred' if args.include_starred else ''}"
            f"{', dry-run' if args.dry_run else ''})..."
        )
        ledger_keys = _ledger.ledger_keys(VAULT)
        try:
            stats = run_backfill(
                client,
                staging=STAGING,
                ledger_keys=ledger_keys,
                batch_size=batch_size,
                max_detail_attempts=max_detail_attempts,
                include_archived=args.include_archived,
                include_starred=args.include_starred,
                dry_run=args.dry_run,
            )
        except (WebAPIError, ChatGPTSchemaError) as e:
            detail = shape_summary(getattr(e, "detail", None))
            print(f"Backfill scan failed ({e}) shape={detail}", file=sys.stderr)
            client.close()
            return 1

        if args.dry_run:
            print_backfill_inventory_report(stats.inventory, batch_size=batch_size, dry_run=True)
            client.close()
            return 0

        print_backfill_run_report(stats)
        client.close()
        print(f"staging dir: {STAGING.relative_to(VAULT)}/")
        if stats.stopped_on_rate_limit or stats.stopped_on_auth_failure:
            return 1
        return 1 if stats.errors and not stats.staged else 0

    print(f"fetching conversation list{f' (since {args.since})' if args.since else ''}...")
    try:
        conv_summaries = list_conversations(client, since=args.since, limit=args.limit)
    except (WebAPIError, ChatGPTSchemaError) as e:
        detail = shape_summary(getattr(e, "detail", None))
        print(f"List fetch failed ({e}) shape={detail}", file=sys.stderr)
        client.close()
        return 1

    print(f"found {len(conv_summaries)} conversations")

    if args.dry_run:
        for c in conv_summaries:
            try:
                conv_id = canonicalize_conversation_id(c.get("id"), endpoint="conversations_list")
            except ChatGPTSchemaError:
                continue
            title = c.get("title") or "(untitled)"
            updated = format_conversation_list_timestamp(c.get("update_time") or c.get("create_time"))
            print(f"  {conv_id[:8]}  {updated}  {title[:80]}")
        client.close()
        return 0

    if args.clean and STAGING.exists():
        for p in STAGING.glob("*.json"):
            if not p.name.startswith("_"):
                p.unlink()
    STAGING.mkdir(parents=True, exist_ok=True)

    aliases = list_existing_aliases()
    slugs = list_existing_slugs()
    ledger_keys = _ledger.ledger_keys(VAULT)

    staged = 0
    skipped_exists = 0
    skipped_ledgered = 0
    skipped_trivial = 0
    errors = 0

    for i, summary in enumerate(conv_summaries):
        try:
            conv_id = canonicalize_conversation_id(summary.get("id"), endpoint="conversations_list")
        except ChatGPTSchemaError as e:
            print(f"  [invalid-id] skipped: {e.detail}", file=sys.stderr)
            errors += 1
            continue
        title = summary.get("title") or "(untitled)"
        try:
            out_path = staging_output_path(STAGING, conv_id)
        except ChatGPTSchemaError as e:
            print(f"  [{conv_id[:8]}] staging path rejected: {e.detail}", file=sys.stderr)
            errors += 1
            continue

        if out_path.exists():
            skipped_exists += 1
            continue
        if ledger_key("chatgpt-web", conv_id) in ledger_keys:
            skipped_ledgered += 1
            continue

        try:
            full = fetch_full_conversation(client, conv_id)
        except WebAPIError as e:
            print(f"  [{conv_id[:8]}] fetch error: status={e.status_code}", file=sys.stderr)
            errors += 1
            if e.auth_failure:
                print("Session expired. Re-run with --login.", file=sys.stderr)
                break
            continue
        except ChatGPTSchemaError as e:
            print(f"  [{conv_id[:8]}] schema drift: {e.detail}", file=sys.stderr)
            errors += 1
            continue

        try:
            unit = parse_conversation(full)
        except ChatGPTSchemaError as e:
            print(f"  [{conv_id[:8]}] parse schema error: {e.detail}", file=sys.stderr)
            errors += 1
            continue

        if not unit:
            skipped_trivial += 1
            continue
        if unit["source_id"] != conv_id:
            print(
                f"  [{conv_id[:8]}] source_id mismatch list={conv_id} parsed={unit['source_id']}",
                file=sys.stderr,
            )
            errors += 1
            continue

        if unit["total_chars"] > 500_000:
            unit["oversized"] = True
        unit["candidate_entities"] = pre_grep_entities(unit, aliases, slugs)

        out_path.write_text(json.dumps(unit, ensure_ascii=False, indent=2), encoding="utf-8")
        staged += 1

        if (i + 1) % 10 == 0:
            print(f"  progress: {i + 1}/{len(conv_summaries)} (staged={staged})")
        time.sleep(0.2)

    client.close()

    print(
        f"\nstaged={staged} skipped_exists={skipped_exists} "
        f"skipped_ledgered={skipped_ledgered} skipped_trivial={skipped_trivial} errors={errors}"
    )
    print(f"staging dir: {STAGING.relative_to(VAULT)}/")
    return 1 if errors and not staged else 0


if __name__ == "__main__":
    sys.exit(main())
