from concurrent.futures import ThreadPoolExecutor
from datetime import date
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import zipfile

import pytest
import yaml

from recallvault.config import GitConfig
from recallvault.git_ops import GitManager, create_backup, restore_backup
from recallvault.locking import VaultLock, VaultLockTimeoutError
from recallvault.models import (ActivityEntry, ConsolidationProposal, ConsolidationReport, InboxItem,
    PageDocument, PageStatus, PageType, PersonaRule, RecallHit, RecallResponse, RecallTraceStage,
    SearchQuery, SectionChunk, WorkstreamItem)
from recallvault.security import SecretDetectedError
from recallvault.vault_fs import (init_vault, list_snapshots, parse_page, parse_sections, read_page,
    refresh_index_md, rollback_page, short_hash, submit_inbox, write_page, write_persona,
    write_recent, write_workstreams)


@pytest.fixture
def vault(tmp_path):
    return init_vault(tmp_path / "vault")


@pytest.fixture
def git_env(tmp_path, monkeypatch):
    # No test reads/writes the user's Git identity or executes user hooks.
    config = tmp_path / "git-global"
    config.write_text("[core]\n\thooksPath = " + (tmp_path / "no-hooks").as_posix() + "\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.file.allow")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "always")


def git(root, *args):
    return subprocess.run([shutil.which("git"), *args], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)


def test_init_is_complete_idempotent_and_utf8_lf(vault):
    expected = [".gitignore", "INDEX.md", "persona.md", "candidates.md", "workstreams.md", "recent", "_inbox/_archive", ".cache"]
    expected += [f"wiki/{item}s" for item in PageType]
    assert all((vault / name).exists() for name in expected)
    assert len(list((vault / "_templates").glob("*.md"))) == 5
    for path in vault.rglob("*.md"):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf") and b"\r" not in raw
        raw.decode("utf-8")
    usage = vault / "wiki/playbooks/recall-vault-usage.md"
    usage.write_text("handwritten\n", encoding="utf-8")
    persona = vault / "persona.md"
    persona.write_text("my persona\n", encoding="utf-8")
    (vault / "INDEX.md").write_text("my index\n", encoding="utf-8")
    init_vault(vault)
    assert usage.read_text(encoding="utf-8") == "handwritten\n"
    assert persona.read_text(encoding="utf-8") == "my persona\n"
    assert (vault / "INDEX.md").read_text(encoding="utf-8") == "my index\n"


@pytest.mark.parametrize("fence", ["```", "~~~", "````", "~~~~"])
def test_fenced_markdown_is_not_headings_or_wikilinks(fence):
    text = f"# 手写文档\n\n## One\n\n[[concepts/real|Real]]\n\n{fence}python\n## 注释\n[[concepts/fake]]\n```\n## still-code\n{fence}\n\n## Two\n\nnormal\n"
    # A three-backtick line closes only the three-backtick case, so use a
    # mismatched shorter/other marker for all cases.
    mismatch = "~~~" if fence == "```" else "```"
    text = text.replace("[[concepts/fake]]\n```\n", f"[[concepts/fake]]\n{mismatch}\n")
    doc = parse_page(text, "concepts/manual")
    assert doc.title == "手写文档"
    assert [chunk.heading for chunk in doc.sections] == ["", "One", "Two"]
    assert doc.wikilinks == ["concepts/real"]
    assert "## 注释" in doc.sections[1].content
    for chunk in doc.sections:
        assert chunk.short_hash == hashlib.sha256(chunk.content.strip().encode()).hexdigest()[:6]


def test_unclosed_fence_and_heading_rules():
    chunks = parse_sections("# title\n\n## visible ###\n\n~~~\n## code\n```\n## still-code\n")
    assert [chunk.heading for chunk in chunks] == ["", "visible"]
    assert "## still-code" in chunks[-1].content
    assert [chunk.heading for chunk in parse_sections("## A\n\n    ## indented\n### lower\n## B\n")] == ["A", "B"]


