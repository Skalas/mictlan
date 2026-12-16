"""Tests for the sink drain — envelope validation + safe-append bridging."""

import json
from datetime import date

from mictlan.inbox import bridge_safe_appends, drain, load_envelopes
from mictlan.schema import DreamProposal, NodeProposal, NoteType, SectionAppend

AGENTS = {"Claude Code", "Hermes"}
GUARDRAILS = {"wedding", "salud-personal"}
GUARD_PREFIXES = ("legal-", "financial-", "salud-", "health-")


def _is_guardrailed(slug: str) -> bool:
    return slug in GUARDRAILS or any(slug.startswith(p) for p in GUARD_PREFIXES)


def _envelope(agent="Hermes", appends=None, nodes=None):
    return DreamProposal(
        agent=agent, target_date=date(2026, 7, 3), policy_version=2,
        appends=appends or [], proposed_nodes=nodes or [],
    )


def _append(slug, marker="<!-- src:hermes:2026-07-03 -->", durable=True, guardrail_hit=False):
    return SectionAppend(
        target_slug=slug, section_date=date(2026, 7, 3),
        content="x", source_marker=marker, durable=durable, guardrail_hit=guardrail_hit,
    )


# ---------- load_envelopes (T3) ----------


def test_valid_envelope_loads(tmp_path):
    (tmp_path / "hermes-2026-07-03.json").write_text(
        _envelope(appends=[_append("goes")]).model_dump_json(), encoding="utf-8"
    )
    res = load_envelopes(tmp_path, AGENTS)
    assert len(res.proposals) == 1 and not res.errors


def test_malformed_json_is_skipped_not_fatal(tmp_path):
    (tmp_path / "hermes-2026-07-03.json").write_text("{not json", encoding="utf-8")
    res = load_envelopes(tmp_path, AGENTS)
    assert not res.proposals and len(res.errors) == 1


def test_schema_invalid_is_skipped(tmp_path):
    (tmp_path / "bad.json").write_text(json.dumps({"agent": "Hermes"}), encoding="utf-8")
    res = load_envelopes(tmp_path, AGENTS)
    assert not res.proposals and len(res.errors) == 1


def test_unregistered_agent_rejected(tmp_path):
    (tmp_path / "nico-2026-07-03.json").write_text(
        _envelope(agent="Nico", appends=[_append("goes")]).model_dump_json(), encoding="utf-8"
    )
    res = load_envelopes(tmp_path, AGENTS)
    assert not res.proposals and "unregistered agent" in res.errors[0]


def test_absent_inbox_is_noop(tmp_path):
    res = load_envelopes(tmp_path / "does-not-exist", AGENTS)
    assert not res.proposals and not res.errors


# ---------- bridge_safe_appends (T4) ----------


def test_safe_append_when_target_exists():
    prop = _envelope(appends=[_append("goes")])
    applied, held = bridge_safe_appends(prop, existing_slugs={"goes"}, is_guardrailed=_is_guardrailed)
    assert len(applied) == 1 and not held
    assert applied[0].source == "hermes" and applied[0].source_id == "2026-07-03"


def test_missing_target_is_held():
    prop = _envelope(appends=[_append("ghost")])
    applied, held = bridge_safe_appends(prop, existing_slugs=set(), is_guardrailed=_is_guardrailed)
    assert not applied and len(held) == 1


def test_guardrailed_slug_is_held():
    prop = _envelope(appends=[_append("wedding")])
    applied, held = bridge_safe_appends(prop, existing_slugs={"wedding"}, is_guardrailed=_is_guardrailed)
    assert not applied and len(held) == 1


def test_ephemeral_append_is_held():
    prop = _envelope(appends=[_append("goes", durable=False)])
    applied, held = bridge_safe_appends(prop, existing_slugs={"goes"}, is_guardrailed=_is_guardrailed)
    assert not applied and len(held) == 1


def test_marker_falls_back_to_agent_when_unparseable():
    prop = _envelope(appends=[_append("goes", marker="just a signature")])
    applied, _ = bridge_safe_appends(prop, existing_slugs={"goes"}, is_guardrailed=_is_guardrailed)
    # source falls back to the agent slug; source_id is a content hash (not the bare date)
    assert applied[0].source == "hermes" and applied[0].source_id != "2026-07-03"


def test_markerless_same_note_same_day_do_not_collide():
    a1 = SectionAppend(target_slug="goes", section_date=date(2026, 7, 3),
                       content="first insight", source_marker="sig", durable=True)
    a2 = SectionAppend(target_slug="goes", section_date=date(2026, 7, 3),
                       content="second insight", source_marker="sig", durable=True)
    prop = _envelope(appends=[a1, a2])
    applied, _ = bridge_safe_appends(prop, existing_slugs={"goes"}, is_guardrailed=_is_guardrailed)
    # distinct content → distinct idempotency keys → neither is silently dropped
    assert len(applied) == 2
    assert applied[0].source_id != applied[1].source_id


# ---------- drain (T4 end to end, node routing) ----------


def test_drain_routes_nodes_to_review_without_search(tmp_path):
    env = _envelope(
        appends=[_append("goes")],
        nodes=[NodeProposal(name="New Co", slug="new-co", type=NoteType.person)],
    )
    (tmp_path / "hermes-2026-07-03.json").write_text(env.model_dump_json(), encoding="utf-8")
    res = drain(tmp_path, AGENTS, existing_slugs={"goes"}, is_guardrailed=_is_guardrailed, search=None)
    assert len(res.graph_update.appends) == 1
    assert res.backlog.review and not res.backlog.create  # never auto-create without dedup

# ---------- drain lifecycle: archive + merge (T5) ----------


