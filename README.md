# Mictlán

![Mictlán: the dreaming engine](docs/assets/banner.png)

> *Mictlán* — the Aztec land of the dead, reached by a nine-level journey. Here,
> the nightly journey each day's memories make to reach their durable rest.

The centralized **dreaming engine** — nightly memory consolidation for the whole
agent ecosystem. One engine, many thin per-agent adapters, one Obsidian Vault
(SSOT) served read-only by [`brain-mcp`](https://github.com/Skalas/brain-mcp).

Before `mictlan`, the dreaming code was scattered across the vault
(`_system/scripts/`), agent config (`~/.claude/commands/dream.md` and
`~/.codex/skills/dream/`), the Mac Mini
(Hermes `dream_cycle.py`), and an OpenClaw bundle — three agents drifting apart,
with the shared policy enforced by hand. `mictlan` is the one home. See
[`docs/adr/0001`](docs/adr/0001-centralize-dreaming-mictlan.md).

## The flow

```
many source-specific dreamers   →   common proposal schema   →   one semantic-dedup
(Claude Code · Hermes)               (mictlan.schema)            + human-approval gate   →   graph write
   fan-in of PROPOSALS, not of PROCESSING                          (node creation, with you)
```

- **Appends** to an existing note are the only auto-applyable output — and only
  when the envelope affirmatively marks them `durable` (the schema default is
  `False`: fail closed, held for human review).
- **New nodes / links** are always **propose-only** → reconciled by the
  resolution gate → approved by a human once. Mictlán never auto-builds the graph.
- **Exemption — `daily/`:** Hermes writes its own daily log
  (`daily/<date>.md`) directly. It's a Hermes-owned namespace of dated
  operational summaries, not graph knowledge, so it sits deliberately outside
  the single-writer contract. Everything else from Hermes goes through the sink.

## Architecture: engine vs adapter (à la `metate`)

```
mictlan/                 the engine — generic, installed once
├─ paths.py                single source of vault path resolution (MICTLAN_VAULT)
├─ policy.py               load the coexistence policy (fail-closed) + attribution headings
├─ ledger.py               sharded dedup ledger (per-host, union reads)
├─ schema.py               the common proposal envelope every dreamer emits
├─ proposals.py            semantic entity-resolution + approval-gate backlog
├─ inbox.py                drain the sink: validate, bridge safe appends, archive
├─ triage.py              standalone tag-cluster report over conversations/ (not in the pipeline)
├─ analyzer.py            vault I/O + idempotent apply path + digest prompts
├─ orchestrate.py        prepare / apply proposals
├─ lint.py               proposal lint (wikilink resolvability, dating)
├─ pending.py            aggregate still-pending proposals (journals) + held appends (sink)
├─ reindex.py            regenerate MOCs + sync frontmatter links:
├─ validate.py           schema conformance
└─ stagers/              one per source (claude_code, claude_web, cursor, codex_code, chatgpt_web, …)

adapters/                  thin per-agent: discover + parse → emit DreamProposal
├─ claude_code/           (uses skills/dream)
└─ hermes/                dream_cycle.py  (Telegram, Mac Mini) → emits to the sink

skills/dream/              the Claude Code /dream skill (installed to ~/.claude)
docs/adr/                  decision records
tests/
```

**One model across all dreamers:** `gemini-3.8-flash`, used exclusively by Hermes
and Claude Code. (OpenClaw/Nico was retired 2026-06-27; the fleet is now those two.)

## Governance stays in the vault

`mictlan` is engine code; the *rules* remain single files in the vault, served
by brain-MCP and read at every run:

- `dream-policy.md` — the single-consolidator contract (provenance, guardrails,
  ingest boundaries, sink, propose-only). Loaded via `mictlan.policy` (fail-closed).
- `_system/CLAUDE.md` — vault write conventions (doctrine).
- `architecture.md` — the topology map.

Edit the file, bump its version → every agent inherits it on its next run.

## Graph viewer

Obsidian's graph is useful as a smoke signal, but not as a working map. Mictlán
exports a concept-graph viewer during reindex, using the same frontmatter
`links:` data as the MOCs so the picture cannot drift from the engine:

```bash
make graph-viz
```

That writes `_index/graph-viz/graph.json` and `_index/graph-viz/index.html`
inside the vault, then serves the WebGL viewer on localhost. The viewer scopes
to concept notes only, colors by type, sizes by in-degree, fades stale notes,
marks orphans in red, marks compaction candidates in amber, previews note
markdown, and opens notes through `obsidian://open`.

## Installation

Prereqs: [`uv`](https://docs.astral.sh/uv/) and `git`. Set `MICTLAN_VAULT` if your
vault isn't at `~/Documents/Obsidian Vault`.

### One line (humans)

```bash
git clone git@github.com:Skalas/mictlan.git ~/github/skalas/mictlan && ~/github/skalas/mictlan/install.sh
```

Installs the engine (`uv sync`) and links the same Dream skill into Claude Code
and Codex. Use `/dream` in Claude Code or `$dream` in a new Codex session.

### Per agent harness

Each harness installs the same engine; only the entry point differs.

**Claude Code + Codex** (laptop) — engine + the shared Dream skill:

```bash
cd ~/github/skalas/mictlan && make install
```

Symlinks `~/.claude/commands/dream.md` and `~/.codex/skills/dream` to the
same repo-owned skill source. Claude Code exposes it as `/dream`; Codex exposes
it as `$dream` after starting a new session. The skill's steps call the engine
as `uv run --project ~/github/skalas/mictlan python -m mictlan.*`.

**Hermes** (Mac Mini) — its `dream_cycle.py` imports `mictlan`, so the package must be installed on the mini:

```bash
# on the Mac Mini, first time:
git clone git@github.com:Skalas/mictlan.git ~/github/skalas/mictlan
cd ~/github/skalas/mictlan && make install-hermes
```

Runs `uv sync` and symlinks `~/.hermes/scripts/dream_cycle.py` → the repo adapter. The nightly runner must invoke it through the project env:

```bash
uv run --project ~/github/skalas/mictlan python ~/.hermes/scripts/dream_cycle.py [YYYY-MM-DD]
```

> OpenClaw / Nico was retired on 2026-06-27 and is no longer part of the fleet.

### Updating the mini from the laptop

```bash
make deploy-mini      # ssh the mini → git pull → make install-hermes
make test             # uv run --extra dev pytest
```

### OpenAI ingestion (Codex + ChatGPT web)

Codex rollout sessions and ChatGPT web conversations stage into the same digest
pipeline as Claude Code, Claude Web, and Cursor.

**Codex** reads local rollout JSONL (no network):

```bash
uv run --project ~/github/skalas/mictlan python -m mictlan.stagers.codex_code --since 2026-05-01 --limit 50
```

Sessions live under `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` and stage to
`_system/ingestion/staging/codex-code/` with source `codex-jsonl`.

**ChatGPT web** uses a persistent Playwright profile (never stored in the vault):

```bash
uv sync --extra web
uv run --extra web playwright install chromium
uv run --extra web python -m mictlan.stagers.fetch_chatgpt_web --login   # one-time
uv run --extra web python -m mictlan.stagers.fetch_chatgpt_web --since 2026-05-01 --limit 50
uv run --extra web python -m mictlan.stagers.fetch_chatgpt_web --dry-run
```

Browser state: `~/.mictlan/chatgpt-web-browser` (owner-only). Normal collection runs
headlessly: the collector reads `/api/auth/session` through the persistent
profile and keeps derived `authorization` / `chatgpt-account-id` headers in
process memory only. Those values are never logged, staged, or persisted
separately. Use `--login` once to open a visible browser and refresh the saved
profile when auth expires.
Auth or schema failures stop collection with a re-login or contract-update
message; partial conversations are never staged.

**Nightly / Dream** uses the incremental path (`--since` + `--limit`) over the
last 7 days. For **historical backfill**, paginate the full sidebar inventory
and stage a fixed number of *new* conversations per run — resume is automatic
via staged files and the ledger (no offset checkpoint):

```bash
uv run --extra web python -m mictlan.stagers.fetch_chatgpt_web --backfill --dry-run
uv run --extra web python -m mictlan.stagers.fetch_chatgpt_web --backfill --batch-size 100
uv run --extra web python -m mictlan.stagers.fetch_chatgpt_web --backfill --include-archived --include-starred
```

Optional: `--max-detail-attempts N` caps detail fetches per run (default `3×` batch size).

Re-run the backfill command until `remaining_candidates_lower_bound=0`. Trivial
conversations are recorded in `_terminal_skip.json` (underscore-prefixed, ignored
by orchestrate) so they are not detail-fetched again. Schema errors and transient
fetch failures remain retryable and still count toward
`remaining_candidates_lower_bound`. Detail API work per run is capped by
`--max-detail-attempts` (default 3× `--batch-size`); only successful stages consume
the batch allowance.

**Limitation:** The collector ingests standard sidebar conversations only.
Conversations scoped inside ChatGPT Projects are not collected yet — the web
app routes those through separate project-specific API endpoints, which this
collector does not call.

## Status

v0.2 — single-consolidator cutover landed: Hermes emits `DreamProposal` envelopes
to the sink (Claude Code `/dream` is the sole vault writer, with the documented
`daily/` exemption above), the duplicate vault policy loader is deleted, and
OpenClaw/Nico is retired. The graph reprocess is a gated follow-up, tracked in
ADR 0001's follow-ups section (ADR 0002 to be written when it's picked up).
