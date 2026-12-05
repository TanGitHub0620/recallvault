"""Disposable SQLite index. Markdown remains the sole source of truth."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import struct
from typing import Any

import yaml

from .locking import VaultLock
from .models_client import invoke, normalize_vector, run_sync
from .security import validate_page_id
from .tokenizer import tokenize_for_index
from .vault_fs import _lf, _markdown_lines, _safe_path, parse_page, parse_sections, short_hash

_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
 doc_key TEXT PRIMARY KEY, page_id TEXT NOT NULL, source TEXT NOT NULL,
 rel_path TEXT NOT NULL UNIQUE, mtime_ns INTEGER NOT NULL, file_size INTEGER NOT NULL,
 content_hash TEXT NOT NULL, type TEXT NOT NULL, status TEXT NOT NULL,
 workstream TEXT NOT NULL, title TEXT NOT NULL, created TEXT NOT NULL,
 updated TEXT NOT NULL, meta_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chunks (
 id INTEGER PRIMARY KEY, chunk_id TEXT NOT NULL UNIQUE,
 doc_key TEXT NOT NULL REFERENCES documents(doc_key) ON DELETE CASCADE,
 page_id TEXT NOT NULL, source TEXT NOT NULL, heading TEXT NOT NULL,
 short_hash TEXT NOT NULL, raw_text TEXT NOT NULL, content_hash TEXT NOT NULL,
 title_tok TEXT NOT NULL, aliases_tok TEXT NOT NULL, tags_tok TEXT NOT NULL,
 heading_tok TEXT NOT NULL, body_tok TEXT NOT NULL,
 entry_date TEXT NOT NULL, workstream TEXT NOT NULL, chunk_order INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(doc_key);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
 title_tok, aliases_tok, tags_tok, heading_tok, body_tok,
 content='chunks', content_rowid='id', tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
 INSERT INTO chunks_fts(rowid,title_tok,aliases_tok,tags_tok,heading_tok,body_tok)
 VALUES(new.id,new.title_tok,new.aliases_tok,new.tags_tok,new.heading_tok,new.body_tok);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
 INSERT INTO chunks_fts(chunks_fts,rowid,title_tok,aliases_tok,tags_tok,heading_tok,body_tok)
 VALUES('delete',old.id,old.title_tok,old.aliases_tok,old.tags_tok,old.heading_tok,old.body_tok);
END;
CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
 INSERT INTO chunks_fts(chunks_fts,rowid,title_tok,aliases_tok,tags_tok,heading_tok,body_tok)
 VALUES('delete',old.id,old.title_tok,old.aliases_tok,old.tags_tok,old.heading_tok,old.body_tok);
 INSERT INTO chunks_fts(rowid,title_tok,aliases_tok,tags_tok,heading_tok,body_tok)
 VALUES(new.id,new.title_tok,new.aliases_tok,new.tags_tok,new.heading_tok,new.body_tok);
END;
CREATE TABLE IF NOT EXISTS embeddings (
 chunk_id TEXT NOT NULL REFERENCES chunks(chunk_id) ON DELETE CASCADE,
 content_hash TEXT NOT NULL, model_id TEXT NOT NULL, dimensions INTEGER NOT NULL CHECK(dimensions>0),
 vector_blob BLOB NOT NULL, PRIMARY KEY(chunk_id,model_id,dimensions)
);
CREATE TABLE IF NOT EXISTS edges (
 src_page_id TEXT NOT NULL, dst_page_id TEXT NOT NULL,
 edge_type TEXT NOT NULL CHECK(edge_type IN ('related','supersedes','wikilink')),
 PRIMARY KEY(src_page_id,dst_page_id,edge_type)
);
CREATE TABLE IF NOT EXISTS usage_stats (
 page_id TEXT PRIMARY KEY, recall_count INTEGER NOT NULL DEFAULT 0, last_recalled TEXT NOT NULL
);
"""

