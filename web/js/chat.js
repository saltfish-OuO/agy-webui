import { initCardShelf } from "./card_shelf.js";
import { openEmojis, attachReactions, parseReactionHeader, renderReactionCard } from "./emojis.js";
/* Unified Chat Controller: Model/Thinking/Ctx/Compact Bar + Per-Session Streaming + Queue & Force Interrupt */
import { $, apiGet, apiPost, bus, contextGauge, escHtml, getRun, sessKey, state } from "./api.js";
import { localControls, localPayload } from "./local.js";
import { reviewText } from "./review.js";
import { estimateCacheTtl, syncMonitor } from "./monitor.js";
import { serializeQuoteChip } from "./annotator.js";
import { buildBottomTimingBar, buildDurationPill, fmtDuration, fmtFullClock, getLiveTimer, lookupTurnStats } from "./turn_ux.js";
import { renderToolSegment, syncStepsTopBtn } from "./tool_cards.js";
import { attachBubbleHoverControls, autoFollow, refreshChatNavigation } from "./bubble_nav.js";
import { textSections, textStats } from "./text_attachment.js";
import { observeVision, attachmentChip, appendAttachment, prepareFiles, canStoreOriginal } from "./attachments.js";
import { control, detach, submit, sync } from "./delivery.js";
import { renderMarkdown, wireMarkdownInteractions } from "./markdown.js";
import { openNewChatModal } from "./modals.js";
import { refreshQuota, highlightSession, updateCard } from "./sidebar.js";

function fmtTokens(n) {
  if (typeof n !== "number" || n < 0) return "--";
  return n >= 1000 ? `${Math.round(n / 1000)}K` : String(n);
}

export function updateTopbar() {
  const s = state.activeSession;
  const badge = $("chatEngineBadge");
  $("telemetryWrap").classList.toggle("hidden", s?.provider !== "codex");
  syncMonitor();
  $("localSettings").classList.toggle("hidden", s?.provider !== "strata");
  if (!s) {
    badge.className = "engine-badge agy";
    badge.textContent = "AGY";
    $("chatTitle").textContent = "選擇或開啟一個對話";
    $("chatCwdBtn").textContent = document.documentElement.classList.contains("private") ? "" : state.activeWsCwd || "--";
    $("attachCfgBtn").classList.add("hidden");
    $("compactBtn").classList.add("hidden");
    $("configBar").innerHTML = "";
    $("statsBar").innerHTML = "";
    updateComposerControls();
    return;
  }

  badge.className = `engine-badge ${s.provider}`;
  badge.textContent = s.provider === "codex" ? "Codex" : s.provider === "claude" ? "Claude" : s.provider === "strata" ? "本地模型" : "AGY";
  $("chatTitle").textContent = s.title || s.id;
  $("chatCwdBtn").textContent = document.documentElement.classList.contains("private") ? "" : s.cwd || state.activeWsCwd || "--";

  const key = sessKey(s);
  const cfg = state.configMap.get(key) || [];
  const stats = state.statsMap.get(key) || {};
  updateCard(s);

  // Config selects (Model / Thinking / Mode)
  const cfgBar = $("configBar");
  cfgBar.innerHTML = "";
  if (s.provider === "strata") localControls(key);
  const agy = s.provider === "agy";
  const agyAccess = getRun(key).agyAccess || "ask";
  const mode = agy && cfg.find(o => o.id === "mode" || o.id === "acp_mode" || o.category === "mode");
  const fallback = {id:"agy_access", name:"Mode", currentValue:"ask",
                    options:[{value:"ask",name:"需要時詢問"}]};
  const controls = agy && !mode ? [...cfg, fallback] : cfg;
  for (const opt of s.provider === "strata" ? [] : controls) {
    const sel = document.createElement("select");
    sel.className = "cfg-select";
    sel.title = opt.name || opt.id;
    const agyMode = agy && opt === (mode || fallback);
    const access = s.provider === "codex" && opt.id === "access";
    if (access) {
      sel.dataset.access = opt.currentValue;
      sel.title = "只有「記住此對話」會在相同工作區重啟後保留。工作區免詢問會拒絕超出工作區權限的操作。";
    }
    const add = (parent, v) => {
      if (v.value == null) return;
      const o = document.createElement("option");
      o.value = v.value;
      o.textContent = (access ? "權限" : opt.name || opt.id) + " · " + (v.name || v.value);
      o.selected = v.value === opt.currentValue;
      parent.append(o);
    };
    for (const v of opt.options || []) {
      if (!Array.isArray(v.options)) { add(sel, v); continue; }
      const group = document.createElement("optgroup");
      group.label = v.group || v.name || "其他";
      for (const choice of v.options) add(group, choice);
      sel.append(group);
    }
    const autoOptions = new Map();
    if (agyMode) {
      sel.title = "AGY 工具權限。全部放行會自動答覆單次授權，原本的引擎模式仍保留。選其他模式即可關閉。";
      for (const [value, label] of [["full","⚡ 全部放行"],["full_saved","⚡ 全部放行（記住此對話）"]]) {
        const entry = new Option(label, "__agy_" + value);
        sel.add(entry);
        autoOptions.set(entry, value);
        if (agyAccess === value) entry.selected = true;
      }
      if (agyAccess !== "ask") sel.dataset.access = agyAccess;
      sel.dataset.agyMode = "true";
    }
    if (!sel.options.length) continue;
    const prior = sel.selectedIndex;
    sel.disabled = !!getRun(key).configuring;
    sel.onchange = async () => {
      const run = getRun(key);
      if (run.configuring) return;
      const auto = autoOptions.get(sel.selectedOptions[0]);
      const rememberFull = auto === "full_saved" || (access && sel.value === "full_saved");
      const claudeBypass = s.provider === "claude" && opt.id === "permission_mode" && sel.value === "bypassPermissions";
      const full = !!auto || (access && ["full","full_saved"].includes(sel.value)) || claudeBypass;
      const scope = rememberFull
        ? "將記住這串對話與工作區，重啟工作台後仍會生效。切換至其他權限即可取消記住。"
        : "只套用到這次工作台服務結束或手動切回為止。";
      const warning = agyMode
        ? "將這串 AGY 對話改為全部放行？\n自動允許工具的單次請求，可能讀寫檔案、執行指令或連網。保留引擎原本的模式與限制。\n"
        : claudeBypass
          ? "將這串 Claude Code 對話改為略過全部權限檢查（bypassPermissions）？\n工具與命令將不再詢問直接執行，請確認環境安全。\n"
          : "將這串 Codex 對話改為全部放行？\n可在工作區外讀寫檔案、執行指令及連網，通常不再逐筆詢問。\n";
      if (full && !confirm(warning + scope)) {
        sel.selectedIndex = prior;
        return;
      }
      run.configuring = true;
      for (const control of cfgBar.children) control.disabled = true;
      updateComposerControls();
      try {
        const endpoint = `/api/sessions/${s.provider}/${s.id}/config`;
        if (agyMode && (auto || opt === fallback || agyAccess !== "ask")) {
          const policy = await apiPost(endpoint, {cwd:s.cwd, configId:"agy_access",
            value:auto || "ask", confirmFull:full, rememberFull});
          run.agyAccess = policy.agyAccess;
          if (auto || opt === fallback || sel.value === opt.currentValue) return;
        }
        const r = await apiPost(endpoint, { cwd: s.cwd, configId: opt.id, value: sel.value, confirmFull: full, rememberFull });
        state.configMap.set(key, r.configOptions || cfg);
      } catch (err) { alert("切換失敗：" + err.message); }
      finally {
        run.configuring = false;
        if (sessKey(state.activeSession) === key) updateTopbar();
      }
    };
    cfgBar.appendChild(sel);
  }

  renderStats(stats, cfg);
  const isAcp = s.provider === "agy" || s.provider === "codex";
  const cliLoaded = cfg.some(opt => opt.id !== "access");
  const attaching = !!getRun(key).attaching;
  const attach = $("attachCfgBtn");
  attach.classList.toggle("hidden", !isAcp || cliLoaded);
  attach.classList.toggle("is-attaching", attaching);
  attach.classList.toggle("is-unloaded", isAcp && !cliLoaded && !attaching);
  attach.disabled = !!(attaching || s.workspaceError);
  attach.textContent = attaching ? "◌ CLI 連線中…" : cfg.length ? "○ 未載入 CLI · 載入模型 ▾" : "○ 未載入 CLI · 模型與權限 ▾";
  $("configBar").querySelector(".cli-state-pill")?.remove();
  if (isAcp && cliLoaded) {
    $("configBar").insertAdjacentHTML("afterbegin", `<span class="cli-state-pill is-loaded" title="已連線原生 CLI，可直接切換模型與權限"><span class="cli-dot"></span>CLI 已載入</span>`);
  }
  $("compactBtn").classList.toggle("hidden", !isAcp);
  updateComposerControls();
}

