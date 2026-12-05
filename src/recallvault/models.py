"""Shared data contracts for storage, retrieval and consolidation."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


class PageType(StrEnum):
    project = "project"
    playbook = "playbook"
    incident = "incident"
    decision = "decision"
    concept = "concept"


class PageStatus(StrEnum):
    active = "active"
    archived = "archived"
    superseded = "superseded"
    draft = "draft"


class WritePageMode(StrEnum):
    upsert_sections = "upsert_sections"
    create = "create"
    overwrite = "overwrite"
    append_section = "append_section"


class SectionChunk(BaseModel):
    heading: str = ""
    content: str = ""
    short_hash: str = ""
    level: int = 2


class PageDocument(BaseModel):
    page_id: str
    workstream: str = ""
    title: str = ""
    type: PageType = PageType.concept
    status: PageStatus = PageStatus.active
    created: str = ""
    updated: str = ""
    aliases: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    related: list[str] = Field(default_factory=list)
    supersedes: list[str] = Field(default_factory=list)
    source_paths: list[str] = Field(default_factory=list)
    wikilinks: list[str] = Field(default_factory=list)
    sections: list[SectionChunk] = Field(default_factory=list)
    content: str = ""
    content_hash: str = ""
    file_path: str = ""


class ActivityEntry(BaseModel):
    content: str
    workstream: str = ""
    date: str = ""
    hostname: str = ""
    short_hash: str = ""
    replaces_hash: str | None = None
    tags: list[str] = Field(default_factory=list)
    related: list[str] = Field(default_factory=list)
    file_path: str = ""


class WorkstreamItem(BaseModel):
    id: str
    title: str
    status: str = "active"
    scope: str = "global"
    content: str = ""
    related: list[str] = Field(default_factory=list)
    updated: str = ""


class PersonaRule(BaseModel):
    id: str = ""
    content: str
    section: str = "Preferences"
    scope: str = "global"
    status: Literal["active", "candidate", "rejected", "promoted"] = "active"
    created: str = ""
    updated: str = ""


class InboxItem(BaseModel):
    id: str = ""
    title: str
    source: str = "web"
    suggested_type: str = ""
    content: str
    type: str = "note"
    status: str = "pending"
    created: str = ""
    updated: str = ""
    tags: list[str] = Field(default_factory=list)
    source_paths: list[str] = Field(default_factory=list)
    file_path: str = ""


class SearchQuery(BaseModel):
    query: str
    workstream: str = ""
    date_from: str = ""
    date_to: str = ""
    top_k: int = Field(default=8, ge=1)
    types: list[PageType] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    status: PageStatus | None = None
    include_activities: bool = True


class RecallTraceStage(BaseModel):
    name: str
    duration_ms: float = 0.0
    input_count: int = 0
    output_count: int = 0
    details: dict[str, Any] = Field(default_factory=dict)


class RecallHit(BaseModel):
    page_id: str = ""
    title: str = ""
    content: str = ""
    score: float = 0.0
    source: str = "wiki"
    section: str = ""
    file_path: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class RecallResponse(BaseModel):
    query: str
    links: list[str] = Field(default_factory=list)
    hits: list[RecallHit] = Field(default_factory=list)
    trace: list[RecallTraceStage] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ConsolidationProposal(BaseModel):
    id: str = ""
    action: str
    page_id: str = ""
    title: str = ""
    rationale: str = ""
    sections: list[SectionChunk] = Field(default_factory=list)
    source_paths: list[str] = Field(default_factory=list)
    status: str = "pending"


class ConsolidationReport(BaseModel):
    needs_consolidation: bool = False
    reasons: list[str] = Field(default_factory=list)
    auto_fixable: list[dict[str, Any]] = Field(default_factory=list)
    proposals: list[ConsolidationProposal] = Field(default_factory=list)
    scanned_count: int = 0
    applied_count: int = 0
    warnings: list[str] = Field(default_factory=list)
