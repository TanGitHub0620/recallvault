"""RecallVault command line. --help never opens a vault or user profile."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import subprocess
import sys
import time
import zipfile

import httpx
import yaml

from . import __version__
from .binder import CLIENTS, ClientBinder, profile_home
from .config import config_path, load_config, masked_config_dict, save_config
from .git_ops import GitManager
from .indexer import Indexer
from .locking import VaultLock
from .mcp_server import jsonable, run_stdio
from .models import SearchQuery
from .search import SearchEngine
from .vault_fs import _atomic_write, init_vault, list_snapshots, rollback_page


def _positive(value):
    try:
        number = int(value)
        if number > 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("须为正整数")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rv", description="RecallVault：本地长期知识库、白盒检索与 MCP 服务")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", help="配置文件；也可设置 RECALLVAULT_CONFIG")
    parser.add_argument("--home-dir", help="客户端绑定用户目录；也可设置 RECALLVAULT_HOME")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="初始化知识库、配置、版本仓库与索引")
    init.add_argument("--vault")
    serve = commands.add_parser("serve", help="启动 Web 面板和 /mcp")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    serve.add_argument("--background", action="store_true")
    serve.add_argument("--print-autostart", action="store_true")
    commands.add_parser("stop", help="按进程身份安全停止后台服务")
    commands.add_parser("mcp-stdio", help="运行 MCP Stdio（stdout 仅用于协议）")
    connect = commands.add_parser("connect", help="生成或应用客户端接入配置")
    connect.add_argument("client", choices=[*CLIENTS, "custom"])
    connect.add_argument("--apply-mcp", action="store_true")
    connect.add_argument("--copy", action="store_true", dest="copy_skills")
    connect.add_argument("--transport", choices=["http", "stdio"], default="http")
    connect.add_argument("--with-resident", action="store_true")
    connect.add_argument("--target-dir")
    disconnect = commands.add_parser("disconnect", help="只移除本程序管理的绑定")
    disconnect.add_argument("client", choices=[*CLIENTS, "custom"])
    for name, help_text in (("status", "查看知识库与 Git 状态"), ("doctor", "检查本地运行环境"), ("reindex", "从 Markdown 完整重建缓存"), ("sync", "Git pull --rebase 与 push")):
        commands.add_parser(name, help=help_text)
    backup = commands.add_parser("backup", help="创建排除 Git/缓存的 ZIP 备份")
    backup.add_argument("--output")
    restore = commands.add_parser("restore", help="安全恢复 ZIP，保留被覆盖文件的快照")
    restore.add_argument("zip")
    rollback = commands.add_parser("rollback", help="列出快照，或用 --snapshot 恢复")
    rollback.add_argument("page_id")
    rollback.add_argument("--snapshot")
    search = commands.add_parser("search", help="检索 Wiki、活动与收件箱")
    search.add_argument("query")
    search.add_argument("--trace", action="store_true")
    search.add_argument("--type", action="append", dest="types")
    search.add_argument("--workstream", default="")
    search.add_argument("--top-k", type=int)
    harvest = commands.add_parser("harvest", help="增量采集本地会话，脱敏后放入收件箱")
    harvest.add_argument("--source", action="append", choices=["antigravity", "codex"], dest="sources")
    harvest.add_argument("--since", help="采集窗口：24h、7d、日期、时间戳或 all")
    harvest.add_argument("--dry-run", action="store_true")
    harvest.add_argument("--mark-seen", action="store_true")
    harvest.add_argument("--limit", type=_positive)
    harvest.add_argument("--antigravity-dir")
    harvest.add_argument("--codex-dir")
    maintain = commands.add_parser("maintain", help="机械维护、备份轮转与待审周报草稿")
    maintain.add_argument("--backup", action="store_true")
    maintain.add_argument("--keep-backups", type=_positive)
    maintain.add_argument("--reindex", action="store_true")
    maintain.add_argument("--no-fill-summary", action="store_true")
    maintain.add_argument("--weekly-report", action="store_true")
    maintain.add_argument("--dry-run", action="store_true")
    maintain.add_argument("--status", action="store_true", help="只读查看维护与采集状态")
    return parser


def _emit(value, *, error=False):
    print(json.dumps(jsonable(value), ensure_ascii=False, indent=2), file=sys.stderr if error else sys.stdout)


def _process_stamp(pid: int) -> str | None:
    """OS creation identity protects stop against stale/recycled PID files."""
    if pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return None
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            if kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
                return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
        finally:
            kernel.CloseHandle(handle)
    else:
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        except (OSError, IndexError):
            return None
    return None


def _health(config) -> dict:
    try:
        host = "[::1]" if config.server.host == "::1" else config.server.host
        result = httpx.get(f"http://{host}:{config.server.port}/api/health", timeout=0.5, trust_env=False)
        return result.json() if result.status_code == 200 else {"ok": False}
    except (ValueError, httpx.HTTPError):
        return dict(ok=False)


def _serve(args, cfg, cfg_file):
    host, port = args.host or cfg.server.host, args.port if args.port is not None else cfg.server.port
    if host not in {"127.0.0.1", "localhost", "::1"} or not 1 <= port <= 65535:
        raise ValueError("服务必须使用合法回环地址与端口")
    executable = Path(sys.executable)
    pythonw = executable.with_name("pythonw.exe")
    # The venv console interpreter with DETACHED_PROCESS preserves redirected
    # logs and has no console window. Use pythonw for printed login commands.
    if not args.background and os.name == "nt" and pythonw.is_file():
        executable = pythonw
    command = [str(executable), "-m", "recallvault.cli", "--config", str(cfg_file), "serve", "--host", host, "--port", str(port)]
    if args.print_autostart:
        task_command = subprocess.list2cmdline([*command, "--background"])
        _emit(dict(command=subprocess.list2cmdline(["schtasks", "/Create", "/TN", "RecallVault", "/SC", "ONLOGON", "/TR", task_command, "/F"])))
        return 0
    if args.background:
        pid_file = cfg_file.parent / "server.pid"
        if pid_file.exists():
            old = json.loads(pid_file.read_text(encoding="utf-8"))
            if _process_stamp(old.get("pid", 0)) == old.get("stamp") and old.get("stamp"):
                raise ValueError("后台服务已存在，请先 rv stop")
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        token = secrets.token_hex(16)
        kwargs = dict(env={**os.environ, "RECALLVAULT_SERVER_TOKEN": token}, stdin=subprocess.DEVNULL,
                      creationflags=(subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0)
        if os.name != "nt":
            kwargs["start_new_session"] = True
        with (cfg_file.parent / "server.log").open("ab") as log:
            process = subprocess.Popen(command, stdout=log, stderr=log, **kwargs)
        record = dict(pid=process.pid, stamp=_process_stamp(process.pid), token=token, port=port, host=host, config=str(cfg_file))
        _atomic_write(pid_file, json.dumps(record) + "\n")
        # Check the exact instance, not an unrelated service occupying the port.
        deadline = time.monotonic() + 10
        probe_cfg = cfg.model_copy(deep=True)
        probe_cfg.server.host, probe_cfg.server.port = host, port
        while time.monotonic() < deadline and process.poll() is None:
            health = _health(probe_cfg)
            worker_pid = health.get("pid")
            if health.get("instance_id") == token and isinstance(worker_pid, int) and _process_stamp(worker_pid):
                # On Windows the venv redirector can launch a second interpreter
                # process. The random instance token identifies our worker;
                # persist its OS creation identity, not just the launcher's PID.
                record.update(launcher_pid=process.pid, pid=worker_pid, stamp=_process_stamp(worker_pid))
                _atomic_write(pid_file, json.dumps(record) + "\n")
                url_host = "[::1]" if host == "::1" else host
                _emit(dict(ok=True, pid=worker_pid, launcher_pid=process.pid, url=f"http://{url_host}:{port}", pid_file=str(pid_file)))
                return 0
            time.sleep(0.1)
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        pid_file.unlink(missing_ok=True)
        raise ValueError("后台服务未能启动，请检查配置目录的 server.log")
    cfg = cfg.model_copy(deep=True)
    cfg.server.host, cfg.server.port = host, port
    import uvicorn
    from .web_app import create_app
    uvicorn.run(create_app(cfg, config_file=cfg_file), host=host, port=port, log_level="warning")
    return 0


def _stop(cfg_file: Path) -> dict:
    pid_file = cfg_file.parent / "server.pid"
    if not pid_file.exists():
        return dict(ok=True, stopped=False, reason="No managed background service")
    record = json.loads(pid_file.read_text(encoding="utf-8"))
    pid, expected = record.get("pid", 0), record.get("stamp")
    actual = _process_stamp(pid)
    if actual is None:
        pid_file.unlink()
        return dict(ok=True, stopped=False, reason="Stale PID file removed")
    if pid == os.getpid() or not expected or expected != actual or record.get("config") != str(cfg_file):
        raise ValueError("PID 身份不匹配，拒绝终止其他进程")
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 5
    while _process_stamp(pid) == actual and time.monotonic() < deadline:
        time.sleep(0.05)
    if _process_stamp(pid) == actual:
        raise ValueError("服务进程尚未退出，保留 PID 文件以便诊断")
    pid_file.unlink(missing_ok=True)
    return dict(ok=True, stopped=True, pid=pid)


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = _parser().parse_args(argv)
    try:
        cfg_file = config_path(args.config).resolve()
        if sys.stdout is None or sys.stderr is None:
            # pythonw deliberately exposes None streams even when inherited
            # handles are redirected. Uvicorn logging needs real text streams.
            cfg_file.parent.mkdir(parents=True, exist_ok=True)
            log = (cfg_file.parent / "server.log").open("a", encoding="utf-8", buffering=1)
            sys.stdout = sys.stdout or log
            sys.stderr = sys.stderr or log
        if args.command == "stop":
            _emit(_stop(cfg_file))
            return 0
        if args.command != "init" and not cfg_file.exists():
            raise ValueError("配置不存在，请先 rv init 并指定 --vault")
        cfg = load_config(cfg_file)
        if args.command == "init":
            if args.vault:
                cfg.vault.path = str(Path(args.vault).resolve())
            root = init_vault(cfg.vault.path)
            cfg.vault.path = str(root)
            save_config(cfg, cfg_file)
            git = GitManager(root, cfg.git)
            setup = git.ensure_repo()
            commit = dict(committed=False, git_available=git.git_available)
            if setup["ok"]:
                paths = [path for path in root.rglob("*") if path.is_file() and path.relative_to(root).parts[0] not in {".git", ".cache"}]
                commit = git.commit_paths(paths, "vault", "initialize", "RecallVault")
            _emit(dict(ok=True, vault=str(root), config=str(cfg_file), git=commit, index=Indexer(root).reindex()))
            return 0
        if args.command == "serve":
            return _serve(args, cfg, cfg_file)
        if args.command == "mcp-stdio":
            run_stdio(cfg.vault.path, cfg)
            return 0
        if args.command in {"connect", "disconnect"}:
            binder = ClientBinder(cfg, home_dir=profile_home(args.home_dir), config_file=cfg_file)
            result = binder.connect(args.client, apply_mcp=args.apply_mcp, copy_skills=args.copy_skills, transport=args.transport,
                                    with_resident=args.with_resident, target_dir=args.target_dir) if args.command == "connect" else binder.disconnect(args.client)
            _emit(result)
            return 0
        root = Path(cfg.vault.path).resolve()
        if args.command == "harvest":
            from .maintenance import harvest_sessions
            _emit(harvest_sessions(root, cfg, sources=args.sources, since=args.since, dry_run=args.dry_run,
                                  mark_seen=args.mark_seen, limit=args.limit, home_dir=args.home_dir, config_file=cfg_file,
                                  antigravity_dir=args.antigravity_dir, codex_dir=args.codex_dir))
        elif args.command == "maintain":
            from .maintenance import get_maintenance_status, run_maintenance
            result = get_maintenance_status(root, cfg, home_dir=args.home_dir, config_file=cfg_file) if args.status else run_maintenance(
                root, cfg, backup=args.backup, keep_backups=args.keep_backups, reindex=args.reindex,
                fill_summary=not args.no_fill_summary, weekly_report=args.weekly_report, dry_run=args.dry_run,
                config_file=cfg_file, home_dir=args.home_dir)
            _emit(result)
        elif args.command == "doctor":
            with sqlite3.connect(":memory:") as connection:
                connection.execute("CREATE VIRTUAL TABLE probe USING fts5(body)")
            git = GitManager(root, cfg.git)
            _emit(dict(ok=sys.version_info >= (3, 13) and root.is_dir(), python=sys.version.split()[0], sqlite=sqlite3.sqlite_version,
                       fts5=True, vault_exists=root.is_dir(), git_available=git.git_available, git_executable=git.executable,
                       server=_health(cfg), config=str(cfg_file), models=dict(embedding=bool(cfg.models.embedding.url and cfg.models.embedding.model), reranker=bool(cfg.models.reranker.url and cfg.models.reranker.model))))
        elif args.command == "status":
            indexer = Indexer(root)
            indexer.sync_incremental()
            _emit(dict(config=masked_config_dict(cfg), stats=indexer.get_stats(), git=GitManager(root, cfg.git).status(), server=_health(cfg)))
        elif args.command == "search":
            result = SearchEngine(root, cfg).recall_query(SearchQuery(query=args.query, types=args.types or [], workstream=args.workstream,
                top_k=args.top_k if args.top_k is not None else cfg.retrieval.top_k))
            data = result.model_dump(mode="json")
            if not args.trace:
                data.pop("trace", None)
            _emit(data)
        elif args.command == "reindex":
            indexer = Indexer(root)
            result = indexer.reindex()
            from .models_client import EmbeddingClient
            vectors = indexer.sync_embeddings(EmbeddingClient(cfg.models.embedding))
            _emit(dict(index=result, embeddings=vectors))
        elif args.command == "sync":
            result = GitManager(root, cfg.git).sync()
            _emit(result)
            return 0 if result["ok"] else 1
        elif args.command == "backup":
            destination = Path(args.output) if args.output else cfg_file.parent / "backups" / ("recallvault-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".zip")
            if not args.output and destination.resolve().is_relative_to(root):
                destination = root.parent / (root.name + "-backups") / destination.name
            _emit(dict(ok=True, path=str(GitManager(root, cfg.git).create_backup(destination))))
        elif args.command == "restore":
            git = GitManager(root, cfg.git)
            with VaultLock(root):
                paths = git.restore_backup(args.zip)
                index = Indexer(root).reindex()
                commit = git.commit_paths([*paths, root / "INDEX.md"], "vault", "restore", Path(args.zip).name) if cfg.git.auto_commit else dict(committed=False)
            _emit(dict(ok=True, restored=[str(path) for path in paths], index=index, git=commit))
        elif args.command == "rollback":
            if not args.snapshot:
                _emit(dict(page_id=args.page_id, snapshots=[str(path) for path in list_snapshots(root, args.page_id)]))
            else:
                with VaultLock(root):
                    path = rollback_page(root, args.page_id, args.snapshot)
                    index = Indexer(root).reindex()
                    git = GitManager(root, cfg.git)
                    commit = git.commit_paths([path, root / "INDEX.md"], "vault", "rollback", args.page_id) if cfg.git.auto_commit else dict(committed=False)
                _emit(dict(ok=True, path=str(path), index=index, git=commit))
        return 0
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, zipfile.BadZipFile, yaml.YAMLError):
        # Validation and filesystem errors may contain input secrets. Keep the
        # CLI boundary generic; storage credential findings never echo values.
        _emit(dict(ok=False, error="操作失败：请检查参数、配置、路径、凭据脱敏及服务状态"), error=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
