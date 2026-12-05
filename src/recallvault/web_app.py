"""Local-only Web panel and MCP endpoint, sharing one service lifecycle."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
import yaml

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import __version__, vault_fs
from .binder import ClientBinder, profile_home
from .config import AppConfig, apply_config_patch, config_path, load_config, masked_config_dict, save_config
from .git_ops import GitManager
from .indexer import _frontmatter
from .locking import VaultLock
from .maintenance import get_maintenance_status, harvest_sessions, run_maintenance
from .mcp_server import create_mcp_server, jsonable
from .models import PageStatus, PageType, SearchQuery
from .models_client import EmbeddingClient, RerankerClient
from .search import SearchEngine
from .security import PLURAL_TYPES, SecretDetectedError, assert_no_secrets, resolve_safe_wiki_path, validate_page_id

STATIC_DIR = Path(__file__).parent / "static"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
NOTE_TEMPLATES = (
    ("project", "项目复盘", "把项目的背景、实现、复现方法和待办整理清楚。", ("目标与背景", "架构与关键文件", "从零复现与运行（Runbook）", "关键取舍与踩坑", "Leftovers")),
    ("playbook", "操作手册", "把已经验证的方法写成下次可以照做的步骤。", ("适用场景与前提", "完整操作步骤", "常用命令", "验证与回滚")),
    ("incident", "踩坑排错", "记下报错、原因、修复和经验。", ("现象与报错", "根因分析", "修复步骤", "Lesson")),
    ("decision", "选型决策", "记录比较过什么，为什么这样选。", ("背景与约束", "备选方案对比", "最终结论与理由", "Overturned")),
    ("concept", "原理与资料", "保存值得反复查阅的结论和资料。", ("核心结论", "关键细节", "参考来源")),
)


def _confirmation(data: dict) -> bool:
    value = data.get("confirm_no_secret", False)
    if not isinstance(value, bool):
        raise ValueError("Confirmation must be a boolean")
    return value


def _plain_excerpt(text: str) -> str:
    visible = " ".join(line.strip() for line, outside in vault_fs._markdown_lines(text) if outside and not re.match(r"^\s*#", line))
    visible = re.sub(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", lambda match: match[2] or match[1].split("/")[-1], visible)
    visible = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", visible)
    visible = re.sub(r"<[^>]*>|<!--.*?-->", " ", visible)
    return re.sub(r"\s+", " ", re.sub(r"[`*_>#]|\[[ xX]\]", "", visible)).strip()[:140]


def _persona_entries(text: str, *, candidates=False) -> list[dict]:
    """Read every scope and retain the physical line for legacy-rule editing."""
    result, section = [], "Preferences" if not candidates else "Candidates"
    for number, (line, outside) in enumerate(vault_fs._markdown_lines(vault_fs._lf(text))):
        if not outside:
            continue
        heading = vault_fs._heading(line)
        if heading is not None:
            section = heading
            continue
        match = vault_fs._RULE.match(line.rstrip("\n"))
        if match:
            identity, scope, status, content = match.groups()
            if status != ("candidate" if candidates else "active"):
                continue
            managed = True
        else:
            bullet = re.match(r"^\s*[-*+]\s+(.+?)\s*$", line)
            if not bullet:
                continue
            content, scope = bullet[1], "global"
            marker = re.search(r"<!-- scope:([\w./-]+) -->", content)
            if marker:
                scope, content = marker[1], content.replace(marker[0], "").strip()
            identity = "hand-" + hashlib.sha256(f"{section}\0{scope}\0{number}\0{content}".encode()).hexdigest()[:12]
            status, managed = ("candidate" if candidates else "active"), False
        result.append(dict(id=identity, section=section, scope=scope, content=content, status=status, managed=managed, line=number))
    return result


def loopback_authority(authority: str, allow_testserver: bool = False) -> bool:
    try:
        host_pattern = r"(?:127\.0\.0\.1|localhost|\[::1\]" + ("|testserver" if allow_testserver else "") + r")(?::[0-9]{1,5})?"
        if not re.fullmatch(host_pattern, authority, re.I):
            return False
        parsed = urlsplit("//" + authority)
        host = parsed.hostname
        if host not in LOOPBACK_HOSTS | ({"testserver"} if allow_testserver else set()):
            return False
        return parsed.port is None or 1 <= parsed.port <= 65535
    except ValueError:
        return False


class LoopbackSecurity:
    def __init__(self, app, allow_testserver: bool = False):
        self.app, self.allow_testserver = app, allow_testserver

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = scope.get("headers", [])
        hosts = [value.decode("latin-1") for key, value in headers if key.lower() == b"host"]
        if len(hosts) != 1 or not loopback_authority(hosts[0], self.allow_testserver):
            return await JSONResponse({"error": "仅允许回环 Host"}, status_code=403)(scope, receive, send)
        origins = [value.decode("latin-1") for key, value in headers if key.lower() == b"origin"]
        if scope["method"] in {"POST", "PUT", "PATCH", "DELETE"} and origins:
            try:
                parsed = urlsplit(origins[0])
                allowed = len(origins) == 1 and parsed.scheme in {"http", "https"} and parsed.path in {"", "/"} and not parsed.query and not parsed.fragment and loopback_authority(parsed.netloc, self.allow_testserver)
            except ValueError:
                allowed = False
            if not allowed:
                return await JSONResponse({"error": "拒绝非回环 Origin"}, status_code=403)(scope, receive, send)

        async def secure_send(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).extend([
                    (b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                    (b"cache-control", b"no-store"),
                    (b"content-security-policy", b"default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")])
            await send(message)
        await self.app(scope, receive, secure_send)


async def _body(request: Request) -> dict:
    raw = bytearray()
    async for part in request.stream():
        raw.extend(part)
        if len(raw) > 1024 * 1024:
            raise ValueError("Request body is too large")
    result = json.loads(raw or b"{}")
    if not isinstance(result, dict):
        raise ValueError("Expected JSON object")
    return result


def create_app(config=None, config_file=None, vault_path=None, embedding_client=None, reranker_client=None,
               *, home_dir=None, allow_testserver: bool = False):
    target_config = config_path(config_file).resolve()
    cfg = config if isinstance(config, AppConfig) else AppConfig.model_validate(config) if config is not None else load_config(target_config)
    root = Path(vault_path or cfg.vault.path).resolve()
    cfg = cfg.model_copy(deep=True)
    cfg.vault.path = str(root)
    home = profile_home(home_dir)
    engine = SearchEngine(root, cfg, embedding_client=embedding_client, reranker_client=reranker_client)
    server = create_mcp_server(root, cfg, engine=engine)
    service = server.rv_service
    creation_lock = asyncio.Lock()
    inbox_mutation_lock = asyncio.Lock()
    maintenance_lock = asyncio.Lock()
    # The outer middleware enforces strict Host/Origin checks for BOTH surfaces.
    mcp_app = server.streamable_http_app(streamable_http_path="/mcp", json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    async def health(request):
        return JSONResponse(dict(ok=True, version=__version__, pid=os.getpid(), instance_id=os.environ.get("RECALLVAULT_SERVER_TOKEN", ""),
                                 mcp="/mcp", git_available=service.git_manager.git_available))

    def inbox_rows():
        return [{**json.loads(row["meta_json"]), "id": Path(row["rel_path"]).stem, "page_id": row["page_id"], "rel_path": row["rel_path"]} for row in service.engine.indexer.all_documents() if row["source"] == "inbox" and row["status"] == "pending"]

    async def dashboard(request):
        await asyncio.to_thread(service.engine.indexer.sync_incremental)
        report = await asyncio.to_thread(service.engine.build_consolidation_report)
        stats = await asyncio.to_thread(service.engine.indexer.get_stats)
        documents = service.engine.indexer.all_documents()
        counts = {kind: sum(row["source"] == "wiki" and row["type"] == kind for row in documents) for kind in ("project", "playbook", "incident", "decision", "concept")}
        timeline = [dict(page_id=row["page_id"], date=row["entry_date"], workstream=row["workstream"], content=row["raw_text"]) for row in service.engine.indexer.all_chunks() if row["source"] == "recent" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", row["heading"])]
        timeline.sort(key=lambda row: row["date"], reverse=True)
        pending = inbox_rows()
        maintenance = await asyncio.to_thread(get_maintenance_status, root, service.config, home_dir=home, config_file=target_config)
        return JSONResponse(jsonable(dict(counts=counts, stats=stats, inbox=pending, inbox_count=len(pending),
            git=await asyncio.to_thread(service.git_manager.status), consolidation=report, timeline=timeline[:30], maintenance=maintenance)))

    async def maintenance_status(request):
        return JSONResponse(await asyncio.to_thread(get_maintenance_status, root, service.config, home_dir=home, config_file=target_config))

    async def search(request):
        query = SearchQuery.model_validate(await _body(request))
        return JSONResponse((await service.engine.async_recall_query(query)).model_dump(mode="json"))

    async def inbox(request):
        if request.method == "GET":
            await asyncio.to_thread(service.engine.indexer.sync_incremental)
            items = inbox_rows()
            return JSONResponse(dict(items=items, count=len(items)))
        data = await _body(request)
        data["confirm_no_secret"] = _confirmation(data)
        if not isinstance(data.get("title"), str) or not isinstance(data.get("content"), str):
            raise ValueError("Inbox needs a title and content")
        return JSONResponse(await service.submit_inbox(**data), status_code=201)

    def page_fields(data, *, previous=None):
        fields = {}
        for key in ("title", "type", "status", "workstream", "content"):
            if key in data:
                if not isinstance(data[key], str):
                    raise ValueError("Page text fields must be strings")
                fields[key] = data[key]
        for key in ("aliases", "tags", "related", "supersedes", "source_paths"):
            if key in data:
                if not isinstance(data[key], list) or any(not isinstance(item, str) for item in data[key]):
                    raise ValueError("Page lists must contain strings")
                fields[key] = data[key]
        if "sections" in data:
            sections = data["sections"]
            if not isinstance(sections, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in sections.items()):
                raise ValueError("Sections must map headings to text")
            fields["sections"] = sections
        fields["confirm_no_secret"] = _confirmation(data)
        if previous is not None:
            fields.setdefault("status", previous.status.value)
        return fields

    async def create_note(data):
        fields = page_fields(data)
        title = fields.get("title", "").strip()
        if not title:
            raise ValueError("A title is required")
        fields["title"] = title
        explicit_id = data.get("page_id", "")
        if not isinstance(explicit_id, str):
            raise ValueError("Invalid page ID")
        kind = PageType(fields.get("type") or (explicit_id.split("/", 1)[0][:-1] if explicit_id else "concept"))
        fields["type"] = kind.value
        if explicit_id:
            validate_page_id(explicit_id, kind)
            base_id = explicit_id
        else:
            if "slug" in data:
                slug = data["slug"]
                if not isinstance(slug, str) or not slug:
                    raise ValueError("Invalid slug")
            else:
                slug = re.sub(r"[^\w-]+", "-", title.casefold()).strip("-_")[:80] or datetime.now().strftime("note-%Y%m%d-%H%M%S")
                try:
                    validate_page_id(f"{PLURAL_TYPES[kind]}/{slug}")
                except ValueError:
                    slug = "note-" + slug
            base_id = validate_page_id(f"{PLURAL_TYPES[kind]}/{slug}", kind)
        async with creation_lock:
            suffix = 1
            while True:
                page_id = base_id if suffix == 1 else f"{base_id}-{suffix}"
                validate_page_id(page_id, kind)
                try:
                    return await service.write_page(page_id, **fields, mode="create")
                except FileExistsError:
                    if explicit_id:
                        raise
                    suffix += 1

    def snapshots_for(page_id):
        result = []
        for path in vault_fs.list_snapshots(root, page_id):
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                continue
            try:
                label = datetime.strptime(path.stem, "%Y%m%d-%H%M%S-%f").strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            except ValueError:
                label = path.stem
            result.append(dict(name=path.name, created_label=label, size=size))
        return result

    def page_detail(page_id):
        validate_page_id(page_id)
        data = jsonable(service.engine.recall_page(page_id))
        data["snapshots"] = snapshots_for(page_id)
        return data

    async def pages(request):
        if request.method == "POST":
            return JSONResponse(await create_note(await _body(request)), status_code=201)
        query = request.query_params
        if query.get("type"):
            PageType(query["type"])
        if query.get("status"):
            PageStatus(query["status"])
        await asyncio.to_thread(service.engine.indexer.sync_incremental)
        documents = service.engine.indexer.all_documents()
        chunks = service.engine.indexer.all_chunks()
        usage = {row["page_id"]: row["recall_count"] for row in service.engine.indexer.get_stats()["usage_stats"]}
        bodies = {}
        for chunk in chunks:
            bodies[chunk["page_id"]] = bodies.get(chunk["page_id"], "") + "\n" + chunk["raw_text"]
        counts = {kind.value: 0 for kind in PageType}
        result = []
        for document in documents:
            if document["source"] != "wiki":
                continue
            counts[document["type"]] += 1
            meta = json.loads(document["meta_json"])
            row = {key: document[key] for key in ("page_id", "title", "type", "status", "workstream", "created", "updated")}
            row.update({key: meta.get(key, []) for key in ("tags", "aliases", "related", "supersedes")})
            row.update(excerpt=_plain_excerpt(bodies.get(row["page_id"], "")), recall_count=usage.get(row["page_id"], 0))
            haystack = " ".join([row["page_id"], row["title"], *row["tags"], *row["aliases"]]).casefold()
            if any(query.get(key) and row[key] != query[key] for key in ("type", "status", "workstream")):
                continue
            if query.get("q", "").casefold() not in haystack:
                continue
            result.append(row)
        result.sort(key=lambda row: (row["updated"], row["title"].casefold(), row["page_id"]), reverse=True)
        return JSONResponse(dict(items=result, counts=counts))

    async def page(request):
        page_id = validate_page_id(request.path_params["page_id"])
        if request.method == "GET":
            return JSONResponse(await asyncio.to_thread(page_detail, page_id))
        data = await _body(request)
        previous = await asyncio.to_thread(vault_fs.read_page, root, page_id)
        fields = page_fields(data, previous=previous)
        mode = data.get("mode", "overwrite")
        if mode == "overwrite" and "content" not in fields and "sections" not in fields:
            fields["content"] = previous.content
        return JSONResponse(await service.write_page(page_id, **fields, mode=mode))

    async def page_rollback(request):
        page_id = validate_page_id(request.path_params["page_id"])
        data = await _body(request)
        snapshot = data.get("snapshot")
        if not isinstance(snapshot, str) or not re.fullmatch(r"[\w.-]+\.md", snapshot) or ".." in snapshot:
            raise ValueError("Snapshot must be a filename")
        def mutate():
            with VaultLock(root):
                target = vault_fs.rollback_page(root, page_id, snapshot, confirm_no_secret=_confirmation(data))
                indexed = service.engine.indexer.index_file(target)
                commit = service._commit([target, root / "INDEX.md"], "wiki", "rollback", page_id)
                return indexed, commit
        indexed, commit = await asyncio.to_thread(mutate)
        vectors = await service._vectors()
        detail = await asyncio.to_thread(page_detail, page_id)
        return JSONResponse({**detail, "index": indexed, "git": commit, "embeddings": vectors})

    async def page_archive(request):
        page_id = validate_page_id(request.path_params["page_id"])
        data = await _body(request)
        status = data.get("status", "archived")
        if status not in {"active", "archived"}:
            raise ValueError("Archive status must be active or archived")
        await asyncio.to_thread(vault_fs.read_page, root, page_id)
        return JSONResponse(await service.write_page(page_id, status=status, confirm_no_secret=_confirmation(data)))

    async def templates(request):
        return JSONResponse(dict(items=[dict(type=kind, name=name, description=description, content="\n\n".join(f"## {heading}\n" for heading in headings) + "\n")
                                        for kind, name, description, headings in NOTE_TEMPLATES]))

    async def graph(request):
        await asyncio.to_thread(service.engine.indexer.sync_incremental)
        nodes = {row["page_id"]: dict(id=row["page_id"], title=row["title"], type=row["type"], status=row["status"], workstream=row["workstream"], degree=0)
                 for row in service.engine.indexer.all_documents() if row["source"] == "wiki"}
        edges = []
        for edge in service.engine.indexer.edges():
            source, target = edge["src_page_id"], edge["dst_page_id"]
            if source not in nodes:
                continue
            if target not in nodes:
                nodes[target] = dict(id=target, title=target.split("/")[-1], type=target.split("/")[0][:-1], status="missing", workstream="", degree=0, missing=True)
            edges.append(dict(source=source, target=target, kind=edge["edge_type"]))
            nodes[source]["degree"] += 1
            nodes[target]["degree"] += 1
        return JSONResponse(dict(nodes=list(nodes.values()), edges=edges))

    async def recent(request):
        if request.method == "POST":
            data = await _body(request)
            if not isinstance(data.get("content"), str) or any(key in data and not isinstance(data[key], str) for key in ("workstream", "entry_date", "replaces_hash")):
                raise ValueError("Activity fields must be text")
            data["confirm_no_secret"] = _confirmation(data)
            return JSONResponse(await service.write_recent(**data), status_code=201)
        await asyncio.to_thread(service.engine.indexer.sync_incremental)
        items, summaries = [], []
        for row in service.engine.indexer.all_chunks():
            if row["source"] != "recent":
                continue
            entry = dict(date=row["entry_date"], workstream=row["workstream"], content=row["raw_text"], short_hash=row["short_hash"], month=Path(row["rel_path"]).stem,
                         page_id=row["page_id"], order=row["chunk_order"])
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", row["heading"]):
                items.append(entry)
            elif row["heading"].casefold() == "summary":
                summaries.append(entry)
        items.sort(key=lambda entry: (entry["date"], entry["order"]), reverse=True)
        summaries.sort(key=lambda entry: entry["month"], reverse=True)
        return JSONResponse(dict(items=items[:60], summaries=summaries))

    def inbox_path(item_id):
        validate_page_id("concepts/" + item_id)
        raw = root / "_inbox" / (item_id + ".md")
        if raw.is_symlink() or (hasattr(raw, "is_junction") and raw.is_junction()):
            raise ValueError("Inbox links are not editable items")
        path = vault_fs._safe_path(root, f"_inbox/{item_id}.md")
        if not path.is_relative_to(vault_fs._safe_path(root, "_inbox")):
            raise ValueError("Inbox item escapes its folder")
        if not path.is_file():
            raise FileNotFoundError("Inbox item not found")
        return path

    def inbox_detail(item_id):
        path = inbox_path(item_id)
        meta, body = _frontmatter(vault_fs._lf(path.read_text(encoding="utf-8-sig")))
        meta = json.loads(json.dumps(meta, ensure_ascii=False, default=str))
        return {**meta, "id": item_id, "title": str(meta.get("title") or item_id), "content": body,
                "rel_path": path.relative_to(root).as_posix()}

    def archive_inbox(item_id, confirm_no_secret=False):
        with VaultLock(root):
            source = inbox_path(item_id)
            raw = source.read_bytes()
            assert_no_secrets(raw.decode("utf-8-sig"), confirm_no_secret)
            original_state = source.stat()
            include_deleted = True
            if service.config.git.auto_commit and service.git_manager.git_available and hasattr(service.git_manager, "_run"):
                include_deleted = service.git_manager._run("ls-files", "--error-unmatch", "--", source.relative_to(root).as_posix()).returncode == 0
            counter = 1
            while True:
                name = item_id if counter == 1 else f"{item_id}-{counter}"
                target = vault_fs._safe_path(root, f"_inbox/_archive/{name}.md")
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    # Exclusive creation never overwrites a historical archive,
                    # including one created concurrently by an external editor.
                    stream = target.open("xb")
                except FileExistsError:
                    counter += 1
                    continue
                try:
                    with stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                    current = source.stat()
                    if (current.st_mtime_ns, current.st_size) != (original_state.st_mtime_ns, original_state.st_size):
                        raise FileExistsError("Inbox was edited during archival")
                    source.unlink()
                except BaseException:
                    target.unlink(missing_ok=True)
                    raise
                break
            indexed = service.engine.indexer.sync_incremental()
            paths = [source, target] if include_deleted else [target]
            commit = service._commit(paths, "inbox", "archive", item_id)
            return dict(ok=True, item_id=item_id, archive_path=str(target), rel_path=target.relative_to(root).as_posix(), index=indexed, git=commit)

    async def inbox_item(request):
        return JSONResponse(await asyncio.to_thread(inbox_detail, request.path_params["item_id"]))

    async def inbox_archive(request):
        data = await _body(request)
        async with inbox_mutation_lock:
            result = await asyncio.to_thread(archive_inbox, request.path_params["item_id"], _confirmation(data))
        return JSONResponse(result)

    async def inbox_promote(request):
        item_id = request.path_params["item_id"]
        data = await _body(request)
        confirm = _confirmation(data)
        async with inbox_mutation_lock:
            item = await asyncio.to_thread(inbox_detail, item_id)
            # Also scan the original source: an edited, redacted draft must not
            # quietly archive the original hard credential in a different file.
            assert_no_secrets(item["content"], confirm)
            draft = {key: data[key] for key in ("type", "title", "workstream", "tags", "content") if key in data}
            draft.setdefault("title", item["title"])
            draft.setdefault("type", item.get("suggested_type") or "concept")
            draft.setdefault("content", item["content"])
            draft.setdefault("tags", item.get("tags") or [])
            draft["source_paths"] = item.get("source_paths") or []
            draft["confirm_no_secret"] = confirm
            result = await create_note(draft)
            try:
                archived = await asyncio.to_thread(archive_inbox, item_id, confirm)
            except (OSError, ValueError):
                # Preserve both copies and explain the partial outcome. Retrying
                # the archive is safe; silently recreating another page is not.
                return JSONResponse({**result, "archived": False, "error": "正式笔记已保存，但草稿归档未完成。请单独归档此草稿，避免重复转正。"}, status_code=409)
        return JSONResponse({**result, "archived": True, "archive_path": archived["archive_path"], "archive": archived}, status_code=201)

    def persona_data():
        result = {}
        for key, filename, candidates in (("rules", "persona.md", False), ("candidates", "candidates.md", True)):
            path = vault_fs._safe_path(root, filename)
            entries = _persona_entries(path.read_text(encoding="utf-8-sig") if path.exists() else "", candidates=candidates)
            result[key] = [{name: value for name, value in entry.items() if name != "line"} for entry in entries]
        return result

    def legacy_persona_mutation(data, candidate):
        """Adapt hand-written bullets without changing the frozen core model."""
        filename = "candidates.md" if candidate else "persona.md"
        with VaultLock(root):
            path = vault_fs._safe_path(root, filename)
            text = vault_fs._lf(path.read_text(encoding="utf-8-sig"))
            entries = _persona_entries(text, candidates=candidate)
            selected = next((entry for entry in entries if entry["id"] == data["target_id"] and not entry["managed"]), None)
            if selected is None:
                raise ValueError("Hand-written rule has changed")
            scope = data.get("scope", selected["scope"])
            if scope != selected["scope"]:
                raise ValueError("Scope does not match")
            vault_fs._scope(scope)
            action, confirm = data["action"], _confirmation(data)
            content = data.get("content", "") if action == "update_rule" else selected["content"]
            if not content.strip() or any(char in content for char in ("\n", "\r", "<!--")):
                raise ValueError("Rule must be one line")
            identity = selected["id"][5:]
            status = "promoted" if action == "promote_candidate" else "rejected" if action == "reject_candidate" else "active"
            lines = text.splitlines(keepends=True)
            lines[selected["line"]] = "" if action == "remove_rule" else f"- <!-- rule:{identity} scope:{scope} status:{status} --> {content}\n"
            rendered = "".join(lines)
            assert_no_secrets(rendered, confirm)
            paths = [path]
            rule = dict(id=identity, section=selected["section"], scope=scope, content=content, status=status)
            if action == "promote_candidate":
                assert_no_secrets(content, confirm)
                promoted = vault_fs.write_persona(root, "add_rule", content, scope=scope, section=data.get("section", "Preferences"), confirm_no_secret=confirm)
                rule = jsonable(promoted)
                paths.append(root / "persona.md")
            if not candidate:
                vault_fs._snapshot(root, path)
            vault_fs._atomic_write(path, rendered)
            indexed = service.engine.indexer.sync_incremental()
            return dict(rule=rule, index=indexed, git=service._commit(paths, "persona", action, identity))

    async def persona(request):
        if request.method == "GET":
            return JSONResponse(await asyncio.to_thread(persona_data))
        data = await _body(request)
        allowed = {"add_rule", "update_rule", "remove_rule", "propose_candidate", "promote_candidate", "reject_candidate"}
        if data.get("action") not in allowed or any(key in data and not isinstance(data[key], str) for key in ("action", "section", "content", "scope", "target_id")):
            raise ValueError("Invalid persona action")
        data["confirm_no_secret"] = _confirmation(data)
        if data["action"] in {"update_rule", "remove_rule", "promote_candidate", "reject_candidate"}:
            candidate = data["action"] in {"promote_candidate", "reject_candidate"}
            records = await asyncio.to_thread(persona_data)
            selected = next((entry for entry in records["candidates" if candidate else "rules"] if entry["id"] == data.get("target_id")), None)
            if selected is None:
                raise ValueError("Rule not found")
            data.setdefault("scope", selected["scope"])
            if not candidate:
                data.setdefault("section", selected["section"])
            if not selected["managed"]:
                return JSONResponse(await asyncio.to_thread(legacy_persona_mutation, data, candidate))
        result = await service.write_persona(**data)
        result["index"] = await asyncio.to_thread(service.engine.indexer.sync_incremental)
        return JSONResponse(result)

    async def workstreams(request):
        path = vault_fs._safe_path(root, "workstreams.md")
        if request.method == "PUT":
            data = await _body(request)
            if not isinstance(data.get("content"), str):
                raise ValueError("Workstreams must be text")
            def mutate():
                with VaultLock(root):
                    vault_fs.write_workstreams(root, data["content"], confirm_no_secret=_confirmation(data))
                    indexed = service.engine.indexer.sync_incremental()
                    return dict(ok=True, index=indexed, git=service._commit([path], "workstreams", "update", "all"))
            return JSONResponse(await asyncio.to_thread(mutate))
        await asyncio.to_thread(service.engine.indexer.sync_incremental)
        text = path.read_text(encoding="utf-8-sig") if path.exists() else ""
        documents = [row for row in service.engine.indexer.all_documents() if row["source"] == "wiki"]
        names = {row["workstream"] for row in documents if row["workstream"]}
        generic = {"active", "paused", "completed", "archived", "进行中", "已暂停", "已完成", "已归档", "主线", "长期主线"}
        for line, outside in vault_fs._markdown_lines(text):
            if not outside:
                continue
            heading = re.match(r"^ {0,3}#{2,3}\s+(.+?)\s*#*\s*$", line)
            bullet = re.match(r"^\s*-\s+(?:\*\*(.+?)\*\*|\[([^\]]+)\]|([^:：]+)[:：])", line)
            name = heading[1] if heading else next((value for value in bullet.groups() if value), "") if bullet else ""
            if name and name.casefold() not in generic:
                names.add(name.strip())
        chunks = service.engine.indexer.all_chunks()
        from .search import _actionable
        items = [dict(name=name, page_count=sum(row["workstream"] == name for row in documents),
                      leftovers_count=sum(row["source"] == "wiki" and row["workstream"] == name and row["heading"].casefold() == "leftovers" and _actionable(row["raw_text"]) for row in chunks)) for name in sorted(names)]
        result = dict(content=text, items=items)
        if "brief" in request.query_params:
            result["brief"] = jsonable(await asyncio.to_thread(service.engine.recall_workstream_brief, request.query_params["brief"]))
        return JSONResponse(result)

    async def action(request):
        name = request.path_params["action"]
        data = await _body(request)
        if name in {"harvest", "maintain"}:
            allowed = {"sources", "since", "dry_run", "mark_seen", "limit"} if name == "harvest" else {"backup", "keep_backups", "reindex", "fill_summary", "weekly_report", "dry_run"}
            if set(data) - allowed:
                raise ValueError("Unsupported maintenance parameter")
            booleans = {"dry_run", "mark_seen"} if name == "harvest" else {"backup", "reindex", "fill_summary", "weekly_report", "dry_run"}
            if any(key in data and type(data[key]) is not bool for key in booleans):
                raise ValueError("Maintenance flags must be booleans")
            number = "limit" if name == "harvest" else "keep_backups"
            if number in data and (type(data[number]) is not int or data[number] < 1 or (number == "keep_backups" and data[number] > 200)):
                raise ValueError("Invalid maintenance limit")
            if name == "harvest":
                if "sources" in data and (not isinstance(data["sources"], list) or any(type(item) is not str or item not in {"antigravity", "codex"} for item in data["sources"])):
                    raise ValueError("Invalid harvest sources")
                if "since" in data and not isinstance(data["since"], str):
                    raise ValueError("Invalid harvest window")
                if data.get("dry_run") and data.get("mark_seen"):
                    raise ValueError("Preview and mark-seen are mutually exclusive")
            async with maintenance_lock:
                try:
                    result = await asyncio.to_thread(harvest_sessions if name == "harvest" else run_maintenance,
                                                     root, service.config, **data, home_dir=home, config_file=target_config)
                except (OverflowError, yaml.YAMLError):
                    raise ValueError("Invalid maintenance input") from None
                if not data.get("dry_run") and (name == "maintain" or result.get("harvested_count", 0)):
                    result["embeddings"] = await service._vectors()
            return JSONResponse(jsonable(result))
        if name == "reindex":
            result = await asyncio.to_thread(service.engine.indexer.reindex)
            vectors = await service._vectors()
            return JSONResponse(dict(index=result, embeddings=vectors))
        if name == "sync":
            return JSONResponse(await asyncio.to_thread(service.git_manager.sync))
        if name == "backup":
            folder = target_config.parent / "backups"
            if folder.resolve().is_relative_to(root):
                folder = root.parent / (root.name + "-backups")
            destination = Path(data["output"]) if data.get("output") else folder / ("recallvault-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".zip")
            path = await asyncio.to_thread(service.git_manager.create_backup, destination)
            return JSONResponse(dict(ok=True, path=str(path)))
        return JSONResponse(dict(error="未知操作"), status_code=404)

    async def settings(request):
        if request.method == "GET":
            return JSONResponse(masked_config_dict(service.config))
        patch = await _body(request)
        updated = apply_config_patch(service.config, patch)
        if Path(updated.vault.path).resolve() != root:
            return JSONResponse(dict(error="更改知识库路径需停止服务后使用 CLI 配置"), status_code=422)
        if updated.server.host not in LOOPBACK_HOSTS:
            return JSONResponse(dict(error="服务必须监听回环地址"), status_code=422)
        restart_required = updated.server != service.config.server
        await asyncio.to_thread(save_config, updated, target_config)
        service.config = updated
        service.engine.config = updated
        if embedding_client is None:
            service.engine.embedding_client = EmbeddingClient(updated.models.embedding)
        if reranker_client is None:
            service.engine.reranker_client = RerankerClient(updated.models.reranker)
        service.git_manager = GitManager(root, updated.git)
        return JSONResponse(dict(config=masked_config_dict(updated), restart_required=restart_required))

    async def probe(request):
        patch = await _body(request)
        if patch:
            candidate = apply_config_patch(service.config, patch)
            embedding, reranker = EmbeddingClient(candidate.models.embedding), RerankerClient(candidate.models.reranker)
        else:
            embedding, reranker = service.engine.embedding_client, service.engine.reranker_client
        results = await asyncio.gather(embedding.probe(), reranker.probe())
        return JSONResponse(dict(embedding=results[0], reranker=results[1]))

    async def bindings(request):
        binder = ClientBinder(service.config, home_dir=home, config_file=target_config)
        # Avoid a self-request to the same server during a bindings GET.
        result = await asyncio.to_thread(binder.check_bindings, probe_health=False)
        result["health"] = {"ok": True}
        return JSONResponse(result)

    async def index(request):
        return FileResponse(STATIC_DIR / "index.html")

    async def invalid(request, error):
        if isinstance(error, SecretDetectedError):
            return JSONResponse(dict(error="检测到凭据，请先替换为 <REDACTED>。确认参数不能绕过硬拦截。",
                findings=[dict(level=item.severity, kind=item.kind, line=item.line, preview=item.preview) for item in error.findings]), status_code=422)
        return JSONResponse(dict(error="请求参数无效"), status_code=422)

    async def missing(request, error):
        return JSONResponse(dict(error="资源不存在"), status_code=404)

    async def conflict(request, error):
        return JSONResponse(dict(error="该笔记链接已存在，或文件刚刚被其他操作修改。请刷新后重试。"), status_code=409)

    routes = [Route("/", index), Route("/api/health", health), Route("/api/dashboard", dashboard),
              Route("/api/maintenance/status", maintenance_status),
              Route("/api/search", search, methods=["POST"]), Route("/api/inbox", inbox, methods=["GET", "POST"]),
              Route("/api/pages", pages, methods=["GET", "POST"]),
              Route("/api/pages/{page_id:path}/rollback", page_rollback, methods=["POST"]),
              Route("/api/pages/{page_id:path}/archive", page_archive, methods=["POST"]),
              Route("/api/pages/{page_id:path}", page, methods=["GET", "PUT"]),
              Route("/api/templates", templates), Route("/api/graph", graph), Route("/api/recent", recent, methods=["GET", "POST"]),
              Route("/api/inbox/{item_id}/promote", inbox_promote, methods=["POST"]),
              Route("/api/inbox/{item_id}/archive", inbox_archive, methods=["POST"]),
              Route("/api/inbox/{item_id}", inbox_item), Route("/api/persona", persona, methods=["GET", "POST"]),
              Route("/api/workstreams", workstreams, methods=["GET", "PUT"]),
              Route("/api/actions/{action}", action, methods=["POST"]), Route("/api/settings", settings, methods=["GET", "PUT"]),
              Route("/api/settings/probe", probe, methods=["POST"]), Route("/api/bindings", bindings),
              Mount("/static", app=StaticFiles(directory=STATIC_DIR)), Mount("/", app=mcp_app)]
    app = Starlette(routes=routes, lifespan=lifespan, middleware=[Middleware(LoopbackSecurity, allow_testserver=allow_testserver)],
                    exception_handlers={ValueError: invalid, TypeError: invalid, FileNotFoundError: missing, FileExistsError: conflict})
    app.state.service, app.state.mcp_server, app.state.config_file = service, server, target_config
    return app
