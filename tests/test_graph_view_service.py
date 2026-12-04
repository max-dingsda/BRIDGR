from __future__ import annotations

import subprocess

import pytest

from core.chat_neo4j import _is_fixed_visualization_query
from services.graph_view_service import (
    ANSWER_DIAGRAM_NODE_LIMIT,
    _RESOLVE_SEED_QUERY,
    GraphEdge,
    GraphNode,
    Seed,
    Subgraph,
    answer_diagram_is_renderable,
    build_answer_subgraph,
    collect_seed_candidates,
    count_answer_nodes,
    extract_relationship_types,
    resolve_seeds,
)
from services.chat_diagram_service import _candidate, _node_visual, _renderer_evidence_dir, _renderer_failure_detail, _renderer_path


class FakeNeo4jClient:
    """Answers reads from a queue and records what was asked."""

    def __init__(self, responses=None) -> None:
        self.responses = list(responses or [])
        self.queries: list[tuple[str, dict | None]] = []

    def execute_read(self, query: str, parameters=None):
        self.queries.append((query, parameters))
        if self.responses:
            return self.responses.pop(0)
        return []


class SeedLookupClient:
    """Resolves seeds from a name -> rows map and returns no neighborhood."""

    def __init__(self, matches: dict[str, list[dict]]) -> None:
        self.matches = matches

    def execute_read(self, query: str, parameters=None):
        if "n.name = $value" in query:
            return list(self.matches.get((parameters or {}).get("value"), []))
        return []


# --- collect_seed_candidates ---------------------------------------------------------


def test_collect_seed_candidates_returns_distinct_scalar_strings() -> None:
    rows = [
        {"application": "SAP SD", "server": "ns-prd-001"},
        {"application": "SAP SD", "count": 3},
    ]

    assert collect_seed_candidates(rows) == ["SAP SD", "ns-prd-001"]


def test_collect_seed_candidates_drops_non_strings_blanks_and_schema_terms() -> None:
    rows = [{"a": "  ", "b": None, "c": 7, "d": ["x"], "e": "Application", "f": " SAP SD "}]

    assert collect_seed_candidates(rows) == ["SAP SD"]


def test_collect_seed_candidates_handles_empty_rows() -> None:
    assert collect_seed_candidates([]) == []


def test_answer_diagram_limit_counts_distinct_named_objects() -> None:
    rows = [
        {"application": "SAP SD", "process": f"Process {index}"}
        for index in range(ANSWER_DIAGRAM_NODE_LIMIT)
    ]

    assert count_answer_nodes(rows) == ANSWER_DIAGRAM_NODE_LIMIT + 1
    assert answer_diagram_is_renderable(rows) is False


def test_answer_diagram_limit_allows_at_most_25_distinct_named_objects() -> None:
    rows = [{"application": f"Application {index}"} for index in range(ANSWER_DIAGRAM_NODE_LIMIT)]

    assert count_answer_nodes(rows) == ANSWER_DIAGRAM_NODE_LIMIT
    assert answer_diagram_is_renderable(rows) is True


# --- resolve_seeds (seed contract) ---------------------------------------------------


def test_resolve_seeds_accepts_only_unique_matches() -> None:
    client = SeedLookupClient(
        {
            "SAP SD": [{"eid": "4:a:1", "label": "Application"}],
            "Order": [{"eid": "4:a:2", "label": "Process"}, {"eid": "4:a:3", "label": "Role"}],
            "Unknown": [],
        }
    )

    seeds = resolve_seeds(client, ["SAP SD", "Order", "Unknown"])

    assert seeds == [Seed(element_id="4:a:1", label="Application", name="SAP SD")]


def test_resolve_seeds_restricts_the_lookup_to_business_labels() -> None:
    client = FakeNeo4jClient([[]])

    resolve_seeds(client, ["Buchhaltung"])

    _, parameters = client.queries[0]
    assert "Alias" not in parameters["visual_labels"]
    assert "ManualDecision" not in parameters["visual_labels"]
    assert "OrgCandidate" not in parameters["visual_labels"]
    assert "Application" in parameters["visual_labels"]


def test_resolve_seeds_deduplicates_candidates_pointing_at_the_same_node() -> None:
    client = SeedLookupClient(
        {
            "SAP SD": [{"eid": "4:a:1", "label": "Application"}],
            "SAP Sales": [{"eid": "4:a:1", "label": "Application"}],
        }
    )

    seeds = resolve_seeds(client, ["SAP SD", "SAP Sales"])

    assert [seed.element_id for seed in seeds] == ["4:a:1"]