def test_legacy_frontmatter_dates_and_links():
    doc = parse_page('---\ntitle: old\ndates: {first: 2025-01-02, last: 2025-02-03}\nrelated: ["[[concepts/one]]"]\nsupersedes: ["[[concepts/older|Old]]"]\n---\n\n# old\n## Body\ntext\n', "concepts/legacy")
    assert (doc.created, doc.updated) == ("2025-01-02", "2025-02-03")
    assert doc.related == ["concepts/one"] and doc.supersedes == ["concepts/older"]
    flat = parse_page("---\ncreated: 2026-01-02\nupdated: 2026-02-03\ndates: {first: 2025-01-01}\n---\n# flat\n", "concepts/flat")
    assert flat.created == "2026-01-02" and flat.updated == "2026-02-03"
    with pytest.raises(ValueError, match="mapping"):
        parse_page("---\n- invalid\n---\n# wrong\n")


def test_write_modes_frontmatter_and_index(vault):
    first = write_page(vault, "projects/demo", title="演示", sections={"Intro": "first\r\nline", "Keep": "untouched"}, related=["[[concepts/missing]]"], supersedes=["[[projects/old]]"])
    assert first.type == PageType.project
    assert first.created == date.today().isoformat()
    updated = write_page(vault, "projects/demo", sections={"Intro": "changed", "New": "new"})
    assert {chunk.heading: chunk.content for chunk in updated.sections}["Keep"] == "untouched"
    assert updated.title == "演示" and updated.created == first.created
    assert updated.related == ["concepts/missing"]
    with pytest.raises(FileExistsError):
        write_page(vault, "projects/demo", mode="create", content="never")
    raw = Path(updated.file_path).read_bytes()
    assert b"\r" not in raw and not raw.startswith(b"\xef\xbb\xbf")
    frontmatter = yaml.safe_load(raw.decode().split("---\n")[1])
    assert "dates" not in frontmatter and frontmatter["created"] == first.created
    assert frontmatter["related"] == ["[[concepts/missing]]"]
    assert frontmatter["supersedes"] == ["[[projects/old]]"]
    appended = write_page(vault, "projects/demo", mode="append_section", sections={"Extra": "append"})
    assert appended.sections[-1].heading == "Extra"
    overwritten = write_page(vault, "projects/demo", mode="overwrite", sections={"Only": "one"})
    assert [item.heading for item in overwritten.sections] == ["", "Only"]
    assert overwritten.created == first.created
    assert "[[projects/demo|演示]]" in (vault / "INDEX.md").read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        write_page(vault, "projects/demo", type="incident")
    with pytest.raises(ValueError):
        write_page(vault, "projects/demo", mode="append_section", content="no heading")


def test_document_write_and_manual_document_merge(vault):
    doc = PageDocument(page_id="concepts/typed", title="Typed", sections=[SectionChunk(heading="Part", content="A")])
    assert write_page(vault, doc).title == "Typed"
    manual = vault / "wiki/concepts/manual.md"
    manual.write_text("# Manual\n\nSome introduction\n\n## Kept\nhandwritten\n", encoding="utf-8")
    updated = write_page(vault, "concepts/manual", sections={"Added": "new"})
    assert "Some introduction" in updated.content
    assert "## Kept\n\nhandwritten" in updated.content


def test_title_updates_ignore_code_and_section_heading_injection(vault):
    doc = write_page(vault, "concepts/titles", content="# From content\n\n## Body\ntext")
    assert doc.title == "From content"
    changed = write_page(vault, "concepts/titles", title="New title")
    assert "# New title\n" in changed.content and "# From content" not in changed.content
    code = write_page(vault, "concepts/code-title", title="Real title", content="```\n# False title\n```\n\n## Body\ntext")
    assert code.content.startswith("# Real title\n") and "# False title" in code.content
    before = Path(changed.file_path).read_bytes()
    with pytest.raises(ValueError):
        write_page(vault, "concepts/titles", sections={"one\n## injected": "text"})
    assert Path(changed.file_path).read_bytes() == before
    with pytest.raises(ValueError):
        write_page(vault, "concepts/titles", title="a\ninjected")


def test_frontmatter_identity_and_type_match_the_file(vault):
    path = vault / "wiki/concepts/wrong.md"
    path.write_text("---\npage_id: concepts/other\n---\n# Wrong\n", encoding="utf-8")
    with pytest.raises(ValueError, match="differs"):
        read_page(vault, "concepts/wrong")
    with pytest.raises(ValueError, match="expected type"):
        parse_page("---\ntype: project\n---\n# Wrong\n", "concepts/wrong")


