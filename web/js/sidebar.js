/* Left Sidebar: Drag-to-Reorder Workspaces & Sessions, Persistent Collapse, Menus & Dynamic Quota */
import { $, apiDelete, apiGet, apiPost, bus, escHtml, getRun, saveCollapsedWs, sessKey, state } from "./api.js";
import { localControls } from "./local.js";
import { openNewChatModal, openProjectModal } from "./modals.js";

import { desktop, addChildren, libraryFilter } from "./library.js";

let activeCtxMenu = null;
let dragData = null; // { type: "ws"|"sess", wsPath, key }

function closeCtxMenu() {
  if (activeCtxMenu) { activeCtxMenu.remove(); activeCtxMenu = null; }
}
document.addEventListener("click", closeCtxMenu);

function placeMenu(ev, menu) {
  const rect = ev.currentTarget.getBoundingClientRect();
  menu.style.left = `${Math.min(rect.left, window.innerWidth - 155)}px`;
  document.body.appendChild(menu);
  menu.style.top = Math.max(4, Math.min(rect.bottom + 4, window.innerHeight - menu.offsetHeight - 6)) + "px";
  activeCtxMenu = menu;
}

function openWorkspaceMenu(ev, ws, idx) {
  ev.stopPropagation();
  closeCtxMenu();
  const menu = document.createElement("div");
  menu.className = "ctx-menu";

  const addItem = (label, fn, cls = "") => {
    const b = document.createElement("button");
    b.type = "button"; b.textContent = label;
    if (cls) b.className = cls;
    b.onclick = async () => { closeCtxMenu(); await fn(); };
    menu.appendChild(b);
  };

  addItem("✏️ 重新命名", async () => {
    const next = prompt("輸入工作區顯示名稱：", maskEmail ? "" : ws.name || "");
    if (!next?.trim()) return;
    await apiPost("/api/workspaces/rename", { path: ws.path, name: next.trim() });
    bus.emit("bootstrap:reload", {});
  });

  if (idx > (state.workspaces[0]?.kind === "independent" ? 1 : 0)) {
    addItem("⬆️ 往上移", async () => {
      const paths = state.workspaces.map((w) => w.path);
      [paths[idx - 1], paths[idx]] = [paths[idx], paths[idx - 1]];
      await apiPost("/api/workspaces/reorder", { paths });
      bus.emit("bootstrap:reload", {});
    });
  }
  if (idx < state.workspaces.length - 1) {
    addItem("⬇️ 往下移", async () => {
      const paths = state.workspaces.map((w) => w.path);
      [paths[idx], paths[idx + 1]] = [paths[idx + 1], paths[idx]];
      await apiPost("/api/workspaces/reorder", { paths });
      bus.emit("bootstrap:reload", {});
    });
  }

  addItem("🗑 從側邊欄移除", async () => {
    if (!confirm(`要從側邊欄移除「${maskEmail ? "工作區" : ws.name}」嗎？（絕不會刪除你電腦裡的資料夾檔案）`)) return;
    await apiPost("/api/workspaces/remove", { path: ws.path });
    bus.emit("bootstrap:reload", {});
  }, "danger");

  placeMenu(ev, menu);
}

