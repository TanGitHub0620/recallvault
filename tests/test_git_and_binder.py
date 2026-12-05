import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tomllib
from types import SimpleNamespace

import httpx
import pytest
import yaml

from recallvault import binder
from recallvault.binder import ClientBinder, SKILL_NAMES, SKILLS_DIR, resolve_rv_executable, update_codex_toml, update_resident
from recallvault.config import AppConfig, save_config
from recallvault.git_ops import GitManager
from recallvault.models import PageType
from recallvault.vault_fs import init_vault, list_snapshots, read_page, write_page

RV = resolve_rv_executable()


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE", "RECALLVAULT_HOME"):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setenv("RECALLVAULT_CONFIG", str(home / ".recallvault/config.yaml"))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    config = tmp_path / "git-global"
    config.write_text("[core]\n\thooksPath = " + (tmp_path / "no-hooks").as_posix() + "\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.file.allow")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "always")


@pytest.fixture
def setup(tmp_path):
    vault = init_vault(tmp_path / "vault")
    home = tmp_path / "home"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    cfg = AppConfig(vault={"path": str(vault)}, server={"port": port}, git={"enabled": False, "auto_commit": False})
    path = home / ".recallvault/config.yaml"
    save_config(cfg, path)
    return vault, cfg, path, home


def run_cli(path, *args, expect=0):
    result = subprocess.run([str(RV), "--config", str(path), *map(str, args)], capture_output=True, text=True, encoding="utf-8", timeout=40)
    assert result.returncode == expect, (result.stdout, result.stderr)
    return json.loads(result.stdout or result.stderr)


def source_hashes():
    return {name: hashlib.sha256((SKILLS_DIR / name / "SKILL.md").read_bytes()).hexdigest() for name in SKILL_NAMES}


@pytest.fixture
def executable_layout(tmp_path, monkeypatch):
    def configure(platform="nt", scripts=None, user_scripts=None, path_result=None):
        python = tmp_path / "python" / ("python.exe" if platform == "nt" else "python")
        python.parent.mkdir(exist_ok=True)
        python.touch()
        monkeypatch.setattr(sys, "executable", str(python))
        # Patch the binder's platform view, never os.name globally: Path must
        # keep the host platform's implementation on both Windows and Linux.
        monkeypatch.setattr(binder, "os", SimpleNamespace(name=platform))

        def get_path(key, scheme=None):
            assert key == "scripts"
            if scheme == "nt_user":
                if user_scripts is None:
                    raise KeyError(scheme)
                return str(user_scripts)
            assert scheme is None
            return str(scripts) if scripts is not None else None

        monkeypatch.setattr(binder.sysconfig, "get_path", get_path)
        monkeypatch.setattr(binder.shutil, "which", lambda name: (path_result or {}).get(name))
        return python

    return configure


