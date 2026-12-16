# Sprint: OpenAI conversation ingestion

## Goal

Add first-class ingestion for Codex local sessions and ChatGPT web conversations so
OpenAI interactions enter the same Mictlan staging and consolidation pipeline as
Claude Code, Claude Web, and Cursor. Codex ingestion reads local rollout JSONL;
ChatGPT ingestion uses a persistent Playwright browser session and authenticated web
responses, without depending on delayed account exports.

## Scope

- Add a Codex JSONL stager for `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`.
- Add a ChatGPT Web parser and Playwright-backed fetcher modeled on the existing
  Claude Web collector.
- Keep provider-specific formats inside stagers and emit the existing normalized
  conversation-unit JSON shape.
- Register both staging sources with orchestration and ledger-key generation.
- Persist ChatGPT browser state only under `~/.mictlan`, never in the vault.
- Include visible user and assistant content while excluding system/developer
  instructions, reasoning, credentials, and raw tool outputs.
- Detect upstream authentication failures and response-schema drift explicitly.
- Document login, dry-run, incremental-fetch, and local Codex staging commands.

## Non-goals

- ChatGPT account-export ingestion.
- Downloading or copying ChatGPT attachments into the vault.
- DOM scraping as the primary conversation extraction mechanism.
- Importing hidden reasoning, system prompts, developer instructions, or raw tool
  outputs.
- Automatically discarding possible cross-source duplicates between ChatGPT and
  Codex; exact per-source ledger identity is sufficient for this sprint.

## Definition of Done

Both new sources can produce normalized staging files that the existing orchestrator
discovers and processes without provider-specific downstream branches. Repeated runs
are idempotent, credentials remain outside the vault, malformed or changed upstream
data fails closed, and the repository quality gate passes.

## Test Matrix

### T1: Codex rollout parsing

Given representative Codex rollout JSONL containing session metadata, user messages,
assistant commentary/final messages, reasoning records, function calls, tool outputs,
and malformed trailing input, the stager emits one normalized conversation containing
only visible user/assistant text, stable timestamps and provenance, plus aggregate tool
metrics. It must not expose developer/system content, reasoning, or tool output.

### T2: Codex discovery and idempotency

Codex session discovery traverses dated rollout directories, supports incremental
filtering and limits, skips trivial/active-incomplete sessions safely, and agrees with
the orchestrator's `codex-jsonl` ledger key so already processed sessions are not
restaged.

### T3: ChatGPT graph parsing

Given redacted ChatGPT conversation-response fixtures, the parser reconstructs the
selected branch from parent/current-node relationships, orders visible user and
assistant messages correctly, flattens supported text parts, and records unsupported
attachments or content types as metadata without ingesting their payloads.

### T4: ChatGPT authenticated collection

The Playwright collector supports headed `--login`, persistent browser state under
`~/.mictlan/chatgpt-web-browser`, paginated conversation discovery, detail fetching,
`--since`, `--limit`, and `--dry-run`. Authenticated requests use the persistent browser
context rather than copied credentials or a standalone HTTP client.

### T5: ChatGPT failure safety

Authentication failures stop collection with a re-login instruction; transient rate
limits/server errors use bounded retry/backoff; malformed or drifted list/detail
responses produce specific errors and never stage partial conversations. Diagnostic
output contains response shape information only, not conversation contents or auth
material.

### T6: Pipeline integration and documentation

The orchestrator discovers `codex-code` and `chatgpt-web` staging directories, ledger
keys are collision-safe and covered by agreement tests, existing Claude/Cursor behavior
remains unchanged, and README/CLI documentation describes setup and operation. The full
`make check` gate passes.

## Rollback

The new stagers and source registrations are additive. Rollback is a code revert; no
vault migration or destructive state change is required. Browser state under
`~/.mictlan/chatgpt-web-browser` can remain unused or be removed manually.
