#!/usr/bin/env python3
"""Zero-dependency local WebUI bridge for `agy acp` (Agent Client Protocol)."""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import contextlib
import hashlib
import ipaddress
import itertools
import json
import math
import os
import queue
import re
import secrets
import shutil
import struct
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Iterable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse, urlsplit

HERE = Path(__file__).resolve().parent
DEFAULT_CWD = str(HERE.parent)
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from telemetry import BRAIN_ROOT, Telemetry  # noqa: E402
from sessions_store import SessionsStore  # noqa: E402
from memory_engine import MemoryEngine  # noqa: E402
from persona_engine import PersonaEngine  # noqa: E402
from scheduler import TaskScheduler  # noqa: E402
from analytics_engine import AnalyticsEngine, is_200k_model, normalize_acp_model_id  # noqa: E402
from acp_pool import AcpWorker, _build_child_env  # noqa: E402
from openai_client import LocalOpenAIEngine, is_local_session_id  # noqa: E402
from claude_code_engine import ClaudeCodeEngine, is_claude_session_id  # noqa: E402
from gemini_api import GeminiApiEngine  # noqa: E402
from ops_engine import OpsEngine  # noqa: E402
from chatrooms_engine import ChatroomsEngine  # noqa: E402
from profile_loader import DEFAULT_MODULES, FULL_MODULES, detect_external_deps, load_profile, save_profile_ui  # noqa: E402
import media_prep  # noqa: E402
from video_prep_jobs import VideoPrepJobManager  # noqa: E402
from reddit_radar import RedditRadarEngine  # noqa: E402
from cache_ttl import CacheTtlTracker  # noqa: E402
from discord_bridge import DiscordBridgeEngine  # noqa: E402
from handoff_queue import HandoffQueueManager  # noqa: E402
from context_inspector import get_context_item_detail, inspect_session_context  # noqa: E402
from bg_proc_monitor import kill_bg_process, list_bg_processes  # noqa: E402
from security_utils import build_safe_child_env, redact_secrets  # noqa: E402

AGY_ACTION_RE = re.compile(r"\[\[AGY_ACTION:([a-z_]+)([^\]]*)\]\]", re.I)
LINE_RANGE_RE = re.compile(r"#L(\d+)(?:-L?(\d+))?$", re.I)
FORBIDDEN_PREVIEW_PATTERNS = (
    "token",
    "oauth",
    "credential",
    "secret",
    "gemini_api_config",
    "discord_config",
    "local_provider.json",
    "local_llm_config.json",
    "cookies.txt",
    ".env",
    "settings.json",
    "conversation_summaries.db",
    "id_rsa",
    "id_ed25519",
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    ".pb",
)


MAX_SSE_SUBSCRIBERS = 32
MAX_HTTP_CONCURRENCY = 64
MAX_RAW_UPLOAD_BYTES = 500 * 1024 * 1024
MAX_BLOBS_DISK_BYTES = 4 * 1024 * 1024 * 1024  # 4 GB safety cap for _blobs/
MAX_ARCHIVE_INSPECT_MEMBERS = 2000


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    """Suppress noisy Windows socket disconnect tracebacks (WinError 10053/10054) and cap thread concurrency."""

    daemon_threads = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._conn_sem = threading.BoundedSemaphore(MAX_HTTP_CONCURRENCY)
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._conn_sem.acquire(timeout=2.0):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (10053, 10054):
            return
        super().handle_error(request, client_address)