function openSessionMenu(ev, sess) {
  ev.stopPropagation();
  closeCtxMenu();
  const menu = document.createElement("div");
  menu.className = "ctx-menu";

  const pinBtn = document.createElement("button");
  pinBtn.textContent = sess.pinned ? "取消置頂" : "📌 置頂對話";
  pinBtn.onclick = async () => {
    closeCtxMenu();
    await apiPost(`/api/sessions/${sess.provider}/${sess.id}/meta`, { pinned: !sess.pinned });
    bus.emit("bootstrap:reload", {});
  };

  const renBtn = document.createElement("button");
  renBtn.textContent = "✏️ 重新命名";
  renBtn.onclick = async () => {
    closeCtxMenu();
    const next = prompt("輸入新對話標題：", maskEmail ? "" : sess.title || "");
    if (next === null) return;
    await apiPost(`/api/sessions/${sess.provider}/${sess.id}/meta`, { title: next.trim() });
    if (state.activeSession && sessKey(state.activeSession) === sessKey(sess)) {
      state.activeSession.title = next.trim() || sess.title;
      bus.emit("chat:topbar");
    }
    bus.emit("bootstrap:reload", {});
  };

  const delBtn = document.createElement("button");
  delBtn.className = "danger";
  delBtn.textContent = "從清單移除（保留工作區）";
  const remove = async (eraseHome) => {
    closeCtxMenu();
    const folder = sess.cwd?.split(/[\\/]/).pop() || "";
    const scope = eraseHome ? "永久刪除本串專屬目錄內所有檔案與規則，不進資源回收筒。關聯專案保留。" : "工作區檔案保留。";
    const history = sess.provider === "strata" ? "本地模型對話紀錄會刪除。" : "原生 CLI 歷史保留。";
    if (!confirm(`從清單移除「${maskEmail ? "對話" : sess.title}」？\n${scope}\n${history}本串的釘選原文、未送出草稿與撤回稿會清除。需要保留釘選請先下載 MD 或改用封存。用量統計保留。`)) return;
    if (eraseHome && (!/^session_[a-f0-9]{32}$/.test(folder) || prompt("永久刪除前，請輸入「刪除」確認") !== "刪除")) return;
    try { await apiDelete(`/api/sessions/${sess.provider}/${sess.id}` + (eraseHome ? "?home="+encodeURIComponent(folder) : "")); }
    catch (err) { alert(err.message); return; }
    bus.emit("session:removed", sess);
    if (sess.provider === "strata") {
      const key = sessKey(sess);
      try {
        localStorage.removeItem("agy.local." + key);
        localStorage.removeItem("agy.think." + key);
      } catch {}
    }
    bus.emit("bootstrap:reload", {});
  };

  delBtn.onclick = () => remove(false);
  menu.append(pinBtn, renBtn);
  if(desktop && state.library){
    const organize=async changes=>{
      closeCtxMenu();
      try{
        await apiPost("/api/sessions/"+sess.provider+"/"+sess.id+"/meta",changes);
        bus.emit("bootstrap:reload",{});
      }catch(err){alert(err.message);}
    };
    const archive=document.createElement("button");
    archive.textContent=sess.archived?"還原對話":"封存對話";
    archive.onclick=()=>organize({archived:!sess.archived});
    const category=document.createElement("button");
    category.textContent="設定分類";
    category.onclick=()=>{
      const value=prompt("輸入分類名稱（最多 40 字，留空移出分類）",sess.category||"");
      if(value!==null)organize({category:value.trim()});
    };
    menu.append(category,archive);
  }
  if (sess.hasHome) {
    const project = document.createElement("button");
    project.textContent = "📁 關聯專案";
    project.onclick = () => { closeCtxMenu(); openProjectModal(sess); };
    const rules = document.createElement("button");
    rules.textContent = "📄 本串規則";
    rules.onclick = () => { closeCtxMenu(); bus.emit("workspace:openRules", {cwd:sess.cwd}); };
    menu.append(project, rules);
  }
  menu.append(delBtn);
  if (sess.hasHome) {
    const erase = document.createElement("button");
    erase.className = "danger";
    erase.textContent = "🗑 移除並刪除專屬工作區";
    erase.onclick = () => remove(true);
    menu.append(erase);
  }
  placeMenu(ev, menu);
}

const sessionCards = new Map();

function identity(s) {
  const key = sessKey(s);
  const opt = state.configMap.get(key)?.find(o => o.category === "model" || o.id === "model");
  const name = String(opt?.currentValue || state.statsMap.get(key)?.model || s.model || "");
  if (s.provider === "strata") return ["本地模型", "#2dd4bf"];
  if (s.provider === "codex") return [name && name !== "Codex" ? name : "Codex", "#55e2a1"];
  if (s.provider === "claude") return [name && name !== "Claude" ? name : "Claude", "#d97757"];
  if (/claude|sonnet|opus|haiku/i.test(name)) return ["Claude", "#ff9439"];
  if (/neon|\b4n\b/i.test(name)) return ["4N · Neon", "#bf7aff"];
  if (/hydrogen|\b4h\b/i.test(name)) return ["4H · Hydrogen", "#45c9ff"];
  if (/argon|\b4a\b/i.test(name)) return ["4A · Argon", "#ff79ac"];
  if (/carbon|\b4c\b/i.test(name)) return ["4C · Carbon", "#84afff"];
  return [name || "AGY", "#b7c3da"];
}

