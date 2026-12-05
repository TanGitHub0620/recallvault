"""UTF-8 Markdown storage, safe merges and local undo history.

Public mutation functions acquire the vault lock themselves. Configuration is
always supplied by the caller; this module never loads a real user's vault.
"""

from __future__ import annotations

from datetime import date, datetime
import hashlib
from pathlib import Path
import re
import socket
import tempfile
import os
from typing import Any
import uuid

import yaml

from .locking import VaultLock
from .models import ActivityEntry, InboxItem, PageDocument, PageStatus, PageType, PersonaRule, SectionChunk, WritePageMode
from .security import PLURAL_TYPES, assert_no_secrets, resolve_safe_wiki_path, validate_page_id


def _lf(text: str) -> str:
    return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def short_hash(text: str) -> str:
    return hashlib.sha256(_lf(text).strip().encode("utf-8")).hexdigest()[:6]


def _safe_path(vault_path: str | Path, relative: str | Path) -> Path:
    root = Path(vault_path).resolve()
    path = (root / relative).resolve()
    if path == root or not path.is_relative_to(root):
        raise ValueError("Path escapes the vault")
    return path


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as stream:
            temporary = stream.name
            stream.write(_lf(text))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def _markdown_lines(text: str):
    """Yield (line, outside_fence), respecting matching fence lengths/types."""
    fence_char = ""
    fence_length = 0
    for line in text.splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line.rstrip("\n"))
        if fence_char:
            yield line, False
            if marker and marker[1][0] == fence_char and len(marker[1]) >= fence_length and not marker[2].strip():
                fence_char = ""
        elif marker and not (marker[1][0] == "`" and "`" in marker[2]):
            fence_char, fence_length = marker[1][0], len(marker[1])
            yield line, False
        else:
            yield line, True


def _heading(line: str) -> str | None:
    match = re.match(r"^ {0,3}##(?:[ \t]+(.*?)|[ \t]*)$", line.rstrip("\n"))
    if not match:
        return None
    return re.sub(r"[ \t]+#+[ \t]*$", "", match[1] or "").strip()


def parse_sections(body: str) -> list[SectionChunk]:
    chunks: list[SectionChunk] = []
    heading = ""
    lines: list[str] = []

    def flush() -> None:
        content = "".join(lines).strip("\n")
        if content or heading:
            chunks.append(SectionChunk(heading=heading, content=content, short_hash=short_hash(content)))

    for line, outside in _markdown_lines(_lf(body)):
        found = _heading(line) if outside else None
        if found is not None:
            flush()
            heading, lines = found, []
        else:
            lines.append(line)
    flush()
    return chunks


def _link_id(value: str) -> str:
    value = str(value).strip()
    if value.startswith("[[") and value.endswith("]]"):
        value = value[2:-2]
    return value.split("|", 1)[0].split("#", 1)[0].strip()


def _date_string(value: Any) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value) if value is not None else ""


def parse_page(text: str, page_id: str = "concepts/untitled", file_path: str | Path = "") -> PageDocument:
    text = _lf(text)
    metadata: dict[str, Any] = {}
    body = text
    if text.startswith("---\n"):
        match = re.search(r"^---\s*$", text[4:], re.M)
        if match:
            loaded = yaml.safe_load(text[4:4 + match.start()])
            if loaded is not None and not isinstance(loaded, dict):
                raise ValueError("Frontmatter must be a mapping")
            metadata = loaded or {}
            body = text[4 + match.end():].lstrip("\n")
    page_id = validate_page_id(metadata.get("page_id") or metadata.get("id") or page_id)
    inferred = page_id.split("/", 1)[0][:-1]
    validate_page_id(page_id, metadata.get("type", inferred))
    visible = "".join(line for line, outside in _markdown_lines(body) if outside)
    title_match = re.search(r"^ {0,3}#\s+(.+?)\s*$", visible, re.M)
    dates = metadata.get("dates") or {}
    if not isinstance(dates, dict):
        dates = {}
    links = list(dict.fromkeys(_link_id(value) for value in re.findall(r"\[\[([^\]\n]+)\]\]", visible)))
    fields = {}
    for name in ("aliases", "tags", "related", "supersedes", "source_paths"):
        value = metadata.get(name) or []
        if isinstance(value, str):
            value = [value]
        fields[name] = [_link_id(item) if name in {"related", "supersedes"} else str(item) for item in value]
    return PageDocument(
        page_id=page_id,
        workstream=metadata.get("workstream") or "",
        title=str(metadata.get("title") or (title_match[1] if title_match else page_id.split("/")[1])),
        type=metadata.get("type", inferred), status=metadata.get("status", "active"),
        created=_date_string(metadata.get("created", dates.get("first", ""))),
        updated=_date_string(metadata.get("updated", dates.get("last", ""))),
        sections=parse_sections(body), content=body,
        wikilinks=links, content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        file_path=str(file_path), **fields,
    )


