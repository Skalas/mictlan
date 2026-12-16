#!/usr/bin/env python3
"""Export and serve the Mictlan concept graph viewer."""

from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import math
import socketserver
import sys
import webbrowser
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

from mictlan.paths import VAULT
from mictlan.reindex import COMPACTION_APPEND_THRESHOLD, collect, sync_links

VIEWER_DIRNAME = "graph-viz"
GRAPH_JSON = "graph.json"
CONCEPT_TYPES = ("project", "topic", "ref", "person", "org")
TYPE_COLORS = {
    "project": "#45a7ff",
    "topic": "#35d07f",
    "ref": "#d9c75f",
    "person": "#ff8c6b",
    "org": "#b08cff",
}
TYPE_ORDER = ("project", "topic", "ref", "person", "org")
FRESH_DAYS = 30
GHOST_DAYS = 90


def build_graph(
    notes: list[dict[str, Any]],
    outgoing: dict[str, set[str]],
    today: date | None = None,
    vault_name: str = "Obsidian Vault",
) -> dict[str, Any]:
    """Return viewer-ready concept graph data from reindex's canonical inputs."""
    today = today or date.today()
    concept = {
        str(note["id"]): note
        for note in notes
        if note.get("type") in CONCEPT_TYPES
        and not note.get("kind")
        and note.get("status") != "archived"
    }

    incoming: Counter[str] = Counter()
    edges: list[dict[str, str]] = []
    for raw_source, targets in sorted(outgoing.items(), key=lambda item: str(item[0])):
        source = str(raw_source)
        if source not in concept:
            continue
        for target in sorted(str(target) for target in targets):
            if target not in concept:
                continue
            incoming[target] += 1
            edges.append({"source": source, "target": target})

    nodes: list[dict[str, Any]] = []
    for slug, note in sorted(concept.items()):
        in_degree = incoming[slug]
        out_degree = sum(1 for target in outgoing.get(slug, set()) if str(target) in concept)
        age = _days_since_update(note, today)
        appends = int(note.get("_appends") or 0)
        node = {
            "id": slug,
            "label": _label(note, slug),
            "type": note.get("type"),
            "status": note.get("status") or "active",
            "path": note.get("_path") or f"notes/{slug}.md",
            "preview": note.get("_preview") or "",
            "tags": note.get("tags") or [],
            "updated": str(note.get("updated") or "")[:10],
            "age_days": age,
            "in_degree": in_degree,
            "out_degree": out_degree,
            "degree": in_degree + out_degree,
            "appends": appends,
            "orphan": in_degree == 0 and out_degree == 0,
            "compaction": appends >= COMPACTION_APPEND_THRESHOLD,
        }
        node["size"] = round(5 + math.sqrt(in_degree + 1) * 4.2, 3)
        node["opacity"] = _freshness_opacity(age)
        node["color"] = TYPE_COLORS.get(str(node["type"]), "#8fa1b7")
        nodes.append(node)

    _assign_stable_positions(nodes)
    groups = Counter(str(node["type"]) for node in nodes)
    return {
        "schema": "mictlan.concept_graph.v1",
        "generated": today.isoformat(),
        "vault_name": vault_name,
        "stats": {
            "nodes": len(nodes),
            "edges": len(edges),
            "orphans": sum(1 for node in nodes if node["orphan"]),
            "compaction": sum(1 for node in nodes if node["compaction"]),
            "ghosts": sum(1 for node in nodes if (node["age_days"] or 0) >= GHOST_DAYS),
            "groups": dict(sorted(groups.items())),
        },
        "nodes": nodes,
        "edges": edges,
    }


def export_graph(
    notes: list[dict[str, Any]],
    outgoing: dict[str, set[str]],
    output_dir: Path,
    today: date | None = None,
    vault_name: str = "Obsidian Vault",
) -> Path:
    graph = build_graph(notes, outgoing, today=today, vault_name=vault_name)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / GRAPH_JSON).write_text(json.dumps(graph, indent=2, sort_keys=True), encoding="utf-8")
    (output_dir / "index.html").write_text(HTML, encoding="utf-8")
    return output_dir / "index.html"