function sessionStatus(tag, run) {
  const status = run.permissions?.length ? "待你確認" : run.hold ? "待核對" :
    run.active?.status === "stopping" ? "停止中" : run.streaming ? "執行中" :
    run.queue.length ? "已排隊" : run.pending ? "送達待確認" : "";
  return status ? tag + " · " + status : tag;
}

export function updateCard(s) {
  const key = sessKey(s), card = sessionCards.get(key);
  const run = getRun(key);
  const [name, color] = identity(s);
  if (sessKey(state.activeSession) === key) {
    $("deskTitle").textContent = "⚡ " + ({agy:"AGY", codex:"Codex", claude:"Claude", strata:"本地模型"}[s.provider]) + " 工作台";
    const stText = sessionStatus("", run).replace(/^ · /,"");
    $("deskState").textContent = run.streaming ? "思考執行中…" : (stText || "待命中");
    $("deskState").classList.toggle("busy", !!run.streaming);
  }
  if (!card) return;
  card.style.setProperty("--model-color",color);
  card.classList.toggle("running", !!run.streaming);
  card.querySelector(".sess-dot").classList.toggle("busy", !!run.streaming);
  card.querySelector(".sess-meta span:last-child").textContent = sessionStatus(name, run);
  let badge = card.querySelector(".sess-run-pill");
  if (run.streaming) {
    if (!badge) {
      badge = document.createElement("span");
      badge.className = "sess-run-pill";
      badge.textContent = "⚡ 執行中";
      card.querySelector(".sess-row")?.append(badge);
    }
  } else if (badge) {
    badge.remove();
  }
}

export function highlightSession(s) {
  $("wsTree").querySelector(".sess-card.active")?.classList.remove("active");
  const card = sessionCards.get(sessKey(s));
  card?.classList.add("active");
  if (card) {
    const tree = $("wsTree");
    const rect = card.getBoundingClientRect(), view = tree.getBoundingClientRect();
    if (rect.bottom > view.bottom - 60 || rect.top < view.top)
      card.scrollIntoView({block:"center", behavior:"instant"});
  }
  updateCard(s);
}