def read_page(vault_path: str | Path, page_id: str) -> PageDocument:
    path = resolve_safe_wiki_path(vault_path, page_id)
    doc = parse_page(path.read_text(encoding="utf-8-sig"), page_id, path)
    if doc.page_id != page_id:
        raise ValueError("Frontmatter page_id differs from its path")
    return doc


def _render_frontmatter(metadata: dict[str, Any], body: str) -> str:
    return "---\n" + yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False).strip() + "\n---\n\n" + _lf(body).strip("\n") + "\n"


def _render_page(doc: PageDocument) -> str:
    metadata = doc.model_dump(mode="json", include={"page_id", "title", "type", "status", "created", "updated", "aliases", "tags", "related", "supersedes", "source_paths"})
    if doc.workstream:
        metadata["workstream"] = doc.workstream
    for field in ("related", "supersedes"):
        metadata[field] = [f"[[{_link_id(value)}]]" for value in metadata[field]]
    parts = []
    has_title = False
    for chunk in doc.sections:
        content = _lf(chunk.content)
        if not chunk.heading:
            lines = []
            for line, outside in _markdown_lines(content):
                if not has_title and outside and re.match(r"^ {0,3}#\s+", line):
                    line = f"# {doc.title}\n"
                    has_title = True
                lines.append(line)
            content = "".join(lines).rstrip("\n")
        parts.append((f"## {chunk.heading}\n\n" if chunk.heading else "") + content)
    if not has_title:
        parts.insert(0, f"# {doc.title}")
    return _render_frontmatter(metadata, "\n\n".join(parts))


def _history_target(vault_path: str | Path, target: str | Path) -> Path:
    target = str(target).replace("\\", "/")
    if target in {"persona.md", "workstreams.md"}:
        return _safe_path(vault_path, target)
    if target.startswith("wiki/"):
        target = target[5:]
    if target.endswith(".md"):
        target = target[:-3]
    return resolve_safe_wiki_path(vault_path, target)


def _snapshot(vault_path: str | Path, path: Path) -> Path | None:
    if not path.exists():
        return None
    relative = path.relative_to(Path(vault_path).resolve())
    directory = _safe_path(vault_path, Path(".cache/history") / relative)
    snapshot = directory / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".md")
    _atomic_write(snapshot, path.read_text(encoding="utf-8-sig"))
    for old in sorted(directory.glob("*.md"), reverse=True)[20:]:
        old.unlink()
    return snapshot


def list_snapshots(vault_path: str | Path, page_id: str | Path) -> list[Path]:
    path = _history_target(vault_path, page_id)
    relative = path.relative_to(Path(vault_path).resolve())
    directory = _safe_path(vault_path, Path(".cache/history") / relative)
    return sorted(directory.glob("*.md"), reverse=True) if directory.exists() else []


def rollback_page(vault_path: str | Path, page_id: str, snapshot: str | Path, *, confirm_no_secret: bool = False) -> Path:
    with VaultLock(vault_path):
        target = _history_target(vault_path, page_id)
        candidates = list_snapshots(vault_path, page_id)
        selected = next((item for item in candidates if str(item) == str(snapshot) or item.name == str(snapshot)), None)
        if selected is None or selected.is_symlink():
            raise ValueError("Snapshot does not belong to this file")
        text = selected.read_text(encoding="utf-8-sig")
        assert_no_secrets(text, confirm_no_secret)
        if target.is_relative_to((Path(vault_path) / "wiki").resolve()):
            doc = parse_page(text, str(target.relative_to((Path(vault_path) / "wiki").resolve()).with_suffix("")).replace("\\", "/"))
            _check_supersedes(vault_path, doc.page_id, doc.supersedes)
        _snapshot(vault_path, target)
        _atomic_write(target, text)
        refresh_index_md(vault_path)
        return target


