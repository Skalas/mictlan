"""Parse ChatGPT backend-api conversation responses into ConversationUnit shape."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from mictlan.stagers.chatgpt_contract import (
    CONVERSATION_DETAIL_SCHEMA,
    ChatGPTSchemaError,
    detail_conversation_id,
    validate_payload,
)

MIN_TURNS = 4
MIN_CHARS_TOTAL = 300
TRIVIAL_TOKENS = {"hi", "hello", "test", "thanks", "ok", "yes", "no"}

SUPPORTED_TEXT_TYPES = {"text", "code"}
UNSUPPORTED_CONTENT_TYPES = {
    "image",
    "image_asset_pointer",
    "audio",
    "video",
    "file",
    "multimodal_text",
    "model_editable_context",
    "thoughts",
    "reasoning_recap",
    "execution_output",
    "tether_browsing_display",
}


def _ts_iso(val: Any) -> str | None:
    if val is None:
        return None
    try:
        return datetime.fromtimestamp(float(val), tz=UTC).isoformat()
    except (TypeError, ValueError):
        return str(val)


VISIBLE_RECIPIENT = "all"
HIDDEN_METADATA_KEYS = (
    "visually_hidden",
    "non_visible_recipient",
    "tool_role",
)


def _message_visibility(message: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    metadata = message.get("metadata") or {}
    if metadata.get("is_visually_hidden_from_conversation"):
        reasons.append("visually_hidden")
    role = (message.get("author") or {}).get("role")
    if role == "tool":
        reasons.append("tool_role")
    recipient = message.get("recipient")
    if recipient is not None and recipient != VISIBLE_RECIPIENT:
        reasons.append("non_visible_recipient")
    if reasons:
        return False, reasons
    return True, []


def _walk_parent_branch(mapping: dict[str, Any], current: str) -> list[str]:
    branch_path: list[str] = []
    walk_id: str | None = current
    seen_parents: set[str] = set()
    while walk_id and walk_id in mapping:
        if walk_id in seen_parents:
            raise ChatGPTSchemaError("conversation_detail", "mapping contains a parent cycle")
        seen_parents.add(walk_id)
        branch_path.append(walk_id)
        walk_id = mapping[walk_id].get("parent")
    return list(reversed(branch_path))


def _walk_child_branch(mapping: dict[str, Any]) -> list[str]:
    root_id = None
    children: dict[str, list[str]] = {}
    for map_node_id, node in mapping.items():
        parent = node.get("parent")
        if parent is None:
            root_id = map_node_id
        elif parent:
            children.setdefault(parent, []).append(map_node_id)
    if not root_id:
        return []

    branch_path: list[str] = []
    walk_id: str | None = root_id
    seen_children: set[str] = set()
    while walk_id:
        if walk_id in seen_children:
            raise ChatGPTSchemaError("conversation_detail", "mapping contains a child cycle")
        seen_children.add(walk_id)
        branch_path.append(walk_id)
        node = mapping.get(walk_id) or {}
        kids = node.get("children") or children.get(walk_id) or []
        walk_id = kids[0] if kids else None
    return branch_path


def walk_active_branch(conv: dict[str, Any]) -> list[str]:
    """Return node ids on the selected branch from current_node to root."""
    mapping = conv.get("mapping") or {}
    if not mapping:
        return []

    current = conv.get("current_node")
    if current and current in mapping:
        return _walk_parent_branch(mapping, current)

    return _walk_child_branch(mapping)


def flatten_message_text(content: dict[str, Any]) -> tuple[str, list[str]]:
    """Flatten supported text parts; record unsupported content types."""
    unsupported: list[str] = []
    ctype = content.get("content_type") or "text"
    parts = content.get("parts") or []

    if ctype in UNSUPPORTED_CONTENT_TYPES:
        unsupported.append(ctype)
        return "", unsupported

    if ctype not in SUPPORTED_TEXT_TYPES and ctype != "text":
        unsupported.append(ctype)
        return "", unsupported

    texts: list[str] = []
    for part in parts:
        if isinstance(part, str):
            if part.strip():
                texts.append(part.strip())
        elif isinstance(part, dict):
            if "asset_pointer" in part or part.get("content_type") in UNSUPPORTED_CONTENT_TYPES:
                unsupported.append(part.get("content_type") or "asset_pointer")
                continue
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())

    return "\n\n".join(texts).strip(), unsupported


def parse_conversation(conv: dict[str, Any]) -> dict | None:
    """Parse a ChatGPT conversation detail payload into a ConversationUnit dict."""
    validate_payload("conversation_detail", CONVERSATION_DETAIL_SCHEMA, conv)

    mapping = conv.get("mapping") or {}
    path = walk_active_branch(conv)
    turns: list[dict] = []
    unsupported_types: list[str] = []
    hidden_counts: dict[str, int] = {}
    started_at: str | None = None
    ended_at: str | None = None

    for node_id in path:
        node = mapping.get(node_id) or {}
        message = node.get("message")
        if not message:
            continue
        visible, hidden_reasons = _message_visibility(message)
        if not visible:
            for reason in hidden_reasons:
                hidden_counts[reason] = hidden_counts.get(reason, 0) + 1
            continue
        author = message.get("author") or {}
        role = author.get("role")
        if role not in ("user", "assistant"):
            continue
        content = message.get("content") or {}
        text, bad = flatten_message_text(content)
        unsupported_types.extend(bad)
        if not text or text.lower() in TRIVIAL_TOKENS or len(text) < 3:
            continue
        ts = _ts_iso(message.get("create_time"))
        turns.append({"role": role, "content": text, "timestamp": ts})
        if ts:
            started_at = started_at or ts
            ended_at = ts

    if len(turns) < MIN_TURNS:
        return None
    total_chars = sum(len(t["content"]) for t in turns)
    if total_chars < MIN_CHARS_TOTAL:
        return None

    conv_id = detail_conversation_id(conv)
    title = (conv.get("title") or "").strip()
    if not title:
        title = next((t["content"][:120].replace("\n", " ") for t in turns if t["role"] == "user"), "")

    unit: dict[str, Any] = {
        "source": "chatgpt-web",
        "source_id": conv_id,
        "uuid": conv_id,
        "title": title,
        "started_at": started_at or _ts_iso(conv.get("create_time")),
        "ended_at": ended_at or _ts_iso(conv.get("update_time")),
        "turn_count": len(turns),
        "total_chars": total_chars,
        "turns": turns,
    }
    if unsupported_types:
        unit["unsupported_content_types"] = sorted(set(unsupported_types))
    if hidden_counts:
        unit["hidden_message_counts"] = hidden_counts
    return unit


__all__ = [
    "ChatGPTSchemaError",
    "flatten_message_text",
    "parse_conversation",
    "walk_active_branch",
]
