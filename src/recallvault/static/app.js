"use strict";

const $ = id => document.getElementById(id);
const node = (tag, text, cls) => {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = String(text);
  if (cls) element.className = cls;
  return element;
};
const labels = {project:"项目复盘", playbook:"操作手册", incident:"踩坑排错", decision:"选型决策", concept:"原理概念"};
const statusLabels = {active:"使用中", draft:"草稿", archived:"已归档", superseded:"已被替代", missing:"目标尚未建立"};
const sectionLabels = {Leftovers:"未完成事项", Lesson:"经验教训", Lessons:"经验教训", Overturned:"结论调整", Summary:"内容回顾", Preferences:"偏好", Principles:"原则", Constraints:"约束", Candidates:"待确认"};
const plural = {project:"projects", playbook:"playbooks", incident:"incidents", decision:"decisions", concept:"concepts"};
const state = {tab:"knowledge", category:"", pages:[], allPages:[], counts:{}, templates:[], streams:[], streamText:"", selected:null, detail:null, editing:false, isNew:false, dirty:false, preview:false, trace:[], diary:[], diaryEdit:null, inboxItem:null, graph:null};
let libraryRequest = 0, detailRequest = 0, libraryTimer;

function notice(text, error=false) {
  $("notice").textContent = text;
  $("notice").className = error ? "error" : "";
}
function empty(target, text="暂无记录") { target.replaceChildren(node("p", text, "muted")); }
function list(target, values, render, message) {
  target.replaceChildren();
  if (!values || !values.length) return empty(target, message);
  values.forEach((value, index) => target.append(render(value, index)));
}
function chip(text, cls="") { return node("span", text, "chip " + cls); }
function badge(type) { return node("span", labels[type] || "待整理", "badge type-" + (labels[type] ? type : "concept")); }
function splitValues(value) { return [...new Set(value.split(/[,，\n]/).map(text=>text.trim()).filter(Boolean))]; }
function localDate() {
  const date = new Date();
  return [date.getFullYear(), String(date.getMonth()+1).padStart(2,"0"), String(date.getDate()).padStart(2,"0")].join("-");
}
function dateLabel(value) { return value ? String(value).replace("T"," ").slice(0,16) : "尚无日期"; }
function pageTitle(pageId) { return state.allPages.find(item=>item.page_id===pageId)?.title || pageId.split("/").pop(); }
function validPageId(pageId) {
  return /^(projects|playbooks|incidents|decisions|concepts)\/[^/\\]+$/u.test(pageId) &&
    !pageId.includes("..") && !/[<>:"|?*\x00-\x1f]/.test(pageId) && !/[. ]$/.test(pageId);
}
function pageUrl(pageId) {
  if (!validPageId(pageId)) throw new Error("这条笔记链接格式不正确");
  return "/api/pages/" + pageId.split("/").map(encodeURIComponent).join("/");
}
async function api(path, method="GET", body) {
  const response = await fetch(path, {
    method, headers:body === undefined ? {} : {"Content-Type":"application/json"},
    body:body === undefined ? undefined : JSON.stringify(body)
  });
  let data;
  try { data = await response.json(); } catch { throw new Error("服务暂时没有返回有效内容，请稍后重试"); }
  if (!response.ok) {
    const error = new Error(data.error || "操作没有完成，请检查内容后重试");
    error.data = data; error.status = response.status;
    throw error;
  }
  return data;
}
function guarded(action) {
  return async event => {
    if (event) event.preventDefault();
    const control = event?.currentTarget;
    const submit = control?.tagName==="FORM" ? control.querySelector('button[type="submit"]') : control?.tagName==="BUTTON" ? control : null;
    if (submit?.disabled) return;
    if (submit) submit.disabled = true;
    try { await action(event); } catch (error) { notice(error.message || "操作失败", true); }
    finally { if (submit) submit.disabled = false; }
  };
}
function button(text, action, cls="secondary") {
  const element = node("button", text, cls);
  element.type = "button";
  element.addEventListener("click", guarded(action));
  return element;
}
function noteLink(pageId, title) {
  return button(title || pageTitle(pageId), ()=>openNote(pageId, true), "note-link");
}
function safeExternalUrl(value) {
  try {
    const url = new URL(value);
    return ["http:","https:"].includes(url.protocol) ? url.href : null;
  } catch { return null; }
}

// Markdown stays text until individual safe DOM nodes have been built.
function inline(target, text, depth=0) {
  if (depth>5) { target.append(document.createTextNode(text)); return; }
  const pattern = /(\x60+[^\x60\n]+\x60+|\[\[[^\]\n]+\]\]|\*\*[^*\n]+\*\*|__[^_\n]+__|\[[^\]\n]+\]\([^\s)]+\))/g;
  let start=0, match;
  while ((match=pattern.exec(text)) !== null) {
    target.append(document.createTextNode(text.slice(start,match.index)));
    const token=match[0];
    if (token.startsWith(String.fromCharCode(96))) {
      target.append(node("code", token.replace(/^\x60+|\x60+$/g,"")));
    } else if (token.startsWith("[[")) {
      const parts=token.slice(2,-2).split("|"), destination=parts.shift().trim();
      const pageId=destination.split("#")[0], title=parts.join("|") || pageTitle(pageId);
      if (validPageId(pageId)) target.append(button(title, ()=>openNote(pageId,true), "wiki-link"));
      else target.append(document.createTextNode(token));
    } else if (token.startsWith("**") || token.startsWith("__")) {
      const strong=node("strong"); inline(strong, token.slice(2,-2), depth+1); target.append(strong);
    } else {
      const link=/^\[([^\]]+)\]\(([^)]+)\)$/.exec(token), url=safeExternalUrl(link[2]);
      if (url) {
        const anchor=node("a", link[1]); anchor.href=url; anchor.target="_blank"; anchor.rel="noopener noreferrer"; target.append(anchor);
      } else target.append(document.createTextNode(token));
    }
    start=pattern.lastIndex;
  }
  target.append(document.createTextNode(text.slice(start)));
}
function markdown(target, content, options={}) {
  target.replaceChildren();
  const lines=String(content || "").replace(/\r\n?/g,"\n").split("\n");
  let index=0;
  const isBoundary=line=>/^\s*(#{1,6}\s|>|[-*+]\s|\d+[.)]\s|\x60{3,}|~{3,}|(?:[-*_]\s*){3,}$)/.test(line);
  while (index<lines.length) {
    const line=lines[index];
    if (!line.trim()) { index++; continue; }
    const fence=/^ {0,3}(\x60{3,}|~{3,})(.*)$/.exec(line);
    if (fence) {
      const marker=fence[1][0], minimum=fence[1].length, code=[];
      index++;
      while (index<lines.length) {
        const closing=new RegExp("^ {0,3}"+(marker==="~" ? "~" : "\\x60")+"{"+minimum+",}\\s*$");
        if (closing.test(lines[index])) { index++; break; }
        code.push(lines[index++]);
      }
      const pre=node("pre"), value=node("code",code.join("\n")); pre.append(value); target.append(pre); continue;
    }
    const heading=/^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$/.exec(line);
    if (heading) {
      const title=heading[2];
      if (!(options.title && heading[1].length===1 && title===options.title)) {
        const element=node("h"+Math.min(heading[1].length,3));
        inline(element,sectionLabels[title] || title); target.append(element);
      }
      index++; continue;
    }
    if (/^\s*(?:[-*_]\s*){3,}$/.test(line)) { target.append(node("hr")); index++; continue; }
    if (/^ {0,3}>/.test(line)) {
      const quote=[], block=node("blockquote");
      while (index<lines.length && /^ {0,3}>/.test(lines[index])) quote.push(lines[index++].replace(/^ {0,3}>\s?/,""));
      markdown(block,quote.join("\n")); target.append(block); continue;
    }
    if (/^\s*(?:[-*+]|\d+[.)])\s+/.test(line)) {
      const levels=[];
      while (index<lines.length) {
        const item=/^(\s*)([-*+]|\d+[.)])\s+(.+)$/.exec(lines[index]);
        if (!item) break;
        const indent=item[1].replace(/\t/g,"    ").length, ordered=/^\d/.test(item[2]);
        while (levels.length && indent<levels[levels.length-1].indent) levels.pop();
        if (levels.length && indent===levels[levels.length-1].indent && levels[levels.length-1].ordered!==ordered) levels.pop();
        if (!levels.length || indent>levels[levels.length-1].indent) {
          const parent=levels.length ? levels[levels.length-1].last : target, group=node(ordered?"ol":"ul");
          if (ordered) group.start=parseInt(item[2],10);
          parent.append(group); levels.push({indent,ordered,group,last:null});
        }
        const level=levels[levels.length-1], li=node("li"), task=/^\[([ xX])\]\s*(.*)$/.exec(item[3]);
        if (task) {
          li.className="task-item"; const check=node("input"); check.type="checkbox"; check.checked=task[1].toLowerCase()==="x"; check.disabled=true; check.setAttribute("aria-label",check.checked?"已完成":"未完成"); li.append(check); inline(li,task[2]);
        } else inline(li,item[3]);
        level.group.append(li); level.last=li; index++;
      }
      continue;
    }
    const paragraph=[line];
    index++;
    while (index<lines.length && lines[index].trim() && !isBoundary(lines[index])) paragraph.push(lines[index++]);
    const element=node("p"); inline(element,paragraph.join("\n")); target.append(element);
  }
}