export function renderSidebar(filterText = "") {
  sessionCards.clear();
  const tree = $("wsTree");
  const q = (filterText || "").trim().toLowerCase();
  tree.innerHTML = "";

  const visible=libraryFilter();
  const top=state.workspaces.flatMap(w=>w.sessions||[]).filter(s=>s.pinned && !s.archived)
    .sort((a,b)=>a.pinRank-b.pinRank);
  const split=top.length && !q && ["","pins"].includes($("libraryFilter").value);
  const sections=state.workspaces.map((ws,i)=>[ws,i]);
  if(split)sections.unshift([{kind:"pinned",name:"置頂對話",path:"@pinned",sessions:top},-1]);
  sections.forEach(([ws,wsIdx]) => {
    const pinned=ws.kind==="pinned";
    const sessions = (ws.sessions || []).filter((s) =>
      (!split || pinned || !s.pinned) && visible(s) && (!state.filter || state.filter === s.provider) && (!q || `${ws.name} ${ws.path} ${s.cwd} ${s.title} ${s.category||""} ${s.provider} ${s.model || ""}`.toLowerCase().includes(q))
    );
    if ((state.filter || $("libraryFilter").value) && !sessions.length) return;
    if (q && !sessions.length && !`${ws.name} ${ws.path}`.toLowerCase().includes(q)) return;

    if(!sessions.length && !ws.registered && ws.sessions?.length)return;
    const standalone = pinned || ws.kind === "independent";
    const wsKey = pinned ? "@pinned" : standalone ? "@independent" : ws.path.toLowerCase();
    const isCollapsed = !q && !$("libraryFilter").value && state.collapsedWs.has(wsKey);

    const grp = document.createElement("div");
    grp.className = "ws-group" + (isCollapsed ? " collapsed" : "");

    const head = document.createElement("div");
    head.className = "ws-group-head";
    head.draggable = !standalone && !q && !state.filter;
    head.title = maskEmail || standalone ? "" : `${ws.path}\n（可拖曳上下調整順序）`;
    head.innerHTML = `
      <div class="ws-group-title">
        <span class="ws-caret">&#9662;</span>
        <span>&#128193;</span>
        <span class="ws-group-name">${escHtml(ws.name)}</span>
        <span class="pill">${sessions.length}</span>
      </div>
      <div class="ws-group-tools">
        <button class="ws-mini-btn" data-act="rules" title="查看規則檔">規則</button>
        <button class="ws-mini-btn" data-act="new" title="開新對話">+</button>
        <button class="ws-mini-btn" data-act="menu" title="改名 / 移動 / 移除">&#8942;</button>
      </div>
    `;

    if (standalone) {
      if(pinned){
        head.querySelector('[data-act="new"]').remove();
        head.querySelector(".ws-group-title span:nth-child(2)").textContent="📌";
      }
      head.querySelector('[data-act="rules"]').remove();
      head.querySelector('[data-act="menu"]').remove();
    } else if (!ws.registered) {
      head.querySelector('[data-act="new"]').remove();
    }

    // Drag workspace to reorder
    head.addEventListener("dragstart", (e) => {
      dragData = { type: "ws", wsPath: ws.path };
      e.dataTransfer.effectAllowed = "move";
    });
    head.addEventListener("dragover", (e) => {
      if (!standalone && dragData?.type === "ws" && dragData.wsPath !== ws.path) {
        e.preventDefault();
        grp.classList.add("drag-over");
      }
    });
    head.addEventListener("dragleave", () => grp.classList.remove("drag-over"));
    head.addEventListener("drop", async (e) => {
      grp.classList.remove("drag-over");
      if (standalone || dragData?.type !== "ws" || dragData.wsPath === ws.path) return;
      e.preventDefault();
      const paths = state.workspaces.map((w) => w.path);
      const from = paths.indexOf(dragData.wsPath);
      const to = paths.indexOf(ws.path);
      if (from < 0 || to < 0) return;
      const [moved] = paths.splice(from, 1);
      paths.splice(to, 0, moved);
      dragData = null;
      await apiPost("/api/workspaces/reorder", { paths });
      bus.emit("bootstrap:reload", {});
    });

    head.addEventListener("click", (e) => {
      const act = e.target.closest("[data-act]")?.dataset?.act;
      if (act === "new") { e.stopPropagation(); openNewChatModal(ws.path, state.filter); return; }
      if (act === "rules") { e.stopPropagation(); bus.emit("workspace:openRules", { cwd: ws.path, kind: ws.kind }); return; }
      if (act === "menu") { openWorkspaceMenu(e, ws, wsIdx); return; }
      const nowCollapsed = grp.classList.toggle("collapsed");
      if (nowCollapsed) state.collapsedWs.add(wsKey);
      else state.collapsedWs.delete(wsKey);
      saveCollapsedWs();
      if (!standalone) bus.emit("workspace:load", { cwd: ws.path, rel: "" });
    });

    const body = document.createElement("div");
    body.className = "ws-group-body";
    for (const s of sessions) {
      const key = sessKey(s);
      const run = getRun(key);
      const isActive = state.activeSession && sessKey(state.activeSession) === key;
      const card = document.createElement("div");
      card.className = "sess-card" + (isActive ? " active" : "");
      card.setAttribute("role", "button");
      card.tabIndex = 0;
      card.draggable = !q && !state.filter && !$("libraryFilter").value;
      sessionCards.set(key, card);
      card.onkeydown = e => {
        if (e.target === card && ["Enter", " "].includes(e.key)) {
          e.preventDefault();
          card.click();
        }
      };
      card.innerHTML = `
        <div class="sess-row">
          <span class="sess-dot ${escHtml(s.provider)} ${run.streaming ? "busy" : ""}"></span>
          <span class="sess-title">${s.pinned && !pinned ? "📌 " : ""}${escHtml(s.title)}</span>
        </div>
        <div class="sess-meta">
          <span>${escHtml(String(s.updatedAt || "").replace("T", " ").slice(0,16))}</span>
          <span></span>
        </div>
        <button class="sess-menu-btn" type="button" title="改名 / 置頂 / 刪除">&#8942;</button>
      `;

      updateCard(s);
      // Drag session card to reorder within workspace
      card.addEventListener("dragstart", (e) => {
        e.stopPropagation();
        dragData = { type: "sess", wsPath: ws.path, key };
        e.dataTransfer.effectAllowed = "move";
      });
      card.addEventListener("dragover", (e) => {
        if (dragData?.type === "sess" && dragData.wsPath === ws.path && dragData.key !== key) {
          e.preventDefault();
          card.classList.add("drag-over");
        }
      });
      card.addEventListener("dragleave", () => card.classList.remove("drag-over"));
      card.addEventListener("drop", async (e) => {
        card.classList.remove("drag-over");
        if (dragData?.type !== "sess" || dragData.wsPath !== ws.path || dragData.key === key) return;
        e.preventDefault();
        const keys = sessions.map((x) => sessKey(x));
        const from = keys.indexOf(dragData.key);
        const to = keys.indexOf(key);
        if (from < 0 || to < 0) return;
        const [moved] = keys.splice(from, 1);
        keys.splice(to, 0, moved);
        dragData = null;
        await apiPost("/api/sessions/reorder", { cwd: ws.path || "@independent", keys });
        bus.emit("bootstrap:reload", {});
      });

      card.addEventListener("click", () => bus.emit("session:select", s));
      card.querySelector(".sess-menu-btn").addEventListener("click", (ev) => openSessionMenu(ev, s));
      if(s.category){
        const badge=document.createElement("span");
        badge.className="session-category";
        badge.textContent=s.category;
        badge.title=s.category;
        card.querySelector(s.childCount?".sess-meta":".sess-row").insertBefore(badge,
          s.childCount?card.querySelector(".sess-meta span:last-child"):null);
      }
      body.appendChild(card);
      addChildren(s,card,body);
    }
    if (!sessions.length) {
      body.textContent=ws.sessions?.length?"對話已置頂或封存":"尚無對話，點右側 + 開新對話";
    }

    grp.append(head, body);
    tree.appendChild(grp);
  });
  if(!tree.childElementCount)tree.textContent="沒有符合條件的對話";

}

