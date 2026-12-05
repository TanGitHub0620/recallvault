"""Deterministic local collection and maintenance; importing performs no I/O.

Collectors never execute session instructions or promote harvested material.
Dry runs and status queries do not instantiate the writable search index.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat

import yaml

from . import vault_fs
from .binder import profile_home
from .config import AppConfig, config_path
from .git_ops import GitManager
from .indexer import Indexer, _frontmatter, recent_entries
from .locking import VaultLock
from .search import SearchEngine
from .security import assert_no_secrets, redact_secrets

MAX_LINE_BYTES = 2 * 1024 * 1024


def _now(value=None):
    value = value or datetime.now(timezone.utc)
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, datetime.min.time())
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _timestamp(value):
    try:
        return _now(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except (TypeError, ValueError, OverflowError):
        return None


def _cutoff(since, state, config, now):
    if since == "all":
        return datetime.min.replace(tzinfo=timezone.utc)
    if since:
        match = re.fullmatch(r"(\d+)([mhd])", since)
        if match:
            return now - timedelta(seconds=int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]])
        result = _timestamp(since)
        if result is None:
            raise ValueError("Invalid collection window")
        return result
    last = _timestamp(state.get("last_harvest_at"))
    cutoff = last - timedelta(minutes=5) if last else now - timedelta(hours=config.maintenance.harvest_default_window_hours)
    deferred = _timestamp(state.get("pending_since"))
    return min(cutoff, deferred) if deferred else cutoff


def _empty_state():
    return dict(version=1, last_harvest_at="", last_harvest_summary={},
                last_maintain_at="", last_maintain_summary={}, sessions={})


def _state_path(root):
    return vault_fs._safe_path(root, ".cache/maintenance_state.json")


def _load_state(root, warnings):
    path = _state_path(root)
    if not path.exists():
        return _empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("sessions"), dict):
            raise ValueError()
        for key, session in data["sessions"].items():
            if not isinstance(key, str) or not isinstance(session, dict) or not isinstance(session.get("path"), str):
                raise ValueError()
            for field in ("mtime_ns", "size", "last_line"):
                if not isinstance(session.get(field), int) or session[field] < 0:
                    raise ValueError()
        return {**_empty_state(), **data}
    except (OSError, UnicodeError, ValueError):
        warnings.append("维护状态文件损坏或不可读，已按空状态处理。")
        return _empty_state()


def _clean(value):
    if isinstance(value, str):
        return redact_secrets(value)[0]
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return value


def _save_state(root, state):
    text = json.dumps(_clean(state), ensure_ascii=False, indent=2) + "\n"
    assert_no_secrets(text)
    vault_fs._atomic_write(_state_path(root), text)


def _linked(path):
    if path.is_symlink():
        return True
    return os.name == "nt" and bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _safe_files(directory, pattern, *, allow_root_link=False):
    """Resolve an explicitly allowed scan root; never traverse nested links."""
    directory = Path(directory).absolute()
    if not directory.is_dir() or (not allow_root_link and _linked(directory)):
        return
    root = directory.resolve()
    if not root.is_dir():
        return
    for folder, children, names in os.walk(root, followlinks=False):
        children[:] = sorted(name for name in children if not _linked(Path(folder) / name))
        for name in sorted(names):
            path = Path(folder) / name
            if path.match(pattern) and not _linked(path) and path.resolve().is_relative_to(root):
                yield path


def _source_dirs(config, home_dir=None, antigravity_dir=None, codex_dir=None):
    home = profile_home(home_dir)
    return dict(antigravity=Path(antigravity_dir or config.maintenance.antigravity_brain_dir or home / ".gemini/antigravity/brain"),
                codex=Path(codex_dir or config.maintenance.codex_sessions_dir or home / ".codex/sessions"))


def _session_path_key(path):
    """Older state may retain the logical path through a relocated scan root."""
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except (ValueError, OSError):
        return os.path.normcase(str(path))


def _sessions(config, sources, warnings, **directories):
    folders = _source_dirs(config, **directories)
    found = []
    for source in sources:
        directory = folders[source]
        try:
            root = directory.resolve()
            pattern = "transcript.jsonl" if source == "antigravity" else "rollout-*.jsonl"
            for path in _safe_files(directory, pattern, allow_root_link=True):
                relative = path.relative_to(root)
                if source == "antigravity" and (len(relative.parts) != 4 or relative.parts[1:] != (".system_generated", "logs", "transcript.jsonl")):
                    continue
                try:
                    assert_no_secrets(str(path))
                    info = path.stat()
                    identity = relative.parts[0] if source == "antigravity" else path.stem.removeprefix("rollout-")
                    found.append((source, identity, path, info))
                except (OSError, ValueError):
                    warnings.append("一个会话路径不可读或包含疑似凭据，已跳过。")
        except OSError:
            warnings.append("一个会话目录不可读，已跳过。")
    return sorted(found, key=lambda item: (item[3].st_mtime_ns, str(item[2])))


def _records(path, start, warnings, cursor):
    with path.open("rb") as stream:
        line_index = 0
        while raw := stream.readline(MAX_LINE_BYTES + 1):
            index = line_index
            line_index += 1
            oversized = len(raw) > MAX_LINE_BYTES
            if oversized:
                while raw and not raw.endswith(b"\n"):
                    raw = stream.readline(MAX_LINE_BYTES + 1)
                if index >= start:
                    warnings.append("已跳过超过 2MB 的会话行。")
            if index < start:
                continue
            if oversized:
                cursor["last_line"] = line_index
                continue
            try:
                value = json.loads(raw)
            except (ValueError, UnicodeError):
                # An unfinished trailing record is retried on the next run.
                if not raw.endswith(b"\n"):
                    break
                warnings.append("已跳过无效的会话 JSON 行。")
                cursor["last_line"] = line_index
                continue
            cursor["last_line"] = line_index
            if isinstance(value, dict):
                yield value


_NOISE_TAGS = ("CONTEXT_SUMMARY", "ADDITIONAL_METADATA", "USER_SETTINGS_CHANGE", "SYSTEM_MESSAGE",
               "environment_context", "permissions instructions", "collaboration_mode", "INSTRUCTIONS", "turn_aborted")


def _user_text(text, source):
    if not isinstance(text, str):
        return ""
    if text.lstrip().startswith("# AGENTS.md instructions"):
        return ""
    if source == "antigravity":
        requests = re.findall(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.S | re.I)
        if requests:
            text = "\n".join(requests)
    for tag in _NOISE_TAGS:
        text = re.sub(r"<" + tag + r"(?:\s[^>]*)?>.*?</" + tag + r"\s*>", "", text, flags=re.S | re.I)
        text = re.sub(r"<" + tag + r"(?:\s[^>]*)?>.*\Z", "", text, flags=re.S | re.I)
    return text.strip()


def _message_text(content, allowed):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(item["text"] for item in content if isinstance(item, dict) and item.get("type") in allowed and isinstance(item.get("text"), str))


def _parse_session(source, path, start, previous, warnings):
    cursor = dict(last_line=start, cwd=previous.get("cwd", ""), last_entry_ts=previous.get("last_entry_ts", ""),
                  id="", originator=previous.get("originator", ""))
    if source == "codex" and start and not cursor["cwd"]:
        for number, record in enumerate(_records(path, 0, [], {})):
            if record.get("type") == "session_meta":
                payload = record.get("payload", {})
                if isinstance(payload, dict):
                    cursor["cwd"] = str(payload.get("cwd") or "")
                    cursor["originator"] = str(payload.get("originator") or "")
                break
            if number >= 49:
                break
    turns = []
    ignore_until_user = False
    for record in _records(path, start, warnings, cursor):
        kind = record.get("type")
        timestamp = record.get("created_at") or record.get("timestamp") or ""
        role, text, final, representation = "", "", False, kind
        if source == "antigravity":
            if kind == "SYSTEM_MESSAGE" and "due to server restart" in str(record.get("content", "")).casefold():
                ignore_until_user = True
                continue
            if kind == "USER_INPUT" and record.get("source") == "USER_EXPLICIT":
                ignore_until_user = False
                role, text = "user", record.get("content", "")
            elif kind == "PLANNER_RESPONSE" and not ignore_until_user and isinstance(record.get("content"), str):
                role, text, final = "assistant", record["content"], not record.get("tool_calls")
        else:
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            timestamp = payload.get("timestamp") or timestamp
            if kind == "session_meta":
                cursor.update(id=str(payload.get("id") or ""), cwd=str(payload.get("cwd") or cursor["cwd"]),
                              originator=str(payload.get("originator") or ""), last_entry_ts=str(timestamp))
                continue
            if kind == "response_item" and payload.get("type") == "message":
                role = payload.get("role")
                text = _message_text(payload.get("content"), {"input_text", "text"} if role == "user" else {"output_text", "text"})
                final = payload.get("phase") == "final_answer" or payload.get("channel") == "final"
                if payload.get("channel") == "analysis":
                    continue
            elif kind == "event_msg":
                event = payload.get("type")
                if event == "user_message":
                    role, text = "user", payload.get("message", "")
                elif event in {"agent_message", "task_complete"}:
                    role, text = "assistant", payload.get("last_agent_message") if event == "task_complete" else payload.get("message", "")
                    final = event == "task_complete" or payload.get("phase") == "final_answer"
        if not isinstance(text, str) or not text.strip():
            continue
        if role == "user":
            text = _user_text(text, source)
            if not text:
                continue
            if turns and turns[-1]["user"] == text and representation not in turns[-1]["representations"]:
                turns[-1]["representations"].add(representation)
                continue
            turns.append(dict(user=text, assistant="", final=False, ts=str(timestamp), representations={representation}))
        elif role == "assistant" and turns:
            if final or not turns[-1]["final"]:
                turns[-1].update(assistant=text.strip(), final=final)
        if timestamp:
            cursor["last_entry_ts"] = str(timestamp)
    return turns, cursor


def _clip(text, maximum):
    return text if len(text) <= maximum else text[:maximum-1] + "…"


def _round(turn, limit=1450):
    user = _clip(turn["user"], min(500, max(1, limit//3)))
    assistant = _clip(turn["assistant"], min(900, max(1, limit-len(user)-20)))
    return "用户：\n" + user + "\n\n助手：\n" + assistant


def _note(turns, maximum):
    blocks = [_round(turn) for turn in turns]
    selected = list(range(len(blocks)))
    if len("\n\n".join(blocks)) > maximum:
        selected = [0] if len(blocks) == 1 else [0, len(blocks)-1]
        for index in range(len(blocks)-2, 0, -1):
            if sum(len(blocks[i]) for i in [*selected, index]) + 80 < maximum:
                selected.append(index)
        selected.sort()
    omitted = len(blocks)-len(selected)
    prefix = f"（已省略 {omitted} 轮中间对话；保留首轮与最新轮。）\n\n" if omitted else ""
    budget = maximum-len(prefix)-2*len(selected)
    if sum(len(blocks[i]) for i in selected) > budget:
        body = "\n\n".join(_round(turns[i], budget//len(selected)) for i in selected)
    else:
        body = "\n\n".join(blocks[i] for i in selected)
    return (prefix + body)[:maximum]


def harvest_sessions(vault_path, config, *, sources=None, since=None, dry_run=False, mark_seen=False,
                     limit=None, home_dir=None, config_file=None, antigravity_dir=None, codex_dir=None, now=None):
    root, now = Path(vault_path).resolve(), _now(now)
    sources = config.maintenance.harvest_sources if sources is None else sources
    if any(source not in {"antigravity", "codex"} for source in sources):
        raise ValueError("Unsupported harvest source")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        raise ValueError("Limit must be positive")
    result = dict(ok=True, harvested_count=0, skipped_count=0, marked_seen_count=0, redacted_secrets=0, items=[], warnings=[], dry_run=dry_run)
    with nullcontext() if dry_run else VaultLock(root):
        state = _load_state(root, result["warnings"])
        cutoff = _cutoff(since, state, config, now)
        found = _sessions(config, list(dict.fromkeys(sources)), result["warnings"], home_dir=home_dir,
                          antigravity_dir=antigravity_dir, codex_dir=codex_dir)
        paths, deferred = [], False
        tracked_paths = {_session_path_key(value["path"]): key for key, value in state["sessions"].items()}
        for source, identity, path, info in found:
            previous_key = tracked_paths.get(_session_path_key(path), "")
            previous = state["sessions"].get(previous_key, {})
            if not previous and info.st_mtime < cutoff.timestamp():
                continue
            if previous and (previous["mtime_ns"], previous["size"]) == (info.st_mtime_ns, info.st_size):
                continue
            if limit is not None and len(result["items"]) >= limit:
                deferred = True
                break
            start = previous.get("last_line", 0) if info.st_size > previous.get("size", 0) else 0
            try:
                turns, cursor = _parse_session(source, path, start, previous, result["warnings"])
                current = path.stat()
                if (info.st_mtime_ns, info.st_size) != (current.st_mtime_ns, current.st_size):
                    result["warnings"].append("一个会话在读取期间发生变化，已留待下次重试。")
                    continue
            except (OSError, UnicodeError, ValueError):
                result["warnings"].append("一个会话无法读取，已留待下次重试。")
                continue
            identity = cursor.pop("id") or (previous_key.split(":", 1)[1] if previous_key else identity)
            if not re.fullmatch(r"[\w-]{1,160}", identity) or redact_secrets(identity)[1]:
                identity = hashlib.sha256(identity.encode()).hexdigest()[:24]
            key = source + ":" + identity
            record = {**previous, **cursor, "path": str(path), "mtime_ns": info.st_mtime_ns, "size": info.st_size,
                      "content_hash": previous.get("content_hash", ""), "harvested_at": now.isoformat(), "inbox_id": previous.get("inbox_id", "")}
            suppressed = previous.get("suppressed", False) or bool(turns and "[RecallVault-Auto]" in turns[0]["user"])
            record["suppressed"] = suppressed
            eligible = [turn for turn in turns if turn["assistant"] and (not _timestamp(turn["ts"]) or _timestamp(turn["ts"]) >= cutoff)]
            for turn in eligible:
                for field in ("user", "assistant"):
                    turn[field], count = redact_secrets(turn[field])
                    result["redacted_secrets"] += count
            content = _note(eligible, config.maintenance.harvest_max_chars_per_note) if eligible else ""
            digest = hashlib.sha256(content.encode()).hexdigest()
            substantive = any(not re.fullmatch(r"(?:你好|您好|嗨|谢谢|感谢|好的|收到|hello|hi|thanks|ok)[!！。，,.?？\s]*", turn["user"], re.I) for turn in eligible)
            meaningful = substantive and sum(len(turn["user"])+len(turn["assistant"]) for turn in eligible) >= config.maintenance.harvest_min_chars
            if mark_seen:
                result["marked_seen_count"] += 1
            elif suppressed or not eligible or not meaningful or digest == previous.get("content_hash"):
                result["skipped_count"] += 1
            else:
                title, count = redact_secrets(("Antigravity" if source == "antigravity" else "Codex") + " · " + " ".join(eligible[0]["user"].split()))
                result["redacted_secrets"] += count
                title = _clip(title, 100)
                cwd, count = redact_secrets(record["cwd"])
                record["cwd"] = cwd
                result["redacted_secrets"] += count
                project = re.sub(r"[^\w.-]", "-", cwd.replace("\\", "/").rstrip("/").split("/")[-1])[:60]
                tags = ["auto-harvest", source] + ([project] if project else [])
                preview = dict(source=source, title=title, content=content, tags=tags, source_paths=[str(path)])
                for value in (title, content, *tags, str(path)):
                    assert_no_secrets(value)
                if not dry_run:
                    item = vault_fs.submit_inbox(root, title, content, source=source, tags=tags, source_paths=[str(path)], confirm_no_secret=False)
                    Indexer(root).index_file(item.file_path)
                    paths.append(Path(item.file_path))
                    record["inbox_id"] = item.id
                    preview["inbox_id"] = item.id
                result["items"].append(preview)
                result["harvested_count"] += 1
            if content:
                record["content_hash"] = digest
            if previous_key and previous_key != key:
                state["sessions"].pop(previous_key)
            state["sessions"][key] = record
            tracked_paths[_session_path_key(path)] = key
        if not dry_run:
            result["git"] = GitManager(root, config.git).commit_paths(paths, "inbox", "harvest", now.date().isoformat()) if paths and config.git.auto_commit else dict(committed=False)
            state.update(last_harvest_at=now.isoformat(), last_harvest_summary={key: result[key] for key in ("harvested_count", "skipped_count", "marked_seen_count", "redacted_secrets")})
            state["pending_since"] = cutoff.isoformat() if deferred else ""
            _save_state(root, state)
    return _clean(result)


# Short alias for integrations that expose the CLI verb directly.
harvest = harvest_sessions


def _vault_files(root, patterns):
    if not root.is_dir() or _linked(root):
        return
    for pattern in patterns:
        for path in sorted(root.glob(pattern)):
            try:
                if path.is_file() and not _linked(path) and path.resolve().is_relative_to(root):
                    # Also reject linked intermediate directories.
                    if any(_linked(parent) for parent in path.parents if parent != root and parent.is_relative_to(root)):
                        continue
                    yield path
            except OSError:
                continue


def _recent_stats(root, config, warnings, texts=None):
    result = []
    for path in _vault_files(root, ("recent/*.md",)):
        if not re.fullmatch(r"\d{4}-\d{2}", path.stem):
            continue
        try:
            text = texts.get(path, vault_fs._lf(path.read_text(encoding="utf-8-sig"))) if texts is not None else vault_fs._lf(path.read_text(encoding="utf-8-sig"))
            entries = [entry for entry in recent_entries(text, path.stem) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry["heading"])]
            buckets = defaultdict(list)
            for entry in entries:
                day = date.fromisoformat(entry["entry_date"])
                year, week, _ = day.isocalendar()
                buckets[f"{year}-W{week:02}"].append(entry)
            weeks = []
            for week, rows in sorted(buckets.items()):
                year, number = map(int, week.split("-W"))
                monday = date.fromisocalendar(year, number, 1)
                weeks.append(dict(week=week, date_from=monday.isoformat(), date_to=(monday+timedelta(days=6)).isoformat(),
                                  entry_count=len(rows), workstreams=dict(Counter(row["workstream"] or "global" for row in rows))))
            size = len(text.encode("utf-8"))/1024 if texts is not None and path in texts else path.stat().st_size/1024
            result.append(dict(file=path.relative_to(root).as_posix(), month=path.stem, size_kb=round(size, 3),
                               entry_count=len(entries), active_days=len({row["entry_date"] for row in entries}),
                               workstreams=dict(Counter(row["workstream"] or "global" for row in entries)),
                               oversized=size >= config.maintenance.recent_warn_kb, weeks=weeks))
        except (OSError, ValueError, UnicodeError):
            warnings.append("一个月度日志不可读或日期无效，已跳过统计。")
    return result


def _backup_directory(root, config_file=None, backup_dir=None, home_dir=None):
    def checked_directory(path):
        path = Path(path).absolute()
        if any(part.exists() and _linked(part) for part in (path, *path.parents)):
            raise ValueError("Backup directory must not contain links")
        return path.resolve()
    if backup_dir is not None:
        directory = checked_directory(backup_dir)
    else:
        target = Path(config_file) if config_file else (profile_home(home_dir) / ".recallvault/config.yaml" if home_dir else config_path())
        directory = checked_directory(target.parent / "backups")
        if directory.is_relative_to(root):
            directory = checked_directory(root.parent / (root.name+"-backups"))
    if directory.is_relative_to(root):
        raise ValueError("Backup directory must be outside the vault")
    return directory


def _backups(directory):
    if not directory.is_dir() or _linked(directory):
        return []
    return sorted((path for path in directory.glob("recallvault-*.zip") if path.is_file() and not _linked(path) and path.resolve().parent == directory.resolve()),
                  key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True)


def _inbox_counts(root, warnings):
    counts = dict(total_pending=0, auto_harvest=0, weekly_review=0, manual=0)
    for path in _vault_files(root, ("_inbox/*.md",)):
        try:
            metadata, _ = _frontmatter(vault_fs._lf(path.read_text(encoding="utf-8-sig")))
            if metadata.get("status", "pending") != "pending":
                continue
            counts["total_pending"] += 1
            tags = metadata.get("tags") or []
            key = "weekly_review" if metadata.get("source") == "weekly-review" else "auto_harvest" if "auto-harvest" in tags else "manual"
            counts[key] += 1
        except (ValueError, OSError, UnicodeError, yaml.YAMLError):
            warnings.append("一个收件箱条目无法统计。")
    return counts


def _local_status(root, config):
    warnings = []
    state = _load_state(root, warnings)
    recent = _recent_stats(root, config, warnings)
    return dict(last_harvest_at=state["last_harvest_at"], last_harvest_summary=state["last_harvest_summary"],
                last_maintain_at=state["last_maintain_at"], last_maintain_summary=state["last_maintain_summary"],
                tracked_sessions_count=len(state["sessions"]), inbox=_inbox_counts(root, warnings), recent_files=recent,
                oversized_recent=[item for item in recent if item["oversized"]], warnings=warnings)


def compact_maintenance_status(vault_path, config):
    """Vault-only context for MCP: do not discover personal session folders."""
    status = _local_status(Path(vault_path).resolve(), config)
    parts = []
    if status["inbox"]["total_pending"]:
        parts.append(f"待整理收件箱 {status['inbox']['total_pending']}")
    if status["inbox"]["weekly_review"]:
        parts.append(f"待审周报 {status['inbox']['weekly_review']}")
    if status["oversized_recent"]:
        parts.append(f"超大日志 {len(status['oversized_recent'])}")
    for key, label in (("last_harvest_at", "上次采集"), ("last_maintain_at", "上次维护")):
        if status[key]:
            parts.append(label + " " + str(status[key])[:10])
    return "维护：" + "；".join(parts) if parts else ""


def _automations(home, warnings):
    directory = home / ".gemini/config/sidecars"
    result = []
    try:
        root = directory.resolve()
        for path in _safe_files(directory, "sidecar.json", allow_root_link=True):
            if not path.parent.name.startswith("recallvault-") or path.parent.parent != root:
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    continue
                user_file = path.with_name("user_config.json")
                enabled = None
                if user_file.is_file() and not _linked(user_file):
                    user = json.loads(user_file.read_text(encoding="utf-8-sig"))
                    if isinstance(user, dict):
                        enabled = user.get("enabled", user.get("is_enabled"))
                args = data.get("args") or []
                result.append(dict(id=data.get("id", path.parent.name), display_name=data.get("display_name", ""),
                                   description=data.get("description", ""), schedule=args[0] if isinstance(args, list) and args else "", enabled=enabled))
            except (ValueError, OSError, UnicodeError):
                warnings.append("一个自动化配置不可读，已跳过。")
    except OSError:
        warnings.append("自动化目录不可读。")
    return result


def get_maintenance_status(vault_path, config, *, home_dir=None, config_file=None, backup_dir=None):
    root = Path(vault_path).resolve()
    result = _local_status(root, config)
    state = _load_state(root, [])
    tracked = {_session_path_key(value["path"]): value for value in state["sessions"].values()}
    pending = dict(antigravity=0, codex=0, total=0)
    for source, _, path, info in _sessions(config, config.maintenance.harvest_sources, result["warnings"], home_dir=home_dir):
        previous = tracked.get(_session_path_key(path), {})
        if (previous.get("mtime_ns"), previous.get("size")) != (info.st_mtime_ns, info.st_size):
            pending[source] += 1
            pending["total"] += 1
    directory = _backup_directory(root, config_file, backup_dir, home_dir)
    backups = _backups(directory)
    result.update(pending_harvest_estimate=pending,
                  backups=dict(directory=str(directory), count=len(backups), latest=str(backups[0]) if backups else "", keep_backups=config.maintenance.keep_backups),
                  automations=_automations(profile_home(home_dir), result["warnings"]))
    return _clean(result)


def _deduplicate_candidates(text):
    seen, lines = set(), []
    for line, outside in vault_fs._markdown_lines(text):
        match = vault_fs._RULE.match(line.rstrip("\n")) if outside else None
        if match and match[3] == "candidate":
            key = (match[2], match[4])
            if key in seen:
                continue
            seen.add(key)
        lines.append(line)
    return "".join(lines)


def _fill_summary(text, stats):
    sections = vault_fs.parse_sections(text)
    summary = next((section for section in sections if section.heading.casefold() == "summary"), None)
    if summary and summary.content.strip():
        return text
    counts = "；".join(f"{name} {count} 条" for name, count in sorted(stats["workstreams"].items())) or "暂无记录"
    body = (f"- 活动条目：{stats['entry_count']}\n- 活跃天数：{stats['active_days']}\n"
            f"- 各主线：{counts}\n- 生成前文件大小：{stats['size_kb']:.3f} KB\n- 待每周复盘补充结论\n")
    if summary:
        summary.content = body
        return "\n\n".join((f"## {part.heading}\n\n" if part.heading else "")+part.content.strip("\n") for part in sections).rstrip()+"\n"
    return text.rstrip()+"\n\n## Summary\n\n"+body


def _weekly_text(week, recent, actions, report):
    buckets = [bucket for item in recent for bucket in item["weeks"] if bucket["week"] == week]
    counts = Counter()
    for bucket in buckets:
        counts.update(bucket["workstreams"])
    lines = [f"# 每周复盘草稿 · {week}", "", "## 本周事实索引", "",
             f"- 本周活动：{sum(bucket['entry_count'] for bucket in buckets)} 条",
             "- 各主线：" + ("；".join(f"{name} {count} 条" for name, count in sorted(counts.items())) or "暂无记录"),
             "- 超大月度日志：" + ("、".join(item["file"] for item in recent if item["oversized"]) or "无"),
             "", "## 已执行机械维护", "", *["- "+action for action in actions],
             "", "## 待确认语义提案", "", "以下提案仅供一次性审阅，未经确认不执行。", "",
             "| 编号 | 建议 | 笔记 | 依据 |", "| --- | --- | --- | --- |"]
    names = dict(compile_inbox="整理收件箱", resolve_leftovers="跟进未完成事项", extract_lesson="提炼经验", merge_pages="检查重复笔记")
    proposals = [item for item in report.proposals if not any(path.startswith("_inbox/weekly-review-") for path in item.source_paths)]
    def cell(value):
        return " ".join(str(value).split()).replace("|", "／")
    for number, proposal in enumerate(proposals, 1):
        lines.append(f"| {number} | {cell(names.get(proposal.action, proposal.action))} | {cell(proposal.title or proposal.page_id)} | {cell(proposal.rationale)} |")
    if not proposals:
        lines.append("| — | 暂无待确认提案 | | |")
    lines.extend(["", "## 复盘结论", "", "待用户确认并补充；本草稿不自动生成结论。", ""])
    text = "\n".join(lines)
    assert_no_secrets(text, confirm_no_secret=False)
    return text


def run_maintenance(vault_path, config, *, backup=False, keep_backups=None, reindex=False, fill_summary=True,
                    weekly_report=False, dry_run=False, config_file=None, backup_dir=None, home_dir=None, now=None):
    root, now = Path(vault_path).resolve(), _now(now)
    keep = config.maintenance.keep_backups if keep_backups is None else keep_backups
    if isinstance(keep, bool) or not isinstance(keep, int) or not 1 <= keep <= 200:
        raise ValueError("Backup retention must be between 1 and 200")
    result = dict(ok=True, dry_run=dry_run, changed_files=[], planned_changes=[], warnings=[],
                  backup_path="", pruned_backups=[], weekly_report_path="")
    with nullcontext() if dry_run else VaultLock(root):
        state = _load_state(root, result["warnings"])
        texts = {}
        patterns = ("wiki/*/*.md", "recent/*.md", "_inbox/*.md", "persona.md", "candidates.md", "workstreams.md", "INDEX.md")
        for path in _vault_files(root, patterns):
            try:
                original = path.read_bytes()
                text = vault_fs._lf(original.decode("utf-8-sig"))
                if path.parent.parent == root / "wiki":
                    meta, body = _frontmatter(text)
                    dates = meta.get("dates")
                    if isinstance(dates, dict):
                        meta["created"] = meta.get("created") or str(dates.get("first") or "")
                        meta["updated"] = meta.get("updated") or str(dates.get("last") or "")
                        meta.pop("dates")
                        text = vault_fs._render_frontmatter(meta, body)
                if path.name == "candidates.md" and path.parent == root:
                    text = _deduplicate_candidates(text)
                texts[path] = text
            except (OSError, UnicodeError, ValueError, yaml.YAMLError):
                result["warnings"].append("一个 Markdown 文件不可读或格式无效，已跳过。")
        recent = _recent_stats(root, config, result["warnings"], texts)
        if fill_summary:
            for item in recent:
                path = root / item["file"]
                texts[path] = _fill_summary(texts[path], item)
        changed_paths = []
        def write_change(path, text, snapshot=False):
            if path.exists() and path.read_bytes() == text.encode("utf-8"):
                return
            assert_no_secrets(text, confirm_no_secret=False)
            relative = path.relative_to(root).as_posix()
            result["planned_changes"].append(relative)
            if not dry_run:
                if snapshot and path.exists():
                    vault_fs._snapshot(root, path)
                vault_fs._atomic_write(path, text)
                changed_paths.append(path)
                result["changed_files"].append(relative)
        for path, text in texts.items():
            try:
                write_change(path, text, path.is_relative_to(root/"wiki") or path.name in {"persona.md", "workstreams.md"})
            except ValueError:
                result["warnings"].append("一个文件含疑似凭据，机械修改已阻止。")
        if dry_run:
            result.update(recent_files=recent, oversized_recent=[item for item in recent if item["oversized"]],
                          index=None, report=None, backup_planned=bool(backup), weekly_report_planned=bool(weekly_report))
            return _clean(result)
        before = (root/"INDEX.md").read_bytes() if (root/"INDEX.md").exists() else None
        # An externally edited title must not copy credentials into INDEX.md.
        assert_no_secrets("\n".join(doc.page_id+" "+doc.title for doc in vault_fs._all_pages(root)))
        vault_fs.refresh_index_md(root)
        if (root/"INDEX.md").read_bytes() != before:
            if root/"INDEX.md" not in changed_paths:
                changed_paths.append(root/"INDEX.md")
                result["changed_files"].append("INDEX.md")
        indexer = Indexer(root)
        result["index"] = indexer.reindex() if reindex else indexer.sync_incremental()
        result["recent_files"] = _recent_stats(root, config, result["warnings"])
        result["oversized_recent"] = [item for item in result["recent_files"] if item["oversized"]]
        if backup:
            directory = _backup_directory(root, config_file, backup_dir, home_dir)
            if directory.is_symlink() or (directory.exists() and _linked(directory)):
                raise ValueError("Unsafe backup directory")
            destination = directory / ("recallvault-"+now.strftime("%Y%m%d-%H%M%S-%f")+".zip")
            if destination.exists():
                raise FileExistsError("Backup name already exists")
            result["backup_path"] = str(GitManager(root, config.git).create_backup(destination))
            for old in _backups(directory)[keep:]:
                # Recheck the resolved parent immediately before deleting.
                if old.resolve().parent != directory.resolve() or _linked(old):
                    raise ValueError("Unsafe backup rotation target")
                old.unlink()
                result["pruned_backups"].append(str(old))
        report = SearchEngine(root, config).build_consolidation_report()
        result["report"] = report.model_dump(mode="json")
        if weekly_report:
            year, week, _ = now.date().isocalendar()
            week = f"{year}-W{week:02}"
            path = vault_fs._safe_path(root, f"_inbox/weekly-review-{week}.md")
            actions = [f"已规范化或更新 {len(result['changed_files'])} 个文件。", "已重建索引。" if reindex else "已同步索引。"]
            if result["backup_path"]:
                actions.append(f"已创建备份，轮转移除 {len(result['pruned_backups'])} 份旧备份。")
            body = _weekly_text(week, result["recent_files"], actions, report)
            metadata = dict(id=path.stem, title=f"每周复盘草稿 · {week}", type="note", status="pending",
                            source="weekly-review", tags=["weekly-review", "auto-maintain"],
                            created=now.date().isoformat(), updated=now.date().isoformat(), source_paths=[])
            if path.exists():
                previous, _ = _frontmatter(vault_fs._lf(path.read_text(encoding="utf-8-sig")))
                metadata["created"] = previous.get("created", metadata["created"])
            write_change(path, vault_fs._render_frontmatter(metadata, body))
            indexer.index_file(path)
            result["weekly_report_path"] = str(path)
        result["git"] = GitManager(root, config.git).commit_paths(changed_paths, "vault", "maintain", now.date().isoformat()) if changed_paths and config.git.auto_commit else dict(committed=False)
        state.update(last_maintain_at=now.isoformat(), last_maintain_summary={key: result[key] for key in ("changed_files", "backup_path", "pruned_backups", "weekly_report_path")})
        _save_state(root, state)
    return _clean(result)
