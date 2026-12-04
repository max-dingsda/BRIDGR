"""Local Archify artifacts for a persisted chat result.

The data shaping stays in ``graph_view_service``: it only uses already persisted
result rows plus bounded, read-only neighborhood lookups.  This module never
interprets LLM output and invokes the local renderer without a shell.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from core.app_config import resolve_runtime_output_path

from services.graph_view_service import (
    GraphEdge,
    GraphNode,
    answer_diagram_is_renderable,
    build_answer_subgraph,
    collect_seed_candidates,
    extract_relationship_types,
    resolve_seeds,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_NODE_COMMAND = "node"
_RENDER_TIMEOUT_SECONDS = 30
_LABEL_HORIZONTAL_PADDING = 22
_LABEL_WIDTH_PER_CHARACTER = 7
_MIN_COMPONENT_WIDTH = 160
_MAX_DIAGRAM_WIDTH = 1200
_GRID_GAP_X = 70
_GRID_GAP_Y = 65


@dataclass(frozen=True, slots=True)
class DiagramArtifact:
    html_path: str | None
    png_path: str | None
    note: str | None


@dataclass(frozen=True, slots=True)
class NodeVisual:
    """Presentation semantics kept separate from the Archify color type."""

    component_type: str
    sublabel: str
    icon: str


_NODE_VISUALS = {
    # Business layer
    "Process": NodeVisual("cloud", "Business Process", "active"),
    "OrgUnit": NodeVisual("cloud", "Actor", "person"),
    "Role": NodeVisual("cloud", "Actor", "person"),
    "Capability": NodeVisual("cloud", "Capability", "none"),
    "Resource": NodeVisual("cloud", "Resource", "none"),
    "Goal": NodeVisual("cloud", "Goal", "none"),
    "Requirement": NodeVisual("cloud", "Requirement", "none"),
    "Context": NodeVisual("cloud", "Context", "none"),
    "Stakeholder": NodeVisual("cloud", "Stakeholder", "person"),
    "Risk": NodeVisual("cloud", "Risk", "none"),
    # Application layer
    "Application": NodeVisual("frontend", "Application Component", "backend"),
    "Interface": NodeVisual("frontend", "Application Interface", "messagebus"),
    "DataObject": NodeVisual("frontend", "Data Object", "none"),
    # Technology layer and unknown future labels
    "Server": NodeVisual("backend", "Node", "cloud"),
    "Infrastructure": NodeVisual("backend", "Infrastructure", "cloud"),
}
_DEFAULT_NODE_VISUAL = NodeVisual("backend", "", "none")


def diagram_is_possible(rows: list[dict]) -> bool:
    return answer_diagram_is_renderable(rows)


def render_chat_diagram(config, neo4j_client, rows: list[dict], cypher_query: str, message_id: str, locale: str = "de") -> DiagramArtifact:
    """Render a validated local architecture view for one stored chat message."""
    if not diagram_is_possible(rows):
        return DiagramArtifact(None, None, None)
    seeds = resolve_seeds(neo4j_client, collect_seed_candidates(rows))
    if not seeds:
        return DiagramArtifact(None, None, None)
    subgraph = build_answer_subgraph(neo4j_client, seeds, extract_relationship_types(cypher_query))
    if not subgraph.nodes:
        return DiagramArtifact(None, None, None)

    safe_id = re.sub(r"[^A-Za-z0-9_-]", "-", message_id)[:80] or "message"
    output_path, _ = resolve_runtime_output_path(config.output_path)
    artifact_dir = (output_path / "chat-diagrams" / safe_id).resolve()
    artifact_dir.mkdir(parents=True, exist_ok=True)
    candidate_path = artifact_dir / "candidate.json"
    html_path = artifact_dir / "diagram.html"
    candidate_json = json.dumps(_candidate(subgraph.nodes, subgraph.edges, locale), ensure_ascii=False, indent=2)
    candidate_path.write_text(candidate_json, encoding="utf-8")
    evidence_dir = _renderer_evidence_dir(artifact_dir, candidate_json)

    renderer_path = _renderer_path(config.archify_renderer_path)
    command = [
        _NODE_COMMAND,
        str(renderer_path),
        "finalize",
        "architecture",
        str(candidate_path),
        str(html_path),
        "--quality",
        "showcase",
        "--json",
        "--out-dir",
        str(evidence_dir),
    ]
    try:
        completed = subprocess.run(command, cwd=_PROJECT_ROOT, capture_output=True, text=True, timeout=_RENDER_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("Das lokale Diagramm konnte nicht rechtzeitig erzeugt werden.") from exc
    if completed.returncode:
        raise RuntimeError(f"Die lokale Archify-Prüfung des Diagramms ist fehlgeschlagen: {_renderer_failure_detail(completed)}")
    preview_dir = evidence_dir / "preview"
    try:
        preview = subprocess.run(
            [_NODE_COMMAND, str(renderer_path), "visual-check", str(html_path), "--json", "--out-dir", str(preview_dir)],
            cwd=_PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=_RENDER_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        preview = None
    png_path = preview_dir / "diagram.visual-check.1440x900.light.png"
    if preview is None or preview.returncode or not png_path.is_file():
        png_path = Path()
    return DiagramArtifact(str(html_path), str(png_path) if png_path.is_file() else None, None)


def _renderer_evidence_dir(artifact_dir: Path, candidate_json: str) -> Path:
    """Keep renderer evidence immutable when a stored chat answer is rendered again."""
    fingerprint = hashlib.sha256(candidate_json.encode("utf-8")).hexdigest()[:12]
    return artifact_dir / "evidence" / fingerprint


def _renderer_path(configured_path: str) -> Path:
    if not shutil.which(_NODE_COMMAND):
        raise RuntimeError("Node.js is required for local Archify diagrams but was not found in PATH.")
    renderer_path = (
        Path(configured_path).expanduser()
        if configured_path.strip()
        else _PROJECT_ROOT / ".agents" / "skills" / "archify" / "bin" / "archify.mjs"
    )
    if not renderer_path.is_file():
        raise RuntimeError("The local Archify renderer is missing. Configure archify_renderer_path with archify.mjs.")
    return renderer_path


def _renderer_failure_detail(completed: subprocess.CompletedProcess[str]) -> str:
    """Return Archify's first diagnostic instead of an opaque subprocess failure."""
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        payload = {}
    diagnostics = payload.get("diagnostics", [])
    if diagnostics and isinstance(diagnostics[0], dict):
        message = diagnostics[0].get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    return completed.stderr.strip() or "Keine weitere Diagnose vom Renderer erhalten."


