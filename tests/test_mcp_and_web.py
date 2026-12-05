import asyncio
from datetime import date
import json
import os
from pathlib import Path
import socket
import sys

import pytest
from starlette.testclient import TestClient

from recallvault.config import AppConfig, load_config, save_config
from recallvault.mcp_server import build_mcp_instructions, create_mcp_server
from recallvault.search import SearchEngine
from recallvault.vault_fs import init_vault, write_page, write_persona, write_recent, write_workstreams
from recallvault.web_app import create_app


@pytest.fixture(autouse=True)
def isolation(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("RECALLVAULT_HOME", str(home))
    monkeypatch.setenv("RECALLVAULT_CONFIG", str(home / ".recallvault/config.yaml"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


@pytest.fixture
def setup(tmp_path):
    home = tmp_path / "home"
    vault = init_vault(tmp_path / "vault")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    cfg = AppConfig(vault={"path": str(vault)}, git={"enabled": False, "auto_commit": False}, server={"port": port})
    path = home / ".recallvault/config.yaml"
    save_config(cfg, path)
    return vault, cfg, path, home


@pytest.fixture
def client(setup):
    vault, cfg, path, home = setup
    app = create_app(cfg, config_file=path, vault_path=vault, home_dir=home)
    with TestClient(app, base_url="http://127.0.0.1") as connection:
        yield connection


class MCPConnection:
    def __init__(self, client):
        self.client, self.counter = client, 0
        self.headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
        response = self.send("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1"}}, initialize=True)
        self.instructions = response["result"]["instructions"]
        notification = self.client.post("/mcp", headers=self.headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert notification.status_code == 202

    def send(self, method, params=None, initialize=False):
        self.counter += 1
        response = self.client.post("/mcp", headers=self.headers, json={"jsonrpc": "2.0", "id": self.counter, "method": method, "params": params or {}})
        assert response.status_code == 200, response.text
        if initialize:
            self.headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
        data = response.json()
        assert "error" not in data, data
        return data

    def tool(self, name, **arguments):
        result = self.send("tools/call", {"name": name, "arguments": arguments})["result"]
        assert not result.get("isError"), result
        return result.get("structuredContent") or json.loads(result["content"][0]["text"])


def test_streamable_http_complete_session_and_dynamic_instructions(client, setup):
    vault, cfg, path, home = setup
    first = MCPConnection(client)
    assert "RecallVault" in first.instructions and len(first.instructions) <= 4000
    tools = first.send("tools/list")["result"]["tools"]
    assert {item["name"] for item in tools} == {"recall", "write_page", "write_recent", "write_persona", "submit_inbox"}
    assert all("$ref" not in json.dumps(item["inputSchema"]) for item in tools)
    page = first.tool("write_page", page_id="projects/session", type="project", title="MCPNeedle", workstream="alpha", sections={"Runbook": "run and verify", "Leftovers": "finish deployment"})
    assert page["page"]["page_id"] == "projects/session"
    assert first.tool("recall", query="MCPNeedle")["hits"][0]["page_id"] == "projects/session"
    assert "trace" not in first.tool("recall", query="MCPNeedle")
    assert len(first.tool("recall", query="MCPNeedle", include_trace=True)["trace"]) == 8
    full = first.tool("recall", mode="page", page_id="projects/session")
    assert full["page"]["content"] and all(chunk["short_hash"] for chunk in full["sections"])
    first.tool("write_recent", content="session activity", workstream="alpha")
    rule = first.tool("write_persona", action="add_rule", content="dynamic unique persona")
    assert rule["rule"]["id"]
    first.tool("submit_inbox", title="Session note", content="pending material", suggested_type="concept")
    overview = first.tool("recall", mode="overview")["instructions"]
    assert "dynamic unique persona" in overview and "session activity" in overview
    assert first.tool("recall", mode="persona")["rules"]
    assert first.tool("recall", mode="workstream_brief", workstream="alpha")["leftovers"]
    resources = first.send("resources/list")["result"]["resources"]
    assert [item["uri"] for item in resources] == ["vault://consolidation-report"]
    result = first.send("resources/read", {"uri": "vault://consolidation-report"})["result"]
    report = json.loads(result["contents"][0]["text"])
    assert report["needs_consolidation"]
    assert "dynamic unique persona" in MCPConnection(client).instructions
    client.delete("/mcp", headers=first.headers)


def test_mcp_hard_credentials_cannot_be_overridden(client):
    connection = MCPConnection(client)
    credential = "sk-proj-" + "aB3cD4eF5gH6iJ7kL8mN9pQ0"
    for confirm in (False, True):
        result = connection.send("tools/call", {"name": "write_page", "arguments": {"page_id": "concepts/unsafe", "content": credential, "confirm_no_secret": confirm}})["result"]
        assert result["isError"] and credential not in json.dumps(result)


def test_instructions_bounded_sections_are_live_and_redacted(setup):
    vault, cfg, path, home = setup
    write_persona(vault, "add_rule", "rule " * 900)
    write_workstreams(vault, "# Workstreams\n## Active\nactive " * 900)
    write_recent(vault, "recent " * 900)
    engine = SearchEngine(vault, cfg)
    text = build_mcp_instructions(vault, cfg, engine)
    assert len(text) <= 4000 and "## 工具约定" in text and "<REDACTED>" in text
    # A legacy hand-edited persona cannot leak its credential into instructions.
    raw = "Authorization: Bearer synthetic-private-value"
    (vault / "persona.md").write_text("# Persona\n## Preferences\n- " + raw + "\n", encoding="utf-8")
    assert "synthetic-private-value" not in build_mcp_instructions(vault, cfg, engine)


def test_web_all_routes_settings_masking_and_backup(client, setup):
    vault, cfg, cfg_file, home = setup
    assert client.get("/").status_code == 200
    assert "Quick Inbox" in client.get("/").text
    assert client.get("/api/health").json()["ok"]
    for asset in ("app.js", "style.css"):
        assert client.get("/static/" + asset).status_code == 200
    assert "innerHTML" not in client.get("/static/app.js").text
    assert "frame-ancestors 'none'" in client.get("/").headers["Content-Security-Policy"]
    submitted = client.post("/api/inbox", json={"title": "Web note", "content": "<script>alert(1)</script> safe text", "tags": ["web"]})
    assert submitted.status_code == 201 and submitted.json()["index"]["updated"] == 1
    assert client.get("/api/inbox").json()["count"] == 1
    dashboard = client.get("/api/dashboard").json()
    assert dashboard["inbox_count"] == 1 and dashboard["stats"]["chunks"] > 0
    result = client.post("/api/search", json={"query": "Web note"}).json()
    assert result["hits"] and len(result["trace"]) == 8 and "links" in result and "warnings" in result
    assert client.post("/api/actions/reindex", json={}).json()["index"]["scanned"] >= 2
    assert client.post("/api/actions/sync", json={}).json()["git_available"] is False
    backup = client.post("/api/actions/backup", json={}).json()
    assert backup["ok"] and Path(backup["path"]).is_file() and Path(backup["path"]).is_relative_to(home)
    assert not client.get("/api/settings").json()["models"]["embedding"]["api_key"]
    private = "config-private-synthetic-key"
    response = client.put("/api/settings", json={"models": {"embedding": {"api_key": private}}})
    assert response.status_code == 200 and private not in response.text
    assert client.get("/api/settings").json()["models"]["embedding"]["api_key"] == "***"
    for placeholder in ("", "***"):
        assert client.put("/api/settings", json={"models": {"embedding": {"api_key": placeholder}}}).status_code == 200
        assert load_config(cfg_file).models.embedding.api_key.get_secret_value() == private
    assert private not in client.get("/api/settings").text
    probes = client.post("/api/settings/probe", json={}).json()
    assert not probes["embedding"]["configured"] and private not in json.dumps(probes)
    bindings = client.get("/api/bindings").json()
    assert len(bindings["clients"]) == 5 and bindings["health"]["ok"]
    assert all(not item["bound"] for item in bindings["clients"])


@pytest.mark.parametrize("path", ["/api/dashboard", "/mcp", "/", "/static/app.js"])
@pytest.mark.parametrize("host", ["evil.com", "127.0.0.1.evil.com", "testserver", "localhost@evil.com", "localhost:99999", "[::1]evil.com", "localhost:"])
def test_external_host_is_forbidden_for_every_surface(client, path, host):
    assert client.get(path, headers={"Host": host}).status_code == 403


@pytest.mark.parametrize("path", ["/api/inbox", "/mcp", "/api/settings", "/api/actions/reindex"])
@pytest.mark.parametrize("origin", ["https://evil.com", "null", "http://localhost.evil.com", "http://localhost@evil.com"])
def test_external_origin_cannot_mutate(client, path, origin):
    assert client.post(path, headers={"Origin": origin}, json={}).status_code == 403


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost:18890", "[::1]:18890"])
def test_legal_loopback_host_and_origin(client, host):
    assert client.get("/api/health", headers={"Host": host}).status_code == 200
    assert client.post("/api/inbox", headers={"Host": host, "Origin": "http://" + host}, json={"title": "local", "content": "safe"}).status_code == 201


def test_testserver_requires_explicit_opt_in(setup):
    vault, cfg, path, home = setup
    with TestClient(create_app(cfg, config_file=path, home_dir=home, allow_testserver=True)) as client:
        assert client.get("/api/health").status_code == 200


def test_bad_web_inputs_and_secrets_do_not_leak(client, setup):
    vault, cfg, path, home = setup
    assert client.post("/api/search", content="not json").status_code == 422
    assert client.post("/api/search", json={"query": "x", "top_k": 0}).status_code == 422
    assert client.post("/api/inbox", json={"title": "secret", "content": "Authorization: Bearer private-value", "confirm_no_secret": True}).status_code == 422
    response = client.put("/api/settings", json={"server": {"port": 99999}, "models": {"embedding": {"api_key": "private-value"}}})
    assert response.status_code == 422 and "private-value" not in response.text
    assert client.put("/api/settings", json={"server": {"host": "0.0.0.0"}}).status_code == 422
    assert client.put("/api/settings", json={"vault": {"path": str(home / "other-vault")}}).status_code == 422
    assert client.post("/api/actions/unknown", json={}).status_code == 404


@pytest.mark.asyncio
async def test_stdio_real_sdk_session(setup):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    vault, cfg, path, home = setup
    params = StdioServerParameters(command=sys.executable, args=["-m", "recallvault.cli", "--config", str(path), "mcp-stdio"],
                                  env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"})
    async with asyncio.timeout(30):
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=10) as session:
                initialized = await session.initialize()
                assert initialized.instructions and len(initialized.instructions) <= 4000
                tools = await session.list_tools()
                assert len(tools.tools) == 5
                result = await session.call_tool("recall", {"mode": "overview"})
                assert not result.is_error and "RecallVault" in str(result)


@pytest.mark.asyncio
async def test_write_pipeline_indexes_then_embeds_then_commits_selected_paths(setup):
    vault, cfg, path, home = setup
    cfg.git.auto_commit = True
    events, commits = [], []
    class Embedding:
        is_configured, dimensions, model_id = True, 2, "pipeline-test"
        async def embed_many(self, texts):
            events.append("embedding")
            return [[1.0, 0.0] for _ in texts]
    class Git:
        git_available = True
        def commit_paths(self, paths, scope, action, target):
            events.append("commit")
            commits.append([Path(item).relative_to(vault).as_posix() for item in paths])
            return dict(ok=True, committed=True, commit="a" * 40)
    engine = SearchEngine(vault, cfg, embedding_client=Embedding())
    original = engine.indexer.index_file
    def index_file(path):
        events.append("index")
        return original(path)
    engine.indexer.index_file = index_file
    service = create_mcp_server(vault, cfg, engine=engine, git_manager=Git()).rv_service
    result = await service.write_page("concepts/pipeline", title="Pipeline", sections={"Body": "content"})
    assert events == ["index", "embedding", "commit"] and result["embeddings"]["updated"] > 0
    assert commits[-1] == ["wiki/concepts/pipeline.md", "INDEX.md"]
    await service.write_recent("pipeline activity")
    assert commits[-1][0].startswith("recent/")
    await service.submit_inbox("Pipeline note", "material")
    assert commits[-1][0].startswith("_inbox/")
    candidate = await service.write_persona("propose_candidate", content="candidate rule")
    await service.write_persona("promote_candidate", target_id=candidate["rule"]["id"])
    assert set(commits[-1]) == {"persona.md", "candidates.md"}


def test_workbench_page_lifecycle_filters_links_history_and_archive(client, setup):
    from recallvault.security import validate_page_id
    vault, cfg, path, home = setup
    first = client.post("/api/pages", json={"type": "project", "title": "我的学习项目", "workstream": "学习主线", "aliases": ["别名入口"], "tags": ["练习"], "content": "## 背景\n\n第一版正文"})
    assert first.status_code == 201, first.text
    page_id = first.json()["page"]["page_id"]
    assert validate_page_id(page_id, "project") == page_id
    second = client.post("/api/pages", json={"type": "project", "title": "我的学习项目", "content": "第二篇"})
    assert second.status_code == 201 and second.json()["page"]["page_id"] == page_id + "-2"
    linked = client.post("/api/pages", json={"page_id": "concepts/reference", "title": "关联页", "related": [page_id], "supersedes": [page_id], "content": "## 说明\n\n[[" + page_id + "]]"})
    assert linked.status_code == 201
    for query in ("q=别名入口", "q=练习", "type=project&workstream=学习主线", "q=" + page_id):
        listing = client.get("/api/pages?" + query)
        assert listing.status_code == 200 and any(row["page_id"] == page_id for row in listing.json()["items"])
    listing = client.get("/api/pages").json()
    assert listing["counts"]["project"] == 2 and set(listing["counts"]) == {"project", "playbook", "incident", "decision", "concept"}
    row = next(row for row in listing["items"] if row["page_id"] == page_id)
    assert {"created", "updated", "related", "supersedes", "recall_count", "excerpt"} <= row.keys()
    assert len(row["excerpt"]) <= 140
    detail = client.get("/api/pages/" + page_id).json()
    assert detail["snapshots"] == [] and detail["superseded_by"] == ["concepts/reference"]
    assert detail["backlinks"] == detail["related_by"] == ["concepts/reference"]
    assert client.put("/api/pages/" + page_id, json={"title": "修改后的标题", "content": "## 新正文\n\n第二版正文"}).status_code == 200
    changed = client.get("/api/pages/" + page_id).json()
    assert "第一版正文" not in changed["page"]["content"] and "第二版正文" in changed["page"]["content"]
    assert changed["page"]["workstream"] == "学习主线" and changed["snapshots"][0]["created_label"]
    assert changed["snapshots"][0]["size"] > 0
    snapshot = changed["snapshots"][0]["name"]
    rolled = client.post("/api/pages/" + page_id + "/rollback", json={"snapshot": snapshot})
    assert rolled.status_code == 200 and "第一版正文" in rolled.json()["page"]["content"]
    assert len(rolled.json()["snapshots"]) == 2
    for status in ("archived", "active"):
        archived = client.post("/api/pages/" + page_id + "/archive", json={"status": status})
        assert archived.status_code == 200 and archived.json()["page"]["status"] == status
        assert (vault / "wiki" / (page_id + ".md")).is_file()
        assert any(row["page_id"] == page_id for row in client.get("/api/pages?status=" + status).json()["items"])
    assert client.post("/api/pages", json={"page_id": page_id, "title": "不能覆盖"}).status_code == 409


def test_page_metadata_only_edit_preserves_body_and_archived_status(client):
    created = client.post("/api/pages", json={"title": "草稿", "status": "archived", "content": "保留这段文字"}).json()["page"]
    response = client.put("/api/pages/" + created["page_id"], json={"title": "只改标题"})
    assert response.status_code == 200
    assert response.json()["page"]["status"] == "archived" and "保留这段文字" in response.json()["page"]["content"]


@pytest.mark.parametrize("title", ["中文笔记", "CON", "🚀", "a/b:c*?<>|", ".."])
def test_automatic_page_ids_are_safe_even_for_nonportable_titles(client, title):
    from recallvault.security import validate_page_id
    response = client.post("/api/pages", json={"title": title, "content": "内容"})
    assert response.status_code == 201, response.text
    assert validate_page_id(response.json()["page"]["page_id"])


@pytest.mark.parametrize("page_id", ["../escape", "projects/CON", "projects/a/b", "projects/a..b", r"projects\bad"])
def test_page_write_and_read_path_validation(client, page_id):
    response = client.post("/api/pages", json={"page_id": page_id, "title": "不安全"})
    assert response.status_code == 422
    assert client.get("/api/pages/" + page_id).status_code in {404, 422}


def test_page_cycle_rollback_filename_and_bad_inputs_are_rejected(client):
    client.post("/api/pages", json={"page_id": "concepts/a", "title": "A"})
    client.post("/api/pages", json={"page_id": "concepts/b", "title": "B", "supersedes": ["concepts/a"]})
    assert client.put("/api/pages/concepts/a", json={"supersedes": ["concepts/b"]}).status_code == 422
    assert client.post("/api/pages/concepts/a/rollback", json={"snapshot": "../../outside.md"}).status_code == 422
    assert client.post("/api/pages/concepts/a/archive", json={"status": "draft"}).status_code == 422
    assert client.post("/api/pages", json={"title": "x", "slug": "../bad"}).status_code == 422
    assert client.post("/api/pages", json={"title": "x", "content": {"bad": "value"}}).status_code == 422
    assert client.get("/api/pages?type=invalid").status_code == 422


def test_chinese_templates_and_graph_include_dangling_targets(client):
    templates = client.get("/api/templates").json()["items"]
    assert len(templates) == 5
    by_type = {row["type"]: row for row in templates}
    assert "## 从零复现与运行（Runbook）" in by_type["project"]["content"]
    assert "## Leftovers" in by_type["project"]["content"] and "## Lesson" in by_type["incident"]["content"]
    assert "## Overturned" in by_type["decision"]["content"]
    assert all(row["name"] and row["description"] for row in templates)
    client.post("/api/pages", json={"page_id": "concepts/a", "title": "图谱 A", "related": ["concepts/b"], "content": "[[concepts/missing]]"})
    client.post("/api/pages", json={"page_id": "concepts/b", "title": "图谱 B", "supersedes": ["concepts/a"]})
    graph = client.get("/api/graph").json()
    nodes = {row["id"]: row for row in graph["nodes"]}
    assert nodes["concepts/missing"]["missing"] and nodes["concepts/a"]["degree"] >= 2
    assert {row["kind"] for row in graph["edges"]} >= {"related", "wikilink", "supersedes"}
    assert all(row["source"] in nodes and row["target"] in nodes for row in graph["edges"])


def test_recent_get_post_replace_and_monthly_summaries(client, setup):
    vault, cfg, path, home = setup
    entry = client.post("/api/recent", json={"content": "今天完成第一步", "workstream": "学习", "entry_date": "2026-11-30"})
    assert entry.status_code == 201
    digest = entry.json()["activity"]["short_hash"]
    replaced = client.post("/api/recent", json={"content": "今天完成了验证", "entry_date": "2026-11-30", "replaces_hash": digest})
    assert replaced.status_code == 201
    month = vault / "recent/2026-11.md"
    month.write_text(month.read_text(encoding="utf-8") + "\n本月回顾\n", encoding="utf-8", newline="\n")
    data = client.get("/api/recent").json()
    assert data["items"][0]["content"] == "今天完成了验证" and data["items"][0]["workstream"] == "学习"
    assert {"date", "month", "page_id", "short_hash", "workstream"} <= data["items"][0].keys()
    assert data["summaries"] and "本月回顾" in data["summaries"][0]["content"]


def test_inbox_promote_archive_collision_and_index_cleanup(client, setup):
    vault, cfg, path, home = setup
    item = client.post("/api/inbox", json={"title": "网页对话", "content": "值得整理的原文", "tags": ["资料"]}).json()["item"]
    item_id = item["id"]
    detail = client.get("/api/inbox/" + item_id).json()
    assert detail["title"] == "网页对话" and "值得整理的原文" in detail["content"]
    collision = vault / "_inbox/_archive" / (item_id + ".md")
    collision.write_text("历史归档不能覆盖", encoding="utf-8")
    result = client.post("/api/inbox/" + item_id + "/promote", json={"type": "playbook", "title": "正式手册", "workstream": "学习", "content": "## 完整操作步骤\n整理后的内容"})
    assert result.status_code == 201, result.text
    data = result.json()
    assert data["archived"] and Path(data["archive_path"]).name == item_id + "-2.md"
    assert collision.read_text(encoding="utf-8") == "历史归档不能覆盖"
    assert "值得整理的原文" in Path(data["archive_path"]).read_text(encoding="utf-8")
    assert data["page"]["type"] == "playbook" and data["page"]["workstream"] == "学习"
    assert not Path(item["file_path"]).exists() and client.get("/api/inbox").json()["count"] == 0
    assert client.get("/api/inbox/" + item_id).status_code == 404
    assert client.get("/api/pages/" + data["page"]["page_id"]).status_code == 200
    assert not any(row["source"] == "inbox" for row in client.app.state.service.engine.indexer.all_documents())
    another = client.post("/api/inbox", json={"title": "只归档", "content": "旧资料"}).json()["item"]
    archived = client.post("/api/inbox/" + another["id"] + "/archive", json={})
    assert archived.status_code == 200 and Path(archived.json()["archive_path"]).is_file()


def test_failed_promote_keeps_original_draft_and_no_new_page(client, setup):
    vault, cfg, path, home = setup
    item = client.post("/api/inbox", json={"title": "安全原文", "content": "原文"}).json()["item"]
    before = client.get("/api/pages").json()["items"]
    result = client.post("/api/inbox/" + item["id"] + "/promote", json={"type": "concept", "content": "Authorization: Bearer blocked-private-value", "confirm_no_secret": True})
    assert result.status_code == 422 and "blocked-private-value" not in result.text
    assert Path(item["file_path"]).exists() and client.get("/api/pages").json()["items"] == before


def test_partial_archive_failure_reports_saved_page_and_preserves_original(client, setup, monkeypatch):
    item = client.post("/api/inbox", json={"title": "原料", "content": "保留原文"}).json()["item"]
    source = Path(item["file_path"])
    original_unlink = Path.unlink
    def reject_source_unlink(path, *args, **kwargs):
        if path == source:
            raise PermissionError("simulated locked source")
        return original_unlink(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", reject_source_unlink)
        result = client.post("/api/inbox/" + item["id"] + "/promote", json={"title": "保存成功的笔记"})
    assert result.status_code == 409 and not result.json()["archived"]
    assert result.json()["page"]["page_id"] and source.exists()
    assert client.post("/api/inbox/" + item["id"] + "/archive", json={}).status_code == 200


@pytest.mark.parametrize("item_id", ["..", "bad..name", "CON", "a%5Cb", "%2e%2e%5cescape", "a/b"])
def test_inbox_item_ids_never_traverse_paths(client, item_id):
    for suffix in ("", "/archive", "/promote"):
        method = client.get if not suffix else client.post
        response = method("/api/inbox/" + item_id + suffix)
        assert response.status_code in {404, 422}, response.text


def test_persona_all_scopes_add_edit_delete_and_candidate_decisions(client, setup):
    vault, cfg, path, home = setup
    rule = client.post("/api/persona", json={"action": "add_rule", "content": "先给结论", "scope": "coding"}).json()["rule"]
    rules = client.get("/api/persona").json()["rules"]
    assert rules[0]["id"] == rule["id"] and rules[0]["scope"] == "coding"
    assert client.post("/api/persona", json={"action": "update_rule", "target_id": rule["id"], "content": "再给证据"}).status_code == 200
    assert client.get("/api/persona").json()["rules"][0]["content"] == "再给证据"
    assert client.post("/api/persona", json={"action": "remove_rule", "target_id": rule["id"]}).status_code == 200
    assert not client.get("/api/persona").json()["rules"]
    for action in ("promote_candidate", "reject_candidate"):
        candidate = client.post("/api/persona", json={"action": "propose_candidate", "content": "候选 " + action, "scope": "learning"}).json()["rule"]
        assert client.get("/api/persona").json()["candidates"][0]["id"] == candidate["id"]
        decided = client.post("/api/persona", json={"action": action, "target_id": candidate["id"]})
        assert decided.status_code == 200 and not client.get("/api/persona").json()["candidates"]
    assert len(client.get("/api/persona").json()["rules"]) == 1


def test_hand_written_habits_are_visible_and_editable_without_code_fence_confusion(client, setup):
    vault, cfg, path, home = setup
    (vault / "persona.md").write_text("# Persona\n## 手写偏好\n- 这是一条手写规则 <!-- scope:coding -->\n~~~\n- 代码中的条目\n~~~\n", encoding="utf-8", newline="\n")
    rule = client.get("/api/persona").json()["rules"][0]
    assert not rule["managed"] and rule["scope"] == "coding"
    edited = client.post("/api/persona", json={"action": "update_rule", "target_id": rule["id"], "content": "修改手写习惯"})
    assert edited.status_code == 200
    rules = client.get("/api/persona").json()["rules"]
    assert len(rules) == 1 and rules[0]["managed"] and rules[0]["content"] == "修改手写习惯"
    assert client.post("/api/persona", json={"action": "remove_rule", "target_id": rules[0]["id"]}).status_code == 200
    assert "代码中的条目" in (vault / "persona.md").read_text(encoding="utf-8")
    (vault / "candidates.md").write_text("# Candidates\n## Candidates\n- 手写待审候选\n", encoding="utf-8", newline="\n")
    candidate = client.get("/api/persona").json()["candidates"][0]
    assert client.post("/api/persona", json={"action": "promote_candidate", "target_id": candidate["id"]}).status_code == 200
    assert any(row["content"] == "手写待审候选" for row in client.get("/api/persona").json()["rules"])


def test_workstreams_save_merge_names_stats_and_brief(client, setup):
    from recallvault.vault_fs import list_snapshots
    vault, cfg, path, home = setup
    content = "# 长期主线\n\n## 学习主线\n\n背景与进展\n"
    assert client.put("/api/workstreams", json={"content": content}).status_code == 200
    assert list_snapshots(vault, "workstreams.md")
    client.post("/api/pages", json={"type": "project", "title": "学习项目", "workstream": "学习主线", "sections": {"Leftovers": "- [ ] 完成练习"}})
    client.post("/api/pages", json={"title": "资料", "workstream": "仅在笔记出现的主线"})
    data = client.get("/api/workstreams?brief=学习主线").json()
    by_name = {row["name"]: row for row in data["items"]}
    assert "仅在笔记出现的主线" in by_name and by_name["学习主线"]["page_count"] == 1
    assert by_name["学习主线"]["leftovers_count"] == 1 and data["brief"]["leftovers"]
    assert "背景与进展" in data["brief"]["background"] and data["content"] == content


@pytest.mark.parametrize("url, data", [
    ("/api/pages", {"title": "不保存凭据", "content": "Authorization: Bearer private-workbench-value"}),
    ("/api/recent", {"content": "Authorization: Bearer private-workbench-value"}),
    ("/api/persona", {"action": "add_rule", "content": "Authorization: Bearer private-workbench-value"}),
    ("/api/workstreams", {"content": "Authorization: Bearer private-workbench-value"}),
])
def test_workbench_writes_never_bypass_hard_credentials(client, url, data):
    method = client.put if url == "/api/workstreams" else client.post
    response = method(url, json={**data, "confirm_no_secret": True})
    assert response.status_code == 422 and "private-workbench-value" not in response.text


@pytest.mark.parametrize("url", ["/api/pages", "/api/recent", "/api/persona", "/api/workstreams", "/api/graph", "/api/templates"])
def test_new_workbench_routes_share_loopback_security(client, url):
    assert client.get(url, headers={"Host": "evil.com"}).status_code == 403
    assert client.post(url, headers={"Origin": "https://evil.com"}, json={}).status_code == 403


def test_workbench_writes_use_auto_commit_for_pages_archive_persona_and_workstreams(client):
    service = client.app.state.service
    calls = []
    class Git:
        git_available = False
        def commit_paths(self, paths, scope, action, target):
            calls.append([Path(path).name for path in paths])
            return dict(ok=True, committed=True, commit="b" * 40)
    service.config.git.auto_commit = True
    service.git_manager = Git()
    note = client.post("/api/pages", json={"title": "版本测试"}).json()["page"]
    assert calls[-1] == [Path(note["file_path"]).name, "INDEX.md"]
    client.put("/api/workstreams", json={"content": "# 长期主线\n"})
    assert calls[-1] == ["workstreams.md"]
    client.post("/api/persona", json={"action": "add_rule", "content": "测试习惯"})
    assert calls[-1] == ["persona.md"]
    item = client.post("/api/inbox", json={"title": "归档测试", "content": "原文"}).json()["item"]
    archived = client.post("/api/inbox/" + item["id"] + "/archive", json={})
    assert archived.status_code == 200 and archived.json()["git"]["committed"]
    assert calls[-1] == [item["id"] + ".md", item["id"] + ".md"]


def test_frontend_javascript_syntax_and_safe_dom():
    import shutil
    import subprocess
    from recallvault.web_app import STATIC_DIR
    script = STATIC_DIR / "app.js"
    assert "innerHTML" not in script.read_text(encoding="utf-8")
    result = subprocess.run([shutil.which("node"), "--check", str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def seed_web_session(setup, identity="web-session"):
    _, _, _, home=setup
    path=home/".codex/sessions/rollout-"/("rollout-"+identity+".jsonl")
    path.parent.mkdir(parents=True,exist_ok=True)
    rows=[
        dict(type="session_meta",payload=dict(id=identity,cwd="D:/Projects/Isolated")),
        dict(type="response_item",payload=dict(type="message",role="user",content=[dict(type="input_text",text="请记录完整项目验证步骤以及未决事项。"*5)])),
        dict(type="response_item",payload=dict(type="message",role="assistant",phase="final_answer",content=[dict(type="output_text",text='已验证接口与运行结果，api_key="synthetic-private-value" 需在入库前脱敏。'*5)])),
    ]
    path.write_text("".join(json.dumps(row,ensure_ascii=False)+"\n" for row in rows),encoding="utf-8")
    return path


def vault_bytes(root):
    return {str(path.relative_to(root)):path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_web_maintenance_status_dashboard_harvest_preview_run_and_idempotence(client,setup,monkeypatch):
    seed_web_session(setup)
    calls=[]
    async def vectors():
        calls.append(True)
        return {"updated":1}
    monkeypatch.setattr(client.app.state.service,"_vectors",vectors)
    before=vault_bytes(setup[0])
    status=client.get("/api/maintenance/status").json()
    assert status["pending_harvest_estimate"]["codex"]==1 and vault_bytes(setup[0])==before
    preview=client.post("/api/actions/harvest",json=dict(sources=["codex"],since="all",dry_run=True)).json()
    assert preview["harvested_count"]==1 and preview["redacted_secrets"]>0 and "synthetic-private-value" not in json.dumps(preview)
    assert not calls and vault_bytes(setup[0])==before
    result=client.post("/api/actions/harvest",json=dict(since="all",limit=1))
    assert result.status_code==200 and result.json()["harvested_count"]==1 and result.json()["embeddings"]=={"updated":1}
    assert len(calls)==1
    assert client.post("/api/actions/harvest",json={}).json()["harvested_count"]==0 and len(calls)==1
    dashboard=client.get("/api/dashboard").json()
    assert {"counts","stats","inbox","inbox_count","git","consolidation","timeline","maintenance"}<=dashboard.keys()
    assert dashboard["inbox_count"]==1 and dashboard["maintenance"]["inbox"]["auto_harvest"]==1
    item=client.get("/api/inbox").json()["items"][0]
    assert item["source"]=="codex" and "auto-harvest" in item["tags"]
    seed_web_session(setup,"mark-only")
    marked=client.post("/api/actions/harvest",json=dict(sources=["codex"],since="all",mark_seen=True))
    assert marked.status_code==200 and marked.json()["marked_seen_count"]==1
    assert client.get("/api/inbox").json()["count"]==1 and len(calls)==1


@pytest.mark.parametrize("action,body", [
    ("harvest",{"sources":"codex"}),("harvest",{"sources":[True]}),("harvest",{"sources":["unknown"]}),
    ("harvest",{"limit":0}),("harvest",{"limit":True}),("harvest",{"limit":1.5}),("harvest",{"since":True}),
    ("harvest",{"dry_run":"true"}),("harvest",{"mark_seen":1}),("harvest",{"dry_run":True,"mark_seen":True}),
    ("harvest",{"codex_dir":"D:/arbitrary"}),("harvest",{"antigravity_dir":"D:/arbitrary"}),("harvest",{"since":"9999999999999999d"}),
    ("maintain",{"backup":1}),("maintain",{"reindex":"yes"}),("maintain",{"fill_summary":None}),
    ("maintain",{"weekly_report":1}),("maintain",{"dry_run":0}),("maintain",{"keep_backups":True}),
    ("maintain",{"keep_backups":0}),("maintain",{"keep_backups":201}),("maintain",{"keep_backups":"10"}),
    ("maintain",{"backup_dir":"D:/arbitrary"}),
])
def test_web_maintenance_rejects_types_and_path_overrides_without_mutation(client,setup,action,body):
    before=vault_bytes(setup[0])
    response=client.post("/api/actions/"+action,json=body)
    assert response.status_code==422 and vault_bytes(setup[0])==before


def test_web_maintain_dry_run_backup_rotation_weekly_draft_and_vectors(client,setup,monkeypatch):
    vault,_,config_file,_=setup
    write_recent(vault,"本周完成完整运行检查并记录所有验证结果。",entry_date=date.today(),workstream="验证")
    before=vault_bytes(vault)
    preview=client.post("/api/actions/maintain",json=dict(dry_run=True,backup=True,weekly_report=True))
    assert preview.status_code==200 and vault_bytes(vault)==before and "embeddings" not in preview.json()
    directory=config_file.parent/"backups";directory.mkdir()
    for number in range(3):
        old=directory/f"recallvault-old-{number}.zip";old.write_bytes(b"old");os.utime(old,(number+1,number+1))
    (directory/"personal.zip").write_bytes(b"preserve")
    calls=[]
    async def vectors():
        calls.append(True)
        return {"updated":1}
    monkeypatch.setattr(client.app.state.service,"_vectors",vectors)
    body=dict(backup=True,keep_backups=2,weekly_report=True,reindex=True)
    result=client.post("/api/actions/maintain",json=body)
    assert result.status_code==200 and result.json()["embeddings"]["updated"]==1 and len(calls)==1
    assert len(result.json()["pruned_backups"])==2 and (directory/"personal.zip").exists()
    report=Path(result.json()["weekly_report_path"])
    assert report.exists() and report.parent==vault/"_inbox"
    again=client.post("/api/actions/maintain",json=dict(weekly_report=True,backup=False,fill_summary=False))
    assert again.status_code==200 and again.json()["weekly_report_path"]==str(report) and len(calls)==2
    assert len(list((vault/"_inbox").glob("weekly-review-*.md")))==1
    status=client.get("/api/maintenance/status").json()
    assert status["inbox"]["weekly_review"]==1 and status["backups"]["count"]==2 and status["last_maintain_at"]


def test_harvest_and_maintain_share_one_async_lock(client,monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    import recallvault.web_app as web
    guard=threading.Lock()
    active=0
    maximum=0
    def job(*args,**kwargs):
        nonlocal active,maximum
        with guard:
            active+=1
            maximum=max(maximum,active)
        try:
            time.sleep(.08)
            return dict(ok=True,harvested_count=0)
        finally:
            with guard:
                active-=1
    monkeypatch.setattr(web,"harvest_sessions",job)
    monkeypatch.setattr(web,"run_maintenance",job)
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses=list(pool.map(lambda name:client.post("/api/actions/"+name,json={}),["harvest","maintain","harvest","maintain"]))
    assert all(response.status_code==200 for response in responses) and maximum==1


@pytest.mark.parametrize("path,method", [
    ("/api/maintenance/status","get"),("/api/actions/harvest","post"),("/api/actions/maintain","post")
])
def test_maintenance_routes_enforce_loopback_security(client,path,method):
    request=getattr(client,method)
    assert request(path,headers={"Host":"evil.com"}).status_code==403
    if method=="post":
        assert request(path,headers={"Origin":"https://evil.com"},json={}).status_code==403


def test_workbench_preserves_static_contract_and_adds_maintenance_controls(client):
    from html.parser import HTMLParser
    class Elements(HTMLParser):
        def __init__(self):
            super().__init__()
            self.ids=set()
            self.tabs=[]
            self.inputs={}
        def handle_starttag(self,tag,attrs):
            attrs=dict(attrs)
            if "id" in attrs: self.ids.add(attrs["id"])
            if "data-tab" in attrs: self.tabs.append(attrs["data-tab"])
            if tag=="input": self.inputs[attrs.get("id")]=attrs
            assert "style" not in attrs and not any(key.startswith("on") for key in attrs)
    response=client.get("/")
    parser=Elements();parser.feed(response.text)
    assert "<!-- Quick Inbox: compatibility marker for the existing static-page contract. -->" in response.text
    assert parser.tabs==["knowledge","search","capture","graph","habits","overview"]
    assert {"metrics","reminders","git-status","backup-vault","backup-output","maintenance-status","automation-list",
            "harvest-since","harvest-preview","harvest-run","harvest-mark-seen","maintain-backup","maintain-weekly","maintain-run","maintenance-result"}<=parser.ids
    assert "checked" in parser.inputs["maintain-backup"] and "checked" not in parser.inputs["maintain-weekly"]
