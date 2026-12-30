/* Neutral Multi-User Workbench Settings, Context X-Ray Inspector & Right-Edge Satellite Process Orb */
import { $, apiGet, apiPost, bus, escHtml, sessKey, state } from "./api.js";
import { closeModal } from "./modals.js";

const FEAT_DEFS = [
  { key: "agy_v2_feat_hud",     label: "五段式即時串流進度列", desc: "輸入框上方即時顯示啟動／思考／工具／輸出秒數與久等提醒", def: true },
  { key: "agy_v2_feat_minimap", label: "左緣回合迷你時間軸",   desc: "對話區左緣顯示回合刻度，滑過預覽提問摘要、點擊快速跳轉", def: true },
  { key: "agy_v2_feat_sticky",  label: "長回覆吸頂提問條",     desc: "向下閱讀長篇回覆時，頂部保留該輪原始提問方便對照與回跳", def: true },
  { key: "agy_v2_feat_orb",     label: "右側後台任務監視浮球", desc: "畫面右緣小衛星即時顯示執行中對話與 CLI 子程序狀態", def: true },
];

export function isFeatEnabled(key, def = true) {
  const v = localStorage.getItem(key);
  if (v === null) return def;
  return v !== "0";
}

function applyPreset(mode) {
  const on = mode !== "minimal";
  for (const f of FEAT_DEFS) {
    try { localStorage.setItem(f.key, on ? "1" : "0"); } catch {}
  }
  syncOrbVisibility();
  bus.emit("settings:changed", { preset: mode });
}

/* ---------- Context X-Ray Zero-Quota Live Inspector ---------- */
export { openContextXrayModal } from "./insights.js";