class AcpBridge:
    """Manages a multi-process `agy acp` worker pool, telemetry, and per-room interjection queueing."""

    def __init__(self, default_cwd: str, skip_permissions: bool = False) -> None:
        self.default_cwd = default_cwd
        self.skip_permissions = skip_permissions
        self.pool_lock = threading.RLock()
        self.slot_cond = threading.Condition(self.pool_lock)
        self.worker_counter = itertools.count(1)
        self.bg_job_counter = itertools.count(1)
        self.workers: list[AcpWorker] = []
        self.primary_worker: AcpWorker | None = None
        self.bg_active_jobs: dict[str, str] = {}
        self.bg_active_started: dict[str, float] = {}
        self.bg_wait_queue: list[dict[str, str]] = []
        self.global_wait_queue: list[dict[str, Any]] = []
        self._draining_global = False
        self._subagent_scan_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._recent_finished_sids: dict[str, float] = {}
        self._subagent_recheck_timer: threading.Timer | None = None
        self._reaper_stop = threading.Event()
        self._reaper_thread: threading.Thread | None = None

        self.lifecycle_lock = threading.RLock()
        self.perm_lock = threading.Lock()
        self.pending_perms: dict[str, dict[str, Any]] = {}
        self.sub_lock = threading.Lock()
        self.subscribers: list[queue.Queue[str | None]] = []
        self.init_result: dict[str, Any] | None = None
        self.current_session_id: str | None = None
        self.last_config_options: list[dict[str, Any]] = []
        self.dispatch_lock = threading.Lock()
        self.interject_counter = itertools.count(1)
        self.auth_lock = threading.Lock()
        self.auth_switching = False
        self.auth_phase = "idle"
        self.auth_message = ""
        self.auth_url: str | None = None
        self.auth_method: str | None = None
        self.auth_error: str | None = None
        self.auth_proc: subprocess.Popen[str] | None = None
        self.auth_cancel_requested = False
        self.logged_out = False
        _env_dd = os.environ.get("AGY_DATA_DIR", "").strip()
        self.data_dir = Path(_env_dd).expanduser().resolve() if _env_dd else (HERE / "data")
        self._upload_lock = threading.RLock()
        self.telemetry = Telemetry(self._find_agy)
        self.cache_ttl = CacheTtlTracker(self.data_dir)
        self.sessions_store = SessionsStore(self.data_dir)
        self.memory = MemoryEngine(self.data_dir, self._find_agy, self._broadcast, workspace_root=self.default_cwd)
        self.personas = PersonaEngine(
            self.data_dir,
            self._find_agy,
            self.memory,
            self.sessions_store,
            self._broadcast,
            is_session_busy_fn=self._is_session_busy,
        )
        self.memory.set_exclude_sessions_fn(self.personas.get_cat_session_ids)
        self.local_llm = LocalOpenAIEngine(
            self.data_dir,
            self._broadcast,
            memory_engine=self.memory,
            persona_engine=self.personas,
            pool_changed_fn=self.broadcast_pool_status,
            default_cwd=self.default_cwd,
        )
        self.gemini_api = GeminiApiEngine(self.data_dir, broadcast_fn=self._broadcast)
        self.claude_code = ClaudeCodeEngine(
            self.data_dir,
            default_cwd=self.default_cwd,
            broadcast_fn=self._broadcast,
            pool_changed_fn=self.broadcast_pool_status,
        )
        self.memory.set_local_llm(self.local_llm)
        self.personas.set_local_llm(self.local_llm)
        self.personas.set_gemini_api(self.gemini_api)
        self.memory.set_slot_gate(self.bg_slot)
        self.personas.set_slot_gate(self.bg_slot)
        self.personas.set_compact_session_fn(self._compact_session_if_idle_worker)
        self.chatrooms = ChatroomsEngine(
            self.data_dir,
            self._find_agy,
            self.personas,
            self._broadcast,
            local_llm=self.local_llm,
            gemini_api=self.gemini_api,
            slot_gate=self.bg_slot,
        )
        self.video_prep = VideoPrepJobManager(
            uploads_root=self.data_dir / "uploads",
            broadcast_fn=self._broadcast,
            media_prep_script=HERE / "media_prep.py",
            pool_changed_fn=self.broadcast_pool_status,
        )
        self.personas.set_diary_dm_mirror_fn(self.chatrooms.append_diary_mirror)
        self.scheduler = TaskScheduler(
            self.data_dir,
            self._find_agy,
            self.memory,
            self._broadcast,
            persona_engine=self.personas,
            local_llm=self.local_llm,
        )
        self.scheduler.set_slot_gate(self.bg_slot)
        self.local_llm.set_scheduler(self.scheduler)
        self.analytics = AnalyticsEngine(self.sessions_store, self.memory, self.scheduler)
        self.ops = OpsEngine(
            self.data_dir,
            self.default_cwd,
            local_llm=self.local_llm,
            scheduler=self.scheduler,
            analytics=self.analytics,
            telemetry=self.telemetry,
            broadcast_fn=self._broadcast,
        )
        self.scheduler.set_ops_engine(self.ops)
        self.reddit_radar = RedditRadarEngine(
            self.data_dir,
            local_llm=self.local_llm,
            chatrooms=self.chatrooms,
            broadcast_fn=self._broadcast,
            pool_changed_fn=self.broadcast_pool_status,
        )
        self.handoff_queue = HandoffQueueManager(self.data_dir)
        self.discord = DiscordBridgeEngine(
            self.data_dir,
            broadcast_fn=self._broadcast,
            local_llm=self.local_llm,
            gemini_api=self.gemini_api,
            personas=self.personas,
            submit_acp_fn=self._submit_discord_session_prompt,
            list_sessions_fn=self._list_bindable_sessions,
        )
        self.local_llm.set_turn_complete_hook(self.discord.on_acp_turn_complete)
        self.settings_lock = threading.Lock()
        self.settings_path = self.data_dir / "webui_settings.json"
        self.reactions_lock = threading.Lock()
        self.reactions_path = self.data_dir / "message_reactions.json"
        self.pinned_msgs_lock = threading.RLock()
        self.pinned_msgs_path = self.data_dir / "pinned_messages.json"
        self.pinned_files_dir = self.data_dir / "pinned"
        self.my_emojis_lock = threading.RLock()
        self.my_emojis_path = self.data_dir / "my_emojis.json"
        self.auto_approve_log_path = self.data_dir / "auto_approve_log.jsonl"
        self.auto_approve_log_lock = threading.Lock()
        self.settings = self._load_settings()
        self.handoff_lock = threading.Lock()
        self.pending_proposals: dict[str, dict[str, Any]] = {}
        self.proposal_counter = itertools.count(1)
        self.last_auto_compact_at: dict[str, float] = {}

    def _submit_discord_session_prompt(
        self,
        session_id: str,
        blocks: list[dict[str, Any]],
        *,
        mode: str = "queue",
        inject_memory: bool = False,
        is_user_turn: bool = True,
        allow_global_requeue: bool = True,
        turn_token: str = "",
    ) -> dict[str, Any]:
        if is_local_session_id(session_id):
            return self.local_llm.submit_prompt(
                session_id,
                blocks,
                inject_memory=inject_memory,
                cwd=self.default_cwd,
                turn_token=turn_token,
                force_agent_mode="chat_only",
            )
        return self.submit_prompt(
            session_id,
            blocks,
            mode=mode,
            inject_memory=inject_memory,
            is_user_turn=is_user_turn,
            allow_global_requeue=allow_global_requeue,
            turn_token=turn_token,
        )

    def _list_bindable_sessions(self) -> list[dict[str, Any]]:
        try:
            out: list[dict[str, Any]] = []
            seen: set[str] = set()
            # 1. Local OpenAI v1 (0-quota) sessions first
            try:
                for item in self.local_llm.list_sessions() or []:
                    sid = str((item or {}).get("sessionId") or "")
                    if sid and sid not in seen:
                        seen.add(sid)
                        out.append(
                            {
                                "sessionId": sid,
                                "title": str(item.get("title") or sid[:12]),
                                "kind": "local",
                                "modelLabel": str(item.get("model") or "本地模型"),
                            }
                        )
            except Exception:
                pass
            # 2. Pinned & recent cloud AGY sessions
            try:
                tree = self.sessions_store.list_tree(
                    [],
                    default_cwd=self.default_cwd,
                    cat_rooms=self.personas.get_cat_rooms(),
                )
                for item in tree.get("pinned") or []:
                    sid = str((item or {}).get("sessionId") or "")
                    if sid and sid not in seen:
                        seen.add(sid)
                        out.append(
                            {
                                "sessionId": sid,
                                "title": str(item.get("title") or sid[:12]),
                                "kind": "pinned",
                                "modelLabel": str(item.get("modelLabel") or ""),
                            }
                        )
                for grp in tree.get("groups") or []:
                    for item in (grp or {}).get("sessions") or []:
                        sid = str((item or {}).get("sessionId") or "")
                        if sid and sid not in seen:
                            seen.add(sid)
                            out.append(
                                {
                                    "sessionId": sid,
                                    "title": str(item.get("title") or sid[:12]),
                                    "kind": "cloud",
                                    "modelLabel": str(item.get("modelLabel") or ""),
                                }
                            )
            except Exception:
                pass
            return out[:60]
        except Exception:
            return []

    def _load_reactions_store(self) -> dict[str, dict[str, list[str]]]:
        try:
            if self.reactions_path.exists():
                raw = json.loads(self.reactions_path.read_text(encoding="utf-8"))
                sessions = raw.get("sessions") if isinstance(raw, dict) else None
                if isinstance(sessions, dict):
                    cleaned: dict[str, dict[str, list[str]]] = {}
                    for sid, m in sessions.items():
                        if isinstance(sid, str) and isinstance(m, dict):
                            cleaned[sid] = {
                                str(k): [str(e) for e in v if isinstance(e, str) and e.strip()][:12]
                                for k, v in m.items()
                                if isinstance(v, list) and v
                            }
                    return cleaned
        except Exception:
            pass
        return {}

    def _save_reactions_store(self, sessions: dict[str, dict[str, list[str]]]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "updatedAt": int(time.time()), "sessions": sessions}
        tmp = self.reactions_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.reactions_path)

    def get_reactions(self, session_id: str) -> dict[str, list[str]]:
        sid = str(session_id or "").strip()
        if not sid:
            return {}
        with self.reactions_lock:
            sessions = self._load_reactions_store()
            return dict(sessions.get(sid) or {})

    def set_message_reactions(self, session_id: str, msg_key: str, emojis: list[Any]) -> dict[str, list[str]]:
        sid = str(session_id or "").strip()[:128]
        key = str(msg_key or "").strip()[:128]
        if not sid or not key:
            raise ValueError("sessionId and msgKey are required")
        dedup: list[str] = []
        seen: set[str] = set()
        for item in emojis or []:
            em = str(item or "").strip()[:16]
            if em and em not in seen:
                seen.add(em)
                dedup.append(em)
                if len(dedup) >= 12:
                    break
        with self.reactions_lock:
            sessions = self._load_reactions_store()
            sess_map = dict(sessions.get(sid) or {})
            if dedup:
                sess_map[key] = dedup
                sessions[sid] = sess_map
            else:
                sess_map.pop(key, None)
                if sess_map:
                    sessions[sid] = sess_map
                else:
                    sessions.pop(sid, None)
            self._save_reactions_store(sessions)
            return dict(sessions.get(sid) or {})

    def _load_pinned_msgs_store(self) -> dict[str, list[dict[str, Any]]]:
        try:
            if self.pinned_msgs_path.exists():
                raw = json.loads(self.pinned_msgs_path.read_text(encoding="utf-8"))
                sessions = raw.get("sessions") if isinstance(raw, dict) else None
                if isinstance(sessions, dict):
                    cleaned: dict[str, list[dict[str, Any]]] = {}
                    for sid, items in sessions.items():
                        if isinstance(sid, str) and isinstance(items, list):
                            cleaned[sid] = [it for it in items if isinstance(it, dict) and it.get("msgKey")][:80]
                    return cleaned
        except Exception:
            pass
        return {}

    def _save_pinned_msgs_store(self, sessions: dict[str, list[dict[str, Any]]]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "updatedAt": int(time.time()), "sessions": sessions}
        tmp = self.pinned_msgs_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.pinned_msgs_path)

    def _is_safe_pin_path(self, pin_file: Path) -> bool:
        try:
            return pin_file.resolve().is_relative_to(self.pinned_files_dir.resolve())
        except Exception:
            return False

    def _write_pin_markdown(self, sid: str, msg_key: str, author: str, time_lbl: str, role: str, full_text: str) -> str:
        safe_sid = re.sub(r"[^A-Za-z0-9_-]+", "_", sid)[:64] or "session"
        safe_key = re.sub(r"[^A-Za-z0-9_-]+", "_", msg_key)[:64] or "msg"
        pin_file = self.pinned_files_dir / safe_sid / f"{safe_key}.md"
        if not self._is_safe_pin_path(pin_file):
            return ""
        try:
            pin_file.parent.mkdir(parents=True, exist_ok=True)
            md_doc = (
                f"# 📌 已釘選記憶（無損原文存檔）\n\n"
                f"- 來源對話：`{sid}`\n"
                f"- 發送者：{author or role}\n"
                f"- 原始時間：{time_lbl or '未記錄'}\n"
                f"- 釘選時間：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                f"- 原文字數：{len(full_text)} 字\n\n"
                f"---\n\n"
                f"{full_text}\n"
            )
            tmp_md = pin_file.with_suffix(".md.tmp")
            if not self._is_safe_pin_path(tmp_md):
                return ""
            tmp_md.write_text(md_doc, encoding="utf-8")
            os.replace(tmp_md, pin_file)
            return str(pin_file.resolve()).replace("\\", "/")
        except Exception:
            return ""

    def get_pinned_messages(self, session_id: str) -> list[dict[str, Any]]:
        sid = str(session_id or "").strip()
        if not sid:
            return []
        with self.pinned_msgs_lock:
            sessions = self._load_pinned_msgs_store()
            items = list(sessions.get(sid) or [])
            dirty = False
            for it in items:
                fp = str(it.get("filePath") or "").strip()
                p_fp = Path(fp) if fp else None
                if not p_fp or not self._is_safe_pin_path(p_fp) or not p_fp.is_file():
                    body = str(it.get("fullText") or it.get("preview") or "")
                    if body:
                        new_fp = self._write_pin_markdown(
                            sid,
                            str(it.get("msgKey") or "msg"),
                            str(it.get("author") or ""),
                            str(it.get("time") or ""),
                            str(it.get("role") or "assistant"),
                            body,
                        )
                        if new_fp:
                            it["filePath"] = new_fp
                            if not it.get("charCount"):
                                it["charCount"] = len(body)
                            dirty = True
            if dirty:
                sessions[sid] = items
                self._save_pinned_msgs_store(sessions)
            return items

    def update_pinned_message(self, session_id: str, action: str, item: dict[str, Any]) -> list[dict[str, Any]]:
        sid = str(session_id or "").strip()[:128]
        msg_key = str((item or {}).get("msgKey") or "").strip()[:128]
        if not sid or not msg_key:
            raise ValueError("sessionId and msgKey are required")
        act = str(action or "toggle").strip().lower()
        safe_sid = re.sub(r"[^A-Za-z0-9_-]+", "_", sid)[:64] or "session"
        safe_key = re.sub(r"[^A-Za-z0-9_-]+", "_", msg_key)[:64] or "msg"
        pin_file = self.pinned_files_dir / safe_sid / f"{safe_key}.md"
        if not self._is_safe_pin_path(pin_file):
            raise ValueError("Invalid pinned file path")
        with self.pinned_msgs_lock:
            sessions = self._load_pinned_msgs_store()
            cur = list(sessions.get(sid) or [])
            exists_idx = next((i for i, x in enumerate(cur) if str(x.get("msgKey") or "") == msg_key), -1)
            should_unpin = (act == "unpin") or (act == "toggle" and exists_idx >= 0)
            if should_unpin:
                if exists_idx >= 0:
                    old = cur.pop(exists_idx)
                    old_fp = str(old.get("filePath") or "").strip()
                    if old_fp:
                        try:
                            p_del = Path(old_fp)
                            if self._is_safe_pin_path(p_del) and p_del.is_file():
                                p_del.unlink()
                        except Exception:
                            pass
                try:
                    if self._is_safe_pin_path(pin_file) and pin_file.is_file():
                        pin_file.unlink()
                except Exception:
                    pass
            else:
                author = str(item.get("author") or "")[:80]
                time_lbl = str(item.get("time") or "")[:40]
                role = str(item.get("role") or "assistant")[:24]
                full_text = str(item.get("fullText") or item.get("preview") or "")
                preview = str(item.get("preview") or full_text)[:4000]
                file_path_str = self._write_pin_markdown(sid, msg_key, author, time_lbl, role, full_text)
                entry = {
                    "msgKey": msg_key,
                    "role": role,
                    "author": author,
                    "time": time_lbl,
                    "preview": preview,
                    "charCount": len(full_text),
                    "filePath": file_path_str,
                    "pinnedAt": int(time.time()),
                }
                if exists_idx >= 0:
                    cur.pop(exists_idx)
                cur.insert(0, entry)
                cur = cur[:80]
            if cur:
                sessions[sid] = cur
            else:
                sessions.pop(sid, None)
            self._save_pinned_msgs_store(sessions)
            return list(cur)

    _MY_EMOJI_STARTER: tuple[str, ...] = ("😭", "❤️", "😂", "👀", "🤣", "🥺", "💜")
    _MY_EMOJI_MAX = 120
    _MY_EMOJI_SEQ_RE = re.compile(
        r"(?:"
        r"[\U0001F1E6-\U0001F1FF]{2}"
        r"|(?:[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0000231A-\U000023FA\U00002B05-\U00002B55\U00003030\U0000303D\U00003297\U00003299]"
        r"(?:\uFE0F)?(?:[\U0001F3FB-\U0001F3FF])?"
        r"(?:\u200D[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U00002640\U00002642\U00002695\U00002696\U00002708\uFE0F]+(?:[\U0001F3FB-\U0001F3FF])?)*)"
        r")"
    )
    _MY_EMOJI_EXCLUDE = set(
        "\u2713\u2714\u2715\u2716\u2717\u2718\u2733\u2734\u2747\u203c\u2049\u21a9\u21aa"
        "\u25b8\u25be\u25aa\u25ab\u25cf\u25cb\u25a0\u25a1\u25c6\u25c7\u2605\u2606\u2600\u2601"
        "\u260e\u2611\u261d\u261e\u261c\u270e\u270f\u2710\u2711\u2712\u271d\u271e\u271f\u2720"
        "\u2721\u2722\u2723\u2724\u2725\u2726\u2727\u2729\u272a\u272b\u272c\u272d\u272e\u272f"
        "\u2730\u2731\u2732\u2735\u2736\u2737\u2738\u2739\u273a\u273b\u273c\u273d\u273e\u273f"
        "\u2740\u2741\u2742\u2743\u2744\u2745\u2746\u2748\u2749\u274a\u274b\u274d\u274f\u2750"
        "\u2751\u2752\u2756\u2758\u2759\u275a\u275b\u275c\u275d\u275e\u2761\u2762\u2763\u2765"
        "\u2766\u2767\u2794\u2795\u2796\u2797\u27a2\u27a3\u27a4\u27a5\u27a6\u27a7\u27a8\u27a9"
        "\u27aa\u27ab\u27ac\u27ad\u27ae\u27af\u27b0\u27b1\u27b2\u27b3\u27b4\u27b5\u27b6\u27b7"
        "\u27b8\u27b9\u27ba\u27bb\u27bc\u27bd\u27be\u27bf\u2b05\u2b06\u2b07\u2b08\u2b09\u2b0a\u2b0b\u2b0c\u2b0d"
    )
    _MY_EMOJI_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>")
    _MY_EMOJI_QUOTE_RE = re.compile(
        r"\[[^\]]*表情反應\][\s\S]*?\[/[^\]]+\]"
        r"|\[[^\]]*🛡️[^\n]+\][\s\S]*?\[/🛡️\]"
        r"|\[(?:↩ 回覆|↪ 轉發自|↩ 批註｜|↩ 引述｜)[^\n]+\][\s\S]*?\[/(?:↩|↪)\]"
        r"|<20\d{6}-\d{4}>[\s\S]*?<20\d{6}-\d{4}>"
        r"|```[\s\S]*?```"
    )

    @classmethod
    def _extract_clean_emojis(cls, text: str, *, win10_safe: bool = False) -> list[str]:
        out: list[str] = []
        for m in cls._MY_EMOJI_SEQ_RE.finditer(text or ""):
            e = m.group(0)
            base = e.replace("\uFE0F", "")
            if len(base) == 1 and base in cls._MY_EMOJI_EXCLUDE:
                continue
            if win10_safe and any(ord(ch) >= 0x1FA70 for ch in e):
                continue
            out.append("\u2764\uFE0F" if e == "\u2764" else e)
        return out

    _MY_EMOJI_AI_PASTE_RE = re.compile(r"(?:^|\n)\s*(?:#{1,6}\s|---+\s*$|[-*]\s+\*\*|\|[^|\n]+\|)", re.MULTILINE)

    @classmethod
    def _clean_user_emoji_text(cls, raw: str) -> str:
        s = str(raw or "")
        m = cls._MY_EMOJI_USER_REQ_RE.search(s)
        if m:
            s = m.group(1)
        s = cls._MY_EMOJI_QUOTE_RE.sub(" ", s)
        s = "\n".join(ln for ln in s.splitlines() if not ln.lstrip().startswith(">"))
        s = s.strip()
        if not s or len(s) > 240 or cls._MY_EMOJI_AI_PASTE_RE.search(s):
            return ""
        return s

    def _harvest_user_emojis_from_history(self) -> list[str]:
        from collections import Counter
        counts: Counter[str] = Counter()

        # 1. message_reactions.json (Master's explicit reactions)
        try:
            with self.reactions_lock:
                sessions = self._load_reactions_store()
            for smap in sessions.values():
                if not isinstance(smap, dict):
                    continue
                for ems in smap.values():
                    for em in ems or []:
                        for e in self._extract_clean_emojis(str(em), win10_safe=True):
                            counts[e] += 2
        except Exception:
            pass

        # 2. chatrooms/*.jsonl (Master's chatroom / DM messages)
        cr_dir = self.data_dir / "chatrooms"
        if cr_dir.is_dir():
            for fp in cr_dir.glob("*.jsonl"):
                try:
                    for ln in fp.read_text(encoding="utf-8", errors="replace").splitlines():
                        try:
                            o = json.loads(ln)
                        except Exception:
                            continue
                        role = str(o.get("role") or o.get("senderRole") or "").lower()
                        author = str(o.get("sender") or o.get("author") or "").lower()
                        if role == "user" or author in ("master", "user", "主人"):
                            txt = self._clean_user_emoji_text(o.get("text") or o.get("content") or "")
                            if txt and len(txt) <= 600:
                                for e in self._extract_clean_emojis(txt, win10_safe=True):
                                    counts[e] += 1
                except Exception:
                    continue

        # 3. brain/*/transcript.jsonl USER_INPUT (Master's own typed messages)
        from paths_config import BRAIN_DIR
        brain_dir = BRAIN_DIR
        if brain_dir.is_dir():
            for tp in brain_dir.glob("*/.system_generated/logs/transcript.jsonl"):
                try:
                    for ln in tp.read_text(encoding="utf-8", errors="replace").splitlines():
                        if '"USER_INPUT"' not in ln:
                            continue
                        try:
                            o = json.loads(ln)
                        except Exception:
                            continue
                        if o.get("type") != "USER_INPUT":
                            continue
                        cleaned = self._clean_user_emoji_text(o.get("content") or o.get("text") or "")
                        if not cleaned or len(cleaned) > 500:
                            continue
                        if cleaned.startswith(("[系統", "你正在參加", "你是主人的", "請幫主人", "今天是")):
                            continue
                        for e in self._extract_clean_emojis(cleaned, win10_safe=True):
                            counts[e] += 1
                except Exception:
                    continue

        # 4. local_chats/*.json (Master's own typed messages in local Strata chats)
        lc_dir = self.data_dir / "local_chats"
        if lc_dir.is_dir():
            for fp in lc_dir.glob("*.json"):
                if fp.stem.startswith("_"):
                    continue
                try:
                    obj = json.loads(fp.read_text(encoding="utf-8", errors="replace"))
                    msgs = obj.get("messages") if isinstance(obj, dict) else None
                    if not isinstance(msgs, list):
                        continue
                    for m in msgs:
                        if not isinstance(m, dict) or m.get("role") != "user":
                            continue
                        cleaned = self._clean_user_emoji_text(m.get("text") or "")
                        if not cleaned:
                            continue
                        for e in self._extract_clean_emojis(cleaned, win10_safe=True):
                            counts[e] += 1
                except Exception:
                    continue

        return [e for e, _ in counts.most_common(self._MY_EMOJI_MAX)]

    @classmethod
    def _sanitize_my_emoji_list(cls, items: list[Any]) -> list[str]:
        dedup: list[str] = []
        seen: set[str] = set()
        for raw in items or []:
            em = str(raw or "").strip()[:24]
            if not em:
                continue
            em = "\u2764\uFE0F" if em == "\u2764" else em
            if em not in seen:
                seen.add(em)
                dedup.append(em)
                if len(dedup) >= cls._MY_EMOJI_MAX:
                    break
        return dedup

    def _save_my_emojis_locked(self, emojis: list[str], harvested: bool = True) -> dict[str, Any]:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "harvested": bool(harvested),
            "updatedAt": int(time.time()),
            "emojis": self._sanitize_my_emoji_list(emojis),
        }
        tmp = self.my_emojis_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.my_emojis_path)
        return payload

    def get_my_emojis(self) -> dict[str, Any]:
        with self.my_emojis_lock:
            if self.my_emojis_path.is_file():
                try:
                    raw = json.loads(self.my_emojis_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and isinstance(raw.get("emojis"), list):
                        return {
                            "ok": True,
                            "emojis": self._sanitize_my_emoji_list(raw.get("emojis") or []),
                            "harvested": bool(raw.get("harvested", True)),
                            "updatedAt": int(raw.get("updatedAt") or 0),
                        }
                except Exception:
                    pass
            # First-time bootstrap: harvest Master's real history + fallback starters
            harvested = self._harvest_user_emojis_from_history()
            merged = self._sanitize_my_emoji_list(harvested + list(self._MY_EMOJI_STARTER))
            saved = self._save_my_emojis_locked(merged, harvested=True)
            return {"ok": True, **saved}

    def save_my_emojis(self, emojis: list[Any], *, merge_front: bool = False) -> dict[str, Any]:
        clean_in = self._sanitize_my_emoji_list(emojis)
        with self.my_emojis_lock:
            if merge_front:
                cur_data = self.get_my_emojis()
                cur = list(cur_data.get("emojis") or [])
                final = self._sanitize_my_emoji_list(clean_in + cur)
            else:
                final = clean_in
            saved = self._save_my_emojis_locked(final, harvested=True)
        try:
            self._broadcast("my_emojis_update", {"emojis": saved["emojis"], "updatedAt": saved["updatedAt"]})
        except Exception:
            pass
        return {"ok": True, **saved}

    def rescan_my_emojis(self, *, replace: bool = False) -> dict[str, Any]:
        harvested = self._harvest_user_emojis_from_history()
        with self.my_emojis_lock:
            cur: list[str] = []
            if not replace and self.my_emojis_path.is_file():
                try:
                    raw = json.loads(self.my_emojis_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and isinstance(raw.get("emojis"), list):
                        cur = self._sanitize_my_emoji_list(raw["emojis"])
                except Exception:
                    pass
            if replace:
                final = self._sanitize_my_emoji_list(harvested or list(self._MY_EMOJI_STARTER))
                added = list(final)
            else:
                cur_set = set(cur)
                added = [e for e in harvested if e not in cur_set]
                final = self._sanitize_my_emoji_list(cur + added)
            saved = self._save_my_emojis_locked(final, harvested=True)
        try:
            self._broadcast("my_emojis_update", {"emojis": saved["emojis"], "updatedAt": saved["updatedAt"]})
        except Exception:
            pass
        return {"ok": True, "addedCount": len(added), "added": added, **saved}

    @property
    def proc(self) -> subprocess.Popen[str] | None:
        w = self.primary_worker
        return w.proc if w else None

    @property
    def prompt_busy(self) -> bool:
        return any(w.prompt_busy for w in self._alive_workers())

    @property
    def active_prompt_session_id(self) -> str | None:
        for w in self._alive_workers():
            if w.prompt_busy and w.active_prompt_session_id:
                return w.active_prompt_session_id
        return None

    def get_max_workers(self) -> int:
        val = int(self.get_settings().get("maxConcurrentWorkers", 3) or 3)
        return max(1, min(4, val))

    def _alive_workers(self) -> list[AcpWorker]:
        with self.pool_lock:
            alive = [w for w in self.workers if w.is_alive()]
            return alive

    def _active_agy_count_locked(self) -> int:
        acp_busy = sum(1 for w in self.workers if w.is_alive() and w.prompt_busy)
        return acp_busy + len(self.bg_active_jobs)

    @contextlib.contextmanager
    def bg_slot(self, label: str = "背景任務"):
        """Unified concurrency gate for background `agy -p` jobs (AutoDream / Scheduler / Cat Diary)."""
        jid = f"bg_{next(self.bg_job_counter)}"
        waited = False
        with self.slot_cond:
            while self._active_agy_count_locked() >= self.get_max_workers() or (
                self.bg_wait_queue and self.bg_wait_queue[0]["id"] != jid
            ):
                if not waited:
                    waited = True
                    self.bg_wait_queue.append({"id": jid, "label": label})
                    self._broadcast("acp_log", {"stream": "queue", "line": f"⏳ 併發已滿，排隊等待空位：{label}"})
                    self.broadcast_pool_status()
                self.slot_cond.wait(timeout=2.0)
            if waited:
                self.bg_wait_queue = [x for x in self.bg_wait_queue if x["id"] != jid]
            self.bg_active_jobs[jid] = label
            self.bg_active_started[jid] = time.time()
        self.broadcast_pool_status()
        try:
            yield
        finally:
            with self.slot_cond:
                self.bg_active_jobs.pop(jid, None)
                self.bg_active_started.pop(jid, None)
                self.slot_cond.notify_all()
            self.broadcast_pool_status()
            self.schedule_drain_global_queue()

    def on_worker_turn_idle(self) -> None:
        with self.slot_cond:
            self.slot_cond.notify_all()
        self.schedule_drain_global_queue()

    def schedule_drain_global_queue(self) -> None:
        with self.pool_lock:
            if self._draining_global or not self.global_wait_queue:
                return
            self._draining_global = True
        threading.Thread(target=self._drain_global_wait_queue_loop, daemon=True).start()

    def _drain_global_wait_queue_loop(self) -> None:
        try:
            while True:
                item: dict[str, Any] | None = None
                with self.pool_lock:
                    if not self.global_wait_queue:
                        break
                    if self._active_agy_count_locked() >= self.get_max_workers():
                        break
                    item = self.global_wait_queue.pop(0)
                if item is None:
                    break
                sid = item["sessionId"]
                self._broadcast("queue_update", {"sessionId": sid, "queue": self.list_queue(sid)})
                self.broadcast_pool_status()
                try:
                    out = self.submit_prompt(
                        sid,
                        item["prompt"],
                        mode="queue",
                        inject_memory=bool(item.get("injectMemory", False)),
                        is_user_turn=bool(item.get("isUserTurn", True)),
                        allow_global_requeue=True,
                        turn_token=str(item.get("turnToken") or ""),
                    )
                    if out.get("status") == "dispatched":
                        self._broadcast(
                            "interject_dispatched",
                            {
                                "id": item["id"],
                                "mode": "queue",
                                "sessionId": sid,
                                "preview": item["preview"],
                                "prompt": item["prompt"],
                            },
                        )
                except Exception as exc:
                    self._broadcast("prompt_error", {"sessionId": sid, "error": f"全站排隊派發失敗：{exc}"})
        finally:
            with self.pool_lock:
                self._draining_global = False

    def _resolve_session_title(self, sid: str) -> str:
        if not sid:
            return "未命名對話"
        try:
            if is_local_session_id(sid) and hasattr(self, "local_llm"):
                s = self.local_llm.get_session(sid)
                if isinstance(s, dict) and s.get("title"):
                    return str(s["title"])[:40]
            if is_claude_session_id(sid) and hasattr(self, "claude_code"):
                s = self.claude_code.get_session(sid)
                if isinstance(s, dict) and s.get("title"):
                    return str(s["title"])[:40]
            if hasattr(self, "sessions_store"):
                meta = self.sessions_store.get_meta(sid) if hasattr(self.sessions_store, "get_meta") else None
                if isinstance(meta, dict) and (meta.get("customTitle") or meta.get("title")):
                    return str(meta.get("customTitle") or meta.get("title"))[:40]
        except Exception:
            pass
        return f"對話 {sid[:8]}"

    def mark_session_finished(self, session_id: str) -> None:
        sid = str(session_id or "").strip()
        if not sid:
            return
        now = time.time()
        with self.pool_lock:
            self._recent_finished_sids[sid] = now
            # Prune old finished markers (> 60s)
            cutoff = now - 60.0
            for k in [k for k, ts in self._recent_finished_sids.items() if ts < cutoff]:
                self._recent_finished_sids.pop(k, None)
        self._subagent_scan_cache = (0.0, [])

    def _schedule_subagent_recheck(self) -> None:
        with self.pool_lock:
            t = self._subagent_recheck_timer
            if t is not None and t.is_alive():
                return
            def _recheck() -> None:
                self._subagent_scan_cache = (0.0, [])
                try:
                    self.broadcast_pool_status()
                except Exception:
                    pass
            timer = threading.Timer(12.0, _recheck)
            timer.daemon = True
            self._subagent_recheck_timer = timer
            timer.start()

    def _collect_active_subagents(self, alive: list[AcpWorker], busy_sids: set[str]) -> list[dict[str, Any]]:
        now = time.time()
        cached_at, cached_list = self._subagent_scan_cache
        if (now - cached_at) < 2.0:
            return list(cached_list)

        # Exclude busy sessions, attached main sessions, current session, and sessions that just finished a turn
        excluded_sids: set[str] = set(busy_sids)
        if self.current_session_id:
            excluded_sids.add(self.current_session_id)
        for w in alive:
            if w.session_id:
                excluded_sids.add(w.session_id)
            if w.active_prompt_session_id:
                excluded_sids.add(w.active_prompt_session_id)
        with self.pool_lock:
            for sid, ts in list(self._recent_finished_sids.items()):
                if (now - ts) <= 25.0:
                    excluded_sids.add(sid)
                else:
                    self._recent_finished_sids.pop(sid, None)

        from paths_config import BRAIN_DIR
        brain_root = BRAIN_DIR
        seen: dict[str, dict[str, Any]] = {}

        # 1) Tracked subagents explicitly invoked by attached ACP workers
        for w in alive:
            try:
                subs = w.get_recent_subagents()
            except Exception:
                subs = []
            for s in subs:
                cid = str(s.get("conversationId") or "")
                if not cid:
                    continue
                tlog = brain_root / cid / ".system_generated" / "logs" / "transcript.jsonl"
                is_live = False
                try:
                    if tlog.is_file() and (now - tlog.stat().st_mtime) <= 14.0:
                        is_live = True
                except OSError:
                    pass
                # Also consider live for first 12s right after tool launch before first log flush
                if not is_live and (now - float(s.get("lastSeenAt") or 0)) <= 12.0:
                    is_live = True
                if is_live:
                    psid = str(s.get("parentSessionId") or "")
                    seen[cid] = {
                        "conversationId": cid,
                        "parentSessionId": psid,
                        "parentTitle": self._resolve_session_title(psid) if psid else "",
                        "role": str(s.get("role") or "子代理")[:48],
                        "elapsedSec": max(0, int(round(now - float(s.get("startedAt") or now)))),
                        "source": "tracked",
                    }

        # 2) Active tool calls inside busy workers that are subagent/swarm/workflow tools
        for w in alive:
            with w.dispatch_lock:
                is_busy = bool(w.prompt_busy)
            if not is_busy:
                continue
            try:
                act = w.get_active_activity()
            except Exception:
                continue
            for t in act.get("activeTools") or []:
                if t.get("isSubagent"):
                    key = f"tool:{act.get('sessionId')}:{t.get('title')}"
                    if key not in seen:
                        psid = str(act.get("sessionId") or "")
                        seen[key] = {
                            "conversationId": "",
                            "parentSessionId": psid,
                            "parentTitle": self._resolve_session_title(psid) if psid else "",
                            "role": str(t.get("title") or "子代理工具")[:48],
                            "elapsedSec": int(act.get("elapsedSec") or 0),
                            "source": "active_tool",
                        }

        # 3) Heuristic: recently modified brain transcripts (<= 10s) not in excluded main/finished sessions
        try:
            if brain_root.is_dir():
                for entry in brain_root.iterdir():
                    cid = entry.name
                    if cid in excluded_sids or cid in seen or len(cid) < 16:
                        continue
                    tlog = entry / ".system_generated" / "logs" / "transcript.jsonl"
                    try:
                        st = tlog.stat()
                    except OSError:
                        continue
                    age = now - st.st_mtime
                    if 0 <= age <= 10.0:
                        seen[cid] = {
                            "conversationId": cid,
                            "parentSessionId": "",
                            "parentTitle": "",
                            "role": f"活躍子代理 / 獨立會話 ({cid[:8]})",
                            "elapsedSec": max(0, int(round(age))),
                            "source": "transcript_live",
                        }
        except Exception:
            pass

        result = list(seen.values())
        self._subagent_scan_cache = (now, result)
        if any(r.get("source") in ("transcript_live", "tracked") for r in result):
            self._schedule_subagent_recheck()
        return result

    def get_pool_status(self) -> dict[str, Any]:
        now = time.time()
        alive = self._alive_workers()
        acp_busy_sids: list[str] = []
        acp_runs: list[dict[str, Any]] = []
        attached: dict[str, int] = {}
        queued_counts: dict[str, int] = {}
        for w in alive:
            if w.session_id:
                attached[w.session_id] = w.worker_id
            with w.dispatch_lock:
                is_busy = bool(w.prompt_busy and w.active_prompt_session_id)
                busy_sid = w.active_prompt_session_id if is_busy else None
                if w.interject_queue:
                    qsid = w.active_prompt_session_id or w.session_id or ""
                    if qsid:
                        queued_counts[qsid] = queued_counts.get(qsid, 0) + len(w.interject_queue)
            if is_busy and busy_sid:
                acp_busy_sids.append(busy_sid)
                try:
                    act = w.get_active_activity()
                except Exception:
                    act = {"sessionId": busy_sid, "workerId": w.worker_id, "model": "", "elapsedSec": 0, "activeTools": []}
                act["title"] = self._resolve_session_title(busy_sid)
                acp_runs.append(act)
        with self.pool_lock:
            bg_jobs = list(self.bg_active_jobs.values())
            bg_job_items = [
                {
                    "id": jid,
                    "label": lbl,
                    "elapsedSec": max(0, int(round(now - float(self.bg_active_started.get(jid) or now)))),
                }
                for jid, lbl in self.bg_active_jobs.items()
            ]
            bg_queued = [x["label"] for x in self.bg_wait_queue]
            global_chat_queued = list(self.global_wait_queue)
        for item in global_chat_queued:
            qsid = item.get("sessionId") or ""
            if qsid:
                queued_counts[qsid] = queued_counts.get(qsid, 0) + 1

        local_busy = self.local_llm.get_busy_sessions() if hasattr(self, "local_llm") else []
        claude_busy = self.claude_code.get_busy_sessions() if hasattr(self, "claude_code") else []
        local_bg_calls = self.local_llm.get_active_bg_calls() if hasattr(self, "local_llm") else []
        local_runs: list[dict[str, Any]] = []
        for lsid in local_busy:
            local_runs.append({
                "id": lsid,
                "kind": "chat",
                "label": f"🏠 本地對話 · {self._resolve_session_title(lsid)}",
                "model": "Strata",
                "elapsedSec": 0,
            })
        for call in local_bg_calls:
            local_runs.append({
                "id": call.get("id", ""),
                "kind": "bg",
                "label": call.get("label", "🏠 本地 Strata 背景推論"),
                "model": call.get("model", "Strata"),
                "elapsedSec": int(call.get("elapsedSec") or 0),
            })
        # Also include active local Strata MCP tool calls (e.g. strata_summarize_file / strata_ask)
        seen_mcp_ids: set[str] = set()
        for w in alive:
            with w.dispatch_lock:
                is_busy = bool(w.prompt_busy)
            if not is_busy:
                continue
            try:
                act = w.get_active_activity()
            except Exception:
                continue
            for t in act.get("activeTools") or []:
                if not t.get("isLocalStrataMcp"):
                    continue
                mkey = f"mcp:{act.get('sessionId')}:{t.get('id') or t.get('title')}"
                if mkey in seen_mcp_ids:
                    continue
                seen_mcp_ids.add(mkey)
                t_title = str(t.get("title") or "strata-local")
                local_runs.append({
                    "id": mkey,
                    "kind": "mcp",
                    "label": f"🏠 MCP · {t_title}",
                    "model": "Strata",
                    "elapsedSec": int(t.get("elapsedSec") or 0),
                })

        # Non-AGY background system workers (Radar / Video Prep / Scheduler pre-work)
        system_jobs: list[dict[str, Any]] = []
        try:
            if hasattr(self, "reddit_radar") and getattr(self.reddit_radar, "_running", False):
                r_start = float(getattr(self.reddit_radar, "_running_started_at", 0.0) or now)
                r_stage = str(getattr(self.reddit_radar, "_running_stage", "") or "熱度雷達掃描中")
                system_jobs.append({
                    "id": "radar_scan",
                    "kind": "radar",
                    "label": f"📡 {r_stage}",
                    "elapsedSec": max(0, int(round(now - r_start))),
                })
        except Exception:
            pass
        try:
            if hasattr(self, "video_prep"):
                vp = self.video_prep.get_active_summary()
                act_vp = vp.get("active")
                if isinstance(act_vp, dict):
                    system_jobs.append({
                        "id": str(act_vp.get("jobId") or "vprep"),
                        "kind": "video_prep",
                        "label": f"🎬 影片預處理 · {str(act_vp.get('videoName') or '')[:22]} ({act_vp.get('stageLabel') or '處理中'})",
                        "elapsedSec": int(act_vp.get("elapsedSec") or 0),
                    })
                q_vp = vp.get("queued") or []
                if q_vp:
                    system_jobs.append({
                        "id": "vprep_q",
                        "kind": "video_prep_queue",
                        "label": f"🎬 影片預處理排隊中：{len(q_vp)} 部",
                        "elapsedSec": 0,
                    })
        except Exception:
            pass
        try:
            if hasattr(self, "scheduler"):
                r_ids = list(getattr(self.scheduler, "_running_ids", set()) or [])
                bg_joined = " ".join(bg_jobs)
                for tid in r_ids:
                    t_obj = next((t for t in getattr(self.scheduler, "_tasks", []) if t.get("id") == tid), None)
                    t_name = str((t_obj or {}).get("name") or tid)
                    if t_name and t_name not in bg_joined:
                        system_jobs.append({
                            "id": f"sched_{tid}",
                            "kind": "scheduler",
                            "label": f"⏰ 排程作業中 · {t_name}",
                            "elapsedSec": 0,
                        })
        except Exception:
            pass

        subagent_runs = self._collect_active_subagents(alive, set(acp_busy_sids))

        all_busy_sids = list(acp_busy_sids)
        for lsid in local_busy:
            if lsid not in all_busy_sids:
                all_busy_sids.append(lsid)
        for csid in claude_busy:
            if csid not in all_busy_sids:
                all_busy_sids.append(csid)
        total_agy_busy = len(acp_busy_sids) + len(bg_jobs)
        total_global_queued = len(global_chat_queued) + len(bg_queued)
        claude_runs = [
            {
                "id": csid,
                "kind": "chat",
                "label": f"✦ Claude Code · {self._resolve_session_title(csid)}",
                "model": "Claude",
                "elapsedSec": 0,
            }
            for csid in claude_busy
        ]
        claude_total = len(claude_runs)
        local_total = len(local_runs)
        sys_total = len(system_jobs)
        sub_total = len(subagent_runs)
        return {
            "maxWorkers": self.get_max_workers(),
            "activeWorkers": len(alive),
            "acpBusyCount": len(acp_busy_sids),
            "busyCount": total_agy_busy,
            "busySessions": all_busy_sids,
            "localBusyCount": local_total,
            "bgJobs": bg_jobs,
            "bgJobItems": bg_job_items,
            "bgCount": len(bg_jobs),
            "bgQueuedJobs": bg_queued,
            "globalChatQueued": len(global_chat_queued),
            "globalQueuedCount": total_global_queued,
            "attachedSessions": attached,
            "queuedCounts": queued_counts,
            "acpRuns": acp_runs,
            "subagentRuns": subagent_runs,
            "subagentCount": sub_total,
            "localRuns": local_runs,
            "claudeRuns": claude_runs,
            "claudeBusyCount": claude_total,
            "systemJobs": system_jobs,
            "systemJobCount": sys_total,
            "totalActiveAll": total_agy_busy + sub_total + local_total + claude_total + sys_total,
        }

    def broadcast_pool_status(self) -> None:
        self._broadcast("pool_status", self.get_pool_status())

    def find_worker_by_session(self, session_id: str) -> AcpWorker | None:
        if not session_id:
            return None
        with self.pool_lock:
            for w in self.workers:
                if w.is_alive() and w.session_id == session_id:
                    return w
        return None

    def acquire_worker(
        self,
        session_id: str | None = None,
        *,
        allow_spawn: bool = True,
        allow_steal_idle: bool = True,
    ) -> tuple[AcpWorker | None, bool]:
        """Find bound worker, reuse idle worker, or spawn a fresh worker up to maxConcurrentWorkers."""
        with self.pool_lock:
            self.workers = [
                w for w in self.workers
                if w.is_alive() or getattr(w, "starting", False) or w is self.primary_worker
            ]
            if session_id:
                for w in self.workers:
                    if w.is_alive() and w.session_id == session_id:
                        w.touch()
                        return w, True

            if allow_steal_idle:
                idle_candidates = [w for w in self.workers if w.is_alive() and w.is_idle()]
                if idle_candidates:
                    # Prefer unbound worker first, otherwise least-recently-used idle worker
                    idle_candidates.sort(key=lambda x: (0 if not x.session_id else 1, x.last_used_at))
                    chosen = idle_candidates[0]
                    chosen.touch()
                    return chosen, False

            alive_cnt = sum(1 for w in self.workers if w.is_alive() or getattr(w, "starting", False))
            if not allow_spawn or alive_cnt >= self.get_max_workers():
                return None, False

            new_worker = AcpWorker(next(self.worker_counter), self)
            new_worker.starting = True
            self.workers.append(new_worker)

        try:
            res = new_worker.start()
            if self.init_result is None:
                self.init_result = res
            self._broadcast(
                "acp_log",
                {"stream": "pool", "line": f"已動態啟動併發通道 Worker #{new_worker.worker_id}（目前 {len(self._alive_workers())}/{self.get_max_workers()}）"},
            )
            self.broadcast_pool_status()
            return new_worker, False
        except Exception:
            with self.pool_lock:
                if new_worker in self.workers:
                    self.workers.remove(new_worker)
            new_worker.stop()
            raise

    def _reaper_loop(self) -> None:
        try:
            raw_reap = float(os.environ.get("AGY_WORKER_IDLE_REAP_SEC", "1800"))
            reap_sec = max(600.0, raw_reap) if math.isfinite(raw_reap) else 1800.0
        except (TypeError, ValueError):
            reap_sec = 1800.0
        while not self._reaper_stop.wait(60.0):
            to_stop: list[AcpWorker] = []
            now = time.time()
            active_sid = self.current_session_id
            with self.pool_lock:
                alive = [w for w in self.workers if w.is_alive()]
                if len(alive) > 1:
                    for w in alive:
                        if w is self.primary_worker:
                            continue
                        if active_sid and w.session_id == active_sid:
                            continue
                        if w.has_active_subagents(window_sec=reap_sec):
                            continue
                        if w.is_idle() and (now - w.last_used_at) > reap_sec:
                            to_stop.append(w)
                    for w in to_stop:
                        if w in self.workers:
                            self.workers.remove(w)
            for w in to_stop:
                try:
                    w.stop()
                except Exception:
                    pass
                self._broadcast("acp_log", {"stream": "pool", "line": f"已自動回收閒置併發通道 Worker #{w.worker_id}"})
            if to_stop:
                self.broadcast_pool_status()

    def _load_settings(self) -> dict[str, Any]:
        default = {
            "autoApprove": False,
            "autonomyMode": "confirm",  # off | confirm | auto
            "maxConcurrentWorkers": 3,
            "geminiSoftLimit": 320_000,
            "geminiSwitchWarnTokens": 60_000,
            "claudeAlwaysWarn": True,
            "autoCompactFloor": 220_000,
            "compactCooldownSec": 600,
            "autoCompactOverride": "",  # e.g. "80%", "75%", "400K", or "" (model default)
            "acpSandbox": False,  # AGY CLI v1.6.0+ `--sandbox`
            "acpExtraDirs": [],  # AGY CLI v1.6.0+ repeatable `--add-dir`
        }
        if not self.settings_path.is_file():
            return default
        try:
            raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = dict(default)
                merged["autoApprove"] = bool(raw.get("autoApprove", False))
                mode = str(raw.get("autonomyMode") or "confirm").strip().lower()
                merged["autonomyMode"] = mode if mode in ("off", "confirm", "auto") else "confirm"
                merged["maxConcurrentWorkers"] = max(1, min(4, int(raw.get("maxConcurrentWorkers", 3))))
                merged["geminiSoftLimit"] = max(150_000, min(480_000, int(raw.get("geminiSoftLimit", 320_000))))
                merged["geminiSwitchWarnTokens"] = max(10_000, min(400_000, int(raw.get("geminiSwitchWarnTokens", 60_000))))
                merged["claudeAlwaysWarn"] = bool(raw.get("claudeAlwaysWarn", True))
                merged["autoCompactFloor"] = max(100_000, min(420_000, int(raw.get("autoCompactFloor", 220_000))))
                merged["compactCooldownSec"] = max(60, min(3600, int(raw.get("compactCooldownSec", 600))))
                merged["autoCompactOverride"] = self._sanitize_compact_override(raw.get("autoCompactOverride", ""))
                merged["acpSandbox"] = bool(raw.get("acpSandbox", False))
                merged["acpExtraDirs"] = self._sanitize_extra_dirs(raw.get("acpExtraDirs", []))
                return merged
        except Exception:
            pass
        return default

    def _save_settings_locked(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.settings_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.settings, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.settings_path)

    @staticmethod
    def _sanitize_compact_override(val: Any) -> str:
        s = str(val or "").strip().upper()
        if not s:
            return ""
        if re.match(r"^(?:[3-9]\d%|\d+(?:\.\d+)?[KM]|\d{5,7})$", s):
            return s
        return ""

    @staticmethod
    def _sanitize_extra_dirs(val: Any) -> list[str]:
        items: list[str] = []
        if isinstance(val, str):
            raw_list = [ln for ln in re.split(r"[\r\n]+", val)]
        elif isinstance(val, (list, tuple)):
            raw_list = [str(x or "") for x in val]
        else:
            return []
        seen: set[str] = set()
        for entry in raw_list:
            s = entry.strip().strip("\"'")
            if not s or any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
                continue
            key = s.lower() if os.name == "nt" else s
            if key in seen:
                continue
            seen.add(key)
            items.append(s[:500])
            if len(items) >= 8:
                break
        return items

    def list_shared_skills(self) -> dict[str, Any]:
        """Read-only inventory of cross-tool (~/.agents/skills), personal, and workspace skills."""
        from paths_config import SKILLS_DIR
        home = Path.home()
        shared_dir = home / ".agents" / "skills"
        personal_dir = SKILLS_DIR
        ws_dir = Path(self.default_cwd) / ".agents" / "skills" if self.default_cwd else None

        roots: list[tuple[str, str, Path]] = [
            ("shared", "跨工具共用 (~/.agents/skills)", shared_dir),
            ("personal", "AGY 個人專屬", personal_dir),
        ]
        if ws_dir is not None and ws_dir != shared_dir:
            roots.append(("workspace", "目前工作區", ws_dir))

        items: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        for scope, scope_label, root in roots:
            if not root.is_dir():
                continue
            try:
                children = sorted(root.iterdir(), key=lambda p: p.name.lower())
            except Exception:
                continue
            for sub in children:
                if not sub.is_dir() or sub.name.startswith("."):
                    continue
                skill_md = sub / "SKILL.md"
                if not skill_md.is_file():
                    continue
                name = sub.name
                desc = ""
                try:
                    head = skill_md.read_text(encoding="utf-8", errors="replace")[:1400]
                    m_name = re.search(r"(?m)^name:\s*(.+)$", head)
                    m_desc = re.search(r"(?m)^description:\s*(.+)$", head)
                    if m_name:
                        name = m_name.group(1).strip().strip("\"'")[:48] or name
                    if m_desc:
                        desc = m_desc.group(1).strip().strip("\"'")[:140]
                except Exception:
                    pass
                key = (scope, name.lower())
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                items.append(
                    {
                        "scope": scope,
                        "scopeLabel": scope_label,
                        "name": name,
                        "folder": sub.name,
                        "description": desc,
                        "path": str(skill_md).replace("\\", "/"),
                    }
                )
        return {
            "ok": True,
            "sharedDir": str(shared_dir).replace("\\", "/"),
            "sharedDirExists": shared_dir.is_dir(),
            "skills": items[:60],
        }

    def get_settings(self) -> dict[str, Any]:
        with self.settings_lock:
            return dict(self.settings)

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        turned_on_auto_approve = False
        with self.settings_lock:
            prev_aa = bool(self.settings.get("autoApprove"))
            if "autoApprove" in patch:
                self.settings["autoApprove"] = bool(patch["autoApprove"])
            if "autonomyMode" in patch:
                m = str(patch["autonomyMode"] or "").strip().lower()
                if m in ("off", "confirm", "auto"):
                    self.settings["autonomyMode"] = m
            if "maxConcurrentWorkers" in patch:
                self.settings["maxConcurrentWorkers"] = max(1, min(4, int(patch["maxConcurrentWorkers"])))
            if "geminiSoftLimit" in patch:
                self.settings["geminiSoftLimit"] = max(150_000, min(500_000, int(patch["geminiSoftLimit"])))
            if "geminiSwitchWarnTokens" in patch:
                self.settings["geminiSwitchWarnTokens"] = max(10_000, min(450_000, int(patch["geminiSwitchWarnTokens"])))
            if "claudeAlwaysWarn" in patch:
                self.settings["claudeAlwaysWarn"] = bool(patch["claudeAlwaysWarn"])
            if "autoCompactFloor" in patch:
                self.settings["autoCompactFloor"] = max(100_000, min(450_000, int(patch["autoCompactFloor"])))
            if "autoCompactOverride" in patch:
                self.settings["autoCompactOverride"] = self._sanitize_compact_override(patch["autoCompactOverride"])
            if "acpSandbox" in patch:
                self.settings["acpSandbox"] = bool(patch["acpSandbox"])
            if "acpExtraDirs" in patch:
                self.settings["acpExtraDirs"] = self._sanitize_extra_dirs(patch["acpExtraDirs"])
            self._save_settings_locked()
            snap = dict(self.settings)
            turned_on_auto_approve = (not prev_aa) and snap["autoApprove"]
        self._broadcast("settings_update", snap)
        if "maxConcurrentWorkers" in patch:
            with self.slot_cond:
                self.slot_cond.notify_all()
            self.broadcast_pool_status()
            self.schedule_drain_global_queue()
        if turned_on_auto_approve:
            self.auto_approve_all_pending()
        return {"ok": True, "settings": snap}

    @staticmethod
    def _pick_allow_option(options: list[dict[str, Any]] | None) -> dict[str, Any] | None:
        opts = options or []
        for pref in ("allow_once", "allow_always", "allow"):
            for op in opts:
                if str(op.get("kind") or "").lower() == pref:
                    return op
        for op in opts:
            if str(op.get("kind") or "").lower().startswith("allow"):
                return op
        return None

    def record_auto_approve(
        self,
        session_id: str,
        perm_id: str,
        title: str,
        raw_input: Any,
        option_name: str,
        tool_call_id: str = "",
    ) -> dict[str, Any]:
        """Persist auto-approve audit event to disk (capped at 500 lines) & return payload."""
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        at_local = time.strftime("%H:%M:%S")
        entry = {
            "sessionId": session_id or self.current_session_id or "",
            "permId": perm_id,
            "toolCallId": str(tool_call_id or ""),
            "title": str(title or "工具執行")[:400],
            "rawInput": raw_input,
            "optionName": str(option_name or "allow"),
            "at": at_local,
            "createdAt": now_iso,
        }
        try:
            with self.auto_approve_log_lock:
                self.data_dir.mkdir(parents=True, exist_ok=True)
                lines: list[str] = []
                if self.auto_approve_log_path.is_file():
                    lines = self.auto_approve_log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                lines.append(json.dumps(entry, ensure_ascii=False))
                if len(lines) > 500:
                    lines = lines[-500:]
                tmp = self.auto_approve_log_path.with_suffix(".tmp")
                tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                tmp.replace(self.auto_approve_log_path)
        except Exception:
            pass
        return entry

    def get_auto_approve_logs(self, session_id: str = "") -> list[dict[str, Any]]:
        if not self.auto_approve_log_path.is_file():
            return []
        out: list[dict[str, Any]] = []
        try:
            with self.auto_approve_log_lock:
                raw_lines = self.auto_approve_log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            for ln in raw_lines:
                if not ln.strip():
                    continue
                try:
                    obj = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                if session_id and obj.get("sessionId") != session_id:
                    continue
                out.append(obj)
        except Exception:
            pass
        return out

    def auto_approve_all_pending(self) -> int:
        with self.perm_lock:
            entries = list(self.pending_perms.items())
        approved = 0
        for perm_id, entry in entries:
            opt = self._pick_allow_option(entry.get("options"))
            if not opt:
                continue
            if self.resolve_permission(perm_id, opt.get("optionId")):
                approved += 1
                tc = entry.get("toolCall") or {}
                sid = str(entry.get("sessionId") or self.current_session_id or "")
                rec = self.record_auto_approve(
                    sid,
                    perm_id,
                    tc.get("title") or "工具執行",
                    tc.get("rawInput"),
                    opt.get("name") or opt.get("optionId") or "allow",
                    tool_call_id=str(tc.get("toolCallId") or ""),
                )
                self._broadcast("permission_auto_approved", rec)
        return approved

    def restore_session_prefs(
        self,
        session_id: str,
        config_options: list[dict[str, Any]] | None,
        worker: AcpWorker | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Restore per-session model / thought_level / mode from sessions_meta -> cats.json -> transcript."""
        w = worker or self.find_worker_by_session(session_id) or self.primary_worker
        opts = list(config_options or (w.last_config_options if w else self.last_config_options) or [])
        if not session_id or not opts or w is None:
            return opts, {}
        prefs = self.sessions_store.get_session_prefs(session_id)
        desired: dict[str, str] = {}
        for k in ("model", "thought_level", "mode"):
            if prefs.get(k):
                desired[k] = str(prefs[k])
        if "model" not in desired:
            # Check if this is one of the 4 cat diary rooms
            for room in self.personas.get_cat_rooms():
                if room.get("sessionId") == session_id and room.get("model"):
                    m_id, th = normalize_acp_model_id(str(room["model"]))
                    if m_id:
                        desired["model"] = m_id
                    if th and "thought_level" not in desired:
                        desired["thought_level"] = th
                    break
        if "model" not in desired:
            m_id, th = self.sessions_store.peek_last_model(session_id)
            if m_id:
                desired["model"] = m_id
            if th and "thought_level" not in desired:
                desired["thought_level"] = th

        restored: dict[str, str] = {}
        for cid in ("model", "thought_level", "mode"):
            target = desired.get(cid)
            if not target:
                continue
            opt = next((o for o in opts if o.get("id") == cid), None)
            if not opt:
                continue
            valid_vals = {str(v.get("value") or "") for v in (opt.get("options") or [])}
            if target not in valid_vals or str(opt.get("currentValue") or "") == target:
                continue
            try:
                r = w.rpc(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": cid, "value": target},
                    timeout=12.0,
                )
                if r.get("configOptions"):
                    opts = r["configOptions"]
                    w.last_config_options = opts
                    if session_id == self.current_session_id:
                        self.last_config_options = opts
                restored[cid] = target
            except Exception:
                pass
        return opts, restored

    def _valid_model_ids(self) -> set[str]:
        for opt in self.last_config_options or []:
            if opt.get("id") == "model":
                return {str(v.get("value") or "") for v in (opt.get("options") or []) if v.get("value")}
        return set()

    def _parse_action_directive(self, text: str) -> dict[str, Any] | None:
        if not text or "[[AGY_ACTION:" not in text:
            return None
        matches = list(AGY_ACTION_RE.finditer(text))
        if not matches:
            return None
        m = matches[-1]
        kind = m.group(1).strip().lower()
        rest = m.group(2) or ""
        kv: dict[str, str] = {}
        for pm in re.finditer(r'([a-zA-Z_]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s\]]+))', rest):
            kv[pm.group(1).lower()] = pm.group(2) if pm.group(2) is not None else (pm.group(3) if pm.group(3) is not None else pm.group(4))
        if kind not in ("compact", "handoff"):
            return None
        return {
            "action": kind,
            "model": kv.get("model", "").strip(),
            "thoughtLevel": kv.get("thought", kv.get("thought_level", "")).strip(),
            "compact": kv.get("compact", "true" if kind == "compact" else "auto").strip().lower(),
            "reason": kv.get("reason", "").strip()[:180],
            "task": kv.get("task", "").strip()[:300],
        }

    def _evaluate_cat_autonomy_after_turn(self, session_id: str, turn_text: str, worker: AcpWorker | None = None) -> None:
        settings = self.get_settings()
        amode = settings.get("autonomyMode", "confirm")
        if amode == "off":
            return
        w = worker or self.find_worker_by_session(session_id)
        if w is None or w.auto_handoff_used_this_turn:
            return

        directive = self._parse_action_directive(turn_text)
        ctx = {}
        try:
            ctx = self.telemetry.get_context(session_id)
        except Exception:
            ctx = {}
        cur_tokens = int(ctx.get("totalContextTokens") or 0)
        compacted_pending = bool(ctx.get("compactedPending"))
        cur_model = w.get_active_model_str() or self._get_active_model_str()
        soft_limit = int(settings.get("geminiSoftLimit") or 380_000)
        floor_tokens = int(settings.get("autoCompactFloor") or 300_000)
        cooldown_sec = int(settings.get("compactCooldownSec") or 600)
        now = time.time()
        last_cmp = self.last_auto_compact_at.get(session_id, 0.0)
        in_cooldown = (now - last_cmp) < cooldown_sec

        # Auto 380K soft-limit safety net (512K real Antigravity ceiling) when unattended
        if directive is None and amode == "auto" and not compacted_pending and not in_cooldown:
            if not is_200k_model(cur_model) and cur_tokens >= soft_limit:
                directive = {
                    "action": "compact",
                    "model": "",
                    "thoughtLevel": "",
                    "compact": "true",
                    "reason": f"上下文已達 {cur_tokens // 1000}K（超過 {soft_limit // 1000}K 自律線），自動瘦身整理",
                    "task": "",
                }

        if directive is None:
            return

        action = directive["action"]
        target_model = directive.get("model") or ""
        valid_models = w.valid_model_ids() or self._valid_model_ids()
        if action == "handoff":
            if not target_model or (valid_models and target_model not in valid_models):
                return
            is_switching = target_model != cur_model
            need_compact = False
            if is_switching and is_200k_model(target_model):
                need_compact = (not compacted_pending) and (cur_tokens > 25_000)
            elif is_switching:
                need_compact = (not compacted_pending) and (
                    directive["compact"] == "true" or cur_tokens >= int(settings.get("geminiSwitchWarnTokens") or 80_000)
                )
            else:
                need_compact = (directive["compact"] == "true") and (cur_tokens >= floor_tokens) and (not in_cooldown)
        else:
            if compacted_pending or in_cooldown or cur_tokens < floor_tokens:
                self._broadcast(
                    "handoff_status",
                    {
                        "status": "blocked",
                        "message": f"🛡️ 護欄已攔截自主壓縮（目前 {cur_tokens // 1000}K，低於 {floor_tokens // 1000}K 底線或冷卻中）",
                    },
                )
                return
            need_compact = True

        proposal = {
            "id": f"hp_{next(self.proposal_counter)}",
            "sessionId": session_id,
            "action": action,
            "fromModel": cur_model,
            "targetModel": target_model,
            "thoughtLevel": directive.get("thoughtLevel") or "",
            "needCompact": need_compact,
            "hard200k": bool(target_model and is_200k_model(target_model)),
            "currentTokens": cur_tokens,
            "reason": directive.get("reason") or ("壓縮記憶" if action == "compact" else f"交班給 {target_model}"),
            "task": directive.get("task") or "",
            "createdAt": time.strftime("%H:%M:%S"),
        }

        if amode == "confirm":
            with self.handoff_lock:
                self.pending_proposals[proposal["id"]] = proposal
            self._broadcast("handoff_proposal", proposal)
            return

        w.auto_handoff_used_this_turn = True
        threading.Thread(
            target=self.execute_handoff,
            kwargs={
                "session_id": session_id,
                "target_model": target_model,
                "thought_level": proposal["thoughtLevel"],
                "compact_first": need_compact,
                "task_prompt": proposal["task"],
                "reason": proposal["reason"],
                "by_cat": True,
            },
            daemon=True,
        ).start()

    def _compact_session_if_idle_worker(self, session_id: str, model_to_use: str = "") -> dict[str, Any] | None:
        """If an idle ACP worker currently owns `session_id`, run `/compact` over ACP; else return None for CLI fallback."""
        sid = str(session_id or "").strip()
        if not sid:
            return None
        w = self.find_worker_by_session(sid)
        if w is None or w.prompt_busy:
            return None
        try:
            w._internal_turn = True
            with w.dispatch_lock:
                if w.prompt_busy:
                    return None
                w.prompt_busy = True
                w.active_prompt_session_id = sid
                w.active_prompt_cancelled = False
            self.broadcast_pool_status()
            res_cmp = w.rpc(
                "session/prompt",
                {"sessionId": sid, "prompt": [{"type": "text", "text": "/compact"}]},
                timeout=180.0,
            )
            self.last_auto_compact_at[sid] = time.time()
            self._broadcast("prompt_done", {"sessionId": sid, "result": res_cmp, "interrupted": False})
            return {"ok": True, "via": "acp", "result": res_cmp}
        except Exception as exc:
            return {"ok": False, "via": "acp", "error": str(exc)}
        finally:
            with w.dispatch_lock:
                w.prompt_busy = False
                w.active_prompt_session_id = None
                w.active_prompt_cancelled = False
            w._internal_turn = False
            self.broadcast_pool_status()
            try:
                self._refresh_telemetry(sid)
            except Exception:
                pass

    def execute_handoff(
        self,
        session_id: str,
        target_model: str = "",
        thought_level: str = "",
        compact_first: bool = False,
        task_prompt: str = "",
        reason: str = "",
        by_cat: bool = False,
        proposal_id: str = "",
    ) -> dict[str, Any]:
        """Run optional /compact FIRST (synchronously), then switch model via ACP, then optional wake-up."""
        if proposal_id:
            with self.handoff_lock:
                self.pending_proposals.pop(proposal_id, None)
            self._broadcast("handoff_resolved", {"id": proposal_id})

        if not session_id:
            return {"ok": False, "error": "No active session"}

        w = self.find_worker_by_session(session_id)
        if w is None:
            return {"ok": False, "error": "找不到此對話所屬的活躍通道，請先點選進入該對話"}

        if by_cat and target_model and is_200k_model(target_model):
            try:
                ctx = self.telemetry.get_context(session_id)
                if not ctx.get("compactedPending") and int(ctx.get("totalContextTokens") or 0) > 25_000:
                    compact_first = True
            except Exception:
                compact_first = True

        deadline = time.time() + 10.0
        while w.prompt_busy and time.time() < deadline:
            time.sleep(0.2)
        if w.prompt_busy:
            msg = "目前對話仍在執行中，無法同時執行壓縮／切換"
            self._broadcast("handoff_status", {"status": "error", "message": msg})
            return {"ok": False, "error": msg}

        if compact_first:
            self._broadcast(
                "handoff_status",
                {"status": "compacting", "message": f"🗜️ 正在先執行 /compact…{('（' + reason + '）') if reason else ''}"},
            )
            try:
                w._internal_turn = True
                with w.dispatch_lock:
                    w.prompt_busy = True
                    w.active_prompt_session_id = session_id
                    w.active_prompt_cancelled = False
                self.broadcast_pool_status()
                res_cmp = w.rpc(
                    "session/prompt",
                    {"sessionId": session_id, "prompt": [{"type": "text", "text": "/compact"}]},
                    timeout=180.0,
                )
                self.last_auto_compact_at[session_id] = time.time()
                try:
                    self.personas.mark_diary_needs_recall_by_session(session_id, source="button_compact")
                except Exception:
                    pass
                self._broadcast("prompt_done", {"sessionId": session_id, "result": res_cmp, "interrupted": False})
            except Exception as exc:
                self._broadcast("handoff_status", {"status": "error", "message": f"/compact 失敗，已中止切換：{exc}"})
                return {"ok": False, "error": str(exc)}
            finally:
                with w.dispatch_lock:
                    w.prompt_busy = False
                    w.active_prompt_session_id = None
                    w.active_prompt_cancelled = False
                w._internal_turn = False
                self.broadcast_pool_status()
                self._refresh_telemetry(session_id)

        updated_opts = w.last_config_options
        if target_model:
            try:
                r = w.rpc(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": "model", "value": target_model},
                    timeout=15.0,
                )
                if r.get("configOptions"):
                    updated_opts = r["configOptions"]
                    w.last_config_options = updated_opts
                    if session_id == self.current_session_id:
                        self.last_config_options = updated_opts
                self.sessions_store.set_session_pref(session_id, "model", target_model)
            except Exception as exc:
                self._broadcast("handoff_status", {"status": "error", "message": f"切換模型失敗：{exc}"})
                return {"ok": False, "error": str(exc)}

        if thought_level:
            try:
                r2 = w.rpc(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": "thought_level", "value": thought_level},
                    timeout=15.0,
                )
                if r2.get("configOptions"):
                    updated_opts = r2["configOptions"]
                    w.last_config_options = updated_opts
                    if session_id == self.current_session_id:
                        self.last_config_options = updated_opts
                self.sessions_store.set_session_pref(session_id, "thought_level", thought_level)
            except Exception:
                pass

        done_msg = (
            f"✅ 已完成 /compact 並切換至 {target_model}"
            if (compact_first and target_model)
            else (f"✅ 已切換至 {target_model}" if target_model else "✅ 已完成 /compact 壓縮")
        )
        self._broadcast("handoff_status", {"status": "done", "message": done_msg, "configOptions": updated_opts})

        if task_prompt and target_model:
            w.submit_prompt(
                session_id,
                [{"type": "text", "text": f"（交班接力通知：{task_prompt}）"}],
                mode="queue",
                inject_memory=False,
                is_user_turn=False,
            )

        return {"ok": True, "configOptions": updated_opts, "message": done_msg}

    def validate_workspace_cwd(self, raw_cwd: str) -> str:
        """Ensure an API-supplied `cwd` stays strictly within `self.default_cwd`."""
        base_ws = Path(self.default_cwd).resolve()
        s = str(raw_cwd or "").strip()
        if not s:
            return str(base_ws)
        if "\x00" in s or s.startswith(("\\\\", "//", "\\\\?\\", "\\\\.\\")):
            raise PermissionError("無效或不允許的工作目錄路徑")
        cand = Path(s).resolve()
        if cand != base_ws and base_ws not in cand.parents:
            raise PermissionError("拒絕存取目前工作區以外的目錄")
        if not cand.is_dir():
            raise ValueError("指定的工作目錄不存在")
        return str(cand)

    def resolve_safe_preview_path(self, raw_path: str) -> tuple[Path, int | None, int | None]:
        """Validate a local file path for read-only in-app preview (workspace + brain artifacts only)."""
        s = (raw_path or "").strip()
        is_file_uri = False
        if s.lower().startswith("file:///"):
            s = s[8:]
            is_file_uri = True
        elif s.lower().startswith("file://"):
            s = s[7:]
            is_file_uri = True
        start_line: int | None = None
        end_line: int | None = None
        lm = LINE_RANGE_RE.search(s)
        if lm:
            start_line = int(lm.group(1))
            end_line = int(lm.group(2)) if lm.group(2) else start_line
            s = s[: lm.start()]
        if "#" in s:
            s = s.split("#", 1)[0]
        if is_file_uri:
            from urllib.parse import unquote
            s = unquote(s)
        if os.name == "nt" and len(s) >= 3 and s[0] == "/" and s[2] == ":":
            s = s[1:]
        if not s:
            raise ValueError("Empty path")
        if "\x00" in s or s.startswith(("\\\\", "//", "\\\\?\\", "\\\\.\\")):
            raise PermissionError("拒絕預覽 UNC 網路路徑或非法路徑")
        target = Path(s).resolve()
        if any(p.lower() == ".git" for p in target.parts):
            raise PermissionError("拒絕預覽 .git 內部儲存庫檔案")
        data_root = self.data_dir.resolve()
        if target == data_root or data_root in target.parents:
            safe_data_subdirs = (
                (data_root / "uploads").resolve(),
                (data_root / "pinned").resolve(),
            )
            if not any(target == sub or sub in target.parents for sub in safe_data_subdirs):
                raise PermissionError("拒絕預覽內部資料與對話紀錄檔案")
        low_str = str(target).lower()
        low_name = target.name.lower()
        for bad in FORBIDDEN_PREVIEW_PATTERNS:
            if bad in low_name or (bad == ".env" and ".env" in low_str):
                raise PermissionError("拒絕預覽受保護或敏感檔案")
        allowed_roots = [
            Path(self.default_cwd).resolve(),
            BRAIN_ROOT.resolve(),
            (self.data_dir / "uploads").resolve(),
        ]
        if not any(target == root or root in target.parents for root in allowed_roots):
            raise PermissionError("僅允許預覽目前工作區與 AGY Artifacts 目錄內的檔案")
        if not target.is_file():
            raise FileNotFoundError("找不到指定檔案")
        return target, start_line, end_line

    def _sanitize_upload_dest(self, session_id: str, filename: str, *, create_dir: bool = False) -> tuple[str, Path]:
        safe_sid = re.sub(r"[^a-zA-Z0-9_-]", "", str(session_id or ""))[:64] or "shared"
        raw_name = Path(str(filename or "attachment.bin")).name
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw_name).strip(". ")
        if not safe_name:
            safe_name = "attachment.bin"
        if len(safe_name) > 120:
            stem = Path(safe_name).stem[:90]
            suf = Path(safe_name).suffix[:24]
            safe_name = f"{stem}{suf}"
        up_dir = (self.data_dir / "uploads" / safe_sid).resolve()
        if create_dir:
            up_dir.mkdir(parents=True, exist_ok=True)
        stamp = int(time.time() * 1000)
        dest = (up_dir / f"{stamp}_{safe_name}").resolve()
        if up_dir not in dest.parents:
            raise PermissionError("Invalid upload destination")
        return safe_name, dest

    def _find_ffmpeg_tool(self, tool: str = "ffprobe") -> str:
        """Locate portable or system `ffprobe`/`ffmpeg` with zero hardcoded usernames."""
        extra = [getattr(self, "default_cwd", "") or ""]
        return media_prep.find_ffmpeg_tool(tool, extra_roots=[r for r in extra if r])

    def _find_ffprobe(self) -> str:
        return self._find_ffmpeg_tool("ffprobe")

    def _find_ffmpeg(self) -> str:
        return self._find_ffmpeg_tool("ffmpeg")

    @staticmethod
    def _probe_image_dims(path: Path) -> tuple[int, int]:
        return media_prep.probe_image_dims(path)

    def probe_uploaded_file(self, dest: Path, mime_type: str = "") -> dict[str, Any]:
        extra = [getattr(self, "default_cwd", "") or ""]
        info = media_prep.probe_file(dest, mime_type=mime_type, extra_roots=[r for r in extra if r])
        info.setdefault("mimeType", str(mime_type or "application/octet-stream").lower())
        return info

    def _resolve_blob_dest(self, safe_name: str, digest16: str) -> Path:
        blobs_dir = (self.data_dir / "uploads" / "_blobs").resolve()
        blobs_dir.mkdir(parents=True, exist_ok=True)
        raw_suf = Path(safe_name).suffix.lower()
        safe_suf = re.sub(r"[^a-z0-9.]", "", raw_suf)[:16]
        if safe_suf and not safe_suf.startswith("."):
            safe_suf = "." + safe_suf
        dest = (blobs_dir / f"{digest16}{safe_suf}").resolve()
        if blobs_dir not in dest.parents:
            raise PermissionError("Invalid blob destination")
        return dest

    def _check_blobs_quota_locked(self, incoming_bytes: int) -> None:
        blobs_dir = (self.data_dir / "uploads" / "_blobs").resolve()
        if not blobs_dir.is_dir():
            return
        total = 0
        try:
            for fp in blobs_dir.iterdir():
                if fp.is_symlink() or not fp.is_file():
                    continue
                with contextlib.suppress(OSError):
                    total += fp.stat().st_size
        except OSError:
            return
        if total + incoming_bytes > MAX_BLOBS_DISK_BYTES:
            raise ValueError(f"上傳暫存庫容量已達 {MAX_BLOBS_DISK_BYTES // (1024 * 1024 * 1024)} GB 上限，請先清理舊附件後再試")

    @staticmethod
    def _commit_blob_tmp_locked(tmp_path: Path, dest: Path, expected_size: int) -> bool:
        """Atomically move `tmp_path` into `dest` with Windows PermissionError dedup retry. Returns `dedup`."""
        if dest.is_file() and dest.stat().st_size == expected_size:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            return True
        last_exc: OSError | None = None
        for attempt in range(6):
            try:
                tmp_path.replace(dest)
                return False
            except PermissionError as exc:
                if dest.is_file() and dest.stat().st_size == expected_size:
                    with contextlib.suppress(OSError):
                        tmp_path.unlink(missing_ok=True)
                    return True
                last_exc = exc
                time.sleep(0.025 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
        return False

    def save_uploaded_file(
        self,
        session_id: str,
        filename: str,
        data_b64: str,
        mime_type: str = "",
    ) -> dict[str, Any]:
        max_bytes = 20 * 1024 * 1024
        b64_str = str(data_b64 or "")
        if len(b64_str) > (max_bytes * 4 // 3 + 128):
            raise ValueError("JSON 上傳超過 20MB 上限（請改走串流上傳）")
        raw = base64.b64decode(b64_str, validate=False)
        if len(raw) > max_bytes:
            raise ValueError("JSON 上傳超過 20MB 上限（請改走串流上傳）")
        safe_name, _ = self._sanitize_upload_dest(session_id, filename, create_dir=False)
        digest16 = hashlib.sha256(raw).hexdigest()[:16]
        with self._upload_lock:
            dest = self._resolve_blob_dest(safe_name, digest16)
            dedup = dest.is_file() and dest.stat().st_size == len(raw)
            if not dedup:
                self._check_blobs_quota_locked(len(raw))
                tmp_p = dest.with_suffix(dest.suffix + f".tmp_{int(time.time() * 1000)}_{secrets.token_hex(3)}")
                try:
                    tmp_p.write_bytes(raw)
                    dedup = self._commit_blob_tmp_locked(tmp_p, dest, len(raw))
                finally:
                    with contextlib.suppress(Exception):
                        if tmp_p.exists():
                            tmp_p.unlink()
        probe = self.probe_uploaded_file(dest, mime_type)
        return {
            "ok": True,
            "name": safe_name,
            "path": str(dest).replace("\\", "/"),
            "size": len(raw),
            "sha256": digest16,
            "deduplicated": dedup,
            "mimeType": str(mime_type or "application/octet-stream"),
            "probe": probe,
        }

    def save_uploaded_stream(
        self,
        session_id: str,
        filename: str,
        rfile: Any,
        content_length: int,
        mime_type: str = "",
        max_bytes: int = MAX_RAW_UPLOAD_BYTES,
    ) -> dict[str, Any]:
        if content_length < 0 or content_length > max_bytes:
            raise ValueError(f"檔案大小超過 {max_bytes // (1024 * 1024)} MB 上限")
        safe_name, _ = self._sanitize_upload_dest(session_id, filename, create_dir=False)
        blobs_dir = (self.data_dir / "uploads" / "_blobs").resolve()
        blobs_dir.mkdir(parents=True, exist_ok=True)
        with self._upload_lock:
            self._check_blobs_quota_locked(content_length)
        tmp_dest = (blobs_dir / f".upload_{int(time.time() * 1000)}_{secrets.token_hex(4)}.part").resolve()
        written = 0
        remaining = content_length
        hasher = hashlib.sha256()
        try:
            with tmp_dest.open("wb") as f:
                while remaining > 0:
                    chunk = rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_bytes:
                        raise ValueError(f"檔案大小超過 {max_bytes // (1024 * 1024)} MB 上限")
                    hasher.update(chunk)
                    f.write(chunk)
                    remaining -= len(chunk)
            digest16 = hasher.hexdigest()[:16]
            with self._upload_lock:
                dest = self._resolve_blob_dest(safe_name, digest16)
                dedup = self._commit_blob_tmp_locked(tmp_dest, dest, written)
        except Exception:
            with contextlib.suppress(Exception):
                tmp_dest.unlink(missing_ok=True)
            raise
        probe = self.probe_uploaded_file(dest, mime_type)
        return {
            "ok": True,
            "name": safe_name,
            "path": str(dest).replace("\\", "/"),
            "size": written,
            "sha256": digest16,
            "deduplicated": dedup,
            "mimeType": str(mime_type or "application/octet-stream"),
            "probe": probe,
        }

    def _is_session_busy(self, session_id: str) -> bool:
        if is_local_session_id(session_id) and hasattr(self, "local_llm"):
            return self.local_llm.is_busy(session_id)
        if is_claude_session_id(session_id) and hasattr(self, "claude_code"):
            return self.claude_code.is_busy(session_id)
        for w in self._alive_workers():
            with w.dispatch_lock:
                if w.prompt_busy and w.active_prompt_session_id == session_id:
                    return True
        return False

    def _get_active_model_str(self) -> str:
        if self.current_session_id:
            w = self.find_worker_by_session(self.current_session_id)
            if w:
                m = w.get_active_model_str()
                if m:
                    return m
        for opt in self.last_config_options or []:
            if opt.get("id") == "model":
                return str(opt.get("currentValue") or "")
        return ""

    def get_active_model_families(self) -> set[str]:
        from cache_ttl import normalize_model_family
        fams: set[str] = set()
        for opt in self.last_config_options or []:
            if opt.get("id") != "model":
                continue
            for item in opt.get("options") or []:
                val = str(item.get("value") or "") if isinstance(item, dict) else str(item or "")
                fam, _ = normalize_model_family(val)
                if fam:
                    fams.add(fam)
        return fams

    def _find_agy(self) -> str:
        for name in ("agy.exe", "agy"):
            found = shutil.which(name)
            if found:
                return found
        return "agy"

    @staticmethod
    def _popen_kwargs() -> dict[str, Any]:
        if os.name == "nt":
            return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        return {}

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[str] | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def start(self) -> dict[str, Any]:
        with self.lifecycle_lock:
            self.stop()
            w = AcpWorker(next(self.worker_counter), self)
            with self.pool_lock:
                self.workers = [w]
                self.primary_worker = w
            res = w.start()
            self.init_result = res
            self._reaper_stop.clear()
            if self._reaper_thread is None or not self._reaper_thread.is_alive():
                self._reaper_thread = threading.Thread(target=self._reaper_loop, daemon=True)
                self._reaper_thread.start()
            self._broadcast("bridge_status", {"status": "ready", "agentInfo": res.get("agentInfo")})
            self.broadcast_pool_status()
            return res

    def stop(self) -> None:
        if hasattr(self, "claude_code"):
            self.claude_code.stop()
        with self.lifecycle_lock:
            self._reaper_stop.set()
            with self.pool_lock:
                workers = list(self.workers)
                self.workers = []
                self.primary_worker = None
            for w in workers:
                try:
                    w.stop()
                except Exception:
                    pass
        with self.perm_lock:
            self.pending_perms.clear()

    def subscribe(self) -> queue.Queue[str | None]:
        q: queue.Queue[str | None] = queue.Queue(maxsize=4000)
        with self.sub_lock:
            if len(self.subscribers) >= MAX_SSE_SUBSCRIBERS:
                raise RuntimeError(f"SSE 訂閱連線數已達上限 ({MAX_SSE_SUBSCRIBERS})")
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str | None]) -> None:
        with self.sub_lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def _broadcast(self, event_type: str, payload: Any) -> None:
        msg = json.dumps({"type": event_type, "payload": payload}, ensure_ascii=False)
        with self.sub_lock:
            dead: list[queue.Queue[str | None]] = []
            for q in self.subscribers:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    # Drop oldest queued event to keep live browser SSE alive during concurrent bursts
                    try:
                        q.get_nowait()
                        q.put_nowait(msg)
                    except (queue.Empty, queue.Full):
                        dead.append(q)
            for q in dead:
                self.subscribers.remove(q)
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass
        if event_type in ("dream_phase", "schedule_update") and hasattr(self, "pool_lock"):
            try:
                pmsg = json.dumps({"type": "pool_status", "payload": self.get_pool_status()}, ensure_ascii=False)
                with self.sub_lock:
                    for q in list(self.subscribers):
                        try:
                            q.put_nowait(pmsg)
                        except queue.Full:
                            pass
            except Exception:
                pass

    def rpc(self, method: str, params: dict[str, Any], timeout: float | None = 30.0) -> dict[str, Any]:
        sid = str(params.get("sessionId") or "")
        w = self.find_worker_by_session(sid) if sid else None
        if w is None:
            idle = [x for x in self._alive_workers() if x.is_idle()]
            w = idle[0] if idle else self.primary_worker
        if w is None or not w.is_alive():
            raise RuntimeError("No active ACP worker available")
        return w.rpc(method, params, timeout=timeout)

    def notify(self, method: str, params: dict[str, Any]) -> None:
        sid = str(params.get("sessionId") or "")
        w = self.find_worker_by_session(sid) if sid else self.primary_worker
        if w is None or not w.is_alive():
            raise RuntimeError("No active ACP worker available")
        w.notify(method, params)

    def _on_worker_permission_request(self, worker: AcpWorker, rpc_id: Any, params: dict[str, Any]) -> None:
        perm_key = f"w{worker.worker_id}:{rpc_id}"
        sid = str(params.get("sessionId") or worker.session_id or self.current_session_id or "")
        perm_payload = {"permId": perm_key, "workerId": worker.worker_id, **params}
        if sid and not perm_payload.get("sessionId"):
            perm_payload["sessionId"] = sid
        if self.get_settings().get("autoApprove"):
            opt = self._pick_allow_option(params.get("options"))
            if opt:
                worker._send_raw(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {"outcome": {"outcome": "selected", "optionId": opt.get("optionId")}},
                    }
                )
                tc = params.get("toolCall") or {}
                tc_id = str(tc.get("toolCallId") or "")
                rec = self.record_auto_approve(
                    sid,
                    perm_key,
                    tc.get("title") or "工具執行",
                    tc.get("rawInput"),
                    opt.get("name") or opt.get("optionId") or "allow",
                    tool_call_id=tc_id,
                )
                if tc_id:
                    with worker.live_lock:
                        if worker.live_turn and tc_id in worker.live_turn["tools"]:
                            worker.live_turn["tools"][tc_id]["autoApproved"] = True
                            worker.live_turn["tools"][tc_id]["autoApproveAt"] = rec["at"]
                self._broadcast("permission_auto_approved", rec)
                return
        with self.perm_lock:
            self.pending_perms[perm_key] = {"rpc_id": rpc_id, "worker": worker, **perm_payload}
        self._broadcast("permission_request", perm_payload)

    def list_pending_permissions(self) -> list[dict[str, Any]]:
        with self.perm_lock:
            return [
                {k: v for k, v in item.items() if k not in ("rpc_id", "worker")}
                for item in self.pending_perms.values()
            ]

    def resolve_permission(self, perm_id: str, option_id: str | None) -> bool:
        with self.perm_lock:
            entry = self.pending_perms.pop(perm_id, None)
        if entry is None:
            return False
        worker: AcpWorker | None = entry.get("worker")
        rpc_id = entry["rpc_id"]
        if option_id:
            result: dict[str, Any] = {"outcome": {"outcome": "selected", "optionId": option_id}}
        else:
            result = {"outcome": {"outcome": "cancelled"}}
        if worker and worker.is_alive():
            worker._send_raw({"jsonrpc": "2.0", "id": rpc_id, "result": result})
        self._broadcast("permission_resolved", {"permId": perm_id})
        return True

    def _clear_worker_permissions(self, worker_id: int) -> None:
        removed: list[str] = []
        with self.perm_lock:
            for pid, entry in list(self.pending_perms.items()):
                if entry.get("workerId") == worker_id:
                    self.pending_perms.pop(pid, None)
                    removed.append(pid)
        for pid in removed:
            self._broadcast("permission_resolved", {"permId": pid})

    def cancel_worker_permissions(self, worker_id: int) -> int:
        entries: list[tuple[str, dict[str, Any]]] = []
        with self.perm_lock:
            for pid, entry in list(self.pending_perms.items()):
                if entry.get("workerId") == worker_id:
                    entries.append((pid, self.pending_perms.pop(pid)))
        for perm_id, entry in entries:
            worker: AcpWorker | None = entry.get("worker")
            try:
                if worker and worker.is_alive():
                    worker._send_raw(
                        {
                            "jsonrpc": "2.0",
                            "id": entry["rpc_id"],
                            "result": {"outcome": {"outcome": "cancelled"}},
                        }
                    )
            except Exception:
                pass
            self._broadcast("permission_resolved", {"permId": perm_id})
        return len(entries)

    def cancel_all_pending_permissions(self) -> int:
        with self.perm_lock:
            entries = list(self.pending_perms.items())
            self.pending_perms.clear()
        for perm_id, entry in entries:
            worker: AcpWorker | None = entry.get("worker")
            try:
                if worker and worker.is_alive():
                    worker._send_raw(
                        {
                            "jsonrpc": "2.0",
                            "id": entry["rpc_id"],
                            "result": {"outcome": {"outcome": "cancelled"}},
                        }
                    )
            except Exception:
                pass
            self._broadcast("permission_resolved", {"permId": perm_id})
        return len(entries)

    def list_queue(self, session_id: str | None = None) -> list[dict[str, Any]]:
        sid = session_id or self.current_session_id
        if sid and is_local_session_id(sid):
            return self.local_llm.list_queue(sid)
        if sid and is_claude_session_id(sid):
            return self.claude_code.list_queue(sid)
        out: list[dict[str, Any]] = []
        if sid:
            w = self.find_worker_by_session(sid)
            if w:
                out.extend(w.queue_snapshot())
            with self.pool_lock:
                for it in self.global_wait_queue:
                    if it.get("sessionId") == sid:
                        out.append({k: it[k] for k in ("id", "mode", "sessionId", "preview", "imageCount")})
            return out
        for w in self._alive_workers():
            out.extend(w.queue_snapshot())
        with self.pool_lock:
            for it in self.global_wait_queue:
                out.append({k: it[k] for k in ("id", "mode", "sessionId", "preview", "imageCount")})
        return out

    def get_enriched_context(self, session_id: str) -> dict[str, Any]:
        ctx = self.telemetry.get_context(session_id)
        if isinstance(ctx, dict):
            act_fams = self.get_active_model_families()
            raw_hint = str(ctx.get("model") or "").strip()
            if raw_hint.lower().startswith("model_placeholder_"):
                from cache_ttl import resolve_model_placeholder
                resolved = resolve_model_placeholder(raw_hint)
                raw_hint = "" if resolved.lower().startswith("model_placeholder_") else resolved
                if raw_hint:
                    ctx["model"] = raw_hint
            model_hint = raw_hint or self._get_active_model_str()
            if model_hint:
                ctx["cacheTtl"] = self.cache_ttl.get_family_info(
                    model_hint,
                    active_families=act_fams,
                )
            if not ctx.get("compactedPending"):
                idle_ts = self.cache_ttl.get_turn_idle_ts(session_id)
                if idle_ts > 0 and idle_ts >= float(ctx.get("lastTurnEndTs") or 0.0) - 60.0:
                    ctx["lastTurnEndTs"] = round(idle_ts, 2)
        return ctx

    def _refresh_telemetry(self, session_id: str) -> None:
        try:
            self._broadcast("context_update", self.get_enriched_context(session_id))
        except Exception:
            pass
        try:
            self._broadcast("quota_update", self.telemetry.get_quota(force=True))
        except Exception:
            pass

    def submit_prompt(
        self,
        session_id: str,
        blocks: list[dict[str, Any]],
        mode: str = "queue",
        inject_memory: bool = False,
        is_user_turn: bool = True,
        allow_global_requeue: bool = True,
        turn_token: str = "",
    ) -> dict[str, Any]:
        with self.auth_lock:
            if self.auth_switching:
                raise RuntimeError("正在切換帳號中，請等待完成或取消後再送出")

        # 1. If this room is already bound & busy, route directly to its per-room interject/queue
        existing_w = self.find_worker_by_session(session_id)
        if existing_w is not None and existing_w.prompt_busy:
            return existing_w.submit_prompt(
                session_id,
                blocks,
                mode=mode,
                inject_memory=inject_memory,
                is_user_turn=is_user_turn,
                turn_token=turn_token,
            )

        # 2. Enforce unified AGY concurrency cap across interactive rooms + background jobs
        with self.pool_lock:
            at_cap = self._active_agy_count_locked() >= self.get_max_workers()

        w: AcpWorker | None = None
        already_bound = False
        if not at_cap:
            w, already_bound = self.acquire_worker(session_id, allow_spawn=True, allow_steal_idle=True)

        if at_cap or w is None:
            if not allow_global_requeue:
                raise RuntimeError(f"所有併發通道（{self.get_max_workers()}/{self.get_max_workers()}）皆忙碌中")
            text_parts = [str(b.get("text") or "") for b in blocks if b.get("type") == "text"]
            img_count = sum(1 for b in blocks if b.get("type") == "image")
            preview = (" ".join(text_parts).strip() or f"[圖片 x{img_count}]")[:160]
            item = {
                "id": f"g{next(self.interject_counter)}",
                "mode": "global_wait",
                "sessionId": session_id,
                "prompt": list(blocks),
                "injectMemory": inject_memory,
                "isUserTurn": is_user_turn,
                "turnToken": str(turn_token or ""),
                "preview": preview,
                "imageCount": img_count,
            }
            with self.pool_lock:
                self.global_wait_queue.append(item)
            snap = self.list_queue(session_id)
            self._broadcast("queue_update", {"sessionId": session_id, "queue": snap})
            self._broadcast("acp_log", {"stream": "queue", "line": f"⏳ 併發已滿 ({self.get_max_workers()}/{self.get_max_workers()})，對話 {session_id[:8]}… 已加入全站排隊：{preview[:42]}"})
            self.broadcast_pool_status()
            return {
                "status": "queued",
                "globalWait": True,
                "sessionId": session_id,
                "item": {k: item[k] for k in ("id", "mode", "sessionId", "preview", "imageCount")},
                "queue": snap,
            }

        if not already_bound:
            cwd = self.default_cwd
            with w.suppress_lock:
                w.suppress_session_ids.add(session_id)
            try:
                try:
                    res = w.rpc("session/resume", {"sessionId": session_id, "cwd": cwd, "mcpServers": []}, timeout=25.0)
                except Exception:
                    res = w.rpc("session/load", {"sessionId": session_id, "cwd": cwd, "mcpServers": []}, timeout=60.0)
                w.session_id = res.get("sessionId") or session_id
                w.cwd = cwd
                if res.get("configOptions"):
                    w.last_config_options = res["configOptions"]
                self.restore_session_prefs(w.session_id, w.last_config_options, worker=w)
            finally:
                with w.suppress_lock:
                    w.suppress_session_ids.discard(session_id)
            self.broadcast_pool_status()
        return w.submit_prompt(
            session_id,
            blocks,
            mode=mode,
            inject_memory=inject_memory,
            is_user_turn=is_user_turn,
            turn_token=turn_token,
        )

    def cancel_active_turn(self, session_id: str | None) -> None:
        sid = session_id or self.current_session_id
        w = self.find_worker_by_session(sid) if sid else None
        if w is not None:
            w.cancel_active_turn(sid)
            return
        for cand in self._alive_workers():
            if cand.prompt_busy:
                cand.cancel_active_turn(sid)
                return

    def remove_queued_item(self, item_id: str) -> list[dict[str, Any]]:
        if item_id.startswith("locq_"):
            changed, snap, _ = self.local_llm.remove_queued_item(item_id)
            if changed:
                return snap
        if item_id.startswith("clq_") and hasattr(self, "claude_code"):
            changed, snap, _ = self.claude_code.remove_queued_item(item_id)
            if changed:
                return snap
        if item_id.startswith("g"):
            removed_sid = ""
            with self.pool_lock:
                for idx, it in enumerate(self.global_wait_queue):
                    if it.get("id") == item_id:
                        removed_sid = str(it.get("sessionId") or "")
                        self.global_wait_queue.pop(idx)
                        break
            if removed_sid:
                snap = self.list_queue(removed_sid)
                self._broadcast("queue_update", {"sessionId": removed_sid, "queue": snap})
                self.broadcast_pool_status()
                return snap
        for w in self._alive_workers():
            changed, snap, _ = w.remove_queued_item(item_id)
            if changed:
                return snap
        return self.list_queue()

    def promote_queued_item(self, item_id: str) -> list[dict[str, Any]]:
        if item_id.startswith("clq_") and hasattr(self, "claude_code"):
            changed, snap, _ = self.claude_code.promote_queued_item(item_id)
            if changed:
                return snap
        for w in self._alive_workers():
            changed, snap, _ = w.promote_queued_item(item_id)
            if changed:
                return snap
        return self.list_queue()

    def get_auth_state(self) -> dict[str, Any]:
        with self.auth_lock:
            snap = {
                "switching": self.auth_switching,
                "phase": self.auth_phase,
                "message": self.auth_message,
                "authUrl": self.auth_url,
                "methodId": self.auth_method,
                "error": self.auth_error,
            }
            logged_out = self.logged_out
        account = {"authenticated": False, "email": None, "authMethod": None} if logged_out else self.telemetry.get_account()
        return {
            "ok": True,
            **snap,
            "account": account,
            "authMethods": (self.init_result or {}).get("authMethods") or [],
        }

    def _set_auth_state(
        self,
        *,
        switching: bool | None = None,
        phase: str | None = None,
        message: str | None = None,
        auth_url: Any = ...,
        method_id: Any = ...,
        error: Any = ...,
    ) -> dict[str, Any]:
        with self.auth_lock:
            if switching is not None:
                self.auth_switching = switching
            if phase is not None:
                self.auth_phase = phase
            if message is not None:
                self.auth_message = message
            if auth_url is not ...:
                self.auth_url = auth_url
            if method_id is not ...:
                self.auth_method = method_id
            if error is not ...:
                self.auth_error = error
        state = self.get_auth_state()
        self._broadcast("auth_state", state)
        return state

    def start_auth_switch(self, method_id: str = "oauth-personal", logout_only: bool = False) -> dict[str, Any]:
        with self.dispatch_lock:
            if self.prompt_busy:
                raise RuntimeError("AI 正在執行中，請先等待完成或點擊停止後再切換帳號")
        with self.auth_lock:
            if self.auth_switching:
                return {**self.get_auth_state(), "alreadySwitching": True}
            self.auth_switching = True
            self.auth_cancel_requested = False
            self.auth_url = None
            self.auth_error = None
            self.auth_method = method_id
            if logout_only or method_id != "oauth-personal":
                self.auth_phase = "logging_out"
                self.auth_message = "正在登出目前帳號…"
            else:
                self.auth_phase = "waiting_browser"
                self.auth_message = "正在產生 Google 登入連結（原帳號尚未登出，可隨時取消）…"
        state = self.get_auth_state()
        self._broadcast("auth_state", state)
        threading.Thread(
            target=self._auth_switch_worker,
            args=(method_id, logout_only),
            daemon=True,
        ).start()
        return state

    def submit_auth_code(self, code: str) -> dict[str, Any]:
        clean = (code or "").strip()
        if not clean:
            raise ValueError("請貼上 Google 授權碼或完整的 callback 網址")
        with self.auth_lock:
            proc = self.auth_proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            raise RuntimeError("目前沒有等待授權碼的登入程序，請重新點「換號」")
        try:
            proc.stdin.write(clean + "\n")
            proc.stdin.flush()
        except Exception as exc:
            raise RuntimeError(f"傳送授權碼失敗：{exc}") from exc
        return self._set_auth_state(
            phase="exchanging",
            message="已送出授權碼，正在向 Google 換取新帳號憑證…",
            error=None,
        )

    def cancel_auth_switch(self) -> dict[str, Any]:
        proc: subprocess.Popen[str] | None = None
        with self.auth_lock:
            self.auth_cancel_requested = True
            proc = self.auth_proc
        if proc is not None and proc.poll() is None:
            self._terminate_proc(proc)
        return self.get_auth_state()

    def _run_terminal_login(self, timeout_sec: float = 300.0) -> tuple[int, str]:
        url_re = re.compile(r"https?://[^\s\"'<>()]+")
        cmd = [self._find_agy(), "acp", "--login"]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=_build_child_env(),
            **self._popen_kwargs(),
        )
        with self.auth_lock:
            self.auth_proc = proc

        timed_out = False

        def _killer() -> None:
            nonlocal timed_out
            if proc.poll() is None:
                timed_out = True
                self._terminate_proc(proc)

        timer = threading.Timer(timeout_sec, _killer)
        timer.daemon = True
        timer.start()
        tail_lines: list[str] = []
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                m = url_re.search(line)
                if m:
                    found_url = m.group(0).rstrip(".,;)]}")
                    with self.auth_lock:
                        should_set = self.auth_url is None or "accounts.google.com" in found_url
                    if should_set:
                        self._set_auth_state(
                            phase="waiting_browser",
                            message="步驟 1：點右方「開啟 Google 登入頁」選帳號授權 → 步驟 2：把網頁顯示的授權碼貼在下面送出！",
                            auth_url=found_url,
                        )
                safe_line = re.sub(r"(code|token|key)=[^&\s]+", r"\1=<redacted>", line, flags=re.IGNORECASE)
                tail_lines.append(safe_line)
                if len(tail_lines) > 20:
                    tail_lines.pop(0)
                self._broadcast("acp_log", {"stream": "auth", "line": safe_line[:240]})
            rc = proc.wait()
        finally:
            timer.cancel()
            with self.auth_lock:
                self.auth_proc = None
        if timed_out:
            return -1, "登入等待逾時（超過 5 分鐘）"
        return rc, "\n".join(tail_lines[-5:])

    def _refresh_after_auth(self) -> None:
        try:
            self.rpc("session/list", {"cwd": self.default_cwd}, timeout=15.0)
        except Exception:
            pass
        time.sleep(0.35)
        self.telemetry.invalidate_quota_cache()
        try:
            q = self.telemetry.get_quota(force=True)
            self._broadcast("quota_update", q)
        except Exception:
            pass

    def _logout_current_acp(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            logged_out_ok = False
            for rpc_name in ("logout", "auth/logout"):
                try:
                    self.rpc(rpc_name, {}, timeout=15.0)
                    logged_out_ok = True
                    break
                except Exception as exc:
                    self._broadcast("acp_log", {"stream": "auth", "line": f"{rpc_name}: {exc}"})
            if logged_out_ok:
                self._broadcast("acp_log", {"stream": "auth", "line": "已透過官方 ACP logout 清除舊登入態"})

    def _auth_switch_worker(self, method_id: str, logout_only: bool) -> None:
        try:
            # Interactive personal Google login: NEVER logout first, so cancelling leaves original session intact!
            if not logout_only and method_id == "oauth-personal":
                rc, detail = self._run_terminal_login(timeout_sec=300.0)
                with self.auth_lock:
                    cancelled = self.auth_cancel_requested
                if cancelled:
                    self._set_auth_state(
                        switching=False,
                        phase="cancelled",
                        message="已取消帳號切換（原帳號仍保持登入）",
                        auth_url=None,
                        error=None,
                    )
                    return
                if rc != 0:
                    self._set_auth_state(
                        switching=False,
                        phase="error",
                        message="Google 登入未完成（原帳號未被登出），請重試",
                        auth_url=None,
                        error=detail or f"agy acp --login exit {rc}",
                    )
                    return

                with self.auth_lock:
                    self.logged_out = False
                self._set_auth_state(
                    phase="restarting",
                    message="授權成功！正在重啟橋接器並刷新新帳號額度…",
                    auth_url=None,
                )
                self.start()
                self._refresh_after_auth()
                self._set_auth_state(
                    switching=False,
                    phase="done",
                    message="帳號切換完成！",
                    auth_url=None,
                    error=None,
                )
                return

            # Explicit logout or non-personal methods
            self._logout_current_acp()
            with self.auth_lock:
                self.logged_out = True
            self.telemetry.invalidate_quota_cache()
            self.stop()

            if logout_only:
                self._set_auth_state(phase="restarting", message="已登出，正在重啟橋接器…")
                self.start()
                self.current_session_id = None
                self._set_auth_state(
                    switching=False,
                    phase="logged_out",
                    message="已登出目前帳號，隨時可點「登入」重新登入",
                    auth_url=None,
                    error=None,
                )
                return

            # Non-personal methods: oauth-business / gemini-api-key / agent-platform
            self._set_auth_state(
                phase="waiting_browser",
                message=f"正在執行 {method_id} 官方驗證，請依提示完成…",
            )
            self.start()
            self.rpc("authenticate", {"methodId": method_id}, timeout=180.0)
            with self.auth_lock:
                self.logged_out = False
            self._set_auth_state(
                phase="restarting",
                message="驗證完成！正在同步帳號資訊與額度…",
                auth_url=None,
            )
            self._refresh_after_auth()
            self._set_auth_state(
                switching=False,
                phase="done",
                message="帳號切換完成！",
                auth_url=None,
                error=None,
            )
        except Exception as exc:
            try:
                if self.proc is None or self.proc.poll() is not None:
                    self.start()
            except Exception:
                pass
            self._set_auth_state(
                switching=False,
                phase="error",
                message=f"切換失敗：{exc}",
                auth_url=None,
                error=str(exc),
            )


MAX_BODY_BYTES = 32 * 1024 * 1024


def _normalize_allowed_host(raw: str) -> str:
    val = str(raw or "").strip().lower()
    if (
        not val
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in val)
        or "*" in val
        or "@" in val
        or "\\" in val
    ):
        return ""
    scheme = ""
    if "://" in val:
        try:
            parsed = urlsplit(val)
        except ValueError:
            return ""
        scheme = parsed.scheme.lower()
        if (
            scheme not in ("http", "https")
            or not parsed.netloc
            or parsed.netloc.endswith(":")
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            return ""
    else:
        val = val.rstrip("/")
        if not val or any(ch in val for ch in ("/", "?", "#")):
            return ""
        if "[" not in val and val.count(":") >= 2:
            try:
                ipaddress.ip_address(val)
                val = f"[{val}]"
            except ValueError:
                return ""
        elif val.endswith(":"):
            return ""
        try:
            parsed = urlsplit(f"//{val}")
        except ValueError:
            return ""

    if parsed.username is not None or parsed.password is not None:
        return ""
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname or any(ch in hostname for ch in ("/", "?", "#", "@", "*", "\\")):
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    if port is not None and not (1 <= port <= 65535):
        return ""

    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None

    host_part = f"[{hostname}]" if ":" in hostname else hostname
    return f"{host_part}:{port}" if port is not None else host_part


def _is_loopback_host(host: str) -> bool:
    h = str(host or "").strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _format_host_port(host: str, port: int) -> str:
    h = str(host or "").strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    host_part = f"[{h}]" if ":" in h else h
    return f"{host_part}:{port}"


def _build_allowed_hosts(host: str, port: int, extra_hosts: Iterable[str] | None = None) -> set[str]:
    hosts = {_format_host_port(host, port)}
    if _is_loopback_host(host):
        hosts.update({f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"})
    if port in (80, 443):
        hosts.update({h.rsplit(":", 1)[0] for h in list(hosts)})
    for raw in extra_hosts or ():
        for part in str(raw or "").split(","):
            norm = _normalize_allowed_host(part)
            if norm:
                hosts.add(norm)
    return hosts


def _normalize_origin_header(origin: str) -> str:
    raw = str(origin or "").strip().lower()
    if not raw or "://" not in raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.netloc or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return ""
    norm_host = _normalize_allowed_host(raw)
    if not norm_host:
        return ""
    return f"{scheme}://{norm_host}"


def _build_allowed_origins(host: str, port: int, extra_hosts: Iterable[str] | None = None) -> set[str]:
    """Build strict scheme-aware allowed Origins (an `https://` allow-host never downgrades to `http://`)."""
    base_hosts = _build_allowed_hosts(host, port, extra_hosts=None)
    origins: set[str] = set()
    for h in base_hosts:
        origins.add(f"http://{h}")
        origins.add(f"https://{h}")
    for raw in extra_hosts or ():
        for part in str(raw or "").split(","):
            p = part.strip().lower()
            if not p:
                continue
            norm = _normalize_allowed_host(p)
            if not norm:
                continue
            if p.startswith("https://"):
                origins.add(f"https://{norm}")
            elif p.startswith("http://"):
                origins.add(f"http://{norm}")
            else:
                origins.add(f"http://{norm}")
                origins.add(f"https://{norm}")
    return origins




def _bang_exec_allowed() -> bool:
    return os.environ.get("AGY_ALLOW_BANG_EXEC", "").strip() == "1"


def _exec_bang_command(
    command: str,
    cwd: str,
    default_cwd: str,
    timeout_s: Any = 30.0,
) -> tuple[dict[str, Any], int]:
    """Execute a local shell command triggered by `!` prefix (opt-in via AGY_ALLOW_BANG_EXEC=1)."""
    if not _bang_exec_allowed():
        return (
            {
                "ok": False,
                "disabled": True,
                "error": "本機安全預設未啟用 ! 直接執行指令；請於啟動腳本加入 AGY_ALLOW_BANG_EXEC=1（例如 local/start.bat）並重啟伺服器。",
            },
            403,
        )
    cmd = str(command or "").strip()
    if not cmd:
        return {"ok": False, "error": "指令不可為空"}, 400
    if len(cmd) > 4000 or "\x00" in cmd:
        return {"ok": False, "error": "指令過長或包含無效字元"}, 400

    raw_cwd = str(cwd or "").strip()
    if raw_cwd:
        if os.name == "nt" and raw_cwd.startswith(("\\\\", "//")):
            return {"ok": False, "error": "不支援 UNC 網路路徑作為工作目錄"}, 400
        try:
            work_dir = Path(raw_cwd).expanduser().resolve()
        except OSError:
            return {"ok": False, "error": "無效的工作目錄路徑"}, 400
        if not work_dir.is_dir():
            return {"ok": False, "error": f"找不到工作目錄：{raw_cwd}"}, 400
    else:
        try:
            work_dir = Path(default_cwd or DEFAULT_CWD).expanduser().resolve()
        except OSError:
            return {"ok": False, "error": "無效的預設工作目錄路徑"}, 400
        if not work_dir.is_dir():
            return {"ok": False, "error": f"找不到工作目錄：{work_dir}"}, 400

    raw_timeout = 30.0 if timeout_s is None or timeout_s == "" else timeout_s
    try:
        parsed_timeout = float(raw_timeout)
    except (TypeError, ValueError):
        return {"ok": False, "error": "timeout 必須為有效數字"}, 400
    if not math.isfinite(parsed_timeout):
        return {"ok": False, "error": "timeout 必須為有限數字"}, 400
    clamped_timeout = max(1.0, min(120.0, parsed_timeout))
    max_out = 65536
    if os.name == "nt":
        shell_bin = os.environ.get("COMSPEC") or "cmd.exe"
        argv = [shell_bin, "/d", "/s", "/c", cmd]
    else:
        shell_bin = shutil.which("bash") or "/bin/sh"
        argv = [shell_bin, "-c", cmd]

    run_kw: dict[str, Any] = {
        "cwd": str(work_dir),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": clamped_timeout,
        "env": build_safe_child_env(allow_agy=False, allow_gemini=False, allow_google=False, allow_anthropic=False),
    }
    if os.name == "nt":
        run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(argv, **run_kw)
        dur_ms = int((time.perf_counter() - t0) * 1000)
        raw_out = proc.stdout or ""
        raw_err = proc.stderr or ""
        truncated = len(raw_out) > max_out or len(raw_err) > max_out
        return (
            {
                "ok": True,
                "command": cmd,
                "cwd": str(work_dir),
                "exitCode": int(proc.returncode),
                "durationMs": dur_ms,
                "stdout": redact_secrets(raw_out[:max_out]),
                "stderr": redact_secrets(raw_err[:max_out]),
                "truncated": truncated,
                "timedOut": False,
            },
            200,
        )
    except subprocess.TimeoutExpired as te:
        dur_ms = int((time.perf_counter() - t0) * 1000)
        raw_out = te.stdout.decode("utf-8", errors="replace") if isinstance(te.stdout, bytes) else str(te.stdout or "")
        raw_err = te.stderr.decode("utf-8", errors="replace") if isinstance(te.stderr, bytes) else str(te.stderr or "")
        return (
            {
                "ok": True,
                "command": cmd,
                "cwd": str(work_dir),
                "exitCode": -1,
                "durationMs": dur_ms,
                "stdout": redact_secrets(raw_out[:max_out]),
                "stderr": redact_secrets(raw_err[:max_out]),
                "truncated": len(raw_out) > max_out or len(raw_err) > max_out,
                "timedOut": True,
            },
            200,
        )
    except OSError as exc:
        return {"ok": False, "error": f"無法啟動指令執行器：{exc}"}, 500


def make_handler(
    bridge: AcpBridge,
    allowed_hosts: set[str] | None = None,
    csrf_token: str | None = None,
    allowed_origins: set[str] | None = None,
):
    from paths_config import DEFAULT_WEBUI_HOST, DEFAULT_WEBUI_PORT
    valid_hosts = {h.lower() for h in (allowed_hosts or _build_allowed_hosts(DEFAULT_WEBUI_HOST, DEFAULT_WEBUI_PORT))}
    if allowed_origins is not None:
        valid_origins = {o.lower() for o in allowed_origins}
    else:
        valid_origins = {f"http://{h}" for h in valid_hosts} | {f"https://{h}" for h in valid_hosts}
    token = csrf_token or secrets.token_urlsafe(24)

    _IMG_MIME = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".gif": "image/gif",
    }
    _STATIC_MIME = {
        **_IMG_MIME, ".js": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
    }
    _RAW_MEDIA_MIME = {
        **_IMG_MIME, ".svg": "image/svg+xml", ".bmp": "image/bmp", ".ico": "image/x-icon",
        ".pdf": "application/pdf", ".mp4": "video/mp4", ".webm": "video/webm",
        ".mov": "video/quicktime", ".m4v": "video/mp4", ".mp3": "audio/mpeg",
        ".wav": "audio/wav", ".m4a": "audio/mp4", ".ogg": "audio/ogg",
        ".flac": "audio/flac", ".aac": "audio/aac",
    }

    _SANDBOX_MEDIA_EXTS = frozenset({".svg", ".html", ".htm", ".xhtml", ".xml", ".mhtml"})
    _SANDBOX_MEDIA_MIMES = frozenset({
        "image/svg+xml", "text/html", "application/xhtml+xml",
        "application/xml", "text/xml", "multipart/related",
    })
    _SAFE_OPEN_SYSTEM_EXTS = frozenset({
        # images
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico",
        # docs & text
        ".pdf", ".txt", ".md", ".csv", ".json", ".log", ".yaml", ".yml", ".xml",
        ".docx", ".xlsx", ".pptx",
        # audio / video
        ".mp3", ".wav", ".ogg", ".m4a", ".flac", ".mp4", ".webm", ".mkv", ".mov", ".avi",
    })

    def _qs(qs: dict[str, list[str]], key: str, default: str = "") -> str:
        return str((qs.get(key) or [default])[0] or default)

    def _qbool(qs: dict[str, list[str]], *keys: str) -> bool:
        for k in keys:
            if k in qs:
                return (qs.get(k) or ["0"])[0] in ("1", "true", "yes")
        return False

    def _qint(qs: dict[str, list[str]], key: str, default: int) -> int:
        return int((qs.get(key) or [str(default)])[0] or str(default))

    def _ok_status(res: Any) -> tuple[Any, int]:
        return res, (200 if isinstance(res, dict) and res.get("ok") else 400)

    def _safe_call(fn: Callable[[], Any], exc_types: tuple[type[BaseException], ...] = (Exception,), status: int = 500) -> Any:
        try:
            return fn()
        except exc_types as exc:
            if status >= 500:
                traceback.print_exc(file=sys.stderr)
                return {"ok": False, "error": "Internal server error"}, status
            return {"ok": False, "error": str(exc)}, status

    def _profile_ui_payload(prof: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "uiTheme": prof.get("uiTheme", "neutral"),
            "modules": prof.get("modules", dict(DEFAULT_MODULES)),
            "hasCustomProfile": bool(prof.get("hasCustomProfile")),
            "defaults": dict(DEFAULT_MODULES),
            "fullDefaults": dict(FULL_MODULES),
            "localLlmName": prof.get("localLlmName") or "",
            "envDeps": detect_external_deps(bridge.data_dir),
        }

    def _get_status(_qs_map: dict[str, list[str]]) -> dict[str, Any]:
        with bridge.handoff_lock:
            proposals = list(bridge.pending_proposals.values())
        cur_sid = bridge.current_session_id
        cur_w = bridge.find_worker_by_session(cur_sid) if cur_sid else None
        if is_local_session_id(cur_sid):
            cfg_opts = bridge.local_llm.build_config_options(cur_sid)
        elif is_claude_session_id(cur_sid):
            cfg_opts = bridge.claude_code.build_config_options(cur_sid)
        else:
            cfg_opts = cur_w.last_config_options if cur_w and cur_w.last_config_options else bridge.last_config_options
        return {
            "ok": len(bridge._alive_workers()) > 0,
            "defaultCwd": bridge.default_cwd,
            "currentSessionId": cur_sid,
            "configOptions": cfg_opts,
            "promptBusy": bridge._is_session_busy(cur_sid) if cur_sid else False,
            "pool": bridge.get_pool_status(),
            "pendingPermissions": bridge.list_pending_permissions(),
            "pendingProposals": proposals,
            "settings": bridge.get_settings(),
            "queue": bridge.list_queue(cur_sid),
            "auth": bridge.get_auth_state(),
            "localProvider": bridge.local_llm.get_cached_status(),
            "claudeProvider": bridge.claude_code.get_cached_status(),
            "claudeQuota": bridge.claude_code.get_quota(force=False, peek_only=True),
            "claudeDefaultConfig": bridge.claude_code.build_config_options(None),
            "bangExecEnabled": _bang_exec_allowed(),
            "init": bridge.init_result,
        }

    def _get_analytics(qs: dict[str, list[str]]) -> Any:
        src = _qs(qs, "source", "agy").strip().lower()
        def _run():
            quota_snap = None
            claude_data = None
            if src == "claude":
                cl_eng = getattr(bridge, "claude_code", None)
                claude_data = cl_eng.get_analytics_sessions() if cl_eng is not None else ([], {})
            else:
                try:
                    quota_snap = bridge.telemetry.get_quota(force=False)
                except Exception:
                    quota_snap = None
            return bridge.analytics.get_analytics(
                range_key=_qs(qs, "range", "latest_reset"),
                model_filter=_qs(qs, "model"),
                quota_snapshot=quota_snap,
                period=_qs(qs, "period"),
                source=src,
                claude_sessions=claude_data,
            )
        return _safe_call(_run)

    def _get_context_inspect(qs: dict[str, list[str]]) -> Any:
        sid = _qs(qs, "sessionId", bridge.current_session_id or "")
        raw_cwd = _qs(qs, "cwd", "").strip()
        if raw_cwd:
            try:
                cwd = bridge.validate_workspace_cwd(raw_cwd)
            except PermissionError as exc:
                return {"ok": False, "error": str(exc)}, 403
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}, 400
        else:
            cwd = bridge.default_cwd or ""
        return _safe_call(lambda: _ok_status(inspect_session_context(
            sid,
            cwd=cwd,
            telemetry=bridge.telemetry,
            local_llm=getattr(bridge, "local_llm", None),
            claude_code=getattr(bridge, "claude_code", None),
        )))

    def _get_context_item(qs: dict[str, list[str]]) -> Any:
        sid = _qs(qs, "sessionId", bridge.current_session_id or "")
        try:
            step_idx = int(_qs(qs, "stepIndex"))
        except ValueError:
            return {"ok": False, "error": "無效的 stepIndex"}, 400
        def _run():
            data = get_context_item_detail(
                sid,
                step_idx,
                local_llm=getattr(bridge, "local_llm", None),
                claude_code=getattr(bridge, "claude_code", None),
            )
            return data, (200 if data.get("ok") else 404)
        return _safe_call(_run)

    def _get_sessions_tree(qs: dict[str, list[str]]) -> dict[str, Any]:
        cwd = _qs(qs, "cwd", bridge.default_cwd)
        query = _qs(qs, "q")
        include_archived = _qbool(qs, "archived")
        include_subagents = _qbool(qs, "subagents")

        def _load_agy_tree() -> dict[str, Any]:
            acp_list: list[dict[str, Any]] = []
            try:
                idle_w = next((w for w in bridge._alive_workers() if w.is_idle()), None)
                if idle_w is not None:
                    acp_list = idle_w.rpc("session/list", {"cwd": cwd}, timeout=8.0).get("sessions") or []
            except Exception:
                acp_list = []
            return bridge.sessions_store.list_tree(
                acp_list,
                include_archived=include_archived,
                include_subagents=include_subagents,
                query=query,
                default_cwd=cwd,
                cat_rooms=bridge.personas.get_cat_rooms(),
                analytics=bridge.analytics,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="sessions-tree") as pool:
            f_agy = pool.submit(_load_agy_tree)
            f_claude = pool.submit(
                bridge.claude_code.list_tree,
                sessions_store=bridge.sessions_store,
                include_archived=include_archived,
                query=query,
            )
            f_local = pool.submit(bridge.local_llm.list_sessions, query=query)
            f_rooms = pool.submit(bridge.chatrooms.list_rooms, query=query)

            tree = f_agy.result()
            local_rooms = f_local.result()
            claude_tree = f_claude.result()
            chatrooms_data = f_rooms.result()

        tree["localRooms"] = bridge.sessions_store.apply_custom_order("local", local_rooms, "sessionId")
        tree["localProvider"] = bridge.local_llm.get_cached_status()
        tree["claudeTree"] = claude_tree
        tree["claudeRooms"] = claude_tree.get("sessions") or []
        tree["claudeProvider"] = bridge.claude_code.get_cached_status()
        tree["chatrooms"] = chatrooms_data
        return tree

    get_json_routes: dict[str, Callable[[dict[str, list[str]]], Any]] = {
        "/api/status": _get_status,
        "/api/local/status": lambda qs: bridge.local_llm.probe_status(force=_qbool(qs, "probe", "force")),
        "/api/claude/status": lambda qs: bridge.claude_code.get_status(force=_qbool(qs, "probe", "force")),
        "/api/claude/quota": lambda qs: bridge.claude_code.get_quota(force=_qbool(qs, "force", "probe")),
        "/api/settings": lambda _: {"ok": True, "settings": bridge.get_settings()},
        "/api/pool": lambda _: {"ok": True, "pool": bridge.get_pool_status()},
        "/api/bg-processes": lambda qs: list_bg_processes(
            workspace_hint=bridge.default_cwd, data_dir=bridge.data_dir,
            session_title_resolver=bridge._resolve_session_title, force=_qbool(qs, "force"),
        ),
        "/api/cache-ttl": lambda _: bridge.cache_ttl.get_all_stats(active_families=bridge.get_active_model_families()),
        "/api/skills/list": lambda _: bridge.list_shared_skills(),
        "/api/profile/ui": lambda _: _profile_ui_payload(load_profile(bridge.data_dir)),
        "/api/ops/overview": lambda qs: _safe_call(lambda: bridge.ops.get_overview(force=_qbool(qs, "force"))),
        "/api/ops/reports": lambda _: _safe_call(lambda: {"ok": True, "reports": bridge.ops.list_audit_reports()}),
        "/api/analytics": _get_analytics,
        "/api/analytics/tool": lambda qs: _safe_call(lambda: bridge.analytics.get_tool_calls_detail(
            tool_name=_qs(qs, "name"), range_key=_qs(qs, "range", "latest_reset"),
            model_filter=_qs(qs, "model"), period=_qs(qs, "period"),
            source=_qs(qs, "source", "agy"), claude_engine=getattr(bridge, "claude_code", None),
        )),
        "/api/radar/status": lambda _: bridge.reddit_radar.get_status(),
        "/api/radar/adapters": lambda _: {
            "ok": True, "adapters": bridge.reddit_radar.list_adapters(),
            "adaptersDir": str(bridge.reddit_radar.adapters_dir),
        },
        "/api/handoff/requests": lambda _: bridge.handoff_queue.list_requests(),
        "/api/context/inspect": _get_context_inspect,
        "/api/context/item": _get_context_item,
        "/api/subagent/detail": lambda qs: _safe_call(
            lambda: bridge.analytics.get_subagent_detail(_qs(qs, "sessionId"), parent_id=_qs(qs, "parentId")), status=400,
        ),
        "/api/media/video_prep/status": lambda qs: (
            ({"ok": True, "job": snap}, 200)
            if (snap := bridge.video_prep.get_job(_qs(qs, "jobId")))
            else ({"ok": False, "error": "Job not found"}, 404)
        ),
        "/api/auth/status": lambda _: bridge.get_auth_state(),
        "/api/quota": lambda qs: _safe_call(lambda: bridge.telemetry.get_quota(force=_qbool(qs, "force"))),
        "/api/context": lambda qs: _safe_call(
            lambda: (
                bridge.local_llm.get_context(sid)
                if is_local_session_id(sid := _qs(qs, "sessionId", bridge.current_session_id or ""))
                else (bridge.claude_code.get_context(sid) if is_claude_session_id(sid) else bridge.get_enriched_context(sid))
            ), status=400,
        ),
        "/api/sessions": lambda qs: _safe_call(lambda: {"ok": True, **bridge.rpc("session/list", {"cwd": _qs(qs, "cwd", bridge.default_cwd)}, timeout=15.0)}),
        "/api/sessions/tree": _get_sessions_tree,
        "/api/chatrooms": lambda qs: bridge.chatrooms.list_rooms(query=_qs(qs, "q")),
        "/api/chatrooms/dm/list": lambda qs: bridge.chatrooms.dm_list(cat_id=_qs(qs, "catId")),
        "/api/chatrooms/dm/read": lambda qs: _safe_call(
            lambda: bridge.chatrooms.dm_read(_qs(qs, "peerA"), _qs(qs, "peerB"), limit=_qint(qs, "limit", 40)),
            (KeyError, ValueError), 400,
        ),
        "/api/chatrooms/dm/memory": lambda qs: _safe_call(
            lambda: bridge.chatrooms.get_dm_memory_status(_qs(qs, "roomId")), (KeyError, ValueError), 400,
        ),
        "/api/chatrooms/messages": lambda qs: _safe_call(
            lambda: bridge.chatrooms.get_room_messages(_qs(qs, "roomId"), limit=_qint(qs, "limit", 80)),
            (KeyError, ValueError), 404,
        ),
        "/api/personas": lambda _: bridge.personas.get_all(),
        "/api/personas/diaries": lambda qs: _safe_call(
            lambda: {"ok": True, "catId": (cid := _qs(qs, "catId")), "entries": bridge.personas.load_diary_archive(cid)},
            status=400,
        ),
        "/api/gemini-api/config": lambda _: bridge.gemini_api.get_config(mask_key=True),
        "/api/discord/config": lambda _: bridge.discord.get_config(mask_token=True),
        "/api/discord/options": lambda _: bridge.discord.list_bindable_options(),
        "/api/discord/console": lambda qs: bridge.discord.get_console_snapshot(channel_id=_qs(qs, "channelId")),
        "/api/discord/persona/inspect": lambda qs: bridge.discord.inspect_external_persona(target=_qs(qs, "target")),
        "/api/memory/graph": lambda _: bridge.memory.get_graph(),
        "/api/memory/md": lambda _: {"ok": True, "markdown": bridge.memory.get_memory_md(), "stats": bridge.memory.get_memory_md_stats()},
        "/api/memory/notes": lambda _: bridge.memory.list_notes(),
        "/api/memory/notes/read": lambda qs: _safe_call(lambda: bridge.memory.get_note(_qs(qs, "slug")), status=404),
        "/api/memory/notes/search": lambda qs: bridge.memory.search_notes(_qs(qs, "q")),
        "/api/schedules": lambda _: bridge.scheduler.list_tasks(),
        "/api/reactions": lambda qs: {"ok": True, "sessionId": (sid := _qs(qs, "sessionId")), "reactions": bridge.get_reactions(sid)},
        "/api/pinned-messages": lambda qs: {"ok": True, "sessionId": (sid := _qs(qs, "sessionId")), "pins": bridge.get_pinned_messages(sid)},
        "/api/my-emojis": lambda _: bridge.get_my_emojis(),
        "/api/reports/read": lambda qs: _safe_call(lambda: bridge.scheduler.read_report(_qs(qs, "file")), status=404),
    }

    def _bstr(b: dict[str, Any], key: str, default: str = "") -> str:
        return str(b.get(key) or default)

    def _safe_perm_val(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except PermissionError as exc:
            return {"ok": False, "error": str(exc)}, 403
        except FileNotFoundError as exc:
            return {"ok": False, "error": str(exc)}, 404
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}, 400

    def _post_session_new(b: dict[str, Any]) -> Any:
        cwd = b.get("cwd") or bridge.default_cwd
        w, _ = bridge.acquire_worker(None, allow_spawn=True, allow_steal_idle=True)
        if w is None:
            mw = bridge.get_max_workers()
            return {"ok": False, "error": f"所有併發通道（{mw}/{mw}）皆忙碌中，請等待任一對話完成或調高併發上限"}, 409
        res = w.rpc("session/new", {"cwd": cwd, "mcpServers": []}, timeout=20.0)
        new_sid = res.get("sessionId")
        w.session_id, w.cwd = new_sid, cwd
        w.last_config_options = res.get("configOptions") or []
        bridge.current_session_id = new_sid
        bridge.last_config_options = w.last_config_options
        bridge.broadcast_pool_status()
        return {"ok": True, "workerId": w.worker_id, "pool": bridge.get_pool_status(), **res}

    def _post_video_prep_start(b: dict[str, Any]) -> Any:
        try:
            target_vp, _, _ = bridge.resolve_safe_preview_path(_bstr(b, "videoPath"))
            snap = bridge.video_prep.start_job(
                session_id=_bstr(b, "sessionId", bridge.current_session_id or "shared"),
                video_path=target_vp,
                mode=_bstr(b, "mode", "pack"),
                asr_model=_bstr(b, "asrModel", "sensevoice"),
                ocr_mode=_bstr(b, "ocrMode", "fast"),
                enable_txt2png=bool(b.get("enableTxt2png", True)),
                cancel_job_id=_bstr(b, "cancelJobId"),
                duration_sec=float(b.get("durationSec") or 0.0),
                width=int(b.get("width") or 0),
                height=int(b.get("height") or 0),
                has_subtitles=bool(b.get("hasSubtitles", False)),
            )
            return {"ok": True, "job": snap}
        except PermissionError as exc:
            return {"ok": False, "error": str(exc)}, 403
        except (FileNotFoundError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}, 400
        except Exception as exc:
            return {"ok": False, "error": str(exc)}, 500

    def _post_local_session_new(b: dict[str, Any]) -> dict[str, Any]:
        sess = bridge.local_llm.create_session(
            title=_bstr(b, "title"), model=_bstr(b, "model"), cwd=_bstr(b, "cwd", bridge.default_cwd),
        )
        bridge.current_session_id = sess["sessionId"]
        return {
            "ok": True, "sessionId": sess["sessionId"], "isLocal": True, "session": sess,
            "configOptions": bridge.local_llm.build_config_options(sess["sessionId"]),
            "pool": bridge.get_pool_status(),
        }

    def _post_claude_session_new(b: dict[str, Any]) -> dict[str, Any]:
        sess = bridge.claude_code.create_session(
            title=_bstr(b, "title"), model=_bstr(b, "model"), cwd=_bstr(b, "cwd", bridge.default_cwd),
        )
        bridge.current_session_id = sess["sessionId"]
        return {
            "ok": True, "sessionId": sess["sessionId"], "isClaude": True, "session": sess,
            "configOptions": bridge.claude_code.build_config_options(sess["sessionId"]),
            "pool": bridge.get_pool_status(),
        }

    def _post_config(b: dict[str, Any]) -> Any:
        if "configId" not in b or "value" not in b:
            return {"ok": False, "error": "Missing configId or value"}, 400
        cid, val = str(b["configId"]), str(b["value"])
        if str(b.get("workbench") or "").strip().lower() == "claude" and not b.get("sessionId"):
            if cid in ("model", "effort", "permission_mode"):
                return bridge.claude_code.set_default_config(cid, val)
            return {"ok": True, "configOptions": bridge.claude_code.build_config_options(None)}
        session_id = b.get("sessionId") or bridge.current_session_id
        if not session_id:
            return {"ok": False, "error": "No active session"}, 400
        if is_local_session_id(session_id):
            if cid in ("model", "thought_level", "local_mode"):
                return bridge.local_llm.set_session_config(session_id, cid, val)
            return {"ok": True, "configOptions": bridge.local_llm.build_config_options(session_id)}
        if is_claude_session_id(session_id):
            if cid in ("model", "effort", "permission_mode"):
                return bridge.claude_code.set_session_config(session_id, cid, val)
            return {"ok": True, "configOptions": bridge.claude_code.build_config_options(session_id)}
        w = bridge.find_worker_by_session(session_id)
        if w is None:
            return {"ok": False, "error": "Session is not attached to an active worker"}, 409
        res = w.rpc("session/set_config_option", {"sessionId": session_id, "configId": cid, "value": val}, timeout=15.0)
        if res.get("configOptions"):
            w.last_config_options = res["configOptions"]
            if session_id == bridge.current_session_id:
                bridge.last_config_options = res["configOptions"]
        try:
            bridge.sessions_store.set_session_pref(session_id, cid, val)
        except Exception:
            pass
        return {"ok": True, **res}

    def _post_profile_ui(b: dict[str, Any]) -> dict[str, Any]:
        payload = _profile_ui_payload(save_profile_ui(b, bridge.data_dir))
        bridge._broadcast("profile_ui_update", payload)
        return payload

    def _post_prompt(b: dict[str, Any]) -> Any:
        session_id = b.get("sessionId") or bridge.current_session_id
        if not session_id:
            return {"ok": False, "error": "No active session"}, 400
        blocks = b.get("prompt") or []
        if not blocks:
            return {"ok": False, "error": "Empty prompt"}, 400
        inject_mem = bool(b.get("injectMemory", False))
        if is_local_session_id(session_id):
            out = bridge.local_llm.submit_prompt(session_id, blocks, inject_memory=inject_mem, cwd=_bstr(b, "cwd", bridge.default_cwd))
        elif is_claude_session_id(session_id):
            try:
                out = bridge.claude_code.submit_prompt(session_id, blocks, cwd=_bstr(b, "cwd", bridge.default_cwd), mode=_bstr(b, "mode", "queue"))
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}, 400
            except FileNotFoundError as exc:
                return {"ok": False, "error": str(exc)}, 404
        else:
            out = bridge.submit_prompt(session_id, blocks, mode=b.get("mode") or "queue", inject_memory=inject_mem)
        return {"ok": True, **out}

    def _post_sessions_delete(b: dict[str, Any]) -> dict[str, Any]:
        sid = _bstr(b, "sessionId")
        if is_local_session_id(sid):
            res = bridge.local_llm.delete_session(sid)
        elif is_claude_session_id(sid):
            res = bridge.claude_code.delete_session(sid)
        else:
            res = bridge.sessions_store.delete(sid, purge_disk=bool(b.get("purgeDisk", False)))
            w = bridge.find_worker_by_session(sid)
            if w is not None and w.is_idle():
                w.session_id = None
        if bridge.current_session_id == sid:
            bridge.current_session_id = None
        bridge.broadcast_pool_status()
        return res

    def _post_radar_scan(b: dict[str, Any]) -> Any:
        kw = {
            "trigger": "manual",
            "dry_run": bool(b.get("dryRun", False)),
            "force_blackout": bool(b.get("forceBlackout", False)),
            "drain_only": bool(b.get("drainOnly", False)),
        }
        if bool(b.get("sync", False)):
            return _ok_status(bridge.reddit_radar.run_scan(**kw))
        threading.Thread(target=bridge.reddit_radar.run_scan, kwargs=kw, daemon=True).start()
        return {"ok": True, "started": True, "status": bridge.reddit_radar.get_status()}

    _UNSAFE_UPLOAD_OPEN_EXTS = frozenset({".docx", ".xlsx", ".pptx", ".xml"})

    def _post_file_action(b: dict[str, Any], *, open_system: bool) -> Any:
        def _run():
            target, _, _ = bridge.resolve_safe_preview_path(_bstr(b, "path").strip())
            if open_system:
                ext = target.suffix.lower()
                if ext not in _SAFE_OPEN_SYSTEM_EXTS:
                    ext_lbl = ext or "(無副檔名)"
                    return {"ok": False, "error": f"基於安全考量，禁止直接從網頁開啟 {ext_lbl} 檔，請改用「在檔案總管開啟」"}, 403
                blobs_root = (bridge.data_dir / "uploads" / "_blobs").resolve()
                if (target == blobs_root or blobs_root in target.parents) and ext in _UNSAFE_UPLOAD_OPEN_EXTS:
                    return {"ok": False, "error": f"基於 MotW 安全考量，禁止直接從網頁開啟上傳暫存的 {ext} 檔，請改用「在檔案總管開啟」"}, 403
            norm_os = os.path.normpath(str(target))
            if open_system:
                if os.name == "nt":
                    os.startfile(norm_os)
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", norm_os])
                else:
                    subprocess.Popen(["xdg-open", norm_os])
            else:
                if os.name == "nt":
                    subprocess.Popen(["explorer", f"/select,{norm_os}"])
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", "-R", norm_os])
                else:
                    subprocess.Popen(["xdg-open", os.path.dirname(norm_os)])
            return {"ok": True, "path": str(target).replace("\\", "/")}
        try:
            return _run()
        except PermissionError as exc:
            return {"ok": False, "error": str(exc)}, 403
        except FileNotFoundError as exc:
            return {"ok": False, "error": str(exc)}, 404
        except Exception as exc:
            return {"ok": False, "error": str(exc)}, 400

    def _post_cache_ttl(b: dict[str, Any], *, rescan: bool) -> dict[str, Any]:
        fams = bridge.get_active_model_families()
        st = (
            bridge.cache_ttl.bootstrap_from_transcripts(limit_files=80, fresh_rebuild=True, active_families=fams)
            if rescan
            else bridge.cache_ttl.reset_family(_bstr(b, "family"), clear_drift_only=bool(b.get("clearDriftOnly", False)), active_families=fams)
        )
        bridge._broadcast("cache_ttl_update", st)
        return st

    def _post_bg_kill(b: dict[str, Any]) -> tuple[Any, int]:
        try:
            target_pid = int(b.get("pid", 0))
        except Exception:
            target_pid = 0
        return _ok_status(kill_bg_process(target_pid, workspace_hint=bridge.default_cwd, data_dir=bridge.data_dir))

    def _post_handoff_dismiss(b: dict[str, Any]) -> dict[str, Any]:
        pid = _bstr(b, "proposalId")
        with bridge.handoff_lock:
            bridge.pending_proposals.pop(pid, None)
        bridge._broadcast("handoff_resolved", {"id": pid})
        return {"ok": True, "id": pid}

    def _post_cancel(b: dict[str, Any]) -> dict[str, Any]:
        sid = b.get("sessionId") or bridge.current_session_id
        if is_local_session_id(sid):
            bridge.local_llm.cancel_turn(sid)
        elif is_claude_session_id(sid):
            bridge.claude_code.cancel_turn(sid)
        else:
            bridge.cancel_active_turn(sid)
        return {"ok": True}

    def _post_reactions(b: dict[str, Any]) -> dict[str, Any]:
        sid, msg_key = _bstr(b, "sessionId"), _bstr(b, "msgKey")
        emojis = b.get("emojis") if isinstance(b.get("emojis"), list) else []
        sess_r = bridge.set_message_reactions(sid, msg_key, emojis)
        return {"ok": True, "sessionId": sid, "msgKey": msg_key, "emojis": sess_r.get(msg_key, []), "reactions": sess_r}

    def _post_restart(_b: dict[str, Any]) -> dict[str, Any]:
        res = bridge.start()
        bridge.current_session_id = None
        return {"ok": True, "init": res}

    def _post_gemini_cfg(b: dict[str, Any]) -> dict[str, Any]:
        res = bridge.gemini_api.update_config(b)
        bridge._broadcast("personas_update", bridge.personas.get_all())
        return res

    post_json_routes: dict[str, Callable[[dict[str, Any]], Any]] = {
        "/api/session/new": _post_session_new,
        "/api/media/video_prep/start": _post_video_prep_start,
        "/api/media/video_prep/cancel": lambda b: {"ok": True, "cancelled": bridge.video_prep.cancel_job(jid := _bstr(b, "jobId")), "jobId": jid},
        "/api/local/config": lambda b: bridge.local_llm.update_config(b),
        "/api/gemini-api/config": _post_gemini_cfg,
        "/api/gemini-api/test": lambda b: bridge.gemini_api.test_connection(ping=bool(b.get("ping", True)), ping_model=_bstr(b, "model")),
        "/api/discord/config": lambda b: bridge.discord.update_config(b),
        "/api/discord/test": lambda b: bridge.discord.test_connection(override_token=_bstr(b, "botToken")),
        "/api/discord/reconnect": lambda _: bridge.discord.reconnect(),
        "/api/discord/clear-history": lambda b: bridge.discord.clear_channel_history(_bstr(b, "channelId") or None),
        "/api/discord/send": lambda b: bridge.discord.send_manual_message(
            _bstr(b, "channelId"), _bstr(b, "content"),
            reply_to_message_id=_bstr(b, "replyToId") or None,
            attachment=b.get("attachment") if isinstance(b.get("attachment"), dict) else None,
        ),
        "/api/discord/channel/sync-history": lambda b: bridge.discord.fetch_channel_messages(_bstr(b, "channelId"), limit=int(b.get("limit") or 25), merge_to_feed=True),
        "/api/discord/message/delete": lambda b: bridge.discord.delete_channel_message(_bstr(b, "channelId"), _bstr(b, "messageId")),
        "/api/discord/message/edit": lambda b: bridge.discord.edit_channel_message(_bstr(b, "channelId"), _bstr(b, "messageId"), _bstr(b, "content")),
        "/api/discord/director-note": lambda b: (
            bridge.discord.clear_director_notes(_bstr(b, "channelId"))
            if b.get("clear")
            else bridge.discord.inject_director_note(_bstr(b, "channelId"), _bstr(b, "note"), persist=bool(b.get("persist", False)))
        ),
        "/api/discord/channel/mute": lambda b: bridge.discord.set_channel_muted(_bstr(b, "channelId"), bool(b.get("muted", True))),
        "/api/discord/draft/approve": lambda b: bridge.discord.approve_draft(_bstr(b, "draftId"), edited_text=b.get("content") if "content" in b else None),
        "/api/discord/draft/reject": lambda b: bridge.discord.reject_draft(_bstr(b, "draftId")),
        "/api/discord/persona/init": lambda b: bridge.discord.init_external_persona_template(pack_id=_bstr(b, "packId", "custom"), display_name=_bstr(b, "displayName", "custom")),
        "/api/discord/server-policy": lambda b: bridge.discord.update_server_policy(_bstr(b, "guildId"), b),
        "/api/discord/allowlist": lambda b: bridge.discord.manage_listen_allowlist(
            action=_bstr(b, "action", "add"), user_id=_bstr(b, "userId"), name=_bstr(b, "name"), reason=_bstr(b, "reason"),
            enabled=b.get("enabled") if "enabled" in b else None, blocked=b.get("blocked") if "blocked" in b else None, source="owner",
        ),
        "/api/local/session/new": _post_local_session_new,
        "/api/claude/session/new": _post_claude_session_new,
        "/api/config": _post_config,
        "/api/shell/exec": lambda b: _exec_bang_command(
            _bstr(b, "command"),
            _bstr(b, "cwd"),
            bridge.default_cwd,
            b.get("timeout"),
        ),
        "/api/settings": lambda b: bridge.update_settings(b),
        "/api/profile/ui": _post_profile_ui,
        "/api/upload": lambda b: _safe_perm_val(lambda: bridge.save_uploaded_file(
            session_id=_bstr(b, "sessionId", bridge.current_session_id or "shared"),
            filename=_bstr(b, "name", "attachment.bin"), data_b64=_bstr(b, "dataBase64"), mime_type=_bstr(b, "mimeType"),
        )),
        "/api/handoff/execute": lambda b: _ok_status(bridge.execute_handoff(
            session_id=_bstr(b, "sessionId", bridge.current_session_id or ""), target_model=_bstr(b, "targetModel"),
            thought_level=_bstr(b, "thoughtLevel"), compact_first=bool(b.get("compactFirst", False)),
            task_prompt=_bstr(b, "taskPrompt"), reason=_bstr(b, "reason"),
            by_cat=bool(b.get("byCat", False)), proposal_id=_bstr(b, "proposalId"),
        )),
        "/api/handoff/dismiss": _post_handoff_dismiss,
        "/api/prompt": _post_prompt,
        "/api/interject": _post_prompt,
        "/api/sessions/rename": lambda b: (
            bridge.local_llm.rename_session(sid, _bstr(b, "title"))
            if is_local_session_id(sid := _bstr(b, "sessionId"))
            else (bridge.claude_code.rename_session(sid, _bstr(b, "title")) if is_claude_session_id(sid) else bridge.sessions_store.rename(sid, _bstr(b, "title")))
        ),
        "/api/sessions/pin": lambda b: bridge.sessions_store.set_pinned(_bstr(b, "sessionId"), bool(b.get("pinned", True))),
        "/api/sessions/reorder": lambda b: bridge.sessions_store.reorder(
            _bstr(b, "section"), list(b.get("order") or []),
            pin_session_id=_bstr(b, "pinSessionId"), pinned=bool(b["pinned"]) if "pinned" in b else None,
        ),
        "/api/sessions/archive": lambda b: bridge.sessions_store.set_archived(_bstr(b, "sessionId"), bool(b.get("archived", True))),
        "/api/sessions/delete": _post_sessions_delete,
        "/api/memory/node": lambda b: bridge.memory.upsert_node(b),
        "/api/memory/node/delete": lambda b: bridge.memory.delete_node(_bstr(b, "id")),
        "/api/memory/node/status": lambda b: bridge.memory.set_node_status(_bstr(b, "id"), _bstr(b, "status", "active"), reason=_bstr(b, "reason")),
        "/api/memory/verify": lambda b: bridge.memory.verify_workspace_reality(
            workspace_root=(bridge.validate_workspace_cwd(_bstr(b, "cwd").strip()) if _bstr(b, "cwd").strip() else None),
            persist=True,
        ),
        "/api/memory/dream": lambda b: bridge.memory.start_dream(trigger="manual", only_if_new=False, model=b.get("model")),
        "/api/memory/model": lambda b: bridge.memory.set_dream_model(_bstr(b, "model", "gemini-4-neon")),
        "/api/memory/notes/save": lambda b: bridge.memory.save_note(b),
        "/api/memory/notes/delete": lambda b: bridge.memory.delete_note(_bstr(b, "slug")),
        "/api/memory/notes/seed": lambda b: bridge.memory.seed_default_notes_from_graph(overwrite=bool(b.get("overwrite", False))),
        "/api/schedules/save": lambda b: bridge.scheduler.save_task(b),
        "/api/schedules/delete": lambda b: bridge.scheduler.delete_task(_bstr(b, "id")),
        "/api/schedules/run": lambda b: bridge.scheduler.run_task_now(_bstr(b, "id"), trigger="manual"),
        "/api/ops/audit": lambda b: bridge.ops.run_audit(trigger="manual", auto_rotate=bool(b.get("autoRotate", True))),
        "/api/personas/user": lambda b: bridge.personas.update_user_profile(b),
        "/api/personas/user/refresh": lambda b: bridge.personas.refresh_user_profile_async(model=_bstr(b, "model", "gemini-4-neon-medium")),
        "/api/personas/cat": lambda b: bridge.personas.update_cat(_bstr(b, "catId"), b),
        "/api/personas/cat/refresh": lambda b: bridge.personas.refresh_cat_self_portrait_async(_bstr(b, "catId")),
        "/api/personas/diary/write": lambda b: bridge.personas.start_diary_async(_bstr(b, "catId"), trigger="manual"),
        "/api/personas/sticky": lambda b: bridge.personas.add_sticky_note(_bstr(b, "targetCatId"), _bstr(b, "fromId", "master"), _bstr(b, "text")),
        "/api/personas/scratchpad": lambda b: (
            bridge.personas.clear_scratchpad(_bstr(b, "catId"))
            if _bstr(b, "action", "add").strip().lower() == "clear"
            else bridge.personas.append_scratchpad(_bstr(b, "catId"), _bstr(b, "text"), _bstr(b, "chatRef"))
        ),
        "/api/personas/bedtime/run": lambda b: bridge.personas.start_bedtime_chat_async(trigger="manual", extra_topic=_bstr(b, "topic")),
        "/api/chatrooms/create": lambda b: bridge.chatrooms.create_group(
            name=_bstr(b, "name"), members=list(b.get("members") or []),
            emoji=_bstr(b, "emoji", "💬"), style=_bstr(b, "style", "life"), description=_bstr(b, "description"),
        ),
        "/api/chatrooms/update": lambda b: bridge.chatrooms.update_group(
            room_id=_bstr(b, "roomId"), name=b.get("name"), members=b.get("members"),
            emoji=b.get("emoji"), style=b.get("style"), description=b.get("description"),
        ),
        "/api/chatrooms/delete": lambda b: bridge.chatrooms.delete_group(_bstr(b, "roomId")),
        "/api/chatrooms/upload": lambda b: _safe_perm_val(lambda: bridge.chatrooms.save_attachment(
            room_id=_bstr(b, "roomId", "pub_lounge"), filename=_bstr(b, "name", "image.png"),
            data_b64=_bstr(b, "dataBase64"), mime_type=_bstr(b, "mimeType"),
        )),
        "/api/chatrooms/dm/open": lambda b: _safe_call(lambda: bridge.chatrooms.open_or_create_p2p(_bstr(b, "catA"), _bstr(b, "catB")), (ValueError,), 400),
        "/api/chatrooms/dm/post": lambda b: _safe_call(lambda: bridge.chatrooms.dm_post(
            from_cat=_bstr(b, "fromCat"), to_cat=_bstr(b, "toCat"), text=_bstr(b, "text"),
            quiet=bool(b.get("quiet", False)), hop=int(b.get("hop") or 0),
            max_hops=int(b["maxHops"]) if b.get("maxHops") is not None else 2,
            attachments=b.get("attachments"), origin_room_id=_bstr(b, "originRoomId"), origin_room_name=_bstr(b, "originRoomName"),
        ), (ValueError,), 400),
        "/api/chatrooms/send": lambda b: bridge.chatrooms.send_message(
            room_id=_bstr(b, "roomId"), text=_bstr(b, "text"), reply_to=b.get("replyTo"),
            attachments=b.get("attachments"), p2p_mode=_bstr(b, "p2pMode", "topic"),
        ),
        "/api/chatrooms/nudge": lambda b: bridge.chatrooms.nudge_room(room_id=_bstr(b, "roomId"), cat_id=_bstr(b, "catId")),
        "/api/chatrooms/cancel": lambda b: bridge.chatrooms.cancel_room(_bstr(b, "roomId")),
        "/api/chatrooms/handoff": lambda b: bridge.chatrooms.build_handoff(room_id=_bstr(b, "roomId"), count=int(b.get("count") or 8)),
        "/api/chatrooms/dm/memory/config": lambda b: _safe_call(lambda: bridge.chatrooms.update_dm_memory_config(
            room_id=_bstr(b, "roomId"), preset=b.get("preset") if "preset" in b else None,
            enabled=b.get("enabled") if "enabled" in b else None,
        ), (KeyError, ValueError), 400),
        "/api/chatrooms/dm/memory/compress": lambda b: _safe_call(lambda: bridge.chatrooms.compress_dm_memory_now(_bstr(b, "roomId")), (KeyError, ValueError), 400),
        "/api/chatrooms/dm/memory/retire": lambda b: _safe_call(lambda: bridge.chatrooms.retire_dm_hot_session(_bstr(b, "roomId")), (KeyError, ValueError), 400),
        "/api/chatrooms/dm/memory/clear": lambda b: _safe_call(lambda: bridge.chatrooms.clear_dm_memory_capsule(
            _bstr(b, "roomId"), also_retire=bool(b.get("alsoRetire", True)),
        ), (KeyError, ValueError), 400),
        "/api/interject/cancel": lambda b: {"ok": True, "queue": bridge.remove_queued_item(str(b["id"]))},
        "/api/interject/promote": lambda b: {"ok": True, "queue": bridge.promote_queued_item(str(b["id"]))},
        "/api/cancel": _post_cancel,
        "/api/bg-processes/kill": _post_bg_kill,
        "/api/permission": lambda b: {"ok": bridge.resolve_permission(str(b["permId"]), b.get("optionId"))},
        "/api/auth/switch": lambda b: bridge.start_auth_switch(method_id=_bstr(b, "methodId", "oauth-personal"), logout_only=bool(b.get("logoutOnly", False))),
        "/api/auth/code": lambda b: bridge.submit_auth_code(_bstr(b, "code")),
        "/api/auth/cancel": lambda _: bridge.cancel_auth_switch(),
        "/api/radar/config": lambda b: bridge.reddit_radar.update_config(b),
        "/api/radar/adapters/save": lambda b: _ok_status(bridge.reddit_radar.save_adapter(b)),
        "/api/radar/adapters/toggle": lambda b: _ok_status(bridge.reddit_radar.toggle_adapter(_bstr(b, "id"), bool(b.get("enabled", True)))),
        "/api/radar/adapters/delete": lambda b: _ok_status(bridge.reddit_radar.delete_adapter(_bstr(b, "id"))),
        "/api/radar/adapters/test": lambda b: _ok_status(bridge.reddit_radar.test_adapter_cdp(b)),
        "/api/handoff/requests/create": lambda b: _ok_status(bridge.handoff_queue.create_request(b)),
        "/api/handoff/requests/status": lambda b: _ok_status(bridge.handoff_queue.update_status(_bstr(b, "id"), _bstr(b, "status"))),
        "/api/handoff/requests/delete": lambda b: _ok_status(bridge.handoff_queue.delete_request(_bstr(b, "id"))),
        "/api/handoff/requests/open-dir": lambda b: _ok_status(bridge.handoff_queue.open_folder(_bstr(b, "id"))),
        "/api/cache-ttl/reset": lambda b: _post_cache_ttl(b, rescan=False),
        "/api/cache-ttl/rescan": lambda b: _post_cache_ttl(b, rescan=True),
        "/api/radar/scan": _post_radar_scan,
        "/api/radar/browser/detect": lambda b: (
            bridge.reddit_radar.detect_installed_browsers()
            if b.get("confirmed") is True
            else ({"ok": False, "error": "需要使用者明確確認後才會檢查本機瀏覽器"}, 400)
        ),
        "/api/radar/browser/launch": lambda b: (
            _ok_status(bridge.reddit_radar.launch_isolated_browser(_bstr(b, "browserId").strip().lower()))
            if b.get("confirmed") is True
            else ({"ok": False, "error": "需要使用者明確確認後才會開啟獨立設定檔瀏覽器"}, 400)
        ),
        "/api/file/reveal": lambda b: _post_file_action(b, open_system=False),
        "/api/file/open-system": lambda b: _post_file_action(b, open_system=True),
        "/api/reactions": _post_reactions,
        "/api/pinned-messages": lambda b: _safe_call(
            lambda: {
                "ok": True,
                "sessionId": (sid := _bstr(b, "sessionId")),
                "pins": bridge.update_pinned_message(
                    sid,
                    _bstr(b, "action") or "toggle",
                    b.get("item") if isinstance(b.get("item"), dict) else {"msgKey": _bstr(b, "msgKey")},
                ),
            }
        ),
        "/api/my-emojis": lambda b: (
            bridge.save_my_emojis(b["merge"], merge_front=True)
            if isinstance(b.get("merge"), list)
            else bridge.save_my_emojis(b.get("emojis") if isinstance(b.get("emojis"), list) else [], merge_front=False)
        ),
        "/api/my-emojis/rescan": lambda b: bridge.rescan_my_emojis(replace=bool((b or {}).get("replace"))),
        "/api/restart": _post_restart,
    }

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def end_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            super().end_headers()

        def _send_bytes(self, data: bytes, ctype: str, cache_control: str = "no-store") -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_control)
            self.end_headers()
            self.wfile.write(data)

        def _send_file_range(self, fpath: Path, mime: str, cache_control: str = "no-store") -> None:
            total_size = fpath.stat().st_size
            range_hdr = (self.headers.get("Range") or "").strip()
            start, end, is_partial = 0, max(0, total_size - 1), False
            if range_hdr.lower().startswith("bytes=") and total_size > 0:
                spec = range_hdr[6:].split(",", 1)[0].strip()
                if "-" in spec:
                    s_part, e_part = spec.split("-", 1)
                    if s_part == "" and e_part:
                        start, end, is_partial = max(0, total_size - int(e_part)), total_size - 1, True
                    elif s_part != "":
                        start = int(s_part)
                        end = min(int(e_part) if e_part else (total_size - 1), total_size - 1)
                        is_partial = True
                if is_partial and (start < 0 or start > end or start >= total_size):
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{total_size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            content_len = (end - start + 1) if total_size > 0 else 0
            if is_partial:
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
            else:
                self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(content_len))
            self.send_header("Cache-Control", cache_control)
            base_mime = (mime or "").split(";", 1)[0].strip().lower()
            if fpath.suffix.lower() in _SANDBOX_MEDIA_EXTS or base_mime in _SANDBOX_MEDIA_MIMES:
                safe_fn = re.sub(r"[^A-Za-z0-9._-]+", "_", fpath.name) or "download"
                self.send_header("Content-Disposition", f'attachment; filename="{safe_fn}"')
                self.send_header("Content-Security-Policy", "sandbox")
            self.end_headers()
            if content_len > 0:
                with fpath.open("rb") as fh:
                    if start > 0:
                        fh.seek(start)
                    rem = content_len
                    while rem > 0:
                        chunk = fh.read(min(256 * 1024, rem))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        rem -= len(chunk)

        def _send_route_result(self, result: Any) -> None:
            if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], int):
                self._send_json(result[0], status=result[1])
            else:
                self._send_json(result)

        def _send_json(self, data: Any, status: int = 200, *, close: bool = False) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            force_close = bool(close)
            if not force_close and getattr(self, "command", "") == "POST" and not getattr(self, "_body_consumed", False):
                try:
                    clen = int(self.headers.get("Content-Length") or "0")
                except Exception:
                    clen = 1
                if clen > 0 or bool(self.headers.get("Transfer-Encoding")):
                    force_close = True
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            if force_close:
                self.close_connection = True
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _check_origin_and_host(self) -> bool:
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            host_ok = host_hdr in valid_hosts
            if not host_ok and host_hdr.endswith(":443") and host_hdr[:-4] in valid_hosts:
                host_ok = True
            elif not host_ok and host_hdr.endswith(":80") and host_hdr[:-3] in valid_hosts:
                host_ok = True
            if not host_ok:
                self._send_json({"ok": False, "error": "Forbidden Host"}, status=403)
                return False
            origin_hdr = (self.headers.get("Origin") or "").strip()
            if origin_hdr:
                norm_origin = _normalize_origin_header(origin_hdr)
                if not norm_origin or norm_origin not in valid_origins:
                    self._send_json({"ok": False, "error": "Forbidden Origin"}, status=403)
                    return False
            return True

        def _check_post_security(self) -> bool:
            if not self._check_origin_and_host():
                return False
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json({"ok": False, "error": "Content-Type must be application/json"}, status=415)
                return False
            req_token = (self.headers.get("X-AGY-Token") or "").strip()
            if not secrets.compare_digest(req_token, token):
                self._send_json({"ok": False, "error": "Invalid or missing CSRF token"}, status=403)
                return False
            return True

        def _read_json(self) -> dict[str, Any]:
            length_raw = self.headers.get("Content-Length", "0")
            length = int(length_raw)
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValueError(f"Request body too large (max {MAX_BODY_BYTES} bytes)")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            self._body_consumed = True
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            if not self._check_origin_and_host():
                return
            parsed = urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html", "/claude", "/claude/"):
                html_text = (HERE / "index.html").read_text(encoding="utf-8")
                meta_tag = f'<meta name="agy-csrf" content="{token}" />\n'
                if "</head>" in html_text:
                    html_text = html_text.replace("</head>", meta_tag + "</head>", 1)
                data = html_text.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", "object-src 'none'; frame-ancestors 'none'; base-uri 'self'")
                self.end_headers()
                self.wfile.write(data)
                return

            if path.startswith("/static/"):
                rel = path[len("/static/"):].lstrip("/")
                if not rel or ".." in rel.split("/") or "\\" in rel:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                static_root = (HERE / "static").resolve()
                fpath = (static_root / rel).resolve()
                if static_root not in fpath.parents or not fpath.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                ext = fpath.suffix.lower()
                cache_ctl = "public, max-age=300" if ext in (".png", ".jpg", ".jpeg", ".webp", ".svg") else "no-store"
                self._send_bytes(fpath.read_bytes(), _STATIC_MIME.get(ext, "application/octet-stream"), cache_ctl)
                return

            if path in get_json_routes:
                self._send_route_result(get_json_routes[path](parse_qs(parsed.query)))
                return

            if path == "/api/local/media":
                qs = parse_qs(parsed.query)
                try:
                    fpath = bridge.local_llm.resolve_media_path(_qs(qs, "sessionId"), _qs(qs, "file"))
                    self._send_file_range(fpath, _IMG_MIME.get(fpath.suffix.lower(), "application/octet-stream"), cache_control="private, no-store")
                except FileNotFoundError:
                    self.send_error(HTTPStatus.NOT_FOUND)
                except Exception:
                    self.send_error(HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/media":
                qs = parse_qs(parsed.query)
                sid = _qs(qs, "sessionId")
                fname = Path(_qs(qs, "file")).name
                from telemetry import BRAIN_ROOT, SAFE_SESSION_RE
                if not SAFE_SESSION_RE.match(sid) or not fname:
                    self.send_error(HTTPStatus.BAD_REQUEST)
                    return
                base = (BRAIN_ROOT / sid / ".user_uploaded").resolve()
                fpath = (base / fname).resolve()
                if base not in fpath.parents or not fpath.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self._send_file_range(fpath, _IMG_MIME.get(fpath.suffix.lower(), "application/octet-stream"), cache_control="private, no-store")
                return

            if path == "/api/file/raw":
                qs = parse_qs(parsed.query)
                try:
                    target, _, _ = bridge.resolve_safe_preview_path(_qs(qs, "path"))
                    ctype = _RAW_MEDIA_MIME.get(target.suffix.lower())
                    if not ctype:
                        self.send_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                        return
                    self._send_file_range(target, ctype, cache_control="no-store")
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                except PermissionError:
                    self.send_error(HTTPStatus.FORBIDDEN)
                except FileNotFoundError:
                    self.send_error(HTTPStatus.NOT_FOUND)
                except Exception:
                    self.send_error(HTTPStatus.BAD_REQUEST)
                return

            if path.startswith("/api/chatrooms/media/"):
                rel_parts = path[len("/api/chatrooms/media/"):].split("/")
                if len(rel_parts) != 2:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                try:
                    from urllib.parse import unquote
                    fpath, mime = bridge.chatrooms.resolve_media_file(unquote(rel_parts[0]), unquote(rel_parts[1]))
                    self._send_file_range(fpath, mime, cache_control="private, max-age=3600")
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                except FileNotFoundError:
                    self.send_error(HTTPStatus.NOT_FOUND)
                except Exception:
                    self.send_error(HTTPStatus.BAD_REQUEST)
                return

            if parsed.path == "/api/file/preview":
                qs = parse_qs(parsed.query)
                raw_p = (qs.get("path") or [""])[0]
                try:
                    target, s_line, e_line = bridge.resolve_safe_preview_path(raw_p)
                    ext = target.suffix.lower()
                    st = target.stat()
                    size = st.st_size
                    mtime = int(st.st_mtime)
                    norm_path = str(target).replace("\\", "/")
                    parent_dir = str(target.parent).replace("\\", "/")

                    if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".bmp", ".ico"):
                        self._send_json({
                            "ok": True, "kind": "image", "name": target.name,
                            "path": norm_path, "parentDir": parent_dir, "ext": ext,
                            "size": size, "mtime": mtime,
                        })
                        return
                    if ext in (".mp4", ".webm", ".mov", ".m4v"):
                        self._send_json({
                            "ok": True, "kind": "video", "name": target.name,
                            "path": norm_path, "parentDir": parent_dir, "ext": ext,
                            "size": size, "mtime": mtime,
                        })
                        return
                    if ext in (".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac"):
                        self._send_json({
                            "ok": True, "kind": "audio", "name": target.name,
                            "path": norm_path, "parentDir": parent_dir, "ext": ext,
                            "size": size, "mtime": mtime,
                        })
                        return
                    if ext == ".pdf":
                        self._send_json({
                            "ok": True, "kind": "pdf", "name": target.name,
                            "path": norm_path, "parentDir": parent_dir, "ext": ext,
                            "size": size, "mtime": mtime,
                        })
                        return

                    lower_name = target.name.lower()
                    if ext in (".zip", ".whl", ".jar") or lower_name.endswith((".tar.gz", ".tgz", ".tar")):
                        entries = []
                        total_cnt = 0
                        total_uncomp = 0
                        archive_err = ""
                        try:
                            if ext in (".zip", ".whl", ".jar"):
                                import zipfile
                                with zipfile.ZipFile(target, "r") as zf:
                                    infos = zf.infolist()
                                    total_cnt = len(infos)
                                    for zi in infos[:MAX_ARCHIVE_INSPECT_MEMBERS]:
                                        total_uncomp += int(zi.file_size or 0)
                                        if len(entries) < 300:
                                            entries.append({
                                                "name": zi.filename,
                                                "size": int(zi.file_size or 0),
                                                "compressedSize": int(zi.compress_size or 0),
                                                "isDir": zi.is_dir(),
                                            })
                            else:
                                import tarfile
                                with tarfile.open(target, "r:*") as tf:
                                    while total_cnt < MAX_ARCHIVE_INSPECT_MEMBERS:
                                        m = tf.next()
                                        if m is None:
                                            break
                                        total_cnt += 1
                                        total_uncomp += int(m.size or 0)
                                        if len(entries) < 300:
                                            entries.append({
                                                "name": m.name,
                                                "size": int(m.size or 0),
                                                "compressedSize": 0,
                                                "isDir": m.isdir(),
                                            })
                                    if total_cnt >= MAX_ARCHIVE_INSPECT_MEMBERS:
                                        archive_err = f"已達預覽掃描上限（前 {MAX_ARCHIVE_INSPECT_MEMBERS} 筆）"
                        except Exception as zexc:
                            archive_err = str(zexc)
                        self._send_json({
                            "ok": True, "kind": "archive", "name": target.name,
                            "path": norm_path, "parentDir": parent_dir, "ext": ext,
                            "size": size, "mtime": mtime,
                            "archiveEntries": entries,
                            "archiveTotalCount": total_cnt,
                            "archiveTotalSize": total_uncomp,
                            "archiveTruncated": total_cnt > len(entries),
                            "archiveError": archive_err,
                        })
                        return

                    max_bytes = 524_288
                    with open(target, "rb") as fh:
                        raw_bytes = fh.read(max_bytes + 1)
                    truncated = len(raw_bytes) > max_bytes
                    sample = raw_bytes[:max_bytes]

                    known_binary_exts = {
                        ".exe", ".dll", ".pyd", ".so", ".dylib", ".bin", ".dat",
                        ".db", ".sqlite", ".sqlite3", ".pyc", ".pyo", ".class",
                        ".7z", ".rar", ".gz", ".bz2", ".xz", ".iso",
                        ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
                        ".ttf", ".otf", ".woff", ".woff2", ".eot",
                        ".pt", ".pth", ".onnx", ".safetensors", ".gguf", ".ckpt",
                    }
                    head = sample[:8192]
                    is_binary = ext in known_binary_exts or (b"\x00" in head)
                    if not is_binary and head:
                        # Check ratio of suspicious control chars (excluding tab/lf/cr/ff/esc)
                        ctrl = sum(1 for b in head if b < 32 and b not in (9, 10, 12, 13, 27))
                        if (ctrl / len(head)) > 0.15:
                            is_binary = True
                    if is_binary:
                        self._send_json({
                            "ok": True, "kind": "binary", "name": target.name,
                            "path": norm_path, "parentDir": parent_dir, "ext": ext,
                            "size": size, "mtime": mtime,
                        })
                        return

                    text = sample.decode("utf-8", errors="replace")
                    lines_cnt = text.count("\n") + 1
                    if ext in (".md", ".markdown"):
                        kind = "markdown"
                    elif ext in (".html", ".htm"):
                        kind = "html"
                    else:
                        kind = "code"
                    self._send_json({
                        "ok": True,
                        "kind": kind,
                        "name": target.name,
                        "path": norm_path,
                        "parentDir": parent_dir,
                        "ext": ext,
                        "size": size,
                        "mtime": mtime,
                        "totalLines": lines_cnt,
                        "startLine": s_line,
                        "endLine": e_line,
                        "truncated": truncated,
                        "content": text,
                    })
                except PermissionError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=403)
                except FileNotFoundError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=404)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                return

            if parsed.path == "/api/history":
                qs = parse_qs(parsed.query)
                sid = (qs.get("sessionId") or [bridge.current_session_id or ""])[0]
                before_raw = (qs.get("before") or [""])[0]
                before = int(before_raw) if before_raw.isdigit() else None
                limit = int((qs.get("limit") or ["25"])[0])
                try:
                    if is_local_session_id(sid):
                        self._send_json(bridge.local_llm.get_history(sid, before=before, limit=limit))
                        return
                    if is_claude_session_id(sid):
                        self._send_json(bridge.claude_code.get_history(sid, before=before, limit=limit))
                        return
                    hist = bridge.telemetry.get_history(sid, before=before, limit=limit)
                    items = [dict(it) for it in (hist.get("items") or [])]
                    aa_logs = bridge.get_auto_approve_logs(sid)
                    if aa_logs and items:
                        def _norm_sig(raw_in: Any, title: str = "") -> str:
                            s = ""
                            if isinstance(raw_in, dict):
                                s = str(
                                    raw_in.get("CommandLine")
                                    or raw_in.get("Path")
                                    or raw_in.get("query")
                                    or ""
                                )
                            elif isinstance(raw_in, str):
                                s = raw_in
                            if not s:
                                s = str(title or "")
                            if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
                                try:
                                    unq = json.loads(s)
                                    if isinstance(unq, str):
                                        s = unq
                                except Exception:
                                    pass
                            return re.sub(r"\s+", " ", s).strip()[:120]

                        # Build queue of auto-approve signatures to match exact tool cards in-place
                        by_sig: dict[str, list[dict[str, Any]]] = {}
                        for r in aa_logs:
                            sig = _norm_sig(r.get("rawInput"), r.get("title") or "")
                            if sig:
                                by_sig.setdefault(sig, []).append(r)

                        new_items: list[dict[str, Any]] = []
                        for it in items:
                            if it.get("role") == "ai" and it.get("tools"):
                                new_tools: list[dict[str, Any]] = []
                                by_tid: dict[str, dict[str, Any]] = {}
                                for tc in it["tools"]:
                                    tc_copy = dict(tc)
                                    sig = _norm_sig(tc_copy.get("rawInput"), tc_copy.get("title") or "")
                                    hit = None
                                    if sig and by_sig.get(sig):
                                        hit = by_sig[sig].pop(0)
                                    elif sig:
                                        # Prefix fallback for slightly truncated titles
                                        for k, lst in by_sig.items():
                                            if lst and (k.startswith(sig[:60]) or sig.startswith(k[:60])):
                                                hit = lst.pop(0)
                                                break
                                    if hit:
                                        tc_copy["autoApproved"] = True
                                        tc_copy["autoApproveAt"] = hit.get("at") or ""
                                        tc_copy["autoApproveOption"] = hit.get("optionName") or "allow"
                                    if tc_copy.get("toolCallId"):
                                        by_tid[str(tc_copy["toolCallId"])] = tc_copy
                                    new_tools.append(tc_copy)
                                new_segs = None
                                if it.get("segments"):
                                    new_segs = []
                                    t_idx = 0
                                    for seg in it["segments"]:
                                        if seg.get("kind") == "tool":
                                            orig_t = seg.get("tool") or {}
                                            tid = str(orig_t.get("toolCallId") or "")
                                            rep = by_tid.get(tid) or (new_tools[t_idx] if t_idx < len(new_tools) else dict(orig_t))
                                            t_idx += 1
                                            new_segs.append({"kind": "tool", "tool": rep})
                                        else:
                                            new_segs.append(seg)
                                it = {**it, "tools": new_tools, **({"segments": new_segs} if new_segs is not None else {})}
                            new_items.append(it)
                        hist = {**hist, "items": new_items}
                    self._send_json(hist)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                return

            if parsed.path == "/events":
                try:
                    q = bridge.subscribe()
                except RuntimeError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=503)
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                try:
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            msg = q.get(timeout=15.0)
                            if msg is None:
                                break
                            chunk = f"data: {msg}\n\n".encode("utf-8")
                        except queue.Empty:
                            chunk = b": keepalive\n\n"
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    bridge.unsubscribe(q)
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            self._body_consumed = False
            if self.headers.get("Transfer-Encoding"):
                self._send_json({"ok": False, "error": "Transfer-Encoding is not supported"}, status=501, close=True)
                return
            cl_all = self.headers.get_all("Content-Length") or []
            if len(cl_all) > 1:
                self._send_json({"ok": False, "error": "Duplicate Content-Length headers"}, status=400, close=True)
                return
            parsed = urlparse(self.path)
            if parsed.path == "/api/upload/raw":
                if not self._check_origin_and_host():
                    return
                req_token = (self.headers.get("X-AGY-Token") or "").strip()
                if not secrets.compare_digest(req_token, token):
                    self._send_json({"ok": False, "error": "Invalid or missing CSRF token"}, status=403)
                    return
                try:
                    from urllib.parse import unquote
                    clen = int(self.headers.get("Content-Length") or "0")
                    if clen < 0 or clen > MAX_RAW_UPLOAD_BYTES:
                        self._send_json({"ok": False, "error": f"檔案大小超過 {MAX_RAW_UPLOAD_BYTES // (1024 * 1024)} MB 上限"}, status=413, close=True)
                        return
                    sid = unquote(self.headers.get("X-Session-Id") or "") or bridge.current_session_id or "shared"
                    fname = unquote(self.headers.get("X-File-Name") or "") or "attachment.bin"
                    fmime = unquote(self.headers.get("X-File-Mime") or "") or "application/octet-stream"
                    res = bridge.save_uploaded_stream(
                        session_id=sid,
                        filename=fname,
                        rfile=self.rfile,
                        content_length=clen,
                        mime_type=fmime,
                    )
                    self._body_consumed = True
                    self._send_json(res)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                except PermissionError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=403)
                except Exception:
                    traceback.print_exc(file=sys.stderr)
                    self._send_json({"ok": False, "error": "Internal server error"}, status=500)
                return

            if parsed.path == "/api/chatrooms/upload_raw":
                if not self._check_origin_and_host():
                    return
                req_token = (self.headers.get("X-AGY-Token") or "").strip()
                if not secrets.compare_digest(req_token, token):
                    self._send_json({"ok": False, "error": "Invalid or missing CSRF token"}, status=403)
                    return
                try:
                    from urllib.parse import unquote
                    clen = int(self.headers.get("Content-Length") or "0")
                    if clen < 0 or clen > MAX_RAW_UPLOAD_BYTES:
                        self._send_json({"ok": False, "error": f"檔案大小超過 {MAX_RAW_UPLOAD_BYTES // (1024 * 1024)} MB 上限"}, status=413, close=True)
                        return
                    rid = unquote(self.headers.get("X-Room-Id") or "") or "pub_lounge"
                    fname = unquote(self.headers.get("X-File-Name") or "") or "attachment.bin"
                    fmime = unquote(self.headers.get("X-File-Mime") or "") or "application/octet-stream"
                    res = bridge.chatrooms.save_attachment_stream(
                        room_id=rid,
                        filename=fname,
                        rfile=self.rfile,
                        content_length=clen,
                        mime_type=fmime,
                    )
                    self._body_consumed = True
                    self._send_json(res)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                except PermissionError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=403)
                except Exception:
                    traceback.print_exc(file=sys.stderr)
                    self._send_json({"ok": False, "error": "Internal server error"}, status=500)
                return

            if not self._check_post_security():
                return
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json({"ok": False, "error": f"Invalid JSON: {exc}"}, status=400)
                return

            try:
                if parsed.path in post_json_routes:
                    b = body if isinstance(body, dict) else {}
                    self._send_route_result(post_json_routes[parsed.path](b))
                    return

                if parsed.path == "/api/local/explain":
                    mode = str(body.get("mode") or "explain").strip().lower()
                    raw_text = str(body.get("text") or "").strip()[:4000]
                    question = str(body.get("question") or "").strip()[:1000]
                    source = str(body.get("source") or "").strip()[:80]
                    chat_context = str(body.get("context") or "").strip()[:4500]
                    engine_req = str(body.get("engine") or "auto").strip().lower()
                    if engine_req not in ("auto", "local", "cloud"):
                        engine_req = "auto"

                    if mode == "btw":
                        if not question:
                            self._send_json({"ok": False, "error": "請輸入要側問的問題"}, status=400)
                            return
                    elif not raw_text:
                        self._send_json({"ok": False, "error": "請先反白選取文字"}, status=400)
                        return

                    st = bridge.local_llm.get_cached_status()
                    if not st.get("enabled", True) or not st.get("online", False):
                        st = bridge.local_llm.probe_status(force=False)
                    local_online = bool(st.get("enabled", True) and st.get("online", False))

                    use_cloud = False
                    fallback_used = False
                    if engine_req == "cloud":
                        use_cloud = True
                    elif engine_req == "local":
                        if not local_online:
                            self._send_json(
                                {
                                    "ok": False,
                                    "offline": True,
                                    "localOnline": False,
                                    "error": "本地模型未連線（目前鎖定僅本地；可切到「自動」或「雲端」繼續問）",
                                }
                            )
                            return
                    else:  # auto: local-first, fallback to cloud only when no local model is online
                        if not local_online:
                            use_cloud = True
                            fallback_used = True

                    if mode == "btw":
                        sys_prompt = (
                            "你是友善精練的繁體中文（台灣用語）側問（/btw）小幫手。"
                            "這是主線對話之外的一次性旁枝快問，不需呼叫工具、不會修改檔案，請直接切中要點給出清楚、白話的回答（視複雜度 2-8 句，避免冗長前言）。\n"
                            "【查證標記規則】回答完畢後，請在最後一行單獨加上一行標記：\n"
                            "- 若內容包含你不確定、推測、近期新出現、冷門縮寫、專案/產品專名或缺乏明確出處的詞彙，請輸出：`[SEARCH_HINTS: 關鍵詞1 | 關鍵詞2]`（最多 2 組適合網路查證的精準詞）。\n"
                            "- 若所有內容皆已明確無需上網查證，請輸出：`[SEARCH_HINTS: NONE]`。"
                        )
                        ctx_block = f"【目前主線對話最近脈絡（僅供參考）】\n{chat_context}\n\n" if chat_context else ""
                        user_prompt = f"{ctx_block}【使用者 /btw 側問】\n{question}"
                    else:
                        sys_prompt = (
                            "你是友善精練的繁體中文（台灣用語）技術與語言解說小幫手。"
                            "針對使用者反白的片段直接給出清晰、白話、抓重點的回答，控制在 3-6 句內，避免冗長前言。\n"
                            "【查證標記規則】回答完畢後，請在最後一行單獨加上一行標記：\n"
                            "- 若內容包含你不確定、推測、近期新出現、冷門縮寫、專案/產品專名或缺乏明確出處的詞彙，請輸出：`[SEARCH_HINTS: 關鍵詞1 | 關鍵詞2]`（最多 2 組適合網路查證的精準詞）。\n"
                            "- 若所有內容皆已明確無需上網查證，請輸出：`[SEARCH_HINTS: NONE]`。"
                        )
                        src_line = f"（來源：{source}）\n" if source else ""
                        if mode == "translate":
                            task_line = "請把下面這段文字流暢翻譯成自然繁體中文（保留專有名詞原文於括號內）："
                        elif mode == "terms":
                            task_line = "請條列解釋下面這段文字裡的關鍵專有名詞、縮寫或技術概念（每點 1 句白話）："
                        elif mode == "custom" and question:
                            task_line = f"針對下面這段文字，請回答使用者的問題：{question}"
                        else:
                            task_line = "請用最白話的方式解釋下面這段文字的意思與重點："
                        user_prompt = f"{task_line}\n{src_line}```\n{raw_text}\n```"

                    try:
                        if use_cloud:
                            t0_cloud = time.monotonic()
                            gapi_cfg = bridge.gemini_api.get_config(mask_key=True)
                            gapi_ping_ok = bool(((gapi_cfg.get("lastTest") or {}).get("ping") or {}).get("ok"))
                            cloud_done = False
                            if bridge.gemini_api.is_ready() and gapi_ping_ok:
                                try:
                                    ans, meta = bridge.gemini_api.complete(
                                        user_prompt,
                                        system=sys_prompt,
                                        temperature=0.3,
                                        max_tokens=1024,
                                        thinking_budget=0,
                                        timeout=15.0,
                                    )
                                    meta = {
                                        "model": str(meta.get("model") or "gemini-api"),
                                        "tps": 0,
                                        "elapsedSec": round(time.monotonic() - t0_cloud, 2),
                                        "backend": "cloud",
                                    }
                                    cloud_done = True
                                except Exception:
                                    cloud_done = False
                            if not cloud_done:
                                agy_bin = bridge._find_agy()
                                full_prompt = f"{sys_prompt}\n\n{user_prompt}"
                                try:
                                    proc = subprocess.run(
                                        [
                                            agy_bin,
                                            "--disable-slash-commands",
                                            "--output-format",
                                            "text",
                                            f"--print={full_prompt}",
                                        ],
                                        stdin=subprocess.DEVNULL,
                                        capture_output=True,
                                        text=True,
                                        encoding="utf-8",
                                        errors="replace",
                                        timeout=65.0,
                                        cwd=bridge.default_cwd or str(HERE.parent),
                                        env=_build_child_env(),
                                        **bridge._popen_kwargs(),
                                    )
                                except subprocess.TimeoutExpired:
                                    raise RuntimeError("雲端側問回應逾時（65 秒），請稍後再試或切回「自動（本地優先）」")
                                if proc.returncode != 0:
                                    err_tail = (proc.stderr or proc.stdout or "").strip()[-240:]
                                    raise RuntimeError(err_tail or f"agy --print exit {proc.returncode}")
                                ans = (proc.stdout or "").strip()
                                meta = {
                                    "model": "agy-cli",
                                    "tps": 0,
                                    "elapsedSec": round(time.monotonic() - t0_cloud, 2),
                                    "backend": "cloud",
                                }
                        else:
                            ans, meta = bridge.local_llm.complete(
                                user_prompt,
                                system=sys_prompt,
                                temperature=0.3,
                                max_tokens=1024,
                                reasoning_effort="off",
                                timeout=45.0,
                            )
                            meta = {
                                "model": meta.get("model") or "",
                                "tps": meta.get("tps") or 0,
                                "elapsedSec": meta.get("elapsedSec") or 0,
                                "backend": "local",
                            }
                        raw_ans = ans.strip()
                        search_hints: list[str] = []
                        hint_match = re.search(
                            r"(?:^|\n)\s*\[SEARCH_HINTS\s*:\s*([^\]]+)\]\s*$",
                            raw_ans,
                            flags=re.IGNORECASE,
                        )
                        clean_ans = raw_ans
                        if hint_match:
                            clean_ans = raw_ans[: hint_match.start()].strip()
                            hint_body = hint_match.group(1).strip()
                            if hint_body.upper() not in {"NONE", "無", "不需要", "N/A", "NULL", "-"}:
                                for part in re.split(r"[|｜,，、;；]+", hint_body):
                                    kw = part.strip(" \"'`「」")
                                    if kw and kw.upper() != "NONE" and kw not in search_hints:
                                        search_hints.append(kw[:80])
                                search_hints = search_hints[:2]
                        # Heuristic fallback: catch hedging phrases if model omitted explicit hints
                        uncertain_re = re.compile(
                            r"(可能指|推測為|推測指|較少見|尚未明確|無法確定|不確定|可能為|疑似|特定專案|內部代號|語境下較少)"
                        )
                        has_hedging = bool(uncertain_re.search(clean_ans))
                        if has_hedging and not search_hints:
                            cand_terms = re.findall(r"\*\*([A-Za-z0-9_.\- /]{2,40})\*\*", clean_ans)
                            if not cand_terms and raw_text:
                                cand_terms = re.findall(r"\b[A-Z][A-Za-z0-9]{2,20}\b", raw_text)
                            for c in cand_terms:
                                c = c.strip()
                                if c and c not in search_hints:
                                    search_hints.append(c[:80])
                                if len(search_hints) >= 2:
                                    break
                        # Only auto-trigger local 0-quota web verification when local LLM is online
                        needs_verify = bool(local_online and (search_hints or has_hedging))
                        self._send_json(
                            {
                                "ok": True,
                                "answer": clean_ans,
                                "needsVerify": needs_verify,
                                "searchHints": search_hints,
                                "backend": "cloud" if use_cloud else "local",
                                "fallbackUsed": fallback_used,
                                "localOnline": local_online,
                                "meta": meta,
                            }
                        )
                    except Exception as exc:
                        lbl = "雲端側問" if use_cloud else "本地模型"
                        self._send_json({"ok": False, "error": f"{lbl}回覆失敗：{exc}"})
                    return

                if parsed.path == "/api/local/explain/verify":
                    raw_text = str(body.get("text") or "").strip()[:4000]
                    initial_answer = str(body.get("initialAnswer") or "").strip()[:4000]
                    question = str(body.get("question") or "").strip()[:600]
                    mode = str(body.get("mode") or "explain").strip().lower()
                    raw_hints = body.get("hints") or []
                    hints: list[str] = []
                    if isinstance(raw_hints, list):
                        for h in raw_hints:
                            kw = str(h or "").strip()[:80]
                            if kw and kw not in hints:
                                hints.append(kw)
                    hints = hints[:2]

                    if not raw_text:
                        self._send_json({"ok": False, "error": "缺少待查證原文"}, status=400)
                        return
                    st = bridge.local_llm.get_cached_status()
                    if not st.get("enabled", True) or not st.get("online", False):
                        st = bridge.local_llm.probe_status(force=False)
                    if not st.get("enabled", True) or not st.get("online", False):
                        self._send_json(
                            {
                                "ok": False,
                                "offline": True,
                                "error": "本地 Strata 未連線（0 額度保護：不自動轉扣雲端額度）",
                            }
                        )
                        return

                    try:
                        import web_search_free as wsf
                    except Exception as exc:
                        self._send_json({"ok": False, "error": f"聯網搜尋模組載入失敗：{exc}"})
                        return

                    t_start = time.monotonic()
                    all_queries: list[str] = []
                    sources_map: dict[str, dict[str, str]] = {}

                    def _run_queries(q_list: list[str]) -> str:
                        blocks: list[str] = []
                        for q in q_list[:2]:
                            q = q.strip()[:90]
                            if not q or q in all_queries:
                                continue
                            all_queries.append(q)
                            try:
                                sres = wsf.web_search(q, max_results=4, timeout_sec=7.0)
                            except Exception as se:
                                blocks.append(f"【查詢：{q}】搜尋逾時或失敗：{se}")
                                continue
                            items = sres.get("results") or []
                            if not items:
                                blocks.append(f"【查詢：{q}】未找到明確公開結果")
                                continue
                            lines = [f"【查詢：{q}】"]
                            for idx, it in enumerate(items[:4], 1):
                                title = str(it.get("title") or "").strip()[:120]
                                url = str(it.get("url") or "").strip()
                                snip = str(it.get("snippet") or "").strip()[:240]
                                eng = str(it.get("engine") or (it.get("engines") or [""])[0] or "").strip()
                                if url and url not in sources_map:
                                    sources_map[url] = {"title": title or url, "url": url, "engine": eng}
                                lines.append(f"{idx}. {title}\n   URL: {url}\n   摘要: {snip}")
                            blocks.append("\n".join(lines))
                        return "\n\n".join(blocks)

                    try:
                        # If no hints provided (e.g. manual verify click), ask Strata to pick 1-2 crisp queries first
                        if not hints:
                            q_prompt = (
                                "請從下方原文與初步回答中，挑出最需要上網查證定義、真實性或出處的 1 到 2 個搜尋關鍵詞。"
                                "只輸出一行：`[QUERIES: 關鍵詞1 | 關鍵詞2]`（優先英文專名或精準詞組，不要廢話）。\n\n"
                                f"原文：\n{raw_text[:1200]}\n\n初步回答：\n{initial_answer[:1200]}"
                            )
                            q_ans, _ = bridge.local_llm.complete(
                                q_prompt,
                                system="你是精準的搜尋關鍵詞提煉助手，只回傳指定格式。",
                                temperature=0.1,
                                max_tokens=120,
                                reasoning_effort="off",
                                timeout=20.0,
                            )
                            qm = re.search(r"\[QUERIES\s*:\s*([^\]]+)\]", q_ans, flags=re.IGNORECASE)
                            raw_q_str = qm.group(1) if qm else q_ans.strip().splitlines()[0]
                            for part in re.split(r"[|｜,，、;；]+", raw_q_str):
                                kw = part.strip(" \"'`「」[]")
                                if kw and kw.upper() != "NONE" and kw not in hints:
                                    hints.append(kw[:80])
                                if len(hints) >= 2:
                                    break
                        if not hints:
                            hints = [raw_text.replace("\n", " ").strip()[:60]]

                        evidence_r1 = _run_queries(hints)
                        rounds = 1

                        verify_sys = (
                            "你是嚴謹的繁體中文（台灣用語）事實查證與補充助手（本地 Strata，0 雲端額度）。\n"
                            "請嚴格根據提供的「真實網頁搜尋摘要」來核對「初步回答」中不確定、推測或缺乏出處的部分：\n"
                            "1. 只針對不確定／需查證／可補充出處的重點條列補正，每點簡明扼要並標明 [來源編號] 或對應名稱，不要把已經正確的內容整篇重寫。\n"
                            "2. 嚴格反幻覺：只引用搜尋摘要中明確出現的資訊；若搜尋結果沒有明確公開定義（例如可能是專案內部代號或全新名詞），請誠實寫明「公開網路查無明確定義」。\n"
                            "3. 若這輪搜尋關鍵詞不夠準確、需要換詞再查一次，請在最後一行加上 `[RETRY_SEARCH: 新關鍵詞]`；若已足夠或已查無結果，請勿加上該標記。"
                        )
                        q_ctx = f"\n使用者追問：{question}" if question else ""
                        v_prompt_1 = (
                            f"【模式】{mode}{q_ctx}\n"
                            f"【原文片段】\n{raw_text[:1800]}\n\n"
                            f"【初步回答】\n{initial_answer[:1800]}\n\n"
                            f"【第 1 輪免費聯網搜尋結果】\n{evidence_r1 or '（無搜尋結果）'}"
                        )
                        v_ans, v_meta = bridge.local_llm.complete(
                            v_prompt_1,
                            system=verify_sys,
                            temperature=0.2,
                            max_tokens=900,
                            reasoning_effort="off",
                            timeout=45.0,
                        )
                        v_text = v_ans.strip()
                        retry_m = re.search(
                            r"(?:^|\n)\s*\[RETRY_SEARCH\s*:\s*([^\]]+)\]\s*$",
                            v_text,
                            flags=re.IGNORECASE,
                        )
                        if retry_m:
                            retry_raw = retry_m.group(1).strip()
                            v_text = v_text[: retry_m.start()].strip()
                            retry_qs = [
                                p.strip(" \"'`「」")[:80]
                                for p in re.split(r"[|｜,，、;；]+", retry_raw)
                                if p.strip(" \"'`「」") and p.strip().upper() != "NONE"
                            ][:2]
                            new_qs = [q for q in retry_qs if q not in all_queries]
                            if new_qs:
                                evidence_r2 = _run_queries(new_qs)
                                rounds = 2
                                verify_sys_final = (
                                    "你是嚴謹的繁體中文（台灣用語）事實查證助手。請綜合兩輪真實網頁搜尋結果，對「初步回答」做最終簡潔查證補正。"
                                    "嚴禁編造搜尋摘要中不存在的細節；查無公開資料就誠實註明。不要輸出任何內部標籤。"
                                )
                                v_prompt_2 = (
                                    f"【原文片段】\n{raw_text[:1500]}\n\n"
                                    f"【初步回答】\n{initial_answer[:1500]}\n\n"
                                    f"【第 1 輪搜尋】\n{evidence_r1[:2400]}\n\n"
                                    f"【第 2 輪追加搜尋】\n{evidence_r2[:2400]}"
                                )
                                v_ans2, v_meta = bridge.local_llm.complete(
                                    v_prompt_2,
                                    system=verify_sys_final,
                                    temperature=0.2,
                                    max_tokens=900,
                                    reasoning_effort="off",
                                    timeout=45.0,
                                )
                                v_text = re.sub(
                                    r"(?:^|\n)\s*\[(?:RETRY_SEARCH|SEARCH_HINTS)[^\]]*\]\s*$",
                                    "",
                                    v_ans2.strip(),
                                    flags=re.IGNORECASE,
                                ).strip()

                        elapsed = round(time.monotonic() - t_start, 2)
                        self._send_json(
                            {
                                "ok": True,
                                "verification": v_text,
                                "queries": all_queries,
                                "rounds": rounds,
                                "sources": list(sources_map.values())[:6],
                                "meta": {
                                    "model": v_meta.get("model") or "",
                                    "tps": v_meta.get("tps") or 0,
                                    "elapsedSec": elapsed,
                                },
                            }
                        )
                    except Exception as exc:
                        self._send_json({"ok": False, "error": f"聯網查證失敗：{exc}"})
                    return

                if parsed.path == "/api/session/load":
                    session_id = body["sessionId"]
                    if is_claude_session_id(session_id):
                        sess = bridge.claude_code.get_session(session_id)
                        if sess is None:
                            self._send_json({"ok": False, "error": "找不到該 Claude Code 對話"}, status=404)
                            return
                        bridge.current_session_id = session_id
                        is_busy = bridge.claude_code.is_busy(session_id)
                        self._send_json(
                            {
                                "ok": True,
                                "sessionId": session_id,
                                "isClaude": True,
                                "reattachedRunning": is_busy,
                                "isBusy": is_busy,
                                "queue": bridge.claude_code.list_queue(session_id),
                                "liveTurn": bridge.claude_code.get_live_turn_snapshot(session_id) if is_busy else None,
                                "configOptions": bridge.claude_code.build_config_options(session_id),
                                "pool": bridge.get_pool_status(),
                            }
                        )
                        return
                    if is_local_session_id(session_id):
                        sess = bridge.local_llm.get_session(session_id)
                        if sess is None:
                            self._send_json({"ok": False, "error": "找不到該本地對話"}, status=404)
                            return
                        bridge.current_session_id = session_id
                        is_busy = bridge.local_llm.is_busy(session_id)
                        self._send_json(
                            {
                                "ok": True,
                                "sessionId": session_id,
                                "isLocal": True,
                                "reattachedRunning": is_busy,
                                "isBusy": is_busy,
                                "queue": bridge.local_llm.list_queue(session_id),
                                "liveTurn": bridge.local_llm.get_live_turn_snapshot(session_id) if is_busy else None,
                                "configOptions": bridge.local_llm.build_config_options(session_id),
                                "pool": bridge.get_pool_status(),
                            }
                        )
                        return
                    cwd = body.get("cwd") or bridge.default_cwd
                    w, already_bound = bridge.acquire_worker(session_id, allow_spawn=True, allow_steal_idle=True)
                    if w is None:
                        pool_snap = bridge.get_pool_status()
                        self._send_json(
                            {
                                "ok": True,
                                "sessionId": session_id,
                                "peekOnly": True,
                                "busySessionId": (pool_snap["busySessions"][0] if pool_snap["busySessions"] else ""),
                                "busySessions": pool_snap["busySessions"],
                                "queue": bridge.list_queue(session_id),
                                "pool": pool_snap,
                                "configOptions": bridge.last_config_options,
                            }
                        )
                        return

                    bridge.current_session_id = session_id
                    if already_bound:
                        w.touch()
                        if w.last_config_options:
                            bridge.last_config_options = w.last_config_options
                        with w.dispatch_lock:
                            is_busy = w.prompt_busy and (w.active_prompt_session_id == session_id)
                        self._send_json(
                            {
                                "ok": True,
                                "sessionId": session_id,
                                "workerId": w.worker_id,
                                "reattachedRunning": is_busy,
                                "isBusy": is_busy,
                                "alreadyWarm": not is_busy,
                                "queue": w.queue_snapshot(),
                                "liveTurn": w.get_live_turn_snapshot() if is_busy else None,
                                "configOptions": w.last_config_options or bridge.last_config_options,
                                "pool": bridge.get_pool_status(),
                            }
                        )
                        return

                    prefer_resume = bool(body.get("suppressReplay", True))
                    if prefer_resume:
                        with w.suppress_lock:
                            w.suppress_session_ids.add(session_id)
                    try:
                        if prefer_resume:
                            try:
                                res = w.rpc(
                                    "session/resume",
                                    {"sessionId": session_id, "cwd": cwd, "mcpServers": []},
                                    timeout=25.0,
                                )
                            except Exception:
                                res = w.rpc(
                                    "session/load",
                                    {"sessionId": session_id, "cwd": cwd, "mcpServers": []},
                                    timeout=60.0,
                                )
                        else:
                            res = w.rpc(
                                "session/load",
                                {"sessionId": session_id, "cwd": cwd, "mcpServers": []},
                                timeout=60.0,
                            )
                    finally:
                        if prefer_resume:
                            with w.suppress_lock:
                                w.suppress_session_ids.discard(session_id)
                    loaded_sid = res.get("sessionId") or session_id
                    w.session_id = loaded_sid
                    w.cwd = cwd
                    bridge.current_session_id = loaded_sid
                    if res.get("configOptions"):
                        w.last_config_options = res["configOptions"]
                        bridge.last_config_options = res["configOptions"]
                    restored_opts, restored_prefs = bridge.restore_session_prefs(
                        loaded_sid, res.get("configOptions"), worker=w
                    )
                    res["configOptions"] = restored_opts
                    bridge.broadcast_pool_status()
                    self._send_json(
                        {
                            "ok": True,
                            "sessionId": loaded_sid,
                            "workerId": w.worker_id,
                            "isBusy": False,
                            "queue": w.queue_snapshot(),
                            "restoredPrefs": restored_prefs,
                            "pool": bridge.get_pool_status(),
                            **res,
                        }
                    )
                    return

                self.send_error(HTTPStatus.NOT_FOUND)
            except PermissionError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=403)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
            except Exception:
                traceback.print_exc(file=sys.stderr)
                self._send_json({"ok": False, "error": "Internal server error"}, status=500)

    return Handler


def main() -> None:
    # Prevent `agy.exe` background auto-update helper child processes from flashing
    # OpenConsole.exe windows during headless WebUI calls (/usage, acp, cron).
    os.environ.setdefault("AGY_CLI_DISABLE_AUTO_UPDATE", "true")
    from paths_config import DEFAULT_WEBUI_HOST, DEFAULT_WEBUI_PORT
    parser = argparse.ArgumentParser(description="Antigravity CLI WebUI Demo (ACP Bridge)")
    parser.add_argument("--host", default=DEFAULT_WEBUI_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_WEBUI_PORT)
    parser.add_argument("--cwd", default=DEFAULT_CWD)
    parser.add_argument("--skip-permissions", action="store_true")
    parser.add_argument(
        "--allow-host",
        action="append",
        default=[],
        help="Extra Host/Origin to accept (e.g. a Cloudflare Tunnel or Tailscale domain); repeatable",
    )
    args = parser.parse_args()

    bind_host = str(args.host or "").strip().lower()
    if not _is_loopback_host(bind_host) and os.environ.get("AGY_ALLOW_REMOTE") != "1":
        print(
            f"[agy-webui] SECURITY ERROR: Refusing to bind to non-loopback host '{args.host}'.\n"
            "[agy-webui] AGY WebUI is a local-only tool without login authentication.\n"
            "[agy-webui] Binding to a network interface exposes local files and CLI execution to the network.\n"
            "[agy-webui] If you understand the risk (e.g., behind a VPN/reverse proxy with auth), "
            "set environment variable AGY_ALLOW_REMOTE=1 to override.",
            file=sys.stderr,
        )
        sys.exit(2)

    raw_extra_hosts = [
        part.strip()
        for raw in [os.environ.get("AGY_ALLOW_HOSTS", ""), *args.allow_host]
        for part in str(raw or "").split(",")
        if part.strip()
    ]
    valid_extra_raw: list[str] = []
    for raw_host in raw_extra_hosts:
        norm = _normalize_allowed_host(raw_host)
        if norm:
            valid_extra_raw.append(raw_host)
        else:
            print(f"[agy-webui] WARNING: Ignoring invalid --allow-host / AGY_ALLOW_HOSTS entry: {raw_host!r}", file=sys.stderr)
    allowed_hosts = _build_allowed_hosts(args.host, args.port, valid_extra_raw)
    allowed_origins = _build_allowed_origins(args.host, args.port, valid_extra_raw)

    bridge = AcpBridge(default_cwd=args.cwd, skip_permissions=args.skip_permissions)
    print(f"[agy-webui] Starting agy acp (cwd={args.cwd})...")
    info = bridge.start()
    agent = info.get("agentInfo") or {}
    print(f"[agy-webui] Connected to {agent.get('name', 'ACP')} v{agent.get('version', '?')}")
    url = f"http://{args.host}:{args.port}/"
    print(f"[agy-webui] Open in Chrome: {url}")
    if valid_extra_raw:
        print(f"[agy-webui] Allowed extra hosts: {', '.join(sorted(set(valid_extra_raw)))}")

    bridge.scheduler.start()
    bridge.reddit_radar.start()
    bridge.discord.start()
    csrf_token = secrets.token_urlsafe(24)
    server = QuietThreadingHTTPServer(
        (args.host, args.port),
        make_handler(bridge, allowed_hosts, csrf_token, allowed_origins=allowed_origins),
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[agy-webui] Shutting down...")
    finally:
        bridge.discord.stop()
        bridge.reddit_radar.stop()
        bridge.scheduler.stop()
        bridge.stop()
        server.server_close()


if __name__ == "__main__":
    main()
