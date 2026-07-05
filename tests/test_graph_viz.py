from datetime import date

from mictlan.graph_viz import build_graph, export_graph


TODAY = date(2026, 7, 4)


def test_build_graph_uses_reindex_notes_and_scopes_to_concepts():
    notes = [
        {
            "id": "alpha",
            "type": "project",
            "updated": "2026-07-01",
            "_path": "notes/alpha.md",
            "_appends": 2,
            "_preview": "# Alpha\n\nBody",
        },
        {"id": "beta", "type": "topic", "updated": "2026-06-01", "_path": "notes/beta.md"},
        {"id": "book-dune", "type": "ref", "kind": "book", "_path": "library/books/book-dune.md"},
        {"id": "chat", "type": "conversation", "_path": "conversations/chat.md"},
        {"id": "day", "type": "daily", "_path": "daily/day.md"},
    ]
    outgoing = {"alpha": {"beta", "book-dune", "chat"}, "beta": set()}

    graph = build_graph(notes, outgoing, today=TODAY)

    assert graph["stats"]["nodes"] == 2
    assert graph["stats"]["edges"] == 1
    assert {node["id"] for node in graph["nodes"]} == {"alpha", "beta"}
    assert graph["edges"] == [{"source": "alpha", "target": "beta"}]
    alpha = next(node for node in graph["nodes"] if node["id"] == "alpha")
    assert alpha["preview"] == "# Alpha\n\nBody"


def test_build_graph_marks_health_overlay_fields():
    notes = [
        {"id": "hub", "type": "topic", "updated": "2026-07-01", "_appends": 0},
        {"id": "old", "type": "project", "updated": "2026-03-01", "_appends": 0},
        {"id": "pile", "type": "topic", "updated": "2026-07-01", "_appends": 11},
        {"id": "lonely", "type": "person", "updated": "2026-07-01", "_appends": 0},
    ]
    outgoing = {"old": {"hub"}, "pile": {"hub"}}

    graph = build_graph(notes, outgoing, today=TODAY)
    by_id = {node["id"]: node for node in graph["nodes"]}

    assert by_id["hub"]["in_degree"] == 2
    assert by_id["hub"]["size"] > by_id["old"]["size"]
    assert by_id["old"]["opacity"] == 0.22
    assert by_id["pile"]["compaction"] is True
    assert by_id["lonely"]["orphan"] is True
    assert graph["stats"]["compaction"] == 1
    assert graph["stats"]["orphans"] == 1


def test_export_graph_writes_json_and_webgl_html(tmp_path):
    notes = [{"id": "alpha", "type": "topic", "updated": "2026-07-01", "_path": "notes/alpha.md"}]
    index = export_graph(notes, {}, tmp_path, today=TODAY, vault_name="Vault")

    html = index.read_text(encoding="utf-8")
    assert (tmp_path / "graph.json").exists()
    assert 'fetch("./graph.json")' in html
    assert "three@0.183.0" in html
    assert "markdown-preview" in html
    assert "function renderMarkdown" in html
    assert "obsidian://open" in html