def test_long_supersedes_graph_is_checked_without_recursion_limit():
    from recallvault.vault_fs import _validate_supersedes_graph
    graph = {f"concepts/p{i}": [f"concepts/p{i + 1}"] for i in range(1500)}
    _validate_supersedes_graph(graph)
    graph["concepts/p1500"] = ["concepts/p0"]
    with pytest.raises(ValueError, match="cycle"):
        _validate_supersedes_graph(graph)


def test_supersedes_rejects_self_and_transitive_cycles_before_writing(vault):
    write_page(vault, "concepts/a", sections={"Body": "A"})
    write_page(vault, "concepts/b", supersedes=["concepts/a"])
    write_page(vault, "concepts/c", supersedes=["concepts/b"])
    path = vault / "wiki/concepts/a.md"
    before = path.read_bytes()
    for links in (["concepts/a"], ["[[concepts/c]]"]):
        with pytest.raises(ValueError, match="cycle"):
            write_page(vault, "concepts/a", supersedes=links)
        assert path.read_bytes() == before
    assert list_snapshots(vault, "concepts/a") == []


def test_snapshots_retention_and_rollback_backup_current_version(vault):
    write_page(vault, "concepts/history", sections={"Body": "0"})
    for number in range(1, 25):
        write_page(vault, "concepts/history", sections={"Body": str(number)})
    snapshots = list_snapshots(vault, "concepts/history")
    assert len(snapshots) == 20 and snapshots == sorted(snapshots, reverse=True)
    wanted = snapshots[-1].read_text(encoding="utf-8")
    current = Path(read_page(vault, "concepts/history").file_path).read_text(encoding="utf-8")
    rollback_page(vault, "concepts/history", snapshots[-1])
    assert Path(read_page(vault, "concepts/history").file_path).read_text(encoding="utf-8") == wanted
    assert list_snapshots(vault, "concepts/history")[0].read_text(encoding="utf-8") == current
    assert len(list_snapshots(vault, "concepts/history")) == 20
    with pytest.raises(ValueError):
        rollback_page(vault, "concepts/history", "../../outside.md")


def test_rollback_cannot_introduce_transitive_cycle(vault):
    write_page(vault, "concepts/a", supersedes=["concepts/b"])
    write_page(vault, "concepts/a", supersedes=[])
    snapshot = list_snapshots(vault, "concepts/a")[0]
    write_page(vault, "concepts/b", supersedes=["concepts/a"])
    with pytest.raises(ValueError, match="cycle"):
        rollback_page(vault, "concepts/a", snapshot)
    assert read_page(vault, "concepts/a").supersedes == []


def test_activity_date_summary_marker_and_precise_replacement(vault):
    path = vault / "recent/2026-11.md"
    path.write_text("# 2026-11\n\n## Summary\n\nKeep this summary\n", encoding="utf-8")
    a = write_recent(vault, "first\n\nwith paragraphs", entry_date="2026-11-30")
    b = write_recent(vault, ActivityEntry(content="second", date="2026-11-30"))
    write_recent(vault, "previous day", entry_date="2026-11-29")
    write_recent(vault, "first revised", entry_date="2026-11-30", replaces_hash=a.short_hash)
    text = path.read_text(encoding="utf-8")
    assert text.index("## 2026-11-30") < text.index("## Summary")
    assert "first revised" in text and "with paragraphs" not in text
    assert f"hash:{b.short_hash}" in text and "second" in text
    assert "Keep this summary" in text and f"<!-- on {a.hostname} | hash:" in text
    before = path.read_bytes()
    with pytest.raises(ValueError):
        write_recent(vault, "bad", entry_date="2026-11-29", replaces_hash=b.short_hash)
    assert path.read_bytes() == before
    with pytest.raises(ValueError):
        write_recent(vault, "## Summary\ninjected", entry_date="2026-11-30")
    with pytest.raises(ValueError):
        write_recent(vault, "x", entry_date="../../escape")


