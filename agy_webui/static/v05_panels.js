/* AGY WebUI v0.5 — Session Manager, Memory Starfield Inspector & Daily Scheduler Controller */
(function () {
  const LS_V05 = {
    GROUPED: "agy_webui_sess_grouped",
    COLLAPSED_GROUPS: "agy_webui_sess_collapsed_groups",
    INJECT_MEM: "agy_webui_inject_memory",
    LAYOUT_RATIOS: "agy_webui_layout_ratios",
    MEM_SIDE_COLLAPSED: "agy_webui_mem_side_collapsed",
    SHOW_SUPERSEDED: "agy_webui_show_superseded",
    SHOW_ARCHIVED: "agy_webui_show_archived",
  };

  const DEFAULT_RATIOS = {
    sidebarW: 0.165,   // % of window width
    sessH: 0.26,       // % of window height
    composerH: 0.075,  // % of window height
    memSideW: 0.22,    // % of main width
    schedLeftW: 0.28,  // % of main width
    personaLeftW: 0.24, // % of main width
  };
  let ratios = { ...DEFAULT_RATIOS };
  try {
    const saved = JSON.parse(localStorage.getItem(LS_V05.LAYOUT_RATIOS) || "{}");
    if (saved && typeof saved === "object") ratios = { ...DEFAULT_RATIOS, ...saved };
  } catch {}

  function saveRatios() {
    localStorage.setItem(LS_V05.LAYOUT_RATIOS, JSON.stringify(ratios));
  }

  function applyLayoutRatios() {
    const vw = window.innerWidth || 1440;
    const vh = window.innerHeight || 900;
    const root = document.documentElement;
    const sbPx = Math.round(Math.max(220, Math.min(vw * 0.42, vw * ratios.sidebarW)));
    const mainW = Math.max(400, vw - (document.getElementById("app")?.classList.contains("sidebar-collapsed") ? 0 : sbPx));
    const sessPx = Math.round(Math.max(105, Math.min(vh * 0.58, vh * ratios.sessH)));
    const compPx = Math.round(Math.max(48, Math.min(vh * 0.4, vh * ratios.composerH)));
    const memPx = Math.round(Math.max(250, Math.min(mainW * 0.52, mainW * ratios.memSideW)));
    const schedPx = Math.round(Math.max(280, Math.min(mainW * 0.58, mainW * ratios.schedLeftW)));
    const personaPx = Math.round(Math.max(260, Math.min(mainW * 0.48, mainW * (ratios.personaLeftW || DEFAULT_RATIOS.personaLeftW))));

    root.style.setProperty("--sidebar-w", sbPx + "px");
    root.style.setProperty("--sess-h", sessPx + "px");
    root.style.setProperty("--composer-h", compPx + "px");
    root.style.setProperty("--mem-side-w", memPx + "px");
    root.style.setProperty("--sched-left-w", schedPx + "px");
    root.style.setProperty("--persona-left-w", personaPx + "px");
    if (starfield && currentView === "memory") starfield.resize();
    if (window.PersonasUI && currentView === "personas") window.PersonasUI.redrawRadar();
  }

  function bindResizer(elId, axis, onMove, onReset) {
    const el = $id(elId);
    if (!el) return;
    el.addEventListener("dblclick", () => {
      onReset();
      saveRatios();
      applyLayoutRatios();
    });
    el.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      el.classList.add("dragging");
      document.body.classList.add(axis === "col" ? "resizing-col" : "resizing-row");
      const startX = e.clientX;
      const startY = e.clientY;
      const startRatios = { ...ratios };
      const move = (ev) => {
        onMove(ev.clientX - startX, ev.clientY - startY, startRatios);
        applyLayoutRatios();
      };
      const up = () => {
        el.classList.remove("dragging");
        document.body.classList.remove("resizing-col", "resizing-row");
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", up);
        saveRatios();
      };
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
    });
  }

  let currentView = "chat";
  let starfield = null;
  let graphCache = null;
  let selectedNode = null;
  let notesCache = [];
  let activeNoteSlug = "";
  let showArchived = localStorage.getItem(LS_V05.SHOW_ARCHIVED) === "1";
  let showSuperseded = localStorage.getItem(LS_V05.SHOW_SUPERSEDED) !== "0";
  let groupedMode = localStorage.getItem(LS_V05.GROUPED) !== "0";
  let collapsedGroups = new Set(JSON.parse(localStorage.getItem(LS_V05.COLLAPSED_GROUPS) || "[]"));
  let expandedSubFolders = new Set(JSON.parse(localStorage.getItem("agy_webui_expanded_subfolders") || "[]"));
  let currentReportFile = "";

  const $id = (id) => document.getElementById(id);

  function saveCollapsedGroups() {
    localStorage.setItem(LS_V05.COLLAPSED_GROUPS, JSON.stringify([...collapsedGroups]));
  }
  function saveExpandedSubFolders() {
    localStorage.setItem("agy_webui_expanded_subfolders", JSON.stringify([...expandedSubFolders]));
  }

  /* =========================================================
   * 1. Top View Switcher (💬 對話 / 🌌 記憶星海 / 🎭 靈魂 / ⏰ 排程 / 📊 數據星象 / 📁 子代理)
   * ========================================================= */
  function switchView(view, opts = {}) {
    currentView = view;
    if (view !== "chat" || !opts.keepChatroom) {
      if (window.ChatroomsUI?.closeRoomView) window.ChatroomsUI.closeRoomView();
    }
    document.querySelectorAll(".view-tab").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === view);
    });
    const crOpen = view === "chat" && Boolean(opts.keepChatroom || window.ChatroomsUI?.isOpen?.());
    const topCtrl = $id("chatTopControls");
    if (topCtrl) topCtrl.style.display = (view === "chat" && !crOpen) ? "flex" : "none";
    const chatWrap = $id("chatViewWrap");
    const memView = $id("memoryView");
    const personaView = $id("personasView");
    const schedView = $id("scheduleView");
    const anView = $id("analyticsView");
    const opsView = $id("opsView");
    const subView = $id("subagentView");
    if (chatWrap) chatWrap.style.display = (view === "chat" && !crOpen) ? "flex" : "none";
    if (memView) memView.classList.toggle("active", view === "memory");
    if (personaView) personaView.classList.toggle("active", view === "personas");
    if (schedView) schedView.classList.toggle("active", view === "schedules");
    if (anView) anView.classList.toggle("active", view === "analytics");
    if (opsView) opsView.classList.toggle("active", view === "ops");
    if (subView) subView.classList.toggle("active", view === "subagent");

    if (view === "memory") {
      $id("memTabDot")?.classList.remove("show");
      ensureStarfield();
      starfield.setVisible(true);
      requestAnimationFrame(() => starfield.resize());
      setTimeout(() => starfield.resize(), 80);
      loadMemoryGraph();
    } else if (starfield) {
      starfield.setVisible(false);
    }

    if (view === "personas") {
      $id("personaTabDot")?.classList.remove("show");
      if (window.PersonasUI) window.PersonasUI.load();
    }

    if (view === "schedules") {
      $id("schedTabDot")?.classList.remove("show");
      window.RadarSchedulerPanel?.loadSchedules?.();
    }

    if (view === "analytics") {
      if (window.V07) window.V07.loadAnalytics();
    }

    if (view === "ops") {
      if (window.OpsUI) window.OpsUI.load();
    }
  }

  function fmtSubTok(n) {
    n = Number(n) || 0;
    if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
    return String(n);
  }

  function renderSubagentTreeBox(parentSid, children) {
    const treeBox = document.createElement("div");
    treeBox.className = "subagent-tree";
    for (const c of children) {
      const subBtn = document.createElement("button");
      subBtn.className = "subagent-node";
      subBtn.dataset.subId = c.sessionId;
      const mShort = (c.model || "未知模型").replace(/\s*\([^)]*\)/g, "").trim();
      subBtn.title = `${c.role} (${c.typeName})\n使用模型：${c.model || "未知"}\n點擊進入子代理穿透視圖`;
      subBtn.innerHTML =
        `<span class="sub-status-dot ${escapeHtml(c.status || "done")}"></span>` +
        `<div class="sub-node-main">` +
        `<div class="sub-node-role">${escapeHtml(c.modelEmoji || "🤖")} ${escapeHtml(c.role)}</div>` +
        `<div class="sub-node-meta"><strong style="color:${escapeHtml(c.modelColor || "#93c5fd")}">${escapeHtml(mShort)}</strong> · ${escapeHtml(c.typeName)} · ${c.stepCount || 0}步 · ${fmtSubTok(c.totalTokens)} tok</div>` +
        `</div>`;
      subBtn.onclick = (e) => {
        e.stopPropagation();
        if (window.V07) window.V07.openSubagent(c.sessionId, parentSid);
      };
      treeBox.appendChild(subBtn);
    }
    return treeBox;
  }

  function createFolderToggleBtn(parentSid, count) {
    const isExpanded = expandedSubFolders.has(parentSid);
    const folderBtn = document.createElement("button");
    folderBtn.type = "button";
    folderBtn.className = "sess-folder-toggle";
    folderBtn.title = `展開 / 收合 ${count} 隻子代理資料夾`;
    folderBtn.textContent = `${isExpanded ? "▾" : "▸"} 📁${count}`;
    folderBtn.onclick = (e) => {
      e.stopPropagation();
      if (expandedSubFolders.has(parentSid)) expandedSubFolders.delete(parentSid);
      else expandedSubFolders.add(parentSid);
      saveExpandedSubFolders();
      loadSessionsTree();
    };
    return folderBtn;
  }

  /* ---------- Shared Vertical Floating Context / More Menu for Sidebar Rows ---------- */
  const MORE_DOTS_SVG =
    '<svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">' +
    '<circle cx="8" cy="3.2" r="1.45"/><circle cx="8" cy="8" r="1.45"/><circle cx="8" cy="12.8" r="1.45"/>' +
    "</svg>";

  let _sessMenuEl = null;
  let _sessMenuRow = null;
  let _sessMenuBound = false;

  function closeSessActionMenu() {
    if (_sessMenuEl) {
      _sessMenuEl.classList.remove("show");
      _sessMenuEl.innerHTML = "";
    }
    if (_sessMenuRow) {
      _sessMenuRow.classList.remove("menu-open");
      _sessMenuRow = null;
    }
  }

  function ensureSessMenuEl() {
    if (!_sessMenuEl) {
      _sessMenuEl = document.createElement("div");
      _sessMenuEl.id = "sessActionMenu";
      _sessMenuEl.className = "sess-ctx-menu";
      _sessMenuEl.setAttribute("role", "menu");
      _sessMenuEl.addEventListener("click", (e) => e.stopPropagation());
      document.body.appendChild(_sessMenuEl);
    }
    if (!_sessMenuBound) {
      _sessMenuBound = true;
      document.addEventListener("click", () => closeSessActionMenu());
      document.addEventListener("contextmenu", (e) => {
        if (!e.target?.closest?.(".sess-row")) closeSessActionMenu();
      });
      document.addEventListener("keydown", (e) => {
        if (e.key === "Escape") closeSessActionMenu();
      });
      window.addEventListener("resize", () => closeSessActionMenu());
      $id("sessionList")?.addEventListener("scroll", () => closeSessActionMenu(), { passive: true });
    }
    return _sessMenuEl;
  }

  function openSessActionMenu(row, items, anchor) {
    // anchor: HTMLElement (more button) or { x, y } (right-click coordinates)
    const wasSameRow = _sessMenuRow === row && _sessMenuEl?.classList.contains("show") && anchor instanceof HTMLElement;
    closeSessActionMenu();
    if (wasSameRow || !items || !items.length) return;

    const menu = ensureSessMenuEl();
    menu.innerHTML = "";
    for (const it of items) {
      if (it.divider) {
        const sep = document.createElement("div");
        sep.className = "sess-ctx-sep";
        menu.appendChild(sep);
        continue;
      }
      const b = document.createElement("button");
      b.type = "button";
      b.className = "sess-ctx-item" + (it.danger ? " danger" : "");
      b.setAttribute("role", "menuitem");
      b.innerHTML = `<span class="sess-ctx-ico">${escapeHtml(it.icon || "")}</span><span>${escapeHtml(it.label || "")}</span>`;
      b.onclick = async (e) => {
        e.stopPropagation();
        closeSessActionMenu();
        try {
          await it.onClick?.(e);
        } catch (err) {
          window.log?.("[sess-menu] " + (err?.message || err));
        }
      };
      menu.appendChild(b);
    }

    _sessMenuRow = row;
    row.classList.add("menu-open");
    menu.style.visibility = "hidden";
    menu.classList.add("show");

    const mw = menu.offsetWidth || 164;
    const mh = menu.offsetHeight || 140;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    let left = 0;
    let top = 0;
    if (anchor instanceof HTMLElement) {
      const r = anchor.getBoundingClientRect();
      // Prefer opening right beside the sidebar edge so it doesn't cover adjacent session cards
      left = r.right + 6;
      if (left + mw > vw - 8) left = Math.max(8, r.left - mw - 6);
      top = r.top - 4;
      if (top + mh > vh - 10) top = Math.max(8, vh - mh - 10);
    } else {
      left = Math.min(anchor.x + 2, vw - mw - 8);
      top = Math.min(anchor.y + 2, vh - mh - 10);
    }
    menu.style.left = Math.max(8, Math.round(left)) + "px";
    menu.style.top = Math.max(8, Math.round(top)) + "px";
    menu.style.visibility = "";
  }

  function attachSessRowMenu(row, items, folderBtn = null) {
    const moreBtn = document.createElement("button");
    moreBtn.type = "button";
    moreBtn.className = "sess-more-btn";
    moreBtn.title = "更多操作（亦可對卡片按右鍵）";
    moreBtn.setAttribute("aria-label", "更多操作");
    moreBtn.innerHTML = MORE_DOTS_SVG;
    moreBtn.onclick = (e) => {
      e.stopPropagation();
      openSessActionMenu(row, items, moreBtn);
    };
    row.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      e.stopPropagation();
      openSessActionMenu(row, items, { x: e.clientX, y: e.clientY });
    });

    if (folderBtn) {
      row.classList.add("has-folder");
      const tail = document.createElement("div");
      tail.className = "sess-tail";
      tail.append(folderBtn, moreBtn);
      row.appendChild(tail);
    } else {
      row.appendChild(moreBtn);
    }
    return moreBtn;
  }

  /* =========================================================
   * 2. Enhanced Cross-Workspace Session Sidebar (+ Subagent Folder Tree + Folder & Item Drag Reorder)
   * ========================================================= */
  let dragPayload = null; // { mode: "item"|"section", kind?: "agy"|"local"|"cat", section?: string, id: string, pinned?: boolean }

  function clearAllDragMarkers() {
    document.querySelectorAll("#sessionList .drag-over-top, #sessionList .drag-over-bottom, #sessionList .is-dragging, #sessionList .drag-over-box").forEach((el) => {
      el.classList.remove("drag-over-top", "drag-over-bottom", "is-dragging", "drag-over-box");
    });
  }

  function wireDragSection(secEl, hdrEl, secId) {
    if (!secEl || !hdrEl || !secId) return;
    secEl.dataset.sectionId = secId;
    hdrEl.setAttribute("draggable", "true");
    hdrEl.classList.add("is-draggable-hdr");

    hdrEl.addEventListener("dragstart", (e) => {
      dragPayload = { mode: "section", id: secId };
      secEl.classList.add("is-dragging");
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = "move";
        try {
          e.dataTransfer.setData("text/plain", secId);
          e.dataTransfer.setDragImage(secEl, 20, 14);
        } catch {}
      }
    });

    hdrEl.addEventListener("dragend", () => {
      dragPayload = null;
      clearAllDragMarkers();
    });

    secEl.addEventListener("dragover", (e) => {
      if (!dragPayload) return;
      if (dragPayload.mode === "section") {
        if (dragPayload.id === secId) return;
        e.preventDefault();
        e.stopPropagation();
        if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
        const rect = secEl.getBoundingClientRect();
        const after = e.clientY > rect.top + rect.height / 2;
        secEl.classList.toggle("drag-over-top", !after);
        secEl.classList.toggle("drag-over-bottom", after);
        return;
      }
      // Allow dropping an AGY session directly onto the Pinned section header to pin it at top
      if (dragPayload.mode === "item" && dragPayload.kind === "agy" && secId === "sec:pinned" && !dragPayload.pinned) {
        e.preventDefault();
        e.stopPropagation();
        if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
        secEl.classList.add("drag-over-box");
      }
    });

    secEl.addEventListener("dragleave", (e) => {
      if (!secEl.contains(e.relatedTarget)) {
        secEl.classList.remove("drag-over-top", "drag-over-bottom", "drag-over-box");
      }
    });

    secEl.addEventListener("drop", async (e) => {
      if (!dragPayload) return;
      if (dragPayload.mode === "section") {
        if (dragPayload.id === secId) return;
        e.preventDefault();
        e.stopPropagation();
        const rect = secEl.getBoundingClientRect();
        const after = e.clientY > rect.top + rect.height / 2;
        const srcId = dragPayload.id;
        dragPayload = null;
        clearAllDragMarkers();

        const box = $id("sessionList");
        if (!box) return;
        const allSecIds = [...box.querySelectorAll(":scope > .sess-section[data-section-id]")]
          .map((el) => el.dataset.sectionId)
          .filter(Boolean)
          .filter((x) => x !== srcId);
        const targetIdx = allSecIds.indexOf(secId);
        if (targetIdx < 0) return;
        allSecIds.splice(after ? targetIdx + 1 : targetIdx, 0, srcId);
        try {
          const secStoreKey = (typeof window.getWorkbenchMode === "function" && window.getWorkbenchMode() === "claude") ? "__claude_sections__" : "__sections__";
          await window.api("/api/sessions/reorder", { section: secStoreKey, order: allSecIds });
          await loadSessionsTree();
        } catch (err) {
          window.log?.("[reorder-section] " + err.message);
        }
        return;
      }
      // Dropping a normal AGY item directly onto the Pinned section container/header
      if (dragPayload.mode === "item" && dragPayload.kind === "agy" && secId === "sec:pinned" && !dragPayload.pinned) {
        e.preventDefault();
        e.stopPropagation();
        const src = { ...dragPayload };
        dragPayload = null;
        clearAllDragMarkers();
        const box = $id("sessionList");
        const curPinned = [...(box?.querySelectorAll('[data-drag-section="pinned"]') || [])]
          .map((el) => el.dataset.dragId)
          .filter((x) => x && x !== src.id);
        curPinned.unshift(src.id);
        try {
          await window.api("/api/sessions/reorder", {
            section: "pinned",
            order: curPinned,
            pinSessionId: src.id,
            pinned: true,
          });
          await loadSessionsTree();
        } catch (err) {
          window.log?.("[reorder] " + err.message);
        }
      }
    });
  }

  function wireDragRow(dragEl, opts) {
    // opts: { kind: "agy"|"local"|"cat", section: string, id: string, pinned?: boolean }
    if (!dragEl || !opts.id) return;
    dragEl.setAttribute("draggable", "true");
    dragEl.dataset.dragKind = opts.kind;
    dragEl.dataset.dragSection = opts.section;
    dragEl.dataset.dragId = opts.id;

    dragEl.addEventListener("dragstart", (e) => {
      if (e.target.closest(".sess-acts, .sess-more-btn, .sess-folder-toggle, .subagent-tree")) {
        e.preventDefault();
        return;
      }
      e.stopPropagation();
      dragPayload = { mode: "item", ...opts };
      dragEl.classList.add("is-dragging");
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = "move";
        try { e.dataTransfer.setData("text/plain", opts.id); } catch {}
      }
    });

    dragEl.addEventListener("dragend", () => {
      dragPayload = null;
      clearAllDragMarkers();
    });

    dragEl.addEventListener("dragover", (e) => {
      if (!dragPayload || dragPayload.mode !== "item") return;
      if (dragPayload.kind !== opts.kind) return;
      if (opts.kind !== "agy" && dragPayload.section !== opts.section) return;
      if (dragPayload.id === opts.id && dragPayload.section === opts.section) return;
      e.preventDefault();
      e.stopPropagation();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
      const rect = dragEl.getBoundingClientRect();
      const after = e.clientY > rect.top + rect.height / 2;
      dragEl.classList.toggle("drag-over-top", !after);
      dragEl.classList.toggle("drag-over-bottom", after);
    });

    dragEl.addEventListener("dragleave", () => {
      dragEl.classList.remove("drag-over-top", "drag-over-bottom");
    });

    dragEl.addEventListener("drop", async (e) => {
      if (!dragPayload || dragPayload.mode !== "item") return;
      if (dragPayload.kind !== opts.kind) return;
      if (opts.kind !== "agy" && dragPayload.section !== opts.section) return;
      if (dragPayload.id === opts.id && dragPayload.section === opts.section) return;
      e.preventDefault();
      e.stopPropagation();

      const rect = dragEl.getBoundingClientRect();
      const after = e.clientY > rect.top + rect.height / 2;
      const src = { ...dragPayload };
      dragPayload = null;
      clearAllDragMarkers();

      const box = $id("sessionList");
      if (!box) return;
      const secEls = [...box.querySelectorAll(`[data-drag-section="${CSS.escape(opts.section)}"]`)];
      const ids = secEls.map((el) => el.dataset.dragId).filter(Boolean).filter((x) => x !== src.id);
      const targetIdx = ids.indexOf(opts.id);
      if (targetIdx < 0) return;
      ids.splice(after ? targetIdx + 1 : targetIdx, 0, src.id);

      const body = { section: opts.section, order: ids };
      if (opts.kind === "agy") {
        const targetPinned = opts.section === "pinned";
        if (Boolean(src.pinned) !== targetPinned) {
          body.pinSessionId = src.id;
          body.pinned = targetPinned;
        }
      }
      try {
        await window.api("/api/sessions/reorder", body);
        await loadSessionsTree();
      } catch (err) {
        window.log?.("[reorder] " + err.message);
      }
    });
  }

  function renderSessionRow(s, sectionKey = "all") {
    const wrap = document.createElement("div");
    wrap.className = "sess-tree-item";

    const row = document.createElement("div");
    const isRunning = Boolean(window.state?.busySessions?.has(s.sessionId));
    row.className = "sess-row" + (s.sessionId === window.state?.sessionId ? " active" : "") + (s.archived ? " archived" : "") + (isRunning ? " is-running" : "");
    row.dataset.sessionId = s.sessionId;
    wireDragRow(wrap, { kind: "agy", section: sectionKey, id: s.sessionId, pinned: Boolean(s.pinned) });

    const children = Array.isArray(s.children) ? s.children : [];
    const isExpanded = expandedSubFolders.has(s.sessionId);

    const mainBtn = document.createElement("button");
    mainBtn.className = "sess-main-btn";
    const pinPrefix = s.pinned ? "📌 " : "";
    const modelDot = s.modelColor
      ? `<span class="sess-model-dot" style="background:${escapeHtml(s.modelColor)};color:${escapeHtml(s.modelColor)}" title="記憶模型：${escapeHtml(s.modelLabel || s.savedModel || "")}"></span>`
      : "";
    const metaParts = [(s.updatedAt || "").replace("T", " ").slice(0, 16)];
    if (s.modelLabel) metaParts.push((s.modelEmoji ? s.modelEmoji + " " : "") + s.modelLabel.split(" ")[0]);
    if (!groupedMode && s.workspaceName) metaParts.push(s.workspaceName);
    if (s.archived) metaParts.push("已封存");
    mainBtn.innerHTML =
      `<div class="sess-title sess-title-flex" title="${escapeHtml(s.title)}">${modelDot}<span class="sess-title-text">${escapeHtml(pinPrefix + s.title)}</span><span class="sess-running-pill"${isRunning ? "" : ' style="display:none"'}>⚡ 執行中</span></div>` +
      `<div class="sess-meta">${escapeHtml(metaParts.filter(Boolean).join(" · "))}</div>`;
    mainBtn.onclick = () => {
      if (s.cwd && $id("cwdInput")) {
        $id("cwdInput").value = s.cwd;
        localStorage.setItem("agy_webui_cwd", s.cwd);
      }
      if (currentView !== "chat") switchView("chat");
      window.attachSession(s.sessionId);
    };

    row.appendChild(mainBtn);
    const folderBtn = children.length > 0 ? createFolderToggleBtn(s.sessionId, children.length) : null;
    attachSessRowMenu(
      row,
      [
        {
          icon: s.pinned ? "📍" : "📌",
          label: s.pinned ? "取消置頂" : "置頂對話",
          onClick: async () => {
            await window.api("/api/sessions/pin", { sessionId: s.sessionId, pinned: !s.pinned });
            await loadSessionsTree();
          },
        },
        {
          icon: "✏️",
          label: "重新命名",
          onClick: async () => {
            const next = prompt("輸入新的對話名稱（留空則恢復預設）：", s.customTitle || s.title || "");
            if (next === null) return;
            await window.api("/api/sessions/rename", { sessionId: s.sessionId, title: next });
            await loadSessionsTree();
          },
        },
        {
          icon: s.archived ? "♻️" : "📦",
          label: s.archived ? "取消封存" : "封存隱藏",
          onClick: async () => {
            await window.api("/api/sessions/archive", { sessionId: s.sessionId, archived: !s.archived });
            await loadSessionsTree();
          },
        },
        { divider: true },
        {
          icon: "🗑️",
          label: "刪除對話",
          danger: true,
          onClick: async () => {
            const ok = confirm(`確定要刪除對話「${s.title}」嗎？\n\n按「確定」後可選擇僅從清單移除或連同本機紀錄檔一起刪除。`);
            if (!ok) return;
            const purge = confirm("是否同時永久刪除硬碟上的 brain / conversations 檔案？\n（按「取消」則僅從 WebUI 清單永久隱藏，不刪硬碟檔）");
            await window.api("/api/sessions/delete", { sessionId: s.sessionId, purgeDisk: purge });
            if (window.state?.sessionId === s.sessionId) {
              window.state.sessionId = null;
              if ($id("chat")) $id("chat").innerHTML = "";
              if ($id("sessInfo")) $id("sessInfo").textContent = "已刪除目前對話";
            }
            await loadSessionsTree();
          },
        },
      ],
      folderBtn
    );
    wrap.appendChild(row);

    if (children.length > 0 && isExpanded) {
      wrap.appendChild(renderSubagentTreeBox(s.sessionId, children));
    }

    return wrap;
  }

  let lastRenderedWorkbench = "";
  let sessionsLoadSeq = 0;

  function renderSessionLoading(box, isClaudeWb, hasExistingRows) {
    if (!box) return;
    if (hasExistingRows) {
      if (!box.querySelector(".sess-scan-bar")) {
        const bar = document.createElement("div");
        bar.className = "sess-scan-bar";
        bar.title = isClaudeWb ? "正在掃描 Claude Code 對話…" : "正在掃描 AGY 對話…";
        box.prepend(bar);
      }
      return;
    }
    const label = isClaudeWb
      ? "正在掃描本機 Claude Code 對話…"
      : "正在掃描本機 AGY 對話…";
    const sub = isClaudeWb
      ? "讀取 WebUI 與本機 CLI 歷史紀錄中"
      : "讀取專案對話與子代理紀錄中";
    box.innerHTML =
      `<div class="sess-loading-card" role="status" aria-live="polite">` +
        `<div class="sess-loading-title"><span class="sess-loading-dot"></span><span>${label}</span></div>` +
        `<div class="sess-progress-track"><div class="sess-progress-bar"></div></div>` +
        `<div style="font-size:10.5px;opacity:.8">${sub}</div>` +
      `</div>`;
  }

  async function loadSessionsTree() {
    const cwd = ($id("cwdInput")?.value || "").trim();
    const q = ($id("sessSearch")?.value || "").trim();
    const box = $id("sessionList");
    const isClaudeWb = typeof window.getWorkbenchMode === "function" && window.getWorkbenchMode() === "claude";
    const curWb = isClaudeWb ? "claude" : "agy";
    const mySeq = ++sessionsLoadSeq;
    const hasExisting = Boolean(
      box &&
      lastRenderedWorkbench === curWb &&
      box.children.length > 0 &&
      !box.querySelector(".sess-loading-card")
    );
    renderSessionLoading(box, isClaudeWb, hasExisting);

    const url = `/api/sessions/tree?cwd=${encodeURIComponent(cwd)}&q=${encodeURIComponent(q)}&archived=${showArchived ? "1" : "0"}`;
    let data;
    try {
      data = await window.api(url);
    } catch (err) {
      if (mySeq === sessionsLoadSeq && box) {
        box.querySelector(".sess-scan-bar")?.remove();
        if (!hasExisting) {
          const msg = window.escapeHtml ? window.escapeHtml(err?.message || "載入失敗") : String(err?.message || "載入失敗");
          box.innerHTML = `<div class="sess-loading-card" role="alert"><div class="sess-loading-title">掃描對話失敗</div><div style="font-size:10.5px;color:#fca5a5">${msg}</div></div>`;
        }
      }
      throw err;
    }
    if (mySeq !== sessionsLoadSeq) return data.sessions || [];
    if (!box) return data.sessions || [];
    lastRenderedWorkbench = curWb;
    box.innerHTML = "";

    const archBtn = $id("sessArchivedToggle");
    if (archBtn) {
      archBtn.classList.toggle("on", showArchived);
      archBtn.textContent = data.archivedCount ? `📦 ${data.archivedCount}` : "📦";
      archBtn.title = showArchived ? "隱藏已封存對話" : `顯示已封存對話 (${data.archivedCount || 0})`;
    }
    $id("sessGroupToggle")?.classList.toggle("on", groupedMode);

    if (data.claudeProvider && typeof window.renderClaudeCliStatus === "function") {
      window.renderClaudeCliStatus(data.claudeProvider);
    }
    if (data.claudeTree?.summary && typeof window.renderClaudeUsageDock === "function") {
      window.renderClaudeUsageDock(data.claudeTree.summary);
    }
    if (data.localProvider && window.V07?.renderLocalProvider) {
      window.V07.renderLocalProvider(data.localProvider);
    }

    if (typeof window.getWorkbenchMode === "function" && window.getWorkbenchMode() === "claude") {
      const clTree = data.claudeTree || {};
      const clAll = clTree.sessions || [];
      const clPinned = clTree.pinned || [];
      const clGroups = clTree.groups || [];
      if (archBtn) {
        archBtn.classList.toggle("on", showArchived);
        archBtn.textContent = clTree.archivedCount ? `📦 ${clTree.archivedCount}` : "📦";
        archBtn.title = showArchived ? "隱藏已封存對話" : `顯示已封存對話 (${clTree.archivedCount || 0})`;
      }
      if (!clAll.length) {
        if (q) {
          box.innerHTML = `<div style="font-size:11.5px; color:var(--muted); padding:8px; text-align:center">沒有符合條件的 Claude Code 對話</div>`;
        } else {
          const emptyBtn = document.createElement("button");
          emptyBtn.className = "local-empty-cta";
          emptyBtn.textContent = "＋ 開一間 Claude Code 對話";
          emptyBtn.onclick = () => window.newClaudeSession?.();
          box.appendChild(emptyBtn);
        }
        return [];
      }

      const renderClaudeRow = (cr, sectionKey) => {
        const row = document.createElement("div");
        const isRunning = Boolean(window.state?.busySessions?.has(cr.sessionId));
        row.className = "sess-row" + (cr.sessionId === window.state?.sessionId ? " active" : "") + (cr.archived ? " archived" : "") + (isRunning ? " is-running" : "");
        row.dataset.sessionId = cr.sessionId;
        wireDragRow(row, { kind: "claude", section: sectionKey, id: cr.sessionId, pinned: Boolean(cr.pinned) });
        const mainBtn = document.createElement("button");
        mainBtn.className = "sess-main-btn";
        const pinPrefix = cr.pinned ? "📌 " : "";
        const dotColor = cr.modelColor || "#d97757";
        const metaParts = [(cr.updatedAt || "").replace("T", " ").slice(0, 16), cr.modelLabel || cr.model || "default"];
        if (!groupedMode && cr.workspaceName) metaParts.push(cr.workspaceName);
        if (Number(cr.costUsd || 0) > 0) metaParts.push(`$${Number(cr.costUsd).toFixed(cr.costUsd < 0.01 ? 4 : 2)}`);
        if (cr.archived) metaParts.push("已封存");
        mainBtn.innerHTML =
          `<div class="sess-title sess-title-flex" title="${escapeHtml(cr.title)}"><span class="sess-model-dot" style="background:${escapeHtml(dotColor)};color:${escapeHtml(dotColor)}"></span><span class="sess-title-text">${escapeHtml(pinPrefix + cr.title)}</span><span class="sess-running-pill"${isRunning ? "" : ' style="display:none"'}>⚡ 執行中</span></div>` +
          `<div class="sess-meta">${escapeHtml(metaParts.filter(Boolean).join(" · "))}</div>`;
        mainBtn.onclick = () => {
          if (cr.cwd && $id("cwdInput")) {
            $id("cwdInput").value = cr.cwd;
            localStorage.setItem("agy_webui_cwd", cr.cwd);
          }
          if (currentView !== "chat") switchView("chat");
          window.attachSession(cr.sessionId);
        };
        row.appendChild(mainBtn);
        attachSessRowMenu(row, [
          {
            icon: cr.pinned ? "📍" : "📌",
            label: cr.pinned ? "取消置頂" : "置頂對話",
            onClick: async () => {
              await window.api("/api/sessions/pin", { sessionId: cr.sessionId, pinned: !cr.pinned });
              await loadSessionsTree();
            },
          },
          {
            icon: "✏️",
            label: "重新命名",
            onClick: async () => {
              const next = prompt("輸入新的 Claude Code 對話名稱：", cr.customTitle || cr.title || "");
              if (next === null) return;
              await window.api("/api/sessions/rename", { sessionId: cr.sessionId, title: next });
              await loadSessionsTree();
            },
          },
          {
            icon: cr.archived ? "♻️" : "📦",
            label: cr.archived ? "取消封存" : "封存隱藏",
            onClick: async () => {
              await window.api("/api/sessions/archive", { sessionId: cr.sessionId, archived: !cr.archived });
              await loadSessionsTree();
            },
          },
          { divider: true },
          {
            icon: "🗑️",
            label: "刪除對話",
            danger: true,
            onClick: async () => {
              if (!confirm(`確定刪除 Claude Code 對話「${cr.title}」？`)) return;
              await window.api("/api/sessions/delete", { sessionId: cr.sessionId });
              if (window.state?.sessionId === cr.sessionId) {
                window.state.sessionId = null;
                localStorage.removeItem("agy_webui_last_claude_session");
                if ($id("chat")) $id("chat").innerHTML = "";
                if ($id("sessInfo")) $id("sessInfo").textContent = "已刪除 Claude Code 對話";
                if (typeof window.setBusy === "function") window.setBusy(false);
              }
              await loadSessionsTree();
            },
          },
        ]);
        return row;
      };

      const clSectionBlocks = [];
      if (clPinned.length) {
        const pinKey = "__claude_pinned__";
        const isPinCollapsed = collapsedGroups.has(pinKey) && !q;
        const sec = document.createElement("div");
        sec.className = "sess-section";
        const hdr = document.createElement("div");
        hdr.className = "sess-group-hdr";
        hdr.title = "點一下收合／展開；按住拖曳可移動整個置頂資料夾順序";
        hdr.innerHTML = `<span><span class="drag-grip">⠿</span> ${isPinCollapsed ? "▸" : "▾"} 📌 置頂對話</span><span class="cnt">${clPinned.length}</span>`;
        hdr.onclick = () => {
          if (collapsedGroups.has(pinKey)) collapsedGroups.delete(pinKey);
          else collapsedGroups.add(pinKey);
          saveCollapsedGroups();
          loadSessionsTree();
        };
        wireDragSection(sec, hdr, "sec:claude_pinned");
        sec.appendChild(hdr);
        if (!isPinCollapsed) {
          for (const s of clPinned) sec.appendChild(renderClaudeRow(s, "claude_pinned"));
        }
        clSectionBlocks.push({ id: "sec:claude_pinned", el: sec });
      }

      if (groupedMode) {
        for (const g of clGroups) {
          const key = "__cl_grp__" + (g.cwd || "__default__");
          const secKey = "claude_group:" + (g.cwd || "__default__");
          const secId = "sec:" + secKey;
          const isCollapsed = collapsedGroups.has(key) && !q;
          const sec = document.createElement("div");
          sec.className = "sess-section";
          const hdr = document.createElement("div");
          hdr.className = "sess-group-hdr";
          hdr.title = `${g.cwd || ""}\n點一下收合／展開；按住拖曳可移動整個資料夾順序`;
          hdr.innerHTML = `<span><span class="drag-grip">⠿</span> ${isCollapsed ? "▸" : "▾"} 📁 ${escapeHtml(g.name)}</span><span class="cnt">${g.sessions.length}</span>`;
          hdr.onclick = () => {
            if (collapsedGroups.has(key)) collapsedGroups.delete(key);
            else collapsedGroups.add(key);
            saveCollapsedGroups();
            loadSessionsTree();
          };
          wireDragSection(sec, hdr, secId);
          sec.appendChild(hdr);
          if (!isCollapsed) {
            for (const s of g.sessions) sec.appendChild(renderClaudeRow(s, secKey));
          }
          clSectionBlocks.push({ id: secId, el: sec });
        }
      } else {
        const normalAll = clAll.filter((x) => !x.pinned);
        if (normalAll.length) {
          const sec = document.createElement("div");
          sec.className = "sess-section";
          const hdr = document.createElement("div");
          hdr.className = "sess-group-hdr";
          hdr.innerHTML = `<span><span class="drag-grip">⠿</span> ✦ 所有 Claude 對話</span><span class="cnt">${normalAll.length}</span>`;
          wireDragSection(sec, hdr, "sec:claude_all");
          sec.appendChild(hdr);
          for (const s of normalAll) sec.appendChild(renderClaudeRow(s, "claude_all"));
          clSectionBlocks.push({ id: "sec:claude_all", el: sec });
        }
      }

      const savedSecOrder = Array.isArray(clTree.sectionOrder) ? clTree.sectionOrder : [];
      if (savedSecOrder.length) {
        const rank = new Map(savedSecOrder.map((id, idx) => [id, idx]));
        clSectionBlocks.sort((a, b) => {
          const ra = rank.has(a.id) ? rank.get(a.id) : 9999;
          const rb = rank.has(b.id) ? rank.get(b.id) : 9999;
          return ra - rb;
        });
      }
      for (const blk of clSectionBlocks) box.appendChild(blk.el);
      return clAll;
    }

    const pinned = data.pinned || [];
    const catRooms = data.catRooms || [];
    const localRooms = data.localRooms || [];
    const chatrooms = data.chatrooms || null;
    const groups = data.groups || [];
    const all = data.sessions || [];

    const hasChatrooms = Boolean(chatrooms && (chatrooms.all || []).length);
    if (!all.length && !catRooms.length && !localRooms.length && !hasChatrooms) {
      box.innerHTML = `<div style="font-size:11.5px; color:var(--muted); padding:8px; text-align:center">沒有符合條件的對話</div>`;
      return [];
    }

    const sectionBlocks = [];

    if (window.ChatDockUI?.updateData) {
      window.ChatDockUI.updateData({ chatrooms, catRooms });
    }

    if (!window.ChatDockUI && hasChatrooms && window.ChatroomsUI?.renderSidebarSection) {
      const crSec = window.ChatroomsUI.renderSidebarSection(chatrooms, {
        query: q,
        collapsedGroups,
        wireDragSection,
        onToggleCollapse: () => {
          saveCollapsedGroups();
          loadSessionsTree();
        },
      });
      if (crSec) {
        crSec.dataset.module = "chatrooms";
        sectionBlocks.push({ id: "sec:chatrooms", el: crSec });
      }
    }

    if (!window.ChatDockUI && catRooms.length && !q) {
      const catKey = "__cat_rooms__";
      const isCatCollapsed = collapsedGroups.has(catKey);
      const sec = document.createElement("div");
      sec.className = "sess-section";
      sec.dataset.module = "personas";
      const hdr = document.createElement("div");
      hdr.className = "sess-group-hdr";
      hdr.title = "點一下收合／展開；按住拖曳可移動整個資料夾順序";
      hdr.innerHTML = `<span><span class="drag-grip">⠿</span> ${isCatCollapsed ? "▸" : "▾"} 🐱 每日工作筆記小屋</span><span class="cnt">${catRooms.length}</span>`;
      hdr.onclick = () => {
        if (collapsedGroups.has(catKey)) collapsedGroups.delete(catKey);
        else collapsedGroups.add(catKey);
        saveCollapsedGroups();
        loadSessionsTree();
      };
      wireDragSection(sec, hdr, "sec:cat_rooms");
      sec.appendChild(hdr);
      if (!isCatCollapsed) {
        for (const r of catRooms) {
          const row = document.createElement("div");
          const isRoomRunning = Boolean(r.sessionId && window.state?.busySessions?.has(r.sessionId));
          row.className = "sess-row cat-room-row" + (r.sessionId && r.sessionId === window.state?.sessionId ? " active" : "") + (isRoomRunning ? " is-running" : "");
          if (r.sessionId) row.dataset.sessionId = r.sessionId;
          row.style.setProperty("--p-color", r.color || "#a855f7");
          const mainBtn = document.createElement("button");
          mainBtn.className = "sess-main-btn cat-room-main";
          const statusTxt = r.running
            ? "✍️ 寫日記中…"
            : r.wroteToday
            ? "今日已寫"
            : r.sessionId
            ? (r.lastDiaryDate || "待寫日記")
            : "尚未創刊";
          const lockIco = r.allowVisit ? "" : " 🔒";
          mainBtn.innerHTML =
            `<div class="cat-mini-ava" style="--p-color:${escapeHtml(r.color || "#a855f7")}"><img draggable="false" src="${escapeHtml(r.avatar || "")}" alt="${escapeHtml(r.name)}" /><span class="ava-fb">${escapeHtml(r.emoji || "🐱")}</span></div>` +
            `<div style="min-width:0; flex:1">` +
            `<div class="sess-title sess-title-flex" title="${escapeHtml(r.roomTitle)}"><span class="sess-title-text">${escapeHtml(r.roomTitle)}${lockIco}</span><span class="sess-running-pill"${isRoomRunning ? "" : ' style="display:none"'}>⚡ 執行中</span></div>` +
            `<div class="sess-meta">${r.wroteToday ? '<span class="cat-dot-ok"></span>' : ""}${escapeHtml(statusTxt)}${r.stickyCount ? ` · 📌${r.stickyCount}` : ""}${r.scratchpadCount ? ` · 📝${r.scratchpadCount}` : ""}</div>` +
            `</div>`;
          const img = mainBtn.querySelector("img");
          if (img) {
            const w = img.parentElement;
            if (img.complete && img.naturalWidth > 0) w.classList.add("has-img");
            img.addEventListener("load", () => w.classList.add("has-img"));
          }
          mainBtn.onclick = () => {
            if (r.sessionId) {
              if (currentView !== "chat") switchView("chat");
              window.attachSession(r.sessionId);
            } else if (window.PersonasUI) {
              window.PersonasUI.openCatById(r.catId);
            }
          };
          row.appendChild(mainBtn);
          const roomChildren = Array.isArray(r.children) ? r.children : [];
          const roomFolderBtn = r.sessionId && roomChildren.length > 0 ? createFolderToggleBtn(r.sessionId, roomChildren.length) : null;
          attachSessRowMenu(
            row,
            [
              {
                icon: "🎭",
                label: `查看 ${r.name} 靈魂檔案`,
                onClick: () => {
                  if (window.PersonasUI) window.PersonasUI.openCatById(r.catId);
                },
              },
              {
                icon: "✍️",
                label: `請 ${r.name} 寫今天日記`,
                onClick: () => {
                  if (window.PersonasUI) window.PersonasUI.triggerWriteDiary(r.catId);
                },
              },
            ],
            roomFolderBtn
          );
          const roomWrap = document.createElement("div");
          roomWrap.className = "sess-tree-item";
          wireDragRow(roomWrap, { kind: "cat", section: "cat_rooms", id: r.catId });
          roomWrap.appendChild(row);
          if (r.sessionId && roomChildren.length > 0 && expandedSubFolders.has(r.sessionId)) {
            roomWrap.appendChild(renderSubagentTreeBox(r.sessionId, roomChildren));
          }
          sec.appendChild(roomWrap);
        }
      }
      sectionBlocks.push({ id: "sec:cat_rooms", el: sec });
    }


    if (localRooms.length || (!q && data.localProvider?.enabled !== false)) {
      const locKey = "__local_rooms__";
      const isLocCollapsed = collapsedGroups.has(locKey) && !q;
      const sec = document.createElement("div");
      sec.className = "sess-section";
      sec.dataset.module = "localLlm";
      const hdr = document.createElement("div");
      hdr.className = "sess-group-hdr local-group-hdr";
      hdr.title = "點一下收合／展開；按住拖曳可移動整個資料夾順序";
      const onlineDot = data.localProvider?.online ? '<span class="local-dot on"></span>' : '<span class="local-dot off"></span>';
      hdr.innerHTML = `<span><span class="drag-grip">⠿</span> ${isLocCollapsed ? "▸" : "▾"} 🏠 本地模型 (0額度) ${onlineDot}</span><span class="cnt">${localRooms.length}</span>`;
      hdr.onclick = () => {
        if (collapsedGroups.has(locKey)) collapsedGroups.delete(locKey);
        else collapsedGroups.add(locKey);
        saveCollapsedGroups();
        loadSessionsTree();
      };
      wireDragSection(sec, hdr, "sec:local");
      sec.appendChild(hdr);
      if (!isLocCollapsed) {
        if (!localRooms.length) {
          const emptyBtn = document.createElement("button");
          emptyBtn.className = "local-empty-cta";
          emptyBtn.textContent = "＋ 開一間免費本地模型 對話（0 Google 額度）";
          emptyBtn.onclick = () => window.newLocalSession?.();
          sec.appendChild(emptyBtn);
        }
        for (const lr of localRooms) {
          const row = document.createElement("div");
          const isRunning = Boolean(window.state?.busySessions?.has(lr.sessionId));
          row.className = "sess-row local-room-row" + (lr.sessionId === window.state?.sessionId ? " active" : "") + (isRunning ? " is-running" : "");
          row.dataset.sessionId = lr.sessionId;
          wireDragRow(row, { kind: "local", section: "local", id: lr.sessionId });
          const mainBtn = document.createElement("button");
          mainBtn.className = "sess-main-btn";
          const metaParts = [(lr.updatedAt || "").replace("T", " ").slice(0, 16), lr.model || "Strata"];
          if (lr.lastTps) metaParts.push(`⚡ ${lr.lastTps} t/s`);
          mainBtn.innerHTML =
            `<div class="sess-title sess-title-flex" title="${escapeHtml(lr.title)}"><span class="sess-model-dot" style="background:#2dd4bf;color:#2dd4bf"></span><span class="sess-title-text">${escapeHtml(lr.title)}</span><span class="sess-running-pill"${isRunning ? "" : ' style="display:none"'}>⚡ 執行中</span></div>` +
            `<div class="sess-meta">${escapeHtml(metaParts.filter(Boolean).join(" · "))}</div>`;
          mainBtn.onclick = () => {
            if (currentView !== "chat") switchView("chat");
            window.attachSession(lr.sessionId);
          };
          row.appendChild(mainBtn);
          attachSessRowMenu(row, [
            {
              icon: "✏️",
              label: "重新命名",
              onClick: async () => {
                const next = prompt("輸入新的本地對話名稱：", lr.customTitle || lr.title || "");
                if (next === null) return;
                await window.api("/api/sessions/rename", { sessionId: lr.sessionId, title: next });
                await loadSessionsTree();
              },
            },
            { divider: true },
            {
              icon: "🗑️",
              label: "刪除本地對話",
              danger: true,
              onClick: async () => {
                if (!confirm(`確定刪除本地對話「${lr.title}」嗎？`)) return;
                await window.api("/api/sessions/delete", { sessionId: lr.sessionId });
                if (window.state?.sessionId === lr.sessionId) {
                  window.state.sessionId = null;
                  if ($id("chat")) $id("chat").innerHTML = "";
                  if ($id("sessInfo")) $id("sessInfo").textContent = "已刪除本地對話";
                }
                await loadSessionsTree();
              },
            },
          ]);
          sec.appendChild(row);
        }
      }
      sectionBlocks.push({ id: "sec:local", el: sec });
    }

    if (pinned.length) {
      const pinKey = "__pinned_rooms__";
      const isPinCollapsed = collapsedGroups.has(pinKey) && !q;
      const sec = document.createElement("div");
      sec.className = "sess-section";
      const hdr = document.createElement("div");
      hdr.className = "sess-group-hdr";
      hdr.title = "點一下收合／展開；按住拖曳可移動整個置頂資料夾順序";
      hdr.innerHTML = `<span><span class="drag-grip">⠿</span> ${isPinCollapsed ? "▸" : "▾"} 📌 置頂對話</span><span class="cnt">${pinned.length}</span>`;
      hdr.onclick = () => {
        if (collapsedGroups.has(pinKey)) collapsedGroups.delete(pinKey);
        else collapsedGroups.add(pinKey);
        saveCollapsedGroups();
        loadSessionsTree();
      };
      wireDragSection(sec, hdr, "sec:pinned");
      sec.appendChild(hdr);
      if (!isPinCollapsed) {
        for (const s of pinned) sec.appendChild(renderSessionRow(s, "pinned"));
      }
      sectionBlocks.push({ id: "sec:pinned", el: sec });
    }

    if (groupedMode) {
      for (const g of groups) {
        const key = g.cwd || "__default__";
        const secKey = "group:" + key;
        const secId = "sec:" + secKey;
        const isCollapsed = collapsedGroups.has(key) && !q;
        const sec = document.createElement("div");
        sec.className = "sess-section";
        const hdr = document.createElement("div");
        hdr.className = "sess-group-hdr";
        hdr.title = `${g.cwd || ""}\n點一下收合／展開；按住拖曳可移動整個資料夾順序`;
        hdr.innerHTML = `<span><span class="drag-grip">⠿</span> ${isCollapsed ? "▸" : "▾"} 📁 ${escapeHtml(g.name)}</span><span class="cnt">${g.sessions.length}</span>`;
        hdr.onclick = () => {
          if (collapsedGroups.has(key)) collapsedGroups.delete(key);
          else collapsedGroups.add(key);
          saveCollapsedGroups();
          loadSessionsTree();
        };
        wireDragSection(sec, hdr, secId);
        sec.appendChild(hdr);
        if (!isCollapsed) {
          for (const s of g.sessions) sec.appendChild(renderSessionRow(s, secKey));
        }
        sectionBlocks.push({ id: secId, el: sec });
      }
    } else {
      const normalAll = all.filter((x) => !x.pinned);
      if (normalAll.length) {
        const sec = document.createElement("div");
        sec.className = "sess-section";
        const hdr = document.createElement("div");
        hdr.className = "sess-group-hdr";
        hdr.innerHTML = `<span><span class="drag-grip">⠿</span> 💬 所有對話</span><span class="cnt">${normalAll.length}</span>`;
        wireDragSection(sec, hdr, "sec:all");
        sec.appendChild(hdr);
        for (const s of normalAll) sec.appendChild(renderSessionRow(s, "all"));
        sectionBlocks.push({ id: "sec:all", el: sec });
      }
    }

    // Apply persisted folder/section order!
    const savedSecOrder = Array.isArray(data.sectionOrder) ? data.sectionOrder : [];
    if (savedSecOrder.length) {
      const rank = new Map(savedSecOrder.map((id, idx) => [id, idx]));
      sectionBlocks.sort((a, b) => {
        const ra = rank.has(a.id) ? rank.get(a.id) : 9999;
        const rb = rank.has(b.id) ? rank.get(b.id) : 9999;
        return ra - rb;
      });
    }
    for (const blk of sectionBlocks) {
      box.appendChild(blk.el);
    }
    return all;
  }

  /* =========================================================
   * 3. 3D Memory Starfield & AutoDream Controller
   * ========================================================= */
  function ensureMemSideOpen() {
    const memLayout = $id("memoryLayout");
    if (!memLayout || !memLayout.classList.contains("side-collapsed")) return;
    memLayout.classList.remove("side-collapsed");
    try { localStorage.setItem(LS_V05.MEM_SIDE_COLLAPSED, "0"); } catch {}
    if (starfield) setTimeout(() => starfield.resize(), 30);
  }

  function ensureStarfield() {
    if (starfield) return starfield;
    const canvas = $id("starfieldCanvas");
    starfield = new window.MemoryStarfield(canvas, {
      onSelect: (node) => {
        selectedNode = node;
        if (node) ensureMemSideOpen();
        renderNodeInspector(node);
      },
    });
    starfield.setShowSuperseded(showSuperseded);
    return starfield;
  }

  function renderNodeInspector(node) {
    const titleEl = $id("memInspectorTitle");
    const statusBanner = $id("memNodeStatusBanner");
    const realityBox = $id("memNodeRealityBox");
    const idEl = $id("memNodeId");
    const labelEl = $id("memNodeLabel");
    const catEl = $id("memNodeCat");
    const sumEl = $id("memNodeSummary");
    const tagsEl = $id("memNodeTags");
    const impEl = $id("memNodeImp");
    const coreEl = $id("memNodeCore");
    const fadeBtn = $id("memNodeFadeBtn");
    const restoreBtn = $id("memNodeRestoreBtn");
    const delBtn = $id("memNodeDelBtn");

    if (!node) {
      titleEl.textContent = "➕ 新增 / 點選一顆星星檢視";
      if (statusBanner) statusBanner.style.display = "none";
      if (realityBox) realityBox.style.display = "none";
      idEl.value = "";
      labelEl.value = "";
      catEl.value = "project";
      sumEl.value = "";
      tagsEl.value = "";
      impEl.value = "0.75";
      coreEl.checked = false;
      if (fadeBtn) fadeBtn.style.display = "none";
      if (restoreBtn) restoreBtn.style.display = "none";
      delBtn.style.display = "none";
      return;
    }
    const isSup = node.status === "superseded";
    titleEl.textContent = (isSup ? "🌫️ 歷史灰星：" : "✨ 編輯記憶星：") + node.label;
    if (statusBanner) {
      if (isSup) {
        const at = (node.supersededAt || "").replace("T", " ").slice(0, 16);
        const reason = node.supersededReason || "已被新記憶整合取代";
        statusBanner.innerHTML =
          `<div><strong>🌫️ 軟淡出歷史星</strong>（不注入 MEMORY.md，0 Token 負擔）</div>` +
          `<div style="margin-top:2px; color:#94a3b8">淡出時間：${escapeHtml(at || "未知")} ｜ 原因：${escapeHtml(reason)}</div>`;
        statusBanner.style.display = "block";
      } else {
        const decayF = typeof node.decayFactor === "number" ? node.decayFactor : 1.0;
        const effImp = typeof node.effectiveImportance === "number" ? node.effectiveImportance : Number(node.importance || 0.65);
        const ageDays = typeof node.ageDays === "number" ? node.ageDays : 0;
        const recalls = Number(node.recallCount || 0);
        const halfLife = Number(node.halfLifeDays || 14);
        const pct = Math.round(Math.max(1, Math.min(100, decayF * 100)));
        if (node.core) {
          statusBanner.innerHTML =
            `<div><strong>⭐ 核心記憶星</strong>（永久免疫時間淡化 · 命中 ${recalls} 次）</div>` +
            `<div style="margin-top:2px; color:#94a3b8">有效權重：${effImp.toFixed(2)} ｜ 距上次互動：${ageDays.toFixed(1)} 天</div>`;
        } else {
          const heatColor = pct >= 70 ? "#34d399" : pct >= 40 ? "#fbbf24" : "#94a3b8";
          statusBanner.innerHTML =
            `<div><strong style="color:${heatColor}">🔥 記憶熱度 ${pct}%</strong>（有效權重 ${effImp.toFixed(2)} · 命中 ${recalls} 次）</div>` +
            `<div style="margin-top:2px; color:#94a3b8">${halfLife} 天半衰期（永不刪檔）｜ 距上次互動：${ageDays.toFixed(1)} 天</div>`;
        }
        statusBanner.style.display = "block";
      }
    }
    if (realityBox) {
      const missing = Array.isArray(node.missingRefs) ? node.missingRefs : [];
      const verified = Array.isArray(node.verifiedRefs) ? node.verifiedRefs : [];
      if (!isSup && missing.length > 0) {
        realityBox.className = "mem-reality-box warn";
        realityBox.innerHTML =
          `<strong>⚠️ 原始碼驗真警示</strong>：工作區找不到 <code>${escapeHtml(missing.join(", "))}</code>` +
          (verified.length ? `<div style="margin-top:2px; opacity:.85">已核實：${escapeHtml(verified.join(", "))}</div>` : "");
        realityBox.style.display = "block";
      } else if (!isSup && verified.length > 0) {
        realityBox.className = "mem-reality-box ok";
        realityBox.innerHTML = `✅ 原始碼驗真通過：<code>${escapeHtml(verified.join(", "))}</code>`;
        realityBox.style.display = "block";
      } else {
        realityBox.style.display = "none";
      }
    }
    idEl.value = node.id || "";
    labelEl.value = node.label || "";
    catEl.value = node.category || "dream";
    sumEl.value = node.summary || "";
    tagsEl.value = (node.tags || []).join(", ");
    impEl.value = String(node.importance || 0.7);
    coreEl.checked = Boolean(node.core);
    if (fadeBtn) fadeBtn.style.display = isSup ? "none" : "inline-block";
    if (restoreBtn) restoreBtn.style.display = isSup ? "inline-block" : "none";
    delBtn.style.display = "inline-block";
  }

  function renderDreamLogs(dreams = [], topics = []) {
    const box = $id("dreamJournalList");
    if (!box) return;
    if (!dreams.length) {
      box.innerHTML = `<div style="font-size:12px; color:var(--muted)">尚未做過夢～點左上角「🌙 立刻做夢」讓AI 助手從最近的對話中煉出記憶星雲！</div>`;
    } else {
      box.innerHTML = dreams
        .slice()
        .reverse()
        .slice(0, 6)
        .map((d) => {
          const faded = d.supersededCount ?? d.removedCount ?? 0;
          const extra = [];
          if (faded) extra.push(`淡出 ${faded} 歷史星`);
          if (d.updatedNotesCount) extra.push(`歸檔 ${d.updatedNotesCount} 筆記`);
          if (d.staleCount) extra.push(`驗真 ${d.staleCount} 失聯`);
          return (
            `<div class="dream-log-item">` +
            `<div class="dream-log-meta">${escapeHtml((d.at || "").replace("T", " "))} · 掃描 ${d.scannedSessions || 0} 場 · 更新 ${d.touchedCount || 0} 星${extra.length ? " · " + escapeHtml(extra.join(" · ")) : ""}</div>` +
            `<div>${escapeHtml(d.journal || "")}</div>` +
            `</div>`
          );
        })
        .join("");
    }
    const topicEl = $id("dreamTopicsBox");
    if (topicEl) {
      topicEl.innerHTML = (topics || [])
        .map((t) => `<span class="badge" style="font-size:11px; margin:2px 4px 2px 0; display:inline-block">🏷️ ${escapeHtml(t)}</span>`)
        .join("");
    }
  }

  function renderMemoryMdStats(stats) {
    if (!stats || typeof stats !== "object") return;
    const lines = Number(stats.lines || 0);
    const maxLines = Number(stats.maxLines || 200);
    const b1 = $id("memMdBudget");
    if (b1) {
      b1.textContent = `${lines}/${maxLines}`;
      b1.title = `MEMORY.md 目錄行數：${lines} / ${maxLines} 行`;
    }
    const l1 = $id("memL1Stat");
    if (l1) l1.textContent = `${lines}/${maxLines}行`;
  }

  function renderTopicNotes(notes = []) {
    notesCache = Array.isArray(notes) ? notes : [];
    const badge = $id("memNotesCountBadge");
    if (badge) {
      badge.textContent = String(notesCache.length);
      badge.title = `共 ${notesCache.length} 本主題筆記`;
    }
    const l3 = $id("memL3Stat");
    if (l3) l3.textContent = `${notesCache.length}本`;
    const listEl = $id("memNotesList");
    if (!listEl) return;
    if (!notesCache.length) {
      listEl.innerHTML = `<div style="font-size:11.5px; color:var(--muted); padding:6px 2px">尚無主題筆記 — 可按右上角「✨ 整理」從記憶星海建立初始筆記，或點「➕ 新增」手寫。</div>`;
      return;
    }
    const catIcon = { project: "🔵", preference: "🟣", debug: "🟡", dream: "🌸", news: "🟢" };
    listEl.innerHTML = notesCache
      .map((nt) => {
        const ic = catIcon[nt.category] || "📘";
        const act = nt.slug === activeNoteSlug ? " active" : "";
        return (
          `<button type="button" class="mem-note-item${act}" data-note-slug="${escapeHtml(nt.slug)}">` +
          `<div class="mem-note-item-top">` +
          `<span class="mem-note-item-title">${ic} ${escapeHtml(nt.title || nt.slug)}</span>` +
          `<span class="mem-note-item-meta">${Number(nt.lineCount || 0)}行</span>` +
          `</div>` +
          `<div class="mem-note-item-sum">${escapeHtml(nt.summary || nt.relPath || "")}</div>` +
          `</button>`
        );
      })
      .join("");
    listEl.querySelectorAll("[data-note-slug]").forEach((btn) => {
      btn.onclick = () => openTopicNote(btn.dataset.noteSlug);
    });
  }

  function openNoteEditorForm(note) {
    const ed = $id("memNoteEditor");
    if (!ed) return;
    const titleHead = $id("memNoteEditorTitle");
    const slugEl = $id("memNoteSlug");
    const catEl = $id("memNoteCat");
    const titleEl = $id("memNoteTitle");
    const sumEl = $id("memNoteSummary");
    const tagsEl = $id("memNoteTags");
    const contentEl = $id("memNoteContent");
    const pathEl = $id("memNotePathHint");
    const delBtn = $id("memNoteDelBtn");
    ed.style.display = "flex";
    if (!note) {
      activeNoteSlug = "";
      if (titleHead) titleHead.textContent = "➕ 新增主題筆記（Layer 3）";
      if (slugEl) {
        slugEl.value = "";
        slugEl.readOnly = false;
      }
      if (catEl) catEl.value = "project";
      if (titleEl) titleEl.value = "";
      if (sumEl) sumEl.value = "";
      if (tagsEl) tagsEl.value = "";
      if (contentEl) contentEl.value = "";
      if (pathEl) pathEl.textContent = "儲存位置：agy_webui/data/memory/notes/<檔名代碼>.md";
      if (delBtn) delBtn.style.display = "none";
      renderTopicNotes(notesCache);
      slugEl?.focus();
      return;
    }
    activeNoteSlug = note.slug || "";
    if (titleHead) titleHead.textContent = `📝 編輯：${note.title || note.slug}`;
    if (slugEl) {
      slugEl.value = note.slug || "";
      slugEl.readOnly = true;
    }
    if (catEl) catEl.value = note.category || "project";
    if (titleEl) titleEl.value = note.title || "";
    if (sumEl) sumEl.value = note.summary || "";
    if (tagsEl) tagsEl.value = (note.tags || []).join(", ");
    if (contentEl) contentEl.value = note.content || "";
    if (pathEl) pathEl.textContent = `檔案路徑：${note.relPath || `memory/notes/${note.slug}.md`}（${Number(note.lineCount || 0)} 行）`;
    if (delBtn) delBtn.style.display = "inline-block";
    renderTopicNotes(notesCache);
  }

  async function openTopicNote(slug) {
    if (!slug) return;
    try {
      const res = await window.api(`/api/memory/notes/read?slug=${encodeURIComponent(slug)}`);
      if (res?.note) openNoteEditorForm(res.note);
    } catch (e) {
      window.log("[memory] 讀取主題筆記失敗：" + e.message);
    }
  }

  function renderDreamPhase(st) {
    const banner = $id("sfDreamBanner");
    const btn = $id("runDreamBtn");
    if (starfield) starfield.setDreaming(Boolean(st?.running), st?.phase || "idle");
    if (btn) {
      btn.disabled = Boolean(st?.running);
      btn.textContent = st?.running ? "🌙 做夢整合中…" : "🌙 立刻做夢";
    }
    if (!banner) return;
    if (st?.running || (st?.message && (st.phase === "done" || st.phase === "error"))) {
      banner.textContent = st.message || "";
      banner.classList.add("show");
      if (!st.running) {
        setTimeout(() => {
          if (!$id("runDreamBtn")?.disabled) banner.classList.remove("show");
        }, 6500);
      }
    } else {
      banner.classList.remove("show");
    }
  }

  function applyGraphData(data) {
    graphCache = data;
    const nodes = data.nodes || [];
    const edges = data.edges || [];
    const sf = ensureStarfield();
    sf.setData(nodes, edges);
    const activeCnt = data.counts ? data.counts.active : nodes.filter((n) => n.status !== "superseded").length;
    const supCnt = data.counts ? data.counts.superseded : nodes.length - activeCnt;
    const staleCnt = data.counts ? data.counts.stale : nodes.filter((n) => n.status !== "superseded" && n.missingRefs?.length).length;
    const noteCnt = data.counts && typeof data.counts.notes === "number"
      ? data.counts.notes
      : (Array.isArray(data.notes) ? data.notes.length : notesCache.length);
    const cnt = $id("sfStats");
    if (cnt) {
      cnt.textContent = `✨ ${activeCnt} 活躍${supCnt ? ` · ${supCnt} 歷史` : ""}${staleCnt ? ` · ⚠ ${staleCnt} 待驗` : ""} · 📚 ${noteCnt} 筆記 · ${edges.length} 突觸`;
    }
    const l2 = $id("memL2Stat");
    if (l2) l2.textContent = `${activeCnt}星`;
    if (Array.isArray(data.notes)) renderTopicNotes(data.notes);
    if (data.memoryMdStats) renderMemoryMdStats(data.memoryMdStats);
    const histBtn = $id("sfHistoryToggleBtn");
    if (histBtn) {
      histBtn.textContent = `🌫️ 歷史星 (${supCnt})`;
      histBtn.classList.toggle("active", showSuperseded);
    }
    if (selectedNode) {
      const updated = nodes.find((n) => n.id === selectedNode.id);
      if (updated) {
        selectedNode = updated;
        renderNodeInspector(updated);
      }
    }
    const dm = $id("dreamModelSelect");
    if (dm && data.dreamModel && [...dm.options].some((o) => o.value === data.dreamModel)) {
      dm.value = data.dreamModel;
    }
    renderDreamLogs(data.dreams || [], data.recommendedNewsTopics || []);
    if (data.dreamState) renderDreamPhase(data.dreamState);
  }

  async function loadMemoryGraph() {
    try {
      const data = await window.api("/api/memory/graph");
      applyGraphData(data);
    } catch (e) {
      window.log("[memory] " + e.message);
    }
  }

  /* =========================================================
   * 5. SSE Hook & Initialization
   * ========================================================= */
  function handleSse(msg) {
    if (!msg) return;
    if (msg.type === "dream_phase") {
      renderDreamPhase(msg.payload);
      window.log(`[dream] ${msg.payload?.message || msg.payload?.phase}`);
      if (msg.payload?.phase === "done" && currentView !== "memory") {
        $id("memTabDot")?.classList.add("show");
      }
    } else if (msg.type === "memory_pulse") {
      if (starfield) starfield.pulseNodes(msg.payload?.nodeIds || [], msg.payload?.kind || "recall");
    } else if (msg.type === "memory_graph_update") {
      applyGraphData(msg.payload);
    } else if (msg.type === "memory_notes_update") {
      if (Array.isArray(msg.payload?.notes)) renderTopicNotes(msg.payload.notes);
    } else if (window.RadarSchedulerPanel?.handleSse?.(msg, currentView)) {
      return;
    } else if (msg.type === "personas_update" || msg.type === "diary_written") {
      if (window.PersonasUI && window.PersonasUI.handleSse) window.PersonasUI.handleSse(msg);
    }
  }

  function bindUi() {
    // View tabs
    document.querySelectorAll(".view-tab").forEach((btn) => {
      btn.onclick = () => switchView(btn.dataset.view);
    });

    // Session sidebar search & toggles
    let searchTimer = null;
    $id("sessSearch")?.addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => loadSessionsTree().catch(() => {}), 180);
    });
    $id("sessGroupToggle")?.addEventListener("click", () => {
      groupedMode = !groupedMode;
      localStorage.setItem(LS_V05.GROUPED, groupedMode ? "1" : "0");
      loadSessionsTree().catch(() => {});
    });
    $id("sessArchivedToggle")?.addEventListener("click", () => {
      showArchived = !showArchived;
      localStorage.setItem(LS_V05.SHOW_ARCHIVED, showArchived ? "1" : "0");
      loadSessionsTree().catch(() => {});
    });

    // Inject memory checkbox persistence
    const inj = $id("injectMemCheck");
    if (inj) {
      inj.checked = localStorage.getItem(LS_V05.INJECT_MEM) === "1";
      inj.onchange = () => localStorage.setItem(LS_V05.INJECT_MEM, inj.checked ? "1" : "0");
    }

    // Starfield category filters
    document.querySelectorAll("[data-sf-cat]").forEach((btn) => {
      btn.onclick = () => {
        document.querySelectorAll("[data-sf-cat]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        ensureStarfield().setFilter(btn.dataset.sfCat);
      };
    });

    $id("sfResetViewBtn")?.addEventListener("click", () => ensureStarfield().resetView());
    $id("sfHistoryToggleBtn")?.addEventListener("click", () => {
      showSuperseded = !showSuperseded;
      localStorage.setItem(LS_V05.SHOW_SUPERSEDED, showSuperseded ? "1" : "0");
      $id("sfHistoryToggleBtn")?.classList.toggle("active", showSuperseded);
      ensureStarfield().setShowSuperseded(showSuperseded);
    });
    $id("sfVerifyBtn")?.addEventListener("click", async () => {
      const btn = $id("sfVerifyBtn");
      const orig = btn?.textContent || "🔍 原始碼驗真";
      if (btn) {
        btn.disabled = true;
        btn.textContent = "⏳ 掃描中…";
      }
      try {
        const cwd = ($id("cwdInput")?.value || "").trim();
        const res = await window.api("/api/memory/verify", { cwd });
        const msg = res.staleCount
          ? `🔍 原始碼驗真（0 Token）：掃描 ${res.totalWorkspaceFiles} 個檔，發現 ${res.staleCount} 顆星引用失聯檔（已標記黃環 ⚠）`
          : `✅ 原始碼驗真通過（0 Token）：掃描 ${res.totalWorkspaceFiles} 個工作區檔，核對 ${res.checkedRefs} 處檔案引用全數存在！`;
        renderDreamPhase({ running: false, phase: "done", message: msg });
        window.log(`[memory] ${msg}`);
      } catch (e) {
        window.log("[memory] verify failed: " + e.message);
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = orig;
        }
      }
    });
    $id("sfNewNodeBtn")?.addEventListener("click", () => {
      selectedNode = null;
      if (starfield) starfield.selectedId = null;
      ensureMemSideOpen();
      renderNodeInspector(null);
      $id("memNodeLabel")?.focus();
    });

    $id("runDreamBtn")?.addEventListener("click", async () => {
      try {
        const model = $id("dreamModelSelect")?.value || "gemini-4-neon";
        await window.api("/api/memory/dream", { model });
      } catch (e) {
        window.log("[dream] " + e.message);
      }
    });

    $id("dreamModelSelect")?.addEventListener("change", async () => {
      const model = $id("dreamModelSelect").value;
      try {
        await window.api("/api/memory/model", { model });
        window.log(`[dream] 做夢模型已切換為 ${model}`);
      } catch (e) {
        window.log("[dream] " + e.message);
      }
    });

    // Toggle right Memory Inspector for full-screen starfield viewing
    const memLayout = $id("memoryLayout");
    if (memLayout && localStorage.getItem(LS_V05.MEM_SIDE_COLLAPSED) === "1") {
      memLayout.classList.add("side-collapsed");
    }
    $id("toggleMemSideBtn")?.addEventListener("click", () => {
      if (!memLayout) return;
      const collapsed = memLayout.classList.toggle("side-collapsed");
      localStorage.setItem(LS_V05.MEM_SIDE_COLLAPSED, collapsed ? "1" : "0");
      if (starfield) setTimeout(() => starfield.resize(), 30);
    });

    // Bind all 5 proportional splitters + window resize auto-adaptation
    applyLayoutRatios();
    window.addEventListener("resize", () => applyLayoutRatios());
    $id("toggleSidebarBtn")?.addEventListener("click", () => {
      setTimeout(() => applyLayoutRatios(), 40);
    });

    bindResizer("sidebarResizer", "col",
      (dx, _dy, s) => { ratios.sidebarW = Math.max(0.11, Math.min(0.42, s.sidebarW + dx / Math.max(600, window.innerWidth))); },
      () => { ratios.sidebarW = DEFAULT_RATIOS.sidebarW; }
    );
    bindResizer("sessResizer", "row",
      (_dx, dy, s) => { ratios.sessH = Math.max(0.12, Math.min(0.58, s.sessH + dy / Math.max(500, window.innerHeight))); },
      () => { ratios.sessH = DEFAULT_RATIOS.sessH; }
    );
    bindResizer("composerResizer", "row",
      (_dx, dy, s) => { ratios.composerH = Math.max(0.055, Math.min(0.38, s.composerH - dy / Math.max(500, window.innerHeight))); },
      () => { ratios.composerH = DEFAULT_RATIOS.composerH; }
    );
    bindResizer("memSideResizer", "col",
      (dx, _dy, s) => {
        const mainW = Math.max(500, document.querySelector(".main")?.clientWidth || window.innerWidth);
        ratios.memSideW = Math.max(0.16, Math.min(0.52, s.memSideW - dx / mainW));
      },
      () => { ratios.memSideW = DEFAULT_RATIOS.memSideW; }
    );
    bindResizer("schedResizer", "col",
      (dx, _dy, s) => {
        const mainW = Math.max(500, document.querySelector(".main")?.clientWidth || window.innerWidth);
        ratios.schedLeftW = Math.max(0.2, Math.min(0.56, s.schedLeftW + dx / mainW));
      },
      () => { ratios.schedLeftW = DEFAULT_RATIOS.schedLeftW; }
    );
    bindResizer("personaResizer", "col",
      (dx, _dy, s) => {
        const mainW = Math.max(500, document.querySelector(".main")?.clientWidth || window.innerWidth);
        ratios.personaLeftW = Math.max(0.18, Math.min(0.46, (s.personaLeftW || DEFAULT_RATIOS.personaLeftW) + dx / mainW));
      },
      () => { ratios.personaLeftW = DEFAULT_RATIOS.personaLeftW; }
    );

    $id("memNodeSaveBtn")?.addEventListener("click", async () => {
      const payload = {
        id: $id("memNodeId").value.trim() || undefined,
        label: $id("memNodeLabel").value.trim(),
        category: $id("memNodeCat").value,
        summary: $id("memNodeSummary").value.trim(),
        tags: $id("memNodeTags").value.split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean),
        importance: parseFloat($id("memNodeImp").value || "0.75"),
        core: $id("memNodeCore").checked,
      };
      if (!payload.label) return alert("請填寫記憶節點名稱");
      try {
        const res = await window.api("/api/memory/node", payload);
        selectedNode = res.node;
        renderNodeInspector(res.node);
        window.log(`[memory] 已儲存記憶星：${res.node.label}`);
      } catch (e) {
        alert("儲存失敗：" + e.message);
      }
    });

    $id("memNodeFadeBtn")?.addEventListener("click", async () => {
      const nid = $id("memNodeId").value.trim();
      if (!nid) return;
      const reason = prompt("填寫淡出原因（將保留為外圈歷史灰星，不佔記憶注入 Token）：", "已被新架構或新方案取代");
      if (reason === null) return;
      try {
        const res = await window.api("/api/memory/node/status", { id: nid, status: "superseded", reason });
        selectedNode = res.node;
        renderNodeInspector(res.node);
        window.log(`[memory] 已軟淡出歷史星：${res.node.label}`);
      } catch (e) {
        alert("淡出失敗：" + e.message);
      }
    });

    $id("memNodeRestoreBtn")?.addEventListener("click", async () => {
      const nid = $id("memNodeId").value.trim();
      if (!nid) return;
      try {
        const res = await window.api("/api/memory/node/status", { id: nid, status: "active" });
        selectedNode = res.node;
        renderNodeInspector(res.node);
        window.log(`[memory] 已恢復活躍星：${res.node.label}`);
      } catch (e) {
        alert("恢復失敗：" + e.message);
      }
    });

    $id("memNodeDelBtn")?.addEventListener("click", async () => {
      const nid = $id("memNodeId").value.trim();
      if (!nid || !confirm("確定要「永久刪除」這顆記憶星嗎？（不留歷史灰星軌跡）")) return;
      await window.api("/api/memory/node/delete", { id: nid });
      selectedNode = null;
      renderNodeInspector(null);
    });

    $id("memNoteNewBtn")?.addEventListener("click", () => {
      openNoteEditorForm(null);
    });

    $id("memNoteCloseBtn")?.addEventListener("click", () => {
      activeNoteSlug = "";
      const ed = $id("memNoteEditor");
      if (ed) ed.style.display = "none";
      renderTopicNotes(notesCache);
    });

    $id("memNoteSeedBtn")?.addEventListener("click", async () => {
      try {
        const res = await window.api("/api/memory/notes/seed", { overwrite: false });
        if (Array.isArray(res?.notes)) renderTopicNotes(res.notes);
        const created = Array.isArray(res?.created) ? res.created : [];
        const msg = created.length
          ? `📚 已依記憶星海建立 ${created.length} 本主題筆記：${created.join(", ")}`
          : "📚 所有分類主題筆記皆已齊備（未覆蓋既有筆記）";
        window.log(`[memory] ${msg}`);
        renderDreamPhase({ running: false, phase: "done", message: msg });
      } catch (e) {
        alert("整理筆記失敗：" + e.message);
      }
    });

    $id("memNoteSaveBtn")?.addEventListener("click", async () => {
      const payload = {
        slug: ($id("memNoteSlug")?.value || "").trim(),
        title: ($id("memNoteTitle")?.value || "").trim(),
        category: $id("memNoteCat")?.value || "project",
        summary: ($id("memNoteSummary")?.value || "").trim(),
        tags: ($id("memNoteTags")?.value || "").split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean),
        content: $id("memNoteContent")?.value || "",
      };
      if (!payload.slug && !payload.title) return alert("請填寫檔名代碼或筆記標題");
      try {
        const res = await window.api("/api/memory/notes/save", payload);
        if (Array.isArray(res?.notes)) renderTopicNotes(res.notes);
        if (res?.note) openNoteEditorForm(res.note);
        window.log(`[memory] 已儲存主題筆記：${res?.note?.slug || payload.slug}.md`);
        const pre = $id("memMdPreview");
        if (pre && pre.style.display === "block") {
          const mdRes = await window.api("/api/memory/md");
          pre.textContent = mdRes.markdown || "";
          if (mdRes.stats) renderMemoryMdStats(mdRes.stats);
        }
      } catch (e) {
        alert("儲存筆記失敗：" + e.message);
      }
    });

    $id("memNoteDelBtn")?.addEventListener("click", async () => {
      const slug = ($id("memNoteSlug")?.value || "").trim();
      if (!slug || !confirm(`確定刪除主題筆記「${slug}.md」嗎？`)) return;
      try {
        const res = await window.api("/api/memory/notes/delete", { slug });
        activeNoteSlug = "";
        const ed = $id("memNoteEditor");
        if (ed) ed.style.display = "none";
        if (Array.isArray(res?.notes)) renderTopicNotes(res.notes);
        window.log(`[memory] 已刪除主題筆記：${slug}.md`);
      } catch (e) {
        alert("刪除筆記失敗：" + e.message);
      }
    });

    $id("memToggleMdBtn")?.addEventListener("click", async () => {
      const pre = $id("memMdPreview");
      const btn = $id("memToggleMdBtn");
      if (!pre) return;
      if (pre.style.display === "block") {
        pre.style.display = "none";
        if (btn) btn.textContent = "展開";
        return;
      }
      const res = await window.api("/api/memory/md");
      pre.textContent = res.markdown || "";
      if (res.stats) renderMemoryMdStats(res.stats);
      pre.style.display = "block";
      if (btn) btn.textContent = "收合";
    });

    window.RadarSchedulerPanel?.bindEvents?.();

    // Preload memory graph lightly in background so star count is ready
    loadMemoryGraph().catch(() => {});
  }

  function syncBusyBadges() {
    const busySet = window.state?.busySessions;
    if (!busySet) return;
    document.querySelectorAll("#sessionList .sess-row[data-session-id]").forEach((row) => {
      const sid = row.dataset.sessionId;
      const running = Boolean(sid && busySet.has(sid));
      row.classList.toggle("is-running", running);
      const pill = row.querySelector(".sess-running-pill");
      if (pill) pill.style.display = running ? "inline-flex" : "none";
    });
  }

  window.V05 = {
    bindUi,
    switchView,
    loadSessionsTree,
    syncBusyBadges,
    handleSse,
    attachSessRowMenu,
    closeSessActionMenu,
    shouldInjectMemory: () => Boolean($id("injectMemCheck")?.checked),
  };
})();