_CHUNK_SELECT = """SELECT c.*, d.type, d.status, d.title, d.created, d.updated,
 d.meta_json, d.rel_path FROM chunks c JOIN documents d ON d.doc_key=c.doc_key"""


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _frontmatter(text: str) -> tuple[dict, str]:
    if text.startswith("---\n"):
        end = re.search(r"^---[ \t]*$", text[4:], re.M)
        if end:
            meta = yaml.safe_load(text[4:4 + end.start()]) or {}
            if not isinstance(meta, dict):
                raise ValueError("Frontmatter must be a mapping")
            return meta, text[4 + end.end():].lstrip("\n")
    return {}, text


def recent_entries(text: str, month: str) -> list[dict[str, Any]]:
    """Split dated activities at writer markers, never at markers in fences."""
    result = []
    for section in parse_sections(text):
        if not section.heading:
            continue
        is_day = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", section.heading))
        if is_day:
            day = date.fromisoformat(section.heading).isoformat()
        elif section.heading.casefold() == "summary":
            try:
                day = date.fromisoformat(month + "-01").isoformat()
            except ValueError:
                day = ""
        else:
            day = ""
        pending = []

        def append_entry(lines, marker_hash=""):
            body = "".join(lines).strip()
            stream = re.search(r"^<!-- workstream: (.*?) -->[ \t]*$", body, re.M)
            workstream = stream[1] if stream else ""
            if stream:
                body = body[:stream.start()] + body[stream.end():]
                body = body.strip()
            if body:
                result.append(dict(heading=section.heading, content=body, entry_date=day,
                                   workstream=workstream, short_hash=marker_hash or short_hash(body)))

        for line, outside in _markdown_lines(section.content + "\n"):
            marker = re.fullmatch(r"<!-- on [^\n]+ \| hash:([a-f0-9]{6}) -->\s*", line) if outside else None
            if is_day and marker:
                append_entry(pending, marker[1])
                pending = []
            else:
                pending.append(line)
        append_entry(pending)
    return result


def embedding_text(chunk: dict) -> str:
    return "\n".join([chunk.get("title", ""), chunk.get("heading", ""),
                       chunk.get("aliases_tok", ""), chunk.get("tags_tok", ""), chunk["raw_text"]])


