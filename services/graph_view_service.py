"""Deterministic answer-companion diagram for chat results (architecture §13.6).

The LLM only offers a diagram in prose; this module builds it. Everything here is
read-only, free of Streamlit imports, and derives its schema knowledge from
`core.graph_schema` so the diagram can never show internal labels.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from core.graph_schema import (
    BUSINESS_RELATIONSHIP_TYPES,
    VISUAL_NODE_LABELS,
)
from core.neo4j_utils import _strip_cypher_strings_and_comments

# --- Module constants (§13.6.4, §13.6.5, §13.6.7) -----------------------------------

ANSWER_DIAGRAM_NODE_LIMIT = 25
# Schema words that show up as literal result values (e.g. a column of label names)
# and must not be mistaken for business-object names.
_SCHEMA_TERMS = {
    "application",
    "process",
    "interface",
    "server",
    "orgunit",
    "role",
    "capability",
    "goal",
    "dataobject",
    "resource",
    "infrastructure",
    "risk",
}

_RELATIONSHIP_TYPE_PATTERN = re.compile(r"\[\s*(?:[A-Za-z_]\w*\s*)?:\s*([A-Z_]+)")


# --- Data model ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Seed:
    """A result value that resolved to exactly one business node."""

    element_id: str
    label: str
    name: str


@dataclass(frozen=True, slots=True)
class GraphNode:
    element_id: str
    label: str
    name: str
    depth: int


@dataclass(frozen=True, slots=True)
class GraphEdge:
    source_id: str
    target_id: str
    relationship_type: str


@dataclass(slots=True)
class Subgraph:
    nodes: dict[str, GraphNode] = field(default_factory=dict)
    edges: list[GraphEdge] = field(default_factory=list)


# --- Seed contract (§13.6.3) --------------------------------------------------------


def collect_seed_candidates(rows: list[dict]) -> list[str]:
    """Return distinct scalar string values from query results.

    These are candidates only. Whether a candidate becomes a seed is decided by
    `resolve_seeds` against the graph, never by the string itself.
    """
    candidates: list[str] = []
    seen: set[str] = set()
    for row in rows or []:
        for value in row.values():
            if not isinstance(value, str):
                continue
            name = value.strip()
            if not name or name.casefold() in _SCHEMA_TERMS or name in seen:
                continue
            candidates.append(name)
            seen.add(name)
    return candidates


def count_answer_nodes(rows: list[dict]) -> int:
    """Count distinct named answer objects that a companion diagram would show."""
    return len(collect_seed_candidates(rows))


def answer_diagram_is_renderable(rows: list[dict]) -> bool:
    """Return whether an answer has a readable number of named objects."""
    return 2 <= count_answer_nodes(rows) <= ANSWER_DIAGRAM_NODE_LIMIT


_RESOLVE_SEED_QUERY = (
    "MATCH (n) "
    "WHERE n.name = $value AND any(l IN labels(n) WHERE l IN $visual_labels) "
    "RETURN elementId(n) AS eid, "
    "[l IN labels(n) WHERE l IN $visual_labels][0] AS label"
)


def resolve_seeds(neo4j_client, candidates: list[str]) -> list[Seed]:
    """Resolve candidates to seeds via an exact name match on business labels.

    A candidate becomes a seed only when it matches exactly one node. Zero matches
    (a value that is not a business object) and multiple matches (an ambiguous name)
    are both discarded; guessing would produce a misleading diagram.
    """
    visual_labels = list(VISUAL_NODE_LABELS)
    seeds: list[Seed] = []
    seen_element_ids: set[str] = set()
    for candidate in candidates:
        rows = _execute_visualization_read(
            neo4j_client,
            _RESOLVE_SEED_QUERY,
            {"value": candidate, "visual_labels": visual_labels},
        )
        if len(rows) != 1:
            continue
        element_id = str(rows[0]["eid"])
        if element_id in seen_element_ids:
            continue
        seeds.append(Seed(element_id=element_id, label=str(rows[0]["label"]), name=candidate))
        seen_element_ids.add(element_id)
    return seeds


def extract_relationship_types(cypher_query: str) -> list[str]:
    """Return the confirmed relationship types the answering query actually walked.

    String literals and comments are stripped first so a type name mentioned inside a
    quoted value cannot widen the expansion.
    """
    if not cypher_query:
        return []
    cleaned = _strip_cypher_strings_and_comments(cypher_query)
    allowed = set(BUSINESS_RELATIONSHIP_TYPES)
    types: list[str] = []
    for relationship_type in _RELATIONSHIP_TYPE_PATTERN.findall(cleaned):
        if relationship_type in allowed and relationship_type not in types:
            types.append(relationship_type)
    return types


# --- Neighborhood query and BFS (§13.6.3, §13.6.4) ----------------------------------

_ANSWER_EDGE_QUERY = (
    "MATCH (a)-[r]->(b) "
    "WHERE elementId(a) IN $element_ids AND elementId(b) IN $element_ids "
    "AND type(r) IN $relationship_types "
    "RETURN elementId(a) AS source_eid, elementId(b) AS target_eid, "
    "type(r) AS relationship_type"
)


def _execute_visualization_read(neo4j_client, query: str, parameters: dict) -> list[dict]:
    """Use the narrow fixed-query path when the chat client provides it."""
    execute = getattr(neo4j_client, "execute_visualization_read", None)
    if callable(execute):
        return execute(query, parameters)
    return neo4j_client.execute_read(query, parameters)


def build_answer_subgraph(
    neo4j_client,
    seeds: list[Seed],
    relationship_types: list[str],
) -> Subgraph:
    """Keep a chat diagram faithful to the objects returned in its answer.

    The diagram may verify direct relationships between the resolved answer nodes,
    but it must not expand the graph with neighbouring objects the answer did not
    mention.  This makes the visual a companion to the stored result rather than
    a broader graph exploration.
    """
    subgraph = Subgraph(
        nodes={
            seed.element_id: GraphNode(seed.element_id, seed.label, seed.name, 0)
            for seed in seeds
        }
    )
    if len(subgraph.nodes) < 2:
        return subgraph

    types = relationship_types or list(BUSINESS_RELATIONSHIP_TYPES)
    rows = _execute_visualization_read(
        neo4j_client,
        _ANSWER_EDGE_QUERY,
        {"element_ids": list(subgraph.nodes), "relationship_types": types},
    )
    seen_edges: set[tuple[str, str, str]] = set()
    for row in sorted(
        rows or [],
        key=lambda row: (
            str(row.get("source_eid") or ""),
            str(row.get("target_eid") or ""),
            str(row.get("relationship_type") or ""),
        ),
    ):
        source_id = str(row["source_eid"])
        target_id = str(row["target_eid"])
        if source_id in subgraph.nodes and target_id in subgraph.nodes:
            _add_edge(subgraph, seen_edges, source_id, target_id, str(row["relationship_type"]))
    return subgraph


def _add_edge(
    subgraph: Subgraph,
    seen_edges: set[tuple[str, str, str]],
    source_id: str,
    target_id: str,
    relationship_type: str,
) -> None:
    key = (source_id, target_id, relationship_type)
    if key in seen_edges:
        return
    seen_edges.add(key)
    subgraph.edges.append(
        GraphEdge(source_id=source_id, target_id=target_id, relationship_type=relationship_type)
    )