function renderStats(stats, cfg) {
  const statsBar = $("statsBar");
  statsBar.innerHTML = "";
  $("configBar").querySelector(".model-preview")?.remove();
  if (state.activeSession?.provider !== "strata" && !cfg.some(opt=>opt.id!=="access") && stats.model && !["Codex","local:strata"].includes(stats.model)) {
    const mp = document.createElement("button");
    mp.type = "button";
    mp.className = "stat-chip model-preview is-unloaded";
    mp.title = "尚未載入 CLI（顯示上次紀錄的模型），點擊即可連線載入完整選單";
    mp.innerHTML = `<span class="cli-dot"></span>${escHtml(stats.model)} <span class="mp-tag">未連線</span>`;
    mp.onclick = () => $("attachCfgBtn")?.click();
    $("configBar").prepend(mp);
  }
  const chip = (kind, text, tip) => {
    const b = document.createElement("button");
    b.className = "stat-chip";
    b.dataset.panel = kind;
    b.textContent = text;
    b.title = tip;
    statsBar.append(b);
    return b;
  };
  if (stats.compact) {
    const prior = Number.isFinite(stats.priorCtx) ? " · 原 " + fmtTokens(stats.priorCtx) : "";
    chip("context", (stats.compact === "completed" ? "已壓縮" : "壓縮待確認") + prior + " ▾",
         "壓縮後的用量等下一次模型回報").classList.add("stale");
  } else if (Number.isFinite(stats.ctxUsed)) {
    const {limit,pct,legacy} = contextGauge(stats,state.activeSession?.provider);
    const max = limit ? " / "+fmtTokens(limit)+" ("+pct.toFixed(1)+"%)" : "";
    const b = chip("context", "上下文 "+fmtTokens(stats.ctxUsed)+max+" ▾",
      legacy ? "百分比沿用舊版 AGY 估算基準，點開查看引擎回報" : "展開上下文用量");
    if (limit) {
      const cls = pct >= 85 ? "high" : pct >= 60 ? "warn" : "";
      b.insertAdjacentHTML("beforeend", `<span class="ctx-meter"><span class="ctx-meter-fill ${cls}" style="width:${Math.min(100,pct)}%"></span></span>`);
    }
  } else chip("context","上下文待取樣 ▾","展開上下文用量");
  const pct = stats.cacheHitPct;
  const s = state.activeSession;
  if(s && s.provider!=="strata"){
    const ttl=estimateCacheTtl(stats,getRun(sessKey(s)),s.provider);
    const text=Number.isFinite(pct)?"快取 "+pct+"%":"快取待取樣";
    const cache=chip("cache",text,"點擊固定快取命中與保活倒數");
    const clock=document.createElement("span");
    clock.id="cacheTtlChip";
    clock.textContent=ttl?" · "+ttl.label:"";
    cache.append(clock);
    if(ttl)cache.classList.add("ttl-"+ttl.state);
  }
  syncMonitor();
}

function showPermission(s, run) {
  const bar = $("permissionBanner");
  const req = run.permissions?.[0];
  bar.classList.toggle("hidden", !req);
  if (!req) {
    bar.replaceChildren();
    bar.current = null;
    return;
  }
  if (bar.current === req && bar.sessionKey === sessKey(s)) {
    const buttons = bar.querySelectorAll("button");
    buttons[0].disabled = !!(run.control || run.answering);
    buttons[1].disabled = buttons[0].disabled || run.active?.status === "stopping";
    return;
  }
  bar.current = req;
  bar.sessionKey = sessKey(s);
  if (req.kind==="userInput" && Array.isArray(req.questions)) {
    const form=document.createElement("div");
    form.style.cssText="flex:1;max-height:32vh;overflow:auto";
    const inputs=req.questions.map(q=>{
      const label=document.createElement("label"), input=document.createElement("input");
      label.style.display="block";
      label.textContent=String(q.question||q.header||"Codex 提問");
      input.className="input";input.maxLength=4096;input.placeholder="選擇答案或自行填寫";
      if (Array.isArray(q.options)) {
        const select=document.createElement("select");
        select.className="input";select.add(new Option("選擇…",""));
        for(const o of q.options) select.add(new Option([o.label,o.description].filter(Boolean).join(" · "),o.label));
        select.onchange=()=>{input.value=select.value;};
        label.append(select);
      }
      label.append(input);form.append(label);return input;
    });
    bar.replaceChildren(form);
    for(const allow of [false,true]) {
      const btn=document.createElement("button");
      btn.className="btn sm";btn.textContent=allow?"送出答案":"略過";
      btn.onclick=async()=>{
        if(run.control || run.answering || run.permissions[0]!==req || sessKey(state.activeSession)!==sessKey(s))return;
        const answers=inputs.map(i=>i.value.trim());
        if(allow && answers.some(a=>!a))return alert("請逐題作答或略過");
        run.answering=true;
        try{await control(s,"permission",{requestId:req.requestId,allow,answers});}
        finally{run.answering=false;updateComposerControls();}
      };
      bar.append(btn);
    }
    return;
  }
  bar.replaceChildren(reviewText(s,req));
  if (s.provider==="codex" && state.configMap.get(sessKey(s))?.some(o=>o.id==="access" && ["full","full_saved"].includes(o.currentValue))) {
    const note=document.createElement("strong");
    note.textContent="工作台設定為全部放行，但引擎仍要求確認這次操作。";
    bar.prepend(note);
  }
  for (const allow of [false, true]) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = allow ? "btn warn sm" : "btn sm";
    btn.textContent = allow ? "僅允許這次" : "拒絕工具";
    btn.disabled = !!(run.control || (allow && run.active?.status === "stopping"));
    btn.onclick = async () => {
      if (run.answering || run.permissions[0] !== req || sessKey(state.activeSession) !== sessKey(s)) return;
      run.answering = true;
      try {
        await control(s, "permission", { requestId: req.requestId, allow });
      } catch (err) { alert(err.message); }
      finally { run.answering = false; updateComposerControls(); }
    };
    bar.append(btn);
  }
}

export function updateComposerControls() {
  const s = state.activeSession;
  const run = s ? getRun(sessKey(s)) : {queue:[]};
  const stopping = run.active?.status === "stopping";
  const blocked = !!(run.preparingFiles || $("promptInput").querySelector(".reading-image") || run.loading || run.historyError || run.configuring || run.sending || run.control || s?.workspaceError);
  const busy = !!run.active || !!run.queue.length;
  const access = $("configBar").querySelector("[data-access],[data-agy-mode]");
  if (access) access.disabled = !!(busy || blocked || run.hold || run.pending || run.attaching);
  $("sendBtn").classList.toggle("hidden", busy);
  $("queueBtn").classList.toggle("hidden", !busy);
  $("interruptBtn").classList.toggle("hidden", !run.active || s?.provider === "strata");
  $("stopBtn").classList.toggle("hidden", !run.active);
  $("stopBtn").textContent = stopping ? "停止中…" : s?.provider === "strata" ? "⏹ 停止接收" : "⏹ 僅停止";
  $("stopBtn").disabled = !!(stopping || run.control);
  for (const id of ["sendBtn", "queueBtn", "interruptBtn", "compactBtn"]) {
    $(id).disabled = !!(blocked || run.hold || run.pending || (id === "compactBtn" && busy) ||
                      (id === "interruptBtn" && stopping));
  }
  showPermission(s, run);
  const banner = $("queueBanner");
  const notes = [];
  const actions = [];
  function action(text, handler) {
    const button = document.createElement("button");
    button.className = "btn sm";
    button.type = "button";
    button.textContent = text;
    button.disabled = blocked;
    button.onclick = handler;
    actions.push(button);
  }
  if (run.sending) notes.push("送出中，等待收件確認");
  else if (run.pending) {
    notes.push("送達待確認 · " + (run.pending.text.slice(0, 35) || "圖片"));
    action("用原編號重試", () => submit(s, run.pending));
  }
  if (run.volatile && run.pending) notes.push("附件過大或暫存不可用，確認前請勿重整");
  if (run.offline) notes.push(run.offline);
  if (run.error) notes.push(run.error);
  if (run.active) {
    const phase = stopping ? "已請求停止，等引擎回覆" : run.active.sent ? "已送交引擎" : "已收件，正在準備";
    notes.push("本輪" + phase + " #" + run.active.id.slice(0, 8));
    if (run.stopError) notes.push("停止失敗，請重試 · " + run.stopError);
  }
  if (run.hold) {
    notes.push("暫停送出 · " + run.hold);
    if (run.unsent) action("取回原稿", () => restorePayload(run.unsent));
    action(run.queue.length ? "核對後繼續排隊" : "已核對", () => {
      if (confirm("請先檢查引擎的實際進度。繼續將清除待核對的原稿，不會重送上一輪。"))
        control(s, "resume", {lastId:run.last?.id || null});
    });
  }
  if (run.queue.length) {
    notes.push("排隊 " + run.queue.length + " 則" + (run.previews?.length ? " · 下一則「" + run.previews[0].slice(0,24) + "」" : ""));
    const ids = [...run.queue];
    action(ids.length === 1 ? "撤回編輯" : "撤回最後一則", () => control(s, "withdraw", {ids}));
    if (ids.length>1) action("移到隊首",()=>{
      const i=Number(prompt("選擇序號（不打斷本輪）\n"+ids.map((id,i)=>(i+1)+"　"+(run.previews?.[i]||id)).join("\n")));
      if (Number.isInteger(i)&&i>1&&i<=ids.length) control(s,"promote",{ids,messageId:ids[i-1]});
    });
    if (ids.length > 1) action("全部撤回", () => control(s, "clear", {ids}));
  }
  if (run.draftIds?.length) {
    const id = run.editingId || run.draftIds[0];
    if (run.editingId) {
      notes.push("撤回稿可編輯，尚未重送" + (run.draftIds.length > 1 ? " · 另有 " + (run.draftIds.length-1) + " 則" : ""));
      action("移除備份", async () => {
        if (confirm("移除這份撤回稿的備份？輸入框裡的文字和圖片會保留。"))
          await control(s, "discard_draft", {messageId:id});
      });
    } else {
      notes.push("已撤回 " + run.draftIds.length + " 則");
      if (!blocked && !run.pending && !run.restoring && run.restoreFailed !== id && composerEmpty())
        recoverDraft(s, id);
      if (!run.restoring) action("取回編輯", () => recoverDraft(s, id, true));
    }
  }
  if (run.last && !run.hold && !run.active && !run.queue.length && !run.sending) {
    const label = {done:"已完成", stopped:s.provider === "strata" ? "已停止接收" : "已停止",
      unknown:"上輪結果待確認", failed:"上輪失敗"}[run.last.status];
    notes.push(label + " #" + run.last.id.slice(0, 8));
  }
  banner.classList.toggle("hidden", !notes.length);
  banner.classList.toggle("attention", !!(run.offline || run.error || run.stopError || run.hold || run.pending && !run.sending));
  const text = document.createElement("span");
  if (!document.documentElement.classList.contains("private")) text.title = (run.previews || []).map((p,i) => (i+1) + ". " + p).join("\n");
  text.textContent = notes.join("　·　");
  banner.replaceChildren(text, ...actions);
}