def entrypoint(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("synthetic entry point\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("platform,name", [("nt", "rv.exe"), ("posix", "rv")])
def test_resolve_rv_prefers_python_sibling(executable_layout, tmp_path, platform, name):
    scripts = tmp_path / "other-scripts"
    fallback = entrypoint(scripts / name)
    python = executable_layout(platform, scripts=scripts, path_result={name: str(fallback)})
    expected = entrypoint(python.with_name(name))
    assert resolve_rv_executable() == expected


@pytest.mark.parametrize("platform,name", [("nt", "rv.exe"), ("posix", "rv")])
def test_resolve_rv_uses_sysconfig_scripts(executable_layout, tmp_path, platform, name):
    scripts = tmp_path / "installed-scripts"
    executable_layout(platform, scripts=scripts)
    expected = entrypoint(scripts / name)
    assert resolve_rv_executable() == expected


def test_resolve_rv_windows_global_scripts_and_binder_snippet(executable_layout, tmp_path):
    python = executable_layout(scripts=tmp_path / "missing-scheme")
    expected = entrypoint(python.parent / "Scripts" / "rv.exe")
    assert resolve_rv_executable() == expected
    client = ClientBinder(home_dir=tmp_path, config_file=tmp_path / "config.yaml")
    assert client.snippets("codex", "stdio")["mcp"]["command"] == str(expected)
    override = tmp_path / "custom-entrypoint"
    assert ClientBinder(home_dir=tmp_path, config_file=tmp_path / "config.yaml", rv_executable=override).rv_executable == str(override)


def test_resolve_rv_windows_user_scripts(executable_layout, tmp_path):
    user_scripts = tmp_path / "user-scripts"
    executable_layout(scripts=tmp_path / "missing", user_scripts=user_scripts)
    expected = entrypoint(user_scripts / "rv.exe")
    assert resolve_rv_executable() == expected


@pytest.mark.parametrize("path_name", ["rv.exe", "rv"])
def test_resolve_rv_path_fallback_with_unavailable_user_scheme(executable_layout, tmp_path, path_name):
    expected = entrypoint(tmp_path / "path-bin" / path_name)
    executable_layout(scripts=tmp_path / "missing", path_result={path_name: str(expected)})
    assert resolve_rv_executable() == expected


@pytest.mark.parametrize("platform,name", [("nt", "rv.exe"), ("posix", "rv")])
def test_resolve_rv_missing_installation_keeps_default(executable_layout, platform, name):
    python = executable_layout(platform)
    assert resolve_rv_executable() == python.with_name(name)


def test_resolve_rv_deduplicates_candidate_checks(executable_layout, tmp_path, monkeypatch):
    python = executable_layout(scripts=tmp_path / "python", path_result={"rv.exe": str(tmp_path / "python" / "rv.exe")})
    checks = []

    def missing(path):
        checks.append(path)
        return False

    monkeypatch.setattr(Path, "is_file", missing)
    assert resolve_rv_executable() == python.with_name("rv.exe")
    assert checks == [python.with_name("rv.exe"), python.parent / "Scripts" / "rv.exe"]


@pytest.mark.parametrize("transport", ["http", "stdio"])
@pytest.mark.parametrize("copy_skills", [False, True])
def test_antigravity_native_plugin_and_safe_disconnect(setup, transport, copy_skills):
    vault, cfg, path, home = setup
    before = source_hashes()
    binder = ClientBinder(cfg, home_dir=home, config_file=path)
    result = binder.connect("antigravity", transport=transport, copy_skills=copy_skills)
    plugin = Path(result["plugin_path"])
    assert plugin == home / ".gemini/config/plugins/recall-vault"
    assert json.loads((plugin / "plugin.json").read_text(encoding="utf-8"))["name"] == "recall-vault"
    entry = json.loads((plugin / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["recallvault"]
    if transport == "http":
        assert entry["url"] == f"http://127.0.0.1:{cfg.server.port}/mcp"
    else:
        assert Path(entry["command"]).is_file() and entry["args"] == ["--config", str(path), "mcp-stdio"]
    assert len((plugin / "rules/AGENTS.md").read_bytes()) <= 2048
    assert {child.name for child in (plugin / "skills").iterdir()} == set(SKILL_NAMES)
    assert not (plugin / "skills").is_symlink()
    if os.name == "nt":
        assert not (plugin / "skills").is_junction()
    for item in result["skills"]:
        skill = Path(item["path"])
        assert (skill / "SKILL.md").is_file()
        if not copy_skills:
            assert skill.resolve() == SKILLS_DIR / skill.name
    check = binder.check_bindings(probe_health=False)
    state = next(item for item in check["clients"] if item["client"] == "antigravity")
    assert state["skills_valid"] and state["mcp_configured"]
    assert not binder.disconnect("antigravity")["warnings"]
    assert not plugin.exists() and source_hashes() == before


def test_codex_lossless_toml_backups_idempotence_and_resident(setup):
    vault, cfg, cfg_file, home = setup
    target = home / ".codex/config.toml"
    target.parent.mkdir(parents=True)
    baseline = ('model = "existing"\r\nnote = """\r\n[mcp_servers.recallvault]\r\nnot a real table\r\n"""\r\n'
                '[mcp_servers.node_repl]\r\ncommand = "node"\r\nargs = ["native.js"]\r\n'
                '[plugins."some.plugin"]\r\nenabled = true\r\n'
                '[mcp_servers.recallvault]\r\nurl = "http://old/mcp"\r\n'
                '[mcp_servers.recallvault.env]\r\nOLD = "remove"\r\n'
                '[projects."D:/repo"]\r\ntrust_level = "trusted"\r\n')
    target.write_bytes(baseline.encode("utf-8"))
    agents = home / ".codex/AGENTS.md"
    agents.write_bytes(b"# Existing rules\r\n\r\nKeep this text.\r\n")
    before = source_hashes()
    binder = ClientBinder(cfg, home_dir=home, config_file=cfg_file)
    result = binder.connect("codex", apply_mcp=True, copy_skills=True, with_resident=True)
    assert Path(result["backup"]).read_bytes() == baseline.encode()
    parsed = tomllib.loads(target.read_text(encoding="utf-8"))
    original = tomllib.loads(baseline)
    assert parsed["mcp_servers"]["node_repl"] == original["mcp_servers"]["node_repl"]
    assert parsed["plugins"] == original["plugins"] and parsed["projects"] == original["projects"]
    assert parsed["note"] == original["note"]
    assert parsed["mcp_servers"]["recallvault"] == {"url": binder.url}
    prefix = baseline[:baseline.index('[mcp_servers.recallvault]\r\nurl')]
    assert target.read_bytes().startswith(prefix.encode())
    assert target.read_bytes().endswith(baseline[baseline.index('[projects.') :].encode())
    first = target.read_bytes()
    binder.connect("codex", apply_mcp=True, copy_skills=True, with_resident=True)
    assert target.read_bytes() == first and len(list(target.parent.glob("config.toml.bak.*"))) == 1
    assert agents.read_bytes().startswith(b"# Existing rules\r\n\r\nKeep this text.\r\n")
    assert agents.read_text(encoding="utf-8").count("<!-- recallvault:begin -->") == 1
    assert binder.check_bindings(probe_health=False)["clients"][1]["mcp_configured"]
    assert not binder.disconnect("codex")["warnings"]
    assert "recallvault" not in tomllib.loads(target.read_text(encoding="utf-8"))["mcp_servers"]
    assert "recallvault:begin" not in agents.read_text(encoding="utf-8")
    assert source_hashes() == before


def test_codex_new_config_and_stdio_fragment(setup):
    vault, cfg, path, home = setup
    binder = ClientBinder(cfg, home_dir=home, config_file=path)
    result = binder.connect("codex", apply_mcp=True, transport="stdio")
    server = tomllib.loads((home / ".codex/config.toml").read_text(encoding="utf-8"))["mcp_servers"]["recallvault"]
    assert server["command"] == str(RV) and server["args"][-1] == "mcp-stdio"
    assert Path(result["backup"]).read_bytes() == b""
    binder.disconnect("codex")


def test_gemini_settings_merge_and_custom_skill_root(setup, tmp_path):
    vault, cfg, path, home = setup
    settings = home / ".gemini/settings.json"
    settings.parent.mkdir(parents=True)
    original = {"theme": "dark", "mcpServers": {"other": {"command": "other-server"}}}
    settings.write_text(json.dumps(original), encoding="utf-8")
    binder = ClientBinder(cfg, home_dir=home, config_file=path)
    result = binder.connect("gemini-cli", apply_mcp=True, copy_skills=True)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["theme"] == "dark" and data["mcpServers"]["other"] == original["mcpServers"]["other"]
    assert data["mcpServers"]["recallvault"]["httpUrl"] == binder.url
    assert Path(result["backup"]).is_file()
    binder.disconnect("gemini-cli")
    target = tmp_path / "custom-skills"
    binder.connect("custom", target_dir=target, copy_skills=True)
    assert all((target / name / "SKILL.md").is_file() for name in SKILL_NAMES)
    binder.disconnect("custom")
    assert not any(target.iterdir())


def test_noninvasive_opencode_and_dsh_snippets(setup):
    vault, cfg, path, home = setup
    binder = ClientBinder(cfg, home_dir=home, config_file=path)
    for transport in ("http", "stdio"):
        opencode = binder.connect("opencode", transport=transport)
        entry = json.loads(opencode["config_snippet"])["mcp"]["servers"]["recallvault"]
        assert entry["type"] == ("remote" if transport == "http" else "local")
        dsh = binder.connect("deepseek-harness", transport=transport)
        entry = json.loads(dsh["config_snippet"])
        assert entry["name"] == "@deepseek-ai/dsh-mcp-client"
        assert entry["config"]["serverName"] == "recallvault"
        assert entry["config"]["transport"] == ("streamable-http" if transport == "http" else "stdio")
    assert not (home / ".config/opencode").exists() and not (home / ".dsh").exists()


def test_binder_refuses_foreign_plugin_and_edited_copy(setup):
    vault, cfg, path, home = setup
    binder = ClientBinder(cfg, home_dir=home, config_file=path)
    plugin = home / ".gemini/config/plugins/recall-vault"
    plugin.mkdir(parents=True)
    foreign = plugin / "plugin.json"
    foreign.write_text('{"name":"foreign"}', encoding="utf-8")
    with pytest.raises(FileExistsError):
        binder.connect("antigravity")
    assert foreign.read_text(encoding="utf-8") == '{"name":"foreign"}'
    binder.connect("codex", copy_skills=True)
    copied = home / ".codex/skills/kb-memory/SKILL.md"
    copied.write_text("user-edited skill", encoding="utf-8")
    result = binder.disconnect("codex")
    assert result["warnings"] and copied.read_text(encoding="utf-8") == "user-edited skill"
    assert all((SKILLS_DIR / name / "SKILL.md").is_file() for name in SKILL_NAMES)


def test_dangling_junction_detection_and_disconnect_use_only_link(setup, tmp_path):
    vault, cfg, path, home = setup
    fake = tmp_path / "skill-source"
    for name in SKILL_NAMES:
        (fake / name).mkdir(parents=True)
        shutil.copyfile(SKILLS_DIR / name / "SKILL.md", fake / name / "SKILL.md")
    binder = ClientBinder(cfg, home_dir=home, config_file=path, skills_dir=fake)
    binder.connect("codex")
    removed_source = fake / "kb-memory"
    assert removed_source.resolve().is_relative_to(tmp_path.resolve())
    shutil.rmtree(removed_source)
    state = next(item for item in binder.check_bindings(probe_health=False)["clients"] if item["client"] == "codex")
    assert not state["skills_valid"] and any(item["dangling"] for item in state["skills"])
    binder.disconnect("codex")
    assert (fake / "kb-capture/SKILL.md").is_file()


def test_toml_inline_conflict_and_resident_marker_errors_are_safe():
    with pytest.raises(ValueError):
        update_codex_toml('mcp_servers.recallvault = {url="old"}\n', '[mcp_servers.recallvault]\nurl="new"')
    with pytest.raises(ValueError):
        update_resident("<!-- recallvault:begin --> incomplete", True)


def test_all_four_skills_have_standard_frontmatter_and_required_workflows():
    for name in SKILL_NAMES:
        text = (SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8")
        metadata = yaml.safe_load(text.split("---", 2)[1])
        assert metadata["name"] == name and metadata["description"]
        assert "<REDACTED>" in text
    capture = (SKILLS_DIR / "kb-capture/SKILL.md").read_text(encoding="utf-8")
    assert all(term in capture for term in ("复盘这次项目入库", "Runbook", "Leftovers", "git log", "write_recent", "related"))
    assert "_inbox/_archive/" in (SKILLS_DIR / "kb-backfill/SKILL.md").read_text(encoding="utf-8")
    assert "一次回复" in (SKILLS_DIR / "kb-consolidate/SKILL.md").read_text(encoding="utf-8")


def test_git_missing_remains_nonfatal(setup, tmp_path, monkeypatch):
    vault, cfg, path, home = setup
    monkeypatch.setenv("PATH", str(tmp_path / "no-programs"))
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path / "no-programs"))
    manager = GitManager(vault, {"executable": str(tmp_path / "absent.exe")})
    assert not manager.git_available
    assert not manager.ensure_repo()["ok"] and not manager.status()["git_available"]
    assert not manager.sync()["ok"]


@pytest.mark.skipif(shutil.which("git") is None, reason="Git is not installed")
def test_real_git_commit_status_and_local_remote_sync(setup, tmp_path):
    vault, cfg, path, home = setup
    executable = shutil.which("git")
    def git(root, *args):
        return subprocess.run([executable, *args], cwd=root, capture_output=True, text=True, encoding="utf-8", check=True, timeout=30)
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare")
    manager = GitManager(vault, {"remote": str(remote)})
    assert manager.ensure_repo()["ok"]
    paths = [item for item in vault.rglob("*") if item.is_file() and item.relative_to(vault).parts[0] not in {".git", ".cache"}]
    assert manager.commit_paths(paths, "vault", "initialize", "all")["committed"]
    assert not manager.status()["dirty"]
    git(vault, "push", "-u", "origin", "HEAD")
    other_root = tmp_path / "clone"
    git(tmp_path, "clone", str(remote), str(other_root))
    other = GitManager(other_root)
    assert other.ensure_repo()["ok"]
    (other_root / "workstreams.md").write_text("# Remote progress\n", encoding="utf-8")
    assert other.commit_paths(["workstreams.md"], "workstream", "update", "remote")["ok"]
    assert other.sync()["ok"] and manager.sync()["ok"]
    assert "Remote progress" in (vault / "workstreams.md").read_text(encoding="utf-8")


def test_cli_end_to_end_init_search_status_doctor_backup_restore_rollback(setup, tmp_path):
    vault, cfg, path, home = setup
    fresh = tmp_path / "cli-vault"
    initialized = run_cli(path, "init", "--vault", fresh)
    assert initialized["ok"] and (fresh / "INDEX.md").is_file()
    write_page(fresh, "projects/cli", title="CliSignal", workstream="alpha", sections={"Body": "first"})
    write_page(fresh, "projects/cli", sections={"Body": "second"})
    assert run_cli(path, "search", "CliSignal", "--trace", "--type", "project", "--workstream", "alpha")["hits"]
    assert run_cli(path, "status")["stats"]["documents"] >= 2
    assert run_cli(path, "doctor")["fts5"]
    backup = run_cli(path, "backup")
    assert Path(backup["path"]).is_relative_to(home)
    snapshots = run_cli(path, "rollback", "projects/cli")["snapshots"]
    assert snapshots
    assert run_cli(path, "rollback", "projects/cli", "--snapshot", snapshots[0])["ok"]
    assert "first" in read_page(fresh, "projects/cli").content
    assert run_cli(path, "restore", backup["path"])["ok"]
    assert "second" in read_page(fresh, "projects/cli").content
    assert run_cli(path, "reindex")["index"]["scanned"] >= 2
    assert not run_cli(path, "sync", expect=1)["ok"]


def test_cli_connect_and_disconnect_are_isolated(setup):
    vault, cfg, path, home = setup
    result = run_cli(path, "--home-dir", home, "connect", "codex", "--copy", "--apply-mcp", "--with-resident")
    assert result["client"] == "codex" and (home / ".codex/config.toml").is_file()
    assert run_cli(path, "disconnect", "codex")["removed"]
    assert all((SKILLS_DIR / name / "SKILL.md").is_file() for name in SKILL_NAMES)


def test_cli_autostart_is_print_only_and_stop_refuses_foreign_pid(setup):
    vault, cfg, path, home = setup
    result = run_cli(path, "serve", "--print-autostart")
    assert "schtasks" in result["command"] and "--background" in result["command"] and not (path.parent / "server.pid").exists()
    pid_file = path.parent / "server.pid"
    pid_file.write_text(json.dumps(dict(pid=os.getpid(), stamp="invalid", config=str(path))), encoding="utf-8")
    assert not run_cli(path, "stop", expect=1)["ok"]
    assert pid_file.exists()
    assert not run_cli(path, "serve", "--host", "0.0.0.0", expect=1)["ok"]


def test_cli_real_background_service_and_safe_stop(setup):
    vault, cfg, path, home = setup
    started = run_cli(path, "serve", "--background")
    try:
        assert started["ok"] and started["pid"] != os.getpid()
        response = httpx.get(f"http://127.0.0.1:{cfg.server.port}/api/health", timeout=5, trust_env=False)
        assert response.json()["pid"] == started["pid"]
    finally:
        stopped = run_cli(path, "stop")
    assert stopped["stopped"] and not (path.parent / "server.pid").exists()


def test_cli_help_without_configuration(tmp_path):
    result = subprocess.run([str(RV), "--help"], capture_output=True, text=True, encoding="utf-8", timeout=10)
    assert result.returncode == 0 and "知识库" in result.stdout and "mcp-stdio" in result.stdout
    assert not (tmp_path / "home/.recallvault/config.yaml").exists()
