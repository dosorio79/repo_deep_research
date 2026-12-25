"""Tests for bounded agentic research behavior."""

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic_ai.exceptions import UnexpectedModelBehavior

from repo_research.graph_models import (
    GRAPH_SCHEMA_VERSION,
    GraphEdge,
    GraphManifest,
    GraphNode,
    GraphSummary,
    NodeLabel,
    RelationshipType,
    RepositoryGraph,
    stable_edge_id,
    stable_node_id,
)
from repo_research.grounding import canonical_change_targets
from repo_research.models import (
    ChangeTarget,
    EvidenceItem,
    ModelUsage,
    ParsedChunk,
    RagMode,
    RepositoryIdentity,
    ResearchAnswer,
    ResearchBudget,
    ResearchRequest,
    ResearchStep,
    RetrievalMode,
    SearchQuery,
    SearchResult,
)
from repo_research.research import (
    BoundedResearchService,
    PydanticAIResearchAgent,
    ResearchAgentResult,
    ResearchAgentRunError,
    ResearchBudgetExceeded,
    ResearchToolContext,
    _model_usage_from_agent_usage,
    _research_system_prompt,
)


class FakeDatabase:
    """Return fixed search results and capture queries."""

    def __init__(
        self, results: list[SearchResult], chunks: list[ParsedChunk] | None = None
    ) -> None:
        self._results = results
        self._chunks = chunks or [result.chunk for result in results]
        self.queries: list[SearchQuery] = []

    def search(self, query: SearchQuery) -> list[SearchResult]:
        self.queries.append(query)
        return self._results

    def get_chunks(
        self, repository_id: str, commit_hash: str, chunk_ids: list[str]
    ) -> list[ParsedChunk]:
        chunks = {chunk.chunk_id: chunk for chunk in self._chunks}
        return [
            chunk
            for chunk_id in chunk_ids
            if (chunk := chunks.get(chunk_id)) is not None
            and chunk.repository_id == repository_id
            and chunk.commit_hash == commit_hash
        ]


class InitialSearchFailingDatabase:
    """Raise before the agent receives seeded evidence."""

    def search(self, query: SearchQuery) -> list[SearchResult]:
        del query
        raise ValueError("initial search failed")

    def get_chunks(
        self, repository_id: str, commit_hash: str, chunk_ids: list[str]
    ) -> list[ParsedChunk]:
        del repository_id, commit_hash, chunk_ids
        return []


class ScriptedAgent:
    """Run a deterministic script against repository tools."""

    def __init__(self, answer: ResearchAnswer) -> None:
        self._answer = answer

    def run_research(
        self,
        *,
        request: ResearchRequest,
        tools: ResearchToolContext,
    ) -> ResearchAgentResult:
        assert request.question
        tools.search_repository("configuration settings")
        return ResearchAgentResult(answer=self._answer)


class GraphExpansionAgent:
    """Expand from seeded evidence and cite the related evidence."""

    def run_research(
        self,
        *,
        request: ResearchRequest,
        tools: ResearchToolContext,
    ) -> ResearchAgentResult:
        related = tools.expand_related(["E1"])
        return ResearchAgentResult(
            answer=ResearchAnswer(
                question=request.question,
                mode=request.mode,
                summary="Use the related test evidence.",
                evidence=[item.evidence_item for item in related],
                confidence=0.8,
            )
        )


class PassiveEvidenceAgent:
    """Return the evidence already prepared for the model without tool calls."""

    def run_research(
        self,
        *,
        request: ResearchRequest,
        tools: ResearchToolContext,
    ) -> ResearchAgentResult:
        return ResearchAgentResult(
            answer=ResearchAnswer(
                question=request.question,
                mode=request.mode,
                summary="Use the prepared evidence.",
                evidence=[item.evidence_item for item in tools.evidence],
                confidence=0.8,
            )
        )


class FakeGraphStore:
    def __init__(self, graph: RepositoryGraph | None = None) -> None:
        self._graph = graph

    def write(self, graph: RepositoryGraph) -> GraphSummary:
        return graph.summary()

    def load(self, repository_id: str, commit_hash: str) -> RepositoryGraph:
        del repository_id, commit_hash
        if self._graph is None:
            raise ValueError("missing graph")
        return self._graph

    def exists(self, repository_id: str, commit_hash: str) -> bool:
        del repository_id, commit_hash
        return self._graph is not None


