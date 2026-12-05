from datetime import date, timedelta
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import time

import httpx
import pytest
import yaml

from recallvault.config import AppConfig
from recallvault.indexer import Indexer, _frontmatter, recent_entries
from recallvault.models import ActivityEntry, ConsolidationReport, InboxItem, PageDocument, PageType, RecallResponse, SearchQuery
from recallvault.models_client import EmbeddingClient, RerankerClient
from recallvault.search import SearchEngine, build_consolidation_report, recall_page, recall_persona, recall_query, recall_workstream_brief
from recallvault.tokenizer import build_fts_query, tokenize_for_index
from recallvault.vault_fs import init_vault, parse_page, write_page, write_persona, write_recent, write_workstreams, submit_inbox


@pytest.fixture
def vault(tmp_path):
    return init_vault(tmp_path / "vault")


def dates(vault, page_id, created="2000-01-01", updated="2000-01-02"):
    path = vault / "wiki" / (page_id + ".md")
    metadata, body = _frontmatter(path.read_text(encoding="utf-8"))
    metadata.update(created=created, updated=updated)
    path.write_text("---\n" + yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False) + "---\n\n" + body, encoding="utf-8", newline="\n")


def relaxed_config(**retrieval):
    return AppConfig(retrieval={"min_score": 0, "relative_cutoff": 0, **retrieval})


def stage(response, name):
    return next(item for item in response.trace if item.name == name)


def test_workstream_fields_legacy_id_and_inbox_defaults(vault):
    doc = parse_page("---\nid: projects/legacy\nworkstream: alpha\n---\n# Legacy\n", "projects/legacy")
    assert doc.page_id == "projects/legacy" and doc.workstream == "alpha"
    assert parse_page("---\npage_id: null\nid: projects/legacy\n---\n# Legacy\n", "projects/legacy").page_id == "projects/legacy"
    page = write_page(vault, "projects/main", workstream="alpha", sections={"Context": "background"})
    assert page.workstream == "alpha" and "workstream: alpha" in Path(page.file_path).read_text(encoding="utf-8")
    assert write_page(vault, "projects/main", sections={"New": "text"}).workstream == "alpha"
    assert write_page(vault, "projects/main", workstream="").workstream == ""
    typed = PageDocument(page_id="concepts/typed", title="Typed", workstream="beta")
    assert write_page(vault, typed).workstream == "beta"
    activity = write_recent(vault, ActivityEntry(content="first activity", workstream="alpha"), entry_date=date.today())
    revised = write_recent(vault, "revised activity", entry_date=activity.date, replaces_hash=activity.short_hash)
    assert revised.workstream == "alpha"
    parsed = recent_entries(Path(activity.file_path).read_text(encoding="utf-8"), activity.date[:7])
    assert parsed[0]["workstream"] == "alpha" and parsed[0]["content"] == "revised activity"
    item = submit_inbox(vault, "Page", "content", source="cli", suggested_type="decision")
    metadata, _ = _frontmatter(Path(item.file_path).read_text(encoding="utf-8"))
    assert metadata["source"] == "cli" and metadata["suggested_type"] == "decision"
    assert InboxItem(title="x", content="").source == "web"
    assert SearchQuery(query="x").date_from == "" and SearchQuery(query="x").workstream == ""
    assert RecallResponse(query="").links == [] and not ConsolidationReport().needs_consolidation


def test_tokenizer_technical_tokens_and_chinese_core():
    tokens = tokenize_for_index("EADDRINUSE docker-compose kearril/tacit-memory python3.13 CamelCase").split()
    assert {"eaddrinuse", "docker-compose", "kearril/tacit-memory", "python3.13", "docker", "compose", "python3", "13", "camel", "case"} <= set(tokens)
    expression, core, extras = build_fts_query("我之前在 Windows 上怎么解决端口被占用的问题？")
    assert {"windows", "端口", "占用"} <= set(core)
    assert "之前" not in core and "怎么" not in core and "问题" not in core
    assert " OR " in expression
    assert build_fts_query("端")[1] == ["端"]
    assert build_fts_query("我")[1] == ["我"]


def test_conversational_chinese_query_has_precise_recall(vault):
    write_page(vault, "playbooks/ports", title="Windows 端口占用排查", sections={"解决方法": "EADDRINUSE：用 netstat -ano 找到占用端口的进程，taskkill 释放端口。"})
    write_page(vault, "playbooks/setup", title="Windows 安装环境", sections={"操作": "安装 Python 与 Docker，准备开发。"})
    write_page(vault, "concepts/ports", title="网络端口概念", sections={"说明": "端口是网络传输的地址组成部分。"})
    response = SearchEngine(vault).recall_query("我之前在 Windows 上怎么解决端口被占用的问题？")
    assert response.hits[0].page_id == "playbooks/ports"
    assert stage(response, "fts").details["core_tokens"]


