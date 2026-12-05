import json
from datetime import datetime, timedelta, timezone, date
from pathlib import Path
import os

import pytest
from pydantic import ValidationError

from recallvault.config import AppConfig, MaintenanceConfig, load_config, save_config
from recallvault.indexer import Indexer, _frontmatter
from recallvault.maintenance import harvest_sessions, run_maintenance, get_maintenance_status
from recallvault.security import scan_secrets
from recallvault.vault_fs import init_vault, write_page, write_recent, list_snapshots

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path/"home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE", "RECALLVAULT_HOME"):
        monkeypatch.setenv(key, str(home))
    config_file = home/".recallvault/config.yaml"
    monkeypatch.setenv("RECALLVAULT_CONFIG", str(config_file))
    vault = init_vault(tmp_path/"vault")
    config = AppConfig(vault={"path": str(vault)}, git={"enabled": False, "auto_commit": False})
    save_config(config, config_file)
    return vault, config, home, config_file


def records(path, rows, append=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a" if append else "w", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False)+"\n")
    os.utime(path, (NOW.timestamp(), NOW.timestamp()))
    return path


def ag(env, identity="ag-one", rows=None):
    path = env[2]/".gemini/antigravity/brain"/identity/".system_generated/logs/transcript.jsonl"
    return records(path, rows if rows is not None else [
        dict(type="USER_INPUT", source="USER_EXPLICIT", content="<CONTEXT_SUMMARY>noise</CONTEXT_SUMMARY><USER_REQUEST>请记录这个项目的运行与验证方法</USER_REQUEST>", created_at=NOW.isoformat()),
        dict(type="PLANNER_RESPONSE", content="中间说明", thinking="never harvest reasoning", tool_calls=[{"name":"tool"}]),
        dict(type="PLANNER_RESPONSE", content="先初始化服务，再执行完整验收命令，最后检查每个运行结果并记录复现流程。所有步骤均需保留环境前提、执行命令和已经验证的边界说明。", thinking="never harvest reasoning", tool_calls=[]),
    ])


def cx(env, identity="cx-one", rows=None):
    path = env[2]/".codex/sessions/2026/12/04"/("rollout-"+identity+".jsonl")
    return records(path, rows if rows is not None else [
        dict(type="session_meta", payload=dict(id=identity, cwd="D:/Projects/Example", timestamp=NOW.isoformat(), originator="codex_cli")),
        user("请总结今天完成的项目验证与仍待完成的工作。"),
        assistant("正在检查中间进度。", "commentary"),
        assistant("已完成接口测试、文件校验与本地启动检查，后续需要补充真实环境的端到端验证。"),
    ])


def user(text):
    return dict(type="response_item",payload=dict(type="message",role="user",content=[dict(type="input_text",text=text)]))


def assistant(text, phase="final_answer"):
    return dict(type="response_item",payload=dict(type="message",role="assistant",phase=phase,content=[dict(type="output_text",text=text+" 应保留完整运行命令、环境前提与已验证的边界说明。")]))


def event(kind, text):
    if kind in {"agent_message", "task_complete"}:
        text += " 应保留完整运行命令、环境前提与已验证的边界说明。"
    return dict(type="event_msg",payload=dict(type=kind,**{("last_agent_message" if kind=="task_complete" else "message"):text}))


def harvest(env, **kwargs):
    return harvest_sessions(env[0],env[1],home_dir=env[2],config_file=env[3],now=NOW,**kwargs)


def maintain(env, **kwargs):
    return run_maintenance(env[0],env[1],home_dir=env[2],config_file=env[3],now=NOW,**kwargs)


def status(env):
    return get_maintenance_status(env[0],env[1],home_dir=env[2],config_file=env[3])


def state(env):
    return json.loads((env[0]/".cache/maintenance_state.json").read_text(encoding="utf-8"))


def disk(root):
    return {str(path.relative_to(root)):path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_config_backward_compatible_and_validated(env):
    env[3].write_text("vault:\n  path: isolated\n",encoding="utf-8")
    assert load_config(env[3]).maintenance==MaintenanceConfig()
    assert MaintenanceConfig(harvest_sources=["codex","codex","antigravity"]).harvest_sources==["codex","antigravity"]
    for patch in (dict(harvest_sources=["unknown"]),dict(keep_backups=0),dict(recent_warn_kb=0),dict(harvest_default_window_hours=8761),dict(harvest_max_chars_per_note=499),dict(typo=True)):
        with pytest.raises(ValidationError): MaintenanceConfig(**patch)
    save_config(env[1],env[3])
    assert load_config(env[3])==env[1]


def test_dry_run_redacts_previews_without_any_writes(env):
    ag(env);path=cx(env)
    records(path,[event("task_complete",'最终回复中 password="synthetic-credential" 已处理，所有记录应先脱敏。')],append=True)
    before=disk(env[0])
    result=harvest(env,since="all",dry_run=True)
    assert result["harvested_count"]==2 and result["redacted_secrets"]>=1
    assert "synthetic-credential" not in json.dumps(result) and "never harvest reasoning" not in json.dumps(result)
    assert disk(env[0])==before
    assert all(not scan_secrets(item["content"]) for item in result["items"])


def test_both_sources_incremental_final_priority_and_metadata(env):
    ag(env);path=cx(env)
    result=harvest(env,since="all")
    assert result["harvested_count"]==2
    text="\n".join(item["content"] for item in result["items"])
    assert all(word not in text for word in ("中间说明","中间进度","noise"))
    assert len([row for row in Indexer(env[0]).all_documents() if row["source"]=="inbox"])==2
    assert harvest(env)["harvested_count"]==0
    records(path,[user("请继续记录新完成的第二轮验证结果。"),event("task_complete","第二轮验证检查了所有边界情况，并完成本地隔离环境的回归测试与结果核对。")],append=True)
    result=harvest(env)
    assert result["harvested_count"]==1 and "第二轮" in result["items"][0]["content"]
    current=state(env)["sessions"]["codex:cx-one"]
    assert current["cwd"]=="D:/Projects/Example" and current["last_line"]==6
    assert {"path","mtime_ns","size","last_line","cwd","last_entry_ts","content_hash","harvested_at","inbox_id"}<=current.keys()


def test_incremental_keeps_payload_id_and_mark_seen_advances(env):
    path=cx(env,"filename",[dict(type="session_meta",payload=dict(id="actual-id",cwd="D:/Example")),user("完整用户请求"*10),assistant("完整助手回复"*20)])
    assert harvest(env,since="all",mark_seen=True)["marked_seen_count"]==1
    assert not list((env[0]/"_inbox").glob("*.md"))
    records(path,[user("第二次请求"*10),assistant("第二次回复"*20)],append=True)
    assert harvest(env)["harvested_count"]==1
    assert list(state(env)["sessions"])==["codex:actual-id"]
    assert harvest(env)["harvested_count"]==0


@pytest.mark.parametrize("source",["antigravity","codex"])
def test_auto_jobs_noise_subagents_short_missing_assistant_advance(env,source):
    if source=="antigravity":
        ag(env,rows=[dict(type="USER_INPUT",source="USER_EXPLICIT",content="[RecallVault-Auto] 每日采集"),dict(type="PLANNER_RESPONSE",content="应跳过的自动回复"*20)])
    else: cx(env,rows=[event("user_message","[RecallVault-Auto] 每日采集"),event("task_complete","应跳过的自动回复"*20)])
    result=harvest(env,since="all")
    assert result["harvested_count"]==0 and result["skipped_count"]==1
    assert next(iter(state(env)["sessions"].values()))["last_line"]==2
    ag(env,"subagent",[dict(type="USER_INPUT",source="SYSTEM",content="subagent"),dict(type="PLANNER_RESPONSE",content="background")])
    ag(env,"short",[dict(type="USER_INPUT",source="USER_EXPLICIT",content="你好"),dict(type="PLANNER_RESPONSE",content="你好")])
    ag(env,"no-answer",[dict(type="USER_INPUT",source="USER_EXPLICIT",content="没有助手回复"*20)])
    assert harvest(env,since="all")["skipped_count"]==3


def test_codex_boilerplate_event_duplicates_and_final_priority(env):
    text="请记录事件消息与普通响应之间的去重验证方法。"
    rows=[user(value) for value in ("# AGENTS.md instructions\nrules","<environment_context>noise</environment_context>","<INSTRUCTIONS>noise</INSTRUCTIONS>","<turn_aborted>")]
    rows += [event("user_message",text),user(text),event("agent_message","中间阶段"),assistant("最终答案：同轮消息应去重，只有最终结论进入收件箱，并且仍需人工整理确认。"),event("task_complete","最终答案：同轮消息应去重，只有最终结论进入收件箱，并且仍需人工整理确认。")]
    cx(env,rows=rows)
    body=harvest(env,since="all")["items"][0]["content"]
    assert body.count(text)==1 and body.count("最终答案")==1 and "中间阶段" not in body


def test_antigravity_tool_fallback_and_noise_stripping(env):
    ag(env,rows=[dict(type="USER_INPUT",source="USER_EXPLICIT",content="<ADDITIONAL_METADATA>ignore</ADDITIONAL_METADATA>请记录项目复现的操作步骤与验证结论。"),
        dict(type="PLANNER_RESPONSE",content="早期工具说明",tool_calls=[{}]),dict(type="GENERIC",content="generic noise"),
        dict(type="PLANNER_RESPONSE",content="最后的工具说明需要保留：先检查环境与配置，再逐项执行测试并核对全部运行结果，记录环境前提和已经验证的全部边界。",tool_calls=[{}])])
    text=harvest(env,since="all")["items"][0]["content"]
    assert all(word not in text for word in ("早期工具说明","ignore","generic noise")) and "最后的工具说明" in text


def test_rewritten_file_hash_deduplicates(env):
    path=ag(env);harvest(env,since="all")
    with path.open("ab") as stream: stream.write(b"\n")
    assert harvest(env,since="all")["harvested_count"]==0
    path.write_bytes(path.read_bytes().rstrip()+b"\n")
    assert harvest(env,since="all")["harvested_count"]==0
    assert len(list((env[0]/"_inbox").glob("*.md")))==1


def test_invalid_oversized_partial_lines_and_note_truncation(env):
    path=cx(env,rows=[dict(type="session_meta",payload=dict(id="broken",cwd="D:/Demo"))])
    with path.open("ab") as stream: stream.write(b"{bad}\n"+b"x"*(2*1024*1024+10)+b"\n")
    records(path,[user("坏行之后的有效请求"*10),assistant("坏行之后的有效回复"*20)],append=True)
    with path.open("ab") as stream: stream.write(b'{"type":')
    result=harvest(env,since="all")
    assert result["harvested_count"]==1 and len(result["warnings"])>=2
    assert next(iter(state(env)["sessions"].values()))["last_line"]==5
    env[1].maintenance.harvest_max_chars_per_note=500
    rows=[]
    for number in range(20):
        rows.extend([dict(type="USER_INPUT",source="USER_EXPLICIT",content=f"用户轮次{number} "+"用户输入"*200),dict(type="PLANNER_RESPONSE",content=f"助手轮次{number} "+"验证结果"*300)])
    ag(env,rows=rows)
    item=harvest(env,since="all")["items"][0]
    assert len(item["content"])<=500 and all(text in item["content"] for text in ("用户轮次0","用户轮次19","助手轮次19","省略 18 轮"))


@pytest.mark.parametrize("since",["24h","7d","30m","2026-12-01","2026-12-04T00:00:00Z","all"])
def test_since_windows(env,since):
    ag(env);assert harvest(env,since=since,dry_run=True)["harvested_count"]==1


def test_shutdown_catchup_limit_and_corrupt_state_stat_only_status(env,monkeypatch):
    from recallvault import maintenance, vault_fs
    first,second=ag(env,"first"),ag(env,"second")
    old=NOW-timedelta(days=3)
    for path in (first,second): os.utime(path,(old.timestamp(),old.timestamp()))
    vault_fs._atomic_write(env[0]/".cache/maintenance_state.json",json.dumps(dict(version=1,sessions={},last_harvest_at=(old-timedelta(hours=1)).isoformat())))
    assert harvest(env,limit=1)["harvested_count"]==1 and harvest(env,limit=1)["harvested_count"]==1
    path=env[0]/".cache/maintenance_state.json";path.write_text("{bad",encoding="utf-8")
    monkeypatch.setattr(maintenance,"_parse_session",lambda *a,**k:pytest.fail("status must not parse sessions"))
    before=disk(env[0]);result=status(env)
    assert result["pending_harvest_estimate"]==dict(antigravity=2,codex=0,total=2) and result["warnings"]
    assert disk(env[0])==before


def test_source_links_not_followed_and_batch_commit_never_confirms(env,tmp_path,monkeypatch):
    from recallvault import maintenance
    source=ag(env);cx(env)
    outside=tmp_path/"outside";outside.mkdir()
    records(outside/".system_generated/logs/transcript.jsonl",[
        dict(type="USER_INPUT",source="USER_EXPLICIT",content="不应越过会话目录链接的用户输入"*10),
        dict(type="PLANNER_RESPONSE",content="不应越过会话目录链接的助手回复"*20)])
    link=source.parents[2].parent/"escape"
    try: link.symlink_to(outside,target_is_directory=True)
    except OSError:
        if os.name!="nt": raise
        import _winapi
        _winapi.CreateJunction(str(outside),str(link))
    calls=[];original=maintenance.vault_fs.submit_inbox
    def submit(*args,**kwargs):
        assert kwargs["confirm_no_secret"] is False
        return original(*args,**kwargs)
    monkeypatch.setattr(maintenance.vault_fs,"submit_inbox",submit)
    monkeypatch.setattr(maintenance.GitManager,"commit_paths",lambda self,paths,*args:calls.append(list(paths)) or dict(ok=True,committed=True))
    env[1].git.auto_commit=True
    assert harvest(env,since="all")["harvested_count"]==2 and len(calls)==1 and len(calls[0])==2
    assert len(state(env)["sessions"])==2


def test_maintenance_normalizes_snapshots_dates_candidates_summary_weekly(env):
    vault=env[0];page=write_page(vault,"projects/legacy",title="旧格式",sections={"Leftovers":"- [ ] 验证迁移"})
    path=Path(page.file_path)
    path.write_bytes(b"\xef\xbb\xbf"+path.read_bytes().replace(b"created:",b"dates: {first: 2026-01-01, last: 2026-12-01}\ncreated:").replace(b"\n",b"\r\n"))
    (vault/"persona.md").write_bytes(b"\xef\xbb\xbf# Persona\r\n\r\n## Preferences\r\n\r\n- prefer facts\r\n")
    write_recent(vault,"完成第一项验证",entry_date="2026-12-03",workstream="学习")
    write_recent(vault,"完成第二项验证",entry_date="2026-12-04",workstream="学习")
    (vault/"candidates.md").write_text("# Candidates\n\n## Candidates\n\n"
        "- <!-- rule:a1 scope:global status:candidate --> 同一条\n- <!-- rule:a2 scope:global status:candidate --> 同一条\n"
        "- <!-- rule:a3 scope:coding status:candidate --> 同一条\n- <!-- rule:a4 scope:global status:promoted --> 同一条\n"
        "\x60\x60\x60\n- <!-- rule:a5 scope:global status:candidate --> 同一条\n\x60\x60\x60\n",encoding="utf-8")
    result=maintain(env,reindex=True,weekly_report=True)
    assert result["ok"] and result["index"]
    assert b"\r" not in path.read_bytes() and not path.read_bytes().startswith(b"\xef\xbb\xbf") and "dates:" not in path.read_text(encoding="utf-8")
    assert list_snapshots(vault,"projects/legacy") and list_snapshots(vault,"persona.md")
    text=(vault/"candidates.md").read_text(encoding="utf-8")
    assert "rule:a2 " not in text and all("rule:"+i in text for i in ("a1","a3","a4","a5"))
    summary=(vault/"recent/2026-12.md").read_text(encoding="utf-8")
    assert all(text in summary for text in ("活动条目：2","活跃天数：2","待每周复盘补充结论"))
    assert result["recent_files"][0]["weeks"][0]["week"]=="2026-W49"
    assert result["recent_files"][0]["weeks"][0]["workstreams"]=={"学习":2}
    report=Path(result["weekly_report_path"])
    assert report.name=="weekly-review-2026-W49.md" and "| 1 |" in report.read_text(encoding="utf-8")
    assert _frontmatter(report.read_text(encoding="utf-8"))[0]["source"]=="weekly-review"
    maintain(env,weekly_report=True)
    assert len(list((vault/"_inbox").glob("weekly-review-*.md")))==1 and state(env)["last_maintain_at"]==NOW.isoformat()


def test_dry_maintain_nonempty_summary_and_status_are_nonmutating(env):
    vault=env[0];write_recent(vault,"验证全部测试",entry_date="2026-12-04")
    path=vault/"recent/2026-12.md"
    path.write_text(path.read_text(encoding="utf-8").replace("## Summary","## Summary\n\n已确认的既有结论"),encoding="utf-8")
    before=disk(vault);result=maintain(env,backup=True,weekly_report=True,dry_run=True,reindex=True)
    assert disk(vault)==before and result["backup_planned"] and not (env[3].parent/"backups").exists()
    maintain(env)
    assert "已确认的既有结论" in path.read_text(encoding="utf-8") and "待每周复盘补充结论" not in path.read_text(encoding="utf-8")
    before=disk(vault);status(env);assert disk(vault)==before


def test_iso_year_week_oversized_backups_rotation_and_fallback(env):
    write_recent(env[0],"跨年验证"*500,entry_date="2027-01-01",workstream="跨年")
    env[1].maintenance.recent_warn_kb=1
    result=status(env)
    assert result["oversized_recent"] and result["recent_files"][0]["weeks"][0]["week"]=="2026-W53"
    assert result["recent_files"][0]["weeks"][0]["date_from"]=="2026-12-28"
    directory=env[3].parent/"backups";directory.mkdir(parents=True)
    (directory/"personal.zip").write_bytes(b"keep")
    for number in range(3):
        path=directory/f"recallvault-20260101-000000-00000{number}.zip";path.write_bytes(b"old");os.utime(path,(number+1,number+1))
    result=maintain(env,backup=True,keep_backups=2)
    assert len(result["pruned_backups"])==2 and (directory/"personal.zip").exists() and status(env)["backups"]["count"]==2
    from recallvault.maintenance import _backup_directory
    assert _backup_directory(env[0],env[0]/"config.yaml")==env[0].parent/(env[0].name+"-backups")
    with pytest.raises(ValueError): maintain(env,backup=True,backup_dir=env[0]/"bad")


def test_automation_status_and_pending_counts_read_only(env):
    ag(env);cx(env)
    folder=env[2]/".gemini/config/sidecars/recallvault-daily";folder.mkdir(parents=True)
    (folder/"sidecar.json").write_text(json.dumps(dict(id="daily",display_name="每日采集",description="安全采集",args=["0 22 * * *"])),encoding="utf-8")
    (folder/"user_config.json").write_text('{"enabled":true}',encoding="utf-8")
    before=disk(env[2]);result=status(env)
    assert result["pending_harvest_estimate"]["total"]==2
    assert result["automations"]==[dict(id="daily",display_name="每日采集",description="安全采集",schedule="0 22 * * *",enabled=True)] and disk(env[2])==before
    harvest(env,since="all")
    assert status(env)["inbox"]==dict(total_pending=2,auto_harvest=2,weekly_review=0,manual=0) and status(env)["pending_harvest_estimate"]["total"]==0


def test_maintenance_auto_commit_selects_changed_files_only(env,monkeypatch):
    from recallvault import maintenance
    write_recent(env[0],"验证输入输出",entry_date="2026-12-04");env[1].git.auto_commit=True
    calls=[]
    monkeypatch.setattr(maintenance.GitManager,"commit_paths",lambda self,paths,*args:calls.append((list(paths),args)) or dict(ok=True,committed=True))
    maintain(env)
    assert len(calls)==1 and calls[0][1]==("vault","maintain","2026-12-04")
    assert all(".cache" not in path.parts for path in calls[0][0])
    maintain(env);assert len(calls)==1


def test_mcp_bounded_activity_and_vault_only_maintenance_context(env,monkeypatch):
    from recallvault.mcp_server import build_mcp_instructions
    from recallvault.search import SearchEngine
    from recallvault import maintenance
    write_recent(env[0],"超长活动 "*1000,entry_date=date.today())
    write_recent(env[0],"短条目仍然可见",entry_date=date.today())
    ag(env);harvest(env,since="all")
    monkeypatch.setattr(maintenance,"_sessions",lambda *a,**k:pytest.fail("MCP must not scan personal folders"))
    text=build_mcp_instructions(env[0],env[1],SearchEngine(env[0],env[1]))
    recent=text.split("## 近七天活动\n")[1].split("\n\n## 整理提醒")[0]
    assert all(len(line)<=140 for line in recent.splitlines()) and "…" in recent and "短条目仍然可见" in recent
    assert "维护：" in text and "待整理收件箱" in text and len(text)<=4000


def test_cli_commands_help_validation_and_status(env,capsys):
    from recallvault.cli import main
    ag(env)
    for args in (["--help"],["harvest","--help"],["maintain","--help"]):
        with pytest.raises(SystemExit) as result: main(args)
        assert result.value.code==0
    capsys.readouterr()
    prefix=["--config",str(env[3]),"--home-dir",str(env[2])]
    assert main([*prefix,"harvest","--since","all","--dry-run","--source","antigravity"])==0
    assert json.loads(capsys.readouterr().out)["harvested_count"]==1
    assert main([*prefix,"harvest","--since","all","--mark-seen"])==0;capsys.readouterr()
    before=disk(env[0]);assert main([*prefix,"maintain","--status"])==0
    assert json.loads(capsys.readouterr().out)["tracked_sessions_count"]==1 and disk(env[0])==before
    assert main([*prefix,"maintain","--weekly-report","--backup"])==0
    assert json.loads(capsys.readouterr().out)["weekly_report_path"]
    for args in (["harvest","--limit","0"],["maintain","--keep-backups","0"]):
        with pytest.raises(SystemExit) as result: main(args)
        assert result.value.code==2


def test_harvest_normal_writes_are_redacted_and_greeting_only_is_noise(env):
    secret="sk-proj-"+"aB3cD4"*8
    ag(env,rows=[dict(type="USER_INPUT",source="USER_EXPLICIT",content="请检查配置中的凭据 "+secret+" 并记录完整项目验证过程。"),
                dict(type="PLANNER_RESPONSE",content='完成检查，password="synthetic-local-value" 应先脱敏。所有接口、文件和运行结果都需要逐项核对并验证正确。')])
    ag(env,"greeting",[dict(type="USER_INPUT",source="USER_EXPLICIT",content="你好"),
                      dict(type="PLANNER_RESPONSE",content="欢迎使用，这是无实质内容的欢迎回复。"*20)])
    result=harvest(env,since="all")
    assert result["harvested_count"]==1 and result["skipped_count"]==1 and result["redacted_secrets"]>=2
    for path in (env[0]/"_inbox").glob("*.md"):
        text=path.read_text(encoding="utf-8")
        assert secret not in text and "synthetic-local-value" not in text and not scan_secrets(text)


def test_no_index_or_lock_created_by_status_or_dry_run(env,tmp_path):
    vault=tmp_path/"empty";vault.mkdir()
    assert not list(vault.iterdir())
    get_maintenance_status(vault,env[1],home_dir=env[2])
    run_maintenance(vault,env[1],dry_run=True,home_dir=env[2])
    assert not list(vault.iterdir())


def test_cli_corrupt_yaml_never_prints_source_credentials(env,capsys):
    from recallvault.cli import main
    path=env[0]/"wiki/projects/broken.md"
    path.write_text("---\ntitle: [Authorization: Bearer synthetic-private-value\n---\nbody\n",encoding="utf-8")
    result=main(["--config",str(env[3]),"--home-dir",str(env[2]),"maintain"])
    output=capsys.readouterr()
    assert result==1 and "synthetic-private-value" not in output.err+output.out
    assert json.loads(output.err)["ok"] is False


def test_real_git_harvest_then_maintenance_commits_only_job_paths(env):
    import shutil
    if not shutil.which("git"):
        pytest.skip("Git executable is unavailable")
    from recallvault.git_ops import GitManager
    env[1].git.enabled=True
    env[1].git.auto_commit=True
    git=GitManager(env[0],env[1].git)
    assert git.ensure_repo()["ok"]
    git._run("config","user.name","Maintenance Test")
    git._run("config","user.email","maintenance@example.invalid")
    git._run("add",".")
    assert git._run("commit","-m","initialize isolated fixture").returncode==0
    unrelated=env[0]/"unrelated.txt";unrelated.write_text("preserve unrelated staged edit",encoding="utf-8")
    git._run("add","unrelated.txt")
    ag(env)
    assert harvest(env,since="all")["git"]["committed"]
    assert "unrelated.txt" in git._run("diff","--cached","--name-only").stdout
    write_recent(env[0],"验证维护的真实版本提交",entry_date="2026-12-04")
    result=maintain(env,weekly_report=True)
    assert result["git"]["committed"]
    assert ".cache/" not in git._run("show","--pretty=","--name-only","HEAD").stdout
    assert "unrelated.txt" in git._run("diff","--cached","--name-only").stdout


def directory_link(link, target):
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        import _winapi
        _winapi.CreateJunction(str(target), str(link))


@pytest.mark.parametrize("source", ["antigravity", "codex"])
def test_session_root_link_allowed_nested_links_rejected_and_old_cursors_reused(env, tmp_path, source):
    from recallvault import maintenance
    original = ag(env) if source == "antigravity" else cx(env)
    physical = env[2]/(".gemini/antigravity/brain" if source == "antigravity" else ".codex/sessions")
    alias = tmp_path/"session-root-link"
    directory_link(alias, physical)
    setattr(env[1].maintenance, "antigravity_brain_dir" if source=="antigravity" else "codex_sessions_dir", str(alias))
    foreign = tmp_path/"foreign"
    rows = [dict(type="USER_INPUT", source="USER_EXPLICIT", content="不应采集的外部对话"*20), dict(type="PLANNER_RESPONSE", content="不应采集的外部回复"*20)] if source=="antigravity" else [user("外部会话"*20), assistant("外部回复"*20)]
    records(foreign/(".system_generated/logs/transcript.jsonl" if source=="antigravity" else "rollout-foreign.jsonl"), rows)
    directory_link(physical/"nested-escape", foreign)
    pattern = "transcript.jsonl" if source=="antigravity" else "rollout-*.jsonl"
    assert list(maintenance._safe_files(alias, pattern)) == []
    assert list(maintenance._safe_files(alias, pattern, allow_root_link=True)) == [original.resolve()]
    assert harvest(env, sources=[source], since="all")["harvested_count"] == 1
    saved = state(env)
    entry = next(iter(saved["sessions"].values()))
    entry["path"] = str(alias/original.relative_to(physical))
    maintenance.vault_fs._atomic_write(env[0]/".cache/maintenance_state.json", json.dumps(saved))
    assert status(env)["pending_harvest_estimate"]["total"] == 0
    assert harvest(env, sources=[source])["harvested_count"] == 0
    rows = [dict(type="USER_INPUT", source="USER_EXPLICIT", content="新的用户验证请求"*20), dict(type="PLANNER_RESPONSE", content="新的完整验证回答"*20)] if source=="antigravity" else [user("新的用户验证请求"*20), assistant("新的完整验证回答"*20)]
    records(original, rows, append=True)
    assert harvest(env, sources=[source])["harvested_count"] == 1
    assert len(state(env)["sessions"]) == 1


def test_sidecars_root_link_is_read_only_and_backup_vault_links_stay_forbidden(env, tmp_path):
    from recallvault import maintenance
    physical = tmp_path/"sidecars-physical"
    task = physical/"recallvault-daily"
    task.mkdir(parents=True)
    (task/"sidecar.json").write_text(json.dumps(dict(id="daily", display_name="每日采集", args=["0 22 * * *"])), encoding="utf-8")
    (task/"user_config.json").write_text('{"enabled":false}', encoding="utf-8")
    alias = env[2]/".gemini/config/sidecars"
    directory_link(alias, physical)
    foreign = tmp_path/"foreign-task"
    foreign.mkdir()
    (foreign/"sidecar.json").write_text('{"id":"foreign"}', encoding="utf-8")
    directory_link(physical/"recallvault-escape", foreign)
    before = disk(physical)
    tasks = status(env)["automations"]
    assert len(tasks)==1 and tasks[0]["id"]=="daily" and tasks[0]["enabled"] is False
    assert disk(physical)==before
    assert list(maintenance._vault_files(alias, ("*/*.json",)))==[]
    assert maintenance._backups(alias)==[]
    with pytest.raises(ValueError):
        maintenance._backup_directory(env[0], backup_dir=alias)
    with pytest.raises(ValueError):
        maintenance._backup_directory(env[0], backup_dir=alias/"nested")


@pytest.mark.parametrize("message,expected", [
    ("System recovered DUE TO SERVER RESTART; confirm health", "真实最终回答"),
    ("后台任务已完成，请更新结果", "正常通知后的最终更新"),
])
def test_antigravity_restart_health_never_overwrites_but_ordinary_notifications_can_update(env,message,expected):
    from recallvault.maintenance import _parse_session
    path=ag(env, rows=[
        dict(type="USER_INPUT",source="USER_EXPLICIT",content="真实用户问题"),
        dict(type="PLANNER_RESPONSE",content="真实最终回答",tool_calls=[]),
        dict(type="SYSTEM_MESSAGE",content=message),
        dict(type="PLANNER_RESPONSE",content="正常通知后的最终更新",tool_calls=[]),
        dict(type="USER_INPUT",source="USER_EXPLICIT",content="下一次真实用户问题"),
        dict(type="PLANNER_RESPONSE",content="新用户问题的真实回答",tool_calls=[]),
    ])
    turns, cursor=_parse_session("antigravity",path,0,{},[])
    assert turns[0]["assistant"]==expected
    assert turns[1]["assistant"]=="新用户问题的真实回答" and cursor["last_line"]==6