class UnknownEvidenceAgent:
    """Return an answer that cites evidence the tools never returned."""

    def run_research(
        self,
        *,
        request: ResearchRequest,
        tools: ResearchToolContext,
    ) -> ResearchAgentResult:
        tools.search_repository("configuration settings")
        return ResearchAgentResult(
            answer=ResearchAnswer(
                question=request.question,
                summary="Unsupported answer.",
                evidence=[
                    EvidenceItem(
                        evidence_id="E99",
                        path="invented.py",
                        start_line=1,
                        end_line=1,
                        symbol=None,
                        score=0.0,
                        reason="Not actually available.",
                    )
                ],
                confidence=0.2,
            )
        )


class BudgetExhaustingAgent:
    """Call tools until the configured budget fails."""

    def run_research(
        self,
        *,
        request: ResearchRequest,
        tools: ResearchToolContext,
    ) -> ResearchAgentResult:
        tools.search_repository("first")
        tools.search_repository("second")
        return ResearchAgentResult(
            answer=ResearchAnswer(
                question=request.question,
                summary="Should not be returned.",
                confidence=0.1,
                insufficient_evidence=True,
            )
        )


class FailingUsageAgent:
    """Fail after a model call while preserving usage telemetry."""

    def run_research(
        self,
        *,
        request: ResearchRequest,
        tools: ResearchToolContext,
    ) -> ResearchAgentResult:
        tools.search_repository("settings")
        raise ResearchAgentRunError(
            "maximum search calls exceeded",
            usage=ModelUsage(
                provider="openai",
                model="gpt-5-mini",
                input_tokens=100,
                output_tokens=25,
                total_tokens=125,
            ),
            error_type="ResearchBudgetExceeded",
        )


class FakeAgentUsage:
    """Minimal PydanticAI run usage shape for telemetry conversion tests."""

    input_tokens = 1_000
    output_tokens = 200
    cache_read_tokens = 100
    details = {"reasoning_tokens": 25}


class FakeEmptyAgentUsage:
    """Minimal empty PydanticAI run usage shape."""

    def has_values(self) -> bool:
        return False


class OutputFailingPydanticAgent:
    """PydanticAI-shaped agent that fails structured output validation."""

    def run_sync(self, *_args: object, **_kwargs: object) -> object:
        raise UnexpectedModelBehavior("Exceeded maximum output retries")


@dataclass
class ProtocolChangeTarget:
    """Protocol-shaped target that bypasses Pydantic model validation."""

    reason: str
    evidence_ids: list[str]