async function showTab(name, load=true) {
  state.tab=name;
  document.querySelectorAll("[data-tab]").forEach(item=>item.setAttribute("aria-selected",String(item.dataset.tab===name)));
  ["knowledge","search","capture","graph","habits","overview"].forEach(id=>$(id).hidden=id!==name);
  if (!load) return;
  if (name==="knowledge") await loadLibrary();
  if (name==="capture") await Promise.all([loadInbox(),loadDiary()]);
  if (name==="graph") await loadGraph();
  if (name==="habits") await Promise.all([loadPersona(),loadWorkstreams()]);
  if (name==="overview") await Promise.all([loadDashboard(),loadSettings()]);
}
function allowDiscard() {
  return !state.editing || !state.dirty || window.confirm("这篇笔记还有未保存的修改，要放弃这些修改吗？");
}
function markDirty() {
  state.dirty=true;
  $("editor-dirty").textContent="有未保存的修改";
  if (state.preview) markdown($("editor-preview"),$("editor-content").value);
}
function renderCategories() {
  const categories=[["","全部"],...Object.entries(labels)];
  list($("category-filters"),categories,([type,title])=>{
    const control=button("",async()=>{
      state.category=type; await loadLibrary();
    },"category-button");
    control.setAttribute("aria-pressed",String(state.category===type));
    const name=node("span",undefined,"category-name");
    if (type) name.append(node("span",undefined,"category-dot type-"+type));
    name.append(document.createTextNode(title));
    const count=type ? state.counts[type]||0 : Object.values(state.counts).reduce((a,b)=>a+b,0);
    control.append(name,node("span",count)); return control;
  });
}
function renderLibrary() {
  renderCategories();
  $("library-count").textContent=state.pages.length+" 篇笔记";
  list($("note-list"),state.pages,page=>{
    const control=button("",()=>openNote(page.page_id), "note-card"+(page.page_id===state.selected?" selected":""));
    control.title=page.title;
    control.setAttribute("aria-current",String(page.page_id===state.selected));
    const meta=node("span",undefined,"chips"); meta.append(badge(page.type));
    if (page.status!=="active") meta.append(chip(statusLabels[page.status]||page.status,"status-"+page.status));
    const footer=node("span",undefined,"note-card-footer");
    const updated=node("span",page.updated?String(page.updated).slice(0,10):"未更新","note-card-date");
    updated.title="更新于 "+dateLabel(page.updated);
    footer.append(meta,updated);
    control.append(node("span",page.title,"note-card-title"),footer); return control;
  },"没有匹配的笔记，试试其他分类或关键词。");
}
async function loadLibrary(refreshAll=false) {
  const sequence=++libraryRequest, params=new URLSearchParams();
  if (state.category) params.set("type",state.category);
  if ($("library-query").value.trim()) params.set("q",$("library-query").value.trim());
  if ($("library-status").value) params.set("status",$("library-status").value);
  const data=await api("/api/pages?"+params.toString());
  if (sequence!==libraryRequest) return;
  state.pages=data.items; state.counts=data.counts;
  if (!params.toString()) state.allPages=data.items;
  else if (refreshAll || !state.allPages.length) {
    const all=await api("/api/pages");
    if (sequence!==libraryRequest) return;
    state.allPages=all.items;
  }
  renderLibrary();
}
function renderRelations(detail) {
  const groups=[["主动关联",detail.related],["正文链接",detail.wikilinks],["替代旧结论",detail.supersedes],["被新结论替代",detail.superseded_by],["引用了本篇",detail.backlinks],["关联到本篇",detail.related_by]];
  const target=$("note-relations"); target.replaceChildren();
  groups.forEach(([title,values])=>{
    if (!values?.length) return;
    const row=node("div",undefined,"relation-row"); row.append(node("span",title,"muted"));
    [...new Set(values)].forEach(id=>row.append(noteLink(id))); target.append(row);
  });
  if (!target.childElementCount) empty(target,"还没有关联。编辑时选择相关笔记，或在正文中插入双链。");
}
function renderNote(detail) {
  const page=detail.page;
  $("note-empty").hidden=true; $("note-reading").hidden=false; $("note-editor").hidden=true;
  $("note-title").textContent=page.title;
  $("note-meta").replaceChildren(badge(page.type),chip(statusLabels[page.status]||page.status,"status-"+page.status));
  if (page.workstream) $("note-meta").append(chip(page.workstream));
  $("note-meta").append(chip("更新于 "+dateLabel(page.updated)));
  $("note-tags").replaceChildren(...(page.tags||[]).map(tag=>chip("#"+tag)));
  markdown($("note-body"),page.content,{title:page.title});
  renderRelations(detail);
  $("archive-note").textContent=page.status==="archived"?"恢复使用":"归档";
  const extra=$("note-extra").querySelector("div"); extra.replaceChildren();
  extra.append(node("p","笔记链接："+page.page_id),node("p","创建于 "+dateLabel(page.created)));
  if (page.aliases?.length) extra.append(node("p","别名："+page.aliases.join("、")));
  if (page.source_paths?.length) page.source_paths.forEach(path=>extra.append(node("p","来源："+path)));
  renderLibrary();
}
function scrollToPanel(element) {
  const rect=element.getBoundingClientRect();
  if (window.innerWidth<=760 || rect.top<0 || rect.top>window.innerHeight*.45) {
    element.scrollIntoView({behavior:"smooth",block:"start"});
  }
}
async function openNote(pageId, reveal=false, options={}) {
  if (!allowDiscard()) return;
  const alreadyOpen=state.tab==="knowledge" && state.selected===pageId && !$("note-reading").hidden;
  const sequence=++detailRequest;
  const detail=await api(pageUrl(pageId));
  if (sequence!==detailRequest) return;
  state.editing=false; state.dirty=false; state.selected=pageId; state.detail=detail;
  if (reveal) {
    state.category=""; $("library-query").value=""; $("library-status").value="";
    await showTab("knowledge",false); await loadLibrary(true);
  }
  renderNote(detail);
  if (options.scroll!==false) {
    const reading=$("note-reading");
    scrollToPanel(reading);
    reading.classList.remove("reading-pulse");
    void reading.offsetWidth;
    reading.classList.add("reading-pulse");
  }
  notice(alreadyOpen && options.scroll!==false ? "当前已打开："+detail.page.title+"（已定位到正文）" : "已打开："+detail.page.title);
}
function renderPicker(targetId, selected, self="") {
  const target=$(targetId), choices=state.allPages.filter(page=>page.page_id!==self).map(page=>({id:page.page_id,title:page.title,type:page.type}));
  selected.filter(id=>!choices.some(page=>page.id===id) && id!==self).forEach(id=>choices.push({id,title:pageTitle(id)}));
  list(target,choices,page=>{
    const label=node("label",undefined,"choice-item"), input=node("input"); input.type="checkbox"; input.value=page.id; input.checked=selected.includes(page.id);
    input.addEventListener("change",markDirty); label.append(input,node("span",page.title)); return label;
  },"还没有其他笔记；保存后可继续添加关联。");
}
function pickerValues(id) { return [...$(id).querySelectorAll('input:checked')].map(input=>input.value); }
function previewEditor(enabled) {
  state.preview=enabled;
  $("editor-write-tab").setAttribute("aria-pressed",String(!enabled));
  $("editor-preview-tab").setAttribute("aria-pressed",String(enabled));
  $("editor-text-wrap").hidden=enabled; $("editor-preview").hidden=!enabled;
  if (enabled) markdown($("editor-preview"),$("editor-content").value);
}
async function startEditor(isNew) {
  if (!allowDiscard()) return;
  await loadLibrary(true);
  if (!isNew && !state.detail) return;
  state.isNew=isNew; state.editing=true; state.dirty=false;
  const page=isNew ? {title:"",type:"concept",workstream:"",status:"active",tags:[],aliases:[],related:[],supersedes:[],content:state.templates.find(item=>item.type==="concept")?.content||""} : state.detail.page;
  $("note-empty").hidden=true; $("note-reading").hidden=true; $("note-editor").hidden=false;
  $("editor-heading").textContent=isNew?"新建笔记":"编辑笔记";
  $("editor-kicker").textContent=isNew?"写下新的经验":"继续完善这篇经验";
  for (const key of ["title","type","workstream","status","content"]) $("editor-"+key).value=page[key]||"";
  $("editor-tags").value=(page.tags||[]).join("，"); $("editor-aliases").value=(page.aliases||[]).join("，");
  $("editor-type").disabled=!isNew; $("editor-type-note").hidden=isNew;
  $("editor-slug").value=""; $("editor-slug").disabled=!isNew; $("editor-dirty").textContent="尚无新修改";
  renderPicker("related-picker",page.related||[],isNew?"":state.selected);
  renderPicker("supersedes-picker",page.supersedes||[],isNew?"":state.selected);
  previewEditor(false); await showTab("knowledge",false);
  scrollToPanel($("note-editor"));
  $("editor-title").focus({preventScroll:true});
}
async function saveNote() {
  const body={title:$("editor-title").value.trim(),type:$("editor-type").value,status:$("editor-status").value,workstream:$("editor-workstream").value.trim(),tags:splitValues($("editor-tags").value),aliases:splitValues($("editor-aliases").value),related:pickerValues("related-picker"),supersedes:pickerValues("supersedes-picker"),content:$("editor-content").value};
  if (state.isNew && $("editor-slug").value.trim()) body.slug=$("editor-slug").value.trim();
  notice("正在保存笔记…");
  const result=await api(state.isNew?"/api/pages":pageUrl(state.selected),state.isNew?"POST":"PUT",body);
  state.dirty=false; state.editing=false;
  await loadLibrary(true); await loadWorkstreams(); await openNote(result.page.page_id,true);
  notice("笔记已保存");
}
async function showHistory() {
  if (!state.selected) return;
  const detail=await api(pageUrl(state.selected)), pageId=state.selected;
  list($("snapshot-list"),detail.snapshots,snapshot=>{
    const card=node("div",undefined,"snapshot-item"), info=node("div");
    info.append(node("strong",snapshot.created_label),node("p",Math.ceil(snapshot.size/1024)+" KB","muted"));
    card.append(info,button("恢复到此版本",async()=>{
      if (!window.confirm("确定恢复到 "+snapshot.created_label+" 吗？当前版本会先保存为快照。")) return;
      const restored=await api(pageUrl(pageId)+"/rollback","POST",{snapshot:snapshot.name});
      state.detail=restored; $("history-dialog").close(); await loadLibrary(true); await openNote(pageId); notice("历史版本已恢复，恢复前的正文仍可在历史中找到");
    })); return card;
  },"还没有历史版本。保存编辑后的笔记时会自动留存。");
  $("history-dialog").showModal();
}