function buildToolFold(tc) {
  const det = document.createElement("details");
  det.className = "fold-box";
  const parts = [];
  const toolStatus = {unconfirmed:"未見結果", returned:"已回傳", completed:"已完成", inProgress:"執行中", in_progress:"執行中", pending:"等待中",
    failed:"失敗", cancelled:"已停止", declined:"已拒絕"}[tc.status] || tc.status || "工具紀錄";
  const title = {commandExecution:"執行指令", fileChange:"檔案變更", imageGeneration:"產生圖片",
    contextCompaction:"壓縮對話", webSearch:"網路搜尋"}[tc.title] || tc.title || "工具";
  if (tc.rawInput) parts.push("輸入：\n" + (typeof tc.rawInput === "string" ? tc.rawInput : JSON.stringify(tc.rawInput, null, 2)));
  if (tc.rawOutput) parts.push("輸出：\n" + (typeof tc.rawOutput === "string" ? tc.rawOutput : JSON.stringify(tc.rawOutput, null, 2)));
  det.innerHTML = `<summary><span>&#128295; ${escHtml(title)}</span><span>${escHtml(toolStatus)} <span class="tool-expand"></span></span></summary><div class="fold-body">${escHtml(parts.join("\n\n") || "(無詳細內容)")}</div>`;
  det.open = !!tc.expanded;
  det.ontoggle = () => { tc.expanded = det.open; };
  if (parts.length) {
    const copy = document.createElement("button");
    copy.className = "msg-act-btn tool-copy";
    copy.type = "button";
    copy.textContent = "複製顯示內容";
    copy.onclick = async () => {
      try {
        await navigator.clipboard.writeText(parts.join("\n\n"));
        copy.textContent = "已複製";
      } catch { copy.textContent = "無法複製，請手動選取"; }
    };
    det.append(copy);
  }
  return det;
}

function updateTools(box, msg) {
  const tools=msg.tools || [];
  if (tools.length < 2) {
    if (tools.length === 1 && box.firstChild) tools[0].expanded = box.firstChild.open;
    box.replaceChildren(...tools.map(buildToolFold));
    return;
  }
  let group=box.querySelector(".tool-group");
  if (!group) {
    group=document.createElement("details");
    group.className="fold-box tool-group";
    const open=msg.toolsOpen ?? !!box.querySelector("details[open]");
    group.innerHTML='<summary><span></span><span class="tool-expand"></span></summary><div class="tool-list"></div>';
    const list=group.lastElementChild;
    group.open=open;
    group.ontoggle=()=>{
      msg.toolsOpen=group.open;
      if(group.open) list.replaceChildren(...tools.map(buildToolFold));
    };
    if(open) list.replaceChildren(...tools.map(buildToolFold));
    box.replaceChildren(group);
  } else if(group.open) {
    const list = group.lastElementChild;
    Array.from(list.children).forEach((item,i) => { if (tools[i]) tools[i].expanded = item.open; });
    list.replaceChildren(...tools.map(buildToolFold));
  }
  const errors=tools.filter(t=>["failed","declined","cancelled"].includes(t.status)).length;
  const running=tools.filter(t=>["inProgress","in_progress","pending"].includes(t.status)).length;
  const done=tools.filter(t=>["completed","returned"].includes(t.status)).length;
  group.classList.toggle("tool-errors",errors>0);
  group.firstElementChild.firstElementChild.textContent=[
    "🔧 工具步驟 "+tools.length, done && "完成 "+done, errors && "失敗或停止 "+errors,
    running && (msg.streaming?"進行中 ":"未見結果 ")+running
  ].filter(Boolean).join("　");
}

function imageRow(images, role) {
  const row = document.createElement("div");
  row.className = "msg-images";
  for (const im of images || []) {
    if (!["image/png", "image/jpeg", "image/webp", "image/gif"].includes(im.mimeType) || !im.data) continue;
    const img = document.createElement("img");
    img.alt = "對話圖片 " + (row.childElementCount + 1);
    img.decoding = "async";
    img.loading = "lazy";
    img.src = `data:${im.mimeType};base64,${im.data}`;
    img.onerror = () => img.replaceWith("圖片格式有誤，無法預覽");
    const preview = document.createElement("button");
    preview.type = "button";
    preview.className = "image-preview";
    preview.onclick = () => openImageLightbox(img.src);
    preview.title="點擊放大";
    preview.append(img);
    if(role!=="user")preview.append("回覆圖片 · 放大");
    row.append(preview);
  }
  return row;
}

function textFileView(section) {
  const box=document.createElement("details");
  box.className="sent-text-file";
  const summary=document.createElement("summary");
  const name=document.createElement("strong");
  name.textContent=section.name==="貼上文字.txt"?"貼上長文":section.name;
  const stats=document.createElement("span");
  stats.textContent=textStats(section.text);
  summary.append(name,stats);
  const copy=document.createElement("button");
  copy.type="button";
  copy.className="btn sm";
  copy.textContent="複製原文";
  copy.onclick=async()=>{
    try {
      await navigator.clipboard.writeText(section.text);
      copy.textContent="已複製";
    } catch { copy.textContent="請手動複製"; }
    setTimeout(()=>{copy.textContent="複製原文";},1400);
  };
  const body=document.createElement("div");
  body.className="sent-text-body";
  body.textContent=section.text;
  box.append(summary,copy,body);
  return box;
}

// Display the wire formats from both generations without altering the message,
// interpreting HTML or consuming image placeholders inside quoted history.
function* userBlocks(text) {
  if (!text.includes(">") && !text.includes("[↪")) { yield {text}; return; }
  const lines = text.split(/\r?\n/);
  let start = 0, fence = "";
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const marker = line.match(/^ {0,3}(\x60{3,}|~{3,})/)?.[1];
    if (marker) {
      if (!fence) fence = marker;
      else if (marker.startsWith(fence) && line.trim() === marker) fence = "";
      continue;
    }
    if (fence) continue;
    const legacy = line.match(/^\[(↩ (?:批註[｜|]|引述[｜|]|回覆 )|↪ 轉發自 )(.+)\]$/);
    if (!legacy && !/^>(?: |$)/.test(line)) continue;
    let end = i + Number(!!legacy);
    const body = [];
    while (end < lines.length && /^>(?: |$)/.test(lines[end])) {
      body.push(lines[end++].replace(/^> ?/, ""));
    }
    let note = "", source = legacy?.[2] || "", forward = legacy?.[1].startsWith("↪");
    if (legacy) {
      const close = forward ? "[/↪]" : "[/↩]";
      const from = end;
      while (end < lines.length && lines[end] !== close && !/^\[[↩↪] /.test(lines[end])) end++;
      if (lines[end] !== close) { i = end - 1; continue; }
      if (!body.length) body.push(lines.slice(from,end).join("\n"));
      else note = lines.slice(from + Number(lines[from] === "---"), end).join("\n");
      end++;
    } else {
      const header = body[0].match(/^【轉發(?:訊息|對話片段) · 來源：(.+)】$/);
      if (header) {
        forward = true;
        source = header[1];
        body.shift();
        if (!body[0]) body.shift();
      }
      if (lines[end]?.startsWith("批註：")) note = lines[end++].slice(3);
    }
    if (i > start) yield {text:lines.slice(start,i).join("\n")};
    const unescape = s => legacy ? s.replaceAll("[\u200b/↩]", "[/↩]").replace(/^-\u200b--$/gm, "---") : s;
    yield {quote:true, forward, source, body:unescape(body.join("\n")), note:unescape(note)};
    start = end;
    i = end - 1;
  }
  if (start < lines.length) yield {text:lines.slice(start).join("\n")};
}

function quoteView(block) {
  const card = document.createElement("blockquote");
  card.className = "sent-quote" + (block.forward ? " forwarded" : "");
  const label = document.createElement("strong");
  label.textContent = (block.forward ? "↪ 轉發" : "↩ 引述") + (block.source ? " · " + block.source : "");
  const content = document.createElement("div");
  content.textContent = block.body;
  card.append(label,content);
  if (block.note) {
    const note = document.createElement("div");
    note.className = "quote-note";
    note.textContent = "→ " + block.note;
    card.append(note);
  }
  return card;
}