class Indexer:
    def __init__(self, vault_path: str | Path):
        self.vault_path = Path(vault_path).resolve()
        self.db_path = _safe_path(self.vault_path, ".cache/index.sqlite")
        with VaultLock(self.vault_path), self.connection():
            pass

    @contextmanager
    def connection(self):
        connection = None
        try:
            # Schema creation/recreation is a write, even for an otherwise
            # read-only caller immediately after somebody deletes the cache.
            with VaultLock(self.vault_path):
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                connection = sqlite3.connect(self.db_path, timeout=5)
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA busy_timeout=5000")
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("PRAGMA journal_mode=WAL")
                connection.executescript(_SCHEMA)
            with connection:
                yield connection
        finally:
            if connection is not None:
                connection.close()

    def scan_files(self) -> list[Path]:
        files = []
        for pattern in ("wiki/*/*.md", "recent/*.md", "_inbox/*.md"):
            for path in sorted(self.vault_path.glob(pattern)):
                if not path.resolve().is_relative_to(self.vault_path):
                    continue
                if path.is_file():
                    files.append(path)
        return files

    def _file_data(self, path: Path) -> tuple[dict, list[dict], list[tuple[str, str, str]]]:
        relative = path.relative_to(self.vault_path).as_posix()
        before = path.stat()
        text = _lf(path.read_text(encoding="utf-8-sig"))
        after = path.stat()
        if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
            raise ValueError("File changed during indexing")
        source = {"wiki": "wiki", "recent": "recent", "_inbox": "inbox"}[relative.split("/")[0]]
        page_id = path.relative_to(self.vault_path / "wiki").with_suffix("").as_posix() if source == "wiki" else relative[:-3]
        edges = []
        if source == "wiki":
            doc = parse_page(text, page_id, path)
            if doc.page_id != page_id:
                raise ValueError("Page identity differs from its path")
            metadata = doc.model_dump(mode="json", exclude={"sections", "content", "file_path"})
            metadata["overturned"] = any(chunk.heading.casefold() == "overturned" and bool(chunk.content.strip()) for chunk in doc.sections)
            sections = [dict(heading=chunk.heading, content=chunk.content, entry_date="", workstream=doc.workstream, short_hash=chunk.short_hash) for chunk in doc.sections if chunk.content.strip()]
            for field, edge_type in (("related", "related"), ("supersedes", "supersedes"), ("wikilinks", "wikilink")):
                for target in getattr(doc, field):
                    try:
                        validate_page_id(target)
                    except ValueError:
                        continue
                    edges.append((page_id, target, edge_type))
        elif source == "recent":
            metadata = dict(title=path.stem, type="activity", status="active", workstream="", created="", updated="", aliases=[], tags=[])
            sections = recent_entries(text, path.stem)
        else:
            meta, body = _frontmatter(text)
            metadata = {**meta, "title": str(meta.get("title", path.stem)), "type": str(meta.get("suggested_type") or meta.get("type", "note")),
                        "status": str(meta.get("status", "pending")), "workstream": str(meta.get("workstream", "")),
                        "created": str(meta.get("created", "")), "updated": str(meta.get("updated", ""))}
            sections = [dict(heading=chunk.heading, content=chunk.content, entry_date=metadata["created"][:10], workstream=metadata["workstream"], short_hash=chunk.short_hash) for chunk in parse_sections(body) if chunk.content.strip()]
        document = dict(doc_key=relative, page_id=page_id, source=source, rel_path=relative,
                        mtime_ns=after.st_mtime_ns, file_size=after.st_size, content_hash=_digest(text),
                        type=str(metadata["type"]), status=str(metadata["status"]), workstream=metadata.get("workstream", ""),
                        title=str(metadata["title"]), created=str(metadata.get("created", "")), updated=str(metadata.get("updated", "")),
                        meta_json=json.dumps(metadata, ensure_ascii=False, default=str))
        chunks = []
        occurrences: dict[str, int] = {}
        for order, section in enumerate(sections):
            heading = section["heading"]
            # Stable section identities retain vectors for unchanged sections.
            identity = heading + "\0" + section.get("entry_date", "")
            occurrences[identity] = occurrences.get(identity, 0) + 1
            chunk = dict(chunk_id=_digest(f"{relative}\0{identity}\0{occurrences[identity]}"), doc_key=relative,
                         page_id=page_id, source=source, heading=heading, short_hash=section["short_hash"],
                         raw_text=section["content"], title_tok=tokenize_for_index(document["title"]),
                         aliases_tok=tokenize_for_index(" ".join(metadata.get("aliases") or [])),
                         tags_tok=tokenize_for_index(" ".join(metadata.get("tags") or [])),
                         heading_tok=tokenize_for_index(heading), body_tok=tokenize_for_index(section["content"]),
                         entry_date=section["entry_date"], workstream=section["workstream"], chunk_order=order)
            chunk["content_hash"] = _digest(embedding_text({**chunk, "title": document["title"]}))
            chunks.append(chunk)
        return document, chunks, edges

    def _replace(self, connection, document, chunks, edges):
        fields = list(document)
        connection.execute(f"INSERT INTO documents ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)}) ON CONFLICT(doc_key) DO UPDATE SET " + ",".join(f"{field}=excluded.{field}" for field in fields if field != "doc_key"), list(document.values()))
        keep = {chunk["chunk_id"] for chunk in chunks}
        for row in connection.execute("SELECT chunk_id FROM chunks WHERE doc_key=?", (document["doc_key"],)).fetchall():
            if row[0] not in keep:
                connection.execute("DELETE FROM chunks WHERE chunk_id=?", (row[0],))
        for chunk in chunks:
            fields = list(chunk)
            connection.execute(f"INSERT INTO chunks ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)}) ON CONFLICT(chunk_id) DO UPDATE SET " + ",".join(f"{field}=excluded.{field}" for field in fields if field != "chunk_id"), list(chunk.values()))
            connection.execute("DELETE FROM embeddings WHERE chunk_id=? AND content_hash<>?", (chunk["chunk_id"], chunk["content_hash"]))
        connection.execute("DELETE FROM edges WHERE src_page_id=?", (document["page_id"],))
        connection.executemany("INSERT OR IGNORE INTO edges VALUES (?,?,?)", edges)

    def sync_incremental(self) -> dict:
        with VaultLock(self.vault_path), self.connection() as connection:
            files = self.scan_files()
            existing = {row["rel_path"]: dict(row) for row in connection.execute("SELECT * FROM documents")}
            scanned = {path.relative_to(self.vault_path).as_posix() for path in files}
            result = dict(scanned=len(files), updated=0, deleted=0, unchanged=0, errors=[])
            for relative in existing.keys() - scanned:
                connection.execute("DELETE FROM edges WHERE src_page_id=?", (existing[relative]["page_id"],))
                connection.execute("DELETE FROM usage_stats WHERE page_id=?", (existing[relative]["page_id"],))
                connection.execute("DELETE FROM documents WHERE rel_path=?", (relative,))
                result["deleted"] += 1
            for path in files:
                relative = path.relative_to(self.vault_path).as_posix()
                try:
                    info = path.stat()
                    old = existing.get(relative)
                    if old and (old["mtime_ns"], old["file_size"]) == (info.st_mtime_ns, info.st_size):
                        result["unchanged"] += 1
                        continue
                    self._replace(connection, *self._file_data(path))
                    result["updated"] += 1
                except (ValueError, OSError, yaml.YAMLError, TypeError, KeyError):
                    # Incomplete Obsidian edits cannot leave searchable stale text.
                    if relative in existing:
                        connection.execute("DELETE FROM edges WHERE src_page_id=?", (existing[relative]["page_id"],))
                        connection.execute("DELETE FROM documents WHERE rel_path=?", (relative,))
                    result["errors"].append({"path": relative, "reason": "File could not be indexed"})
            return result

    def index_file(self, path: str | Path) -> dict:
        path = Path(path)
        path = path if path.is_absolute() else self.vault_path / path
        if not path.resolve().is_relative_to(self.vault_path) or path not in self.scan_files():
            raise ValueError("Only canonical vault Markdown files can be indexed")
        with VaultLock(self.vault_path), self.connection() as connection:
            document, chunks, edges = self._file_data(path)
            self._replace(connection, document, chunks, edges)
        return dict(updated=1, chunks=len(chunks))

    def reindex(self) -> dict:
        with VaultLock(self.vault_path):
            with self.connection() as connection:
                connection.execute("DELETE FROM documents")
                connection.execute("DELETE FROM edges")
            result = self.sync_incremental()
            with self.connection() as connection:
                connection.execute("DELETE FROM usage_stats WHERE page_id NOT IN (SELECT page_id FROM documents WHERE source='wiki')")
            return result

    def all_documents(self) -> list[dict]:
        with self.connection() as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM documents ORDER BY doc_key")]

    def all_chunks(self) -> list[dict]:
        with self.connection() as connection:
            return [dict(row) for row in connection.execute(_CHUNK_SELECT + " ORDER BY c.doc_key,c.chunk_order")]

    def fts_search(self, expression: str, limit: int = 250) -> list[dict]:
        if not expression:
            return []
        with self.connection() as connection:
            sql = _CHUNK_SELECT + " JOIN chunks_fts ON chunks_fts.rowid=c.id WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts,10.0,7.0,5.0,3.0,1.0),c.chunk_id LIMIT ?"
            rows = connection.execute(sql, (expression, limit)).fetchall()
            # Read BM25 explicitly to expose unmodified evidence in the trace.
            ranks = {row[0]: row[1] for row in connection.execute("SELECT rowid,bm25(chunks_fts,10.0,7.0,5.0,3.0,1.0) FROM chunks_fts WHERE chunks_fts MATCH ?", (expression,))}
            return [{**dict(row), "bm25": ranks[row["id"]]} for row in rows]

    def edges(self) -> list[dict]:
        with self.connection() as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM edges ORDER BY src_page_id,dst_page_id,edge_type")]

    async def async_sync_embeddings(self, embedding_client) -> dict:
        result = dict(updated=0, skipped=0, degraded=False, reason="")
        if not embedding_client.is_configured:
            result["reason"] = "Embedding model not configured"
            return result
        model_id = embedding_client.model_id
        chunks = self.all_chunks()
        dimensions = embedding_client.dimensions
        with self.connection() as connection:
            cached = {(row[0], row[1], row[2]) for row in connection.execute("SELECT chunk_id,content_hash,dimensions FROM embeddings WHERE model_id=?", (model_id,))}
        missing = [chunk for chunk in chunks if (chunk["chunk_id"], chunk["content_hash"], dimensions) not in cached or not dimensions]
        result["skipped"] = len(chunks) - len(missing)
        for offset in range(0, len(missing), 32):
            batch = missing[offset:offset + 32]
            try:
                if hasattr(embedding_client, "embed_many"):
                    vectors = await invoke(embedding_client, "embed_many", [embedding_text(chunk) for chunk in batch])
                else:
                    vectors = []
                    for chunk in batch:
                        vector = await invoke(embedding_client, "embed", embedding_text(chunk))
                        if vector is None:
                            vectors = None
                            break
                        vectors.append(vector)
                if vectors is None or len(vectors) != len(batch):
                    raise ValueError("Embeddings unavailable")
                vectors = [normalize_vector(vector) for vector in vectors]
                actual = len(vectors[0])
                if any(len(vector) != actual for vector in vectors) or (embedding_client.dimensions and actual != embedding_client.dimensions):
                    raise ValueError("Embedding dimension mismatch")
                embedding_client.dimensions = dimensions = actual
            except Exception:
                result.update(degraded=True, reason="Embedding model unavailable or dimensions mismatch")
                break
            # Never hold a file/SQLite write lock across a remote model request.
            with VaultLock(self.vault_path), self.connection() as connection:
                for chunk, vector in zip(batch, vectors):
                    current = connection.execute("SELECT content_hash FROM chunks WHERE chunk_id=?", (chunk["chunk_id"],)).fetchone()
                    if current is None or current[0] != chunk["content_hash"]:
                        continue
                    connection.execute("INSERT OR REPLACE INTO embeddings VALUES (?,?,?,?,?)", (chunk["chunk_id"], chunk["content_hash"], model_id, dimensions, struct.pack(f"<{dimensions}f", *vector)))
                    result["updated"] += 1
        return result

    def sync_embeddings(self, embedding_client) -> dict:
        return run_sync(self.async_sync_embeddings(embedding_client))

    def vectors(self, model_id: str, dimensions: int) -> dict[str, list[float]]:
        with self.connection() as connection:
            rows = connection.execute("SELECT e.chunk_id,e.vector_blob FROM embeddings e JOIN chunks c ON c.chunk_id=e.chunk_id AND c.content_hash=e.content_hash WHERE e.model_id=? AND e.dimensions=?", (model_id, dimensions)).fetchall()
            result = {}
            for row in rows:
                if len(row[1]) == dimensions * 4:
                    result[row[0]] = list(struct.unpack(f"<{dimensions}f", row[1]))
            return result

    def record_usage(self, page_ids) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with VaultLock(self.vault_path), self.connection() as connection:
            for page_id in set(page_ids):
                if connection.execute("SELECT 1 FROM documents WHERE page_id=? AND source='wiki'", (page_id,)).fetchone():
                    connection.execute("INSERT INTO usage_stats VALUES (?,1,?) ON CONFLICT(page_id) DO UPDATE SET recall_count=recall_count+1,last_recalled=excluded.last_recalled", (page_id, now))

    def get_stats(self) -> dict:
        with self.connection() as connection:
            stats = {table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in ("documents", "chunks", "embeddings", "edges")}
            stats["usage_stats"] = [dict(row) for row in connection.execute("SELECT * FROM usage_stats ORDER BY recall_count DESC,page_id")]
            stats["sources"] = {row[0]: row[1] for row in connection.execute("SELECT source,count(*) FROM documents GROUP BY source")}
            return stats


VaultIndexer = Indexer