const traceLabels = {sync:"同步文件",exact:"精确匹配",fts:"全文检索",vector:"语义检索",fusion:"合并结果",graph:"扩展关联",rerank:"结果精排",final:"筛选与整理",filters:"条件筛选",index_sync:"同步文件",exact_match:"精确匹配",fts_recall:"全文检索",vector_recall:"语义检索",rrf_fusion:"合并结果",graph_expansion:"扩展关联",reranking:"结果精排",dedup:"去重与整理"};
function friendlyWarning(value) {
  if (/Some Markdown files/.test(value)) return "部分笔记格式需要检查，可展开检索依据查看详情。";
  if (/not configured|no .*model|missing.*configuration|disabled|not enabled/i.test(value)) return "可选语义模型未启用，已使用本地检索。";
  if (/timeout|timed out/i.test(value)) return "可选模型响应较慢，已使用可用的本地结果。";
  if (/embedding|rerank|vector|provider|request|http/i.test(value)) return "可选模型暂时不可用，已使用本地结果；详情见检索依据。";
  return /[\u3400-\u9fff]/.test(value) ? value : "部分检索步骤已降级，详情见检索依据。";
}
function renderTrace() {
  list($("search-trace"),state.trace,stage=>{
    const card=node("article",undefined,"trace-stage"), head=node("div",undefined,"section-head tight");
    const stageName=traceLabels[stage.name] || "检索步骤";
    head.append(node("h3",stageName+" · "+stage.name),node("span",stage.duration_ms+" 毫秒 · "+stage.input_count+" → "+stage.output_count,"muted"));
    card.append(head);
    if (stage.details.reason) card.append(node("p",stage.details.reason,"muted"));
    const candidates=stage.details.candidates||[];
    if (!candidates.length) { card.append(node("p","本步骤没有候选条目。","muted")); return card; }
    const wrap=node("div",undefined,"table-wrapper"), table=node("table"), thead=node("thead"), row=node("tr");
    ["页面","分数","依据或淘汰原因","结果"].forEach(text=>row.append(node("th",text))); thead.append(row); table.append(thead);
    const body=node("tbody");
    candidates.slice(0,200).forEach(candidate=>{
      const tr=node("tr");
      tr.append(node("td",candidate.page_id||""),node("td",Number(candidate.score||0).toFixed(5)),node("td",candidate.reason||""),node("td",candidate.kept?"入围":"淘汰",candidate.kept?"kept":"dropped")); body.append(tr);
    });
    table.append(body); wrap.append(table); card.append(wrap);
    if (candidates.length>200) card.append(node("p","候选较多，表格展示前 200 条。","muted"));
    return card;
  },"搜索后会展示完整的八阶段检索依据。");
}
async function searchNotes() {
  notice("正在查找相关经验…");
  const type=$("search-type").value;
  const data=await api("/api/search","POST",{query:$("search-query").value,types:type?[type]:[],workstream:$("search-workstream").value.trim(),top_k:Number($("search-top-k").value),include_activities:$("search-activities").checked});
  $("search-warnings").textContent=[...new Set(data.warnings.map(friendlyWarning))].join(" ");
  list($("search-hits"),data.hits,hit=>{
    const card=node("article",undefined,"card hit-card"), meta=node("div",undefined,"chips");
    if (hit.source==="wiki") meta.append(badge(hit.metadata.type));
    else meta.append(chip(hit.source==="recent"?"进展日记":"收件箱"));
    if (hit.metadata.workstream) meta.append(chip(hit.metadata.workstream));
    card.append(meta,node("h3",hit.title||pageTitle(hit.page_id)));
    const excerpt=node("div",undefined,"markdown"); markdown(excerpt,hit.content); card.append(excerpt);
    card.append(button(hit.source==="wiki"?"打开这篇笔记 →":"打开这条记录 →",async()=>{
      if (hit.source==="wiki") return openNote(hit.page_id,true);
      if (hit.source==="inbox") {
        await showTab("capture");
        return openInbox(hit.page_id.split("/").pop().replace(/\.md$/,""));
      }
      await showTab("capture");
      const entry=state.diary.find(item=>item.short_hash===hit.metadata.short_hash && item.page_id===hit.page_id);
      if (entry) {
        const target=[...$("diary-list").children].find(item=>item.dataset.hash===entry.short_hash);
        target?.scrollIntoView({behavior:"smooth",block:"center"});
      } else {
        const preview=diaryCard({date:hit.metadata.entry_date||hit.section,workstream:hit.metadata.workstream,content:hit.content,short_hash:hit.metadata.short_hash,page_id:hit.page_id},false);
        $("diary-list").prepend(preview); preview.scrollIntoView({behavior:"smooth",block:"center"});
        notice("已展示检索到的历史记录");
      }
    }));
    return card;
  },"没有找到相关内容，换个说法或放宽分类试试。");
  $("search-links").replaceChildren();
  state.trace=data.trace;
  if ($("search-evidence").open) renderTrace();
  notice("找到 "+data.hits.length+" 条相关结果");
}