def _label(note: dict[str, Any], slug: str) -> str:
    aliases = note.get("aliases") or []
    if isinstance(aliases, list) and aliases:
        return str(aliases[0])
    return str(note.get("title") or note.get("name") or slug.replace("-", " ").title())


def _days_since_update(note: dict[str, Any], today: date) -> int | None:
    raw = str(note.get("updated") or "")[:10]
    try:
        return (today - date.fromisoformat(raw)).days
    except ValueError:
        return None


def _freshness_opacity(age: int | None) -> float:
    if age is None or age <= FRESH_DAYS:
        return 1.0
    if age >= GHOST_DAYS:
        return 0.22
    progress = (age - FRESH_DAYS) / (GHOST_DAYS - FRESH_DAYS)
    return round(1.0 - progress * 0.78, 3)


def _hash_unit(value: str) -> float:
    digest = hashlib.sha1(value.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) / 0xFFFFFFFF


def _assign_stable_positions(nodes: list[dict[str, Any]]) -> None:
    by_type: dict[str, list[dict[str, Any]]] = {note_type: [] for note_type in TYPE_ORDER}
    for node in nodes:
        by_type.setdefault(str(node["type"]), []).append(node)

    anchors = {
        "project": (0.0, -0.28),
        "topic": (0.18, 0.12),
        "ref": (-0.22, 0.16),
        "person": (-0.42, -0.12),
        "org": (0.44, -0.08),
    }
    for note_type, group in by_type.items():
        if not group:
            continue
        anchor_x, anchor_y = anchors.get(note_type, (0.0, 0.0))
        ordered = sorted(group, key=lambda node: (-node["in_degree"], node["id"]))
        spread = 0.12 + math.sqrt(len(ordered)) * 0.022
        for index, node in enumerate(ordered):
            angle = index * 2.399963229728653 + _hash_unit(node["id"]) * 0.9
            radius = spread * math.sqrt(index + 1) / max(1.0, math.sqrt(len(ordered)))
            hub_pull = 1 / (1 + node["in_degree"] * 0.16)
            node["x"] = round(anchor_x + math.cos(angle) * radius * hub_pull, 5)
            node["y"] = round(anchor_y + math.sin(angle) * radius * hub_pull, 5)
            node["depth"] = round(0.72 + _hash_unit(f"{node['id']}:depth") * 0.56, 4)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", type=Path, default=VAULT)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--serve", action="store_true", help="Serve the WebGL viewer on localhost.")
    parser.add_argument("--open", action="store_true", help="Open the viewer after export.")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)

    # Manual export path. The canonical nightly path is reindex.main(), which
    # passes the same already-collected notes and outgoing links into export_graph.
    import mictlan.reindex as reindex

    old_vault = reindex.VAULT
    old_index = reindex.INDEX
    try:
        reindex.VAULT = args.vault.resolve()
        reindex.INDEX = reindex.VAULT / "_index"
        outgoing = sync_links()
        notes = collect()
    finally:
        reindex.VAULT = old_vault
        reindex.INDEX = old_index

    output_dir = args.output or (args.vault / "_index" / VIEWER_DIRNAME)
    index_path = export_graph(notes, outgoing, output_dir.resolve(), vault_name=args.vault.name)
    print(f"wrote concept graph to {index_path}")
    if args.serve or args.open:
        serve(output_dir.resolve(), args.port, args.open)
    elif args.open:
        webbrowser.open(index_path.resolve().as_uri())
    return 0


def serve(directory: Path, port: int, open_browser: bool) -> None:
    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, directory=str(directory), **kwargs)

    with socketserver.TCPServer(("127.0.0.1", port), Handler) as server:
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        print(f"serving graph viewer at {url}")
        if open_browser:
            webbrowser.open(url)
        server.serve_forever()


HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Mictlan Concept Graph</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #090c11;
      --panel: #111823;
      --panel-2: #172233;
      --line: #2b3a50;
      --text: #edf3fb;
      --muted: #9baabd;
      --red: #ff4d5e;
      --amber: #ffbf48;
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    * { box-sizing: border-box; }
    body { margin: 0; background: var(--bg); color: var(--text); overflow: hidden; }
    .app { display: grid; grid-template-columns: 300px 1fr 330px; height: 100vh; }
    aside { background: var(--panel); border-right: 1px solid var(--line); padding: 18px; overflow: auto; }
    .inspector { border-left: 1px solid var(--line); border-right: 0; }
    h1 { margin: 0 0 6px; font-family: ui-serif, Georgia, serif; font-size: 28px; letter-spacing: 0; }
    h2 { margin: 22px 0 10px; color: var(--muted); font-size: 12px; letter-spacing: .08em; text-transform: uppercase; }
    p, label, button, input, li { font-size: 14px; }
    .muted { color: var(--muted); }
    .stats { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-top: 16px; }
    .stat { border: 1px solid var(--line); border-radius: 8px; padding: 10px; background: var(--panel-2); }
    .stat strong { display: block; font-size: 22px; line-height: 1.1; }
    .stat span { color: var(--muted); font-size: 12px; }
    input[type="search"] { width: 100%; border: 1px solid var(--line); border-radius: 7px; background: #0b111a; color: var(--text); padding: 10px 11px; outline: none; }
    input[type="checkbox"] { accent-color: #79c7ff; }
    .checks { display: grid; gap: 8px; }
    .check { display: flex; align-items: center; gap: 9px; }
    .swatch { width: 10px; height: 10px; border-radius: 50%; flex: 0 0 auto; }
    .viewport {
      position: relative;
      min-width: 0;
      overflow: hidden;
      background:
        radial-gradient(circle at 52% 46%, rgb(32 83 118 / 28%) 0, transparent 42%),
        radial-gradient(circle at 18% 84%, rgb(83 63 138 / 18%) 0, transparent 38%),
        linear-gradient(180deg, #0b111a 0, #05070b 100%);
    }
    canvas { display: block; width: 100%; height: 100%; }
    .toolbar { position: absolute; left: 16px; top: 14px; display: flex; gap: 8px; align-items: center; }
    button, .pill { border: 1px solid var(--line); border-radius: 7px; background: rgb(17 24 35 / 90%); color: var(--text); min-height: 36px; padding: 7px 10px; }
    button { cursor: pointer; }
    .pill { border-radius: 999px; color: var(--muted); }
    .legend { display: grid; gap: 7px; margin-top: 12px; }
    .node-title { margin: 0; font-size: 22px; line-height: 1.15; overflow-wrap: anywhere; }
    .path { margin-top: 8px; color: var(--muted); font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; overflow-wrap: anywhere; }
    .kv { display: grid; grid-template-columns: 94px 1fr; gap: 8px 12px; margin-top: 16px; }
    .kv dt { margin: 0; color: var(--muted); font-size: 12px; }
    .kv dd { margin: 0; font-size: 13px; overflow-wrap: anywhere; }
    .markdown-preview {
      max-height: 360px;
      overflow: auto;
      margin-top: 14px;
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 12px;
      background: #0b111a;
      color: #dce7f5;
      overflow-wrap: anywhere;
      font-size: 13px;
      line-height: 1.5;
    }
    .markdown-preview h1,
    .markdown-preview h2,
    .markdown-preview h3 { margin: 12px 0 6px; color: var(--text); letter-spacing: 0; text-transform: none; }
    .markdown-preview h1 { font-size: 18px; }
    .markdown-preview h2 { font-size: 15px; }
    .markdown-preview h3 { font-size: 13px; color: #cbd8e8; }
    .markdown-preview p { margin: 8px 0; font-size: 13px; }
    .markdown-preview ul { margin: 8px 0 8px 18px; padding: 0; }
    .markdown-preview li { margin: 4px 0; font-size: 13px; }
    .markdown-preview code {
      border: 1px solid #2b3a50;
      border-radius: 5px;
      padding: 1px 5px;
      background: #111a27;
      color: #f2d28b;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12px;
    }
    .markdown-preview pre {
      overflow: auto;
      margin: 10px 0;
      border: 1px solid #2b3a50;
      border-radius: 7px;
      padding: 10px;
      background: #070c13;
    }
    .markdown-preview pre code { border: 0; padding: 0; background: transparent; color: #dce7f5; }
    .markdown-preview .wikilink { color: #8fd4ff; font-weight: 650; }
    .markdown-preview blockquote {
      margin: 10px 0;
      padding-left: 10px;
      border-left: 3px solid #35506f;
      color: #b6c5d8;
    }
    .list { display: grid; gap: 6px; padding: 0; margin: 0; list-style: none; }
    .list button { width: 100%; text-align: left; overflow-wrap: anywhere; }
    @media (max-width: 980px) {
      body { overflow: auto; }
      .app { grid-template-columns: 1fr; height: auto; }
      aside, .inspector { border: 0; border-bottom: 1px solid var(--line); }
      .viewport { height: 72vh; min-height: 520px; }
    }
  </style>
</head>
<body>
  <main class="app">
    <aside>
      <h1>Mictlan Graph</h1>
      <p class="muted">The concept graph as health overlay: type, in-degree, freshness, orphans, and compaction pressure.</p>
      <div class="stats" id="stats"></div>
      <h2>Find</h2>
      <input id="search" type="search" placeholder="Search concept notes, tags, paths" autocomplete="off">
      <h2>Types</h2>
      <div class="checks" id="typeFilters"></div>
      <h2>Visual Rules</h2>
      <div class="legend">
        <span class="muted">Size = in-degree</span>
        <span class="muted">Brightness = freshness</span>
        <span class="muted">Red diamond = orphan</span>
        <span class="muted">Amber diamond = compaction candidate</span>
      </div>
    </aside>
    <section class="viewport">
      <canvas id="graph"></canvas>
      <div class="toolbar">
        <button id="reset">Reset</button>
        <button id="labels">Labels</button>
        <span class="pill" id="visibleCount"></span>
      </div>
    </section>
    <aside class="inspector">
      <h2>Selection</h2>
      <section id="details"><p class="muted">Select a node to inspect and open it in Obsidian.</p></section>
      <h2>Health</h2>
      <ul class="list" id="attention"></ul>
    </aside>
  </main>
  <script type="module">
    import * as THREE from "https://esm.sh/three@0.183.0";
    import { OrbitControls } from "https://esm.sh/three@0.183.0/examples/jsm/controls/OrbitControls.js";
    import { EffectComposer } from "https://esm.sh/three@0.183.0/examples/jsm/postprocessing/EffectComposer.js";
    import { RenderPass } from "https://esm.sh/three@0.183.0/examples/jsm/postprocessing/RenderPass.js";
    import { UnrealBloomPass } from "https://esm.sh/three@0.183.0/examples/jsm/postprocessing/UnrealBloomPass.js";

    const graph = await fetch("./graph.json").then((response) => response.json());
    const canvas = document.getElementById("graph");
    const container = canvas.parentElement;
    const activeTypes = new Set(Object.keys(graph.stats.groups));
    const nodeById = new Map(graph.nodes.map((node) => [node.id, node]));
    const adjacency = new Map();
    let search = "";
    let showLabels = false;
    let selected = null;
    let hovered = null;

    for (const edge of graph.edges) {
      if (!adjacency.has(edge.source)) adjacency.set(edge.source, new Set());
      if (!adjacency.has(edge.target)) adjacency.set(edge.target, new Set());
      adjacency.get(edge.source).add(edge.target);
      adjacency.get(edge.target).add(edge.source);
    }

    const scene = new THREE.Scene();
    scene.background = new THREE.Color("#05070b");
    const camera = new THREE.PerspectiveCamera(50, 1, 0.1, 10000);
    camera.position.set(0, -150, 250);
    const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: false });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    const controls = new OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.dampingFactor = 0.08;
    controls.rotateSpeed = 0.48;
    controls.zoomSpeed = 1.35;
    controls.minDistance = 18;
    controls.maxDistance = 520;

    const composer = new EffectComposer(renderer);
    composer.addPass(new RenderPass(scene, camera));
    const bloom = new UnrealBloomPass(new THREE.Vector2(1, 1), 0.34, 0.34, 0.38);
    composer.addPass(bloom);
    scene.add(new THREE.AmbientLight("#dbeafe", 0.28));
    const keyLight = new THREE.PointLight("#62c8ff", 1.3, 500);
    keyLight.position.set(70, -100, 120);
    scene.add(keyLight);

    const nodeGroup = new THREE.Group();
    const edgeGroup = new THREE.Group();
    const markerGroup = new THREE.Group();
    scene.add(edgeGroup, nodeGroup, markerGroup);
    const labelLayer = document.createElement("div");
    labelLayer.style.position = "absolute";
    labelLayer.style.inset = "0";
    labelLayer.style.pointerEvents = "none";
    container.appendChild(labelLayer);

    const raycaster = new THREE.Raycaster();
    const pointer = new THREE.Vector2();
    const nodeMeshes = [];
    const nodeMeshByType = new Map();
    const tempObject = new THREE.Object3D();
    const world = new THREE.Vector3();

    document.getElementById("stats").innerHTML = [
      ["nodes", graph.stats.nodes],
      ["edges", graph.stats.edges],
      ["orphans", graph.stats.orphans],
      ["compaction", graph.stats.compaction],
    ].map(([label, value]) => `<div class="stat"><strong>${value}</strong><span>${label}</span></div>`).join("");

    document.getElementById("typeFilters").innerHTML = Object.entries(graph.stats.groups).map(([type, count]) => {
      const color = graph.nodes.find((node) => node.type === type)?.color || "#8fa1b7";
      return `<label class="check"><input type="checkbox" data-type="${type}" checked><span class="swatch" style="background:${color}"></span><span>${type} (${count})</span></label>`;
    }).join("");

    function hydrateScene() {
      nodeGroup.clear();
      markerGroup.clear();
      edgeGroup.clear();
      nodeMeshes.length = 0;
      nodeMeshByType.clear();

      const nodesByType = new Map();
      for (const node of graph.nodes.filter(visible)) {
        if (!nodesByType.has(node.type)) nodesByType.set(node.type, []);
        nodesByType.get(node.type).push(node);
      }
      const sphere = new THREE.SphereGeometry(1, 30, 20);
      for (const [type, nodes] of nodesByType.entries()) {
        const material = new THREE.MeshBasicMaterial({
          color: nodes[0]?.color || "#8fa1b7",
          transparent: true,
          opacity: 0.95,
          toneMapped: false,
        });
        const mesh = new THREE.InstancedMesh(sphere, material, nodes.length);
        mesh.userData.nodes = nodes;
        mesh.frustumCulled = false;
        nodes.forEach((node, index) => {
          tempObject.position.copy(positionOf(node));
          const scale = sizeOf(node);
          tempObject.scale.set(scale, scale, scale);
          tempObject.updateMatrix();
          mesh.setMatrixAt(index, tempObject.matrix);
        });
        nodeGroup.add(mesh);
        nodeMeshes.push(mesh);
        nodeMeshByType.set(type, mesh);
      }
      rebuildEdges();
      rebuildMarkers();
      renderAttention();
      renderLabels();
    }

    function rebuildEdges() {
      const positions = [];
      const colors = [];
      const cold = new THREE.Color("#5aaee8");
      const hot = new THREE.Color("#ffcf5a");
      const focus = selected || hovered;
      for (const edge of graph.edges) {
        const source = nodeById.get(edge.source);
        const target = nodeById.get(edge.target);
        if (!source || !target || !visible(source) || !visible(target)) continue;
        const related = focus && (edge.source === focus || edge.target === focus);
        if (focus && !related) continue;
        const c = related ? hot : cold;
        const intensity = related ? 0.74 : 0.16;
        const a = positionOf(source);
        const b = positionOf(target);
        positions.push(a.x, a.y, a.z, b.x, b.y, b.z);
        colors.push(c.r * intensity, c.g * intensity, c.b * intensity, c.r * intensity, c.g * intensity, c.b * intensity);
      }
      const geometry = new THREE.BufferGeometry();
      geometry.setAttribute("position", new THREE.Float32BufferAttribute(positions, 3));
      geometry.setAttribute("color", new THREE.Float32BufferAttribute(colors, 3));
      const material = new THREE.LineBasicMaterial({
        vertexColors: true,
        transparent: true,
        opacity: 0.92,
        blending: THREE.AdditiveBlending,
        depthWrite: false,
        toneMapped: false,
      });
      edgeGroup.clear();
      edgeGroup.add(new THREE.LineSegments(geometry, material));
    }

    function rebuildMarkers() {
      markerGroup.clear();
      const markerGeometry = new THREE.OctahedronGeometry(1, 0);
      for (const node of graph.nodes.filter((item) => visible(item) && (item.orphan || item.compaction))) {
        const material = new THREE.MeshBasicMaterial({
          color: node.orphan ? "#ff4d5e" : node.compaction ? "#ffbf48" : "#ffffff",
          transparent: true,
          opacity: isRelated(node) ? 0.95 : 0.76,
          blending: THREE.AdditiveBlending,
          toneMapped: false,
        });
        const marker = new THREE.Mesh(markerGeometry, material);
        marker.position.copy(positionOf(node));
        const offset = sizeOf(node) * 1.45;
        marker.position.y += offset;
        marker.position.z += offset * 0.55;
        const markerSize = Math.max(1.2, sizeOf(node) * 0.45);
        marker.scale.set(markerSize, markerSize, markerSize);
        markerGroup.add(marker);
      }
    }

    function positionOf(node) {
      const depth = node.depth || 1;
      return new THREE.Vector3(node.x * 175 * depth, node.y * 175 * depth, (depth - 1) * 120);
    }

    function sizeOf(node) {
      const focus = selected || hovered;
      const related = isRelated(node);
      const base = Math.max(1.45, node.size * 0.18 * (node.depth || 1));
      return focus ? base * (related ? 1.28 : 0.46) : base;
    }

    function matchesSearch(node) {
      if (!search) return true;
      return [node.id, node.label, node.type, node.path, ...(node.tags || [])].join(" ").toLowerCase().includes(search);
    }

    function visible(node) {
      return activeTypes.has(node.type) && matchesSearch(node);
    }

    function isRelated(node) {
      const focus = selected || hovered;
      return focus && (node.id === focus || adjacency.get(focus)?.has(node.id));
    }

    function pickNode(event) {
      const rect = renderer.domElement.getBoundingClientRect();
      pointer.x = ((event.clientX - rect.left) / rect.width) * 2 - 1;
      pointer.y = -((event.clientY - rect.top) / rect.height) * 2 + 1;
      raycaster.setFromCamera(pointer, camera);
      const hits = raycaster.intersectObjects(nodeMeshes, false);
      if (!hits.length || hits[0].instanceId === undefined) return null;
      return hits[0].object.userData.nodes[hits[0].instanceId] || null;
    }

    renderer.domElement.addEventListener("pointermove", (event) => {
      const node = pickNode(event);
      const next = node?.id || null;
      if (next === hovered) return;
      hovered = next;
      renderer.domElement.style.cursor = next ? "pointer" : "grab";
      rebuildEdges();
      rebuildMarkers();
      renderLabels();
    });
    renderer.domElement.addEventListener("click", (event) => {
      const node = pickNode(event);
      selected = node?.id || null;
      renderDetails(node);
      rebuildEdges();
      rebuildMarkers();
      hydrateScene();
      if (node) flyTo(node);
    });
    renderer.domElement.addEventListener("dblclick", (event) => {
      const node = pickNode(event);
      if (node) openObsidian(node);
    });

    document.getElementById("typeFilters").addEventListener("change", (event) => {
      const input = event.target;
      if (!input.matches("input[data-type]")) return;
      input.checked ? activeTypes.add(input.dataset.type) : activeTypes.delete(input.dataset.type);
      hydrateScene();
    });
    document.getElementById("search").addEventListener("input", (event) => {
      search = event.target.value.trim().toLowerCase();
      hydrateScene();
    });
    document.getElementById("reset").addEventListener("click", () => {
      selected = null;
      hovered = null;
      renderDetails(null);
      camera.position.set(0, -150, 250);
      controls.target.set(0, 0, 0);
      controls.update();
      hydrateScene();
    });
    document.getElementById("labels").addEventListener("click", () => {
      showLabels = !showLabels;
      renderLabels();
    });

    function flyTo(node) {
      const p = positionOf(node);
      controls.target.copy(p);
      camera.position.set(p.x + 24, p.y - 50, p.z + 72);
      controls.update();
    }

    function renderLabels() {
      labelLayer.innerHTML = "";
      const focus = selected || hovered;
      const nodes = graph.nodes
        .filter((node) => visible(node) && (isRelated(node) || (showLabels && node.in_degree >= 2) || (!showLabels && node.in_degree >= 8)))
        .sort((a, b) => Number(isRelated(b)) - Number(isRelated(a)) || b.in_degree - a.in_degree)
        .slice(0, focus ? 45 : 85);
      for (const node of nodes) {
        world.copy(positionOf(node)).project(camera);
        if (world.z < -1 || world.z > 1) continue;
        const x = (world.x * 0.5 + 0.5) * container.clientWidth;
        const y = (-world.y * 0.5 + 0.5) * container.clientHeight;
        const label = document.createElement("div");
        label.textContent = node.label;
        label.style.position = "absolute";
        label.style.left = `${x}px`;
        label.style.top = `${y}px`;
        label.style.transform = "translate(-50%, -50%)";
        label.style.color = isRelated(node) ? "#fff7d6" : "rgba(237,243,251,0.82)";
        label.style.textShadow = "0 1px 8px #000, 0 0 16px #000";
        label.style.font = "700 12px Inter, system-ui, sans-serif";
        label.style.whiteSpace = "nowrap";
        label.style.maxWidth = "220px";
        label.style.overflow = "hidden";
        label.style.textOverflow = "ellipsis";
        labelLayer.appendChild(label);
      }
      document.getElementById("visibleCount").textContent = `${graph.nodes.filter(visible).length} visible`;
    }

    function renderDetails(node) {
      const details = document.getElementById("details");
      if (!node) {
        details.innerHTML = '<p class="muted">Select a node to inspect and open it in Obsidian.</p>';
        return;
      }
      details.innerHTML = `
        <h3 class="node-title">${escapeHtml(node.label)}</h3>
        <div class="path">${escapeHtml(node.path)}</div>
        <p><button id="openNote">Open in Obsidian</button></p>
        <dl class="kv">
          <dt>type</dt><dd>${escapeHtml(node.type)}</dd>
          <dt>in-degree</dt><dd>${node.in_degree}</dd>
          <dt>out-degree</dt><dd>${node.out_degree}</dd>
          <dt>updated</dt><dd>${escapeHtml(node.updated || "unknown")}</dd>
          <dt>age</dt><dd>${node.age_days == null ? "unknown" : `${node.age_days} days`}</dd>
          <dt>appends</dt><dd>${node.appends}</dd>
          <dt>health</dt><dd>${node.orphan ? "orphan" : node.compaction ? "compaction candidate" : "connected"}</dd>
        </dl>
        <h2>Markdown</h2>
        <div class="markdown-preview">${renderMarkdown(node.preview || "_No body content._")}</div>
      `;
      document.getElementById("openNote").addEventListener("click", () => openObsidian(node));
    }

    function renderMarkdown(markdown) {
      const lines = String(markdown).replace(/\r\n?/g, "\n").split("\n");
      const out = [];
      let listOpen = false;
      let quoteOpen = false;
      let codeOpen = false;
      let paragraph = [];

      function flushParagraph() {
        if (!paragraph.length) return;
        out.push(`<p>${renderInline(paragraph.join(" "))}</p>`);
        paragraph = [];
      }
      function closeList() {
        if (listOpen) {
          out.push("</ul>");
          listOpen = false;
        }
      }
      function closeQuote() {
        if (quoteOpen) {
          out.push("</blockquote>");
          quoteOpen = false;
        }
      }

      for (const rawLine of lines) {
        const line = rawLine.trimEnd();
        if (line.startsWith("```") || line.startsWith("~~~")) {
          flushParagraph();
          closeList();
          closeQuote();
          if (codeOpen) {
            out.push("</code></pre>");
            codeOpen = false;
          } else {
            out.push("<pre><code>");
            codeOpen = true;
          }
          continue;
        }
        if (codeOpen) {
          out.push(`${escapeHtml(line)}\n`);
          continue;
        }
        if (!line.trim()) {
          flushParagraph();
          closeList();
          closeQuote();
          continue;
        }
        const heading = /^(#{1,3})\s+(.+)$/.exec(line);
        if (heading) {
          flushParagraph();
          closeList();
          closeQuote();
          out.push(`<h${heading[1].length}>${renderInline(heading[2])}</h${heading[1].length}>`);
          continue;
        }
        const item = /^[-*]\s+(.+)$/.exec(line);
        if (item) {
          flushParagraph();
          closeQuote();
          if (!listOpen) {
            out.push("<ul>");
            listOpen = true;
          }
          out.push(`<li>${renderInline(item[1])}</li>`);
          continue;
        }
        const quote = /^>\s?(.+)$/.exec(line);
        if (quote) {
          flushParagraph();
          closeList();
          if (!quoteOpen) {
            out.push("<blockquote>");
            quoteOpen = true;
          }
          out.push(`<p>${renderInline(quote[1])}</p>`);
          continue;
        }
        closeList();
        closeQuote();
        paragraph.push(line.trim());
      }
      flushParagraph();
      closeList();
      closeQuote();
      if (codeOpen) out.push("</code></pre>");
      return out.join("");
    }

    function renderInline(value) {
      return escapeHtml(value)
        .replace(/`([^`]+)`/g, "<code>$1</code>")
        .replace(/\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|([^\]]+))?\]\]/g, (_match, target, label) => {
          return `<span class="wikilink">${label || target}</span>`;
        })
        .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
        .replace(/\*([^*]+)\*/g, "<em>$1</em>");
    }

    function renderAttention() {
      const rows = graph.nodes
        .filter(visible)
        .filter((node) => node.orphan || node.compaction || node.opacity < 0.5)
        .sort((a, b) => Number(b.orphan) - Number(a.orphan) || Number(b.compaction) - Number(a.compaction) || b.in_degree - a.in_degree)
        .slice(0, 14);
      document.getElementById("attention").innerHTML = rows.map((node) => {
        const marker = node.orphan ? "orphan" : node.compaction ? `${node.appends} appends` : `${node.age_days}d old`;
        return `<li><button data-node="${node.id}">${escapeHtml(node.label)} <span class="muted">· ${marker}</span></button></li>`;
      }).join("");
    }

    document.getElementById("attention").addEventListener("click", (event) => {
      const button = event.target.closest("button[data-node]");
      if (!button) return;
      const node = nodeById.get(button.dataset.node);
      selected = node.id;
      renderDetails(node);
      hydrateScene();
      flyTo(node);
    });

    function openObsidian(node) {
      const vault = encodeURIComponent(graph.vault_name);
      const file = encodeURIComponent(node.path.replace(/\.md$/, ""));
      window.location.href = `obsidian://open?vault=${vault}&file=${file}`;
    }

    function escapeHtml(value) {
      return String(value).replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;" }[char]));
    }

    function resize() {
      const width = container.clientWidth;
      const height = container.clientHeight;
      camera.aspect = width / height;
      camera.updateProjectionMatrix();
      renderer.setSize(width, height, false);
      composer.setSize(width, height);
      bloom.setSize(width, height);
      renderLabels();
    }

    function animate() {
      requestAnimationFrame(animate);
      controls.update();
            renderLabels();
      composer.render();
    }

    window.addEventListener("resize", resize);
    hydrateScene();
    resize();
    animate();
  </script>
</body>
</html>
"""


if __name__ == "__main__":
    sys.exit(main())