export function renderUserContent(bubble,m){
  const images=m.images||[], used=new Set();
  const parsedReact=parseReactionHeader(m.text||"");
  if(parsedReact?.items.length) bubble.append(renderReactionCard(parsedReact.items,bubble));
  const contentText=parsedReact?parsedReact.body:(m.text||"");
  const t=document.createElement("div");
  t.className="user-question";
  let row, afterFile=false;
  for(const section of textSections(contentText)){
    if(section.name){
      row=null;
      // Trim only the separator added by fenced(), never the file contents.
      if(t.lastChild?.nodeType===Node.TEXT_NODE)
        t.lastChild.data=t.lastChild.data.replace(/(?:\r?\n){2}$/,"");
      const view=textFileView(section);
      view.open=section.text.length<=1800 && section.text.split("\n",21).length<=20;
      t.append(view);
      afterFile=true;
      continue;
    }
    const text=afterFile?section.text.replace(/^(?:\r?\n){2}/,""):section.text;
    afterFile=false;
    for (const block of userBlocks(text)) {
      if (block.quote) {
        row = null;
        t.append(quoteView(block));
        continue;
      }
      for(const part of block.text.split(/(\[圖片#\d+\])/g)){
        if(!part)continue;
        const i=Number(part.match(/^\[圖片#(\d+)\]$/)?.[1])-1;
        if(images[i]&&!used.has(i)){
          const view=imageRow([images[i]],"user");
          if(view.childElementCount){
            used.add(i);
            if(!row){row=view;t.append(row);}
            else row.append(...view.children);
            row.lastElementChild.querySelector("img").alt="對話圖片 "+(i+1);
            continue;
          }
        }
        row=null;
        t.append(part);
      }
    }
  }
  const rest=images.filter((_,i)=>!used.has(i));
  if(rest.length)bubble.append(imageRow(rest,"user"));
  if(t.childNodes.length)bubble.append(t);
}

function earlierButton(s, msgs, wrap) {
  const key = sessKey(s);
  const stats = state.statsMap.get(key);
  if (!stats?.nextCursor) return null;
  const earlier = document.createElement("button");
  earlier.type = "button";
  earlier.className = "btn sm history-more";
  earlier.textContent = "載入更早的訊息";
  earlier.onclick = async () => {
    const ticket = selection;
    returnFromPin();
    earlier.disabled = true;
    try {
      const params = new URLSearchParams({before:stats.nextCursor, cwd:s.cwd || ""});
      const d = await apiGet(`/api/sessions/${s.provider}/${encodeURIComponent(s.id)}/history?${params}`);
      if (ticket !== selection || sessKey(state.activeSession) !== key || !earlier.isConnected) {
        earlier.disabled = false;
        return;
      }
      const anchor = earlier.nextElementSibling;
      const top = anchor?.getBoundingClientRect().top;
      const fragment = document.createDocumentFragment();
      for (const node of messageElements(d.messages, s)) fragment.append(node);
      msgs.unshift(...d.messages);
      getRun(key).pageBytes += d.pageBytes ?? Infinity;
      stats.nextCursor = d.stats.nextCursor;
      stats.hasMore = d.stats.hasMore;
      earlier.after(fragment);
      syncStepsTopBtn();
      if (!stats.nextCursor) earlier.remove();
      else earlier.disabled = false;
      if (anchor) wrap.scrollTop += anchor.getBoundingClientRect().top - top;
      refreshChatNavigation();
    } catch (err) {
      earlier.textContent = "載入失敗，點擊重試";
      if (!document.documentElement.classList.contains("private")) earlier.title = err.message;
      earlier.disabled = false;
    }
  };
  return earlier;
}

const rendered = new WeakMap();
let pinPage = null, jumpRequest = null;
function returnFromPin() {
  jumpRequest?.abort();
  jumpRequest = null;
  if (!pinPage) return;
  const {section, scroll} = pinPage;
  pinPage = null;
  section.remove();
  $("messages").scrollTop = scroll;
  refreshChatNavigation();
}

bus.on("pin:jump", async pin => {
  returnFromPin();
  const request = jumpRequest = new AbortController();
  const s = state.activeSession, key = sessKey(s), wrap = $("messages");
  const rows = state.messagesMap.get(key);
  const params = new URLSearchParams({around:pin.historyId,end:pin.historyEnd,cwd:s.cwd||"",view:"page"});
  try {
    const page = await apiGet("/api/sessions/"+s.provider+"/"+encodeURIComponent(s.id)+"/history?"+params,request.signal);
    if (request.signal.aborted || key !== sessKey(state.activeSession) || rows !== state.messagesMap.get(key)) return;
    const focus = page.messages[page.focus];
    if (focus?.historyId !== pin.historyId) throw Error("原訊息位置已變更");
    const present = new Set(rows.map(m=>m.historyId).filter(Boolean));
    const old = page.messages.filter(m=>!present.has(m.historyId));
    if (present.has(pin.historyId)) {
      [...wrap.querySelectorAll("article.msg")].find(el=>el.dataset.fp==="h:"+pin.historyId)?.scrollIntoView({block:"center"});
      return;
    }
    const section = document.createElement("section");
    section.className="pin-history-page";
    const back=document.createElement("button");
    back.className="btn sm pin-return";
    back.textContent="↩ 返回原閱讀位置";
    back.onclick=returnFromPin;
    const articles=messageElements(old,s);
    const target=articles[old.indexOf(focus)];
    const gap=document.createElement("small");
    gap.textContent="釘選所在頁結束 · 以下接回先前載入的對話";
    section.append(back,...articles,gap);
    pinPage={section,scroll:wrap.scrollTop};
    wrap.prepend(section);
    target.classList.add("pin-flash");
    target.scrollIntoView({block:"center"});
    refreshChatNavigation();
  } catch(e) {
    if(!request.signal.aborted) alert("跳轉失敗："+e.message);
  }
});
export function renderMessages() {
  const wrap = $("messages");
  const s = state.activeSession;
  if (!s) return;
  const msgs = state.messagesMap.get(sessKey(s)) || [];
  syncStepsTopBtn();
  if (!msgs.length) {
    wrap.innerHTML = `<div class="empty-state"><div class="empty-icon">&#128172;</div>
      <h2>開始對話</h2><p class="empty-path">目前工作區：<code>${escHtml(s.cwd || state.activeWsCwd || "--")}</code></p></div>`;
    refreshChatNavigation();
    return;
  }
  // Keep already rendered messages and expanded folds when only the live tail changes.
  const existing = wrap.querySelector(".history-more");
  const more = existing && existing.ownerList === msgs ? existing : earlierButton(s, msgs, wrap);
  if (more) more.ownerList = msgs;
  let next = pinPage ? pinPage.section.nextSibling : wrap.firstChild;
  for (const el of [...(more ? [more] : []), ...messageElements(msgs, s)]) {
    if (el === next) next = next.nextSibling;
    else wrap.insertBefore(el, next);
  }
  while (next) {
    const old = next;
    next = old.nextSibling;
    old.remove();
  }
  if (autoFollow) wrap.scrollTop = wrap.scrollHeight;
  refreshChatNavigation();
}

// History indexes the original fields by JS string units or array elements.
// Legacy transcripts without an index can only retain their old display order.
function historySegments(m) {
  const offsets = {thought:0, tools:0, images:0, text:0};
  const legacy = () => Object.keys(offsets).filter(k => m[k]?.length).map(k => ({field:k, [k]:m[k]}));
  if (!Array.isArray(m.parts)) return legacy();
  const result = [];
  for (const {field, n} of m.parts) {
    if (!Object.hasOwn(offsets, field) || !Number.isSafeInteger(n) || n <= 0 || !m[field]) return legacy();
    const start = offsets[field];
    offsets[field] += n;
    result.push({field, [field]:m[field].slice(start, offsets[field])});
  }
  return Object.keys(offsets).every(k => offsets[k] === (m[k]?.length || 0)) ? result : legacy();
}

function addSegment(msg, field, value) {
  if (!value) return;
  const list = field === "images" || field === "tools";
  let seg = msg.segments.at(-1);
  if (seg?.field !== field) {
    seg = {field, [field]:list ? [] : ""};
    msg.segments.push(seg);
  }
  if (list) seg[field].push(value);
  else seg[field] += value;
  seg.dirty = true;
}

function flushTextSegment(seg) {
  if (seg.paintTimer) {
    cancelAnimationFrame(seg.paintTimer);
    seg.paintTimer = 0;
  }
  if (!seg.node) return;
  if (!seg.node.firstChild) seg.node.innerHTML = '<div class="reply-text"></div>';
  seg.node.firstChild.innerHTML = renderMarkdown(seg.text);
  seg.lastPaint = performance.now();
}

function paintSegments(el, m) {
  m.segments ??= historySegments(m);
  if (!m.segments.length) {
    if (m.streaming && !el.querySelector(".awaiting")) {
      const pending = document.createElement("div");
      pending.className = "msg-bubble awaiting";
      pending.textContent = "等候回應…";
      el.append(pending);
    }
    return;
  }
  el.querySelector(".awaiting")?.remove();
  for (const seg of m.segments) {
    const {field} = seg;
    const node = seg.node ??= document.createElement(field === "thought" ? "details" : "div");
    if (seg.dirty || seg.streaming !== !!m.streaming) {
      seg.streaming = !!m.streaming;
      if (field !== "text" || !seg.streaming) {
        for (const prev of m.segments) if (prev.paintTimer) flushTextSegment(prev);
      }
      if (field === "tools") {
        node.className = seg.streaming ? "live-tools" : "past-tools";
        renderToolSegment(node, seg);
      } else if (field === "thought") {
        node.className = "fold-box" + (seg.streaming ? " live-thought" : "");
        if (!node.firstChild) {
          node.innerHTML = '<summary><span></span><span class="thought-right"><span class="thought-stat"></span><span class="tool-expand"></span></span></summary><div class="fold-body"></div>';
        }
        node.firstChild.firstChild.textContent = "💭 思考過程";
        const key = sessKey(state.activeSession);
        const tMs = m.turnStats?.buckets?.thought ?? (seg.streaming ? getLiveTimer(key)?.buckets?.thought : null);
        const statEl = node.querySelector(".thought-stat");
        if (statEl) statEl.textContent = (tMs != null && tMs >= 50 ? `⏱ ${fmtDuration(tMs, true)} · ` : "") + `${seg.thought.length} 字`;
        node.lastChild.textContent = seg.thought;
      } else {
        node.className = "msg-bubble md-body";
        if (field === "images") node.replaceChildren(imageRow(seg.images, "assistant"));
        else {
          if (!node.firstChild) node.innerHTML = '<div class="reply-text"></div>';
          if (!seg.streaming || !seg.lastPaint || performance.now() - seg.lastPaint >= 48) {
            flushTextSegment(seg);
          } else if (!seg.paintTimer) {
            seg.paintTimer = requestAnimationFrame(() => {
              seg.paintTimer = 0;
              flushTextSegment(seg);
              const wrap = $("messages");
              if (autoFollow && wrap.contains(seg.node)) wrap.scrollTop = wrap.scrollHeight;
            });
          }
        }
      }
      seg.dirty = false;
    }
    if (node.parentNode !== el) el.append(node);
  }
}

// Keep separate history IDs and DOM anchors for pins on either side of compaction.
function messageElements(rows, session) {
  const nodes = rows.map((m, i) => messageElement(m, session, i));
  for (let i = 0; i < rows.length; i++) {
    const first = rows[i];
    if (first.role !== "assistant" || !first.nativeTurnId) continue;
    const head = nodes[i];
    const start = i;
    while (rows[i+1]?.role === "system" && rows[i+1].text === "上下文已壓縮"
        && rows[i+2]?.role === "assistant" && rows[i+2].nativeTurnId === first.nativeTurnId) {
      nodes[i].classList.add("turn-continues");
      nodes[i+1].classList.add("turn-marker");
      nodes[i+2].classList.add("turn-resumed");
      i += 2;
    }
    if(i!==start){
      const combined=rows.slice(start,i+1).filter(m=>m.role==="assistant" && m.text).map(m=>m.text).join("\n\n");
      for(let j=start;j<=i;j+=2)nodes[j]._joinedText=combined;
    }
    if (i !== start && rows[i].turnStats && !head.querySelector(".turn-dur-pill")) {
      const meta = head.querySelector(".msg-meta");
      meta.insertBefore(buildDurationPill(rows[i].turnStats), meta.querySelector(".msg-hover-bar"));
    }
  }
  return nodes;
}

function messageElement(m, s, idx = 0) {
    if (rendered.has(m)) {
      const cached = rendered.get(m);
      cached.dataset.msgIdx = String(idx);
      return cached;
    }
    const el = document.createElement("article");
    el.className = `msg ${m.role}`;
    if (m.role === "system") {
      el.textContent = "🗜 " + m.text + (m.ts ? " · " + m.ts : "");
      rendered.set(m, el);
      return el;
    }
    const meta = document.createElement("div");
    meta.className = "msg-meta";
    const authorSpan = document.createElement("span");
    authorSpan.className = "msg-author";
    authorSpan.textContent = `${m.role === "user" ? "你" : (m.model || (s.provider === "strata" ? "本地模型" : s.provider.toUpperCase()))}`;
    if (m.role === "assistant" && s.provider === "codex" && /^gpt-[0-9.]+-astra$/i.test(m.model || "")) {
      authorSpan.textContent = "Codex · " + m.model.split("-")[1] + " Astra";
    }
    meta.append(authorSpan);
    if (m.ts) {
      const stamp = Date.parse(m.createdAt);
      if (Number.isFinite(stamp)) {
        const clock = document.createElement("button");
        clock.type = "button";
        clock.className = "msg-start-time";
        clock.textContent = "· " + m.ts;
        const detail = document.createElement("span");
        detail.className = "msg-full-time";
        detail.textContent = fmtFullClock(stamp);
        clock.setAttribute("aria-label", detail.textContent);
        clock.onclick = () => clock.focus({preventScroll:true});
        meta.append(clock, detail);
      } else authorSpan.textContent += " · " + m.ts;
    }

    const tStats = m.role === "assistant" && !m.streaming ? lookupTurnStats(sessKey(s), m) : null;
    if (m.role === "assistant" && m.streaming) {
      const clock = document.createElement("span");
      clock.className = "msg-live-clock";
      clock.textContent = fmtFullClock();
      meta.append(clock);
    } else if (tStats) {
      meta.append(buildDurationPill(tStats));
    }
    attachBubbleHoverControls(el, meta, m, s, idx);
    el.appendChild(meta);

    if (m.role === "assistant") {
      paintSegments(el, m);
    } else {
      const bubble = document.createElement("div");
      bubble.className = "msg-bubble";
      renderUserContent(bubble,m);
      const card=document.createElement("div");
      card.className="question-card";
      card.append(meta,bubble);
      el.prepend(card);
    }

    if (m.role === "assistant" && !m.streaming) {
      if (tStats) {
        const bBar = buildBottomTimingBar(tStats);
        if (bBar) el.appendChild(bBar);
      }
    }
    if (el._reactWrap) el.appendChild(el._reactWrap);
    if (!m.streaming) rendered.set(m, el);
    return el;
}

let selection = 0;
const drafts = new Map();
const draftKey = key => "agy.textDraft." + key;

// Tab-scoped plain text only. Rich drafts stay in memory so a restored message
// never silently drops an attachment, quotation or withdrawn queue item.
function saveTextDraft(key, nodes) {
  if (!key) return;
  try {
    const name = draftKey(key);
    sessionStorage.removeItem(name);
    const run = getRun(key);
    if (run.editingId || run.pending || run.sending || sessionStorage.getItem("agy.pending."+key)) return;
    const plain = node => node.nodeType === Node.TEXT_NODE ||
      (["BR","DIV","P"].includes(node.nodeName) && !node.className && [...node.childNodes].every(plain));
    if (![...nodes].every(plain)) return;
    const text = takeComposerPayload(nodes)?.text;
    if (text && text.length <= 32000) sessionStorage.setItem(name,text);
  } catch {}
}

function restoreTextDraft(key, editor) {
  try {
    const text = sessionStorage.getItem(draftKey(key));
    sessionStorage.removeItem(draftKey(key));
    if (!editor.hasChildNodes() && text && !sessionStorage.getItem("agy.pending."+key))
      editor.textContent = text;
  } catch {}
}
const recent = new Map();
let historyRequest;

// Retain only small, idle pages. Revalidate the transcript before showing a saved view.
function parkView(key, run) {
  const msgs = state.messagesMap.get(key);
  if (!msgs || run.streaming) return;
  recent.delete(key);
  if (run.revision && run.cursor && !run.pending && !run.sending && !run.queue.length &&
      msgs.length <= 300 && run.pageBytes <= 4 * 1024 * 1024) {
    recent.set(key, {revision:run.revision, scroll:$("messages").scrollTop});
    if (recent.size > 2) {
      const oldest = recent.keys().next().value;
      recent.delete(oldest);
      state.messagesMap.delete(oldest);
    }
  } else state.messagesMap.delete(key);
}

export async function openSession(sess) {
  returnFromPin();
  historyRequest?.abort();
  const ticket = ++selection;
  const oldKey = sessKey(state.activeSession);
  const editor = $("promptInput");
  if (oldKey !== sessKey(sess)) {
    if (oldKey) {
      const previous = state.activeSession;
      const old = getRun(oldKey);
      parkView(oldKey, old);
      detach(old);
      if (old.streaming || old.queue.length || old.pending) old.timer = setTimeout(() => sync(previous), 500);
    }
    if (oldKey && editor.hasChildNodes()) drafts.set(oldKey, Array.from(editor.childNodes));
    editor.replaceChildren(...(drafts.get(sessKey(sess)) || []));
    drafts.delete(sessKey(sess));
    restoreTextDraft(sessKey(sess), editor);
  }
  state.activeSession = { ...sess };
  openEmojis(sessKey(sess));
  sessionStorage.setItem("agy.active", sessKey(sess));
  state.activeWsCwd = sess.cwd || "";
  const key = sessKey(sess);
  highlightSession(sess);
  updateTopbar();
  if (!sess.workspaceError) bus.emit("workspace:load", { cwd: state.activeWsCwd, rel: "" });
  else bus.emit("workspace:unavailable", sess.workspaceError);
  refreshQuota(sess.provider, true);

  const run = getRun(key);
  const saved = recent.get(key);
  recent.delete(key);
  if (sess.workspaceError) {
    $("messages").textContent = sess.workspaceError;
    return;
  }
  if (run.streaming && !run.historyError && state.messagesMap.has(key)) {
    run.loading = false;
    renderMessages();
    await sync(sess);
    return;
  }
  detach(run);
  run.loading = true;
  run.historyError = false;
  run.revision = "";
  historyRequest = new AbortController();
  updateComposerControls();
  $("messages").innerHTML = `<div class="empty-state"><p>載入對話紀錄中...</p></div>`;
  try {
    const query = new URLSearchParams({cwd:sess.cwd || ""});
    if (saved) query.set("revision", saved.revision);
    const d = await apiGet(`/api/sessions/${encodeURIComponent(sess.provider)}/${encodeURIComponent(sess.id)}/history?${query}`, historyRequest.signal);
    if (ticket !== selection || sessKey(state.activeSession) !== key) return;
    run.revision = d.revision || "";
    if (!d.unchanged) {
      state.messagesMap.set(key, d.messages || []);
      state.statsMap.set(key, d.stats || {});
      run.pageBytes = d.pageBytes ?? Infinity;
    }
    if (sess.provider === "agy" && !run.configuring) run.agyAccess = d.agyAccess || "ask";
    if (Array.isArray(d.configOptions)) state.configMap.set(key, d.configOptions);
    if (d.cwd && d.cwd !== sess.cwd) {
      bus.emit("workspace:load", { cwd: d.cwd, rel: "" });
      state.activeSession.cwd = d.cwd;
      state.activeWsCwd = d.cwd;
    }
    if (sessKey(state.activeSession) === key) {
      updateTopbar();
      renderMessages();
      if (d.unchanged && saved) $("messages").scrollTop = saved.scroll;
      await sync(state.activeSession, !d.unchanged);
    }
  } catch (err) {
    if (ticket !== selection || sessKey(state.activeSession) !== key) return;
    run.revision = "";
    run.historyError = true;
    $("messages").innerHTML = `<div class="empty-state"><p style="color:#fda4af;">載入失敗：${escHtml(err.message)}</p><button type="button" class="btn">重新載入這串對話</button></div>`;
    $("messages").querySelector("button").onclick = () => openSession(sess);
  } finally {
    if (ticket === selection) { run.loading = false; updateComposerControls(); }
  }
}

function selectedModel(options) {
  return options?.find(o => o.category === "model" || o.id === "model")?.currentValue;
}

// Apply the ordered server feed. A cursor reset replaces the live tail only.
function applyEvents({s, events, reset, initial}) {
  const key = sessKey(s), run = getRun(key);
  const active = sessKey(state.activeSession) === key;
  const msgs = state.messagesMap.get(key);
  if (!msgs) return;
  const wrap = $("messages");
  const follow = active && autoFollow;
  let redraw = false, config = false, patch = false;

  if (reset && run.live) {
    run.live.streaming = false;
    run.live = null;
    redraw = true;
  }
  function compact(status) {
    const stats = {...state.statsMap.get(key)};
    stats.priorCtx = stats.ctxUsed ?? stats.priorCtx;
    stats.ctxUsed = null;
    stats.compact = status;
    delete stats.summaryChars;
    state.statsMap.set(key, stats);
    if (active) renderStats(stats, state.configMap.get(key) || []);
  }
  for (const ev of events) {
    if (ev.type === "start") {
      if (!initial) run.revision = "";
      let previousPrompt, previousMarker;
      const found = msgs.findIndex(m => m.deliveryId === ev.id);
      if (found >= 0) msgs.splice(found);
      // Native history may already contain this prompt when reattaching.
      else if (initial) {
        let n = msgs.length - 1;
        while (n >= 0 && msgs[n].role !== "user") n--;
        const tid = events.find(e => e.type === "native_turn")?.turnId;
        if (tid && n >= 0 && msgs[n].nativeTurnId === tid) msgs.splice(n);
        else if (!tid && n >= 0 && msgs[n].text?.trim() === ev.text.trim() &&
                 JSON.stringify(msgs[n].images || []) === JSON.stringify(ev.images || [])) {
          const tail = msgs.slice(n + 1).filter(m=>m.role!=="system").map(m => m.text || "").join("").trim();
          const reply = events.filter(e => e.type === "text").map(e => e.text).join("").trim();
          if ((!tail && !msgs[n].nativeTurnId) || (reply && reply.startsWith(tail))) {
            previousPrompt = msgs[n];
            previousMarker = msgs.slice(n+1).find(m=>m.role==="system" && m.text==="上下文已壓縮");
            msgs.splice(n);
          }
        }
      }
      const now = new Date();
      const when = initial ? {ts:previousPrompt?.ts} : {createdAt:now.toISOString(), ts:fmtFullClock(now).slice(-8,-3)};
      msgs.push({...when, role:"user", text:ev.text, images:ev.images, deliveryId:ev.id});
      // Do not attribute a historical reply to today's selection.
      const model = initial || reset ? undefined : selectedModel(state.configMap.get(key));
      run.live = {...when, role:"assistant", model, text:"", thought:"", tools:[], segments:[], streaming:true, deliveryId:ev.id};
      if (ev.text?.trim()==="/compact" && !ev.images?.length && s.provider!=="strata") {
        run.live.requestedCompact=true;
        if (previousMarker) {
          run.live.compacted=true;
          run.live.ts = previousMarker.ts || when.ts;
        }
      }
      msgs.push(run.live);
      redraw = true;
      if (active) renderStats(state.statsMap.get(key) || {}, state.configMap.get(key) || []);
    } else if (ev.type === "compacted") {
      compact("completed");
      if (ev.summaryChars) state.statsMap.get(key).summaryChars = ev.summaryChars;
      if (run.live) run.live.compacted = true;
    } else if (ev.type === "usage" && ev.stats) {
      const prev = state.statsMap.get(key);
      const stats = {...prev, ...ev.stats};
      if (s.provider==="agy") {
        if (!initial && !reset) stats.lastReplyTs = Math.floor(Date.now()/1000);
        if (ev.stats.model && run.live) { run.live.model = ev.stats.model; redraw = true; }
        // An ACP replay can omit the counters already loaded from the transcript.
        if ((initial || reset) && prev?.inputTokens != null && ev.stats.inputTokens == null &&
            (prev.ctxUsed === ev.stats.ctxUsed || prev.inputTokens === ev.stats.ctxUsed)) {
          Object.assign(stats, prev, {ctxMax:ev.stats.ctxMax || prev.ctxMax});
        } else if (!ev.stats.model && !initial && !reset) {
          stats.model = run.live?.model || stats.model || s.model;
        }
      }
      if (Number.isFinite(ev.stats.inputTokens) && !initial && !reset) {
        const model = ev.stats.model || selectedModel(state.configMap.get(key)) || stats.model || s.model;
        const call = {...ev.stats, model, at:Math.floor(Date.now()/1000)};
        stats.calls = [...(stats.calls || []),call].slice(-32);
        stats.model = model;
      }
      if (Number.isFinite(ev.stats.ctxUsed)) {
        delete stats.compact;
        delete stats.priorCtx;
      }
      run.lastCallAt = Math.floor(Date.now() / 1000);
      state.statsMap.set(key, stats);
      if (active) renderStats(stats, state.configMap.get(key) || []);
    } else if ((ev.type === "meta" || ev.type === "config") && Array.isArray(ev.configOptions)) {
      const model = selectedModel(ev.configOptions);
      if (ev.type === "meta" && run.live && model && model !== run.live.model) {
        run.live.model = model;
        redraw = true;
      }
      // Replayed events describe a previous turn. History/config has the current selection.
      const current = state.configMap.get(key)?.find(o => o.id === "access");
      if ((initial || reset) && s.provider === "codex" && current) {
        state.configMap.set(key, [...ev.configOptions.filter(o => o.id !== "access"), current]);
      } else state.configMap.set(key, ev.configOptions);
      config = true;
    } else if (run.live) {
      const msg = run.live;
      if (ev.type === "native_turn") {
        msg.nativeTurnId = ev.turnId;
        const idx = msgs.indexOf(msg) - 1;
        if (idx >= 0) {
          msgs[idx].nativeTurnId = ev.turnId;
          const prior = msgs.findIndex(m => m.role === "user" && m.nativeTurnId === ev.turnId);
          if (prior >= 0 && prior < idx) {
            msgs.splice(prior, idx - prior);
            redraw = true;
          }
        }
      } else if (ev.type === "finish") {
        msg.streaming = false;
        for(const t of msg.tools||[]) if(t._live){t._live=false;t.status="unconfirmed";}
        if (msg.compacted || (msg.requestedCompact && ev.status === "done")) {
          const label = msg.compacted ? "上下文已壓縮" : "已送出壓縮指令，等候引擎確認";
          if (!msg.compacted) compact("requested");
          if (!msg.text && !msg.tools?.length && !msg.images?.length && !msg.thought) {
            msg.role = "system";
            msg.text = label;
          } else msgs.push({role:"system", text:label, ts:msg.ts});
        }
        const before = msg.text.length;
        if (ev.status === "stopped") msg.text += s.provider === "strata" ? "\n[已停止接收]" : "\n[已停止]";
        if (ev.error) msg.text += "\n[" + (ev.status === "failed" ? "未送出" : "結果待確認") + "] " + ev.error;
        addSegment(msg, "text", msg.text.slice(before));
        run.lastCallAt = Math.floor(Date.now() / 1000);
        run.live = null;
        const user = msgs[msgs.indexOf(msg)-1];
        if (user?.role === "user") bus.emit("pin:finished", {s, m:user});
        bus.emit("pin:finished", {s, m:msg});
        redraw = true;
        if (active) {
          renderStats(state.statsMap.get(key) || {}, state.configMap.get(key) || []);
          if (!initial) refreshQuota(s.provider, false, true);
        }
      } else if (ev.type === "thought" || ev.type === "text") {
        msg[ev.type] += ev.text || "";
        addSegment(msg, ev.type, ev.text);
        patch = true;
      } else if (ev.type === "image") {
        msg.images ??= [];
        for (const img of ev.images || []) {
          if (!msg.images.some(old => old.data === img.data)) {
            msg.images.push(img);
            addSegment(msg, "images", img);
          }
        }
        redraw = true;
      } else if (ev.type === "tool") {
        const hit = ev.id && msg.tools.find(t => t.id === ev.id);
        const at=ev.observedMs??Date.now();
        if (!hit || ev.autoApproved) ev._clock = new Date(at).toLocaleTimeString("zh-TW",{hour12:false});
        if(!hit){
          ev._fullMode=s.provider==="codex" && !initial && !reset && (state.configMap.get(key)||[]).some(o=>
            /mode|approval|access/i.test(o.id||"") && /auto|approve|yolo|full/i.test(o.currentValue||""));
        }
        const status=ev.status??hit?.status;
        if(["completed","returned","failed","cancelled","declined"].includes(status)){
          ev._tEnd=at;
          if(Number.isFinite(ev.durationMs)&&ev.durationMs>=0)ev._t0=at-ev.durationMs;
          ev._live=false;
        }else if(!hit){
          ev._t0=at;
          ev._live=true;
        }
        if (hit) {
          for (const [k,v] of Object.entries(ev)) if (v != null && !(k==="rawInput" && !v)) hit[k] = v;
          const seg = msg.segments.find(part => part.tools?.includes(hit));
          if (seg) seg.dirty = true;
        } else {
          msg.tools.push(ev);
          addSegment(msg, "tools", ev);
        }
        patch = true;
      }
    }
  }
  if (!active) {
    if (!run.streaming && !run.queue.length && !run.pending && !recent.has(key)) {
      state.messagesMap.delete(key);
    }
    return;
  }
  if (config) updateTopbar();
  if (redraw) renderMessages();
  else if (patch && run.live) patchLive(key, run.live);
  if (follow && !redraw) wrap.scrollTop = wrap.scrollHeight;
}

function patchLive(key, assistantMsg) {
    if (sessKey(state.activeSession) !== key) return;
    const wrap = $("messages");
    const liveEl = wrap.lastElementChild;
    if (!liveEl || !liveEl.classList.contains("assistant")) { renderMessages(); return; }
    paintSegments(liveEl, assistantMsg);
    syncStepsTopBtn();
}

function openImageLightbox(src) {
  const wrap = document.createElement("div");
  wrap.className = "modal-backdrop";
  const img = document.createElement("img");
  img.src = src;
  img.alt = "圖片預覽";
  img.style.cssText = "max-width:92vw;max-height:90vh;border-radius:10px";
  wrap.append(img);
  wrap.onclick = () => wrap.remove();
  document.body.appendChild(wrap);
}

function insertNodeAtCursor(node, addEditableAnchor = false) {
  const ed = $("promptInput");
  ed.focus();
  const sel = window.getSelection();
  let range;
  if (sel && sel.rangeCount && ed.contains(sel.anchorNode)) {
    range = sel.getRangeAt(0);
    range.deleteContents();
  } else {
    range = document.createRange();
    range.selectNodeContents(ed);
    range.collapse(false);
  }
  range.insertNode(node);
  if (addEditableAnchor) {
    // Guarantee an editable Text node immediately after contenteditable="false" chip so Chrome never locks typing!
    const anchor = document.createTextNode("\u200B");
    node.after(anchor);
    const nextRange = document.createRange();
    nextRange.setStart(anchor, 1);
    nextRange.collapse(true);
    sel.removeAllRanges();
    sel.addRange(nextRange);
  } else {
    range.setStartAfter(node);
    range.collapse(true);
    sel.removeAllRanges();
    sel.addRange(range);
  }
}

function insertTextAtCursor(txt) {
  insertNodeAtCursor(document.createTextNode(txt), false);
}

function expandPaste(chip, text) {
  const ed=$("promptInput");
  if(!ed.contains(chip)) return;
  const node=document.createTextNode(text);
  chip.replaceWith(node);
  ed.focus({preventScroll:true});
  window.getSelection()?.collapse(node,node.length);
  ed.scrollTop=ed.scrollHeight;
  ed.dispatchEvent(new Event("input",{bubbles:true}));
  updateComposerControls();
}

async function addFile(file, pasted=false) {
  const owner = sessKey(state.activeSession);
  if (!owner || !file) return;
  const session=state.activeSession;
  // Reserve the insertion point before async decoding, even if the user switches sessions.
  const slot = document.createElement("span");
  slot.className = "reading-image";
  slot.contentEditable = "false";
  slot.textContent = "附件讀取中…";
  insertNodeAtCursor(slot, true);
  updateComposerControls();
  let chip, failure;
  try {
    chip = await attachmentChip(file, session, node => {
      node.remove();
      normalizeEmptyComposer();
      $("promptInput").focus();
    }, imageChip, pasted ? expandPaste : null);
  } catch (err) { failure = err.message; }
  // The slot may now be a detached draft node or a child of one.
  const draft = drafts.get(owner);
  const i = draft?.indexOf(slot) ?? -1;
  if (i >= 0) draft.splice(i, 1, ...(chip ? [chip] : []));
  else if (slot.parentNode) chip ? slot.replaceWith(chip) : slot.remove();
  updateComposerControls();
  if (!chip) alert(file.name + " · " + (failure || "附件讀取失敗"));
}

function imageChip(mimeType, base64, name) {
    const dataUrl = "data:" + mimeType + ";base64," + base64;
    const chip = document.createElement("span");
    chip.className = "inline-img-chip";
    chip.contentEditable = "false";
    chip.dataset.mime = mimeType;
    chip.dataset.b64 = base64;
    const img = document.createElement("img");
    img.src = dataUrl;
    img.alt = name || "圖片";
    img.onclick = () => openImageLightbox(dataUrl);
    const del = document.createElement("button");
    del.type = "button"; del.className = "inline-img-del"; del.innerHTML = "&times;";
    del.title = "移除圖片";
    del.onclick = (e) => {
      e.stopPropagation();
      chip.remove();
      normalizeEmptyComposer();
      $("promptInput").focus();
    };
    const label = document.createElement("span");
    label.className = "attachment-label";
    label.textContent = name ? "待送 · " + name : "待送圖片";
    label.title = label.textContent;
    del.setAttribute("aria-label", "移除圖片");
    chip.append(img, label, del);
    return chip;
}

function composerEmpty() {
  const ed = $("promptInput");
  return !ed.querySelector(".reading-image,.inline-img-chip,.inline-quote-chip") && !ed.textContent.replace(/\u200B/g,"");
}

// Read one full payload on demand. The server retains the original until a
// replacement is accepted; selecting another chat never redirects a late reply.
async function recoverDraft(s, id, manual = false) {
  const key = sessKey(s), run = getRun(key);
  if (run.restoring || run.pending || run.editingId || key !== sessKey(state.activeSession)) return;
  const append = !composerEmpty();
  if (append && (!manual || !confirm("輸入框已有草稿，要把撤回的內容接在後面嗎？"))) return;
  run.restoring = true;
  try {
    const payload = await apiPost(`/api/sessions/${s.provider}/${s.id}/draft`, {messageId:id});
    if (key !== sessKey(state.activeSession) || !run.draftIds.includes(id) ||
        run.pending || run.sending || (!append && !composerEmpty())) return;
    restorePayload(payload, append);
    run.editingId = id;
    run.restoreFailed = null;
  } catch (err) {
    run.restoreFailed = id;
    run.error = "撤回稿仍待取回 · " + err.message;
  } finally {
    run.restoring = false;
    if (key === sessKey(state.activeSession)) updateComposerControls();
  }
}

function restorePayload(payload, append = false) {
  const ed = $("promptInput");
  if (!append && !composerEmpty()) { alert("請先保留輸入框中的草稿"); return; }
  const nodes = [];
  const used = new Set();
  for (const section of textSections(payload.text)) {
    if (section.name) {
      nodes.push(document.createTextNode(section.raw));
      continue;
    }
    for (const part of section.text.split(/(\[圖片#\d+\])/g)) {
      const index = Number(part.match(/^\[圖片#(\d+)\]$/)?.[1]) - 1;
      const img = payload.images[index];
      if (img && !used.has(index)) {
        nodes.push(imageChip(img.mimeType, img.data));
        used.add(index);
      } else nodes.push(document.createTextNode(part));
    }
  }
  payload.images.forEach((img,i) => { if (!used.has(i)) nodes.push(imageChip(img.mimeType,img.data)); });
  if (append) ed.append(document.createTextNode("\n\n"), ...nodes);
  else ed.replaceChildren(...nodes);
  ed.focus({preventScroll:true});
  const selection = window.getSelection();
  selection?.collapse(ed, ed.childNodes.length);
  ed.scrollTop = ed.scrollHeight;
}

function normalizeEmptyComposer() {
  const ed = $("promptInput");
  if (!ed) return;
  const hasChip = !!ed.querySelector(".inline-img-chip,.inline-quote-chip");
  const plain = (ed.textContent || "").replace(/\u200B/g, "").trim();
  if (!hasChip && !plain) ed.innerHTML = "";
}

function takeComposerPayload(nodes = $("promptInput").childNodes) {
  const images = [];
  const textParts = [];
  const walk = (node) => {
    if (node.nodeType === Node.TEXT_NODE) {
      textParts.push((node.nodeValue || "").replace(/\u200B/g, ""));
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    if (appendAttachment(node,textParts,images)) return;
    const quoteMd = serializeQuoteChip(node);
    if (quoteMd !== null) { textParts.push(quoteMd); return; }
    if (node.classList?.contains("inline-img-chip")) {
      const idx = images.length + 1;
      images.push({ mimeType: node.dataset.mime, data: node.dataset.b64 });
      textParts.push(`[圖片#${idx}]`);
      return;
    }
    if (node.tagName === "BR") { textParts.push("\n"); return; }
    const isBlock = node.tagName === "DIV" || node.tagName === "P";
    if (isBlock && textParts.length && !textParts[textParts.length - 1].endsWith("\n")) textParts.push("\n");
    for (const child of node.childNodes) walk(child);
    if (isBlock) textParts.push("\n");
  };
  for (const child of nodes) walk(child);
  const text = textParts.join("").trim();
  if (!text && !images.length) return null;
  const s = state.activeSession;
  const local = s?.provider === "strata";
  return { text, images, telemetry: s?.provider === "codex" && $("telemetry").checked,
           localSettings: local ? localPayload(sessKey(s)) : undefined };
}

export async function sendOrQueue(mode = "auto") {
  const s = state.activeSession;
  if (!s) { openNewChatModal(state.activeWsCwd); return; }
  if (getRun(sessKey(s)).configuring || $("promptInput").querySelector(".reading-image")) return;
  const ed=$("promptInput"), run=getRun(sessKey(s));
  if(run.preparingFiles || run.sending || run.pending || run.hold) return;
  if(ed.querySelector(".smart-file")) {
    const snapshot=Array.from(ed.childNodes);
    const before=ed.textContent;
    run.preparingFiles=true;
    updateComposerControls();
    try {
      if(!await prepareFiles(ed,s) || s!==state.activeSession) return;
      if(before!==ed.textContent || snapshot.length!==ed.childNodes.length || snapshot.some((n,i)=>ed.childNodes[i]!==n)) { alert("附件處理時草稿有變動，請確認後重新送出。"); return; }
    } catch(err) { alert("未送出 · "+err.message); return; }
    finally {run.preparingFiles=false;updateComposerControls();}
  }
  const payload = takeComposerPayload();
  const editing = getRun(sessKey(s)).editingId;
  if (payload && editing) payload.draftId = editing;
  if (payload) attachReactions(sessKey(s),payload);
  if (payload && new Blob([JSON.stringify(payload)]).size > 16 * 1024 * 1024 - 1024) {
    alert("訊息與編碼後的圖片合計超過 16 MiB，請分次送出。");
    return;
  }
  if (payload) await submit(s, payload, mode === "interrupt");
}

export async function stopCurrentSession() {
  const s = state.activeSession;
  if (!s) return;
  const active = getRun(sessKey(s)).active;
  if (active && active.status !== "stopping") await control(s, "cancel", {messageId:active.id});
}

export function initChat() {
  bus.on("session:removed", sess => {
    if (sessKey(state.activeSession) === sessKey(sess)) returnFromPin();
    const key = sessKey(sess);
    detach(getRun(key));
    try {
      sessionStorage.removeItem(draftKey(key));
      sessionStorage.removeItem("agy.pending." + key);
    } catch {}
    for (const map of [drafts, recent, state.runs, state.messagesMap, state.statsMap, state.configMap]) map.delete(key);
    if (sess.cwd && state.activeWsCwd === sess.cwd && sess.hasHome) bus.emit("workspace:unavailable", "對話已移除");
    if (key !== sessKey(state.activeSession)) return;
    historyRequest?.abort();
    ++selection;
    state.activeSession = null;
    openEmojis("");
    sessionStorage.removeItem("agy.active");
    $("promptInput").replaceChildren();
    $("messages").replaceChildren();
    updateTopbar();
    updateComposerControls();
    refreshChatNavigation();
  });
  $("telemetry").checked = localStorage.getItem("agy.telemetry") !== "off";
  $("telemetry").onchange = e => localStorage.setItem("agy.telemetry",e.target.checked ? "on" : "off");
  bus.on("delivery:events", applyEvents);
  bus.on("delivery:reloadHistory", s => {
    if (sessKey(s) === sessKey(state.activeSession)) openSession(state.activeSession);
  });
  bus.on("delivery:controls", s => {
    if (sessKey(state.activeSession) === sessKey(s)) updateComposerControls();
    updateCard(s);
  });
  bus.on("delivery:rejected", ({s,payload}) => {
    if (!payload.command && sessKey(s) === sessKey(state.activeSession) && !takeComposerPayload()) restorePayload(payload);
  });
  bus.on("delivery:accepted", ({s,payload}) => {
    const key = sessKey(s);
    const current = key === sessKey(state.activeSession);
    const nodes = current ? $("promptInput").childNodes : drafts.get(key);
    if (payload.draftId) {
      const run = getRun(key);
      run.editingId = null;
      run.draftIds = run.draftIds?.filter(id => id !== payload.draftId);
    }
    if (!nodes || payload.command) return;
    const content = takeComposerPayload(nodes);
    if (content?.text === payload.text && JSON.stringify(content.images) === JSON.stringify(payload.images)) {
      if (current) $("promptInput").replaceChildren();
      else drafts.delete(key);
    }
  });
  wireMarkdownInteractions($("messages"), (path) => bus.emit("workspace:openFilePath", path));

  $("sendBtn").onclick = () => sendOrQueue("auto");
  $("queueBtn").onclick = () => sendOrQueue("queue");
  $("interruptBtn").onclick = () => sendOrQueue("interrupt");
  $("stopBtn").onclick = () => stopCurrentSession();

  $("attachCfgBtn").onclick = async () => {
    const s = state.activeSession;
    if (!s) return;
    const run = getRun(sessKey(s));
    run.attaching = true;
    updateTopbar();
    try {
      const r = await apiPost(`/api/sessions/${s.provider}/${s.id}/attach`, { cwd: s.cwd });
      state.configMap.set(sessKey(s), r.configOptions || []);
    } catch (err) {
      alert("載入設定失敗：" + err.message);
    } finally {
      run.attaching = false;
      if (sessKey(state.activeSession) === sessKey(s)) updateTopbar();
    }
  };

  $("compactBtn").onclick = () => {
    const s = state.activeSession;
    if (!s) return;
    if (getRun(sessKey(s)).loading || s.workspaceError) return;
    submit(s, { text: "/compact", images: [], thinking: false, command:true });
  };

  // Vertical resizer for composer height
  const savedCH = Number(localStorage.getItem("agy_v2_composer_h") || "0");
  if (savedCH >= 58 && savedCH <= 360) document.documentElement.style.setProperty("--composer-h", `${savedCH}px`);
  $("composerResizer")?.addEventListener("pointerdown", (ev) => {
    ev.preventDefault();
    const startY = ev.clientY;
    const startH = $("promptInput").getBoundingClientRect().height;
    const move = (e) => {
      const h = Math.round(Math.max(58, Math.min(window.innerHeight * 0.42, startH + (startY - e.clientY))));
      document.documentElement.style.setProperty("--composer-h", `${h}px`);
      try { localStorage.setItem("agy_v2_composer_h", String(h)); } catch {}
    };
    const up = () => { window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", up); };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  });

  const ed = $("promptInput");
  initCardShelf(ed);
  observeVision(ed,$("visionSummary"));
  window.addEventListener("pagehide", () => {
    saveTextDraft(sessKey(state.activeSession), ed.childNodes);
    for (const [key,nodes] of drafts) saveTextDraft(key,nodes);
  });
  ed.addEventListener("input", () => normalizeEmptyComposer());
  ed.addEventListener("keydown", (e) => {
    if (e.isComposing || e.keyCode === 229 || e.repeat) return;
    if (e.key === "Enter" && !e.shiftKey && (e.ctrlKey || e.metaKey || $("enterMode")?.checked === false)) { e.preventDefault(); sendOrQueue("auto"); }
  });
  ed.addEventListener("paste", (e) => {
    const items = Array.from(e.clipboardData?.items || []);
    const imgItems = items.filter(it => it.kind === "file");
    if (imgItems.length) {
      e.preventDefault();
      for (const it of imgItems) addFile(it.getAsFile());
      return;
    }
    const plain = e.clipboardData?.getData("text/plain");
    if (plain != null) {
      e.preventDefault();
      if ((plain.length>6000 || plain.split("\n",122).length>120) &&
          state.activeSession && (new Blob([plain]).size<=128*1024 ||
            canStoreOriginal(state.activeSession))) {
        addFile(new File([plain],"貼上文字.txt",{type:"text/plain"}), true);
      } else insertTextAtCursor(plain);
    }
  });
  ed.addEventListener("dragover", (e) => { e.preventDefault(); ed.classList.add("drag-over"); });
  ed.addEventListener("dragleave", () => ed.classList.remove("drag-over"));
  ed.addEventListener("drop", (e) => {
    e.preventDefault();
    ed.classList.remove("drag-over");
    for (const f of e.dataTransfer?.files || []) {
      addFile(f);
    }
  });
  $("fileInput").onchange = (e) => {
    for (const f of e.target.files || []) addFile(f);
    e.target.value = "";
  };

  bus.on("session:select", (s) => openSession(s));
  bus.on("chat:topbar", () => updateTopbar());
  bus.on("composer:addFile",addFile);
  bus.on("composer:insertText", (txt) => insertTextAtCursor(txt));
  bus.on("composer:insertNode", ({ node, addAnchor }) => insertNodeAtCursor(node, addAnchor));
  bus.on("composer:normalize", () => normalizeEmptyComposer());
  bus.on("composer:submit", () => sendOrQueue("auto"));
  bus.on("composer:quickSend", (txt) => {
    const s = state.activeSession;
    if (s && txt) submit(s, { text: txt, images: [], telemetry: s.provider === "codex" && $("telemetry").checked });
  });
  bus.on("turn:finished", ({ key }) => {
    if (sessKey(state.activeSession) === key) {
      const msgs = state.messagesMap.get(key) || [];
      const last = [...msgs].reverse().find((m) => m.role === "assistant");
      if (last) rendered.delete(last);
      renderMessages();
    }
  });
  setInterval(() => {
    const s = state.activeSession;
    const chip = $("cacheTtlChip");
    if (!s || !chip || document.hidden) return;
    const key = sessKey(s);
    const ttl = estimateCacheTtl(state.statsMap.get(key) || {}, getRun(key), s.provider);
    if (ttl) {
      chip.textContent = " · " + ttl.label;
      chip.parentElement.className = "stat-chip ttl-" + ttl.state;
    }
  }, 1000);
}