def test_confirmed_drain_archives_processed_and_quarantines_rejected(tmp_path):
    from mictlan.inbox import _archive_envelopes

    good = tmp_path / "hermes-2026-07-03.json"
    good.write_text(_envelope(appends=[_append("goes")]).model_dump_json(), encoding="utf-8")
    bad = tmp_path / "rogue-2026-07-03.json"
    bad.write_text("{not json", encoding="utf-8")

    result = drain(tmp_path, AGENTS, existing_slugs={"goes"}, is_guardrailed=_is_guardrailed)
    moved = _archive_envelopes(tmp_path, result)

    assert moved == {"archived": 1, "rejected": 1}
    assert (tmp_path / "archive" / good.name).exists() and not good.exists()
    assert (tmp_path / "rejected" / bad.name).exists() and not bad.exists()
    # next drain starts empty
    rerun = drain(tmp_path, AGENTS, existing_slugs={"goes"}, is_guardrailed=_is_guardrailed)
    assert not rerun.graph_update.appends and not rerun.errors


def test_persist_review_merges_same_day_instead_of_clobbering(tmp_path):
    from mictlan.inbox import _persist_review
    from mictlan.inbox import DrainResult
    from mictlan.analyzer import GraphUpdate

    r1 = DrainResult(graph_update=GraphUpdate(), held=[_append("wedding", guardrail_hit=True)])
    r2 = DrainResult(graph_update=GraphUpdate(), held=[_append("legal-case", guardrail_hit=True)])
    _persist_review(tmp_path, "2026-07-03", r1)
    _persist_review(tmp_path, "2026-07-03", r2)

    payload = json.loads((tmp_path / "held-2026-07-03.json").read_text(encoding="utf-8"))
    slugs = {a["target_slug"] for a in payload["held_appends"]}
    assert slugs == {"wedding", "legal-case"}
    # re-persisting the same result stays deduped
    _persist_review(tmp_path, "2026-07-03", r2)
    payload = json.loads((tmp_path / "held-2026-07-03.json").read_text(encoding="utf-8"))
    assert len(payload["held_appends"]) == 2


# ---------- alias routing ----------

ALIASES = {"nimbus": "atlas-core", "atlas": "atlas-core", "big party": "wedding", "wedding": "party"}


def test_alias_routes_to_note_with_its_own_marker():
    prop = _envelope(appends=[_append("nimbus"), _append("Atlas")])
    applied, held = bridge_safe_appends(prop, {"atlas-core"}, _is_guardrailed, ALIASES)
    assert not held
    assert [a.target_slug for a in applied] == ["atlas-core", "atlas-core"]
    assert [a.source_id for a in applied] == ["2026-07-03-nimbus", "2026-07-03-Atlas"]


def test_exact_slug_wins_over_alias():
    applied, _ = bridge_safe_appends(
        _envelope(appends=[_append("zeta")]), {"zeta", "other"}, _is_guardrailed, {"zeta": "other"}
    )
    assert applied[0].target_slug == "zeta" and applied[0].source_id == "2026-07-03"


def test_guardrail_checked_on_both_sides_of_the_alias():
    prop = _envelope(appends=[_append("big party"), _append("wedding")])
    applied, held = bridge_safe_appends(
        prop, existing_slugs={"party"}, is_guardrailed=_is_guardrailed, aliases=ALIASES
    )
    assert not applied and len(held) == 2


def test_redirected_and_direct_appends_same_day_both_land_once(tmp_path, monkeypatch):
    import mictlan.analyzer as analyzer

    for name in ("VAULT", "NOTES", "CONVERSATIONS", "STATE_PATH", "RECIPE_PATH"):
        monkeypatch.setattr(analyzer, name, getattr(analyzer, name))  # restore after bind
    note = tmp_path / "notes" / "atlas-core.md"
    note.parent.mkdir()
    note.write_text("---\nid: atlas-core\naliases: [Nimbus]\n---\n\n# Atlas\n", encoding="utf-8")
    analyzer.bind_vault(tmp_path)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    via_alias = _append("nimbus").model_copy(update={"content": "from alias"})
    direct = _append("atlas-core").model_copy(update={"content": "from slug"})
    (inbox / "hermes-2026-07-03.json").write_text(
        _envelope(appends=[via_alias, direct]).model_dump_json(), encoding="utf-8"
    )
    result = drain(
        inbox, AGENTS, analyzer.list_existing_slugs(), _is_guardrailed,
        aliases=analyzer.unique_aliases(analyzer.NOTES),
    )
    assert result.redirected == ["nimbus -> atlas-core"]
    analyzer.apply(result.graph_update, today="2026-07-04")
    analyzer.apply(result.graph_update, today="2026-07-04")  # idempotent re-run
    text = note.read_text(encoding="utf-8")
    assert text.count("from alias") == 1 and text.count("from slug") == 1


def test_alias_shared_by_two_notes_is_not_routable(tmp_path):
    from mictlan.analyzer import unique_aliases

    (tmp_path / "gala.md").write_text("---\naliases: [Gala 2027, Fiesta]\n---\nx\n", encoding="utf-8")
    (tmp_path / "gala-2027.md").write_text("---\naliases: [gala 2027]\n---\nx\n", encoding="utf-8")
    assert unique_aliases(tmp_path) == {"fiesta": "gala"}


def test_proposed_node_matching_an_alias_folds():
    from mictlan.proposals import resolve_nodes

    env = _envelope(nodes=[NodeProposal(name="Nimbus", slug="nimbus", type=NoteType.project)])
    backlog = resolve_nodes([env], {"atlas-core"}, aliases=ALIASES)
    assert [n.resolves_to_existing for n in backlog.fold] == ["atlas-core"]
