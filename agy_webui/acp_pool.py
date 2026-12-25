#!/usr/bin/env python3
"""Multi-process `agy acp` Worker Pool for true concurrent multi-room execution."""

from __future__ import annotations

import itertools
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from bg_proc_monitor import record_session_command
from security_utils import build_safe_child_env

# Neutralize slash-command tokens inside injected headers and non-slash user text blocks
# (e.g. quoted "先 /compact 瘦身") so `agy acp`'s slash-command extractor never misreads prose
# and ghosts a trailing `/compact` onto the user's message.
_INJECTED_SLASH_CMD_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s(\[「『（`]))/(?=(?:compact|goal|plan|schedule|browser|grill-me|teamwork|learn|boost|swarm|status|help|clear|model|reset)(?=$|[\s)\]」』）`.,!?，。！？；：]))",
    re.IGNORECASE,
)


# Strict environment variable whitelist for child `agy acp` CLI processes:
# keep only standard OS/runtime variables plus AGY_*/GEMINI_*/GOOGLE_* (excluding AGY_DISCORD_BOT_TOKEN).
_ALLOWED_CHILD_ENV_KEYS = frozenset({
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "TEMP",
    "TMP",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "SHELL",
    "USER",
    "USERNAME",
    "LOGNAME",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "PYTHONIOENCODING",
    "PYTHONUTF8",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
})
_ALLOWED_CHILD_ENV_PREFIXES = ("AGY_", "GEMINI_", "GOOGLE_")
_EXCLUDED_CHILD_ENV_KEYS = frozenset({"AGY_DISCORD_BOT_TOKEN"})


def _build_child_env() -> dict[str, str]:
    """Build strict whitelisted environment dict for child `agy acp` CLI processes."""
    return build_safe_child_env(allow_agy=True, allow_gemini=True, allow_google=True, allow_anthropic=False)


def sanitize_injected_header(text: str) -> str:
    """Replace standalone slash commands inside non-command prose/headers with fullwidth `／`."""
    if not text or "/" not in text:
        return text
    return _INJECTED_SLASH_CMD_RE.sub("／", text)


def _is_pure_slash_command(blocks: list[dict[str, Any]]) -> bool:
    """Return True if user prompt is a standalone slash command (e.g. `/compact`), which must not be prefixed."""
    if any(b.get("type") != "text" for b in blocks):
        return False
    joined = "\n".join(str(b.get("text") or "") for b in blocks).strip()
    return bool(re.match(r"^/[a-zA-Z][a-zA-Z0-9_-]*(?:\s|$)", joined))


def _is_compact_slash_command(blocks: list[dict[str, Any]]) -> bool:
    """Return True if user prompt is a standalone `/compact` command."""
    if any(b.get("type") != "text" for b in blocks):
        return False
    joined = "\n".join(str(b.get("text") or "") for b in blocks).strip()
    return bool(re.match(r"^/compact(?:\s|$)", joined, re.IGNORECASE))


_ACP_FLAGS_CACHE_LOCK = threading.Lock()
_ACP_FLAGS_CACHE: dict[str, frozenset[str]] = {}