async function loadInbox() {
  const data=await api("/api/inbox");
  list($("inbox-list"),data.items,item=>{
    const card=node("article",undefined,"capture-item"), actions=node("div",undefined,"actions");
    card.append(chip(inboxSourceLabel(item)),node("p",item.title,"capture-title"),node("p",dateLabel(item.created)+" · "+(item.tags||[]).filter(tag=>!["auto-harvest","weekly-review","auto-maintain","antigravity","codex"].includes(tag)).join("、"),"muted"));
    actions.append(button("阅读全文 / 整理",()=>openInbox(item.id)),button("归档",async()=>{
      if (!window.confirm("将这条原文移到收件箱归档区吗？")) return;
      await api("/api/inbox/"+encodeURIComponent(item.id)+"/archive","POST",{});
      await loadInbox(); notice("原文已安全归档");
    },"text-button")); card.append(actions); return card;
  },"收件箱很清爽。新对话可以先粘贴暂存。");
}
function inboxSourceLabel(item) {
  if (item.source==="weekly-review") return "每周复盘草稿";
  if ((item.tags||[]).includes("auto-harvest")) {
    if (item.source==="antigravity") return "自动采集 · Antigravity";
    if (item.source==="codex") return "自动采集 · Codex";
  }
  return "手动暂存";
}
async function submitInbox() {
  const content=$("inbox-content").value;
  const title=$("inbox-title").value.trim() || content.split("\n").find(line=>line.trim())?.trim().slice(0,60) || "随手记";
  await api("/api/inbox","POST",{title,content,source:"web",tags:splitValues($("inbox-tags").value)});
  $("inbox-form").reset(); await loadInbox(); notice("已暂存，之后可以阅读全文并转为正式笔记");
}
async function openInbox(itemId) {
  const item=await api("/api/inbox/"+encodeURIComponent(itemId));
  state.inboxItem=item;
  $("inbox-detail-meta").replaceChildren(chip("保存于 "+dateLabel(item.created)),...(item.tags||[]).map(value=>chip("#"+value)));
  markdown($("inbox-detail-body"),item.content);
  $("promote-title").value=item.title; $("promote-content").value=item.content;
  $("promote-type").value=labels[item.suggested_type]?item.suggested_type:"concept";
  $("promote-workstream").value=item.workstream||""; $("promote-tags").value=(item.tags||[]).join("，");
  $("promote-inbox").disabled=false;
  $("inbox-dialog").showModal();
}
async function promoteInbox() {
  if (!state.inboxItem) return;
  const item=state.inboxItem;
  const body={title:$("promote-title").value.trim(),type:$("promote-type").value,workstream:$("promote-workstream").value.trim(),tags:splitValues($("promote-tags").value),content:$("promote-content").value};
  let result;
  try { result=await api("/api/inbox/"+encodeURIComponent(item.id)+"/promote","POST",body); }
  catch (error) {
    if (!error.data?.page) throw error;
    $("inbox-dialog").close();
    await loadInbox(); await loadLibrary(true);
    await openNote(error.data.page.page_id,true);
    notice(error.message,true);
    return;
  }
  $("inbox-dialog").close(); state.inboxItem=null;
  await loadInbox(); await loadLibrary(true); await loadWorkstreams();
  await openNote(result.page.page_id,true); notice("已转为正式笔记，原文已移入收件箱归档区");
}
function diaryCard(entry, editable=true) {
  const card=node("article",undefined,"diary-entry"); card.dataset.hash=entry.short_hash||"";
  card.append(node("div",(entry.date||entry.month||"")+" · "+(entry.workstream||"日常进展"),"diary-date"));
  const body=node("div",undefined,"markdown"); markdown(body,entry.content); card.append(body);
  if (editable && entry.short_hash) card.append(button("修改这条",()=>{
    state.diaryEdit=entry;
    $("diary-content").value=entry.content; $("diary-date").value=entry.date; $("diary-date").readOnly=true;
    $("diary-workstream").value=entry.workstream||""; $("save-diary").textContent="保存修改"; $("cancel-diary").hidden=false;
    $("diary-form").scrollIntoView({behavior:"smooth",block:"center"}); $("diary-content").focus();
  },"text-button"));
  return card;
}
async function loadDiary() {
  const data=await api("/api/recent"); state.diary=data.items;
  list($("diary-list"),data.items,entry=>diaryCard(entry),"还没有日记，写下今天的第一条进展吧。");
  list($("monthly-summaries"),data.summaries,entry=>diaryCard(entry,false),"有月度回顾时会显示在这里。");
}
function resetDiary() {
  state.diaryEdit=null; $("diary-form").reset(); $("diary-date").value=localDate(); $("diary-date").readOnly=false;
  $("save-diary").textContent="记下这条进展"; $("cancel-diary").hidden=true;
}
async function saveDiary() {
  const body={content:$("diary-content").value,workstream:$("diary-workstream").value.trim(),entry_date:$("diary-date").value};
  if (state.diaryEdit) body.replaces_hash=state.diaryEdit.short_hash;
  await api("/api/recent","POST",body); resetDiary(); await loadDiary(); notice("进展日记已保存");
}