def init_vault(vault_path: str | Path) -> Path:
    root = Path(vault_path).resolve()
    with VaultLock(root):
        for directory in ("recent", "_inbox", "_inbox/_archive", "_templates", ".cache", *(f"wiki/{plural}" for plural in PLURAL_TYPES.values())):
            _safe_path(root, directory).mkdir(parents=True, exist_ok=True)
        initial = {
            ".gitignore": ".cache/\n*.tmp\n",
            "INDEX.md": "# RecallVault\n\n## Pages\n",
            "persona.md": "# Persona\n\n## Preferences\n\n## Principles\n\n## Constraints\n",
            "candidates.md": "# Persona candidates\n\n## Candidates\n",
            "workstreams.md": "# Workstreams\n\n## Active\n\n## Paused\n\n## Completed\n",
        }
        for page_type in PageType:
            example = PageDocument(page_id=f"{PLURAL_TYPES[page_type]}/example", title=f"New {page_type}", type=page_type, sections=[SectionChunk(heading="Summary"), SectionChunk(heading="Details"), SectionChunk(heading="References")])
            initial[f"_templates/{page_type}.md"] = _render_page(example)
        usage = PageDocument(page_id="playbooks/recall-vault-usage", title="RecallVault 使用手册", type=PageType.playbook, created=date.today().isoformat(), updated=date.today().isoformat(), sections=[
            SectionChunk(heading="记录知识", content="在 wiki 中按项目、手册、事件、决策、概念分类保存知识。使用 [[playbooks/recall-vault-usage]] 引用页面。"),
            SectionChunk(heading="日常使用", content="recent 保存活动记录，_inbox 暂存待整理信息，persona.md 保存已确认的偏好。不要写入凭据。"),
            SectionChunk(heading="恢复版本", content="写入前自动保存最近 20 份本地快照。使用 list_snapshots 与 rollback_page 查看和恢复。"),
        ])
        initial["wiki/playbooks/recall-vault-usage.md"] = _render_page(usage)
        for relative, text in initial.items():
            path = _safe_path(root, relative)
            if not path.exists():
                _atomic_write(path, text)
        # Preserve an existing, possibly hand-maintained index on repeated init.
        if _safe_path(root, "INDEX.md").read_text(encoding="utf-8-sig") == initial["INDEX.md"]:
            refresh_index_md(root)
    return root


def _all_pages(vault_path: str | Path) -> list[PageDocument]:
    root = (Path(vault_path) / "wiki").resolve()
    pages = []
    if root.exists():
        for path in sorted(root.glob("*/*.md")):
            page_id = path.relative_to(root).with_suffix("").as_posix()
            # Validate both the path and frontmatter identity; a page cannot impersonate another.
            safe = resolve_safe_wiki_path(vault_path, page_id)
            doc = parse_page(safe.read_text(encoding="utf-8-sig"), page_id, safe)
            if doc.page_id != page_id:
                raise ValueError("Frontmatter page_id differs from its path")
            pages.append(doc)
    return pages


def _check_supersedes(vault_path: str | Path, page_id: str, supersedes: list[str]) -> None:
    graph = {doc.page_id: doc.supersedes for doc in _all_pages(vault_path)}
    graph[page_id] = supersedes
    _validate_supersedes_graph(graph, [page_id])


def _validate_supersedes_graph(graph: dict[str, list[str]], roots: list[str] | None = None) -> None:
    """Iterative DFS also supports long chains without Python recursion limits."""
    active: set[str] = set()
    visited: set[str] = set()
    for root in roots if roots is not None else graph:
        stack = [(root, False)]
        while stack:
            node, leaving = stack.pop()
            if leaving:
                active.remove(node)
                visited.add(node)
            elif node in active:
                raise ValueError("supersedes would create a cycle")
            elif node not in visited:
                active.add(node)
                stack.append((node, True))
                stack.extend((next_node, False) for next_node in graph.get(node, []))


def _coerce_sections(sections: list[SectionChunk | dict[str, Any]] | dict[str, str] | None) -> list[SectionChunk]:
    if isinstance(sections, dict):
        chunks = [SectionChunk(heading=heading, content=_lf(content)) for heading, content in sections.items()]
    else:
        chunks = [item.model_copy(deep=True) if isinstance(item, SectionChunk) else SectionChunk.model_validate(item) for item in sections or []]
    if any("\n" in chunk.heading or "\r" in chunk.heading for chunk in chunks):
        raise ValueError("Section headings must be single-line text")
    return chunks