/* ---------- Neutral Multi-User Workbench Settings Modal ---------- */
export async function openSettingsModal() {
  $("modalRoot").innerHTML = `
    <div class="modal-backdrop" id="mBackdrop">
      <div class="modal-box wide-modal settings-modal">
        <div class="modal-head">
          <span>⚙️ 工作台設定</span>
          <button id="mClose" class="icon-btn" type="button">&times;</button>
        </div>
        <div class="modal-body">
          <div class="set-section">
            <div class="set-sec-title">快速介面預設組</div>
            ${location.hostname==="127.0.0.1"?'<button id="phonePair" class="btn sm" type="button">📱 手機配對與撤銷</button>':""}
            <div class="set-preset-row">
              <button type="button" class="btn sm" data-preset="minimal">極簡專注（僅保留核心對話）</button>
              <button type="button" class="btn sm primary" data-preset="standard">標準開發者（預設推薦）</button>
            </div>
          </div>

          <div class="set-section">
            <div class="set-sec-title">對話體驗輔助開關（即時生效）</div>
            <div class="set-toggles">
              ${FEAT_DEFS.map((f) => `
                <label class="set-toggle-item">
                  <div>
                    <strong>${escHtml(f.label)}</strong>
                    <small>${escHtml(f.desc)}</small>
                  </div>
                  <input type="checkbox" data-feat="${f.key}" ${isFeatEnabled(f.key, f.def) ? "checked" : ""} />
                </label>
              `).join("")}
            </div>
          </div>

          <div class="set-section">
            <div class="set-sec-title">本地模型連線位址（支援 LM Studio / Ollama / llama.cpp，僅存於本機）</div>
            <div class="set-url-row">
              <input list="localUrls" id="setLocalUrl" class="input" type="url" placeholder="http://127.0.0.1:8069/v1" />
              <datalist id="localUrls">
                <option value="http://127.0.0.1:11434/v1">Ollama</option>
                <option value="http://127.0.0.1:1234/v1">LM Studio</option>
                <option value="http://127.0.0.1:8080/v1">llama.cpp</option>
                <option value="http://127.0.0.1:8000/v1">vLLM</option>
              </datalist>
              <button id="setSaveUrlBtn" type="button" class="btn sm primary">連線並儲存</button>
            </div>
            <small id="setUrlStatus" style="color:#94a3b8;">讀取本機環境狀態中…</small>
          </div>

          <div class="set-section">
            <div class="set-sec-title">本機工具連線狀態</div>
            <div id="setCapBadges" class="set-cap-grid">偵測中…</div>
          </div>
        </div>
        <div class="modal-foot">
          <button id="mCloseFoot" class="btn primary" type="button">完成</button>
        </div>
      </div>
    </div>
  `;
  const pref=document.createElement("button");
  pref.className="btn sm";pref.textContent="記住目前組合";
  const restore=document.createElement("button");
  restore.className="btn sm";restore.textContent="套用我的組合";
  const customKey="agy_v2_saved_features";
  restore.disabled=!localStorage.getItem(customKey);
  pref.onclick=()=>{
    localStorage.setItem(customKey,JSON.stringify(FEAT_DEFS.filter(f=>isFeatEnabled(f.key)).map(f=>f.key)));
    restore.disabled=false;pref.textContent="已儲存";
  };
  restore.onclick=()=>{
    const saved=JSON.parse(localStorage.getItem(customKey)||"[]");
    for(const f of FEAT_DEFS)localStorage.setItem(f.key,saved.includes(f.key)?"1":"0");
    syncChecks();syncOrbVisibility();bus.emit("settings:changed",{});
  };
  $("modalRoot").querySelector(".set-toggles").after(pref,restore);
  $("phonePair")?.addEventListener("click",async()=> (await import("./mobile.js")).openPhone());
  $("mClose").onclick = $("mCloseFoot").onclick = closeModal;
  $("mBackdrop").onclick = (e) => { if (e.target.id === "mBackdrop") closeModal(); };

  const syncChecks = () => {
    document.querySelectorAll("[data-feat]").forEach((cb) => {
      cb.checked = isFeatEnabled(cb.dataset.feat, true);
    });
  };

  document.querySelectorAll("[data-preset]").forEach((b) => {
    b.onclick = () => {
      applyPreset(b.dataset.preset);
      syncChecks();
    };
  });

  document.querySelectorAll("[data-feat]").forEach((cb) => {
    cb.onchange = () => {
      try { localStorage.setItem(cb.dataset.feat, cb.checked ? "1" : "0"); } catch {}
      syncOrbVisibility();
      bus.emit("settings:changed", {});
    };
  });

  try {
    const cap = await apiGet("/api/system/capabilities");
    if (!$("setCapBadges")) return;
    $("setLocalUrl").defaultValue = cap.localLlm?.baseUrl || "";
    $("setLocalUrl").disabled = $("setSaveUrlBtn").disabled = !!cap.localLlm?.fixed;
    $("setLocalUrl").title = cap.localLlm?.fixed ? "由 AGY_LOCAL_LLM_URL 指定" : "只接受本機或私人區網位址";
    $("setLocalUrl").value = cap.localLlm?.baseUrl || "http://127.0.0.1:8069/v1";
    $("setUrlStatus").textContent = cap.localLlm?.online
      ? `🟢 在線 · 模型 ${cap.localLlm.model} (${cap.localLlm.latencyMs}ms)`
      : "⚪ 目前離線（不影響 AGY / Codex 雲端對話）";
    const items = [
      ["AGY CLI", cap.tools?.agyCli],
      ["Codex CLI", cap.tools?.codexCli],
      ["Claude Code CLI", cap.tools?.claudeCli],
      ["本地模型服務", cap.tools?.localLlm],
      ["ripgrep (rg)", cap.tools?.rg],
      ["FFmpeg 影音工具", cap.tools?.ffmpeg],
    ];
    $("setCapBadges").innerHTML = items.map(([name, ok]) =>
      `<span class="cap-pill ${ok ? "ok" : "off"}">${ok ? "🟢" : "⚪"} ${escHtml(name)}</span>`
    ).join("");
  } catch (err) {
    if ($("setCapBadges")) $("setCapBadges").textContent = "讀取失敗：" + err.message;
  }

  if ($("setSaveUrlBtn")) {
    $("setSaveUrlBtn").onclick = async () => {
      const btn = $("setSaveUrlBtn");
      btn.disabled = true;
      $("setUrlStatus").textContent = "測試連線中…";
      try {
        if ($("setLocalUrl").value.trim() !== $("setLocalUrl").defaultValue &&
            !confirm("更換服務會影響所有本地對話。後續訊息可能包含歷史、附件和已啟用的工作區規則。請先清空佇列並確認信任新服務。")) {
          $("setUrlStatus").textContent = "已取消變更";
          return;
        }
        const res = await apiPost("/api/system/local_config", { localLlmUrl: $("setLocalUrl").value });
        $("setLocalUrl").defaultValue = $("setLocalUrl").value = res.baseUrl;
        const h = res.health || {};
        $("setUrlStatus").textContent = h.online
          ? `🟢 已儲存並連線成功 · ${h.model} (${h.latencyMs}ms)`
          : "⚠️ 已儲存位址 · " + (h.error || "請確認本地伺服器已啟動");
      } catch (err) {
        $("setUrlStatus").textContent = "❌ " + err.message;
      } finally {
        btn.disabled = false;
      }
    };
  }
}

