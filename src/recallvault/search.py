"""Explainable hybrid retrieval. Usage counters never enter relevance scores.

The task's named pipeline comprises eight trace entries (sync through gate).
Sync entry points and async_recall_query share exactly the same implementation.
"""

from __future__ import annotations

from datetime import date, timedelta
import json
import math
from pathlib import Path
import re
import time

from .config import AppConfig
from .indexer import Indexer, _digest, recent_entries
from .models import ConsolidationProposal, ConsolidationReport, PageType, PersonaRule, RecallHit, RecallResponse, RecallTraceStage, SearchQuery
from .models_client import EmbeddingClient, RerankerClient, invoke, normalize_vector, run_sync
from .tokenizer import build_fts_query, tokenize_for_index
from .vault_fs import _RULE, _lf, _markdown_lines, _safe_path, list_snapshots, parse_sections, read_page


def _detail(chunk: dict, score: float = 0.0, reason: str = "", kept: bool = True, **extra) -> dict:
    return dict(page_id=chunk["page_id"], chunk_id=chunk["chunk_id"], source=chunk["source"], score=round(score, 8), reason=reason, kept=kept, **extra)


def _trace(name: str, start: float, inputs: int, details: list[dict], *, outputs: int | None = None, state: str = "ok", reason: str = "", **extra) -> RecallTraceStage:
    return RecallTraceStage(name=name, duration_ms=round((time.perf_counter() - start) * 1000, 3), input_count=inputs,
                            output_count=sum(item.get("kept", True) for item in details) if outputs is None else outputs,
                            details=dict(state=state, reason=reason, candidates=details, **extra))


def _matches(chunk: dict, query: SearchQuery) -> bool:
    if query.types and chunk["type"] not in query.types:
        return False
    if query.status and chunk["status"] != query.status:
        return False
    if not query.include_activities and chunk["source"] == "recent":
        return False
    if query.workstream and chunk["workstream"] != query.workstream:
        return False
    metadata = json.loads(chunk["meta_json"])
    if query.tags and not set(query.tags).issubset(set(metadata.get("tags") or [])):
        return False
    timestamp = (chunk["entry_date"] or chunk["updated"] or chunk["created"])[:10]
    if (query.date_from or query.date_to) and not timestamp:
        return False
    return not ((query.date_from and timestamp < query.date_from) or (query.date_to and timestamp > query.date_to))