async function personaAction(action, entry, content) {
  const body={action,target_id:entry.id,scope:entry.scope};
  if (content!==undefined) body.content=content;
  if (!action.includes("candidate")) body.section=entry.section;
  await api("/api/persona","POST",body); await loadPersona();
}
async function loadPersona() {
  const data=await api("/api/persona");
  list($("candidate-list"),data.candidates,entry=>{
    const card=node("div",undefined,"habit-item"), actions=node("div",undefined,"actions");
    card.append(node("p",entry.content),node("p","适用范围："+(entry.scope==="global"?"通用":entry.scope),"muted"));
    actions.append(button("采纳",async()=>{await personaAction("promote_candidate",entry); notice("已采纳为正式习惯");}),button("忽略",async()=>{await personaAction("reject_candidate",entry); notice("已忽略这条候选");},"text-button"));
    card.append(actions); return card;
  },"目前没有待确认的习惯。候选只有经你采纳才会成为正式规则。");
  const groups=new Map();
  data.rules.forEach(entry=>{
    const key=entry.section+" · "+(entry.scope==="global"?"通用":entry.scope);
    if (!groups.has(key)) groups.set(key,[]); groups.get(key).push(entry);
  });
  $("habit-list").replaceChildren();
  if (!data.rules.length) empty($("habit-list"),"还没有正式习惯，可以从上方添加。");
  groups.forEach(entries=>{
    const first=entries[0];
    $("habit-list").append(node("h4",(sectionLabels[first.section]||first.section)+" · "+(first.scope==="global"?"通用":first.scope),"group-label"));
    entries.forEach(entry=>{
      const card=node("div",undefined,"habit-item"), actions=node("div",undefined,"actions");
      card.append(node("p",entry.content));
      actions.append(button("修改",async()=>{
        const value=window.prompt("修改这条习惯：",entry.content);
        if (!value?.trim() || value===entry.content) return;
        await personaAction("update_rule",entry,value.trim()); notice("习惯已更新");
      },"text-button"),button("删除",async()=>{
        if (!window.confirm("删除这条已确认的习惯吗？")) return;
        await personaAction("remove_rule",entry); notice("习惯已删除");
      },"text-button"));
      card.append(actions); $("habit-list").append(card);
    });
  });
}
async function addHabit() {
  await api("/api/persona","POST",{action:"add_rule",section:$("habit-section").value,content:$("habit-content").value.trim(),scope:$("habit-scope").value.trim()||"global"});
  $("habit-content").value=""; await loadPersona(); notice("已保存这条已确认的习惯");
}
async function loadWorkstreams() {
  const data=await api("/api/workstreams"); state.streams=data.items; state.streamText=data.content;
  $("workstream-options").replaceChildren(...data.items.map(item=>{const option=node("option"); option.value=item.name; return option;}));
  if (document.activeElement!==$("workstreams-content")) $("workstreams-content").value=data.content;
  list($("workstream-list"),data.items,item=>{
    const card=node("div",undefined,"stream-item");
    card.append(node("h3",item.name),node("p",item.page_count+" 篇笔记 · "+item.leftovers_count+" 处未完成事项","muted"),button("查看这条主线 →",()=>openWorkstream(item.name))); return card;
  },"还没有长期主线，可以先写一个目标。");
}
async function saveWorkstreams(content) {
  await api("/api/workstreams","PUT",{content}); await loadWorkstreams(); notice("长期主线已保存");
}
async function addWorkstream() {
  const name=$("workstream-name").value.trim(), description=$("workstream-description").value.trim();
  if (!name || /[\r\n]/.test(name)) throw new Error("请填写一行清楚的主线名称");
  if (new RegExp("^#{2,3}\\s+"+name.replace(/[.*+?^$()|[\]\\]/g,"\\$&")+"\\s*$","m").test(state.streamText)) throw new Error("这条主线已经存在，可在下方编辑全部正文");
  await saveWorkstreams(state.streamText.trimEnd()+"\n\n## "+name+"\n\n"+description+"\n");
  $("workstream-add-form").reset();
}
async function openWorkstream(name) {
  const data=await api("/api/workstreams?brief="+encodeURIComponent(name)), brief=data.brief, target=$("workstream-brief");
  $("workstream-brief-card").hidden=false; $("workstream-brief-title").textContent=name;
  target.replaceChildren();
  if (brief.background) { const body=node("div",undefined,"markdown"); markdown(body,brief.background); target.append(body); }
  Object.entries(brief.pages_by_type).forEach(([type,pages])=>{
    if (!pages.length) return;
    const group=node("div",undefined,"stack small-gap"); group.append(node("h4",labels[type]||type,"group-label"));
    pages.forEach(page=>group.append(noteLink(page.page_id,page.title))); target.append(group);
  });
  const leftovers=node("div",undefined,"stack small-gap"); leftovers.append(node("h3","未完成事项"));
  if (!brief.leftovers.length) leftovers.append(node("p","这条主线暂时没有未完成事项。","muted"));
  brief.leftovers.forEach(item=>{
    const block=node("div"); block.append(noteLink(item.page_id)); const text=node("div",undefined,"markdown"); markdown(text,item.content); block.append(text); leftovers.append(block);
  });
  target.append(leftovers);
  const activities=node("div",undefined,"stack small-gap"); activities.append(node("h3","近两周动态"));
  if (!brief.activities.length) activities.append(node("p","近两周暂无记录。","muted"));
  brief.activities.forEach(entry=>activities.append(diaryCard(entry,false))); target.append(activities);
  if (brief.monthly_summaries?.length) {
    const summaries=node("details"); summaries.append(node("summary","月度回顾"));
    brief.monthly_summaries.forEach(entry=>summaries.append(diaryCard(entry,false))); target.append(summaries);
  }
  $("workstream-brief-card").scrollIntoView({behavior:"smooth",block:"start"});
}

const graphColors={project:"#12634f",playbook:"#487aad",incident:"#bb6b46",decision:"#8861a7",concept:"#9a7f28"};
const svgNode=(tag,attributes={})=>{
  const element=document.createElementNS("http://www.w3.org/2000/svg",tag);
  Object.entries(attributes).forEach(([key,value])=>element.setAttribute(key,String(value)));
  return element;
};
function graphPoint(event) {
  const svg=$("knowledge-graph"), point=svg.createSVGPoint();
  point.x=event.clientX; point.y=event.clientY;
  return point.matrixTransform(svg.getScreenCTM().inverse());
}
function graphTransform() {
  if (!state.graph) return;
  const graph=state.graph;
  graph.group.setAttribute("transform","translate("+graph.tx+" "+graph.ty+") scale("+graph.scale+")");
}
function zoomGraph(factor,point={x:500,y:310}) {
  const graph=state.graph;
  if (!graph) return;
  const scale=Math.max(.25,Math.min(4,graph.scale*factor)), ratio=scale/graph.scale;
  graph.tx=point.x-(point.x-graph.tx)*ratio; graph.ty=point.y-(point.y-graph.ty)*ratio;
  graph.scale=scale; graphTransform();
}
function graphHighlight(id) {
  if (!state.graph) return;
  const graph=state.graph, related=new Set([id]);
  graph.edges.forEach(edge=>{if (edge.source===id || edge.target===id) {related.add(edge.source);related.add(edge.target);}});
  graph.nodes.forEach(item=>{
    item.element.classList.toggle("dimmed",Boolean(id && !related.has(item.id)));
    item.element.classList.toggle("highlight",Boolean(id && related.has(item.id)));
  });
  graph.edges.forEach(edge=>{
    const match=edge.source===id||edge.target===id;
    edge.element.classList.toggle("highlight",Boolean(id&&match));
    edge.element.classList.toggle("dimmed",Boolean(id&&!match));
  });
}
function moveGraphNode(item) {
  item.element.setAttribute("transform","translate("+item.x+" "+item.y+")");
  state.graph.edges.forEach(edge=>{
    if (edge.source!==item.id && edge.target!==item.id) return;
    const source=state.graph.byId.get(edge.source), target=state.graph.byId.get(edge.target);
    edge.element.setAttribute("x1",source.x); edge.element.setAttribute("y1",source.y);
    edge.element.setAttribute("x2",target.x); edge.element.setAttribute("y2",target.y);
  });
}
async function loadGraph() {
  const data=await api("/api/graph"), svg=$("knowledge-graph");
  svg.replaceChildren();
  const group=svgNode("g"), edgeGroup=svgNode("g"), nodeGroup=svgNode("g");
  group.append(edgeGroup,nodeGroup); svg.append(group);
  const nodes=data.nodes.slice().sort((a,b)=>b.degree-a.degree || a.title.localeCompare(b.title,"zh-CN"));
  const graph={nodes,edges:data.edges,byId:new Map(nodes.map(item=>[item.id,item])),group,scale:1,tx:0,ty:0};
  state.graph=graph;
  const count=nodes.length;
  nodes.forEach((item,index)=>{
    if (count===1 || (count>7 && index===0)) { item.x=500;item.y=290;return; }
    const slot=count>7 ? index-1 : index;
    const ring=count>7 ? Math.floor(slot/16) : 0, inRing=Math.min(16,count-(count>7?1:0)-ring*16);
    const angle=2*Math.PI*(slot%16)/inRing-Math.PI/2;
    const radius=count<=2 ? 150 : count<=7 ? 195 : 180+ring*105;
    item.x=500+Math.cos(angle)*radius*1.35; item.y=290+Math.sin(angle)*radius;
  });
  graph.edges.forEach(edge=>{
    const source=graph.byId.get(edge.source),target=graph.byId.get(edge.target);
    edge.element=svgNode("line",{x1:source.x,y1:source.y,x2:target.x,y2:target.y,class:"graph-edge kind-"+(["related","supersedes","wikilink"].includes(edge.kind)?edge.kind:"related")});
    const title=svgNode("title"); title.textContent=edge.kind==="supersedes"?"结论替代":edge.kind==="wikilink"?"正文双链":"笔记关联"; edge.element.append(title); edgeGroup.append(edge.element);
  });
  nodes.forEach(item=>{
    const element=svgNode("g",{class:"graph-node"+(item.missing?" missing":""),transform:"translate("+item.x+" "+item.y+")",tabindex:"0",role:"button","aria-label":item.title+(item.missing?"，目标尚未建立":"，打开笔记")});
    item.element=element;
    const circle=svgNode("circle",{r:Math.min(29,14+Math.sqrt(item.degree)*3),fill:graphColors[item.type]||"#9aa59b"});
    const label=svgNode("text",{y:Math.min(29,14+Math.sqrt(item.degree)*3)+23});
    label.textContent=item.title.length>16?item.title.slice(0,15)+"…":item.title;
    const title=svgNode("title"); title.textContent=item.title+" · "+(labels[item.type]||"笔记")+" · "+item.degree+" 条关系";
    element.append(title,circle,label); nodeGroup.append(element);
    let drag=null;
    element.addEventListener("pointerdown",event=>{
      if (event.button!==0) return;
      event.preventDefault(); event.stopPropagation();
      const point=graphPoint(event);
      drag={pointer:event.pointerId,startX:event.clientX,startY:event.clientY,x:item.x,y:item.y,point,moved:false};
      element.setPointerCapture(event.pointerId);
    });
    element.addEventListener("pointermove",event=>{
      if (!drag || drag.pointer!==event.pointerId) return;
      if (Math.hypot(event.clientX-drag.startX,event.clientY-drag.startY)>4) drag.moved=true;
      if (!drag.moved) return;
      const point=graphPoint(event);
      item.x=drag.x+(point.x-drag.point.x)/graph.scale; item.y=drag.y+(point.y-drag.point.y)/graph.scale;
      moveGraphNode(item);
    });
    element.addEventListener("pointerup",guarded(async event=>{
      if (!drag || drag.pointer!==event.pointerId) return;
      const moved=drag.moved; drag=null;
      if (element.hasPointerCapture(event.pointerId)) element.releasePointerCapture(event.pointerId);
      if (!moved) {
        if (item.missing) notice("这条链接的目标还没有建立，可以新建笔记补充。");
        else await openNote(item.id,true);
      }
    }));
    element.addEventListener("pointercancel",()=>{drag=null;});
    element.addEventListener("mouseenter",()=>graphHighlight(item.id));
    element.addEventListener("mouseleave",()=>graphHighlight(null));
    element.addEventListener("focus",()=>graphHighlight(item.id));
    element.addEventListener("blur",()=>graphHighlight(null));
    element.addEventListener("keydown",event=>{
      if (event.key==="Enter"||event.key===" ") { event.preventDefault(); guarded(async()=>{if (!item.missing) await openNote(item.id,true); else notice("这个目标还没有建立");})(); }
    });
  });
  $("graph-legend").replaceChildren();
  Object.entries(labels).forEach(([type,title])=>{
    const value=node("span",undefined,"graph-legend-item"); value.append(node("span",undefined,"category-dot graph-color-"+type),document.createTextNode(title)); $("graph-legend").append(value);
  });
  $("graph-legend").append(chip("虚线：结论替代 / 未建目标"));
  $("graph-caption").textContent=count ? count+" 个节点 · "+data.edges.length+" 条关系。悬停可突出相邻笔记；点击打开。" : "还没有笔记。先建立几篇笔记并添加关联，这里就会长出你的知识网络。";
  resetGraph();
}
function resetGraph() {
  const graph=state.graph;
  if (!graph) return;
  if (!graph.nodes.length) {graph.scale=1;graph.tx=0;graph.ty=0;graphTransform();return;}
  const xs=graph.nodes.map(item=>item.x), ys=graph.nodes.map(item=>item.y);
  const left=Math.min(...xs)-100, right=Math.max(...xs)+100, top=Math.min(...ys)-75, bottom=Math.max(...ys)+85;
  graph.scale=Math.min(1,900/(right-left),520/(bottom-top));
  graph.tx=500-(left+right)/2*graph.scale; graph.ty=310-(top+bottom)/2*graph.scale;
  graphTransform();
}