def test_persona_scope_actions_candidates_and_snapshots(vault):
    rule = write_persona(vault, "add_rule", "使用中文", scope="projects/demo")
    assert rule.id and rule.status == "active"
    assert len(list_snapshots(vault, "persona.md")) == 1
    with pytest.raises(ValueError):
        write_persona(vault, "update_rule", "wrong scope", rule_id=rule.id)
    write_persona(vault, "update_rule", "先给结论", scope=rule.scope, rule_id=rule.id)
    assert "先给结论" in (vault / "persona.md").read_text(encoding="utf-8")
    write_persona(vault, "remove_rule", scope=rule.scope, rule_id=rule.id)
    assert rule.id not in (vault / "persona.md").read_text(encoding="utf-8")
    candidate = write_persona(vault, "propose_candidate", "候选偏好")
    rejected = write_persona(vault, "reject_candidate", candidate_id=candidate.id)
    assert rejected.status == "rejected"
    with pytest.raises(ValueError):
        write_persona(vault, "promote_candidate", candidate_id=candidate.id)
    candidate = write_persona(vault, "propose_candidate", "可提升偏好")
    result = write_persona(vault, "promote_candidate", candidate_id=candidate.id, section="Principles")
    assert result.status == "promoted"
    assert "可提升偏好" in (vault / "persona.md").read_text(encoding="utf-8")
    assert "status:promoted" in (vault / "candidates.md").read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        write_persona(vault, "unknown", "x")
    with pytest.raises(ValueError):
        write_persona(vault, "add_rule", "x", scope="../bad")


def test_workstream_snapshots_and_rollback(vault):
    original = (vault / "workstreams.md").read_text(encoding="utf-8")
    write_workstreams(vault, "# Workstreams\r\n\r\n## Active\r\nNew task\r\n")
    snapshots = list_snapshots(vault, "workstreams.md")
    assert len(snapshots) == 1
    rollback_page(vault, "workstreams.md", snapshots[0].name)
    assert (vault / "workstreams.md").read_text(encoding="utf-8") == original


def test_inbox_frontmatter_collision_and_slug_safety(vault):
    first = submit_inbox(vault, "../危险:标题?", "content\r\nline", tags=["tag"], source_paths=["file.txt"])
    second = submit_inbox(vault, InboxItem(title="../危险:标题?", content="second"))
    assert first.file_path != second.file_path
    for item in (first, second, submit_inbox(vault, "CON", "reserved title")):
        path = Path(item.file_path)
        assert path.parent == vault / "_inbox" and ":" not in path.name and ".." not in path.name
        metadata = yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])
        assert metadata["created"] == metadata["updated"] == date.today().isoformat()
        assert metadata["status"] == "pending" and "dates" not in metadata
        assert b"\r" not in path.read_bytes()


@pytest.mark.parametrize("writer", [
    lambda vault, text, confirm: write_page(vault, "concepts/secret", sections={"Body": text}, confirm_no_secret=confirm),
    lambda vault, text, confirm: write_recent(vault, text, entry_date="2026-11-30", confirm_no_secret=confirm),
    lambda vault, text, confirm: write_persona(vault, "add_rule", text, confirm_no_secret=confirm),
    lambda vault, text, confirm: write_persona(vault, "propose_candidate", text, confirm_no_secret=confirm),
    lambda vault, text, confirm: submit_inbox(vault, "Secret test", text, confirm_no_secret=confirm),
    lambda vault, text, confirm: write_workstreams(vault, text, confirm_no_secret=confirm),
])
def test_all_write_apis_enforce_secret_levels(vault, writer):
    for confirm in (False, True):
        with pytest.raises(SecretDetectedError):
            writer(vault, "Authorization: Bearer test-credential", confirm)
    with pytest.raises(SecretDetectedError):
        writer(vault, "password = local-value", False)
    writer(vault, "password = local-value", True)


def test_lock_reentrant_instances_and_threads(tmp_path):
    outer = VaultLock(tmp_path, timeout=0.05)
    with outer:
        with outer, VaultLock(tmp_path, timeout=0):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(lambda: VaultLock(tmp_path, timeout=0.05).acquire())
                with pytest.raises(VaultLockTimeoutError):
                    future.result(timeout=2)
    with VaultLock(tmp_path, timeout=0):
        pass
    with pytest.raises(RuntimeError):
        outer.release()
    with pytest.raises(ValueError):
        VaultLock(tmp_path, timeout=-1)


def test_lock_is_released_after_exception(tmp_path):
    with pytest.raises(RuntimeError):
        with VaultLock(tmp_path):
            raise RuntimeError("test")
    with VaultLock(tmp_path, timeout=0):
        pass