def test_resolve_seeds_uses_fixed_visualization_reads_when_available() -> None:
    class Client:
        def __init__(self) -> None:
            self.visualization_queries: list[str] = []

        def execute_read(self, query: str, parameters=None):  # pragma: no cover - must not be used
            raise AssertionError("generic chat read must not be used for diagram lookups")

        def execute_visualization_read(self, query: str, parameters=None):
            self.visualization_queries.append(query)
            return [{"eid": "4:a:1", "label": "Application"}]

    client = Client()

    seeds = resolve_seeds(client, ["SAP SD"])

    assert seeds == [Seed(element_id="4:a:1", label="Application", name="SAP SD")]
    assert client.visualization_queries


def test_fixed_visualization_query_guard_accepts_only_the_diagram_queries() -> None:
    assert all(_is_fixed_visualization_query(query) for query in (
        _RESOLVE_SEED_QUERY,
        "MATCH (a)-[r]->(b) WHERE elementId(a) IN $element_ids AND elementId(b) IN $element_ids "
        "AND type(r) IN $relationship_types RETURN elementId(a) AS source_eid, elementId(b) AS target_eid, "
        "type(r) AS relationship_type",
    ))
    assert not _is_fixed_visualization_query("MATCH (n) RETURN n.name")
    assert not _is_fixed_visualization_query(
        "MATCH (n)-[r]-(m) WHERE elementId(n) IN $element_ids AND type(r) IN $relationship_types "
        "AND any(l IN labels(m) WHERE l IN $visual_labels) RETURN elementId(n) AS source_eid, "
        "elementId(m) AS target_eid, type(r) AS relationship_type, startNode(r) = n AS outgoing, "
        "[l IN labels(m) WHERE l IN $visual_labels][0] AS target_label, m.name AS target_name"
    )


# --- extract_relationship_types ------------------------------------------------------


def test_extract_relationship_types_returns_the_used_business_types() -> None:
    query = "MATCH (a:Application)-[:SERVES]->(p:Process)<-[:PARTICIPATES_IN]-(r:Role) RETURN p.name"

    assert extract_relationship_types(query) == ["SERVES", "PARTICIPATES_IN"]


def test_extract_relationship_types_ignores_types_inside_string_literals() -> None:
    query = "MATCH (p:Process) WHERE p.name = 'uses [:RUNS_ON] internally' RETURN p.name"

    assert extract_relationship_types(query) == []


def test_extract_relationship_types_drops_weak_and_unknown_types() -> None:
    query = "MATCH (a:Application)-[:MAY_SERVE]->(p:Process) RETURN p.name"

    assert extract_relationship_types(query) == []


def test_extract_relationship_types_returns_empty_for_aggregate_queries() -> None:
    assert extract_relationship_types("MATCH (p:Process) RETURN count(p) AS total") == []
    assert extract_relationship_types("") == []


def test_build_answer_subgraph_keeps_only_returned_nodes_and_their_direct_edges() -> None:
    client = FakeNeo4jClient(
        [[
            {"source_eid": "o1", "target_eid": "p1", "relationship_type": "RESPONSIBLE_FOR"},
            {"source_eid": "a1", "target_eid": "p1", "relationship_type": "SERVES"},
        ]]
    )
    seeds = [
        Seed("o1", "OrgUnit", "Controlling"),
        Seed("p1", "Process", "Forecast aktualisieren"),
        Seed("a1", "Application", "BI Data Warehouse"),
    ]

    subgraph = build_answer_subgraph(client, seeds, ["RESPONSIBLE_FOR", "SERVES"])

    assert set(subgraph.nodes) == {"o1", "p1", "a1"}
    assert subgraph.edges == [
        GraphEdge("a1", "p1", "SERVES"),
        GraphEdge("o1", "p1", "RESPONSIBLE_FOR"),
    ]
    assert len(client.queries) == 1
    _, parameters = client.queries[0]
    assert parameters["element_ids"] == ["o1", "p1", "a1"]


def test_chat_diagram_candidate_widens_components_for_long_business_names() -> None:
    nodes = {
        "process": GraphNode("process", "Process", "Eingangsrechnung prüfen und buchen", 0),
        "application": GraphNode("application", "Application", "DATEV Unternehmen Online", 0),
    }

    candidate = _candidate(
        nodes,
        [GraphEdge("application", "process", "SERVES")],
    )

    process_component = next(item for item in candidate["components"] if item["id"] == "n0")
    assert process_component["size"][0] >= 246
    assert candidate["layout"]["cellW"] >= process_component["size"][0]
    assert candidate["layout"]["cols"] <= 4