async function loadDashboard() {
  const data=await api("/api/dashboard"), total=Object.values(data.counts).reduce((a,b)=>a+b,0);
  renderMaintenanceStatus(data.maintenance);
  const metrics=[["知识笔记",total],["待消化原料",data.inbox_count],["知识片段",data.stats.chunks],["笔记关系",data.stats.edges]];
  list($("metrics"),metrics,([title,value])=>{const card=node("div",undefined,"metric");card.append(node("strong",value),node("span",title));return card;});
  list($("category-stats"),Object.entries(labels),([type,title])=>{const row=node("div",undefined,"stat-row");row.append(badge(type),node("span",(data.counts[type]||0)+" 篇"));row.setAttribute("aria-label",title+" "+(data.counts[type]||0)+" 篇");return row;});
  list($("timeline"),data.timeline,item=>{
    const card=node("div",undefined,"timeline-item");card.append(node("small",(item.date||"")+" · "+(item.workstream||"日常进展"),"muted"),node("p",item.content));return card;
  },"还没有进展记录，可到「收件箱与日记」写下今天的进展。");
  const report=data.consolidation, reminders=$("reminders"); reminders.replaceChildren();
  const proposalLabels={compile_inbox:"份收件箱原料待整理",resolve_leftovers:"处未完成事项待跟进",extract_lesson:"条排错经验待提炼",merge_pages:"组笔记可检查是否重复",update_persona:"条习惯建议待确认"};
  const grouped={};
  (report.proposals||[]).forEach(item=>grouped[item.action]=(grouped[item.action]||0)+1);
  Object.entries(grouped).forEach(([action,count])=>reminders.append(node("p",count+" "+(proposalLabels[action]||"项整理建议待查看"),"muted")));
  if (report.auto_fixable?.length) reminders.append(node("p",report.auto_fixable.length+" 处格式或索引可整理。","muted"));
  if (!reminders.childElementCount) empty(reminders,"目前没有需要处理的整理提醒。");
  reminders.append(node("p","涉及内容和结论的整理，请确认后再应用。","muted"));
  const git=data.git, gitTarget=$("git-status"); gitTarget.replaceChildren();
  if (!git.git_available) empty(gitTarget,"Git 当前不可用，知识文件仍保存在本地。");
  else {
    gitTarget.append(node("p",(git.branch?"当前分支："+git.branch:"尚未初始化版本仓库")+" · "+(git.dirty?"有尚未提交的改动":"工作区已保存")));
    gitTarget.append(node("p","领先远端 "+(git.ahead||0)+" 次提交 · 落后 "+(git.behind||0)+" 次提交","muted"));
    if (git.error) gitTarget.append(node("p",git.error,"muted"));
  }
}
async function maintenance(action, body={}) {
  notice(action==="backup"?"正在创建备份…":action==="sync"?"正在同步版本…":"正在重建索引…");
  const result=await api("/api/actions/"+action,"POST",body);
  if (result.ok===false) throw new Error(result.error||"操作未完成，请检查版本配置");
  await loadDashboard();
  notice(result.path?"备份已保存："+result.path:action==="sync"?"版本同步已完成":"索引已重建");
}