@pytest.mark.parametrize("text", ['AND OR NOT NEAR', '" EADDRINUSE * : ( ) + -', 'title:Windows OR body:*', 'NEAR(foo bar, 5)', '"""', '* : () {} [] !', 'C:\\Windows\\python3.13', '端口 OR "占用"', "' ; DROP TABLE chunks; --"])
def test_fts_special_symbols_cannot_become_sqlite_syntax(vault, text):
    write_page(vault, "concepts/syntax", content="# Windows EADDRINUSE\n\n## Syntax\nAND OR NOT NEAR foo bar 端口占用 python3.13")
    response = SearchEngine(vault).recall_query(text)
    assert len(response.trace) == 8


def test_aliases_have_more_weight_than_body(vault):
    write_page(vault, "concepts/alias", title="A", aliases=["SynonymNeedle"], sections={"Details": "ordinary content"})
    write_page(vault, "concepts/body", title="B", sections={"Details": "SynonymNeedle ordinary content"})
    response = SearchEngine(vault).recall_query("SynonymNeedle")
    assert response.hits[0].page_id == "concepts/alias"
    scores = {hit.page_id: hit.score for hit in response.hits}
    assert scores["concepts/alias"] > scores["concepts/body"]


def test_incremental_scan_manual_edits_deletes_and_single_file(vault):
    page = write_page(vault, "concepts/manual", sections={"Body": "Legacytoken"})
    engine = SearchEngine(vault)
    assert any(hit.page_id == page.page_id for hit in engine.recall_query("Legacytoken").hits)
    assert engine.indexer.sync_incremental()["updated"] == 0
    path = Path(page.file_path)
    path.write_text(path.read_text(encoding="utf-8").replace("Legacytoken", "Freshmarker"), encoding="utf-8")
    assert engine.recall_query("Freshmarker").hits[0].page_id == page.page_id
    assert not engine.recall_query("Legacytoken").hits
    path.write_text(path.read_text(encoding="utf-8").replace("Freshmarker", "Singletarget"), encoding="utf-8")
    assert engine.indexer.index_file(path)["updated"] == 1
    assert engine.recall_query("Singletarget").hits
    path.unlink()
    assert not engine.recall_query("Singletarget").hits
    assert all(row["page_id"] != page.page_id for row in engine.indexer.all_documents())
    with pytest.raises(ValueError):
        engine.indexer.index_file("../outside.md")


def test_sqlite_pragmas_and_rebuild_after_database_deletion(vault):
    write_page(vault, "concepts/rebuild", title="RebuildNeedle", related=["concepts/reference"], sections={"Body": "content"})
    indexer = Indexer(vault)
    indexer.sync_incremental()
    before = indexer.get_stats()
    with indexer.connection() as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    indexer.db_path.unlink()  # No leaked live connection prevents deletion on Windows.
    indexer.reindex()
    after = indexer.get_stats()
    assert {key: before[key] for key in ("documents", "chunks", "edges")} == {key: after[key] for key in ("documents", "chunks", "edges")}
    assert SearchEngine(vault, indexer=indexer).recall_query("RebuildNeedle").hits


def test_invalid_manual_edit_removes_stale_search_and_recovers(vault):
    page = write_page(vault, "concepts/invalid", title="InvalidNeedle", sections={"Body": "before"})
    engine = SearchEngine(vault)
    assert engine.recall_query("InvalidNeedle").hits
    original = Path(page.file_path).read_text(encoding="utf-8")
    Path(page.file_path).write_text("---\n- broken mapping\n---\n# InvalidNeedle", encoding="utf-8")
    response = engine.recall_query("InvalidNeedle")
    assert not response.hits and stage(response, "sync").details["state"] == "degraded"
    Path(page.file_path).write_text(original, encoding="utf-8")
    assert engine.recall_query("InvalidNeedle").hits


@pytest.mark.parametrize("filter_fields, expected", [
    ({"types": ["playbook"]}, {"playbooks/a"}),
    ({"tags": ["special", "windows"]}, {"playbooks/a"}),
    ({"workstream": "alpha"}, {"playbooks/a", "projects/b"}),
    ({"status": "draft"}, {"projects/b"}),
    ({"date_from": "2020-01-01", "date_to": "2020-12-31"}, {"playbooks/a"}),
    ({"tags": ["missing"]}, set()),
])
def test_structured_filters(vault, filter_fields, expected):
    write_page(vault, "playbooks/a", title="FilterNeedle", tags=["special", "windows"], workstream="alpha")
    write_page(vault, "projects/b", title="FilterNeedle", status="draft", tags=["windows"], workstream="alpha")
    write_page(vault, "concepts/c", title="FilterNeedle", workstream="beta")
    dates(vault, "playbooks/a", updated="2020-05-01")
    response = SearchEngine(vault, relaxed_config()).recall_query(SearchQuery(query="FilterNeedle", **filter_fields))
    assert {hit.page_id for hit in response.hits} == expected


