"""Tests for the pending backlog — held appends and disposition parsing."""

import json
import sys

import pytest

import mictlan.pending as pending


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    for name in ("notes", "dreams", "inbox"):
        (tmp_path / name).mkdir()
        monkeypatch.setattr(pending, f"{name.upper()}_DIR", str(tmp_path / name))

    def _run(*args):
        monkeypatch.setattr(sys, "argv", ["pending", *args])
        pending.main()
        return json.loads(capsys.readouterr().out)

    return tmp_path, _run


def _held(slug, content, day="2026-12-01"):
    return {"target_slug": slug, "section_date": day, "content": content, "durable": True}


def _write_held(root, items, day="2026-12-01", **extra):
    (root / "inbox" / f"held-{day}.json").write_text(
        json.dumps({"held_appends": items, **extra}), encoding="utf-8")


def test_held_append_is_reported_with_its_alias_target(run):
    root, go = run
    (root / "notes" / "atlas-core.md").write_text("---\naliases: [Nimbus]\n---\nx\n", encoding="utf-8")
    _write_held(root, [_held("nimbus", "insight")])
    out = go()
    assert out["held_count"] == 1
    assert out["held"][0]["resolves_to"] == "atlas-core"


def test_held_append_settles_by_disposition_or_by_landing(run):
    root, go = run
    (root / "notes" / "zeta.md").write_text("# G\n\nalready   landed\ntext\n", encoding="utf-8")
    _write_held(root, [_held("a", "one"), _held("b", "two"), _held("c", "already landed text")],
                dispositions={"a@2026-12-01": "rejected"})
    out = go()
    assert [h["slug"] for h in out["held"]] == ["b"]
    _write_held(root, [_held("b", "two")], dispositions={out["held"][0]["id"]: "folded"})
    assert go()["held_count"] == 0


def test_same_item_held_twice_counts_once(run):
    root, go = run
    _write_held(root, [_held("a", "one")])
    _write_held(root, [_held("a", "one")], day="2026-12-07")
    assert go()["held_count"] == 1


def test_alias_and_bold_h3_dispositions_settle_nodes(run):
    root, go = run
    (root / "notes" / "atlas-core.md").write_text("---\naliases: [nimbus]\n---\nx\n", encoding="utf-8")
    (root / "dreams" / "2026-09-03.md").write_text(
        "## Proposed new note stubs\n- Suggested slug: `nimbus`\n- Suggested slug: `noise-kit`\n"
        "- Suggested slug: `real-one`\n", encoding="utf-8")
    (root / "dreams" / "2026-09-29.md").write_text(
        "### Backlog review\n- `noise-kit` (3×) → **rejected**\n", encoding="utf-8")
    assert [p["slug"] for p in go()["pending"]] == ["real-one"]