function maintenanceDate(value) {
  if (!value) return "尚未执行";
  const parsed=new Date(value);
  return Number.isNaN(parsed.getTime())?"时间待核对":parsed.toLocaleString("zh-CN",{hour12:false});
}
function scheduleLabel(value) {
  if (!value) return "执行时间待配置";
  const text=String(value).trim(), fields=text.split(/\s+/);
  if (/[\u3400-\u9fff]/.test(text)) return text.slice(0,140);
  if (fields.length===5) {
    const [minute,hour,day,month,week]=fields;
    if (/^\d{1,2}$/.test(minute) && /^\d{1,2}$/.test(hour) && Number(minute)<60 && Number(hour)<24 && day==="*" && month==="*") {
      const time=hour.padStart(2,"0")+":"+minute.padStart(2,"0");
      if (week==="*") return "每天 "+time;
      if (/^[0-7]$/.test(week)) return "每周"+["日","一","二","三","四","五","六","日"][Number(week)]+" "+time;
    }
    if (/^\*\/[1-9]\d?$/.test(minute) && fields.slice(1).every(field=>field==="*")) return "每 "+minute.slice(2)+" 分钟";
  }
  return "已设置自定义时间计划";
}
function renderMaintenanceStatus(data) {
  if (!data) { empty($("maintenance-status"),"维护状态暂不可用，请刷新后重试。");empty($("automation-list"),"尚未配置后台定时任务");return; }
  const target=$("maintenance-status"), summary=data.last_harvest_summary||{}, pending=data.pending_harvest_estimate||{}, backups=data.backups||{};
  const values=[
    ["上次自动采集",maintenanceDate(data.last_harvest_at),"新增 "+(summary.harvested_count||0)+" 条 · 跳过 "+(summary.skipped_count||0)+" 条 · 脱敏 "+(summary.redacted_secrets||0)+" 处"],
    ["上次机械维护",maintenanceDate(data.last_maintain_at),"采集与维护均可按需手动执行"],
    ["待采集会话估计",(pending.total||0)+" 个","Antigravity "+(pending.antigravity||0)+" 个 / Codex "+(pending.codex||0)+" 个"],
    ["待审周报草稿",(data.inbox?.weekly_review||0)+" 份","在收件箱中阅读和确认"],
    ["已保留备份",(backups.count||0)+" / "+(backups.keep_backups||10)+" 份","只轮转本程序生成的旧备份"]
  ];
  list(target,values,([label,value,description])=>{
    const card=node("div",undefined,"maintenance-stat");card.append(node("span",label,"muted"),node("strong",value),node("span",description,"muted"));return card;
  });
  if (data.oversized_recent?.length) {
    const alert=node("div",undefined,"maintenance-alert");alert.append(node("strong","月度日记较大，建议在每周复盘中折叠汇总"));
    data.oversized_recent.forEach(item=>alert.append(node("p",String(item.file).replace(/\\/g,"/").split("/").pop()+" · "+item.size_kb+" KB · "+item.entry_count+" 条","muted")));
    target.append(alert);
  }
  list($("automation-list"),data.automations||[],(item,index)=>{
    const row=node("div",undefined,"automation-item"), info=node("div");
    const name=/[\u3400-\u9fff]/.test(item.display_name||"")?item.display_name:/weekly|week/i.test(item.id+" "+item.display_name)?"每周维护与复盘":/daily|harvest/i.test(item.id+" "+item.display_name)?"每日对话采集":"后台任务 "+(index+1);
    info.append(node("strong",name),node("p",scheduleLabel(item.schedule),"muted"));
    row.append(info,chip(item.enabled===true?"已启用":item.enabled===false?"待开启（请到 Antigravity 自动化面板打开）":"状态未知"));return row;
  },"尚未配置后台定时任务");
}
const maintenanceButtonIds=["harvest-preview","harvest-run","harvest-mark-seen","maintain-run"];
let maintenanceBusy=false;
function renderMaintenanceResult(action,result,body) {
  const target=$("maintenance-result");target.replaceChildren();
  if (action==="harvest") {
    const preview=body.dry_run, seen=body.mark_seen;
    target.append(node("h4",preview?"待抓对话预览":seen?"采集进度已更新":"对话补抓已完成"));
    target.append(node("p",seen?"已标记 "+(result.marked_seen_count||0)+" 个会话；未写入收件箱。":(preview?"预计新增 ":"已新增 ")+(result.harvested_count||0)+" 条 · 跳过 "+(result.skipped_count||0)+" 条 · 已自动脱敏 "+(result.redacted_secrets||0)+" 处凭据"));
    (result.items||[]).slice(0,3).forEach(item=>{
      const card=node("div",undefined,"maintenance-preview");
      card.append(node("strong",item.title),node("p",(item.source==="antigravity"?"Antigravity":"Codex")+" · "+(item.content||"").length+" 字符","muted"),node("p",String(item.content||"").slice(0,180)+((item.content||"").length>180?"…":""),"muted"));
      target.append(card);
    });
    if ((result.items||[]).length>3) target.append(node("p","以上展示前 3 条摘要，共 "+result.items.length+" 条。","muted"));
    if (preview) target.append(node("p","预览不会写入收件箱或推进采集进度。","muted"));
  } else {
    target.append(node("h4","机械维护已完成"),node("p","更新 "+(result.changed_files||[]).length+" 个文件；事实摘要与检索索引已同步。"));
    if (result.backup_path) target.append(node("p","备份已保存："+result.backup_path+"；已轮转 "+(result.pruned_backups||[]).length+" 份旧备份。","muted"));
    if (result.weekly_report_path) target.append(node("p","本周复盘草稿已生成或更新，语义建议等待你审阅。"));
  }
  if (result.warnings?.length) result.warnings.forEach(message=>target.append(node("p",message,"muted")));
  if (result.git?.ok===false) target.append(node("p","文件已保存，版本提交暂未完成，请检查版本状态。","muted"));
  const actions=node("div",undefined,"actions");
  if (!body.dry_run && (result.harvested_count>0 || result.weekly_report_path)) {
    actions.append(button("前往收件箱查看",async()=>{await showTab("capture");$("inbox-list").scrollIntoView({behavior:"smooth",block:"start"});}));
  }
  if (result.weekly_report_path) {
    const id=String(result.weekly_report_path).replace(/\\/g,"/").split("/").pop().replace(/\.md$/,"");
    actions.append(button("打开本周复盘草稿",async()=>{await showTab("capture");await openInbox(id);}));
  }
  if (actions.childElementCount) target.append(actions);
}
async function runMaintenanceAction(action,body) {
  if (maintenanceBusy) return;
  maintenanceBusy=true;
  maintenanceButtonIds.forEach(id=>$(id).disabled=true);
  $("maintenance-result").replaceChildren(node("p",action==="harvest"?"正在检查本地对话，请稍候…":"正在维护文件与备份，请稍候…","muted"));
  try {
    const result=await api("/api/actions/"+action,"POST",body);
    if (result.ok===false) throw new Error(result.error||"本次操作未完成");
    renderMaintenanceResult(action,result,body);
    if (!body.dry_run) await Promise.all([loadDashboard(),loadInbox()]);
    notice(body.dry_run?"预览已完成，采集进度保持不变":action==="harvest"?"采集操作已完成":"机械维护已完成，复盘草稿请到收件箱审阅");
  } catch (error) {
    $("maintenance-result").replaceChildren(node("p",error.message||"操作未完成，请稍后重试。","error"));
    throw error;
  } finally {
    maintenanceBusy=false;
    maintenanceButtonIds.forEach(id=>$(id).disabled=false);
  }
}
function harvestBody(extra) {
  const body={...extra};
  if ($("harvest-since").value) body.since=$("harvest-since").value;
  return body;
}

