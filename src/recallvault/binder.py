"""Client-specific adapters. All profile access is rooted at an injectable home.

Native schemas: Antigravity Streamable HTTP uses url (serverUrl is a legacy alias),
geminicli.com/docs/tools/mcp-server/ (httpUrl), and
opencode.ai/docs/mcp-servers/ (V2 mcp.servers). No client is auto-bound.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import tomllib

import httpx

from .config import AppConfig, config_path
from .locking import VaultLock
from .vault_fs import _atomic_write

SKILL_NAMES = ("kb-memory", "kb-capture", "kb-backfill", "kb-consolidate")
SKILLS_DIR = Path(__file__).parent / "skills"
CLIENTS = ("antigravity", "codex", "gemini-cli", "opencode", "deepseek-harness")
RESIDENT = """使用 RecallVault 时，冷启动先 recall(mode="overview")；项目相关问题先 recall 去重，再按 kb-memory / kb-capture / kb-backfill / kb-consolidate 协作。重要进展写 write_recent，稳定知识写正式 Wiki。仅保存适用作用域的已确认画像规则。凭据先替换为 <REDACTED>；严禁尝试绕过硬凭据拦截。历史原料消化后归档。整理提案一次列出并等待用户确认，机械整理可自动执行。"""
BEGIN, END = "<!-- recallvault:begin -->", "<!-- recallvault:end -->"


def resolve_rv_executable() -> Path:
    """Locate the installed entry point across venv and system Python layouts."""
    name = "rv.exe" if os.name == "nt" else "rv"
    candidates = [Path(sys.executable).with_name(name)]
    scripts = sysconfig.get_path("scripts")
    if scripts:
        candidates.append(Path(scripts) / name)
    if os.name == "nt":
        candidates.append(Path(sys.executable).parent / "Scripts" / name)
        try:
            user_scripts = sysconfig.get_path("scripts", scheme="nt_user")
        except KeyError:
            user_scripts = None
        if user_scripts:
            candidates.append(Path(user_scripts) / name)
    found = shutil.which(name) or shutil.which("rv")
    if found:
        candidates.append(Path(found))
    for candidate in dict.fromkeys(candidates):
        if candidate.is_file():
            return candidate
    return candidates[0]


def profile_home(home_dir: str | Path | None = None) -> Path:
    return Path(home_dir or os.environ.get("RECALLVAULT_HOME") or Path.home()).resolve()


def _json_write(path: Path, value) -> None:
    _atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _backup(path: Path) -> Path:
    destination = path.with_name(path.name + ".bak." + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(path.read_bytes() if path.exists() else b"")
    return destination


def _write_exact(path: Path, text: str) -> None:
    """Client-owned TOML/AGENTS text keeps its existing line endings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text.encode("utf-8"))
        os.replace(temporary, path)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()


def _advance_toml(line: str, multiline: str | None) -> str | None:
    i, quote = 0, None
    while i < len(line):
        if multiline:
            if line.startswith(multiline, i):
                i += 3
                multiline = None
            elif multiline == '"""' and line[i] == "\\":
                i += 2
            else:
                i += 1
        elif quote:
            if quote == '"' and line[i] == "\\":
                i += 2
            elif line[i] == quote:
                quote, i = None, i + 1
            else:
                i += 1
        elif line[i] == "#":
            break
        elif line.startswith('"""', i) or line.startswith("'''", i):
            multiline, i = line[i:i + 3], i + 3
        elif line[i] in "\"'":
            quote, i = line[i], i + 1
        else:
            i += 1
    return multiline