def test_lock_is_cross_process(tmp_path):
    code = "from recallvault.locking import VaultLock; import sys; lock=VaultLock(sys.argv[1]); lock.acquire(); print('locked', flush=True); sys.stdin.readline(); lock.release()"
    process = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        # A reader future prevents an indefinitely stuck child from hanging pytest.
        ready = pool.submit(process.stdout.readline)
        assert ready.result(timeout=10).strip() == "locked"
        with pytest.raises(VaultLockTimeoutError):
            with VaultLock(tmp_path, timeout=0.1):
                pass
    finally:
        try:
            process.communicate("release\n", timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
        pool.shutdown(wait=True)
    assert process.returncode == 0
    with VaultLock(tmp_path, timeout=0):
        pass


def test_concurrent_writes_preserve_each_section(vault):
    write_page(vault, "projects/concurrent", sections={"Initial": "keep"})
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: write_page(vault, "projects/concurrent", sections={f"S{i}": str(i)}), range(8)))
    doc = read_page(vault, "projects/concurrent")
    assert {chunk.heading for chunk in doc.sections} >= {"Initial", *(f"S{i}" for i in range(8))}


def test_shared_models_are_valid_and_lists_are_independent():
    first = SearchQuery(query="test")
    second = SearchQuery(query="other")
    first.tags.append("only first")
    assert not second.tags
    response = RecallResponse(query="test", hits=[RecallHit(page_id="concepts/a", score=0.5)], trace=[RecallTraceStage(name="fts")])
    assert RecallResponse.model_validate_json(response.model_dump_json()) == response
    report = ConsolidationReport(proposals=[ConsolidationProposal(action="create", page_id="concepts/a")])
    assert report.proposals[0].status == "pending"
    assert WorkstreamItem(id="w", title="Task").status == "active"
    assert PersonaRule(content="Rule").scope == "global"


def test_git_missing_is_real_probe_failure_not_fatal(vault, monkeypatch):
    monkeypatch.setattr("recallvault.git_ops.shutil.which", lambda _: None)
    probes = []
    def missing(command, **kwargs):
        probes.append(command)
        raise FileNotFoundError("simulated OS-level missing executable")
    monkeypatch.setattr("recallvault.git_ops.subprocess.run", missing)
    manager = GitManager(vault, GitConfig(executable=str(vault / "nonexistent-git.exe")))
    assert probes and not manager.git_available
    for result in (manager.ensure_repo(), manager.status(), manager.commit_paths(["persona.md"], "persona", "update", "rule"), manager.sync()):
        assert result["git_available"] is False and result["ok"] is False
    # An explicitly disabled manager must never execute Git at all.
    probes.clear()
    disabled = GitManager(vault, GitConfig(enabled=False))
    assert not disabled.git_available and probes == []


def test_explicit_nonexistent_git_with_empty_search_path(vault, tmp_path, monkeypatch):
    # Real subprocess calls, no mock success: all detection candidates are absent.
    monkeypatch.setenv("PATH", str(tmp_path / "no-programs"))
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path / "no-programs"))
    manager = GitManager(vault, GitConfig(executable=str(tmp_path / "missing-git.exe")))
    assert not manager.git_available
    assert manager.status()["git_available"] is False


@pytest.mark.skipif(shutil.which("git") is None, reason="Real Git is unavailable; mocked command test below covers fallback")
def test_real_git_commit_selected_paths_status_and_identity(vault, git_env):
    manager = GitManager(vault, GitConfig())
    assert manager.git_available and manager.ensure_repo()["ok"]
    attributes = (vault / ".git/info/attributes").read_text(encoding="utf-8")
    assert "recent/*.md merge=union" in attributes and "candidates.md merge=union" in attributes
    manager.ensure_repo()
    assert (vault / ".git/info/attributes").read_text(encoding="utf-8") == attributes
    assert git(vault, "config", "--local", "user.name").stdout.strip() == "RecallVault"
    paths = [path.relative_to(vault) for path in vault.rglob("*") if path.is_file() and path.relative_to(vault).parts[0] not in {".git", ".cache"}]
    assert manager.commit_paths(paths, "vault", "initialize", "all")["committed"]
    assert not manager.status()["dirty"]
    assert manager.commit_paths(["persona.md"], "persona", "update", "none")["committed"] is False
    (vault / "persona.md").write_text("# changed persona\n", encoding="utf-8")
    git(vault, "add", "persona.md")
    (vault / "workstreams.md").write_text("# changed workstreams\n", encoding="utf-8")
    result = manager.commit_paths(["workstreams.md"], "workstreams", "update", "task")
    assert result["ok"] and len(result["commit"]) == 40
    names = git(vault, "show", "--pretty=", "--name-only", "HEAD").stdout.splitlines()
    assert names == ["workstreams.md"]
    state = manager.status()
    assert state["staged"] == ["persona.md"] and state["dirty"]
    assert not manager.sync()["ok"]
    with pytest.raises(ValueError):
        manager.commit_paths(["../escape"], "x", "x", "x")
    with pytest.raises(ValueError):
        manager.commit_paths([".git/config"], "x", "x", "x")