@pytest.mark.parametrize("url, expected_path", [("https://models.test/v1", "/v1/embeddings"), ("https://models.test/v1/embeddings", "/v1/embeddings")])
@pytest.mark.asyncio
async def test_embedding_http_payload_normalization_and_probe(url, expected_path):
    requests = []
    def handler(request):
        requests.append(request)
        payload = json.loads(request.content)
        return httpx.Response(200, json={"data": [{"index": i, "embedding": [3, 4]} for i in reversed(range(len(payload["input"])))]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = EmbeddingClient(dict(url=url, model="embedding-a", dimensions=2, api_key="config-private-value"), http_client=http)
        assert client.is_configured
        vector = await client.embed("text")
        assert vector == pytest.approx([0.6, 0.8])
        assert requests[0].url.path == expected_path
        assert json.loads(requests[0].content)["dimensions"] == 2
        result = await client.probe()
        assert result["ok"] and result["configured"] and result["dimensions"] == 2
        assert result["latency_ms"] >= 0
        assert "config-private-value" not in str(result)


@pytest.mark.asyncio
async def test_unconfigured_clients_do_not_make_requests():
    def forbidden(request):
        raise AssertionError("Unconfigured model must not contact HTTP")
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as http:
        for client in (EmbeddingClient({"url": "https://models.test"}, http_client=http), RerankerClient({"model": "x"}, http_client=http)):
            assert not client.is_configured
            assert await client.probe() == dict(configured=False, ok=False, latency_ms=0.0, dimensions=0, error="")
            assert client.last_error == "" and client.last_state == "skipped"
        assert await EmbeddingClient(http_client=http).embed("text") is None


@pytest.mark.parametrize("failure, expected_calls", [("500", 2), ("timeout", 2), ("401", 1), ("invalid", 1)])
@pytest.mark.asyncio
async def test_model_failures_are_bounded_and_secret_free(failure, expected_calls):
    calls = []
    def handler(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("config-private-value in server error", request=request)
        if failure == "invalid":
            return httpx.Response(200, json={"bad": "config-private-value"})
        return httpx.Response(int(failure), text="config-private-value")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = EmbeddingClient(dict(url="https://models.test", model="x", api_key="config-private-value"), http_client=http)
        result = await client.probe()
        assert not result["ok"] and result["configured"] and result["error"]
        assert len(calls) == expected_calls
        assert client.last_state == "degraded" and "config-private-value" not in str(result)


@pytest.mark.asyncio
async def test_transient_embedding_error_retries_only_once_and_recovers():
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(503 if len(calls) == 1 else 200, json={"data": [{"index": 0, "embedding": [1, 0]}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = EmbeddingClient(dict(url="https://models.test", model="x"), http_client=http)
        assert await client.embed("text") == [1, 0]
        assert len(calls) == 2 and not client.last_error


@pytest.mark.parametrize("vector", [[], [0, 0], [float("nan"), 1], [1, 2, 3]])
@pytest.mark.asyncio
async def test_bad_embedding_vectors_degrade(vector):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [{"index": 0, "embedding": vector}]}))) as http:
        client = EmbeddingClient(dict(url="https://models.test", model="x", dimensions=2), http_client=http)
        assert await client.embed("text") is None


@pytest.mark.parametrize("provider, response", [
    ("cohere", {"results": [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.2}]}),
    ("jina", {"results": [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.2}]}),
    ("jina", {"data": [{"index": 1, "score": 0.9}, {"index": 0, "score": 0.2}]}),
    ("cloudflare", {"result": {"response": [{"id": 1, "score": 0.9}, {"id": 0, "score": 0.2}]}, "success": True}),
])
@pytest.mark.asyncio
async def test_reranker_response_formats(provider, response):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=response))) as http:
        client = RerankerClient(dict(url="https://models.test/v1", model="reranker", provider=provider), http_client=http)
        assert await client.rerank("query", ["first", "second"]) == [(1, 0.9), (0, 0.2)]


class ToyEmbedding:
    is_configured = True

    def __init__(self, model_id="toy-a", dimensions=2):
        self.model_id = model_id
        self.dimensions = dimensions
        self.calls = []
        self.batch_calls = 0

    async def embed(self, text):
        self.calls.append(text)
        positive = any(word in text.casefold() for word in ("orchid", "floral intent"))
        return [float(positive), float(not positive)] + [0.0] * (self.dimensions - 2)

    async def embed_many(self, texts):
        self.batch_calls += 1
        return [await self.embed(text) for text in texts]


