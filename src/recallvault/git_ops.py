"""Optional Git versioning and portable, validated ZIP backups."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
import zipfile

from .config import GitConfig
from .locking import VaultLock
from .security import assert_no_secrets, validate_page_id
from .vault_fs import _all_pages, _atomic_write, _safe_path, _snapshot, _validate_supersedes_graph, parse_page, refresh_index_md


class GitManager:
    def __init__(self, vault_path: str | Path, git_config: GitConfig | dict | None = None):
        self.vault_path = Path(vault_path).resolve()
        self.config = GitConfig.model_validate(git_config or {}) if not isinstance(git_config, GitConfig) else git_config
        self.executable: str | None = None
        self.git_available = False
        if self.config.enabled:
            candidates = [self.config.executable, shutil.which("git")]
            if os.name == "nt":
                candidates.extend([
                    str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git/cmd/git.exe"),
                    str(Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Git/cmd/git.exe"),
                    str(Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "Programs/Git/cmd/git.exe"),
                ])
            for candidate in dict.fromkeys(item for item in candidates if item):
                try:
                    result = subprocess.run([candidate, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
                    if result.returncode == 0:
                        self.executable = candidate
                        self.git_available = True
                        break
                except (OSError, subprocess.TimeoutExpired):
                    continue

    def _result(self, ok: bool = False, **values) -> dict:
        return {"ok": ok, "git_available": self.git_available, **values}

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([self.executable, "--literal-pathspecs", *args], cwd=self.vault_path,
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                                  env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"})
        except OSError:
            self.git_available = False
            return subprocess.CompletedProcess(args, 127, "", "Git is unavailable")
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(args, 124, "", "Git operation timed out")

    def ensure_repo(self) -> dict:
        if not self.git_available:
            return self._result(error="Git is disabled or unavailable")
        with VaultLock(self.vault_path):
            git_dir = _safe_path(self.vault_path, ".git")
            if not git_dir.exists() and self._run("init").returncode:
                return self._result(error="Git initialization failed")
            if not git_dir.is_dir():
                return self._result(error="A standalone Git repository is required")
            for key, fallback in (("user.name", "RecallVault"), ("user.email", "recallvault@localhost")):
                if not self._run("config", "--get", key).stdout.strip():
                    if self._run("config", "--local", key, fallback).returncode:
                        return self._result(error="Git identity configuration failed")
            attributes = _safe_path(self.vault_path, ".git/info/attributes")
            text = attributes.read_text(encoding="utf-8-sig") if attributes.exists() else ""
            for rule in ("recent/*.md merge=union", "candidates.md merge=union"):
                if rule not in text.splitlines():
                    text = text.rstrip() + "\n" + rule + "\n"
            _atomic_write(attributes, text.lstrip("\n"))
            if self.config.remote:
                # A remote URL with credentials must never be persisted to .git/config.
                assert_no_secrets(self.config.remote)
                if re.search(r"^[a-z]+://[^/]*:[^/]*@", self.config.remote, re.I):
                    return self._result(error="Credentials in Git remote URLs are not allowed")
                if self._run("remote", "get-url", "origin").returncode:
                    if self._run("remote", "add", "origin", self.config.remote).returncode:
                        return self._result(error="Git remote configuration failed")
            return self._result(True)

    def _relative_paths(self, paths) -> list[str]:
        if isinstance(paths, (str, Path)):
            paths = [paths]
        selected = []
        for item in paths:
            relative = Path(item)
            target = (self.vault_path / relative).resolve()
            if target == self.vault_path or not target.is_relative_to(self.vault_path):
                raise ValueError("Git path escapes the vault")
            relative = target.relative_to(self.vault_path)
            if relative.parts[0].casefold() in {".git", ".cache"} or ":" in str(relative):
                raise ValueError("Git internal paths cannot be committed")
            selected.append(relative.as_posix())
        return list(dict.fromkeys(selected))

    def commit_paths(self, paths, scope: str, action: str, target: str) -> dict:
        if not self.git_available:
            return self._result(error="Git is disabled or unavailable")
        selected = self._relative_paths(paths)
        if not selected:
            return self._result(True, committed=False)
        message = f"{scope}: {action} {target}"
        if "\n" in message or "\r" in message:
            raise ValueError("Git commit message must be a single line")
        assert_no_secrets(message)
        with VaultLock(self.vault_path):
            setup = self.ensure_repo()
            if not setup["ok"]:
                return setup
            if self._run("add", "--all", "--", *selected).returncode:
                return self._result(error="Git staging failed")
            changed = self._run("diff", "--cached", "--quiet", "--", *selected)
            if changed.returncode == 0:
                return self._result(True, committed=False)
            if changed.returncode != 1:
                return self._result(error="Git diff failed")
            # --only prevents a caller's unrelated staged edits from joining this commit.
            result = self._run("commit", "--only", "-m", message, "--", *selected)
            if result.returncode:
                return self._result(error="Git commit failed")
            commit = self._run("rev-parse", "HEAD").stdout.strip()
            return self._result(True, committed=True, commit=commit)

    def status(self) -> dict:
        empty = dict(initialized=False, branch="", dirty=False, staged=[], unstaged=[], untracked=[], ahead=0, behind=0, remotes=[], conflicts=[])
        if not self.git_available:
            return self._result(**empty, error="Git is disabled or unavailable")
        if not (self.vault_path / ".git").exists():
            return self._result(True, **empty)
        with VaultLock(self.vault_path):
            result = self._run("status", "--porcelain=v1", "-z", "--untracked-files=all")
            if result.returncode:
                return self._result(**empty, error="Git status failed")
            fields = result.stdout.split("\0")
            staged, unstaged, untracked, conflicts = [], [], [], []
            i = 0
            while i < len(fields):
                field = fields[i]
                i += 1
                if not field:
                    continue
                code, path = field[:2], field[3:]
                if code == "??":
                    untracked.append(path)
                else:
                    if code[0] != " ":
                        staged.append(path)
                    if code[1] != " ":
                        unstaged.append(path)
                    if "U" in code or code in {"AA", "DD"}:
                        conflicts.append(path)
                    if "R" in code or "C" in code:
                        i += 1
            branch = self._run("symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
            counts = self._run("rev-list", "--left-right", "--count", "HEAD...@{upstream}")
            ahead, behind = (map(int, counts.stdout.split()) if counts.returncode == 0 else (0, 0))
            return self._result(True, initialized=True, branch=branch, dirty=bool(staged or unstaged or untracked),
                                staged=staged, unstaged=unstaged, untracked=untracked, conflicts=conflicts,
                                ahead=ahead, behind=behind, remotes=self._run("remote").stdout.splitlines())

    def sync(self) -> dict:
        if not self.git_available:
            return self._result(error="Git is disabled or unavailable")
        with VaultLock(self.vault_path):
            setup = self.ensure_repo()
            if not setup["ok"]:
                return setup
            state = self.status()
            if not state["ok"] or state["dirty"]:
                return self._result(error="Commit or discard local changes before syncing")
            if not state["remotes"]:
                return self._result(error="No Git remote configured")
            pull = self._run("pull", "--rebase")
            if pull.returncode:
                rebase_active = any((self.vault_path / ".git" / item).exists() for item in ("rebase-merge", "rebase-apply"))
                if rebase_active:
                    aborted = self._run("rebase", "--abort").returncode == 0
                    return self._result(error="Git rebase failed", conflict=True, rebase_aborted=aborted)
                return self._result(error="Git pull failed", conflict=False)
            if self._run("push").returncode:
                return self._result(error="Git push failed")
            return self._result(True, synced=True)

    def create_backup(self, destination: str | Path) -> Path:
        return create_backup(self.vault_path, destination)

    def restore_backup(self, archive_path: str | Path) -> list[Path]:
        return restore_backup(self.vault_path, archive_path)


def create_backup(vault_path: str | Path, destination: str | Path) -> Path:
    root = Path(vault_path).resolve()
    destination = Path(destination).resolve()
    # Backups must not get recursively backed up or written over live documents.
    if destination.is_relative_to(root):
        raise ValueError("Backup destination must be outside the vault")
    with VaultLock(root):
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".zip", delete=False) as stream:
                temporary = Path(stream.name)
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for folder, directories, filenames in os.walk(root, followlinks=False):
                    directories[:] = [name for name in directories if name not in {".cache", ".git"} and not (Path(folder) / name).is_symlink()]
                    for name in sorted(filenames):
                        path = Path(folder) / name
                        if path.is_symlink() or not path.resolve().is_relative_to(root):
                            raise ValueError("Backup contains an unsafe symlink")
                        archive.write(path, path.relative_to(root).as_posix())
            os.replace(temporary, destination)
        finally:
            if temporary and temporary.exists():
                temporary.unlink()
    return destination


def _zip_relative(info: zipfile.ZipInfo) -> PurePosixPath:
    name = info.filename
    if "\\" in name or "\0" in name:
        raise ValueError("Unsafe ZIP member path")
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in name.removesuffix("/").split("/")):
        raise ValueError("Unsafe ZIP member path")
    for part in path.parts:
        if re.search(r'[:*?"<>|]', part) or part.endswith((".", " ")) or re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", part, re.I):
            raise ValueError("ZIP member is not a safe portable filename")
    if path.parts[0].casefold() in {".git", ".cache"}:
        raise ValueError("ZIP cannot overwrite Git internals or vault locks")
    mode = info.external_attr >> 16
    if stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR}):
        raise ValueError("ZIP special files are not allowed")
    return path


def restore_backup(vault_path: str | Path, archive_path: str | Path) -> list[Path]:
    """Overlay a validated backup; never delete unrelated current files.

    All members are validated and decompressed before changing the vault.
    Existing knowledge/persona/workstream files receive ordinary undo snapshots.
    Git metadata and the active lock are never imported from an archive.
    """
    root = Path(vault_path).resolve()
    with VaultLock(root), zipfile.ZipFile(archive_path) as archive:
        members = []
        seen: set[str] = set()
        total = 0
        for info in archive.infolist():
            relative = _zip_relative(info)
            identity = str(relative).casefold()
            if identity in seen:
                raise ValueError("Duplicate ZIP member path")
            seen.add(identity)
            total += info.file_size
            if total > 512 * 1024 * 1024 or len(seen) > 10000:
                raise ValueError("Backup exceeds safe extraction limits")
            target = _safe_path(root, str(relative))
            # Resolving an internal link to another vault file is also unsafe.
            raw = root.joinpath(*relative.parts)
            if any(parent.is_symlink() for parent in [raw, *raw.parents] if parent.is_relative_to(root)):
                raise ValueError("ZIP target is a symlink")
            if info.is_dir():
                members.append((target, None))
                continue
            data = archive.read(info)  # Also validates CRC before any replacement.
            text = data.decode("utf-8-sig")
            assert_no_secrets(text)
            members.append((target, text))
        # Reject file/directory collisions in the entire archive before writes.
        files = {path for path, text in members if text is not None}
        for path, text in members:
            if any(parent in files or (parent.exists() and not parent.is_dir()) for parent in path.parents) or (path.exists() and (path.is_dir() != (text is None))):
                raise ValueError("ZIP has a file/directory collision")
        graph = {doc.page_id: doc.supersedes for doc in _all_pages(root)}
        for path, text in members:
            relative = path.relative_to(root)
            if text is not None and relative.parts[0] == "wiki":
                if len(relative.parts) != 3 or relative.suffix != ".md":
                    raise ValueError("ZIP wiki member must be a canonical Markdown page")
                page_id = validate_page_id(PurePosixPath(*relative.parts[1:]).with_suffix("").as_posix())
                doc = parse_page(text, page_id)
                if doc.page_id != page_id:
                    raise ValueError("ZIP page_id differs from its path")
                graph[page_id] = [validate_page_id(item) for item in doc.supersedes]
        _validate_supersedes_graph(graph)
        changed = []
        for path, text in members:
            if text is None:
                path.mkdir(parents=True, exist_ok=True)
                continue
            relative = path.relative_to(root)
            if (relative.parts[0] == "wiki" or relative.as_posix() in {"persona.md", "workstreams.md"}) and path.exists():
                _snapshot(root, path)
            _atomic_write(path, text)
            changed.append(path)
        refresh_index_md(root)
        return changed