def _candidate(nodes: dict[str, GraphNode], edges: list[GraphEdge], locale: str = "de") -> dict:
    english = locale == "en"
    ids = {element_id: f"n{index}" for index, element_id in enumerate(nodes)}
    component_width = max((_component_width(node.name) for node in nodes.values()), default=_MIN_COMPONENT_WIDTH)
    relationship_labels = [("unconfirmed candidate" if english else "unbestätigter Kandidat") if edge.relationship_type == "MAY_SERVE" else edge.relationship_type for edge in edges]
    gap_x = max(_GRID_GAP_X, max((len(label) * 7 + 20 for label in relationship_labels), default=0))
    columns = _grid_columns(len(nodes), component_width, gap_x)
    components = []
    for index, node in enumerate(nodes.values()):
        visual = _node_visual(node.label)
        components.append(
            {
                "id": ids[node.element_id],
                "type": visual.component_type,
                "label": node.name,
                "sublabel": visual.sublabel,
                "icon": visual.icon,
                "row": index // columns,
                "col": index % columns,
                "size": [_component_width(node.name), 80],
            }
        )
    connections = []
    for index, edge in enumerate(edges):
        if edge.source_id in ids and edge.target_id in ids:
            connections.append({"id": f"e{index}", "from": ids[edge.source_id], "to": ids[edge.target_id], "label": ("unconfirmed candidate" if english else "unbestätigter Kandidat") if edge.relationship_type == "MAY_SERVE" else edge.relationship_type, "variant": "dashed" if edge.relationship_type == "MAY_SERVE" else "default"})
    subtitle = "From the stored, checked chat answer" if english else "Aus der gespeicherten, geprüften Chat-Antwort"
    return {
        "schema_version": 1,
        "diagram_type": "architecture",
        "meta": {
            "title": "Chat answer relationships" if english else "Zusammenhang der Chat-Antwort",
            "subtitle": subtitle,
            "output": "diagram.html",
            "locale": "en" if english else "de",
            "quality_profile": "showcase",
            "legend": {
                "entries": {
                    "cloud": {"label": "Business Layer"},
                    "frontend": {"label": "Application Layer"},
                    "backend": {"label": "Technology Layer"},
                }
            },
        },
        "layout": {"mode": "grid", "cols": columns, "gapX": gap_x, "gapY": _GRID_GAP_Y, "cellW": component_width, "cellH": 80},
        "components": components,
        "connections": connections,
    }


def _component_width(label: str) -> int:
    return max(_MIN_COMPONENT_WIDTH, len(label) * _LABEL_WIDTH_PER_CHARACTER + _LABEL_HORIZONTAL_PADDING)


def _grid_columns(node_count: int, component_width: int, gap_x: int = _GRID_GAP_X) -> int:
    if not node_count:
        return 1
    available_columns = max(1, (_MAX_DIAGRAM_WIDTH + gap_x) // (component_width + gap_x))
    return min(node_count, available_columns, 4)


def _node_visual(label: str) -> NodeVisual:
    return _NODE_VISUALS.get(label, _DEFAULT_NODE_VISUAL)