function buildModelFields() {
  for (const [key,title] of [["embedding","语义召回模型"],["reranker","结果精排模型"]]) {
    const panel=node("div",undefined,"model-panel"); panel.append(node("h3",title));
    const fields=[["url","接口地址","url"],["model","模型名称","text"],["api_key","密钥（留空保留）","password"]];
    fields.push(key==="embedding"?["dimensions","向量维度（0 表示自动）","number"]:["provider","服务商（cohere / jina / cloudflare）","text"]);
    fields.forEach(([field,label,type])=>{
      const wrapper=node("label",label),input=node("input"); input.id=key+"-"+field;input.type=type;input.autocomplete=field==="api_key"?"new-password":"off";if (type==="number") input.min="0";wrapper.append(input);panel.append(wrapper);
    });
    $("model-fields").append(panel);
  }
}
async function loadSettings() {
  const [settings,bindings]=await Promise.all([api("/api/settings"),api("/api/bindings")]);
  $("setting-vault").value=settings.vault.path; $("setting-port").value=settings.server.port;
  $("setting-auto-commit").checked=settings.git.auto_commit; $("setting-remote").value=settings.git.remote;
  for (const key of ["embedding","reranker"]) for (const [field,value] of Object.entries(settings.models[key])) {
    const input=$(key+"-"+field);
    if (!input) continue;
    input.value=field==="api_key"?"":value;
    if (field==="api_key") input.placeholder=value?"已保存，留空保留":"可选";
  }
  const clientNames={codex:"Codex",antigravity:"Antigravity",claude:"Claude Code",cursor:"Cursor",gemini:"Gemini"};
  list($("binding-list"),bindings.clients,client=>{
    const card=node("article",undefined,"capture-item"),head=node("div",undefined,"binding-head");
    head.append(node("h3",clientNames[client.client]||client.client),button("复制配置",async()=>{
      await navigator.clipboard.writeText(client.config_snippet);notice("接入配置已复制");
    }));
    card.append(head,node("p",(client.bound?"已绑定":"尚未绑定")+" · "+(client.mcp_configured?"连接配置已保存":"连接配置待设置"),"muted"),node("pre",client.config_snippet,"config-code"));
    if (client.instructions) card.append(node("p",client.instructions,"muted"));
    return card;
  });
}
async function saveSettings() {
  const models={};
  for (const key of ["embedding","reranker"]) {
    models[key]={};
    for (const field of ["url","model","api_key",key==="embedding"?"dimensions":"provider"]) models[key][field]=field==="dimensions"?Number($(key+"-"+field).value):$(key+"-"+field).value;
  }
  const result=await api("/api/settings","PUT",{server:{port:Number($("setting-port").value)},git:{auto_commit:$("setting-auto-commit").checked,remote:$("setting-remote").value},models});
  await loadSettings();notice(result.restart_required?"配置已保存，端口更改需重启服务后生效":"配置已保存，留空的密钥已保留");
}
async function probeModels() {
  const data=await api("/api/settings/probe","POST",{});
  const rows=Object.entries(data).map(([key,value])=>(key==="embedding"?"语义召回":"结果精排")+"："+(value.ok?"连接正常":value.skipped||!value.configured?"未启用或尚未配置":"暂时连接失败")+(value.error?"（"+friendlyWarning(String(value.error))+"）":""));
  $("probe-result").textContent=rows.join("\n");notice("已完成模型连接检查");
}

document.querySelectorAll("[data-tab]").forEach(control=>control.addEventListener("click",guarded(async()=>{
  notice("");await showTab(control.dataset.tab);
})));
$("new-note").addEventListener("click",guarded(()=>startEditor(true)));
$("empty-new-note").addEventListener("click",guarded(()=>startEditor(true)));
$("edit-note").addEventListener("click",guarded(()=>startEditor(false)));
$("note-editor").addEventListener("submit",guarded(saveNote));
$("note-editor").addEventListener("input",markDirty);
$("note-editor").addEventListener("change",markDirty);
$("cancel-edit").addEventListener("click",guarded(()=>{
  if (!allowDiscard()) return;
  state.editing=false;state.dirty=false;$("note-editor").hidden=true;
  if (state.detail) renderNote(state.detail);else $("note-empty").hidden=false;
}));
$("apply-template").addEventListener("click",()=>{
  const template=state.templates.find(item=>item.type===$("editor-type").value);
  if (!template) return;
  if ($("editor-content").value.trim() && !window.confirm("用所选分类的中文模板替换正文吗？")) return;
  $("editor-content").value=template.content;markDirty();
});
$("editor-type").addEventListener("change",()=>{if (state.isNew && !$("editor-content").value.trim()) $("editor-content").value=state.templates.find(item=>item.type===$("editor-type").value)?.content||"";});
$("editor-write-tab").addEventListener("click",()=>previewEditor(false));
$("editor-preview-tab").addEventListener("click",()=>previewEditor(true));
$("note-history").addEventListener("click",guarded(showHistory));
$("close-history").addEventListener("click",()=>$("history-dialog").close());
$("archive-note").addEventListener("click",guarded(async()=>{
  if (!state.detail) return;
  const status=state.detail.page.status==="archived"?"active":"archived";
  if (status==="archived"&&!window.confirm("将这篇笔记标记为已归档吗？正文仍会保留，也可以恢复。")) return;
  await api(pageUrl(state.selected)+"/archive","POST",{status});
  await loadLibrary(true);await openNote(state.selected);notice(status==="archived"?"笔记已归档，可以随时恢复":"笔记已恢复使用");
}));
$("refresh-library").addEventListener("click",guarded(()=>loadLibrary(true)));
$("library-query").addEventListener("input",()=>{clearTimeout(libraryTimer);libraryTimer=setTimeout(guarded(()=>loadLibrary()),220);});
$("library-status").addEventListener("change",guarded(()=>loadLibrary()));
$("search-form").addEventListener("submit",guarded(searchNotes));
$("search-evidence").addEventListener("toggle",()=>{if ($("search-evidence").open) renderTrace();});
$("inbox-form").addEventListener("submit",guarded(submitInbox));
$("refresh-inbox").addEventListener("click",guarded(loadInbox));
$("close-inbox-detail").addEventListener("click",()=>$("inbox-dialog").close());
$("inbox-promote-form").addEventListener("submit",guarded(promoteInbox));
$("archive-inbox-detail").addEventListener("click",guarded(async()=>{
  if (!state.inboxItem||!window.confirm("只归档这条原文，暂不创建正式笔记吗？")) return;
  await api("/api/inbox/"+encodeURIComponent(state.inboxItem.id)+"/archive","POST",{});
  $("inbox-dialog").close();state.inboxItem=null;await loadInbox();notice("原文已归档");
}));
$("diary-form").addEventListener("submit",guarded(saveDiary));
$("cancel-diary").addEventListener("click",resetDiary);
$("habit-form").addEventListener("submit",guarded(addHabit));
$("workstream-add-form").addEventListener("submit",guarded(addWorkstream));
$("workstreams-form").addEventListener("submit",guarded(()=>saveWorkstreams($("workstreams-content").value)));
$("close-workstream-brief").addEventListener("click",()=>$("workstream-brief-card").hidden=true);
$("graph-refresh").addEventListener("click",guarded(loadGraph));
$("graph-zoom-in").addEventListener("click",()=>zoomGraph(1.25));
$("graph-zoom-out").addEventListener("click",()=>zoomGraph(.8));
$("graph-reset").addEventListener("click",resetGraph);
$("knowledge-graph").addEventListener("wheel",event=>{
  if (!state.graph) return;
  event.preventDefault();zoomGraph(event.deltaY<0?1.12:1/1.12,graphPoint(event));
},{passive:false});
$("refresh-dashboard").addEventListener("click",guarded(async()=>{await loadDashboard();notice("知识概览已更新");}));
$("harvest-preview").addEventListener("click",guarded(()=>runMaintenanceAction("harvest",harvestBody({dry_run:true}))));
$("harvest-run").addEventListener("click",guarded(()=>runMaintenanceAction("harvest",harvestBody({dry_run:false}))));
$("harvest-mark-seen").addEventListener("click",guarded(async()=>{
  if (!window.confirm("确定将所选范围内的当前对话标记为已读吗？这不会写入收件箱，仅推进采集进度；已人工整理的历史对话可用此方式跳过。")) return;
  await runMaintenanceAction("harvest",harvestBody({mark_seen:true}));
}));
$("maintain-run").addEventListener("click",guarded(()=>runMaintenanceAction("maintain",{backup:$("maintain-backup").checked,weekly_report:$("maintain-weekly").checked})));
$("backup-vault").addEventListener("click",guarded(()=>maintenance("backup",$("backup-output").value.trim()?{output:$("backup-output").value.trim()}:{})));
document.querySelectorAll("[data-action]").forEach(control=>control.addEventListener("click",guarded(()=>maintenance(control.dataset.action))));
$("settings-form").addEventListener("submit",guarded(saveSettings));
$("probe-models").addEventListener("click",guarded(probeModels));
window.addEventListener("beforeunload",event=>{if (state.editing&&state.dirty) {event.preventDefault();event.returnValue="";}});

buildModelFields(); resetDiary();
guarded(async()=>{
  notice("正在打开知识库…");
  const [templates]=await Promise.all([api("/api/templates"),loadWorkstreams(),loadLibrary(true)]);
  state.templates=templates.items;
  if (state.pages.length) await openNote(state.pages[0].page_id,false,{scroll:false});
  else notice("知识库已准备好，开始记录第一篇经验吧。");
})();