def test_english_diagram_keeps_business_concepts_out_of_technology_layer() -> None:
    nodes = {"goal": GraphNode("goal", "Goal", "Growth", 0),
             "risk": GraphNode("risk", "Risk", "Outage", 0)}
    candidate = _candidate(nodes, [], locale="en")
    assert candidate["meta"]["locale"] == "en"
    assert candidate["meta"]["title"] == "Chat answer relationships"
    assert [item["type"] for item in candidate["components"]] == ["cloud", "cloud"]


def test_diagram_reserves_space_for_long_relationship_labels() -> None:
    nodes = {"a": GraphNode("a", "Goal", "Growth", 0), "b": GraphNode("b", "Risk", "Outage", 0)}
    candidate = _candidate(nodes, [GraphEdge("b", "a", "ASSOCIATED_WITH")], locale="en")
    assert candidate["layout"]["gapX"] >= 98


@pytest.mark.parametrize(
    ("label", "component_type", "sublabel", "icon"),
    [
        ("Process", "cloud", "Business Process", "active"),
        ("OrgUnit", "cloud", "Actor", "person"),
        ("Role", "cloud", "Actor", "person"),
        ("Application", "frontend", "Application Component", "backend"),
        ("Interface", "frontend", "Application Interface", "messagebus"),
        ("Server", "backend", "Node", "cloud"),
        ("FutureLabel", "backend", "", "none"),
    ],
)
def test_chat_diagram_node_visuals_are_independent_from_archify_types(
    label: str,
    component_type: str,
    sublabel: str,
    icon: str,
) -> None:
    visual = _node_visual(label)

    assert visual.component_type == component_type
    assert visual.sublabel == sublabel
    assert visual.icon == icon


def test_chat_diagram_candidate_applies_the_archimate_oriented_node_visuals() -> None:
    nodes = {
        "process": GraphNode("process", "Process", "Bestellung auslösen", 0),
        "application": GraphNode("application", "Application", "EDI Gateway", 0),
        "interface": GraphNode("interface", "Interface", "EDI API", 0),
        "server": GraphNode("server", "Server", "ns-prd-001", 0),
        "org": GraphNode("org", "OrgUnit", "Buchhaltung", 0),
        "role": GraphNode("role", "Role", "Sachbearbeitung", 0),
    }

    candidate = _candidate(nodes, [])

    assert [(item["type"], item["sublabel"], item["icon"]) for item in candidate["components"]] == [
        ("cloud", "Business Process", "active"),
        ("frontend", "Application Component", "backend"),
        ("frontend", "Application Interface", "messagebus"),
        ("backend", "Node", "cloud"),
        ("cloud", "Actor", "person"),
        ("cloud", "Actor", "person"),
    ]
    assert candidate["meta"]["legend"]["entries"] == {
        "cloud": {"label": "Business Layer"},
        "frontend": {"label": "Application Layer"},
        "backend": {"label": "Technology Layer"},
    }


def test_renderer_evidence_dir_changes_with_the_candidate_content(tmp_path) -> None:
    first = _renderer_evidence_dir(tmp_path, '{"version": 1}')
    second = _renderer_evidence_dir(tmp_path, '{"version": 2}')

    assert first.parent == tmp_path / "evidence"
    assert first != second


def test_renderer_path_uses_configured_renderer(tmp_path, monkeypatch) -> None:
    renderer = tmp_path / "archify.mjs"
    renderer.write_text("export {};", encoding="utf-8")
    monkeypatch.setattr("services.chat_diagram_service.shutil.which", lambda _: "node")

    assert _renderer_path(str(renderer)) == renderer


def test_renderer_path_requires_nodejs(monkeypatch) -> None:
    monkeypatch.setattr("services.chat_diagram_service.shutil.which", lambda _: None)

    with pytest.raises(RuntimeError, match="Node.js"):
        _renderer_path("")


def test_renderer_failure_detail_prefers_archify_diagnostics() -> None:
    completed = subprocess.CompletedProcess(
        args=["archify"],
        returncode=1,
        stdout='{"diagnostics": [{"message": "The candidate has an invalid icon."}]}',
        stderr="fallback error",
    )

    assert _renderer_failure_detail(completed) == "The candidate has an invalid icon."
