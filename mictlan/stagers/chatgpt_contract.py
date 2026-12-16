"""Centralized ChatGPT web API contract — endpoints and response schemas.

The backend-api surface is unofficial and may drift. Endpoints and minimal
required fields live here so collectors fail closed with schema errors instead
of staging partial conversations.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from jsonschema import Draft202012Validator, ValidationError

# Safe for staging filenames and URL path segments — no separators or traversal.
SAFE_CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")

BASE_URL = "https://chatgpt.com"
API_BASE = f"{BASE_URL}/backend-api"

ENDPOINTS = {
    "conversations_list": "/conversations",
    "conversation_detail": "/conversation/{conversation_id}",
}

LIST_PAGE_SIZE = 28
MAX_RETRIES = 4
RETRY_BASE_DELAY_SEC = 2.0

CONVERSATION_LIST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["items"],
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "title": {"type": ["string", "null"]},
                    "create_time": {"type": ["string", "number", "null"]},
                    "update_time": {"type": ["string", "number", "null"]},
                },
            },
        },
        "total": {"type": ["integer", "null"]},
        "limit": {"type": ["integer", "null"]},
        "offset": {"type": ["integer", "null"]},
    },
}

CONVERSATION_DETAIL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["mapping"],
    "properties": {
        "title": {"type": ["string", "null"]},
        "create_time": {"type": ["number", "null"]},
        "update_time": {"type": ["number", "null"]},
        "current_node": {"type": ["string", "null"]},
        "conversation_id": {"type": ["string", "null"]},
        "mapping": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "id": {"type": ["string", "null"]},
                    "parent": {"type": ["string", "null"]},
                    "children": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "message": {
                        "type": ["object", "null"],
                        "properties": {
                            "id": {"type": ["string", "null"]},
                            "author": {
                                "type": "object",
                                "properties": {
                                    "role": {"type": "string"},
                                    "name": {"type": ["string", "null"]},
                                },
                            },
                            "content": {"type": "object"},
                            "create_time": {"type": ["number", "null"]},
                            "update_time": {"type": ["number", "null"]},
                        },
                    },
                },
            },
        },
    },
}


class ChatGPTSchemaError(ValueError):
    """Upstream response shape drifted from the maintained contract."""

    def __init__(self, endpoint: str, detail: str):
        super().__init__(f"{endpoint}: {detail}")
        self.endpoint = endpoint
        self.detail = detail


def safe_validation_detail(err: ValidationError) -> str:
    """Diagnostic text without instance values (may contain conversation text)."""
    path = ".".join(str(p) for p in err.path) or "(root)"
    schema_path = ".".join(str(p) for p in err.schema_path) or "(root)"
    return (
        f"schema mismatch at {path}: "
        f"validator={err.validator!r} schema_path={schema_path}"
    )


def validate_payload(endpoint: str, schema: dict[str, Any], payload: Any) -> None:
    if payload is None:
        raise ChatGPTSchemaError(endpoint, "response body is not JSON")
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.path))
    if errors:
        raise ChatGPTSchemaError(endpoint, safe_validation_detail(errors[0]))


def canonicalize_conversation_id(raw: object, *, endpoint: str = "conversation_id") -> str:
    """Validate and return a conversation id safe for paths and URLs."""
    if not isinstance(raw, str):
        raise ChatGPTSchemaError(endpoint, "id is not a string")
    candidate = raw.strip()
    if not candidate:
        raise ChatGPTSchemaError(endpoint, "id is empty")
    if candidate in {".", ".."} or "/" in candidate or "\\" in candidate:
        raise ChatGPTSchemaError(endpoint, "id contains path separators")
    if not SAFE_CONVERSATION_ID_RE.fullmatch(candidate):
        raise ChatGPTSchemaError(endpoint, "id outside safe charset")
    return candidate


def format_list_path(
    offset: int,
    limit: int,
    *,
    is_archived: bool = False,
    is_starred: bool = False,
) -> str:
    archived = "true" if is_archived else "false"
    starred = "true" if is_starred else "false"
    return (
        f"{ENDPOINTS['conversations_list']}"
        f"?offset={offset}&limit={limit}"
        f"&order=updated&is_archived={archived}&is_starred={starred}"
    )


def list_collection_scopes(
    *,
    include_archived: bool = False,
    include_starred: bool = False,
) -> list[tuple[bool, bool]]:
    """Return (is_archived, is_starred) query variants to enumerate."""
    scopes: list[tuple[bool, bool]] = [(False, False)]
    if include_archived:
        scopes.append((True, False))
    if include_starred:
        scopes.append((False, True))
    if include_archived and include_starred:
        scopes.append((True, True))
    return scopes


def parse_conversation_list_timestamp(raw: object) -> datetime | None:
    """Parse list-summary create_time/update_time (epoch number or ISO-8601 string)."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=UTC).replace(tzinfo=None)
        except (TypeError, ValueError, OSError):
            return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            if text.endswith("Z"):
                text = f"{text[:-1]}+00:00"
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is not None:
                return parsed.astimezone(UTC).replace(tzinfo=None)
            return parsed
        except ValueError:
            return None
    return None


def format_conversation_list_timestamp(raw: object) -> str:
    """YYYY-MM-DD display for dry-run output from epoch or ISO list timestamps."""
    parsed = parse_conversation_list_timestamp(raw)
    if parsed is None:
        return ""
    return parsed.date().isoformat()


def format_detail_path(conversation_id: str) -> str:
    safe_id = canonicalize_conversation_id(conversation_id)
    return ENDPOINTS["conversation_detail"].format(conversation_id=safe_id)


def detail_conversation_id(conv: dict[str, Any]) -> str:
    """Extract the canonical id from a conversation detail payload."""
    raw = conv.get("conversation_id") or conv.get("id")
    return canonicalize_conversation_id(raw, endpoint="conversation_detail")


def shape_summary(payload: Any, *, max_keys: int = 12) -> str:
    """Diagnostic helper — response shape only, no conversation text."""
    if payload is None:
        return "null"
    if isinstance(payload, dict):
        keys = sorted(payload.keys())[:max_keys]
        extra = len(payload) - len(keys)
        suffix = f" (+{extra} more)" if extra > 0 else ""
        return f"object keys={keys}{suffix}"
    if isinstance(payload, list):
        return f"array len={len(payload)}"
    return type(payload).__name__


__all__ = [
    "API_BASE",
    "BASE_URL",
    "ChatGPTSchemaError",
    "CONVERSATION_DETAIL_SCHEMA",
    "CONVERSATION_LIST_SCHEMA",
    "ENDPOINTS",
    "LIST_PAGE_SIZE",
    "MAX_RETRIES",
    "RETRY_BASE_DELAY_SEC",
    "SAFE_CONVERSATION_ID_RE",
    "canonicalize_conversation_id",
    "detail_conversation_id",
    "format_conversation_list_timestamp",
    "format_detail_path",
    "format_list_path",
    "list_collection_scopes",
    "parse_conversation_list_timestamp",
    "safe_validation_detail",
    "shape_summary",
    "validate_payload",
    "ValidationError",
]