export function initSidebarResizer() {
  const saved = Number(localStorage.getItem("agy_v2_sb_w") || "0");
  if (saved >= 210 && saved <= 480) document.documentElement.style.setProperty("--sb-w", `${saved}px`);
  $("sbResizer")?.addEventListener("pointerdown", (ev) => {
    ev.preventDefault();
    const startX = ev.clientX;
    const startW = $("sidebar").getBoundingClientRect().width;
    const move = (e) => {
      const w = Math.round(Math.max(210, Math.min(480, startW + (e.clientX - startX))));
      document.documentElement.style.setProperty("--sb-w", `${w}px`);
      try { localStorage.setItem("agy_v2_sb_w", String(w)); } catch {}
    };
    const up = () => { window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", up); };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  });
}

let maskEmail = localStorage.getItem("agy_v2_mask_email") === "1";
let lastQuotaProvider = "agy";
let lastQuotaData = null;

function showAccount(label) {
  const el = $("quotaAccount");
  el.textContent = maskEmail ? "••••••••" : label;
  el.removeAttribute("title");
  if (!maskEmail && label.includes("@")) el.title = label;
}

function barColor(pct) {
  return !Number.isFinite(pct) ? "" : pct < 20 ? "low" : pct < 50 ? "warn" : "";
}

function track(value) {
  return `<div class="quota-track"><div class="quota-fill ${barColor(value)}" style="width:${value ?? 0}%"></div></div>`;
}

function quotaWindow(data, field) {
  const reset = data?.[field+"ResetAt"];
  const left = reset ? Math.ceil((reset * 1000 - Date.now()) / 60000) : null;
  const raw = data?.[field];
  if (!Number.isFinite(raw) || raw < 0 || raw > 100 || (left !== null && left <= 0))
    return {value:null, short:"—", detail:"待取樣"};
  const time = !left ? "" : left >= 1440 ? Math.floor(left/1440)+" 天 "+Math.floor(left%1440/60)+" 小時" :
    (left >= 60 ? Math.floor(left/60)+" 小時 " : "") + left%60+" 分";
  return {value:raw, short:Math.round(raw)+"%", detail:raw.toFixed(1)+"%"+
    (time ? " · "+time.replace(/ 0 分$/, "")+"後重置" : "")};
}

function quotaLine(label, item) {
  return `<div class="quota-bar-row">
    <div class="quota-bar-lbl"><span>${label}</span><span>${item.detail}</span></div>
    ${track(item.value)}</div>`;
}

function quotaCell(name, ...items) {
  const values = items.map(item=>item.short).join(" / ");
  const tip = items.length===2 ? "剩餘額度 · 每週 "+items[0].short+"，5 小時 "+items[1].short : "剩餘額度 "+values;
  return `<div class="quota-cell ${barColor(items[0].value)}" title="${tip}">
    <div class="quota-cell-head"><strong>${name}</strong><span>${values}</span></div>
    <div class="quota-mini-bars">${items.map(item=>track(item.value)).join("")}</div></div>`;
}

function syncQuotaFold() {
  const fold = localStorage.getItem("agy_v2_quota_fold_"+lastQuotaProvider) === "1";
  $("quotaToggle").setAttribute("aria-expanded", String(!fold));
  $("quotaArrow").textContent = fold ? "▾" : "▴";
  $("quotaToggle").title = fold ? "展開額度明細" : "收合額度明細";
  if ($("quotaDetails")) $("quotaDetails").hidden = fold;
}

function renderQuotaCard(provider, d) {
  showAccount(provider === "strata" ? "本地模型" : d.account || provider.toUpperCase());
  $("quotaPlan").textContent = d.plan || "";
  $("quotaPlan").hidden = !d.plan;
  const body = $("quotaBody");
  $("quotaPanel").hidden = true;
  if (provider === "strata") {
    body.innerHTML = `
      <div>狀態：${d.online ? `🟢 在線 (${d.latencyMs}ms)` : "🔴 離線"}</div>
      <div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">預設模型：${escHtml(d.model || "--")}</div>
    `;
    return;
  }
  if (provider === "claude") {
    $("quotaRefreshBtn").title = "重新偵測本機 Claude Code CLI 狀態";
    body.innerHTML = `
      <div>狀態：${d.available ? "🟢 Claude Code CLI 可用" : "🔴 未偵測到 claude CLI"}</div>
      <div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">版本：${escHtml(d.version || "--")}</div>
    `;
    return;
  }
  const codex = provider === "codex";
  const pools = codex ? [["Codex",d]] : [["Gemini Models",d.gemini],["Claude & GPT",d.claude]];
  if (!codex && !d.updatedAt && pools.every(([,p])=>p?.fiveH==null && p?.week==null)) {
    body.textContent = "尚無 AGY 額度快照，請確認 agy /usage 可用後按 ↻";
    return;
  }
  $("quotaRefreshBtn").title = codex ? "重新查詢 Codex CLI 登入帳號與額度" : "重新查詢 agy /usage，回合結束時也會更新";
  $("quotaPanel").hidden = false;
  $("quotaTitle").textContent = codex ? "Codex · 剩餘額度" : "🔋 剩餘額度（週 / 5h）";
  let summary = "", detail = "";
  for (const [name, pool] of pools) {
    const week = quotaWindow(pool,"week"), h5 = quotaWindow(pool,"fiveH");
    summary += codex ? quotaCell("5 小時",h5)+quotaCell("每週",week) : quotaCell(name.split(" ")[0],week,h5);
    const rows = [quotaLine("週",week),quotaLine("5h",h5)];
    detail += `<div class="quota-group"><strong>${name}</strong>${(codex ? rows.reverse() : rows).join("")}</div>`;
  }
  $("quotaSummary").innerHTML = summary;
  body.innerHTML = `<div id="quotaDetails">${detail}</div><div class="quota-foot">
    <button type="button" class="btn sm" data-usage="${provider}">${codex ? "Codex 用量" : "AGY 原生用量"} ↗</button>
    <span></span></div>`;
  syncQuotaFold();
  const stamp = body.querySelector(".quota-foot span");
  const at = new Date(d.updatedAt || NaN);
  const source = d.stale ? "查詢失敗 · 舊樣本" : d.source === "account" ? "CLI 查詢" :
    d.source === "cli" ? "最近回報" : "本機快照";
  const note = codex && ({
    signedOut: "請先登入 Codex", apiKey: "API Key 無訂閱額度",
    unsupported: "此登入方式無額度資料", unavailable: "CLI 查詢失敗，請按 ↻",
    changed: "帳號變更，請按 ↻", limitsUnavailable: "額度查詢失敗，請按 ↻"
  })[d.status];
  stamp.textContent = Number.isFinite(at.getTime()) ? source+" · "+
    at.toLocaleString("zh-TW",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",hour12:false}) : note || "尚待取樣";
  stamp.classList.toggle("stale", !!d.stale || !!note);
}

export function initQuotaControls() {
  // A late quota response can shrink the list after selection has already scrolled into view.
  const tree = $("wsTree");
  let previousHeight = tree.clientHeight;
  new ResizeObserver(() => {
    const currentHeight = tree.clientHeight;
    const card = tree.querySelector(".sess-card.active");
    if (card && currentHeight > 0 && currentHeight < previousHeight) {
      const bottom = card.getBoundingClientRect().bottom - tree.getBoundingClientRect().top;
      if (bottom > currentHeight && bottom <= previousHeight + 1)
        tree.scrollTop += Math.ceil(bottom-currentHeight)+4;
    }
    previousHeight = currentHeight;
  }).observe(tree);
  $("quotaToggle").onclick = () => {
    const fold = $("quotaToggle").getAttribute("aria-expanded")==="true";
    localStorage.setItem("agy_v2_quota_fold_"+lastQuotaProvider, fold ? "1" : "0");
    syncQuotaFold();
  };
  $("quotaBody").onclick = async e => {
    const provider = e.target.closest("[data-usage]")?.dataset.usage;
    if (provider) (await import("./insights.js")).openAnalytics(provider);
  };
  function pollQuota() {
    if (lastQuotaProvider === "strata" || lastQuotaProvider === "claude" || document.hidden || quotaPending) return;
    if (!lastQuotaData) {
      if (Date.now()-lastRead >= 60000) refreshQuota(lastQuotaProvider);
      return;
    }
    renderQuotaCard(lastQuotaProvider, lastQuotaData);
    const pools = lastQuotaProvider === "agy" ? [lastQuotaData.gemini,lastQuotaData.claude] : [lastQuotaData];
    const expired = pools.some(pool =>
      ["week","fiveH"].some(key=>pool?.[key]!=null && pool[key+"ResetAt"]*1000<=Date.now()));
    const retry = ["changed","unavailable","limitsUnavailable"].includes(lastQuotaData.status);
    if (expired || Date.now()-lastRead >= (retry ? 60000 : 300000))
      refreshQuota(lastQuotaProvider, false, expired);
  }
  setInterval(pollQuota, 30000);
  document.addEventListener("visibilitychange", pollQuota);
  bus.on("codex:login", () => {
    if (lastQuotaProvider !== "codex") return;
    ++quotaSeq;
    $("quotaRefreshBtn").disabled = false;
    $("quotaRefreshBtn").removeAttribute("aria-busy");
    quotaPending = false;
    lastRead = Date.now();
    lastQuotaData = {account:"Codex CLI", status:"changed"};
    renderQuotaCard("codex", lastQuotaData);
  });
  let wsWasOpenBeforePrivacy = false;
  function privacy(toggled = false) {
    document.documentElement.classList.toggle("private", maskEmail);
    $("chatCwdBtn").textContent = maskEmail ? "" : state.activeSession?.cwd || state.activeWsCwd || "--";
    if (maskEmail) {
      document.querySelectorAll(".tool-tab-pill[title], #queueBanner span[title], .history-more[title]")
        .forEach(node => node.removeAttribute("title"));
    }
    if (toggled) {
      const sh = $("shell");
      if (maskEmail) {
        wsWasOpenBeforePrivacy = !!sh?.classList.contains("ws-open");
        sh?.classList.remove("ws-open");
      } else if (wsWasOpenBeforePrivacy) {
        sh?.classList.add("ws-open");
        wsWasOpenBeforePrivacy = false;
      }
    }
    $("privacyBtn").textContent = maskEmail ? "👁 已遮路徑" : "👁 遮路徑/帳號";
    for (const btn of [$("privacyBtn"),$("quotaMaskBtn")]) {
      btn.title = "僅隱藏工作區真實磁碟路徑與帳號名稱；對話標題與功能選單維持正常顯示。暫離請按「遮住全畫面」";
      btn.setAttribute("aria-pressed",String(maskEmail));
    }
    if (lastQuotaData) renderQuotaCard(lastQuotaProvider, lastQuotaData);
    renderSidebar($("searchInput").value);
  }
  $("privacyBtn").onclick = $("quotaMaskBtn").onclick = () => {
    maskEmail = !maskEmail;
    try { localStorage.setItem("agy_v2_mask_email", maskEmail ? "1" : "0"); } catch {}
    bus.emit("privacy:changed");
    privacy(true);
  };
  privacy(false);
  $("engineTabs").onclick = e => {
    const button = e.target.closest("button");
    if (!button) return;
    state.filter = button.dataset.filter;
    for (const b of $("engineTabs").children) b.classList.toggle("selected", b === button);
    renderSidebar($("searchInput").value);
  };
  $("newLocal").onclick = () => openNewChatModal(state.activeWsCwd, "strata");
  $("quotaRefreshBtn")?.addEventListener("click", () => refreshQuota(lastQuotaProvider, false, true));
}

let quotaSeq = 0;
let quotaPending = false;
let lastRead = 0;
export async function refreshQuota(provider, reuse = false, force = false) {
  if (reuse && provider === lastQuotaProvider && lastQuotaData && Date.now() - lastRead < 10000) return;
  const ticket = ++quotaSeq;
  quotaPending = true;
  $("quotaRefreshBtn").disabled = true;
  $("quotaRefreshBtn").setAttribute("aria-busy", "true");
  const changed = lastQuotaProvider !== provider;
  lastQuotaProvider = provider || "agy";
  $("accountBtn").hidden = ["strata", "claude"].includes(lastQuotaProvider);
  if (changed || !lastQuotaData) {
    lastQuotaData = null;
    showAccount(lastQuotaProvider === "strata" ? "本地模型" : lastQuotaProvider.toUpperCase());
    $("quotaPlan").textContent = "";
    $("quotaRefreshBtn").title = "重新整理額度";
    $("quotaPlan").hidden = true;
    $("quotaPanel").hidden = true;
    $("quotaBody").textContent = "讀取中…";
  }
  try {
    const query = force && lastQuotaProvider!=="strata" ? "?force=1" : "";
    const d = await apiGet(`/api/quota/${encodeURIComponent(lastQuotaProvider)}${query}`);
    if (ticket !== quotaSeq) return;
    if (lastQuotaProvider === "strata") {
      state.localCatalog = d;
      if (state.activeSession?.provider === "strata") localControls(sessKey(state.activeSession));
    }
    lastQuotaData = d;
    lastRead = Date.now();
    renderQuotaCard(lastQuotaProvider, d);
  } catch {
    if (ticket === quotaSeq) {
      lastQuotaData = null;
      lastRead = Date.now();
      showAccount(lastQuotaProvider.toUpperCase());
      $("quotaPlan").textContent = "";
      $("quotaPlan").hidden = true;
      $("quotaSummary").textContent = "";
      $("quotaPanel").hidden = true;
      $("quotaBody").textContent = "額度讀取失敗，請按 ↻ 重試";
    }
  } finally {
    if (ticket === quotaSeq) {
      quotaPending = false;
      $("quotaRefreshBtn").disabled = false;
      $("quotaRefreshBtn").removeAttribute("aria-busy");
    }
  }
}