def write_page(
    vault_path: str | Path, page_id: str | PageDocument, *, title: str | None = None,
    type: PageType | str | None = None, status: PageStatus | str | None = None,
    sections: list[SectionChunk | dict[str, Any]] | dict[str, str] | None = None,
    content: str | None = None, aliases: list[str] | None = None, tags: list[str] | None = None,
    related: list[str] | None = None, supersedes: list[str] | None = None,
    source_paths: list[str] | None = None, mode: WritePageMode | str = WritePageMode.upsert_sections,
    workstream: str | None = None,
    confirm_no_secret: bool = False,
) -> PageDocument:
    supplied = page_id if isinstance(page_id, PageDocument) else None
    page_id = supplied.page_id if supplied else page_id
    validate_page_id(page_id, type or (supplied.type if supplied else None))
    mode = WritePageMode(mode)
    with VaultLock(vault_path):
        path = resolve_safe_wiki_path(vault_path, page_id)
        exists = path.exists()
        if mode == WritePageMode.create and exists:
            raise FileExistsError("Page already exists")
        previous = read_page(vault_path, page_id) if exists else None
        doc = previous.model_copy(deep=True) if previous else PageDocument(page_id=page_id, title=page_id.split("/")[1], type=page_id.split("/")[0][:-1])
        if not previous and not supplied and title is None and content is not None:
            visible = "".join(line for line, outside in _markdown_lines(_lf(content)) if outside)
            found = re.search(r"^ {0,3}#\s+(.+?)\s*$", visible, re.M)
            if found:
                doc.title = found[1]
        if supplied:
            for field in ("title", "status", "aliases", "tags", "related", "supersedes", "source_paths", "workstream"):
                setattr(doc, field, getattr(supplied, field))
            if sections is None and content is None:
                sections = supplied.sections
                if not sections and supplied.content:
                    content = supplied.content
        values = dict(title=title, status=status, aliases=aliases, tags=tags, related=related, supersedes=supersedes, source_paths=source_paths, workstream=workstream)
        for field, value in values.items():
            if value is not None:
                if field == "status":
                    value = PageStatus(value)
                setattr(doc, field, value)
        if "\n" in doc.title or "\r" in doc.title or not doc.title.strip():
            raise ValueError("Page title must be non-empty single-line text")
        for field in ("related", "supersedes"):
            setattr(doc, field, list(dict.fromkeys(validate_page_id(_link_id(item)) for item in getattr(doc, field))))
        incoming = parse_sections(content) if content is not None else _coerce_sections(sections)
        if mode in {WritePageMode.create, WritePageMode.overwrite} or not previous:
            doc.sections = incoming
        elif mode == WritePageMode.append_section:
            if not incoming or any(not item.heading for item in incoming):
                raise ValueError("append_section requires named sections")
            doc.sections.extend(incoming)
        else:
            for item in incoming:
                position = next((i for i, current in enumerate(doc.sections) if current.heading == item.heading), None)
                if position is None:
                    doc.sections.append(item)
                else:
                    doc.sections[position] = item
        doc.created = (previous.created if previous else (supplied.created if supplied else "")) or date.today().isoformat()
        doc.updated = date.today().isoformat()
        doc = PageDocument.model_validate(doc.model_dump())
        rendered = _render_page(doc)
        assert_no_secrets(rendered, confirm_no_secret)
        _check_supersedes(vault_path, page_id, doc.supersedes)
        if previous:
            _snapshot(vault_path, path)
        _atomic_write(path, rendered)
        refresh_index_md(vault_path)
        return read_page(vault_path, page_id)


def refresh_index_md(vault_path: str | Path) -> Path:
    with VaultLock(vault_path):
        lines = ["# RecallVault", ""]
        pages = _all_pages(vault_path)
        for page_type in PageType:
            lines.extend([f"## {PLURAL_TYPES[page_type]}", ""])
            lines.extend(f"- [[{doc.page_id}|{doc.title.replace(chr(10), ' ')}]]" for doc in pages if doc.type == page_type)
            lines.append("")
        path = _safe_path(vault_path, "INDEX.md")
        _atomic_write(path, "\n".join(lines))
        return path