def test_research_service_canonicalizes_agent_evidence(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    chunk = _chunk(repository)
    database = FakeDatabase([SearchResult(chunk=chunk, score=0.9)])
    service = BoundedResearchService(
        database=database,
        agent=ScriptedAgent(
            ResearchAnswer(
                question="Which modules change for bounded research?",
                summary="Add a bounded research service.",
                research_steps=[
                    ResearchStep(
                        sequence=1,
                        action="search_repository",
                        rationale="Find the existing settings contract.",
                        evidence_ids=["E1"],
                    )
                ],
                evidence=[
                    EvidenceItem(
                        evidence_id="E1",
                        path="wrong.py",
                        start_line=99,
                        end_line=100,
                        symbol="Wrong",
                        score=0.0,
                        reason="The agent selects the settings evidence.",
                    )
                ],
                change_targets=[
                    ChangeTarget(
                        path="wrong.py",
                        symbol="Wrong",
                        reason="Add M4 settings beside current settings.",
                        evidence_ids=["E1"],
                    )
                ],
                confidence=0.8,
            )
        ),
    )

    run = service.run(
        repository=repository,
        request=ResearchRequest(
            question="Which modules change for bounded research?",
            mode=RagMode.CHANGE,
        ),
    )

    assert run.answer.insufficient_evidence is False
    assert run.answer.evidence[0].path == "src/repo_research/config.py"
    assert run.answer.evidence[0].start_line == 1
    assert run.answer.change_targets[0].path == "src/repo_research/config.py"
    assert run.answer.relevant_files == ["src/repo_research/config.py"]
    assert run.trace.tool_call_count == 1
    assert run.trace.retrieved_chunk_count == 1
    assert run.trace.evidence_ids == ["E1"]
    assert "change impact" in database.queries[0].text
    assert "BoundedResearchService" not in database.queries[0].text


def test_expand_related_returns_only_canonical_same_commit_evidence(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    seed = _chunk(repository)
    related = _chunk(
        repository,
        path="tests/test_config.py",
        symbol="test_settings",
        content="def test_settings():\n    assert True\n",
    )
    database = FakeDatabase([SearchResult(chunk=seed, score=0.9)], [seed, related])
    service = BoundedResearchService(
        database=database,
        graph_store=FakeGraphStore(_graph_for_chunks(repository, seed, related)),
        agent=GraphExpansionAgent(),
    )

    run = service.run(
        repository=repository,
        request=ResearchRequest(question="Which tests change?", mode=RagMode.CHANGE),
    )

    assert [item.chunk_id for item in run.answer.evidence] == [related.chunk_id]
    assert run.answer.evidence[0].reason == (
        "Related through TESTS (test_graph, confidence 1.00)."
    )
    assert run.trace.graph_available is True
    assert run.trace.graph_expansion_count == 1
    assert run.trace.graph_nodes_visited == 1
    assert run.trace.graph_relationship_counts == {"TESTS": 1}


@pytest.mark.parametrize("mode", [RagMode.CHANGE, RagMode.FLOW])
def test_agentic_change_and_flow_preexpand_graph_before_model(
    tmp_path: Path, mode: RagMode
) -> None:
    repository = _repository(tmp_path)
    seed = _chunk(repository)
    related = _chunk(
        repository,
        path="tests/test_config.py",
        symbol="test_settings",
        content="def test_settings():\n    assert True\n",
    )
    database = FakeDatabase([SearchResult(chunk=seed, score=0.9)], [seed, related])
    service = BoundedResearchService(
        database=database,
        graph_store=FakeGraphStore(
            _graph_for_chunks(
                repository,
                seed,
                related,
                relationship=RelationshipType.CALLS
                if mode is RagMode.FLOW
                else RelationshipType.TESTS,
            )
        ),
        agent=PassiveEvidenceAgent(),
    )

    run = service.run(
        repository=repository,
        request=ResearchRequest(question="Which modules change?", mode=mode),
    )

    assert run.trace.graph_available is True
    assert run.trace.graph_expansion_count == 1
    assert run.trace.graph_nodes_visited == 1
    assert run.trace.graph_relationship_counts == {
        ("CALLS" if mode is RagMode.FLOW else "TESTS"): 1
    }
    assert [item.chunk_id for item in run.answer.evidence] == [
        seed.chunk_id,
        related.chunk_id,
    ]


def test_agentic_locate_does_not_preexpand_graph(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    seed = _chunk(repository)
    related = _chunk(
        repository,
        path="tests/test_config.py",
        symbol="test_settings",
        content="def test_settings():\n    assert True\n",
    )
    database = FakeDatabase([SearchResult(chunk=seed, score=0.9)], [seed, related])
    service = BoundedResearchService(
        database=database,
        graph_store=FakeGraphStore(_graph_for_chunks(repository, seed, related)),
        agent=PassiveEvidenceAgent(),
    )

    run = service.run(
        repository=repository,
        request=ResearchRequest(question="Where is Settings?", mode=RagMode.LOCATE),
    )

    assert run.trace.graph_available is True
    assert run.trace.graph_expansion_count == 0
    assert run.trace.graph_nodes_visited == 0
    assert [item.chunk_id for item in run.answer.evidence] == [seed.chunk_id]


def test_agentic_preexpand_respects_zero_graph_budget(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    seed = _chunk(repository)
    related = _chunk(
        repository,
        path="tests/test_config.py",
        symbol="test_settings",
        content="def test_settings():\n    assert True\n",
    )
    database = FakeDatabase([SearchResult(chunk=seed, score=0.9)], [seed, related])
    service = BoundedResearchService(
        database=database,
        graph_store=FakeGraphStore(_graph_for_chunks(repository, seed, related)),
        agent=PassiveEvidenceAgent(),
    )

    run = service.run(
        repository=repository,
        request=ResearchRequest(
            question="Which modules change?",
            mode=RagMode.CHANGE,
            budget=ResearchBudget(max_graph_expansions=0),
        ),
    )

    assert run.trace.graph_available is True
    assert run.trace.graph_expansion_count == 0
    assert run.trace.graph_nodes_visited == 0
    assert [item.chunk_id for item in run.answer.evidence] == [seed.chunk_id]


def test_research_prompt_guides_agent_to_use_graph_expanded_evidence() -> None:
    prompt = _research_system_prompt()

    assert "graph-expanded evidence" in prompt
    assert "change or flow" in prompt


def test_missing_graph_falls_back_to_semantic_research(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    chunk = _chunk(repository)
    database = FakeDatabase([SearchResult(chunk=chunk, score=0.9)])
    service = BoundedResearchService(
        database=database,
        graph_store=FakeGraphStore(None),
        agent=ScriptedAgent(
            ResearchAnswer(
                question="Which modules change?",
                mode=RagMode.CHANGE,
                summary="Use semantic evidence.",
                evidence=[chunk_evidence("E1", chunk)],
                confidence=0.7,
            )
        ),
    )

    run = service.run(
        repository=repository,
        request=ResearchRequest(question="Which modules change?", mode=RagMode.CHANGE),
    )

    assert run.trace.graph_available is False
    assert run.trace.graph_fallback_reason == "missing graph"
    assert run.answer.evidence[0].evidence_id == "E1"


def test_canonical_change_targets_skips_targets_without_valid_evidence() -> None:
    evidence = EvidenceItem(
        evidence_id="E1",
        path="src/repo_research/config.py",
        start_line=1,
        end_line=3,
        symbol="Settings",
        score=0.9,
        reason="Canonical evidence.",
    )

    targets = canonical_change_targets(
        [
            ProtocolChangeTarget(reason="No evidence.", evidence_ids=[]),
            ProtocolChangeTarget(reason="Unknown evidence.", evidence_ids=["E99"]),
            ProtocolChangeTarget(
                reason="Use valid evidence.", evidence_ids=["E99", "E1"]
            ),
        ],
        {"E1": evidence},
    )

    assert len(targets) == 1
    assert targets[0].path == "src/repo_research/config.py"
    assert targets[0].symbol == "Settings"
    assert targets[0].evidence_ids == ["E1"]


def test_research_agent_usage_maps_to_trace_model_usage() -> None:
    usage = _model_usage_from_agent_usage(
        provider="openai",
        model="gpt-5-mini",
        usage=FakeAgentUsage(),
    )

    assert usage is not None
    assert usage.provider == "openai"
    assert usage.model == "gpt-5-mini"
    assert usage.input_tokens == 1_000
    assert usage.output_tokens == 200
    assert usage.total_tokens == 1_200
    assert usage.cached_input_tokens == 100
    assert usage.reasoning_tokens == 25
    assert usage.estimated_cost_usd is not None
    assert usage.pricing_source != "unknown"


def test_research_agent_usage_ignores_empty_run_usage() -> None:
    usage = _model_usage_from_agent_usage(
        provider="openai",
        model="gpt-5-mini",
        usage=FakeEmptyAgentUsage(),
    )

    assert usage is None


def test_pydantic_agent_wraps_unexpected_output_errors(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    tools = ResearchToolContext(
        database=FakeDatabase([SearchResult(chunk=_chunk(repository), score=0.9)]),
        repository=repository,
        root_path=tmp_path,
        request=ResearchRequest(question="How does parsing flow?"),
    )
    agent = object.__new__(PydanticAIResearchAgent)
    agent._agent = cast(Any, OutputFailingPydanticAgent())
    agent._provider = "openai"
    agent._model_name = "gpt-5-mini"

    with pytest.raises(ResearchAgentRunError) as exc_info:
        agent.run_research(
            request=ResearchRequest(question="How does parsing flow?"),
            tools=tools,
        )

    assert "Exceeded maximum output retries" in str(exc_info.value)
    assert exc_info.value.error_type == "UnexpectedModelBehavior"


def test_research_service_preserves_model_usage_on_agent_error(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    service = BoundedResearchService(
        database=FakeDatabase([SearchResult(chunk=_chunk(repository), score=0.9)]),
        agent=FailingUsageAgent(),
    )

    run = service.run(
        repository=repository,
        request=ResearchRequest(question="Which modules change?"),
    )

    assert run.answer.insufficient_evidence is False
    assert run.answer.change_targets
    assert run.trace.error_type == "ResearchBudgetExceeded"
    assert run.trace.model_usage[0].input_tokens == 100
    assert run.trace.model_usage[0].output_tokens == 25
    assert run.trace.total_estimated_cost_usd is None


def test_research_service_returns_fallback_when_initial_search_fails(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    service = BoundedResearchService(
        database=InitialSearchFailingDatabase(),
        agent=ScriptedAgent(
            ResearchAnswer(
                question="Which modules change?",
                summary="Should not run.",
                confidence=0.1,
            )
        ),
    )

    run = service.run(
        repository=repository,
        request=ResearchRequest(question="Which modules change?"),
    )

    assert run.answer.insufficient_evidence is True
    assert run.answer.evidence == []
    assert run.trace.error_type == "ValueError"
    assert run.trace.error_message == "initial search failed"
    assert run.trace.latency_ms_model is not None


def test_research_service_rejects_unknown_agent_evidence(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    service = BoundedResearchService(
        database=FakeDatabase([SearchResult(chunk=_chunk(repository), score=0.9)]),
        agent=UnknownEvidenceAgent(),
    )

    run = service.run(
        repository=repository,
        request=ResearchRequest(question="Which modules change?"),
    )

    assert run.answer.insufficient_evidence is True
    assert run.answer.evidence[0].path == "src/repo_research/config.py"
    assert "unknown evidence IDs" in run.answer.unresolved_questions[0]


def test_research_service_returns_bounded_change_plan_on_search_budget(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    service = BoundedResearchService(
        database=FakeDatabase([SearchResult(chunk=_chunk(repository), score=0.9)]),
        agent=BudgetExhaustingAgent(),
    )

    run = service.run(
        repository=repository,
        request=ResearchRequest(
            question="Which modules change?",
            budget=ResearchBudget(
                max_searches=1,
                max_file_reads=1,
                max_total_tool_calls=2,
            ),
        ),
    )

    assert run.answer.insufficient_evidence is False
    assert run.answer.summary.startswith("Bounded change-impact plan")
    assert run.answer.evidence[0].path == "src/repo_research/config.py"
    assert run.answer.change_targets[0].path == "src/repo_research/config.py"
    assert run.answer.change_targets[0].evidence_ids == ["E1"]
    assert (
        run.answer.research_steps[1].action == "Stopped at configured research budget."
    )
    assert any("tests" in step.lower() for step in run.answer.implementation_flow)
    assert run.answer.confidence == 0.35
    assert run.trace.error_type == "ResearchBudgetExceeded"
    assert run.trace.error_message is not None
    assert "maximum search calls exceeded" in run.trace.error_message
    assert run.trace.tool_call_count == 1


def test_research_tools_block_file_reads_outside_root(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    tools = ResearchToolContext(
        database=FakeDatabase([]),
        repository=repository,
        root_path=tmp_path,
        request=ResearchRequest(question="Read a file"),
    )

    with pytest.raises(ValueError, match="cannot escape"):
        tools.read_file("../outside.py")
    (tmp_path / "file.py").touch()
    (tmp_path / "alias.py").symlink_to(tmp_path / "file.py")
    with pytest.raises(ValueError):
        tools.read_file("alias.py")


def test_research_tools_block_local_environment_and_allow_example(
    tmp_path: Path,
) -> None:
    for name in (".env.local", ".env.example"):
        (tmp_path / name).write_text("EXAMPLE_SETTING=placeholder", encoding="utf-8")
    tools = ResearchToolContext(
        database=FakeDatabase([]),
        repository=_repository(tmp_path),
        root_path=tmp_path,
        request=ResearchRequest(question="Read a configuration example"),
    )

    with pytest.raises(ValueError, match="not allowed"):
        tools.read_file(".env.local")
    assert tools.read_file(".env.example").path == ".env.example"


def test_research_tools_read_file_adds_citable_evidence(tmp_path: Path) -> None:
    (tmp_path / "module.py").write_text(
        "line1\nline2\nline3\n",
        encoding="utf-8",
    )
    repository = _repository(tmp_path)
    tools = ResearchToolContext(
        database=FakeDatabase([]),
        repository=repository,
        root_path=tmp_path,
        request=ResearchRequest(question="Read a file"),
    )

    evidence = tools.read_file("module.py", start_line=2, end_line=3)

    assert evidence.evidence_id == "E1"
    assert evidence.path == "module.py"
    assert evidence.start_line == 2
    assert evidence.end_line == 3
    assert evidence.content == "line2\nline3"
    assert tools.file_read_calls == 1
    assert tools.total_tool_calls == 1


def test_research_tools_enforce_total_tool_budget(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    tools = ResearchToolContext(
        database=FakeDatabase([SearchResult(chunk=_chunk(repository), score=0.9)]),
        repository=repository,
        root_path=tmp_path,
        request=ResearchRequest(
            question="Find settings",
            budget=ResearchBudget(
                max_searches=1,
                max_file_reads=1,
                max_total_tool_calls=1,
            ),
        ),
    )

    tools.search_repository("settings")
    with pytest.raises(ResearchBudgetExceeded, match="total"):
        tools.read_chunk("E1")


def test_research_tools_find_symbol_filters_results(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    database = FakeDatabase(
        [
            SearchResult(chunk=_chunk(repository, symbol="Settings"), score=0.9),
            SearchResult(chunk=_chunk(repository, symbol="Other"), score=0.8),
        ]
    )
    tools = ResearchToolContext(
        database=database,
        repository=repository,
        root_path=tmp_path,
        request=ResearchRequest(question="Find Settings"),
    )

    evidence = tools.find_symbol("Settings")

    assert [item.symbol for item in evidence] == ["Settings"]
    assert database.queries[0].text == "Settings"
    assert database.queries[0].mode is RetrievalMode.DENSE


def _repository(root: Path) -> RepositoryIdentity:
    return RepositoryIdentity(
        name="sample",
        root_path=root,
        branch="main",
        commit_hash="abc123",
    )


def _chunk(
    repository: RepositoryIdentity,
    *,
    path: str = "src/repo_research/config.py",
    symbol: str = "Settings",
    content: str = "class Settings:\n    pass\n",
) -> ParsedChunk:
    return ParsedChunk(
        chunk_id=f"{path}:{symbol}",
        repository_id=repository.repository_id,
        commit_hash=repository.commit_hash,
        path=path,
        language="python",
        chunk_type="class",
        symbol=symbol,
        start_line=1,
        end_line=3,
        content=content,
        content_hash=f"hash-{path}-{symbol}",
    )


def chunk_evidence(evidence_id: str, chunk: ParsedChunk) -> EvidenceItem:
    return EvidenceItem(
        evidence_id=evidence_id,
        path=chunk.path,
        start_line=chunk.start_line,
        end_line=chunk.end_line,
        symbol=chunk.symbol,
        score=0.9,
        reason="Seed evidence.",
        content=chunk.content,
    )


def _graph_for_chunks(
    repository: RepositoryIdentity,
    seed: ParsedChunk,
    related: ParsedChunk,
    *,
    relationship: RelationshipType = RelationshipType.TESTS,
) -> RepositoryGraph:
    seed_node = GraphNode(
        id=stable_node_id(
            repository.repository_id,
            repository.commit_hash,
            "Symbol",
            seed.chunk_id,
        ),
        repository_id=repository.repository_id,
        commit_hash=repository.commit_hash,
        labels=[NodeLabel.SYMBOL],
        key=seed.chunk_id,
        path=seed.path,
        symbol=seed.symbol,
        chunk_id=seed.chunk_id,
    )
    related_node = GraphNode(
        id=stable_node_id(
            repository.repository_id,
            repository.commit_hash,
            "Symbol",
            related.chunk_id,
        ),
        repository_id=repository.repository_id,
        commit_hash=repository.commit_hash,
        labels=[NodeLabel.SYMBOL],
        key=related.chunk_id,
        path=related.path,
        symbol=related.symbol,
        chunk_id=related.chunk_id,
    )
    edge = GraphEdge(
        id=stable_edge_id(
            repository.repository_id,
            repository.commit_hash,
            seed_node.id,
            related_node.id,
            relationship.value,
            "test_graph",
        ),
        repository_id=repository.repository_id,
        commit_hash=repository.commit_hash,
        source=seed_node.id,
        target=related_node.id,
        type=relationship,
        confidence=1.0,
        method="test_graph",
    )
    return RepositoryGraph(
        manifest=GraphManifest(
            schema_version=GRAPH_SCHEMA_VERSION,
            repository_id=repository.repository_id,
            repository_name=repository.name,
            branch=repository.branch,
            commit_hash=repository.commit_hash,
            generated_at=datetime(2026, 1, 1, tzinfo=UTC),
            node_count=2,
            edge_count=1,
            edge_counts_by_type={relationship.value: 1},
        ),
        nodes=[seed_node, related_node],
        edges=[edge],
    )
