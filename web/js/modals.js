/* Clean Modals: New Chat, New Workspace, Local models */
import { $, apiPost, bus, escHtml, state } from "./api.js";


export function closeModal() { $("modalRoot").innerHTML = ""; }

function projectOptions(cwd) {
  const selected = cwd && cwd === state.activeSession?.cwd && state.activeSession.hasHome
    ? state.activeSession.project : cwd;
  const hidden = document.documentElement.classList.contains("private");
  return state.workspaces.filter(w => w.registered).map((w,i) =>
    `<option value="${escHtml(w.path)}" ${w.path === selected ? "selected" : ""}>${hidden ? "專案 "+(i+1) : escHtml(w.name)+" ("+escHtml(w.path)+")"}</option>`
  ).join("");
}

export function openProjectModal(s) {
  $("modalRoot").innerHTML = `
    <div class="modal-backdrop"><div class="modal-box">
      <div class="modal-head">關聯專案<button id="mClose" class="icon-btn">×</button></div>
      <div class="modal-body">
        <select id="mWsSelect" class="input" aria-label="關聯專案"><option value="">獨立對話</option>${projectOptions(s.project)}</select>
        <small>只調整側欄分組與專案捷徑。保留本串的工作目錄、檔案和規則。</small>
      </div>
      <div class="modal-foot"><button id="mCancel" class="btn">取消</button><button id="mGo" class="btn primary">套用</button></div>
    </div></div>`;
  $("mClose").onclick = $("mCancel").onclick = closeModal;
  const go = $("mGo");
  go.onclick = async () => {
    go.disabled = true;
    try {
      await apiPost(`/api/sessions/${s.provider}/${s.id}/project`, {project:$("mWsSelect").value});
      if (go.isConnected) closeModal();
      bus.emit("bootstrap:reload", {reveal:s});
    } catch (err) { alert(err.message); go.disabled = false; }
  };
}

export function openNewChatModal(defaultCwd = "", preferred = "agy") {
  let engine = preferred || "agy";
  const wsOpts = projectOptions(defaultCwd);
  $("modalRoot").innerHTML = `
    <div class="modal-backdrop" id="mBackdrop">
      <div class="modal-box">
        <div class="modal-head"><span>✨ 開新對話</span><button id="mClose" class="icon-btn" type="button">&times;</button></div>
        <div class="modal-body">
          <div class="engine-grid">
            <button type="button" class="engine-pick selected" data-eng="agy"><strong>AGY</strong><small>Gemini / Claude</small></button>
            <button type="button" class="engine-pick" data-eng="codex"><strong>Codex</strong><small>本機 CLI</small></button>
            <button type="button" class="engine-pick" data-eng="claude"><strong>Claude</strong><small>Claude Code CLI</small></button>
            <button type="button" class="engine-pick" data-eng="strata"><strong>🏠 本地模型</strong><small>Local Model · 0 額度</small></button>
          </div>
          <div>
            <div style="font-size:12px;color:#94a3b8;margin-bottom:5px;">專屬工作區會自動建立，規則與檔案分開保存。</div>
            <select id="mWsSelect" class="input"><option value="">獨立對話（不關聯專案）</option>${wsOpts}</select>
            <small>選擇專案後，對話會列在該專案下。每串仍使用獨立目錄與規則。</small>
          </div>
        </div>
        <div class="modal-foot">
          <button id="mCancel" class="btn" type="button">取消</button>
          <button id="mGo" class="btn primary" type="button">開始對話</button>
        </div>
      </div>
    </div>
  `;
  $("mClose").onclick = $("mCancel").onclick = closeModal;
  $("mBackdrop").onclick = (e) => { if (e.target.id === "mBackdrop") closeModal(); };
  document.querySelectorAll(".engine-pick").forEach((b) => {
    b.classList.toggle("selected", b.dataset.eng === engine);
    b.onclick = () => {
      engine = b.dataset.eng;
      document.querySelectorAll(".engine-pick").forEach((x) => x.classList.toggle("selected", x === b));
    };
  });
  $("mGo").onclick = async () => {
    const project = $("mWsSelect").value;
    $("mGo").disabled = true;
    $("mGo").textContent = "建立中...";
    try {
      const r = await apiPost("/api/sessions/create", { provider: engine, project });
      closeModal();
      if (r.session) {
        const key = `${r.session.provider}:${r.session.id}`;
        if (Array.isArray(r.configOptions)) state.configMap.set(key, r.configOptions);
        bus.emit("bootstrap:reload", { selectSession: r.session });
      }
    } catch (err) {
      alert("建立對話失敗：" + err.message);
      $("mGo").disabled = false;
      $("mGo").textContent = "開始對話";
    }
  };
}

export function openNewWorkspaceModal() {
  $("modalRoot").innerHTML = `
    <div class="modal-backdrop" id="mBackdrop">
      <div class="modal-box">
        <div class="modal-head"><span>📁 新增工作區</span><button id="mClose" class="icon-btn" type="button">&times;</button></div>
        <div class="modal-body">
          <label style="font-size:12.5px;"><input type="radio" name="wsKind" value="managed" checked /> 建立獨立新資料夾（自動建立 AGENTS.md 與 GEMINI.md）</label>
          <label style="font-size:12.5px;"><input type="radio" name="wsKind" value="external" /> 加入電腦上既有的資料夾（絕不擅自改檔）</label>
          <input id="mWsName" class="input" placeholder="工作區名稱，例如 my-project" />
          <input id="mWsPath" class="input hidden" placeholder="貼上既有資料夾路徑，例如 E:\\my-project" />
        </div>
        <div class="modal-foot">
          <button id="mCancel" class="btn" type="button">取消</button>
          <button id="mGo" class="btn primary" type="button">建立</button>
        </div>
      </div>
    </div>
  `;
  $("mClose").onclick = $("mCancel").onclick = closeModal;
  $("mBackdrop").onclick = (e) => { if (e.target.id === "mBackdrop") closeModal(); };
  document.querySelectorAll('input[name="wsKind"]').forEach((r) => {
    r.onchange = () => $("mWsPath").classList.toggle("hidden", r.value !== "external" || !r.checked);
  });
  $("mGo").onclick = async () => {
    const kind = document.querySelector('input[name="wsKind"]:checked')?.value || "managed";
    try {
      const r = await apiPost("/api/workspaces", { kind, name: $("mWsName").value.trim(), path: $("mWsPath").value.trim() });
      closeModal();
      bus.emit("bootstrap:reload", { focusWorkspace: r.workspace?.path || "" });
    } catch (err) {
      alert("建立失敗：" + err.message);
    }
  };
}

export function openStrataExplainModal(text, source) {
  bus.emit("local:explain", {text, source});
}