def write_recent(vault_path: str | Path, content: str | ActivityEntry, *, entry_date: str | date | None = None, replaces_hash: str | None = None, confirm_no_secret: bool = False, workstream: str | None = None) -> ActivityEntry:
    if isinstance(content, ActivityEntry):
        workstream = content.workstream if workstream is None else workstream
        entry_date = entry_date or content.date or None
        replaces_hash = replaces_hash or content.replaces_hash
        content = content.content
    content = _lf(content).strip()
    if not content or re.search(r"<!--\s*on\b", content, re.I):
        raise ValueError("Activity must be non-empty and cannot contain activity markers")
    if any(_heading(line) is not None for line, outside in _markdown_lines(content) if outside):
        raise ValueError("Activity cannot contain level-two headings")
    assert_no_secrets(content, confirm_no_secret)
    day = date.fromisoformat(str(entry_date or date.today())).isoformat()
    hostname = re.sub(r"[^\w.-]", "_", socket.gethostname())
    digest = short_hash(content)
    if workstream and (any(c in workstream for c in "\r\n<>") or "--" in workstream):
        raise ValueError("Invalid activity workstream marker")
    assert_no_secrets(workstream or "", confirm_no_secret)

    def render_block() -> str:
        prefix = f"<!-- workstream: {workstream} -->\n" if workstream else ""
        return prefix + f"{content}\n<!-- on {hostname} | hash:{digest} -->\n"

    block = render_block()
    with VaultLock(vault_path):
        path = _safe_path(vault_path, f"recent/{day[:7]}.md")
        text = _lf(path.read_text(encoding="utf-8-sig")) if path.exists() else f"# {day[:7]}\n\n## Summary\n"
        chunks = parse_sections(text)
        section = next((chunk for chunk in chunks if chunk.heading == day), None)
        if replaces_hash:
            if not re.fullmatch(r"[a-f0-9]{6}", replaces_hash) or section is None:
                raise ValueError("Activity hash not found on the selected date")
            # Each marker terminates exactly one activity. Blank lines inside it are preserved.
            pattern = re.compile(r"(?s)(.*?)(<!-- on [^\n]+ \| hash:([a-f0-9]{6}) -->)(?:\n|$)")
            matches = list(pattern.finditer(section.content + "\n"))
            selected = [match for match in matches if match[3] == replaces_hash]
            if len(selected) != 1:
                raise ValueError("Activity hash is missing or ambiguous")
            match = selected[0]
            if workstream is None:
                previous_stream = re.search(r"<!-- workstream: (.*?) -->", match[1])
                workstream = previous_stream[1] if previous_stream else ""
                block = render_block()
            section.content = section.content[:match.start()] + "\n" + block + section.content[match.end():]
        else:
            if section is None:
                section = SectionChunk(heading=day)
                position = next((i for i, chunk in enumerate(chunks) if chunk.heading == "Summary"), len(chunks))
                chunks.insert(position, section)
            section.content = section.content.rstrip() + "\n\n" + block
        result = "\n\n".join((f"## {chunk.heading}\n\n" if chunk.heading else "") + chunk.content.strip("\n") for chunk in chunks).rstrip() + "\n"
        _atomic_write(path, result)
    return ActivityEntry(content=content, date=day, hostname=hostname, short_hash=digest, replaces_hash=replaces_hash, file_path=str(path), workstream=workstream or "")


_RULE = re.compile(r"^- <!-- rule:([a-f0-9]+) scope:([\w./-]+) status:(active|candidate|rejected|promoted) --> (.*)$")


def _scope(scope: str) -> str:
    if not re.fullmatch(r"[\w./-]+", scope) or ".." in scope:
        raise ValueError("Invalid persona scope")
    return scope