def update_codex_toml(text: str, block: str | None) -> str:
    """Replace only recallvault tables, preserving every other byte of text.

    TOML multiline strings can contain apparent table headers; these are not
    boundaries. Unknown inline/dotted layouts are refused rather than rewritten.
    """
    parsed = tomllib.loads(text)
    lines = text.splitlines(keepends=True)
    headers, multiline = [], None
    for i, line in enumerate(lines):
        if not multiline and re.match(r"^\s*\[", line):
            try:
                table = tomllib.loads(line)
                parts = []
                while isinstance(table, dict) and len(table) == 1:
                    key, table = next(iter(table.items()))
                    parts.append(key)
                headers.append((i, tuple(parts)))
            except tomllib.TOMLDecodeError:
                pass
        multiline = _advance_toml(line, multiline)
    owned = [(start, headers[i + 1][0] if i + 1 < len(headers) else len(lines)) for i, (start, parts) in enumerate(headers) if parts[:2] == ("mcp_servers", "recallvault")]
    if "recallvault" in parsed.get("mcp_servers", {}) and not owned:
        raise ValueError("RecallVault MCP uses an inline/dotted TOML layout; convert it to a standard table first")
    excluded = {i for start, end in owned for i in range(start, end)}
    first = owned[0][0] if owned else None
    output = []
    for i, line in enumerate(lines):
        if i == first and block is not None:
            output.append(block.rstrip() + ("\n\n" if owned[0][1] < len(lines) else "\n"))
        if i not in excluded:
            output.append(line)
    remaining = "".join(output)
    if not owned and block is not None:
        remaining += ("\n" if remaining and not remaining.endswith("\n") else "") + ("\n" if remaining else "") + block.rstrip() + "\n"
    tomllib.loads(remaining)
    return remaining


def update_resident(text: str, enabled: bool) -> str:
    if text.count(BEGIN) != text.count(END) or text.count(BEGIN) > 1:
        raise ValueError("Resident rule markers are malformed")
    block = f"{BEGIN}\n{RESIDENT}\n{END}"
    if BEGIN in text:
        return re.sub(re.escape(BEGIN) + r".*?" + re.escape(END), lambda _: block if enabled else "", text, flags=re.S)
    return text + ("\n\n" if text and not text.endswith("\n\n") else "") + block + "\n" if enabled else text


def _link_kind(path: Path) -> str:
    if path.is_symlink():
        return "symlink"
    if hasattr(path, "is_junction") and path.is_junction():
        return "junction"
    return "directory"