def test_vector_cosine_rrf_and_model_dimension_switch_recomputes(vault):
    write_page(vault, "concepts/orchid", title="Orchid", sections={"Care": "orchid cultivation"})
    write_page(vault, "concepts/database", title="Database", sections={"Ops": "SQL transactions"})
    client = ToyEmbedding()
    engine = SearchEngine(vault, embedding_client=client)
    semantic = engine.recall_query("floral intent")
    assert semantic.hits[0].page_id == "concepts/orchid"
    assert max(row["score"] for row in stage(semantic, "vector").details["candidates"]) == pytest.approx(1.0)
    hybrid = engine.recall_query("orchid")
    assert hybrid.hits[0].page_id == "concepts/orchid"
    assert any(row["fts_rank"] and row["vector_rank"] for row in stage(hybrid, "rrf").details["candidates"])
    batches = client.batch_calls
    assert engine.indexer.sync_embeddings(client)["updated"] == 0 and client.batch_calls == batches
    for model_id, dimensions in (("toy-b", 2), ("toy-b", 3)):
        client.model_id, client.dimensions = model_id, dimensions
        response = engine.recall_query("floral intent")
        assert response.hits[0].page_id == "concepts/orchid"
        vectors = engine.indexer.vectors(model_id, dimensions)
        assert vectors and all(len(vector) == dimensions for vector in vectors.values())
        assert client.batch_calls > batches
        batches = client.batch_calls
    assert not engine.indexer.vectors("nonexistent-model", 2)
    assert not engine.indexer.vectors("toy-a", 3)


def test_unchanged_section_vectors_are_reused_and_deletion_cascades(vault):
    page = write_page(vault, "concepts/orchid", sections={"Keep": "orchid", "Change": "before"})
    indexer = Indexer(vault)
    indexer.sync_incremental()
    client = ToyEmbedding()
    assert indexer.sync_embeddings(client)["updated"] == indexer.get_stats()["chunks"]
    write_page(vault, page.page_id, sections={"Change": "after"})
    indexer.sync_incremental()
    assert indexer.sync_embeddings(client)["updated"] == 1
    Path(page.file_path).unlink()
    indexer.sync_incremental()
    with indexer.connection() as connection:
        assert connection.execute("SELECT count(*) FROM embeddings e LEFT JOIN chunks c ON e.chunk_id=c.chunk_id WHERE c.chunk_id IS NULL").fetchone()[0] == 0


def test_bad_model_dimensions_degrade_to_fts(vault):
    write_page(vault, "concepts/orchid", title="Orchid")
    class WrongDimensions(ToyEmbedding):
        async def embed(self, text):
            return [1, 0]
    engine = SearchEngine(vault, embedding_client=WrongDimensions(dimensions=3))
    response = engine.recall_query("orchid")
    assert response.hits[0].page_id == "concepts/orchid"
    assert stage(response, "vector").details["state"] == "degraded" and response.warnings


@pytest.mark.parametrize("kind", ["related", "supersedes", "wikilink"])
def test_graph_expands_both_directions_only_one_hop_and_returns_links(vault, kind):
    kwargs = {kind: ["concepts/b"]} if kind != "wikilink" else {}
    write_page(vault, "concepts/a", title="AnchorAlpha", sections={"Details": "[[concepts/b]]" if kind == "wikilink" else "alpha"}, **kwargs)
    write_page(vault, "concepts/b", title="AnchorBeta", related=["concepts/c"])
    write_page(vault, "concepts/c", title="AnchorGamma")
    engine = SearchEngine(vault)
    response = engine.recall_query(SearchQuery(query="AnchorAlpha", top_k=1))
    assert response.hits[0].page_id == "concepts/a"
    assert "concepts/b" in response.links and "concepts/c" not in response.links
    expanded = [row for row in stage(response, "graph_expand").details["candidates"] if row["reason"].startswith("1-hop")]
    assert expanded and all("concepts/c" != row["page_id"] for row in expanded)
    reverse = engine.recall_query(SearchQuery(query="AnchorBeta", top_k=1))
    assert "concepts/a" in reverse.links


def test_graph_cannot_bypass_structured_filters(vault):
    write_page(vault, "projects/a", title="AnchorFilter", related=["concepts/b"], workstream="alpha")
    write_page(vault, "concepts/b", workstream="beta")
    response = SearchEngine(vault).recall_query(SearchQuery(query="AnchorFilter", workstream="alpha"))
    assert all(hit.metadata["workstream"] == "alpha" for hit in response.hits)
    assert "concepts/b" not in response.links