@pytest.mark.skipif(shutil.which("git") is None, reason="Real Git unavailable")
def test_real_git_sync_and_conflict_abort(tmp_path, git_env):
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare")
    root = init_vault(tmp_path / "one")
    manager = GitManager(root, GitConfig(remote=str(remote)))
    assert manager.ensure_repo()["ok"]
    paths = [path.relative_to(root) for path in root.rglob("*") if path.is_file() and path.relative_to(root).parts[0] not in {".git", ".cache"}]
    assert manager.commit_paths(paths, "vault", "initialize", "all")["ok"]
    git(root, "push", "-u", "origin", "HEAD")
    second = tmp_path / "two"
    git(tmp_path, "clone", str(remote), str(second))
    other = GitManager(second)
    assert other.ensure_repo()["ok"]
    (second / "workstreams.md").write_text("# remote update\n", encoding="utf-8")
    assert other.commit_paths(["workstreams.md"], "workstreams", "update", "remote")["ok"]
    assert other.sync()["ok"]
    assert manager.sync()["ok"]
    assert (root / "workstreams.md").read_text(encoding="utf-8") == "# remote update\n"
    (root / "workstreams.md").write_text("# local conflict\n", encoding="utf-8")
    assert manager.commit_paths(["workstreams.md"], "workstreams", "update", "local")["ok"]
    head = git(root, "rev-parse", "HEAD").stdout.strip()
    (second / "workstreams.md").write_text("# remote conflict\n", encoding="utf-8")
    assert other.commit_paths(["workstreams.md"], "workstreams", "update", "remote")["ok"]
    assert other.sync()["ok"]
    result = manager.sync()
    assert not result["ok"] and result["conflict"] and result["rebase_aborted"]
    assert git(root, "rev-parse", "HEAD").stdout.strip() == head
    assert not (root / ".git/rebase-merge").exists()
    assert (root / "workstreams.md").read_text(encoding="utf-8") == "# local conflict\n"


def test_mocked_git_sync_command_arguments(vault, monkeypatch):
    commands = []
    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "git version test" if "--version" in command else "", "")
    monkeypatch.setattr("recallvault.git_ops.subprocess.run", run)
    manager = GitManager(vault, GitConfig(executable="mock-git"))
    monkeypatch.setattr(manager, "ensure_repo", lambda: {"ok": True})
    monkeypatch.setattr(manager, "status", lambda: {"ok": True, "dirty": False, "remotes": ["origin"]})
    assert manager.sync()["ok"]
    assert ["mock-git", "--literal-pathspecs", "pull", "--rebase"] in commands
    assert ["mock-git", "--literal-pathspecs", "push"] in commands


def test_backup_roundtrip_snapshots_and_no_internal_state(vault, tmp_path):
    write_page(vault, "concepts/backed-up", sections={"Body": "original"})
    (vault / ".git").mkdir()
    (vault / ".git/config").write_text("not in backup", encoding="utf-8")
    manager = GitManager(vault, GitConfig(enabled=False))
    backup = manager.create_backup(tmp_path / "backups/vault.zip")
    with zipfile.ZipFile(backup) as archive:
        assert "wiki/concepts/backed-up.md" in archive.namelist()
        assert not any(name.startswith((".cache/", ".git/")) for name in archive.namelist())
    write_page(vault, "concepts/backed-up", sections={"Body": "changed"})
    changed = manager.restore_backup(backup)
    assert changed and "original" in read_page(vault, "concepts/backed-up").content
    assert "changed" in list_snapshots(vault, "concepts/backed-up")[0].read_text(encoding="utf-8")
    assert (vault / ".git/config").read_text(encoding="utf-8") == "not in backup"
    restored = tmp_path / "new-vault"
    restore_backup(restored, backup)
    assert "original" in read_page(restored, "concepts/backed-up").content
    with pytest.raises(ValueError):
        create_backup(vault, vault / "backup.zip")