class ClientBinder:
    def __init__(self, config: AppConfig | None = None, *, home_dir: str | Path | None = None,
                 config_file: str | Path | None = None, rv_executable: str | Path | None = None,
                 skills_dir: str | Path | None = None):
        self.config = config or AppConfig()
        self.home_dir = profile_home(home_dir)
        self.config_file = Path(config_file).resolve() if config_file else config_path()
        self.skills_dir = Path(skills_dir or SKILLS_DIR).resolve()
        self.rv_executable = str(rv_executable or resolve_rv_executable())
        host = "[::1]" if self.config.server.host == "::1" else self.config.server.host
        self.url = f"http://{host}:{self.config.server.port}/mcp"
        self.state_dir = self.home_dir / ".recallvault/bindings"

    def _record_path(self, client: str) -> Path:
        if client not in {*CLIENTS, "custom"}:
            raise ValueError("Unsupported client")
        return self.state_dir / f"{client}.json"

    def snippets(self, client: str, transport: str = "http") -> dict:
        self._record_path(client)
        if transport not in {"http", "stdio"}:
            raise ValueError("Transport must be http or stdio")
        command = dict(command=self.rv_executable, args=["--config", str(self.config_file), "mcp-stdio"])
        entry = command if transport == "stdio" else {"url": self.url}
        if client == "codex":
            fields = [f"command = {json.dumps(command['command'])}", f"args = {json.dumps(command['args'])}"] if transport == "stdio" else [f"url = {json.dumps(self.url)}"]
            return dict(config_snippet="[mcp_servers.recallvault]\n" + "\n".join(fields) + "\n", mcp=entry)
        if client == "opencode":
            server = {"type": "local", "command": [command["command"], *command["args"]]} if transport == "stdio" else {"type": "remote", "url": self.url, "oauth": False}
            data = {"$schema": "https://opencode.ai/config.json", "mcp": {"servers": {"recallvault": server}}}
            return dict(config_snippet=json.dumps(data, ensure_ascii=False, indent=2), mcp=data,
                        instructions="OpenCode V2：将片段合并到 opencode.jsonc；通过 custom 将四个独立 skill 绑定到客户端技能目录。V1 请使用其文档中的旧版 mcp 结构。")
        if client == "deepseek-harness":
            # DSH's built-in Cordis MCP client is configured as a plugin entry,
            # not as a fictitious global mcpServers JSON file.
            server = {"command": command["command"], "args": command["args"]} if transport == "stdio" else {"url": self.url}
            data = {"id": "mcp-recallvault", "name": "@deepseek-ai/dsh-mcp-client", "config": {
                "serverName": "recallvault", "transport": "stdio" if transport == "stdio" else "streamable-http", **server}}
            return dict(config_snippet=json.dumps(data, ensure_ascii=False, indent=2), mcp=data,
                        instructions="在 DeepSeek Harness 的 MCP/插件配置中添加 @deepseek-ai/dsh-mcp-client，填入此服务器参数；不同 Desktop 发行线的 Cordis 配置容器不同，请通过产品设置添加，不覆盖 cordis 文件。四个技能可导入 Skills，或用 custom 绑定到指定技能目录。")
        if transport == "http":
            entry = {"url" if client == "antigravity" else "httpUrl": self.url}
        data = {"mcpServers": {"recallvault": entry}}
        return dict(config_snippet=json.dumps(data, ensure_ascii=False, indent=2), mcp=data)

    def _skill_root(self, client: str, target_dir=None) -> Path | None:
        if client == "antigravity":
            return self.home_dir / ".gemini/config/plugins/recall-vault/skills"
        if client == "codex":
            return self.home_dir / ".codex/skills"
        if client == "gemini-cli":
            return self.home_dir / ".gemini/skills"
        if client == "custom":
            if target_dir is None:
                raise ValueError("custom requires target_dir")
            return Path(target_dir).absolute()
        return None

    def _bind_skill(self, destination: Path, source: Path, copy_skills: bool, previous: dict) -> dict:
        if destination.absolute() == source or destination.absolute().is_relative_to(self.skills_dir):
            raise ValueError("Cannot bind into the bundled skill source")
        if os.path.lexists(destination):
            if _link_kind(destination) != "directory" and destination.resolve() == source:
                return dict(path=str(destination), source=str(source), kind=_link_kind(destination))
            if previous.get("kind") == "copy" and destination.is_dir() and not destination.is_symlink():
                expected = {"SKILL.md"}
                if {p.name for p in destination.iterdir()} != expected:
                    raise ValueError("Managed skill has extra files; refusing to replace it")
                if (destination / "SKILL.md").read_bytes() != source.joinpath("SKILL.md").read_bytes():
                    raise ValueError("Managed skill was edited; refusing to overwrite it")
                return previous
            raise FileExistsError("Target skill already exists and is not managed by RecallVault")
        destination.parent.mkdir(parents=True, exist_ok=True)
        kind = "copy"
        if not copy_skills:
            try:
                if os.name == "nt":
                    # Directory junctions work without Windows symlink privileges.
                    import _winapi
                    _winapi.CreateJunction(str(source), str(destination))
                    kind = "junction"
                else:
                    destination.symlink_to(source, target_is_directory=True)
                    kind = "symlink"
            except OSError:
                kind = "copy"
        if kind == "copy":
            destination.mkdir()
            shutil.copyfile(source / "SKILL.md", destination / "SKILL.md")
        return dict(path=str(destination), source=str(source), kind=kind,
                    sha256=hashlib.sha256((source / "SKILL.md").read_bytes()).hexdigest())

    def connect(self, client: str, *, apply_mcp: bool = False, copy_skills: bool = False, transport: str = "http",
                with_resident: bool = False, target_dir: str | Path | None = None) -> dict:
        record_path = self._record_path(client)
        snippet = self.snippets(client, transport)
        with VaultLock(self.home_dir / ".recallvault"):
            previous = json.loads(record_path.read_text(encoding="utf-8")) if record_path.exists() else {}
            root = self._skill_root(client, target_dir)
            if client == "antigravity" and root.parent.exists() and not previous:
                raise FileExistsError("Existing Antigravity plugin is not owned by RecallVault")
            if root is not None:
                for name in SKILL_NAMES:
                    if not (self.skills_dir / name / "SKILL.md").is_file():
                        raise FileNotFoundError("Bundled skill is missing")
            config_target, new_text = None, None
            if client == "codex" and apply_mcp:
                config_target = self.home_dir / ".codex/config.toml"
                text = config_target.read_bytes().decode("utf-8") if config_target.exists() else ""
                new_text = update_codex_toml(text, snippet["config_snippet"])
            elif client == "gemini-cli" and apply_mcp:
                config_target = self.home_dir / ".gemini/settings.json"
                data = json.loads(config_target.read_text(encoding="utf-8")) if config_target.exists() else {}
                data.setdefault("mcpServers", {})["recallvault"] = snippet["mcp"]["mcpServers"]["recallvault"]
                new_text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            resident_target = self.home_dir / ".codex/AGENTS.md"
            resident_text = None
            if client == "codex" and with_resident:
                resident_text = update_resident(resident_target.read_bytes().decode("utf-8") if resident_target.exists() else "", True)
            links = []
            old_links = {item["path"]: item for item in previous.get("skills", [])}
            if root is not None:
                for name in SKILL_NAMES:
                    item = self._bind_skill(root / name, self.skills_dir / name, copy_skills, old_links.get(str(root / name), {}))
                    links.append(item)
                    # Persist ownership incrementally, so an interrupted bind can
                    # always be safely disconnected without guessing ownership.
                    _json_write(record_path, {**previous, "skills": links, "client": client})
            result = dict(client=client, skills=links, **snippet)
            if client == "antigravity":
                plugin = root.parent
                manifest = {"name": "recall-vault", "version": "0.1.0", "description": "本地、可审计的长期知识库"}
                _json_write(plugin / "plugin.json", manifest)
                _json_write(plugin / "mcp_config.json", snippet["mcp"])
                _atomic_write(plugin / "rules/AGENTS.md", RESIDENT + "\n")
                result["plugin_path"] = str(plugin)
            if config_target is not None and new_text != (config_target.read_bytes().decode("utf-8") if config_target.exists() else ""):
                result["backup"] = str(_backup(config_target))
                _write_exact(config_target, new_text)
            if resident_text is not None:
                _write_exact(resident_target, resident_text)
            record = dict(client=client, skills=links, transport=transport, apply_mcp=apply_mcp or previous.get("apply_mcp", False),
                          with_resident=with_resident or previous.get("with_resident", False), config_snippet=snippet["config_snippet"])
            if client == "antigravity":
                record["plugin_path"] = result["plugin_path"]
            _json_write(record_path, record)
            return result

    def disconnect(self, client: str) -> dict:
        record_path = self._record_path(client)
        with VaultLock(self.home_dir / ".recallvault"):
            if not record_path.exists():
                return dict(client=client, removed=[], warnings=["No managed binding exists"])
            record = json.loads(record_path.read_text(encoding="utf-8"))
            removed, warnings = [], []
            for item in record.get("skills", []):
                path, source = Path(item["path"]), Path(item["source"])
                if path.absolute().is_relative_to(self.skills_dir) or path.absolute() == source:
                    raise ValueError("Refusing to remove bundled skill source")
                if not os.path.lexists(path):
                    continue
                kind = _link_kind(path)
                if kind in {"junction", "symlink"}:
                    # rmdir removes the junction itself, never its target tree.
                    if kind == "junction":
                        os.rmdir(path)
                    else:
                        path.unlink()
                elif item["kind"] == "copy":
                    files = list(path.iterdir())
                    expected = path / "SKILL.md"
                    if files != [expected] or hashlib.sha256(expected.read_bytes()).hexdigest() != item.get("sha256"):
                        warnings.append(f"Edited skill preserved: {path.name}")
                        continue
                    expected.unlink()
                    path.rmdir()
                else:
                    warnings.append(f"Changed binding preserved: {path.name}")
                    continue
                removed.append(str(path))
            if record.get("apply_mcp") and client in {"codex", "gemini-cli"}:
                target = self.home_dir / (".codex/config.toml" if client == "codex" else ".gemini/settings.json")
                if target.exists():
                    old = target.read_bytes().decode("utf-8")
                    if client == "codex":
                        text = update_codex_toml(old, None)
                    else:
                        data = json.loads(old)
                        data.get("mcpServers", {}).pop("recallvault", None)
                        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
                    if text != old:
                        _backup(target)
                        _write_exact(target, text)
            if client == "codex" and record.get("with_resident"):
                path = self.home_dir / ".codex/AGENTS.md"
                if path.exists():
                    _write_exact(path, update_resident(path.read_bytes().decode("utf-8"), False))
            if client == "antigravity":
                plugin = self.home_dir / ".gemini/config/plugins/recall-vault"
                # No recursive deletion: unexpected user additions survive.
                for relative in ("plugin.json", "mcp_config.json", "rules/AGENTS.md"):
                    path = plugin / relative
                    if path.is_file() and not path.is_symlink():
                        path.unlink()
                for path in (plugin / "rules", plugin / "skills", plugin):
                    if path.is_dir() and not any(path.iterdir()):
                        path.rmdir()
            if not warnings:
                record_path.unlink()
            return dict(client=client, removed=removed, warnings=warnings)

    def check_bindings(self, *, probe_health: bool = True) -> dict:
        clients = []
        for client in CLIENTS:
            path = self._record_path(client)
            record = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            skills = []
            for item in record.get("skills", []):
                target = Path(item["path"])
                valid = target.is_dir() and (target / "SKILL.md").is_file()
                skills.append(dict(path=str(target), valid=valid, dangling=os.path.lexists(target) and not target.exists(), kind=_link_kind(target)))
            config_exists = False
            if client == "antigravity":
                config_exists = (self.home_dir / ".gemini/config/plugins/recall-vault/mcp_config.json").is_file()
            elif client == "codex":
                target = self.home_dir / ".codex/config.toml"
                if target.exists():
                    try:
                        config_exists = "recallvault" in tomllib.loads(target.read_text(encoding="utf-8")).get("mcp_servers", {})
                    except (ValueError, OSError):
                        pass
            elif client == "gemini-cli":
                target = self.home_dir / ".gemini/settings.json"
                if target.exists():
                    try:
                        config_exists = "recallvault" in json.loads(target.read_text(encoding="utf-8")).get("mcpServers", {})
                    except (ValueError, OSError):
                        pass
            clients.append(dict(client=client, bound=bool(record), skills=skills, skills_valid=bool(skills) and all(item["valid"] for item in skills),
                                mcp_configured=config_exists, **self.snippets(client, record.get("transport", "http"))))
        health = dict(ok=False, error="not probed")
        if probe_health:
            try:
                response = httpx.get(self.url.removesuffix("/mcp") + "/api/health", timeout=0.5, trust_env=False)
                health = dict(ok=response.status_code == 200 and response.json().get("ok") is True)
            except (httpx.HTTPError, ValueError):
                health = dict(ok=False, error="Local server unavailable")
        return dict(clients=clients, health=health, service_url=self.url)


Binder = ClientBinder


def connect(client: str, *, home_dir=None, config=None, config_file=None, **kwargs) -> dict:
    return ClientBinder(config, home_dir=home_dir, config_file=config_file).connect(client, **kwargs)


def disconnect(client: str, *, home_dir=None, config=None, config_file=None) -> dict:
    return ClientBinder(config, home_dir=home_dir, config_file=config_file).disconnect(client)


def check_bindings(*, home_dir=None, config=None, config_file=None, probe_health=True) -> dict:
    return ClientBinder(config, home_dir=home_dir, config_file=config_file).check_bindings(probe_health=probe_health)