class ToyReranker:
    is_configured = True

    async def rerank(self, query, documents):
        return [(i, 0.98 if "special winner" in text else 0.1) for i, text in enumerate(documents)]


def test_mocked_reranker_changes_order(vault):
    write_page(vault, "concepts/a", title="SharedSignal", sections={"Body": "ordinary"})
    write_page(vault, "concepts/b", title="SharedSignal", sections={"Body": "special winner"})
    response = SearchEngine(vault, reranker_client=ToyReranker()).recall_query("SharedSignal")
    assert response.hits[0].page_id == "concepts/b"
    assert stage(response, "rerank").details["state"] == "ok"


@pytest.mark.parametrize("failure", ["500", "timeout"])
@pytest.mark.asyncio
async def test_reranker_http_failures_do_not_stop_search(vault, failure):
    write_page(vault, "concepts/a", title="FallbackSignal")
    calls = []
    def handler(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("private-config-value", request=request)
        return httpx.Response(500, text="private-config-value")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        reranker = RerankerClient(dict(url="https://models.test", model="x", api_key="private-config-value"), http_client=http)
        response = await SearchEngine(vault, reranker_client=reranker).async_recall_query("FallbackSignal")
        assert response.hits[0].page_id == "concepts/a"
        assert stage(response, "rerank").details["state"] == "degraded" and len(calls) == 2
        assert "private-config-value" not in response.model_dump_json()


def test_wiki_has_zero_time_decay_and_recent_half_life(vault):
    write_page(vault, "concepts/old", title="ChronologySignal", sections={"Body": "same words"})
    write_page(vault, "concepts/new", title="ChronologySignal", sections={"Body": "same words"})
    dates(vault, "concepts/old")
    write_recent(vault, "ChronologySignal", entry_date=date.today())
    old_day = date.today() - timedelta(days=30)
    write_recent(vault, "ChronologySignal", entry_date=old_day)
    floor_day = date.today() - timedelta(days=300)
    write_recent(vault, "ChronologySignal", entry_date=floor_day)
    response = SearchEngine(vault, relaxed_config(max_activities_ratio=1)).recall_query("ChronologySignal")
    wiki = {hit.page_id: hit.score for hit in response.hits if hit.source == "wiki"}
    assert wiki["concepts/old"] == pytest.approx(wiki["concepts/new"])
    details = stage(response, "whitebox_score").details["candidates"]
    recent = [row for row in details if row["source"] == "recent"]
    assert sorted(row["factor"] for row in recent) == pytest.approx([0.35, 0.5, 1.0])
    assert all(row["factor"] == 1 for row in details if row["source"] == "wiki")


@pytest.mark.parametrize("overturned", [False, True])
def test_superseded_or_overturned_is_penalized_and_replacement_promoted(vault, overturned):
    write_page(vault, "decisions/old", title="OldDecisionSignal", status="active" if overturned else "superseded", sections={"Context": "old approach", **({"Overturned": "reason"} if overturned else {})})
    write_page(vault, "decisions/new", title="Replacement", supersedes=["decisions/old"], sections={"Context": "new approach"})
    response = SearchEngine(vault, relaxed_config()).recall_query("OldDecisionSignal")
    assert response.hits[0].page_id == "decisions/new"
    rows = stage(response, "whitebox_score").details["candidates"]
    assert all(row["factor"] == 0.65 for row in rows if row["page_id"] == "decisions/old")
    assert any("promoted" in row["reason"] for row in rows if row["page_id"] == "decisions/new")


@pytest.mark.parametrize("status", ["archived", "draft"])
def test_archived_and_draft_have_only_mild_penalty(vault, status):
    write_page(vault, "concepts/status", title="StatusSignal", status=status)
    response = SearchEngine(vault).recall_query("StatusSignal")
    assert response.hits and all(row["factor"] == 0.85 for row in stage(response, "whitebox_score").details["candidates"])


def test_overturned_heading_in_code_does_not_penalize(vault):
    write_page(vault, "concepts/code", title="FenceSignal", sections={"Code": "~~~\n## Overturned\ncomment\n~~~"})
    response = SearchEngine(vault).recall_query("FenceSignal")
    assert all(row["factor"] == 1 for row in stage(response, "whitebox_score").details["candidates"])


def test_activity_slots_and_include_activities_filter(vault):
    for i in range(5):
        write_page(vault, f"concepts/wiki{i}", title="QuotaSignal", sections={"Body": f"knowledge {i}"})
    for i in range(8):
        write_recent(vault, f"QuotaSignal activity {i}", entry_date=date.today(), workstream="alpha")
    engine = SearchEngine(vault, relaxed_config())
    response = engine.recall_query(SearchQuery(query="QuotaSignal", top_k=8))
    assert len(response.hits) == 7  # Five wiki slots and at most floor(8 * .35) activities.
    assert sum(hit.source == "recent" for hit in response.hits) <= 2
    assert any(row["reason"] == "activity_slots_exhausted" for row in stage(response, "gate").details["candidates"])
    filtered = engine.recall_query(SearchQuery(query="QuotaSignal", include_activities=False))
    assert filtered.hits and all(hit.source == "wiki" for hit in filtered.hits)
    only_stream = engine.recall_query(SearchQuery(query="QuotaSignal", workstream="alpha"))
    assert only_stream.hits and all(hit.source == "recent" for hit in only_stream.hits)


def test_absolute_and_relative_gates_and_trace_candidate_details(vault):
    write_page(vault, "concepts/a", title="GateSignal", sections={"Body": "ordinary"})
    write_page(vault, "concepts/b", title="GateSignal", sections={"Body": "special winner"})
    response = SearchEngine(vault, relaxed_config(min_score=0.15, relative_cutoff=0.5), reranker_client=ToyReranker()).recall_query("GateSignal")
    assert response.hits[0].page_id == "concepts/b"
    assert any(row["reason"] == "below_min_score" for row in stage(response, "gate").details["candidates"])
    response = SearchEngine(vault, relaxed_config(min_score=0.01, relative_cutoff=0.5), reranker_client=ToyReranker()).recall_query("GateSignal")
    assert any(row["reason"] == "below_relative_cutoff" for row in stage(response, "gate").details["candidates"])
    assert [item.name for item in response.trace] == ["sync", "fts", "vector", "rrf", "graph_expand", "rerank", "whitebox_score", "gate"]
    assert stage(response, "vector").details["state"] == "skipped"
    fused = {row["chunk_id"] for row in stage(response, "rrf").details["candidates"] if row["kept"]}
    assert fused <= {row["chunk_id"] for row in stage(response, "graph_expand").details["candidates"]}
    for item in response.trace:
        assert item.duration_ms >= 0 and item.input_count >= 0 and item.output_count >= 0
        for row in item.details["candidates"]:
            assert {"page_id", "score", "reason", "kept"} <= row.keys()
    assert SearchEngine(vault, relaxed_config(min_score=0.95)).recall_query("GateSignal").hits == []
    assert RecallResponse.model_validate_json(response.model_dump_json()) == response


def test_usage_counters_do_not_change_relevance(vault):
    write_page(vault, "concepts/a", title="UsageSignal")
    write_page(vault, "concepts/b", title="UsageSignal")
    engine = SearchEngine(vault)
    first = engine.recall_query("UsageSignal")
    for _ in range(10):
        engine.indexer.record_usage(["concepts/b", "concepts/b", "nonexistent"])
    second = engine.recall_query("UsageSignal")
    assert [(hit.page_id, hit.score) for hit in first.hits] == [(hit.page_id, hit.score) for hit in second.hits]
    counters = {row["page_id"]: row["recall_count"] for row in engine.indexer.get_stats()["usage_stats"]}
    assert counters["concepts/b"] == 12 and counters["concepts/a"] == 2
    assert "nonexistent" not in counters


@pytest.mark.asyncio
async def test_sync_search_and_client_adapters_inside_running_loop_do_not_deadlock(vault):
    write_page(vault, "concepts/orchid", title="Orchid")
    engine = SearchEngine(vault, embedding_client=ToyEmbedding())
    assert engine.recall_query("orchid").hits[0].page_id == "concepts/orchid"
    assert (await engine.async_recall_query("orchid")).hits[0].page_id == "concepts/orchid"
    assert not EmbeddingClient().probe_sync()["configured"]


def test_recall_page_returns_sections_links_snapshots_and_syncs(vault):
    write_page(vault, "concepts/old", title="Old", related=["concepts/related"], sections={"Body": "[[concepts/linked]]"})
    write_page(vault, "concepts/old", sections={"Extra": "new"})
    write_page(vault, "concepts/new", supersedes=["concepts/old"], sections={"Body": "[[concepts/old]]"})
    result = recall_page(vault, "concepts/old")
    assert result["page"].page_id == "concepts/old" and result["page"].content
    assert result["snapshot_count"] == 1
    assert result["superseded_by"] == ["concepts/new"] and result["backlinks"] == ["concepts/new"]
    assert result["related"] == ["concepts/related"] and result["wikilinks"] == ["concepts/linked"]
    assert all(len(chunk.short_hash) == 6 for chunk in result["sections"])


def test_persona_and_workstream_brief(vault):
    write_persona(vault, "add_rule", "global rule")
    write_persona(vault, "add_rule", "coding rule", scope="coding")
    write_persona(vault, "add_rule", "alpha rule", scope="workstreams/alpha")
    write_persona(vault, "add_rule", "unrelated rule", scope="beta")
    assert {rule.content for rule in recall_persona(vault, domain="coding")} == {"global rule", "coding rule"}
    write_workstreams(vault, "# Workstreams\n\n## alpha\n\nBackground and current progress\n\n## beta\n\nUnrelated background\n")
    write_page(vault, "projects/alpha", workstream="alpha", sections={"Leftovers": "finish deployment"})
    write_page(vault, "playbooks/alpha", workstream="alpha", sections={"Steps": "instructions"})
    write_page(vault, "concepts/beta", workstream="beta")
    today = date.today()
    activity = write_recent(vault, "latest alpha activity", entry_date=today, workstream="alpha")
    write_recent(vault, "outdated alpha activity", entry_date=today - timedelta(days=20), workstream="alpha")
    write_recent(vault, "unrelated beta activity", entry_date=today, workstream="beta")
    path = Path(activity.file_path)
    path.write_text(path.read_text(encoding="utf-8") + "\nCurrent monthly overview\n", encoding="utf-8")
    brief = recall_workstream_brief(vault, "alpha")
    assert "Background and current progress" in brief["background"] and "Unrelated background" not in brief["background"]
    assert {rule.content for rule in brief["persona"]} == {"global rule", "alpha rule"}
    assert [row["page_id"] for row in brief["pages_by_type"]["project"]] == ["projects/alpha"]
    assert brief["leftovers"][0]["content"] == "finish deployment"
    assert [row["content"] for row in brief["activities"]] == ["latest alpha activity"]
    assert brief["monthly_summaries"] and "Current monthly overview" in brief["monthly_summaries"][0]["content"]


def test_consolidation_two_part_report_is_read_only_for_markdown(vault):
    write_page(vault, "projects/leftovers", sections={"Leftovers": "finish feature"})
    write_page(vault, "incidents/lesson", sections={"Lesson": "always validate configuration"})
    for slug in ("duplicate-a", "duplicate-b"):
        write_page(vault, "concepts/" + slug, title="Identical", sections={"Details": "same technical process configure verify restore deployment"})
    submit_inbox(vault, "Pending idea", "compile me")
    write_recent(vault, "activity without summaries", entry_date=date.today())
    write_persona(vault, "propose_candidate", "same candidate")
    write_persona(vault, "propose_candidate", "same candidate")
    page = vault / "wiki/projects/leftovers.md"
    page.write_bytes(page.read_bytes().replace(b"\n", b"\r\n"))
    (vault / "INDEX.md").write_text("stale index\n", encoding="utf-8")
    before = {path: path.read_bytes() for path in vault.rglob("*.md") if ".cache" not in path.parts}
    report = build_consolidation_report(vault, config=AppConfig(consolidation={"remind_inbox_count": 1}))
    assert report.needs_consolidation and report.reasons
    assert {row["action"] for row in report.auto_fixable} >= {"sync_index", "normalize_utf8_lf", "refresh_index_md", "add_monthly_summary", "add_weekly_summary", "deduplicate_candidate"}
    assert {row.action for row in report.proposals} >= {"compile_inbox", "review_duplicate", "resolve_leftovers", "extract_lesson", "review_candidate"}
    assert any("Inbox count" in reason for reason in report.reasons)
    assert before == {path: path.read_bytes() for path in before}
    assert ConsolidationReport.model_validate_json(report.model_dump_json()) == report


def test_clean_vault_does_not_need_consolidation(vault):
    engine = SearchEngine(vault)
    engine.indexer.sync_incremental()
    report = engine.build_consolidation_report()
    assert not report.needs_consolidation and not report.auto_fixable and not report.proposals


def test_empty_query_and_invalid_dates(vault):
    assert not recall_query(vault, "").hits
    engine = SearchEngine(vault)
    with pytest.raises(ValueError):
        engine.recall_query(SearchQuery(query="x", date_from="bad-date"))
    with pytest.raises(ValueError):
        engine.recall_query(SearchQuery(query="x", date_from="2026-02-01", date_to="2026-01-01"))


def test_single_chinese_character_can_recall_inside_a_longer_word(vault):
    write_page(vault, "concepts/chinese", title="端口占用")
    assert SearchEngine(vault).recall_query("端").hits[0].page_id == "concepts/chinese"
    # Single-character fallback must not pollute the core of long questions.
    _, core, extra = build_fts_query("之前如何解决端口占用")
    assert "端" not in core and "端" not in extra


@pytest.mark.asyncio
async def test_hanging_transport_has_absolute_deadline_and_one_retry():
    calls = []
    async def handler(request):
        calls.append(request)
        await asyncio.sleep(30)
        raise AssertionError("Cancelled requests cannot reach this point")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = EmbeddingClient(dict(url="https://models.test", model="x"), http_client=http, timeout=0.02)
        start = time.perf_counter()
        assert await client.embed("text") is None
        assert len(calls) == 2 and client.last_error == "Model request timed out"
        assert time.perf_counter() - start < 1


@pytest.mark.asyncio
async def test_cloudflare_uses_complete_run_url_and_context_payload():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"result": {"response": [{"id": 0, "score": 1.5}]}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = RerankerClient(dict(url="https://models.test/accounts/a/ai/run/ranker", model="ranker", provider="cloudflare"), http_client=http)
        assert await client.rerank("query", ["doc"]) == [(0, 1)]
        assert requests[0].url.path == "/accounts/a/ai/run/ranker"
        assert json.loads(requests[0].content)["contexts"] == [{"text": "doc"}]


@pytest.mark.parametrize("malformed", ["yaml", "date", "encoding"])
def test_consolidation_reports_malformed_files_without_crashing(vault, malformed):
    page = write_page(vault, "concepts/broken", title="Initial")
    engine = SearchEngine(vault)
    engine.indexer.sync_incremental()
    if malformed == "yaml":
        target = Path(page.file_path)
        target.write_text("---\ntitle: [invalid\n---\n# Broken", encoding="utf-8")
    elif malformed == "date":
        target = vault / "recent/2026-11.md"
        target.write_text("# Month\n\n## 2026-99-99\n\nInvalid date\n", encoding="utf-8")
    else:
        target = Path(page.file_path)
        target.write_bytes(b"\xff\xfe")
    before = target.read_bytes()
    report = engine.build_consolidation_report()
    assert report.needs_consolidation
    assert any(row["action"] == "repair_format" for row in report.auto_fixable)
    assert target.read_bytes() == before


def test_report_detects_hash_drift_even_when_editor_preserves_mtime_and_size(vault):
    page = write_page(vault, "concepts/drift", sections={"Body": "aaaaaa"})
    engine = SearchEngine(vault)
    engine.indexer.sync_incremental()
    path = Path(page.file_path)
    previous = path.stat()
    path.write_text(path.read_text(encoding="utf-8").replace("aaaaaa", "zzzzzz"), encoding="utf-8", newline="\n")
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    assert engine.indexer.sync_incremental()["updated"] == 0  # Expected lightweight scan behavior.
    report = engine.build_consolidation_report()
    assert any(row["action"] == "sync_index" for row in report.auto_fixable)
    assert engine.recall_query("zzzzzz").hits[0].page_id == page.page_id


def test_resolved_leftovers_and_different_scope_candidates_are_not_duplicates(vault):
    write_page(vault, "projects/done", sections={"Leftovers": "- [x] completed task\n- [X] another completed task"})
    write_persona(vault, "propose_candidate", "same words", scope="alpha")
    write_persona(vault, "propose_candidate", "same words", scope="beta")
    report = SearchEngine(vault).build_consolidation_report()
    assert not any(row.action == "resolve_leftovers" for row in report.proposals)
    assert not any(row["action"] == "deduplicate_candidate" for row in report.auto_fixable)
    assert sum(row.action == "review_candidate" for row in report.proposals) == 2


def test_reindex_removes_deleted_page_usage(vault):
    page = write_page(vault, "concepts/deleted", title="Deleteusage")
    engine = SearchEngine(vault)
    assert engine.recall_query("Deleteusage").hits
    Path(page.file_path).unlink()
    engine.indexer.reindex()
    assert not any(row["page_id"] == page.page_id for row in engine.indexer.get_stats()["usage_stats"])


def test_concurrent_queries_use_isolated_connections_and_consistent_usage(vault):
    write_page(vault, "concepts/thread", title="Threadsignal")
    engine = SearchEngine(vault)
    with ThreadPoolExecutor(max_workers=4) as executor:
        responses = list(executor.map(lambda _: engine.recall_query("Threadsignal"), range(4)))
    assert all(response.hits[0].page_id == "concepts/thread" for response in responses)
    counters = {row["page_id"]: row["recall_count"] for row in engine.indexer.get_stats()["usage_stats"]}
    assert counters["concepts/thread"] == 4


def test_zero_weights_cannot_create_hits_even_with_zero_score_gate(vault):
    write_page(vault, "concepts/zero", title="Zeroweight")
    response = SearchEngine(vault, relaxed_config(fts_weight=0, vec_weight=0)).recall_query("Zeroweight")
    assert not response.hits
    assert all(not row["kept"] for row in stage(response, "rrf").details["candidates"])