/* ---------- Right-Edge Satellite Background Tasks & Subprocess Orb ---------- */
let orbEl = null;
let orbPanelEl = null;

function syncOrbVisibility() {
  if (!orbEl) return;
  const on = isFeatEnabled("agy_v2_feat_orb", true);
  orbEl.classList.toggle("hidden", !on);
  if (!on && orbPanelEl) orbPanelEl.classList.add("hidden");
}

async function refreshOrbState(renderPanel = false) {
  if (!orbEl || !isFeatEnabled("agy_v2_feat_orb", true)) return;
  try {
    const cap = await apiGet("/api/system/capabilities");
    const jobs = cap.activity?.jobs || [];
    const runningCount = jobs.filter((j) => j.status !== "queued").length;
    const procCount = (cap.processes || []).filter((p) => p.alive).length;
    const badgeNum = runningCount || procCount;

    const badge = orbEl.querySelector(".orb-badge");
    badge.textContent = String(badgeNum);
    badge.classList.toggle("hidden", !badgeNum);
    orbEl.classList.toggle("busy", runningCount > 0);

    if (renderPanel && orbPanelEl && !orbPanelEl.classList.contains("hidden")) {
      const jobRows = jobs.length
        ? jobs.map((j) => `<div class="orb-row"><span>⚡ ${escHtml(j.session)}</span><b>${j.status === "queued" ? `排隊 ${j.n}` : j.status === "stopping" ? "停止中" : "執行中"}</b></div>`).join("")
        : `<div class="orb-empty">目前沒有執行中的對話任務</div>`;
      const procRows = (cap.processes || []).length
        ? cap.processes.map((p) => `<div class="orb-row"><span>🖥️ ${escHtml(p.provider.toUpperCase())} · ${escHtml(p.sessionShort)} · ${escHtml(p.transport)}</span><b>${p.alive ? `PID ${p.pid}` : "已結束"}</b></div>`).join("")
        : `<div class="orb-empty">目前尚無常駐 CLI 子程序</div>`;
      orbPanelEl.querySelector(".orb-body").innerHTML = `
        <div class="orb-sec-lbl">即時任務佇列</div>
        ${jobRows}
        <div class="orb-sec-lbl" style="margin-top:8px;">受管 CLI 子程序（關機自動回收）</div>
        ${procRows}
      `;
    }
  } catch {}
}

export function initSettingsAndOrb() {
  const topRight = document.querySelector(".tb-right");
  if (topRight && !$("settingsBtn")) {
    const btn = document.createElement("button");
    btn.id = "settingsBtn";
    btn.type = "button";
    btn.className = "btn sm";
    btn.textContent = "⚙️ 設定";
    btn.title = "工作台介面開關、本地模型位址與環境偵測";
    btn.onclick = () => openSettingsModal();
    topRight.insertBefore(btn, $("toggleWsBtn"));
  }

  // Right-edge floating satellite orb
  orbEl = document.createElement("button");
  orbEl.id = "bgTasksOrb";
  orbEl.type = "button";
  orbEl.className = "bg-tasks-orb";
  orbEl.title = "後台任務與受管 CLI 子程序監視器";
  orbEl.innerHTML = `<span>🛰️</span><span class="orb-badge hidden">0</span>`;

  orbPanelEl = document.createElement("div");
  orbPanelEl.className = "bg-orb-panel hidden";
  orbPanelEl.innerHTML = `
    <div class="orb-head"><strong>🛰️ 後台任務與子程序</strong><button type="button" class="icon-btn">×</button></div>
    <div class="orb-body">讀取中…</div>
  `;
  orbPanelEl.querySelector("button").onclick = () => orbPanelEl.classList.add("hidden");

  orbEl.onclick = (e) => {
    e.stopPropagation();
    const opening = orbPanelEl.classList.toggle("hidden");
    if (!opening) refreshOrbState(true);
  };
  document.addEventListener("click", (e) => {
    if (orbPanelEl && !orbPanelEl.classList.contains("hidden") && !e.target.closest("#bgTasksOrb, .bg-orb-panel")) {
      orbPanelEl.classList.add("hidden");
    }
  });

  document.body.append(orbEl, orbPanelEl);
  syncOrbVisibility();
  refreshOrbState(false);

  bus.on("delivery:events", ({ events }) => {
    if (events.some((e) => e.type === "start" || e.type === "finish")) {
      setTimeout(() => refreshOrbState(!orbPanelEl.classList.contains("hidden")), 250);
    }
  });
}