@pytest.mark.parametrize("member", ["../escaped.md", "/absolute.md", "D:/escaped.md", r"..\escaped.md", "wiki/../../escaped.md", ".git/config", ".cache/write.lock", "wiki/CON.md", "wiki/a:stream", "wiki/trailing. ", "wiki//empty.md"])
def test_zip_slip_preflight_changes_nothing(vault, tmp_path, member):
    archive_path = tmp_path / "unsafe.zip"
    before = (vault / "persona.md").read_bytes()
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("persona.md", "must not be applied")
        archive.writestr(member, "unsafe")
    with pytest.raises(ValueError):
        restore_backup(vault, archive_path)
    assert (vault / "persona.md").read_bytes() == before
    assert not (tmp_path / "escaped.md").exists()


def test_zip_rejects_symlink_duplicates_collisions_and_credentials(vault, tmp_path):
    cases = ["symlink", "duplicate", "collision", "secret", "binary", "parent-collision"]
    for kind in cases:
        path = tmp_path / f"{kind}.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("persona.md", "must remain unapplied")
            if kind == "symlink":
                info = zipfile.ZipInfo("wiki/concepts/link.md")
                info.create_system = 3
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(info, "../../outside")
            elif kind == "duplicate":
                archive.writestr("PERSONA.md", "case-insensitive duplicate")
            elif kind == "collision":
                archive.writestr("wiki", "file collides with existing directory")
            elif kind == "secret":
                archive.writestr("note.md", "Authorization: Bearer synthetic-value")
            elif kind == "binary":
                archive.writestr("note.md", b"\xff\xfe")
            else:
                archive.writestr("new-file", "file")
                archive.writestr("new-file/child.md", "collision")
        before = (vault / "persona.md").read_bytes()
        with pytest.raises((ValueError, UnicodeDecodeError)):
            restore_backup(vault, path)
        assert (vault / "persona.md").read_bytes() == before


@pytest.mark.parametrize("kind", ["malformed", "identity", "type", "cycle", "existing-parent"])
def test_zip_page_preflight_does_not_partially_restore(vault, tmp_path, kind):
    archive_path = tmp_path / "invalid-page.zip"
    (vault / "not-a-directory").write_text("existing file", encoding="utf-8")
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("persona.md", "must not be applied")
        if kind == "malformed":
            archive.writestr("wiki/concepts/a.md", "---\n- bad mapping\n---\n# page\n")
        elif kind == "identity":
            archive.writestr("wiki/concepts/a.md", "---\npage_id: concepts/other\n---\n# page\n")
        elif kind == "type":
            archive.writestr("wiki/concepts/a.md", "---\ntype: project\n---\n# page\n")
        elif kind == "cycle":
            archive.writestr("wiki/concepts/a.md", '---\nsupersedes: ["[[concepts/b]]"]\n---\n# a\n')
            archive.writestr("wiki/concepts/b.md", '---\nsupersedes: ["[[concepts/a]]"]\n---\n# b\n')
        else:
            archive.writestr("not-a-directory/child.md", "child")
    before = (vault / "persona.md").read_bytes()
    with pytest.raises(ValueError):
        restore_backup(vault, archive_path)
    assert (vault / "persona.md").read_bytes() == before
    assert not (vault / "wiki/concepts/a.md").exists()
    assert not list_snapshots(vault, "persona.md")


def test_recent_duplicate_hash_is_not_replaced_ambiguously(vault):
    entry = write_recent(vault, "same content", entry_date="2026-11-30")
    write_recent(vault, "same content", entry_date="2026-11-30")
    before = Path(entry.file_path).read_bytes()
    with pytest.raises(ValueError, match="ambiguous"):
        write_recent(vault, "new content", entry_date=entry.date, replaces_hash=entry.short_hash)
    assert Path(entry.file_path).read_bytes() == before


def test_unsafe_lock_and_restore_junctions_are_rejected(vault, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    lock_vault = tmp_path / "lock-vault"
    lock_vault.mkdir()
    targets = [(lock_vault / ".cache", outside), (vault / "wiki/concepts/linked", outside)]
    for link, target in targets:
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
    with pytest.raises(ValueError, match="escapes"):
        with VaultLock(lock_vault):
            pass
    archive_path = tmp_path / "junction.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("wiki/concepts/linked/escaped.md", "must not escape")
    with pytest.raises(ValueError):
        restore_backup(vault, archive_path)
    assert not (outside / "escaped.md").exists()