def write_persona(
    vault_path: str | Path, action: str, content: str = "", *, section: str = "Preferences",
    scope: str = "global", rule_id: str | None = None, candidate_id: str | None = None,
    confirm_no_secret: bool = False,
) -> PersonaRule:
    actions = {"add_rule", "update_rule", "remove_rule", "propose_candidate", "reject_candidate", "promote_candidate"}
    if action not in actions:
        raise ValueError("Unknown persona action")
    if not section.strip() or any(ch in section for ch in "\r\n"):
        raise ValueError("Invalid persona section")
    _scope(scope)
    content = _lf(content).strip()
    if "\n" in content or "<!--" in content:
        raise ValueError("Persona rules must be single-line text without markers")
    assert_no_secrets(content, confirm_no_secret)
    if action in {"add_rule", "update_rule", "propose_candidate"} and not content:
        raise ValueError("Rule content is required")
    with VaultLock(vault_path):
        candidate = action in {"propose_candidate", "reject_candidate", "promote_candidate"}
        path = _safe_path(vault_path, "candidates.md" if candidate else "persona.md")
        chunks = parse_sections(path.read_text(encoding="utf-8-sig") if path.exists() else ("# Persona candidates\n" if candidate else "# Persona\n"))
        wanted_section = "Candidates" if candidate else section
        chunk = next((item for item in chunks if item.heading == wanted_section), None)
        if chunk is None:
            chunk = SectionChunk(heading=wanted_section)
            chunks.append(chunk)
        lines = chunk.content.splitlines()
        identity = candidate_id or rule_id
        existing = [(i, match) for i, line in enumerate(lines) if (match := _RULE.match(line)) and match[1] == identity and match[2] == scope]
        if action not in {"add_rule", "propose_candidate"} and len(existing) != 1:
            raise ValueError("Rule not found in the selected section and scope")
        state = "candidate" if candidate else "active"
        if existing:
            position, match = existing[0]
            if candidate and match[3] != "candidate":
                raise ValueError("Candidate was already resolved")
            if action != "update_rule":
                content = match[4]
            if action == "reject_candidate":
                state = "rejected"
            elif action == "promote_candidate":
                state = "promoted"
                # Validate/scan prior candidate content too, before either file changes.
                assert_no_secrets(content, confirm_no_secret)
        else:
            identity = uuid.uuid4().hex[:12]
        line = f"- <!-- rule:{identity} scope:{scope} status:{state} --> {content}"
        if action == "remove_rule":
            del lines[position]
        elif existing:
            lines[position] = line
        else:
            lines.append(line)
        chunk.content = "\n".join(lines)
        rendered = "\n\n".join((f"## {item.heading}\n\n" if item.heading else "") + item.content for item in chunks).rstrip() + "\n"
        assert_no_secrets(rendered, confirm_no_secret)
        if action == "promote_candidate":
            write_persona(vault_path, "add_rule", content, section=section, scope=scope, confirm_no_secret=confirm_no_secret)
        if not candidate:
            _snapshot(vault_path, path)
        _atomic_write(path, rendered)
        today = date.today().isoformat()
        return PersonaRule(id=identity, content=content, section=section, scope=scope, status=state, created=today, updated=today)


def write_workstreams(vault_path: str | Path, content: str, *, confirm_no_secret: bool = False) -> Path:
    """Write the workstream document with the same safety and undo guarantees."""
    assert_no_secrets(content, confirm_no_secret)
    with VaultLock(vault_path):
        path = _safe_path(vault_path, "workstreams.md")
        _snapshot(vault_path, path)
        _atomic_write(path, _lf(content).rstrip() + "\n")
        return path


def submit_inbox(vault_path: str | Path, title: str | InboxItem, content: str = "", *, tags: list[str] | None = None, source_paths: list[str] | None = None, confirm_no_secret: bool = False, source: str = "web", suggested_type: str = "") -> InboxItem:
    item = title.model_copy(deep=True) if isinstance(title, InboxItem) else InboxItem(title=title, content=content, tags=tags or [], source_paths=source_paths or [], source=source, suggested_type=suggested_type)
    slug = re.sub(r"[^\w-]+", "-", item.title.casefold()).strip("-_")[:80] or "note"
    if re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])", slug, re.I):
        slug = "note-" + slug
    with VaultLock(vault_path):
        identity = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + slug
        path = _safe_path(vault_path, f"_inbox/{identity}.md")
        counter = 1
        while path.exists():
            counter += 1
            path = _safe_path(vault_path, f"_inbox/{identity}-{counter}.md")
        item.id = path.stem
        item.created = item.updated = date.today().isoformat()
        item.file_path = str(path)
        metadata = item.model_dump(exclude={"content", "file_path"})
        text = _render_frontmatter(metadata, f"# {item.title}\n\n{item.content}")
        assert_no_secrets(text, confirm_no_secret)
        _atomic_write(path, text)
        return item
