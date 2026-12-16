#!/usr/bin/env python3
"""Stage Codex rollout JSONL sessions into ConversationUnit JSON files.

Parses ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl, extracts visible user and
assistant text, filters trivial or incomplete sessions, pre-greps candidate vault
entities, and writes one JSON file per session under
_system/ingestion/staging/codex-code/.

Usage:
    uv run python -m mictlan.stagers.codex_code
    uv run python -m mictlan.stagers.codex_code --since 2026-05-01 --limit 5
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from dataclasses import dataclass

from mictlan.analyzer import list_existing_aliases, list_existing_slugs
from mictlan.paths import VAULT
from mictlan.stagers._common import pre_grep_entities
from mictlan.stagers.claude_code import classify_mode

SESSIONS_ROOT = Path.home() / ".codex" / "sessions"
STAGING = VAULT / "_system" / "ingestion" / "staging" / "codex-code"


@dataclass(frozen=True)
class InjectedBlockRule:
    """Paired injected block: strip closed spans, then fail closed on unterminated opens."""

    name: str
    closed_pattern: re.Pattern[str]
    open_marker: str
    close_marker: str


def _tag_block_rule(tag: str) -> InjectedBlockRule:
    return InjectedBlockRule(
        tag,
        re.compile(rf"<{tag}>.*?</{tag}>", re.DOTALL | re.IGNORECASE),
        f"<{tag}>",
        f"</{tag}>",
    )


INJECTED_BLOCK_RULES: tuple[InjectedBlockRule, ...] = (
    InjectedBlockRule(
        "environment_context",
        re.compile(r"<environment_context>.*?</environment_context>", re.DOTALL | re.IGNORECASE),
        "<environment_context>",
        "</environment_context>",
    ),
    InjectedBlockRule(
        "user_instructions",
        re.compile(r"<user_instructions>.*?</user_instructions>", re.DOTALL | re.IGNORECASE),
        "<user_instructions>",
        "</user_instructions>",
    ),
    InjectedBlockRule(
        "agents_md",
        re.compile(r"# AGENTS\.md instructions.*?</INSTRUCTIONS>", re.DOTALL | re.IGNORECASE),
        "# AGENTS.md instructions",
        "</INSTRUCTIONS>",
    ),
    *(_tag_block_rule(tag) for tag in ("command-name", "command-message", "command-args")),
    *(
        _tag_block_rule(tag)
        for tag in ("local-command-stdout", "local-command-stderr", "local-command-caveat")
    ),
)

# Observed Codex rollout session ids: UUID-shaped hex segments.
SAFE_CODEX_SESSION_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

TRIVIAL_TOKENS = {"exit", "quit", "clear", "ok", "yes", "no", "thanks", "thank you"}
MIN_TURNS = 4
MIN_CHARS_TOTAL = 200
ACTIVE_GRACE_SECONDS = 300


class CodexSessionIdError(ValueError):
    """Session id from JSONL is outside the safe contract."""


def canonicalize_codex_session_id(raw: object) -> str:
    if not isinstance(raw, str):
        raise CodexSessionIdError("session id is not a string")
    candidate = raw.strip()
    if not candidate:
        raise CodexSessionIdError("session id is empty")
    if candidate in {".", ".."} or "/" in candidate or "\\" in candidate:
        raise CodexSessionIdError("session id contains path separators")
    if not SAFE_CODEX_SESSION_ID_RE.fullmatch(candidate):
        raise CodexSessionIdError("session id outside safe uuid format")
    return candidate


def staging_output_path(staging: Path, session_id: str) -> Path:
    safe_id = canonicalize_codex_session_id(session_id)
    staging_resolved = staging.resolve()
    out_path = (staging_resolved / f"{safe_id}.json").resolve()
    if out_path.parent != staging_resolved:
        raise CodexSessionIdError("resolved staging path escapes staging dir")
    return out_path


def extract_text_parts(content: list | None, *, assistant: bool) -> str:
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type") or ""
        if assistant and btype == "output_text":
            text = (block.get("text") or "").strip()
            if text:
                parts.append(text)
        elif not assistant and btype == "input_text":
            text = (block.get("text") or "").strip()
            if text:
                parts.append(text)
    return "\n\n".join(parts).strip()


def _strip_unterminated_block(text: str, open_tag: str, close_tag: str) -> str:
    """Fail closed: drop from an unclosed open tag through end of string."""
    lower_text = text.lower()
    open_at = lower_text.find(open_tag.lower())
    if open_at == -1:
        return text
    if close_tag.lower() in lower_text[open_at:]:
        return text
    return text[:open_at].rstrip()


def _sanitize_injected_blocks(text: str, rules: tuple[InjectedBlockRule, ...]) -> str:
    for rule in rules:
        text = rule.closed_pattern.sub("", text)
    for rule in rules:
        text = _strip_unterminated_block(text, rule.open_marker, rule.close_marker)
    return text


def clean_user_content(content: str) -> str:
    if not isinstance(content, str):
        content = str(content)
    return _sanitize_injected_blocks(content, INJECTED_BLOCK_RULES).strip()


def count_codex_tool(payload: dict) -> tuple[int, int]:
    """Return (file_mutations, other_tool_calls) for Codex tool events."""
    ptype = payload.get("type")
    if ptype in ("function_call", "custom_tool_call", "tool_search_call", "web_search_call"):
        name = payload.get("name") or ptype
        if name in {"Write", "Edit", "apply_patch", "create_file", "edit_file"}:
            return 1, 0
        return 0, 1
    return 0, 0


def session_id_from_path(path: Path) -> str:
    stem = path.stem
    if stem.startswith("rollout-"):
        return stem[len("rollout-") :]
    return stem


def discover_codex_rollouts() -> list[Path]:
    files: list[Path] = []
    if not SESSIONS_ROOT.exists():
        return files
    for path in SESSIONS_ROOT.glob("*/*/*/rollout-*.jsonl"):
        if path.is_file():
            files.append(path)
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def is_session_active(path: Path) -> bool:
    """Skip sessions still being written or without a terminal task_complete."""
    age = datetime.now(tz=timezone.utc).timestamp() - path.stat().st_mtime
    if age < ACTIVE_GRACE_SECONDS:
        return True
    last_event: str | None = None
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "event_msg":
                last_event = (ev.get("payload") or {}).get("type")
    return last_event != "task_complete"


def parse_session(path: Path) -> dict | None:
    session_id: str | None = None
    cwd: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    turns: list[dict] = []
    file_mutations = 0
    other_tool_calls = 0

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue

            ts = ev.get("timestamp")
            etype = ev.get("type")

            if etype == "session_meta":
                meta = ev.get("payload") or {}
                session_id = meta.get("id") or session_id
                cwd = meta.get("cwd") or cwd
                started_at = started_at or meta.get("timestamp") or ts
                continue

            if etype != "response_item":
                continue

            payload = ev.get("payload") or {}
            ptype = payload.get("type")

            if ptype in ("function_call", "function_call_output", "custom_tool_call",
                         "custom_tool_call_output", "tool_search_call", "tool_search_output",
                         "web_search_call", "reasoning"):
                if ptype.endswith("_call") or ptype == "function_call":
                    mut, other = count_codex_tool(payload)
                    file_mutations += mut
                    other_tool_calls += other
                continue

            if ptype != "message":
                continue

            role = payload.get("role")
            if role == "developer":
                continue
            if role not in ("user", "assistant"):
                continue

            if role == "user":
                text = extract_text_parts(payload.get("content"), assistant=False)
                text = clean_user_content(text)
                if not text or text.lower() in TRIVIAL_TOKENS or len(text) < 4:
                    continue
                turns.append({"role": "user", "content": text, "timestamp": ts})
            else:
                text = extract_text_parts(payload.get("content"), assistant=True)
                if not text:
                    continue
                turns.append({"role": "assistant", "content": text, "timestamp": ts})

            if ts:
                started_at = started_at or ts
                ended_at = ts

    if not session_id:
        session_id = session_id_from_path(path)

    try:
        session_id = canonicalize_codex_session_id(session_id)
    except CodexSessionIdError:
        return None

    if len(turns) < MIN_TURNS:
        return None
    total_chars = sum(len(t["content"]) for t in turns)
    if total_chars < MIN_CHARS_TOTAL:
        return None

    user_turns = sum(1 for t in turns if t["role"] == "user")
    user_chars = sum(len(t["content"]) for t in turns if t["role"] == "user")
    title = next((t["content"][:120].replace("\n", " ") for t in turns if t["role"] == "user"), "")

    return {
        "source": "codex-jsonl",
        "source_id": session_id,
        "session_id": session_id,
        "cwd": cwd,
        "started_at": started_at,
        "ended_at": ended_at,
        "title": title,
        "turn_count": len(turns),
        "total_chars": total_chars,
        "file_mutations": file_mutations,
        "tool_calls": other_tool_calls,
        "mode": classify_mode(file_mutations, user_turns, user_chars),
        "turns": turns,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="ISO date — skip sessions ended before this", default=None)
    ap.add_argument("--limit", type=int, default=None, help="Only stage the N newest sessions")
    ap.add_argument("--clean", action="store_true", help="Wipe staging/codex-code before run")
    args = ap.parse_args()

    if args.clean and STAGING.exists():
        for p in STAGING.glob("*.json"):
            p.unlink()
    STAGING.mkdir(parents=True, exist_ok=True)

    aliases = list_existing_aliases()
    slugs = list_existing_slugs()

    import mictlan.ledger as _ledger

    ledger_keys: set[str] = _ledger.ledger_keys(VAULT)

    staged = 0
    skipped = 0
    ledgered = 0
    active = 0
    total = 0
    since_dt = args.since

    for path in discover_codex_rollouts():
        total += 1
        if args.limit and staged >= args.limit:
            break
        if is_session_active(path):
            active += 1
            continue
        unit = parse_session(path)
        if not unit:
            skipped += 1
            continue
        if since_dt and unit.get("ended_at"):
            if unit["ended_at"][: len(since_dt)] < since_dt:
                skipped += 1
                continue
        short = unit["source_id"].replace("-", "")[:8]
        if f"codex-jsonl:{short}" in ledger_keys:
            ledgered += 1
            continue
        try:
            out_path = staging_output_path(STAGING, unit["source_id"])
        except CodexSessionIdError:
            skipped += 1
            continue
        unit["candidate_entities"] = pre_grep_entities(unit, aliases, slugs)
        out_path.write_text(json.dumps(unit, ensure_ascii=False, indent=2), encoding="utf-8")
        staged += 1

    print(
        f"scanned={total} staged={staged} skipped={skipped} "
        f"active_incomplete={active} already_ledgered={ledgered}"
    )
    print("staging dir: _system/ingestion/staging/codex-code/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