def detect_acp_flags(agy_bin: str, *, popen_kwargs: dict[str, Any] | None = None) -> frozenset[str]:
    """Detect optional `agy acp` CLI flags (e.g. --sandbox, --add-dir in AGY v1.6.0+). Cached per binary."""
    key = str(agy_bin or "").strip()
    if not key:
        return frozenset()
    with _ACP_FLAGS_CACHE_LOCK:
        cached = _ACP_FLAGS_CACHE.get(key)
        if cached is not None:
            return cached
    found: set[str] = set()
    probe_ok = False
    try:
        proc = subprocess.run(
            [key, "acp", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            env=_build_child_env(),
            **(popen_kwargs or {}),
        )
        if proc.returncode == 0:
            probe_ok = True
            help_txt = (proc.stdout or "") + "\n" + (proc.stderr or "")
            for flag in ("--sandbox", "--add-dir", "--agent"):
                if flag in help_txt:
                    found.add(flag)
    except Exception:
        probe_ok = False
    res = frozenset(found)
    if probe_ok:
        with _ACP_FLAGS_CACHE_LOCK:
            _ACP_FLAGS_CACHE[key] = res
    return res


class AcpWorker:
    """Owns a single `agy acp` subprocess bound to one active conversation at a time."""

    def __init__(self, worker_id: int, bridge: Any) -> None:
        self.worker_id = worker_id
        self.bridge = bridge
        self.proc: subprocess.Popen[str] | None = None
        self.proc_gen = 0
        self.lifecycle_lock = threading.RLock()
        self.write_lock = threading.Lock()
        self.pending_lock = threading.Lock()
        self.pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self.id_counter = itertools.count(1)
        self.init_result: dict[str, Any] | None = None

        self.session_id: str | None = None
        self.cwd: str = bridge.default_cwd
        self.last_config_options: list[dict[str, Any]] = []
        self.last_used_at: float = time.time()

        self.dispatch_lock = threading.Lock()
        self.starting: bool = False
        self.prompt_busy = False
        self.active_prompt_session_id: str | None = None
        self.active_prompt_cancelled = False
        self.prompt_started_at: float = 0.0
        self.interject_queue: list[dict[str, Any]] = []
        self.suppress_lock = threading.Lock()
        self.suppress_session_ids: set[str] = set()

        self._turn_text_lock = threading.Lock()
        self._turn_text_buf: list[str] = []
        self._internal_turn = False
        self.auto_handoff_used_this_turn = False

        self.live_lock = threading.RLock()
        self.live_turn: dict[str, Any] | None = None
        self.subagent_lock = threading.Lock()
        self.recent_subagents: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _is_subagent_tool_call(entry: dict[str, Any]) -> bool:
        """True only for genuine subagent/swarm/workflow tools, never arbitrary shell commands."""
        raw_name = str(entry.get("toolName") or entry.get("name") or "").strip().lower()
        if raw_name in ("invoke_subagent", "manage_subagents", "define_subagent", "run_workflow", "swarm"):
            return True
        title = str(entry.get("title") or "").strip().lower()
        if title in ("invoke_subagent", "manage_subagents", "define_subagent", "run_workflow", "swarm"):
            return True
        return any(title.startswith(p) for p in ("invoke_subagent", "run_workflow", "swarm:", "swarm "))

    @staticmethod
    def _is_local_strata_mcp_tool(entry: dict[str, Any]) -> bool:
        """True when an ACP tool call invokes the local Strata MCP server (0 cloud quota)."""
        raw_name = str(entry.get("toolName") or entry.get("name") or "").strip().lower()
        title = str(entry.get("title") or "").strip().lower()
        if any(k in raw_name for k in ("strata_summarize", "strata_ask", "strata_status", "strata-local")):
            return True
        if any(k in title for k in ("strata_summarize", "strata_ask", "strata_status", "strata-local")):
            return True
        for fld in ("rawInput", "input", "arguments", "params"):
            val = entry.get(fld)
            if isinstance(val, dict):
                srv = str(val.get("ServerName") or val.get("serverName") or val.get("server_name") or "").strip().lower()
                tname = str(val.get("ToolName") or val.get("toolName") or val.get("tool_name") or "").strip().lower()
                if srv == "strata-local" or tname.startswith("strata_"):
                    return True
            elif isinstance(val, str) and ("strata-local" in val.lower() or "strata_summarize" in val.lower() or "strata_ask" in val.lower()):
                return True
        return False

    def is_alive(self) -> bool:
        proc = self.proc
        return proc is not None and proc.poll() is None

    def is_idle(self) -> bool:
        with self.dispatch_lock:
            return (not self.starting) and (not self.prompt_busy) and (len(self.interject_queue) == 0)

    def touch(self) -> None:
        self.last_used_at = time.time()

    def get_active_model_str(self) -> str:
        for opt in self.last_config_options or []:
            if opt.get("id") == "model":
                return str(opt.get("currentValue") or "")
        return ""

    def valid_model_ids(self) -> set[str]:
        for opt in self.last_config_options or []:
            if opt.get("id") == "model":
                return {str(v.get("value") or "") for v in (opt.get("options") or []) if v.get("value")}
        return set()

    def start(self) -> dict[str, Any]:
        with self.lifecycle_lock:
            self.starting = True
            try:
                self.stop()
                agy_bin = self.bridge._find_agy()
                cmd = [agy_bin, "acp"]
                if self.bridge.skip_permissions:
                    cmd.append("--dangerously-skip-permissions")
                settings = self.bridge.get_settings()
                want_sandbox = bool(settings.get("acpSandbox", False))
                raw_extra_dirs = settings.get("acpExtraDirs") or []
                if want_sandbox or raw_extra_dirs:
                    supported_flags = detect_acp_flags(agy_bin, popen_kwargs=self.bridge._popen_kwargs())
                    if want_sandbox:
                        if "--sandbox" not in supported_flags:
                            raise RuntimeError(
                                "已啟用 acpSandbox，但無法偵測到 `agy acp --sandbox` 支援（Fail-Closed 拒絕在無沙盒下啟動）"
                            )
                        cmd.append("--sandbox")
                    if raw_extra_dirs and "--add-dir" in supported_flags:
                        for raw_d in raw_extra_dirs:
                            try:
                                p = Path(str(raw_d).strip()).expanduser()
                                if p.is_dir():
                                    cmd.extend(["--add-dir", str(p.resolve())])
                            except Exception:
                                continue
                env = _build_child_env()
                compact_ov = str(settings.get("autoCompactOverride") or "").strip()
                if compact_ov:
                    env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] = compact_ov
                else:
                    env.pop("AGY_CLI_AUTO_COMPACT_OVERRIDE", None)
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                    **self.bridge._popen_kwargs(),
                )
                self.proc = proc
                self.proc_gen += 1
                gen = self.proc_gen
                self.touch()
                threading.Thread(target=self._read_stdout, args=(proc, gen), daemon=True).start()
                threading.Thread(target=self._read_stderr, args=(proc, gen), daemon=True).start()
                try:
                    res = self.rpc(
                        "initialize",
                        {
                            "protocolVersion": 1,
                            "clientCapabilities": {
                                "fs": {"readTextFile": False, "writeTextFile": False},
                                "terminal": False,
                            },
                            "clientInfo": {"name": "agy-webui", "version": "0.8.0"},
                        },
                        timeout=20.0,
                    )
                except Exception:
                    self.stop()
                    raise
                self.init_result = res
                self.touch()
                return res
            finally:
                self.starting = False

    def stop(self) -> None:
        with self.lifecycle_lock:
            proc = self.proc
            self.proc = None
            self.proc_gen += 1
            self.bridge._terminate_proc(proc)
        with self.pending_lock:
            for ev, box in self.pending.values():
                box["error"] = {"message": "ACP worker stopped"}
                ev.set()
            self.pending.clear()
        self.bridge._clear_worker_permissions(self.worker_id)
        with self.dispatch_lock:
            self.prompt_busy = False
            self.active_prompt_session_id = None
            self.active_prompt_cancelled = False
            self.interject_queue.clear()
        with self.live_lock:
            self.live_turn = None

    def _send_raw(self, obj: dict[str, Any]) -> None:
        proc = self.proc
        if not proc or not proc.stdin:
            raise RuntimeError(f"ACP worker #{self.worker_id} is not running")
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with self.write_lock:
            proc.stdin.write(line)
            proc.stdin.flush()

    def rpc(self, method: str, params: dict[str, Any], timeout: float | None = 30.0) -> dict[str, Any]:
        req_id = next(self.id_counter)
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self.pending_lock:
            self.pending[req_id] = (ev, box)
        try:
            self._send_raw({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        except Exception:
            with self.pending_lock:
                self.pending.pop(req_id, None)
            raise
        if not ev.wait(timeout=timeout):
            with self.pending_lock:
                self.pending.pop(req_id, None)
            raise TimeoutError(f"ACP worker #{self.worker_id} RPC timeout: {method}")
        if "error" in box:
            err = box["error"]
            raise RuntimeError(f"ACP error on {method}: {err.get('message', err)}")
        self.touch()
        return box.get("result") or {}

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send_raw({"jsonrpc": "2.0", "method": method, "params": params})

    def get_live_turn_snapshot(self) -> dict[str, Any] | None:
        with self.live_lock:
            lt = self.live_turn
            if not lt:
                return None
            ordered_tools = [dict(lt["tools"][tid]) for tid in lt["toolOrder"] if tid in lt["tools"]]
            timeline_snap: list[dict[str, Any]] = []
            for seg in lt.get("timeline") or []:
                if seg["kind"] == "tool":
                    tc = lt["tools"].get(seg["toolCallId"])
                    if tc:
                        timeline_snap.append({"kind": "tool", "tool": dict(tc)})
                else:
                    timeline_snap.append(dict(seg))
            return {
                "sessionId": lt["sessionId"],
                "userBlocks": lt["userBlocks"],
                "text": lt["text"],
                "thoughts": lt["thoughts"],
                "tools": ordered_tools,
                "timeline": timeline_snap,
                "plan": list(lt.get("plan") or []),
                "startedAt": lt["startedAt"],
            }

    def _record_live_update(self, update: dict[str, Any]) -> None:
        self.touch()
        kind = update.get("sessionUpdate")
        now = time.time()
        track_sub_args: tuple[str, dict[str, Any], float] | None = None
        track_cmd_args: tuple[str, dict[str, Any]] | None = None
        broadcast_local_mcp = False
        with self.live_lock:
            lt = self.live_turn
            if lt is None:
                return
            tl = lt.setdefault("timeline", [])
            def _seal_last_thought() -> None:
                if tl and tl[-1].get("kind") == "thought" and not tl[-1].get("endedAt"):
                    t0 = float(tl[-1].get("startedAt") or lt.get("phaseStartAt") or lt.get("startedAt") or now)
                    tl[-1]["durationMs"] = int(round(max(0.0, now - t0) * 1000))
                    tl[-1]["endedAt"] = now

            def _tick_phase() -> None:
                dt_ms = max(0.0, (now - float(lt.get("phaseTickAt") or now)) * 1000.0)
                b = lt.setdefault("buckets", {"init": 0.0, "think": 0.0, "tool": 0.0, "stream": 0.0, "other": 0.0})
                cur_p = "tool" if lt.get("activeToolIds") else str(lt.get("phase") or "init")
                b[cur_p] = float(b.get(cur_p, 0.0)) + dt_ms
                lt["phaseTickAt"] = now

            if kind == "agent_message_chunk":
                txt = (update.get("content") or {}).get("text")
                if isinstance(txt, str) and txt:
                    _tick_phase()
                    lt["hadFirstChunk"] = True
                    if not lt.get("activeToolIds"):
                        lt["phase"] = "stream"
                    _seal_last_thought()
                    lt["text"] += txt
                    if tl and tl[-1]["kind"] == "text":
                        tl[-1]["text"] += txt
                    else:
                        tl.append({"kind": "text", "text": txt})
            elif kind == "agent_thought_chunk":
                th = (update.get("content") or {}).get("text")
                if isinstance(th, str) and th:
                    _tick_phase()
                    if not lt.get("hadFirstChunk"):
                        lt["hadFirstChunk"] = True
                        b = lt.get("buckets") or {}
                        init_val = float(b.get("init", 0.0))
                        if len(th.strip()) >= 25 and init_val > 2500.0:
                            keep_init = min(1200.0, init_val * 0.15)
                            shift = max(0.0, init_val - keep_init)
                            b["init"] = init_val - shift
                            b["think"] = float(b.get("think", 0.0)) + shift
                    if not lt.get("activeToolIds"):
                        lt["phase"] = "think"
                    lt["thoughts"] += th
                    if tl and tl[-1]["kind"] == "thought" and not tl[-1].get("endedAt"):
                        tl[-1]["text"] += th
                        t0 = float(tl[-1].get("startedAt") or now)
                        tl[-1]["durationMs"] = int(round(max(0.0, now - t0) * 1000))
                    else:
                        t0 = float(lt.get("phaseStartAt") or lt.get("startedAt") or now)
                        tl.append({
                            "kind": "thought",
                            "text": th,
                            "startedAt": t0,
                            "durationMs": int(round(max(0.0, now - t0) * 1000)),
                        })
            def _merge_plan_timings(raw_list: list[Any]) -> None:
                prev_by_title: dict[str, dict[str, Any]] = {}
                for old in lt.get("plan") or []:
                    t_key = str(old.get("content") or old.get("title") or "").strip()
                    if t_key and t_key not in prev_by_title:
                        prev_by_title[t_key] = old
                norm_plan: list[dict[str, Any]] = []
                for ent in raw_list:
                    if isinstance(ent, dict):
                        title = str(ent.get("content") or ent.get("title") or ent.get("text") or "").strip()
                        raw_st = str(ent.get("status") or ("completed" if ent.get("done") else "pending")).lower()
                        prio = str(ent.get("priority") or "")
                    elif isinstance(ent, str) and ent.strip():
                        title = ent.strip()
                        raw_st = "pending"
                        prio = ""
                    else:
                        continue
                    if not title:
                        continue
                    if raw_st in ("done", "completed", "complete", "success"):
                        st_norm = "done"
                    elif raw_st in ("in_progress", "running", "active", "working"):
                        st_norm = "in_progress"
                    elif raw_st in ("skipped", "skip"):
                        st_norm = "skipped"
                    elif raw_st in ("failed", "error", "cancelled"):
                        st_norm = "failed"
                    else:
                        st_norm = "pending"
                    prev = prev_by_title.get(title) or {}
                    prev_st = str(prev.get("status") or "")
                    sa = float(prev.get("startedAt") or 0.0)
                    ea = float(prev.get("endedAt") or 0.0)
                    dur_ms = prev.get("durationMs")
                    if st_norm == "in_progress":
                        if sa <= 0 or prev_st not in ("in_progress", "pending", ""):
                            sa = now
                        ea = 0.0
                        dur_ms = None
                    elif st_norm in ("done", "failed", "skipped"):
                        if prev_st not in ("done", "failed", "skipped"):
                            ea = now
                            if sa > 0:
                                dur_ms = int(round(max(0.0, ea - sa) * 1000))
                    else:
                        sa = 0.0
                        ea = 0.0
                        dur_ms = None
                    item: dict[str, Any] = {"content": title, "status": st_norm, "priority": prio}
                    if sa > 0:
                        item["startedAt"] = sa
                    if ea > 0:
                        item["endedAt"] = ea
                    if isinstance(dur_ms, (int, float)):
                        item["durationMs"] = int(round(dur_ms))
                    norm_plan.append(item)
                if norm_plan:
                    lt["plan"] = norm_plan

            if kind in ("plan", "checklist", "checklist_update", "task_checklist"):
                raw_entries = update.get("entries") or update.get("items") or update.get("steps") or []
                if isinstance(raw_entries, list):
                    _merge_plan_timings(raw_entries)
            elif kind in ("tool_call", "tool_call_update"):
                _tick_phase()
                lt["hadFirstChunk"] = True
                _seal_last_thought()
                # Also mirror `update_steps` tool payloads into lt["plan"] so reattach keeps per-step durations
                t_hint = str(update.get("title") or update.get("name") or update.get("toolName") or "").lower()
                for cand in (update.get("rawInput"), update.get("input"), update.get("arguments"), update.get("params")):
                    if not cand:
                        continue
                    obj = cand
                    if isinstance(obj, str):
                        if "steps" not in obj and "update_steps" not in t_hint:
                            continue
                        try:
                            obj = json.loads(obj)
                        except Exception:
                            continue
                    if isinstance(obj, dict) and isinstance(obj.get("steps"), list) and obj["steps"]:
                        if "step" in t_hint or all(isinstance(s, dict) and (s.get("title") or s.get("content")) for s in obj["steps"]):
                            _merge_plan_timings(obj["steps"])
                            break
                tid = str(update.get("toolCallId") or update.get("title") or f"tool_{len(lt['toolOrder'])}")
                active_ids = lt.setdefault("activeToolIds", set())
                st = str(update.get("status") or "").lower()
                now_ms = int(round(now * 1000))
                is_done_st = st in ("completed", "failed", "cancelled")
                if is_done_st:
                    active_ids.discard(tid)
                    if not active_ids:
                        lt["phaseStartAt"] = now
                        lt["phase"] = "other"
                else:
                    active_ids.add(tid)
                    lt["phase"] = "tool"
                prev = lt["tools"].get(tid)
                if prev is None:
                    lt["toolOrder"].append(tid)
                    entry = dict(update)
                    entry.setdefault("startedAt", now_ms)
                    if is_done_st:
                        entry.setdefault("endedAt", now_ms)
                        entry.setdefault("durationMs", 0)
                    lt["tools"][tid] = entry
                    tl.append({"kind": "tool", "toolCallId": tid})
                else:
                    merged = dict(prev)
                    for k, v in update.items():
                        if v is not None:
                            merged[k] = v
                    sa_ms = merged.get("startedAt")
                    if not isinstance(sa_ms, (int, float)) or sa_ms <= 0:
                        sa_ms = now_ms
                        merged["startedAt"] = sa_ms
                    elif sa_ms < 1e11:
                        sa_ms = int(round(sa_ms * 1000))
                        merged["startedAt"] = sa_ms
                    if is_done_st:
                        if not merged.get("endedAt"):
                            merged["endedAt"] = now_ms
                        if merged.get("durationMs") is None:
                            merged["durationMs"] = int(round(max(0.0, float(merged["endedAt"]) - float(sa_ms))))
                    lt["tools"][tid] = merged

                # Track genuine subagent / workflow / swarm tool calls OUTSIDE live_lock
                if self._is_subagent_tool_call(lt["tools"][tid]):
                    track_sub_args = (lt.get("sessionId") or self.session_id or "", dict(lt["tools"][tid]), now)
                elif self._is_local_strata_mcp_tool(lt["tools"][tid]):
                    broadcast_local_mcp = True
                track_cmd_args = (lt.get("sessionId") or self.session_id or "", dict(lt["tools"][tid]))
        if track_sub_args is not None:
            self._track_subagent_tool(*track_sub_args)
        elif broadcast_local_mcp and hasattr(self.bridge, "broadcast_pool_status"):
            try:
                self.bridge.broadcast_pool_status()
            except Exception:
                pass
        if track_cmd_args is not None:
            self._track_bg_service_cmd(*track_cmd_args)

    def _track_bg_service_cmd(self, sid: str, tool_entry: dict[str, Any]) -> None:
        try:
            if not sid:
                return
            data_dir = getattr(self.bridge, "data_dir", None)
            if not data_dir:
                return
            t_name = str(tool_entry.get("title") or tool_entry.get("name") or tool_entry.get("toolName") or "").lower()
            cmd_text = ""
            is_daemon = False
            for fld in ("rawInput", "input", "arguments", "params"):
                val = tool_entry.get(fld)
                if not val:
                    continue
                obj = val
                if isinstance(obj, str):
                    if obj.strip().startswith("{"):
                        try:
                            obj = json.loads(obj)
                        except Exception:
                            obj = None
                    else:
                        obj = None
                if isinstance(obj, dict):
                    c = obj.get("CommandLine") or obj.get("commandLine") or obj.get("command") or obj.get("cmd")
                    if c:
                        cmd_text = str(c).strip()
                    if obj.get("IsDaemon") or obj.get("isDaemon"):
                        is_daemon = True
                    if cmd_text:
                        break
            if not cmd_text and any(k in t_name for k in ("run_command", "shell", "exec", "terminal")):
                cmd_text = str(tool_entry.get("title") or "").strip()
            if not cmd_text:
                return
            stitle = ""
            if hasattr(self.bridge, "_resolve_session_title"):
                try:
                    stitle = str(self.bridge._resolve_session_title(sid) or "").strip()
                except Exception:
                    stitle = ""
            record_session_command(data_dir, sid, cmd_text, session_title=stitle, is_daemon=is_daemon)
        except Exception:
            pass

    def _track_subagent_tool(self, parent_sid: str, tool_entry: dict[str, Any], now: float) -> None:
        try:
            raw_parts: list[str] = []
            role = ""
            for fld in ("rawInput", "input", "arguments", "params", "rawOutput", "output", "content", "result"):
                val = tool_entry.get(fld)
                if not val:
                    continue
                if isinstance(val, dict):
                    if not role and val.get("Role"):
                        role = str(val.get("Role"))
                    elif not role and val.get("role"):
                        role = str(val.get("role"))
                    elif not role and val.get("Description"):
                        role = str(val.get("Description"))
                    raw_parts.append(json.dumps(val, ensure_ascii=False))
                else:
                    raw_parts.append(str(val))
            blob = "\n".join(raw_parts)
            m_cid = re.search(r'"conversationId"\s*:\s*"([0-9a-fA-F-]{32,36})"', blob)
            if not m_cid:
                m_cid = re.search(r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", blob)
            if not role:
                m_role = re.search(r'"[Rr]ole"\s*:\s*"([^"]{1,60})"', blob)
                if m_role:
                    role = m_role.group(1)
            cid = m_cid.group(1) if m_cid else ""
            if cid and cid != parent_sid:
                with self.subagent_lock:
                    cur = self.recent_subagents.get(cid) or {}
                    self.recent_subagents[cid] = {
                        "conversationId": cid,
                        "parentSessionId": parent_sid,
                        "role": role or cur.get("role") or str(tool_entry.get("title") or "子代理"),
                        "startedAt": cur.get("startedAt") or now,
                        "lastSeenAt": now,
                    }
                    # Prune entries older than 30 min
                    cutoff = now - 1800.0
                    for old_k in [k for k, v in self.recent_subagents.items() if float(v.get("lastSeenAt") or 0) < cutoff]:
                        self.recent_subagents.pop(old_k, None)
            if hasattr(self.bridge, "broadcast_pool_status"):
                self.bridge.broadcast_pool_status()
        except Exception:
            pass

    def get_active_activity(self) -> dict[str, Any]:
        now = time.time()
        active_tools: list[dict[str, Any]] = []
        started = self.prompt_started_at or now
        with self.live_lock:
            lt = self.live_turn
            if lt:
                started = float(lt.get("startedAt") or started)
                active_ids = lt.get("activeToolIds") or set()
                tools_map = lt.get("tools") or {}
                for tid in active_ids:
                    t = tools_map.get(tid) or {}
                    t_title = str(t.get("title") or t.get("name") or t.get("toolName") or "工具執行中")
                    t_sa_ms = float(t.get("startedAt") or 0.0)
                    if 0.0 < t_sa_ms < 1e11:
                        t_sa_ms *= 1000.0
                    t_elapsed = max(0, int(round((now * 1000.0 - t_sa_ms) / 1000.0))) if t_sa_ms > 0 else 0
                    active_tools.append({
                        "id": str(tid),
                        "title": t_title[:64],
                        "isSubagent": self._is_subagent_tool_call(t),
                        "isLocalStrataMcp": self._is_local_strata_mcp_tool(t),
                        "elapsedSec": t_elapsed,
                    })
        return {
            "sessionId": self.active_prompt_session_id or self.session_id or "",
            "workerId": self.worker_id,
            "model": self.get_active_model_str(),
            "elapsedSec": max(0, int(round(now - started))),
            "activeTools": active_tools,
        }

    def get_recent_subagents(self) -> list[dict[str, Any]]:
        now = time.time()
        cutoff = now - 1800.0
        with self.subagent_lock:
            return [dict(v) for v in self.recent_subagents.values() if float(v.get("lastSeenAt") or 0) >= cutoff]

    def has_active_subagents(self, window_sec: float = 1800.0) -> bool:
        """True if this worker has a running subagent tool or recent subagent activity within window_sec."""
        now = time.time()
        cutoff = now - max(60.0, float(window_sec))
        with self.live_lock:
            lt = self.live_turn
            if lt:
                for t in (lt.get("tools") or {}).values():
                    if self._is_subagent_tool_call(t) and str(t.get("status") or "").lower() not in (
                        "completed", "failed", "error", "cancelled", "canceled"
                    ):
                        return True
        with self.subagent_lock:
            return any(float(v.get("lastSeenAt") or 0) >= cutoff for v in self.recent_subagents.values())

    def _read_stdout(self, proc: subprocess.Popen[str], gen: int) -> None:
        if not proc or not proc.stdout:
            return
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                if proc is self.proc and gen == self.proc_gen:
                    self.bridge._broadcast("acp_log", {"stream": f"w{self.worker_id}:stdout", "line": line})
                continue

            if "id" in msg and "method" not in msg:
                req_id = msg["id"]
                with self.pending_lock:
                    item = self.pending.pop(req_id, None)
                if item:
                    ev, box = item
                    if "error" in msg:
                        box["error"] = msg["error"]
                    else:
                        box["result"] = msg.get("result")
                    ev.set()
                continue

            if "id" in msg and "method" in msg:
                method = msg["method"]
                rpc_id = msg["id"]
                params = msg.get("params") or {}
                if method == "session/request_permission":
                    self.bridge._on_worker_permission_request(self, rpc_id, params)
                else:
                    self._send_raw(
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
                        }
                    )
                continue

            if "method" in msg:
                method = msg["method"]
                params = msg.get("params") or {}
                if method == "session/update":
                    update = params.get("update") or {}
                    if update.get("sessionUpdate") == "config_option_update":
                        opts = update.get("configOptions")
                        if isinstance(opts, list):
                            self.last_config_options = opts
                            if self.session_id == self.bridge.current_session_id:
                                self.bridge.last_config_options = opts
                    elif update.get("sessionUpdate") == "agent_message_chunk":
                        txt_chunk = (update.get("content") or {}).get("text")
                        if isinstance(txt_chunk, str) and txt_chunk:
                            with self._turn_text_lock:
                                self._turn_text_buf.append(txt_chunk)
                    self._record_live_update(update)
                    sid = str(params.get("sessionId") or self.session_id or "")
                    with self.suppress_lock:
                        suppressed = sid in self.suppress_session_ids
                    if not suppressed:
                        out_params = dict(params)
                        if sid and not out_params.get("sessionId"):
                            out_params["sessionId"] = sid
                        self.bridge._broadcast("session_update", out_params)
                else:
                    self.bridge._broadcast("acp_notify", msg)

        code = proc.poll()
        if proc is self.proc and gen == self.proc_gen:
            exited_sid = self.active_prompt_session_id or self.session_id
            if exited_sid and hasattr(self.bridge, "mark_session_finished"):
                self.bridge.mark_session_finished(exited_sid)
            with self.dispatch_lock:
                self.prompt_busy = False
                self.active_prompt_session_id = None
                self.active_prompt_cancelled = False
            with self.live_lock:
                self.live_turn = None
            if self is self.bridge.primary_worker:
                self.bridge._broadcast("bridge_status", {"status": "exited", "returncode": code, "workerId": self.worker_id})
            else:
                self.bridge._broadcast("acp_log", {"stream": f"w{self.worker_id}", "line": f"worker exited (code={code})"})
            self.bridge.broadcast_pool_status()

    def _read_stderr(self, proc: subprocess.Popen[str], gen: int) -> None:
        if not proc or not proc.stderr:
            return
        for line in proc.stderr:
            text = line.rstrip()
            if text and proc is self.proc and gen == self.proc_gen:
                self.bridge._broadcast("acp_log", {"stream": f"w{self.worker_id}:stderr", "line": text})

    def queue_snapshot(self) -> list[dict[str, Any]]:
        with self.dispatch_lock:
            return self._queue_snapshot_locked()

    def _queue_snapshot_locked(self) -> list[dict[str, Any]]:
        return [
            {
                "id": item["id"],
                "mode": item["mode"],
                "sessionId": item["sessionId"],
                "preview": item["preview"],
                "imageCount": item["imageCount"],
            }
            for item in self.interject_queue
        ]

    def _launch_prompt_worker(self, session_id: str, blocks: list[dict[str, Any]], turn_token: str = "") -> None:
        self.prompt_busy = True
        self.active_prompt_session_id = session_id
        self.active_prompt_cancelled = False
        now = time.time()
        self.prompt_started_at = now
        self.touch()
        with self.live_lock:
            self.live_turn = {
                "sessionId": session_id,
                "userBlocks": blocks,
                "text": "",
                "thoughts": "",
                "tools": {},
                "toolOrder": [],
                "startedAt": now,
                "phaseStartAt": now,
                "phaseTickAt": now,
                "phase": "init",
                "hadFirstChunk": False,
                "buckets": {"init": 0.0, "think": 0.0, "tool": 0.0, "stream": 0.0, "other": 0.0},
                "activeToolIds": set(),
            }
        threading.Thread(target=self._prompt_worker, args=(session_id, blocks, str(turn_token or "")), daemon=True).start()

    def _finalize_live_turn(self, session_id: str) -> dict[str, Any] | None:
        thought_timings_to_save: list[dict[str, Any]] = []
        turn_stats: dict[str, Any] | None = None
        reply_raw = ""
        thought_raw = ""
        end_now = time.time()
        with self.live_lock:
            lt_done = self.live_turn
            if not isinstance(lt_done, dict):
                return None
            self.live_turn = None
            dt_ms = max(0.0, (end_now - float(lt_done.get("phaseTickAt") or end_now)) * 1000.0)
            b = dict(lt_done.get("buckets") or {"init": 0.0, "think": 0.0, "tool": 0.0, "stream": 0.0, "other": 0.0})
            cur_p = "tool" if lt_done.get("activeToolIds") else str(lt_done.get("phase") or "init")
            b[cur_p] = float(b.get(cur_p, 0.0)) + dt_ms
            for seg in lt_done.get("timeline") or []:
                if seg.get("kind") == "thought" and seg.get("text"):
                    dur = seg.get("durationMs")
                    if not seg.get("endedAt"):
                        t0 = float(seg.get("startedAt") or lt_done.get("phaseStartAt") or lt_done.get("startedAt") or end_now)
                        dur = int(round(max(0.0, end_now - t0) * 1000))
                    if isinstance(dur, (int, float)) and dur >= 100:
                        thought_timings_to_save.append({"text": seg["text"], "durationMs": int(round(dur))})
            reply_raw = str(lt_done.get("text") or "").strip()
            thought_raw = str(lt_done.get("thoughts") or "").strip()
            init_ms = max(0, int(round(float(b.get("init", 0.0)))))
            thought_ms = max(0, int(round(float(b.get("think", 0.0)))))
            tool_ms = max(0, int(round(float(b.get("tool", 0.0)))))
            stream_ms = max(0, int(round(float(b.get("stream", 0.0)))))
            other_ms = max(0, int(round(float(b.get("other", 0.0)))))
            if len(thought_raw) >= 25 and thought_ms < 500 and init_ms > 2500:
                keep_init = min(1200, int(round(init_ms * 0.15)))
                shift = max(0, init_ms - keep_init)
                init_ms -= shift
                thought_ms += shift
            total_ms = init_ms + thought_ms + tool_ms + stream_ms + other_ms
            started_at = float(lt_done.get("startedAt") or end_now)
            if total_ms >= 100 and (reply_raw or thought_raw or lt_done.get("toolOrder")):
                turn_stats = {
                    "id": f"ts_srv_{int(round(started_at * 1000))}",
                    "totalMs": total_ms,
                    "initMs": init_ms,
                    "thoughtMs": thought_ms,
                    "toolMs": tool_ms,
                    "streamMs": stream_ms,
                    "otherMs": other_ms,
                    "toolCount": len(lt_done.get("toolOrder") or []),
                    "replyChars": len(reply_raw),
                    "thoughtChars": len(thought_raw),
                    "textHead": re.sub(r"\s+", " ", reply_raw)[:80],
                    "thoughtHead": re.sub(r"\s+", " ", thought_raw)[:60],
                    "turnStartAt": int(round(started_at * 1000)),
                    "savedAt": int(round(end_now * 1000)),
                    "fromBackend": True,
                }
        telem = getattr(self.bridge, "telemetry", None)
        if thought_timings_to_save and telem is not None and hasattr(telem, "record_thought_timings"):
            try:
                telem.record_thought_timings(session_id, thought_timings_to_save)
            except Exception:
                pass
        if turn_stats is not None and telem is not None and hasattr(telem, "record_turn_timing"):
            try:
                telem.record_turn_timing(session_id, turn_stats, reply_text=reply_raw, thought_text=thought_raw)
            except Exception:
                pass
        return turn_stats

    def _prompt_worker(self, session_id: str, blocks: list[dict[str, Any]], turn_token: str = "") -> None:
        was_cancelled = False
        turn_ok = False
        with self._turn_text_lock:
            self._turn_text_buf.clear()
        self.bridge.broadcast_pool_status()
        try:
            res = self.rpc(
                "session/prompt",
                {"sessionId": session_id, "prompt": blocks},
                timeout=None,
            )
            with self.dispatch_lock:
                was_cancelled = self.active_prompt_cancelled or (res.get("stopReason") == "cancelled")
            turn_ok = True
            turn_stats = self._finalize_live_turn(session_id)
            cttl = getattr(self.bridge, "cache_ttl", None)
            is_compact_cmd = _is_compact_slash_command(blocks)
            idle_ts = 0.0
            if cttl is not None and (not was_cancelled):
                try:
                    if is_compact_cmd:
                        cttl.clear_turn_idle(session_id)
                    else:
                        idle_ts = cttl.mark_turn_idle(session_id, time.time())
                except Exception:
                    pass
            payload: dict[str, Any] = {"sessionId": session_id, "result": res, "interrupted": was_cancelled}
            if turn_stats is not None:
                payload["turnStats"] = turn_stats
            if idle_ts > 0:
                payload["idleSinceTs"] = round(idle_ts, 2)
            self.bridge._broadcast("prompt_done", payload)
            if cttl is not None and (not was_cancelled) and (not is_compact_cmd):
                try:
                    act_fams = (
                        self.bridge.get_active_model_families()
                        if hasattr(self.bridge, "get_active_model_families")
                        else None
                    )
                    updated_ttl = cttl.observe_session(session_id, active_families=act_fams)
                    if updated_ttl is not None:
                        self.bridge._broadcast("cache_ttl_update", updated_ttl)
                except Exception:
                    pass
        except Exception as exc:
            turn_error = str(exc)
            self._finalize_live_turn(session_id)
            self.bridge._broadcast("prompt_error", {"sessionId": session_id, "error": turn_error})
        finally:
            with self._turn_text_lock:
                turn_text = "".join(self._turn_text_buf)
                self._turn_text_buf.clear()
            discord_eng = getattr(self.bridge, "discord", None)
            if turn_token and discord_eng is not None and hasattr(discord_eng, "on_acp_turn_complete"):
                try:
                    discord_eng.on_acp_turn_complete(
                        session_id,
                        turn_text,
                        ok=bool(turn_ok and not was_cancelled),
                        error=("已中斷" if was_cancelled else locals().get("turn_error", "")),
                        turn_token=turn_token,
                    )
                except Exception:
                    pass
            next_item: dict[str, Any] | None = None
            snap: list[dict[str, Any]] = []
            self._finalize_live_turn(session_id)
            if turn_ok and (not was_cancelled) and _is_compact_slash_command(blocks):
                personas = getattr(self.bridge, "personas", None)
                if personas is not None and hasattr(personas, "mark_diary_needs_recall_by_session"):
                    try:
                        personas.mark_diary_needs_recall_by_session(session_id, source="slash_compact")
                    except Exception:
                        pass
            if hasattr(self.bridge, "mark_session_finished"):
                self.bridge.mark_session_finished(session_id)
            with self.dispatch_lock:
                self.prompt_busy = False
                self.active_prompt_session_id = None
                self.active_prompt_cancelled = False
                self.touch()
                if self.interject_queue:
                    next_item = self.interject_queue.pop(0)
                    snap = self._queue_snapshot_locked()
                    self._launch_prompt_worker(
                        next_item["sessionId"],
                        next_item["prompt"],
                        turn_token=str(next_item.get("turnToken") or ""),
                    )
            self.bridge.broadcast_pool_status()
            if next_item is not None:
                self.bridge._broadcast("queue_update", {"sessionId": next_item["sessionId"], "queue": snap})
                self.bridge._broadcast(
                    "interject_dispatched",
                    {
                        "id": next_item["id"],
                        "mode": next_item["mode"],
                        "sessionId": next_item["sessionId"],
                        "preview": next_item["preview"],
                        "prompt": next_item["prompt"],
                    },
                )
            else:
                if hasattr(self.bridge, "on_worker_turn_idle"):
                    self.bridge.on_worker_turn_idle()
            threading.Thread(target=self.bridge._refresh_telemetry, args=(session_id,), daemon=True).start()
            if turn_ok and (not was_cancelled) and (not self._internal_turn) and next_item is None:
                threading.Thread(
                    target=self.bridge._evaluate_cat_autonomy_after_turn,
                    args=(session_id, turn_text, self),
                    daemon=True,
                ).start()

    def submit_prompt(
        self,
        session_id: str,
        blocks: list[dict[str, Any]],
        mode: str = "queue",
        inject_memory: bool = False,
        is_user_turn: bool = True,
        turn_token: str = "",
    ) -> dict[str, Any]:
        if is_user_turn:
            self.auto_handoff_used_this_turn = False
        if mode not in ("queue", "interrupt"):
            mode = "queue"
        text_parts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
        img_count = sum(1 for b in blocks if b.get("type") == "image")
        preview = (" ".join(text_parts).strip() or f"[圖片 x{img_count}]")[:160]

        try:
            self.bridge.memory.pulse_matching_text(" ".join(text_parts))
        except Exception:
            pass

        send_blocks = list(blocks)
        is_slash = _is_pure_slash_command(blocks)
        if not is_slash:
            header_parts: list[str] = []
            if inject_memory:
                mem_prefix = self.bridge.memory.build_core_memory_prompt()
                persona_prefix = self.bridge.personas.build_persona_injection(self.get_active_model_str())
                if mem_prefix:
                    header_parts.append(mem_prefix)
                if persona_prefix:
                    header_parts.append(persona_prefix)
            personas = getattr(self.bridge, "personas", None)
            if personas is not None and hasattr(personas, "consume_diary_recall_for_session"):
                try:
                    diary_recall = personas.consume_diary_recall_for_session(session_id)
                    if diary_recall:
                        header_parts.append(diary_recall)
                except Exception:
                    pass
            combined = "\n\n".join(x for x in header_parts if x).strip()
            combined = sanitize_injected_header(combined)
            send_blocks = [
                {**b, "text": sanitize_injected_header(b["text"])}
                if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
                else b
                for b in send_blocks
            ]
            if combined:
                send_blocks = [{"type": "text", "text": combined + "\n\n---\n"}, *send_blocks]

        need_cancel = False
        cancel_sid = session_id
        with self.dispatch_lock:
            if not self.prompt_busy:
                self._launch_prompt_worker(session_id, send_blocks, turn_token=str(turn_token or ""))
                return {"status": "dispatched", "sessionId": session_id, "queue": [], "workerId": self.worker_id}
            item = {
                "id": str(next(self.bridge.interject_counter)),
                "mode": mode,
                "sessionId": session_id,
                "prompt": send_blocks,
                "turnToken": str(turn_token or ""),
                "preview": preview,
                "imageCount": img_count,
            }
            if mode == "interrupt":
                self.interject_queue.insert(0, item)
                self.active_prompt_cancelled = True
                cancel_sid = self.active_prompt_session_id or session_id
                need_cancel = True
            else:
                self.interject_queue.append(item)
            snap = self._queue_snapshot_locked()

        if need_cancel:
            self.bridge.cancel_worker_permissions(self.worker_id)
            try:
                self.notify("session/cancel", {"sessionId": cancel_sid})
            except Exception:
                pass
        self.bridge._broadcast("queue_update", {"sessionId": session_id, "queue": snap})
        return {"status": "queued", "item": {k: v for k, v in item.items() if k != "prompt"}, "queue": snap, "workerId": self.worker_id}

    def cancel_active_turn(self, session_id: str | None = None) -> None:
        with self.dispatch_lock:
            if not self.prompt_busy:
                return
            self.active_prompt_cancelled = True
            target = self.active_prompt_session_id or session_id or self.session_id
        self.bridge.cancel_worker_permissions(self.worker_id)
        if target:
            try:
                self.notify("session/cancel", {"sessionId": target})
            except Exception:
                pass

    def remove_queued_item(self, item_id: str) -> tuple[bool, list[dict[str, Any]], str]:
        with self.dispatch_lock:
            before = len(self.interject_queue)
            sid = self.session_id or ""
            for x in self.interject_queue:
                if x["id"] == item_id:
                    sid = x.get("sessionId") or sid
            self.interject_queue = [x for x in self.interject_queue if x["id"] != item_id]
            changed = len(self.interject_queue) != before
            snap = self._queue_snapshot_locked()
        if changed:
            self.bridge._broadcast("queue_update", {"sessionId": sid, "queue": snap})
        return changed, snap, sid

    def promote_queued_item(self, item_id: str) -> tuple[bool, list[dict[str, Any]], str]:
        need_cancel = False
        cancel_sid: str | None = None
        sid = self.session_id or ""
        with self.dispatch_lock:
            found = None
            rest = []
            for x in self.interject_queue:
                if x["id"] == item_id and found is None:
                    found = x
                    sid = x.get("sessionId") or sid
                else:
                    rest.append(x)
            if found is not None:
                found["mode"] = "interrupt"
                self.interject_queue = [found, *rest]
                if self.prompt_busy:
                    self.active_prompt_cancelled = True
                    cancel_sid = self.active_prompt_session_id or found["sessionId"]
                    need_cancel = True
            snap = self._queue_snapshot_locked()
        if found is None:
            return False, snap, sid
        if need_cancel and cancel_sid:
            self.bridge.cancel_worker_permissions(self.worker_id)
            try:
                self.notify("session/cancel", {"sessionId": cancel_sid})
            except Exception:
                pass
        self.bridge._broadcast("queue_update", {"sessionId": sid, "queue": snap})
        return True, snap, sid