class SearchEngine:
    def __init__(self, vault_path: str | Path, config: AppConfig | dict | None = None, indexer: Indexer | None = None,
                 embedding_client=None, reranker_client=None):
        self.vault_path = Path(vault_path).resolve()
        self.config = config if isinstance(config, AppConfig) else AppConfig.model_validate(config or {})
        self.indexer = indexer if indexer is not None else Indexer(self.vault_path)
        if self.indexer.vault_path != self.vault_path:
            raise ValueError("Indexer belongs to a different vault")
        self.embedding_client = embedding_client if embedding_client is not None else EmbeddingClient(self.config.models.embedding)
        self.reranker_client = reranker_client if reranker_client is not None else RerankerClient(self.config.models.reranker)

    def recall_query(self, query: SearchQuery | str) -> RecallResponse:
        return run_sync(self.async_recall_query(query))

    async def async_recall_query(self, query: SearchQuery | str) -> RecallResponse:
        query = SearchQuery(query=query, top_k=self.config.retrieval.top_k) if isinstance(query, str) else query
        for value in (query.date_from, query.date_to):
            if value:
                date.fromisoformat(value)
        if query.date_from and query.date_to and query.date_from > query.date_to:
            raise ValueError("date_from must not follow date_to")
        response = RecallResponse(query=query.query)
        cfg = self.config.retrieval
        start = time.perf_counter()
        sync = self.indexer.sync_incremental()
        chunks = {row["chunk_id"]: row for row in self.indexer.all_chunks()}
        eligible = {key: row for key, row in chunks.items() if _matches(row, query)}
        response.trace.append(_trace("sync", start, sync["scanned"], [_detail(row, reason="Markdown synchronized") for row in chunks.values()],
                                     outputs=len(chunks), state="degraded" if sync["errors"] else "ok", sync=sync))
        if sync["errors"]:
            response.warnings.append("Some Markdown files could not be indexed; see sync trace")

        start = time.perf_counter()
        expression, core, extras = build_fts_query(query.query)
        raw_fts = self.indexer.fts_search(expression, limit=-1)
        weighted = []
        fts_details = []
        for row in raw_fts:
            if row["chunk_id"] not in eligible:
                fts_details.append(_detail(row, reason="Structured filter", kept=False))
                continue
            columns = [(set(row[name].split()), weight) for name, weight in (("title_tok", 10), ("aliases_tok", 7), ("tags_tok", 5), ("heading_tok", 3), ("body_tok", 1))]
            matches = [max((weight for tokens, weight in columns if token in tokens), default=0) for token in core]
            coverage = sum(value > 0 for value in matches) / max(1, len(core))
            column_bonus = sum(matches) / max(1, len(core) * 10)
            raw_score = max(0.0, -row["bm25"]) * (0.25 + 0.75 * coverage) * (1 + column_bonus)
            weighted.append((row["chunk_id"], raw_score, coverage, row["bm25"]))
        weighted.sort(key=lambda item: (-item[1], item[0]))
        maximum = weighted[0][1] if weighted else 1.0
        fts_scores = {}
        candidate_limit = max(80, query.top_k * 10)
        for position, (key, score, coverage, bm25) in enumerate(weighted):
            normalized = score / (score + maximum * 0.25) if score else 0.0
            kept = position < candidate_limit
            fts_details.append(_detail(chunks[key], normalized, "BM25 × core coverage × column evidence", kept,
                                       bm25=bm25, coverage=coverage))
            if kept:
                fts_scores[key] = normalized
        response.trace.append(_trace("fts", start, len(raw_fts), fts_details, core_tokens=core, extra_tokens=extras, expression=expression))

        start = time.perf_counter()
        vector_scores = {}
        vector_state, vector_reason = "skipped", "Embedding model not configured"
        if self.embedding_client.is_configured and expression:
            try:
                query_vector = await invoke(self.embedding_client, "embed", query.query)
                if query_vector is None:
                    raise ValueError("Embedding query unavailable")
                query_vector = normalize_vector(query_vector)
                dimensions = len(query_vector)
                if self.embedding_client.dimensions and self.embedding_client.dimensions != dimensions:
                    raise ValueError("Query embedding dimensions mismatch")
                self.embedding_client.dimensions = dimensions
                embedding_sync = await self.indexer.async_sync_embeddings(self.embedding_client)
                vectors = self.indexer.vectors(self.embedding_client.model_id, dimensions)
                for key, vector in vectors.items():
                    if key in eligible and len(vector) == dimensions:
                        cosine = sum(a * b for a, b in zip(query_vector, vector))
                        if math.isfinite(cosine) and cosine > 0:
                            vector_scores[key] = min(1.0, cosine)
                vector_state = "degraded" if embedding_sync["degraded"] else "ok"
                vector_reason = embedding_sync["reason"]
            except Exception:
                vector_state, vector_reason = "degraded", "Embedding model unavailable or dimensions mismatch"
            if vector_state == "degraded":
                response.warnings.append(vector_reason)
        elif not expression:
            vector_reason = "Query has no searchable terms"
        vector_scores = dict(sorted(vector_scores.items(), key=lambda item: (-item[1], item[0]))[:candidate_limit])
        response.trace.append(_trace("vector", start, len(eligible), [_detail(chunks[key], value, "Cosine similarity") for key, value in vector_scores.items()], state=vector_state, reason=vector_reason))

        start = time.perf_counter()
        candidates = {}
        rrf_details = []
        fts_ranks = {key: rank for rank, key in enumerate(fts_scores, 1)}
        vector_ranks = {key: rank for rank, key in enumerate(vector_scores, 1)}
        has_vectors = bool(vector_scores) and cfg.vec_weight > 0
        denominator = ((cfg.fts_weight if fts_scores else 0) + cfg.vec_weight) / 61 if has_vectors else 1
        for key in fts_scores.keys() | vector_scores.keys():
            if has_vectors:
                value = (cfg.fts_weight / (60 + fts_ranks[key]) if key in fts_ranks else 0) + (cfg.vec_weight / (60 + vector_ranks[key]) if key in vector_ranks else 0)
                value = value / denominator if denominator else 0
                reason = "Weighted RRF (k=60)"
            else:
                value = fts_scores.get(key, 0) if cfg.fts_weight > 0 else 0
                reason = "Smooth normalized FTS; no vector evidence"
            if value > 0:
                candidates[key] = {**eligible[key], "score": value, "reason": reason}
            rrf_details.append(_detail(eligible[key], value, reason if value > 0 else "No positive weighted evidence", value > 0,
                                       fts_rank=fts_ranks.get(key), vector_rank=vector_ranks.get(key)))
        response.trace.append(_trace("rrf", start, len(fts_scores) + len(vector_scores), rrf_details))

        start = time.perf_counter()
        edges = self.indexer.edges()
        wiki_by_page = {}
        for row in eligible.values():
            if row["source"] == "wiki":
                current = wiki_by_page.get(row["page_id"])
                if current is None or (bool(row["heading"]), len(row["raw_text"])) > (bool(current["heading"]), len(current["raw_text"])):
                    wiki_by_page[row["page_id"]] = row
        wiki_ranked = sorted([row for row in candidates.values() if row["source"] == "wiki"], key=lambda row: (-row["score"], row["page_id"]))
        seed_floor = max(cfg.min_score, (wiki_ranked[0]["score"] if wiki_ranked else 0) * cfg.relative_cutoff)
        seeds = []
        seeded_pages = set()
        for row in wiki_ranked:
            if row["score"] > 0 and row["score"] >= seed_floor and row["page_id"] not in seeded_pages:
                seeds.append(row)
                seeded_pages.add(row["page_id"])
                if len(seeds) >= max(10, query.top_k * 2):
                    break
        direct_links = set()
        graph_details = [_detail(row, row["score"], "Retained fusion candidate") for row in candidates.values()]
        inputs = len(candidates)
        expansions = 0
        for seed in seeds:
            for edge in edges:
                if seed["page_id"] == edge["src_page_id"]:
                    neighbor = edge["dst_page_id"]
                elif seed["page_id"] == edge["dst_page_id"]:
                    neighbor = edge["src_page_id"]
                else:
                    continue
                row = wiki_by_page.get(neighbor)
                if row is None:
                    if not any(item["page_id"] == neighbor for item in chunks.values()):
                        direct_links.add(neighbor)
                    continue
                direct_links.add(neighbor)
                value = seed["score"] * 0.72
                key = row["chunk_id"]
                kept = key in candidates or expansions < max(50, query.top_k * 6)
                if kept and (key not in candidates or candidates[key]["score"] < value):
                    if key not in candidates:
                        expansions += 1
                    candidates[key] = {**row, "score": value, "reason": f"1-hop {edge['edge_type']} from {seed['page_id']}"}
                graph_details.append(_detail(row, value, f"1-hop {edge['edge_type']} from {seed['page_id']}", kept))
        response.trace.append(_trace("graph_expand", start, inputs, graph_details, outputs=len(candidates), max_hops=1, expansions=expansions))

        start = time.perf_counter()
        ranked_all = sorted(candidates.values(), key=lambda row: (-row["score"], row["chunk_id"]))
        ranked = ranked_all[:candidate_limit]
        rerank_state, rerank_reason = "skipped", "Reranker model not configured"
        rerank_details = []
        if self.reranker_client.is_configured and ranked:
            try:
                result = await invoke(self.reranker_client, "rerank", query.query, [row["title"] + "\n" + row["raw_text"] for row in ranked])
                if result is None:
                    raise ValueError("Reranker unavailable")
                normalized = []
                seen = set()
                for index, value in result:
                    value = float(value)
                    if index in seen or not isinstance(index, int) or not 0 <= index < len(ranked) or not math.isfinite(value):
                        raise ValueError("Invalid reranker result")
                    seen.add(index)
                    normalized.append((index, min(1.0, max(0.0, value))))
                if not normalized:
                    raise ValueError("Empty reranker result")
                for index, value in normalized:
                    ranked[index]["score"] = value
                    ranked[index]["reason"] = "Reranker relevance"
                rerank_state, rerank_reason = "ok", "Reranker relevance; omitted rows keep local scores"
            except Exception:
                rerank_state, rerank_reason = "degraded", "Reranker unavailable or invalid response"
                response.warnings.append(rerank_reason)
        rerank_details = [_detail(row, row["score"], rerank_reason) for row in ranked]
        rerank_details.extend(_detail(row, row["score"], "rerank_candidate_limit", False) for row in ranked_all[candidate_limit:])
        response.trace.append(_trace("rerank", start, len(ranked_all), rerank_details, state=rerank_state, reason=rerank_reason))

        start = time.perf_counter()
        penalties = {}
        for row in ranked:
            factor, reasons = 1.0, []
            if row["source"] == "recent":
                try:
                    age = max(0, (date.today() - date.fromisoformat(row["entry_date"])).days)
                except ValueError:
                    age = 0
                factor *= max(0.35, 2 ** (-age / 30))
                reasons.append("recent 30-day half-life, floor 0.35")
            elif row["source"] == "wiki":
                reasons.append("wiki: zero time decay")
            metadata = json.loads(row["meta_json"])
            if row["status"] == "superseded" or metadata.get("overturned"):
                penalties[row["page_id"]] = max(penalties.get(row["page_id"], 0), row["score"])
                factor *= 0.65
                reasons.append("superseded/Overturned ×0.65")
            elif row["status"] in {"archived", "draft"}:
                factor *= 0.85
                reasons.append(f"{row['status']} ×0.85")
            row["base_score"] = row["score"]
            row["score"] *= factor
            row["adjustment_factor"] = factor
            row["reason"] = "; ".join(reasons) or "No relevance adjustment"
        for edge in edges:
            if edge["edge_type"] == "supersedes" and edge["dst_page_id"] in penalties:
                for row in ranked:
                    if row["page_id"] == edge["src_page_id"]:
                        row["score"] = max(row["score"], min(1.0, penalties[edge["dst_page_id"]] * 1.05))
                        row["reason"] += f"; replacement for {edge['dst_page_id']} promoted"
        response.trace.append(_trace("whitebox_score", start, len(ranked), [_detail(row, row["score"], row["reason"], base_score=row["base_score"], factor=row["adjustment_factor"]) for row in ranked]))

        start = time.perf_counter()
        ranked.sort(key=lambda row: (-row["score"], row["page_id"], row["chunk_order"]))
        peak = ranked[0]["score"] if ranked else 0
        activity_slots = math.floor(query.top_k * cfg.max_activities_ratio)
        used_activity = 0
        selected_pages = set()
        gate_details = []
        for row in ranked:
            reason = "kept"
            if row["score"] <= 0:
                reason = "no_positive_evidence"
            elif row["score"] < cfg.min_score:
                reason = "below_min_score"
            elif row["score"] < peak * cfg.relative_cutoff:
                reason = "below_relative_cutoff"
            elif row["source"] == "wiki" and row["page_id"] in selected_pages:
                reason = "duplicate_page"
            elif row["source"] == "recent" and used_activity >= activity_slots:
                reason = "activity_slots_exhausted"
            elif len(response.hits) >= query.top_k:
                reason = "top_k_limit"
            kept = reason == "kept"
            gate_details.append(_detail(row, row["score"], reason, kept))
            if kept:
                selected_pages.add(row["page_id"])
                used_activity += row["source"] == "recent"
                response.hits.append(RecallHit(page_id=row["page_id"], title=row["title"], content=row["raw_text"], score=row["score"],
                    source=row["source"], section=row["heading"], file_path=str(self.vault_path / row["rel_path"]),
                    metadata={field: row[field] for field in ("chunk_id", "short_hash", "type", "status", "workstream", "entry_date")}))
        response.links = sorted(direct_links - selected_pages)
        response.trace.append(_trace("gate", start, len(ranked), gate_details, activity_slots=activity_slots,
                                     min_score=cfg.min_score, relative_cutoff=cfg.relative_cutoff))
        self.indexer.record_usage(hit.page_id for hit in response.hits if hit.source == "wiki")
        return response

    arecall_query = async_recall_query

    def _read_text(self, relative: str) -> str:
        path = _safe_path(self.vault_path, relative)
        return _lf(path.read_text(encoding="utf-8-sig")) if path.exists() else ""

    def recall_page(self, page_id: str) -> dict:
        self.indexer.sync_incremental()
        page = read_page(self.vault_path, page_id)
        edges = self.indexer.edges()
        reverse = lambda kind: sorted({edge["src_page_id"] for edge in edges if edge["dst_page_id"] == page_id and edge["edge_type"] == kind})
        self.indexer.record_usage([page_id])
        return dict(page=page, sections=page.sections, related=page.related, supersedes=page.supersedes,
                    superseded_by=reverse("supersedes"), wikilinks=page.wikilinks, backlinks=reverse("wikilink"),
                    related_by=reverse("related"), snapshot_count=len(list_snapshots(self.vault_path, page_id)))

    def recall_persona(self, domain: str = "", workstream: str = "") -> list[PersonaRule]:
        rules = []
        requested = {value for value in (domain, workstream, f"domain/{domain}" if domain else "", f"workstream/{workstream}" if workstream else "", f"workstreams/{workstream}" if workstream else "") if value}
        for section in parse_sections(self._read_text("persona.md")):
            for line, outside in _markdown_lines(section.content + "\n"):
                if not outside:
                    continue
                match = _RULE.match(line.rstrip("\n"))
                if match:
                    identity, scope, status, content = match.groups()
                    if status != "active":
                        continue
                elif re.match(r"^\s*-\s+\S", line):
                    content = re.sub(r"^\s*-\s+", "", line).strip()
                    marker = re.search(r"<!-- scope:([\w./-]+) -->", content)
                    scope = marker[1] if marker else "global"
                    if marker:
                        content = content.replace(marker[0], "").strip()
                    identity = _digest(section.heading + "\0" + content)[:12]
                else:
                    continue
                if scope == "global" or any(value == scope or value.startswith(scope + "/") for value in requested):
                    rules.append(PersonaRule(id=identity, content=content, section=section.heading, scope=scope))
        return rules

    def recall_workstream_brief(self, workstream: str) -> dict:
        self.indexer.sync_incremental()
        documents = [row for row in self.indexer.all_documents() if row["source"] == "wiki" and row["workstream"] == workstream]
        usage = {row["page_id"]: row["recall_count"] for row in self.indexer.get_stats()["usage_stats"]}
        grouped = {item.value: [] for item in PageType}
        for row in documents:
            grouped[row["type"]].append(dict(page_id=row["page_id"], title=row["title"], status=row["status"], updated=row["updated"], recall_count=usage.get(row["page_id"], 0)))
        for pages in grouped.values():
            pages.sort(key=lambda row: (-row["recall_count"], row["page_id"]))
        sections = parse_sections(self._read_text("workstreams.md"))
        background = "\n\n".join(("## " + section.heading + "\n" if section.heading else "") + section.content for section in sections if section.heading == workstream or (workstream and workstream in section.content))
        wiki_ids = {row["page_id"] for row in documents}
        chunks = self.indexer.all_chunks()
        leftovers = [dict(page_id=row["page_id"], content=row["raw_text"], short_hash=row["short_hash"]) for row in chunks if row["page_id"] in wiki_ids and row["type"] == "project" and row["heading"].casefold() == "leftovers" and _actionable(row["raw_text"])]
        cutoff = (date.today() - timedelta(days=13)).isoformat()
        today = date.today().isoformat()
        activities = [dict(page_id=row["page_id"], date=row["entry_date"], content=row["raw_text"], short_hash=row["short_hash"], workstream=row["workstream"]) for row in chunks if row["source"] == "recent" and row["workstream"] == workstream and cutoff <= row["entry_date"] <= today and re.fullmatch(r"\d{4}-\d{2}-\d{2}", row["heading"])]
        activities.sort(key=lambda row: (row["date"], row["page_id"]), reverse=True)
        months = {row["date"][:7] for row in activities}
        summaries = [dict(page_id=row["page_id"], month=Path(row["rel_path"]).stem, content=row["raw_text"]) for row in chunks if row["source"] == "recent" and row["heading"].casefold() == "summary" and (row["workstream"] == workstream or (not row["workstream"] and Path(row["rel_path"]).stem in months))]
        return dict(workstream=workstream, background=background, persona=self.recall_persona(workstream=workstream),
                    pages_by_type=grouped, leftovers=leftovers, activities=activities, monthly_summaries=summaries)

    def build_consolidation_report(self) -> ConsolidationReport:
        # Capture drift before synchronization repairs the disposable index.
        indexed = {row["rel_path"]: row for row in self.indexer.all_documents()}
        files = self.indexer.scan_files()
        disk = {path.relative_to(self.vault_path).as_posix(): path for path in files}
        drift = set(indexed) ^ set(disk)
        for relative in indexed.keys() & disk.keys():
            try:
                changed = _digest(_lf(disk[relative].read_text(encoding="utf-8-sig"))) != indexed[relative]["content_hash"]
            except (OSError, UnicodeError):
                changed = True
            if changed:
                drift.add(relative)
        report = ConsolidationReport(scanned_count=len(files))
        if drift:
            report.auto_fixable.append(dict(action="sync_index", paths=sorted(drift), reason="Index differs from Markdown"))
            # Hash drift can occur even if an editor preserves mtime and size.
            self.indexer.reindex()
        sync = self.indexer.sync_incremental()
        for error in sync["errors"]:
            report.auto_fixable.append(dict(action="repair_format", path=error["path"], reason=error["reason"]))
        documents = self.indexer.all_documents()
        chunks = self.indexer.all_chunks()
        report.scanned_count = len(files)
        for path in files:
            try:
                raw = path.read_bytes()
                text = _lf(raw.decode("utf-8-sig"))
            except (OSError, UnicodeError):
                report.auto_fixable.append(dict(action="repair_format", path=path.relative_to(self.vault_path).as_posix(), reason="File is unreadable or not UTF-8"))
                continue
            if raw.startswith(b"\xef\xbb\xbf") or b"\r" in raw:
                report.auto_fixable.append(dict(action="normalize_utf8_lf", path=path.relative_to(self.vault_path).as_posix(), reason="BOM or CR line endings"))
            if re.search(r"^dates:\s*", text, re.M):
                report.auto_fixable.append(dict(action="flatten_dates", path=path.relative_to(self.vault_path).as_posix(), reason="Legacy dates frontmatter"))
            if path.parent.name == "recent":
                sections = parse_sections(text)
                summary = next((section for section in sections if section.heading.casefold() == "summary" and section.content.strip()), None)
                relative = path.relative_to(self.vault_path).as_posix()
                if summary is None:
                    report.auto_fixable.append(dict(action="add_monthly_summary", path=relative, reason="Monthly Summary is missing or empty"))
                weeks = set()
                for section in sections:
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", section.heading):
                        try:
                            year, week, _ = date.fromisoformat(section.heading).isocalendar()
                        except ValueError:
                            continue  # The index sync already reported this format error.
                        weeks.add(f"{year}-W{week:02}")
                for week in sorted(weeks):
                    visible = "".join(line for line, outside in _markdown_lines(text) if outside)
                    weekly = re.search(rf"^#{{2,4}}[ \t]+(?:Week[ \t]+)?{re.escape(week)}(?:[ \t]+Summary)?[ \t]*\n(.*?)(?=^#{{1,4}}[ \t]+|\Z)", visible, re.M | re.I | re.S)
                    if weekly is None or not weekly[1].strip():
                        report.auto_fixable.append(dict(action="add_weekly_summary", path=relative, week=week, reason="Weekly Summary heading is missing"))
        expected = ["# RecallVault", ""]
        for page_type in PageType:
            expected.extend([f"## {page_type}s", ""])
            expected.extend(f"- [[{row['page_id']}|{row['title']}]]" for row in documents if row["source"] == "wiki" and row["type"] == page_type)
            expected.append("")
        if self._read_text("INDEX.md").strip() != "\n".join(expected).strip():
            report.auto_fixable.append(dict(action="refresh_index_md", path="INDEX.md", reason="INDEX.md differs from wiki pages"))
        for row in documents:
            if row["source"] == "inbox":
                report.proposals.append(ConsolidationProposal(action="compile_inbox", page_id=row["page_id"], title=row["title"], source_paths=[row["rel_path"]], rationale="Pending inbox item requires review and compilation"))
        page_texts: dict[str, str] = {}
        for row in chunks:
            if row["source"] != "wiki":
                continue
            page_texts[row["page_id"]] = page_texts.get(row["page_id"], "") + "\n" + row["raw_text"]
            if row["heading"].casefold() == "leftovers" and _actionable(row["raw_text"]):
                report.proposals.append(ConsolidationProposal(action="resolve_leftovers", page_id=row["page_id"], title=row["title"], rationale=row["raw_text"], source_paths=[row["rel_path"]]))
            if row["type"] == "incident" and row["heading"].casefold() in {"lesson", "lessons"} and _actionable(row["raw_text"]):
                report.proposals.append(ConsolidationProposal(action="extract_lesson", page_id=row["page_id"], title=row["title"], rationale=row["raw_text"], source_paths=[row["rel_path"]]))
        pages = sorted(page_texts)
        tokens = {page_id: set(tokenize_for_index(page_texts[page_id]).split()) for page_id in pages}
        for i, left in enumerate(pages):
            for right in pages[i + 1:]:
                union = tokens[left] | tokens[right]
                similarity = len(tokens[left] & tokens[right]) / len(union) if union else 0
                if similarity >= 0.78 and len(tokens[left] & tokens[right]) >= 4:
                    report.proposals.append(ConsolidationProposal(action="review_duplicate", page_id=left, source_paths=["wiki/" + left + ".md", "wiki/" + right + ".md"], rationale=f"Possible duplicate of {right}; token overlap {similarity:.2f}"))
        seen_candidates: dict[str, str] = {}
        for section in parse_sections(self._read_text("candidates.md")):
            for line, outside in _markdown_lines(section.content + "\n"):
                match = _RULE.match(line.rstrip("\n")) if outside else None
                if not match or match[3] != "candidate":
                    continue
                identity, scope, _, content = match.groups()
                normalized = scope + "\0" + re.sub(r"\s+", " ", content.strip()).casefold()
                if normalized in seen_candidates:
                    report.auto_fixable.append(dict(action="deduplicate_candidate", ids=[seen_candidates[normalized], identity], path="candidates.md", reason="Duplicate pending candidate"))
                else:
                    seen_candidates[normalized] = identity
                    report.proposals.append(ConsolidationProposal(id=identity, action="review_candidate", title=content, rationale=f"Review proposed persona rule in scope {scope}", source_paths=["candidates.md"]))
        if report.auto_fixable:
            report.reasons.append(f"{len(report.auto_fixable)} mechanical maintenance items")
        if report.proposals:
            report.reasons.append(f"{len(report.proposals)} knowledge proposals require review")
        inbox_count = sum(row["source"] == "inbox" for row in documents)
        if inbox_count >= self.config.consolidation.remind_inbox_count and inbox_count:
            report.reasons.append("Inbox count reached reminder threshold")
        cutoff = (date.today() - timedelta(days=self.config.consolidation.remind_after_days)).isoformat()
        if any(row["source"] == "inbox" and row["created"] and row["created"][:10] <= cutoff for row in documents):
            report.reasons.append("Pending inbox age reached reminder threshold")
        report.needs_consolidation = bool(report.auto_fixable or report.proposals)
        return report


def _actionable(text: str) -> bool:
    return any(line.strip().casefold() not in {"", "-", "none", "n/a", "无", "暂无", "无。", "暂无。"}
               and not re.match(r"^\s*-\s+\[[xX]\]\s", line) for line in text.splitlines())


def recall_query(vault_path: str | Path, query: SearchQuery | str, **kwargs) -> RecallResponse:
    return SearchEngine(vault_path, **kwargs).recall_query(query)


def recall_page(vault_path: str | Path, page_id: str, **kwargs) -> dict:
    return SearchEngine(vault_path, **kwargs).recall_page(page_id)


def recall_workstream_brief(vault_path: str | Path, workstream: str, **kwargs) -> dict:
    return SearchEngine(vault_path, **kwargs).recall_workstream_brief(workstream)


def recall_persona(vault_path: str | Path, domain: str = "", workstream: str = "", **kwargs) -> list[PersonaRule]:
    return SearchEngine(vault_path, **kwargs).recall_persona(domain, workstream)


def build_consolidation_report(vault_path: str | Path, **kwargs) -> ConsolidationReport:
    return SearchEngine(vault_path, **kwargs).build_consolidation_report()
