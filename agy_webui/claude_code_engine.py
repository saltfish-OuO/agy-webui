# -*- coding: utf-8 -*-
"""Zero-dependency Claude Code CLI (`claude -p --output-format stream-json`) engine.

Pure Python 3.10+ stdlib. Safely degrades when `claude` CLI is not installed.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from security_utils import atomic_write_text, build_safe_child_env, redact_secrets

CLAUDE_SESSION_PREFIX = "claude_"
_SAFE_SESSION_RE = re.compile(r"^claude_[A-Za-z0-9_-]{4,64}$")
_MAX_JSONL_BYTES = 128 * 1024 * 1024      # 128 MB per CLI JSONL cap
_MAX_JSONL_LINE_CHARS = 2 * 1024 * 1024   # 2M chars per JSONL line cap
_CLI_FLAGS_FAIL_TTL_SEC = 30.0
_CLI_META_CACHE_VERSION = 1
_CLI_META_CACHE_MAX_ENTRIES = 5000
_JSONL_TS_RE = re.compile(r'"timestamp"\s*:\s*"([^"]{1,64})"')
_SKIP_JSONL_TYPE_MARKERS = (
    '"type":"progress"',
    '"type": "progress"',
    '"type":"file-history-snapshot"',
    '"type": "file-history-snapshot"',
    '"type":"queue-operation"',
    '"type": "queue-operation"',
    '"type":"system"',
    '"type": "system"',
)
_KEEP_JSONL_TYPE_MARKERS = (
    '"type":"user"',
    '"type": "user"',
    '"type":"assistant"',
    '"type": "assistant"',
    '"type":"custom-title"',
    '"type": "custom-title"',
    '"type":"summary"',
    '"type": "summary"',
)

CLAUDE_MODEL_OPTIONS: list[tuple[str, str]] = [
    ("default", "✦ Claude 預設模型"),
    ("sonnet", "✦ Claude Sonnet"),
    ("opus", "✦ Claude Opus"),
    ("haiku", "✦ Claude Haiku"),
]

CLAUDE_EFFORT_OPTIONS: list[tuple[str, str]] = [
    ("default", "預設"),
    ("low", "Low"),
    ("medium", "Medium"),
    ("high", "High"),
    ("max", "Max"),
]

_MODEL_META: dict[str, tuple[str, str]] = {
    "default": ("Claude Default", "#d97757"),
    "sonnet": ("Sonnet", "#f59e0b"),
    "opus": ("Opus", "#c084fc"),
    "haiku": ("Haiku", "#34d399"),
}


_SAFE_CLI_UUID_RE = re.compile(r"^[A-Za-z0-9_-]{8,56}$")
_XML_NOISE_RE = re.compile(
    r"<(system-reminder|local-command-caveat|local-command-stdout|command-name|command-message|command-args)[^>]*>.*?</\1>",
    re.S,
)




def _default_claude_config_dir() -> Path:
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if cfg:
        return Path(cfg)
    return Path.home() / ".claude"


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(val)) if val not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _read_claude_oauth_creds(config_dir: Path | None = None) -> dict[str, Any] | None:
    """Read local Claude Code OAuth credentials (read-only, never logged or returned to clients)."""
    env_tok = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
    if env_tok:
        return {"accessToken": env_tok, "subscriptionType": "", "rateLimitTier": "", "expiresAt": 0}

    base = config_dir if config_dir is not None else _default_claude_config_dir()
    for fname in (".credentials.json", "credentials.json"):
        p = base / fname
        if p.is_symlink() or not p.is_file():
            continue
        try:
            if not p.resolve().is_relative_to(base.resolve()):
                continue
            raw = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if isinstance(raw, dict):
            oauth = raw.get("claudeAiOauth")
            if isinstance(oauth, dict) and str(oauth.get("accessToken") or "").strip():
                return {
                    "accessToken": str(oauth.get("accessToken") or "").strip(),
                    "subscriptionType": str(oauth.get("subscriptionType") or "").strip(),
                    "rateLimitTier": str(oauth.get("rateLimitTier") or "").strip(),
                    "expiresAt": _safe_int(oauth.get("expiresAt"), 0),
                }

    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                capture_output=True,
                text=True,
                timeout=2.0,
                env=build_safe_child_env(allow_agy=False, allow_gemini=False, allow_google=False, allow_anthropic=False),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raw = json.loads(proc.stdout.strip())
                if isinstance(raw, dict):
                    oauth = raw.get("claudeAiOauth")
                    if isinstance(oauth, dict) and str(oauth.get("accessToken") or "").strip():
                        return {
                            "accessToken": str(oauth.get("accessToken") or "").strip(),
                            "subscriptionType": str(oauth.get("subscriptionType") or "").strip(),
                            "rateLimitTier": str(oauth.get("rateLimitTier") or "").strip(),
                            "expiresAt": _safe_int(oauth.get("expiresAt"), 0),
                        }
        except Exception:
            pass
    return None


def _parse_oauth_usage_buckets(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Anthropic /api/oauth/usage response into AGY-compatible quota buckets."""
    specs = [
        ("five_hour", "5h", "5h 額度", "5 小時滑動視窗額度"),
        ("seven_day", "weekly", "週額度", "7 天全模型總額度"),
        ("seven_day_sonnet", "weekly", "週 Sonnet", "7 天 Sonnet 專屬額度"),
        ("seven_day_opus", "weekly", "週 Opus", "7 天 Opus 專屬額度"),
    ]
    buckets: list[dict[str, Any]] = []
    for key, win, label, desc in specs:
        entry = payload.get(key)
        if not isinstance(entry, dict):
            continue
        util_raw = entry.get("utilization")
        if util_raw is None:
            continue
        try:
            used_pct = round(max(0.0, min(100.0, float(util_raw))), 1)
        except (TypeError, ValueError):
            continue
        rem_pct = round(max(0.0, min(100.0, 100.0 - used_pct)), 1)
        buckets.append({
            "key": key,
            "window": win,
            "label": label,
            "description": desc,
            "usedPct": used_pct,
            "remainingPct": rem_pct,
            "resetTime": str(entry.get("resets_at") or ""),
        })
    return buckets


def _extract_cli_semver(ver_str: str) -> str:
    m = re.search(r"(\d+\.\d+\.\d+)", str(ver_str or ""))
    return m.group(1) if m else "2.1.76"


def _default_claude_projects_dir() -> Path:
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if cfg:
        return Path(cfg) / "projects"
    return Path.home() / ".claude" / "projects"


def _map_model_alias(raw_model: str) -> str:
    low = str(raw_model or "").strip().lower()
    if not low or low == "default":
        return "default"
    if "opus" in low:
        return "opus"
    if "sonnet" in low:
        return "sonnet"
    if "haiku" in low:
        return "haiku"
    return "default"


def _clean_cli_user_text(raw: str) -> str:
    return _XML_NOISE_RE.sub("", str(raw or "")).strip()


def _extract_cli_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return _clean_cli_user_text(content)
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text":
                t = _clean_cli_user_text(str(blk.get("text") or ""))
                if t:
                    parts.append(t)
        return "\n".join(parts).strip()
    return ""


def _iso_from_mtime(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()


def _parse_cli_jsonl_summary(path: Path, st: os.stat_result | None = None) -> dict[str, Any] | None:
    if st is None:
        if path.is_symlink():
            return None
        try:
            st = path.stat()
        except OSError:
            return None
    if st.st_size <= 0 or st.st_size > _MAX_JSONL_BYTES:
        return None

    claude_sid = path.stem
    cwd = ""
    created_at = ""
    updated_at = ""
    custom_title = ""
    first_user_title = ""
    raw_model = ""
    last_usage: dict[str, Any] = {}
    total_cost = 0.0
    msg_count = 0

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if len(line) > _MAX_JSONL_LINE_CHARS:
                    continue
                line = line.strip()
                if not line:
                    continue
                # Fast pre-filter: skip heavy non-summary lines (progress/snapshots/pure tool_result)
                # once session cwd and created_at are already known and no cost field is present.
                if cwd and created_at and "costUSD" not in line and "total_cost_usd" not in line:
                    skip_line = False
                    if any(m in line for m in _SKIP_JSONL_TYPE_MARKERS) and not any(
                        m in line for m in _KEEP_JSONL_TYPE_MARKERS
                    ):
                        skip_line = True
                    elif (
                        ('"type":"tool_result"' in line or '"type": "tool_result"' in line)
                        and ('"content":[' in line or '"content": [' in line)
                        and '"type":"text"' not in line
                        and '"type": "text"' not in line
                        and '"type":"assistant"' not in line
                        and '"type": "assistant"' not in line
                        and '"type":"custom-title"' not in line
                        and '"type": "custom-title"' not in line
                        and '"type":"summary"' not in line
                        and '"type": "summary"' not in line
                    ):
                        skip_line = True
                    if skip_line:
                        m_ts = _JSONL_TS_RE.search(line)
                        if m_ts:
                            ts_fast = m_ts.group(1).strip()
                            if ts_fast:
                                updated_at = ts_fast
                        continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("sessionId") and not ev.get("isSidechain"):
                    claude_sid = str(ev["sessionId"]).strip() or claude_sid
                if not cwd and isinstance(ev.get("cwd"), str) and ev["cwd"].strip():
                    cwd = ev["cwd"].strip()
                ts = str(ev.get("timestamp") or "").strip()
                if ts:
                    if not created_at:
                        created_at = ts
                    updated_at = ts
                ev_type = str(ev.get("type") or "")
                if ev_type == "custom-title":
                    ct = str(ev.get("customTitle") or ev.get("title") or "").strip()
                    if ct:
                        custom_title = ct[:120]
                elif ev_type == "summary" and not custom_title:
                    sm = str(ev.get("summary") or "").strip()
                    if sm:
                        custom_title = sm[:120]
                elif ev_type == "user" and not ev.get("isMeta") and not ev.get("isSidechain"):
                    msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                    txt = _extract_cli_text_from_content(msg.get("content"))
                    if txt:
                        msg_count += 1
                        if not first_user_title:
                            first_user_title = txt.splitlines()[0][:80].strip()
                elif ev_type == "assistant" and not ev.get("isSidechain"):
                    msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                    m_name = str(msg.get("model") or "").strip()
                    if m_name:
                        raw_model = m_name
                    u = msg.get("usage")
                    if isinstance(u, dict) and u:
                        last_usage = dict(u)
                    content = msg.get("content")
                    if isinstance(content, list) and content:
                        msg_count += 1
                    elif isinstance(content, str) and content.strip():
                        msg_count += 1
                cost = ev.get("costUSD") or ev.get("total_cost_usd")
                if isinstance(cost, (int, float)) and cost > 0:
                    total_cost = max(total_cost, float(cost))
    except OSError:
        return None

    if msg_count <= 0:
        return None

    fallback_ts = _iso_from_mtime(st.st_mtime)
    created_at = created_at or fallback_ts
    updated_at = updated_at or fallback_ts
    ws_name = _workspace_label(cwd)
    title = custom_title or first_user_title or f"{ws_name} · {claude_sid[:8]}"
    return {
        "sessionId": f"{CLAUDE_SESSION_PREFIX}{claude_sid}",
        "claudeSessionId": claude_sid,
        "started": True,
        "source": "cli",
        "jsonlPath": str(path),
        "title": title,
        "customTitle": custom_title,
        "cwd": cwd,
        "model": _map_model_alias(raw_model),
        "rawModel": raw_model,
        "effort": "default",
        "permissionMode": "plan",
        "createdAt": created_at,
        "updatedAt": updated_at,
        "messageCount": msg_count,
        "lastUsage": last_usage,
        "totalCostUsd": round(total_cost, 6),
    }


def _parse_cli_jsonl_messages(path: Path) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    tool_index: dict[str, dict[str, Any]] = {}
    last_asst_msg_id = ""
    if path.is_symlink():
        return messages
    try:
        st = path.stat()
        if st.st_size <= 0 or st.st_size > _MAX_JSONL_BYTES:
            return messages
    except OSError:
        return messages

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if len(line) > _MAX_JSONL_LINE_CHARS:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if not isinstance(ev, dict) or ev.get("isSidechain"):
                    continue
                ev_type = str(ev.get("type") or "")
                ts = str(ev.get("timestamp") or "")
                msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}

                if ev_type == "user" and not ev.get("isMeta"):
                    content = msg.get("content")
                    if isinstance(content, list):
                        for blk in content:
                            if isinstance(blk, dict) and blk.get("type") == "tool_result":
                                tid = str(blk.get("tool_use_id") or "")
                                if tid and tid in tool_index:
                                    tool_index[tid]["status"] = "failed" if blk.get("is_error") else "completed"
                                    out_val = blk.get("content")
                                    if isinstance(out_val, str):
                                        tool_index[tid]["rawOutput"] = out_val[:4000]
                                    elif isinstance(out_val, list):
                                        parts = [str(x.get("text") or "") for x in out_val if isinstance(x, dict) and x.get("type") == "text"]
                                        tool_index[tid]["rawOutput"] = "\n".join(parts)[:4000]
                    txt = _extract_cli_text_from_content(content)
                    if txt:
                        last_asst_msg_id = ""
                        messages.append({
                            "role": "user",
                            "text": txt,
                            "thought": "",
                            "tools": [],
                            "model": "",
                            "createdAt": ts,
                        })
                elif ev_type == "assistant":
                    content = msg.get("content")
                    m_id = str(msg.get("id") or "")
                    m_model = str(msg.get("model") or "")
                    texts: list[str] = []
                    thoughts: list[str] = []
                    tools: list[dict[str, Any]] = []

                    if isinstance(content, str):
                        if content.strip():
                            texts.append(content)
                    elif isinstance(content, list):
                        for blk in content:
                            if not isinstance(blk, dict):
                                continue
                            btype = str(blk.get("type") or "")
                            if btype == "text":
                                t = str(blk.get("text") or "")
                                if t:
                                    texts.append(t)
                            elif btype == "thinking":
                                th = str(blk.get("thinking") or "")
                                if th:
                                    thoughts.append(th)
                            elif btype == "tool_use":
                                tid = str(blk.get("id") or f"tool_{len(tool_index) + 1}")
                                tname = str(blk.get("name") or "tool")
                                preview = _format_tool_input_preview(blk.get("input"))
                                title = f"{tname}: {preview}" if preview else tname
                                raw_in_obj = blk.get("input")
                                raw_in_str = ""
                                if raw_in_obj is not None:
                                    try:
                                        raw_in_str = redact_secrets(json.dumps(raw_in_obj, ensure_ascii=False))[:4000]
                                    except Exception:
                                        raw_in_str = redact_secrets(str(raw_in_obj))[:4000]
                                t_entry = {
                                    "toolCallId": tid,
                                    "name": tname,
                                    "title": title,
                                    "kind": tname.lower(),
                                    "status": "completed",
                                    "rawInput": raw_in_str,
                                    "rawOutput": "",
                                }
                                tools.append(t_entry)
                                tool_index[tid] = t_entry

                    if not texts and not thoughts and not tools:
                        continue

                    if (
                        m_id
                        and m_id == last_asst_msg_id
                        and messages
                        and messages[-1].get("role") == "assistant"
                    ):
                        prev = messages[-1]
                        if texts:
                            prev["text"] = (prev["text"] + "\n" + "\n".join(texts)).strip() if prev["text"] else "\n".join(texts)
                        if thoughts:
                            prev["thought"] = (prev["thought"] + "\n" + "\n".join(thoughts)).strip() if prev["thought"] else "\n".join(thoughts)
                        if tools:
                            prev["tools"].extend(tools)
                        if m_model:
                            prev["model"] = m_model
                        if ts:
                            prev["createdAt"] = ts
                    else:
                        last_asst_msg_id = m_id
                        messages.append({
                            "role": "assistant",
                            "text": "\n".join(texts),
                            "thought": "\n".join(thoughts),
                            "tools": tools,
                            "model": m_model,
                            "createdAt": ts,
                        })
    except OSError:
        return []
    return messages


def _parse_iso_ts_val(iso_str: str) -> float:
    raw = str(iso_str or "").strip()
    if not raw:
        return 0.0
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        return datetime.fromisoformat(raw).timestamp()
    except Exception:
        return 0.0


def _parse_cli_jsonl_analytics(sid: str, path: Path) -> dict[str, Any] | None:
    if path.is_symlink():
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    if st.st_size <= 0 or st.st_size > _MAX_JSONL_BYTES:
        return None

    steps: list[dict[str, Any]] = []
    tools: list[dict[str, Any]] = []
    tool_id_name: dict[str, str] = {}
    user_turns: list[float] = []
    latencies_ms: list[int] = []
    last_model = ""
    first_ts = 0.0
    last_ts = 0.0
    last_user_ts = 0.0
    last_status = "done"

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if len(line) > _MAX_JSONL_LINE_CHARS:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if not isinstance(ev, dict) or ev.get("isSidechain"):
                    continue
                ts = _parse_iso_ts_val(str(ev.get("timestamp") or ""))
                if ts <= 0:
                    ts = st.st_mtime
                if first_ts == 0.0 or ts < first_ts:
                    first_ts = ts
                if ts > last_ts:
                    last_ts = ts

                ev_type = str(ev.get("type") or "")
                msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}

                if ev_type == "user" and not ev.get("isMeta"):
                    content = msg.get("content")
                    if isinstance(content, list):
                        for blk in content:
                            if isinstance(blk, dict) and blk.get("type") == "tool_result":
                                tid = str(blk.get("tool_use_id") or "")
                                is_err = bool(blk.get("is_error"))
                                tname = tool_id_name.get(tid, "tool")
                                tools.append({
                                    "ts": ts,
                                    "name": tname,
                                    "ok": not is_err,
                                    "err": "tool_error" if is_err else "",
                                })
                                if is_err:
                                    last_status = "error"
                    txt = _extract_cli_text_from_content(content)
                    if txt:
                        user_turns.append(ts)
                        last_user_ts = ts
                elif ev_type == "assistant":
                    m_name = str(msg.get("model") or "").strip() or last_model or "claude-default"
                    last_model = m_name
                    u = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                    in_tok = int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                    cache_tok = int(u.get("cache_read_input_tokens") or 0)
                    out_tok = int(u.get("output_tokens") or 0)

                    content = msg.get("content")
                    call_names: list[str] = []
                    think_chars = 0
                    ans_chars = 0
                    if isinstance(content, list):
                        for blk in content:
                            if not isinstance(blk, dict):
                                continue
                            btype = str(blk.get("type") or "")
                            if btype == "thinking":
                                think_chars += len(str(blk.get("thinking") or ""))
                            elif btype == "text":
                                ans_chars += len(str(blk.get("text") or ""))
                            elif btype == "tool_use":
                                tid = str(blk.get("id") or "")
                                tname = str(blk.get("name") or "tool")
                                call_names.append(tname)
                                if tid:
                                    tool_id_name[tid] = tname
                    elif isinstance(content, str):
                        ans_chars += len(content)

                    if in_tok + cache_tok + out_tok > 0 or call_names:
                        if last_user_ts > 0 and ts > last_user_ts:
                            diff_ms = int((ts - last_user_ts) * 1000)
                            if 50 <= diff_ms <= 600_000:
                                latencies_ms.append(diff_ms)
                            last_user_ts = 0.0
                        tot_c = think_chars + ans_chars
                        think_t = int(out_tok * think_chars / tot_c) if tot_c > 0 and out_tok > 0 else 0
                        ans_t = max(0, out_tok - think_t)
                        steps.append({
                            "ts": ts,
                            "model": m_name,
                            "in": in_tok,
                            "cache": cache_tok,
                            "out": out_tok,
                            "think": think_t,
                            "ans": ans_t,
                            "tools": call_names,
                            "durSec": 0.0,
                        })
                        last_status = "done"
    except OSError:
        return None

    if not steps and not user_turns:
        return None
    return {
        "sessionId": sid,
        "steps": steps,
        "tools": tools,
        "subagentInvokes": {},
        "compacts": [],
        "sysErrors": [],
        "userTurns": user_turns,
        "latenciesMs": latencies_ms,
        "lastModel": last_model or "claude-default",
        "firstTs": first_ts,
        "lastTs": last_ts,
        "lastStatus": last_status,
    }


def _workspace_label(cwd: str) -> str:
    raw = (cwd or "").strip().rstrip("/\\")
    if not raw:
        return "預設工作區"
    parts = re.split(r"[/\\]+", raw)
    return parts[-1] or raw


CLAUDE_PERMISSION_MODES: list[tuple[str, str]] = [
    ("plan", "Plan（唯讀規劃）"),
    ("dontAsk", "Don't Ask（未授權自動拒絕）"),
    ("acceptEdits", "Accept Edits（自動編輯）"),
]
_BYPASS_PERM_OPTION = ("bypassPermissions", "Bypass Permissions（全自動）")

_VALID_MODELS = {v for v, _ in CLAUDE_MODEL_OPTIONS}
_VALID_EFFORTS = {v for v, _ in CLAUDE_EFFORT_OPTIONS}
_SAFE_PERM_MODES = {v for v, _ in CLAUDE_PERMISSION_MODES}

_ALLOWED_CHILD_ENV_KEYS = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "OS",
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "USER", "USERNAME", "LOGNAME",
    "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "COLORTERM", "TZ",
    "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
})
_ALLOWED_CHILD_ENV_PREFIXES = ("ANTHROPIC_", "CLAUDE_")
_EXCLUDED_CHILD_ENV_KEYS = frozenset({"AGY_DISCORD_BOT_TOKEN", "CLAUDECODE"})


def is_claude_session_id(session_id: str | None) -> bool:
    return bool(session_id and str(session_id).startswith(CLAUDE_SESSION_PREFIX))


def _bypass_allowed() -> bool:
    return os.environ.get("AGY_CLAUDE_ALLOW_BYPASS", "").strip() == "1"


def _allowed_perm_modes() -> set[str]:
    modes = set(_SAFE_PERM_MODES)
    if _bypass_allowed():
        modes.add("bypassPermissions")
    return modes


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _build_claude_env(*, include_credentials: bool = True) -> dict[str, str]:
    extra: dict[str, str] | None = None
    if include_credentials:
        extra = {}
        for k in ("API_TIMEOUT_MS", "MCP_TOOL_TIMEOUT", "BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS"):
            v = str(os.environ.get(k) or "").strip()
            if v.isdigit() and int(v) > 0:
                extra[k] = v
        # Default API_TIMEOUT_MS to 30 min (1,800,000 ms) so waiting on long subagents does not time out at 600s
        extra.setdefault("API_TIMEOUT_MS", "1800000")
    return build_safe_child_env(
        allow_agy=False,
        allow_gemini=False,
        allow_google=False,
        allow_anthropic=include_credentials,
        extra_env=extra,
    )


def _find_claude_binary() -> str:
    for env_key in ("CLAUDE_CLI_PATH", "AGY_CLAUDE_BIN"):
        cand = os.environ.get(env_key, "").strip()
        if cand and Path(cand).is_file():
            return cand
    found = shutil.which("claude")
    if found:
        return found
    home = Path.home()
    candidates = [
        home / ".local" / "bin" / "claude",
        home / ".claude" / "local" / "claude",
    ]
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        app_data = os.environ.get("APPDATA", "").strip()
        if local_app:
            candidates.append(Path(local_app) / "Programs" / "claude-code" / "claude.exe")
        if app_data:
            candidates.append(Path(app_data) / "npm" / "claude.cmd")
        candidates.append(home / ".local" / "bin" / "claude.exe")
    for p in candidates:
        if p.is_file():
            return str(p)
    return ""


_CLAUDE_CLI_FLAGS_LOCK = threading.Lock()
_CLAUDE_CLI_FLAGS_CACHE: dict[str, frozenset[str] | None] = {}


def _wrap_cli_cmd(binary: str, args: list[str]) -> list[str]:
    if os.name == "nt" and binary.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/d", "/c", binary, *args]
    return [binary, *args]


def _detect_claude_cli_flags(binary: str) -> frozenset[str] | None:
    """Detect optional Claude Code CLI flags (e.g. --permission-prompts). Returns None if probe fails."""
    key = str(binary or "").strip()
    if not key:
        return None
    now_mono = time.monotonic()
    with _CLAUDE_CLI_FLAGS_LOCK:
        cached_entry = _CLAUDE_CLI_FLAGS_CACHE.get(key)
        if cached_entry is not None:
            if isinstance(cached_entry, tuple):
                exp_ts, cached_val = cached_entry
                if exp_ts == 0.0 or now_mono < exp_ts:
                    return cached_val
            else:
                return cached_entry
    detected: frozenset[str] | None = None
    try:
        kw: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 5.0,
            "env": _build_claude_env(include_credentials=False),
        }
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(_wrap_cli_cmd(key, ["--help"]), **kw)
        help_txt = (proc.stdout or "") + "\n" + (proc.stderr or "")
        if proc.returncode == 0 and help_txt.strip():
            found = {flag for flag in ("--permission-prompts", "--effort") if flag in help_txt}
            detected = frozenset(found)
    except Exception:
        detected = None
    with _CLAUDE_CLI_FLAGS_LOCK:
        if detected is not None:
            _CLAUDE_CLI_FLAGS_CACHE[key] = (0.0, detected)
        else:
            _CLAUDE_CLI_FLAGS_CACHE[key] = (time.monotonic() + _CLI_FLAGS_FAIL_TTL_SEC, None)
    return detected


def _terminate_proc_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            kw: dict[str, Any] = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "timeout": 5.0,
                "env": _build_claude_env(include_credentials=False),
            }
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], **kw)
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _extract_prompt_text(blocks: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for blk in blocks or ():
        if not isinstance(blk, dict):
            continue
        btype = str(blk.get("type") or "text")
        if btype == "text":
            txt = str(blk.get("text") or "")
            if txt:
                parts.append(txt)
        elif btype == "resource_link":
            uri = str(blk.get("uri") or blk.get("name") or "")
            if uri:
                parts.append(f"[Attachment: {uri}]")
        elif btype == "image":
            parts.append("[Image attached — note: inline image bytes are not yet forwarded to Claude CLI]")
    return "\n".join(parts).strip()


def _format_tool_input_preview(inp: Any) -> str:
    if isinstance(inp, dict):
        for key in ("command", "file_path", "path", "pattern", "query", "url", "description"):
            if key in inp and inp[key]:
                val = str(inp[key])
                return val[:160] + ("..." if len(val) > 160 else "")
        try:
            s = json.dumps(inp, ensure_ascii=False)
            return s[:160] + ("..." if len(s) > 160 else "")
        except Exception:
            return ""
    return str(inp or "")[:160]


class ClaudeCodeEngine:
    """Manages Claude Code CLI sessions, streaming turns, queues, and local history."""

    def __init__(
        self,
        data_dir: Path,
        *,
        default_cwd: str = "",
        broadcast_fn: Callable[[str, dict[str, Any]], None] | None = None,
        pool_changed_fn: Callable[[], None] | None = None,
        claude_projects_dir: Path | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.chats_dir = self.data_dir / "claude_chats"
        self.chats_dir.mkdir(parents=True, exist_ok=True)
        self._claude_projects_dir = Path(claude_projects_dir) if claude_projects_dir is not None else _default_claude_projects_dir()
        self._hidden_cli_path = self.chats_dir / "_hidden_cli.json"
        self._prefs_path = self.chats_dir / "_prefs.json"
        self._cli_meta_cache_path = self.chats_dir / "_cli_meta_cache.json"
        self.default_cwd = default_cwd or str(Path.cwd())
        self._broadcast = broadcast_fn or (lambda _ev, _payload: None)
        self._pool_changed = pool_changed_fn or (lambda: None)

        self._lock = threading.RLock()
        self._busy_sessions: set[str] = set()
        self._active_procs: dict[str, subprocess.Popen[str]] = {}
        self._cancel_flags: dict[str, threading.Event] = {}
        self._queues: dict[str, list[dict[str, Any]]] = {}
        self._interrupt_resume_sessions: set[str] = set()
        self._live_turns: dict[str, dict[str, Any]] = {}
        self._meta_cache_write_lock = threading.Lock()
        self._cli_meta_cache: dict[str, tuple[int, int, dict[str, Any] | None]] = {}
        self._webui_meta_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
        self._cli_analytics_cache: dict[str, tuple[int, int, dict[str, Any] | None]] = {}
        self._cli_history_cache: dict[str, tuple[int, int, list[dict[str, Any]]]] = {}
        self._load_cli_meta_cache()
        self._quota_cache: dict[str, Any] | None = None
        self._quota_fetched_at: float = 0.0
        self._quota_backoff_until: float = 0.0
        self._quota_refreshing: bool = False
        self._quota_last_attempt_at: float = 0.0
        self._claude_config_dir: Path | None = None
        self._cli_index: dict[str, dict[str, Any]] = {}
        self._status_cache: dict[str, Any] | None = None
        self._status_cache_ts: float = 0.0

    # ------------------------------------------------------------------
    # Binary Discovery & Status
    # ------------------------------------------------------------------
    def get_status(self, force: bool = False) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            if not force and self._status_cache is not None and (now - self._status_cache_ts) < 60.0:
                return dict(self._status_cache)
        binary = _find_claude_binary()
        version = ""
        available = False
        if binary:
            try:
                kw: dict[str, Any] = {
                    "capture_output": True,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                    "timeout": 6.0,
                    "env": _build_claude_env(include_credentials=False),
                }
                if os.name == "nt":
                    kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                proc = subprocess.run(_wrap_cli_cmd(binary, ["--version"]), **kw)
                if proc.returncode == 0:
                    lines = (proc.stdout or proc.stderr or "").strip().splitlines()
                    version = lines[0] if lines else ""
                    available = True
            except Exception:
                available = False
        status = {
            "ok": True,
            "available": available,
            "binary": binary,
            "version": version,
        }
        with self._lock:
            self._status_cache = dict(status)
            self._status_cache_ts = now
        return status

    def get_cached_status(self) -> dict[str, Any]:
        with self._lock:
            if self._status_cache is not None:
                return dict(self._status_cache)
        binary = _find_claude_binary()
        return {"ok": True, "available": bool(binary), "binary": binary, "version": ""}

    # ------------------------------------------------------------------
    # Session Persistence
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Subscription Quota (5h / 7d OAuth Usage API with non-blocking SWR)
    # ------------------------------------------------------------------
    def _fetch_quota_once(self) -> dict[str, Any]:
        creds = _read_claude_oauth_creds(self._claude_config_dir)
        now = time.time()
        if not creds or not creds.get("accessToken"):
            return {
                "ok": True,
                "available": False,
                "isSubscription": False,
                "subscriptionType": "",
                "rateLimitTier": "",
                "buckets": [],
                "stale": False,
                "rateLimited": False,
                "expired": False,
                "error": "",
                "fetchedAt": int(now),
            }
        sub_type = str(creds.get("subscriptionType") or "")
        tier = str(creds.get("rateLimitTier") or "")
        st_info = self.get_cached_status()
        cli_ver = _extract_cli_semver(str(st_info.get("version") or ""))
        req = urllib.request.Request(
            "https://api.anthropic.com/api/oauth/usage",
            method="GET",
            headers={
                "Authorization": f"Bearer {creds['accessToken']}",
                "anthropic-beta": "oauth-2025-04-20",
                "User-Agent": f"claude-code/{cli_ver}",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=6.0) as resp:
                body = json.loads(resp.read(256 * 1024).decode("utf-8", errors="replace"))
            buckets = _parse_oauth_usage_buckets(body if isinstance(body, dict) else {})
            return {
                "ok": True,
                "available": bool(buckets),
                "isSubscription": True,
                "subscriptionType": sub_type,
                "rateLimitTier": tier,
                "buckets": buckets,
                "stale": False,
                "rateLimited": False,
                "expired": False,
                "error": "",
                "fetchedAt": int(now),
            }
        except urllib.error.HTTPError as he:
            code = int(getattr(he, "code", 0) or 0)
            if code == 429:
                with self._lock:
                    self._quota_backoff_until = now + 600.0
                    prev = dict(self._quota_cache) if self._quota_cache else None
                if prev and prev.get("buckets"):
                    prev["stale"] = True
                    prev["rateLimited"] = True
                    prev["error"] = "Anthropic 額度 API 暫時限流（429），顯示快取並冷卻 10 分鐘"
                    return prev
                return {
                    "ok": True,
                    "available": False,
                    "isSubscription": True,
                    "subscriptionType": sub_type,
                    "rateLimitTier": tier,
                    "buckets": [],
                    "stale": True,
                    "rateLimited": True,
                    "expired": False,
                    "error": "Anthropic 額度 API 暫時限流（429），10 分鐘後自動重試",
                    "fetchedAt": int(now),
                }
            if code == 401:
                return {
                    "ok": True,
                    "available": False,
                    "isSubscription": True,
                    "subscriptionType": sub_type,
                    "rateLimitTier": tier,
                    "buckets": [],
                    "stale": False,
                    "rateLimited": False,
                    "expired": True,
                    "error": "OAuth Token 已過期，請傳送一則訊息或在終端執行 claude /login 刷新",
                    "fetchedAt": int(now),
                }
            with self._lock:
                prev = dict(self._quota_cache) if self._quota_cache else None
            if prev and prev.get("buckets"):
                prev["stale"] = True
                prev["error"] = f"額度 API 暫時無法連線 (HTTP {code})"
                return prev
            return {
                "ok": True,
                "available": False,
                "isSubscription": True,
                "subscriptionType": sub_type,
                "rateLimitTier": tier,
                "buckets": [],
                "stale": True,
                "rateLimited": False,
                "expired": False,
                "error": f"額度查詢失敗 (HTTP {code})",
                "fetchedAt": int(now),
            }
        except Exception as exc:
            with self._lock:
                prev = dict(self._quota_cache) if self._quota_cache else None
            if prev and prev.get("buckets"):
                prev["stale"] = True
                prev["error"] = f"額度連線暫時失敗：{type(exc).__name__}"
                return prev
            return {
                "ok": True,
                "available": False,
                "isSubscription": True,
                "subscriptionType": sub_type,
                "rateLimitTier": tier,
                "buckets": [],
                "stale": True,
                "rateLimited": False,
                "expired": False,
                "error": f"額度連線失敗：{type(exc).__name__}",
                "fetchedAt": int(now),
            }

    def get_quota(self, force: bool = False, *, peek_only: bool = False) -> dict[str, Any]:
        """Non-blocking SWR quota getter (5m fresh TTL, 15s manual cooldown, 10m 429 backoff).

        When peek_only=True (e.g. generic AGY /api/status poll), returns cached snapshot without
        touching local credentials/Keychain or sending outbound Anthropic requests.
        """
        now = time.time()
        should_spawn = False
        with self._lock:
            snap = dict(self._quota_cache) if self._quota_cache is not None else None
            if not peek_only:
                age = now - self._quota_fetched_at if self._quota_fetched_at > 0 else 1e9
                in_backoff = now < self._quota_backoff_until
                since_attempt = now - self._quota_last_attempt_at
                if not self._quota_refreshing:
                    if force:
                        if since_attempt >= 15.0 and not in_backoff:
                            should_spawn = True
                    elif not in_backoff and (snap is None or age >= 300.0) and since_attempt >= 30.0:
                        should_spawn = True
                if should_spawn:
                    self._quota_refreshing = True
                    self._quota_last_attempt_at = now

        if should_spawn:
            def _bg() -> None:
                try:
                    fresh = self._fetch_quota_once()
                    with self._lock:
                        self._quota_cache = fresh
                        if fresh.get("available") or not fresh.get("stale"):
                            self._quota_fetched_at = time.time()
                    self._broadcast("claude_quota_update", fresh)
                finally:
                    with self._lock:
                        self._quota_refreshing = False
            threading.Thread(target=_bg, daemon=True, name="claude-quota-swr").start()

        if snap is not None:
            return snap
        return {
            "ok": True,
            "available": False,
            "isSubscription": True,
            "subscriptionType": "",
            "rateLimitTier": "",
            "buckets": [],
            "loading": should_spawn or self._quota_refreshing,
            "stale": False,
            "rateLimited": False,
            "expired": False,
            "error": "",
            "fetchedAt": 0,
        }

    def _session_path(self, session_id: str) -> Path:
        if not _SAFE_SESSION_RE.fullmatch(str(session_id or "")):
            raise ValueError(f"Invalid Claude session ID: {session_id!r}")
        return self.chats_dir / f"{session_id}.json"

    def _read_session_locked(self, session_id: str) -> dict[str, Any] | None:
        try:
            p = self._session_path(session_id)
        except ValueError:
            return None
        if not p.is_file():
            return None
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else None
        except Exception:
            return None

    def _is_safe_cli_jsonl(self, path: Path, proj_root: Path | None = None) -> bool:
        try:
            if path.is_symlink() or not path.is_file():
                return False
            root = proj_root if proj_root is not None else self._claude_projects_dir.resolve()
            resolved = path.resolve()
            return resolved.is_relative_to(root)
        except OSError:
            return False

    def _resolve_safe_cwd(self, raw_cwd: str, *, strict: bool = False) -> str:
        """Constrain Claude CLI execution working directory strictly inside `self.default_cwd`."""
        base_ws = Path(self.default_cwd).resolve()
        s = str(raw_cwd or "").strip()
        if not s:
            return str(base_ws)
        if "\x00" in s or s.startswith(("\\\\", "//", "\\\\?\\", "\\\\.\\")):
            if strict:
                raise PermissionError("拒絕使用非法或 UNC 工作目錄路徑")
            return str(base_ws)
        try:
            cand = Path(s).resolve()
            if cand.is_dir() and (cand == base_ws or cand.is_relative_to(base_ws)):
                return str(cand)
        except OSError:
            pass
        if strict:
            raise PermissionError("拒絕在目前工作區以外啟動 Claude Code CLI")
        return str(base_ws)

    def _write_session_locked(self, data: dict[str, Any]) -> None:
        sid = str(data.get("sessionId") or "")
        p = self._session_path(sid)
        atomic_write_text(p, json.dumps(data, ensure_ascii=False, indent=2), secret=True)

    def _load_hidden_cli_locked(self) -> set[str]:
        if not self._hidden_cli_path.is_file():
            return set()
        try:
            raw = json.loads(self._hidden_cli_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return {str(x) for x in raw if isinstance(x, str)}
        except Exception:
            pass
        return set()

    def _save_hidden_cli_locked(self, hidden: set[str]) -> None:
        tmp = self._hidden_cli_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(hidden), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._hidden_cli_path)

    def _load_cli_meta_cache(self) -> None:
        if not self._cli_meta_cache_path.is_file() or self._cli_meta_cache_path.is_symlink():
            return
        try:
            raw = json.loads(self._cli_meta_cache_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict) or raw.get("version") != _CLI_META_CACHE_VERSION:
            return
        entries = raw.get("entries")
        if not isinstance(entries, dict):
            return
        loaded: dict[str, tuple[int, int, dict[str, Any] | None]] = {}
        for k, v in entries.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                continue
            mtime_ns = v.get("mtimeNs")
            size = v.get("size")
            summary = v.get("summary")
            if isinstance(mtime_ns, int) and isinstance(size, int) and (summary is None or isinstance(summary, dict)):
                loaded[k] = (mtime_ns, size, summary)
        with self._lock:
            self._cli_meta_cache.update(loaded)

    def _save_cli_meta_cache(self, snapshot: dict[str, tuple[int, int, dict[str, Any] | None]]) -> None:
        items = list(snapshot.items())
        if len(items) > _CLI_META_CACHE_MAX_ENTRIES:
            items.sort(key=lambda kv: kv[1][0], reverse=True)
            items = items[:_CLI_META_CACHE_MAX_ENTRIES]
        payload = {
            "version": _CLI_META_CACHE_VERSION,
            "entries": {
                k: {"mtimeNs": mtime_ns, "size": size, "summary": summary}
                for k, (mtime_ns, size, summary) in items
            },
        }
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._meta_cache_write_lock:
            try:
                atomic_write_text(self._cli_meta_cache_path, text, secret=True)
            except OSError:
                pass

    def _load_webui_session_summaries(self) -> list[dict[str, Any]]:
        """Read lightweight WebUI claude_*.json summaries using (mtime_ns, size) cache."""
        with self._lock:
            cache_snap = dict(self._webui_meta_cache)

        live_keys: set[str] = set()
        results: list[dict[str, Any]] = []
        updated: dict[str, tuple[int, int, dict[str, Any]]] = {}

        try:
            with os.scandir(self.chats_dir) as it:
                entries = list(it)
        except OSError:
            return []

        for entry in entries:
            name = entry.name
            if not (name.startswith("claude_") and name.endswith(".json")):
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            key = entry.path
            live_keys.add(key)
            cached = cache_snap.get(key)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                results.append(dict(cached[2]))
                continue
            try:
                raw = json.loads(Path(key).read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(raw, dict):
                continue
            msgs = raw.get("messages")
            msg_cnt = len(msgs) if isinstance(msgs, list) else int(raw.get("messageCount") or 0)
            summary = {
                "sessionId": str(raw.get("sessionId") or Path(name).stem),
                "claudeSessionId": str(raw.get("claudeSessionId") or "").strip(),
                "title": str(raw.get("title") or ""),
                "customTitle": str(raw.get("customTitle") or ""),
                "source": str(raw.get("source") or "webui"),
                "model": str(raw.get("model") or "default"),
                "effort": str(raw.get("effort") or "default"),
                "permissionMode": str(raw.get("permissionMode") or "plan"),
                "cwd": str(raw.get("cwd") or ""),
                "createdAt": str(raw.get("createdAt") or ""),
                "updatedAt": str(raw.get("updatedAt") or ""),
                "jsonlPath": str(raw.get("jsonlPath") or ""),
                "lastUsage": dict(raw["lastUsage"]) if isinstance(raw.get("lastUsage"), dict) else {},
                "totalCostUsd": float(raw.get("totalCostUsd") or 0.0),
                "messageCount": msg_cnt,
            }
            updated[key] = (st.st_mtime_ns, st.st_size, summary)
            results.append(dict(summary))

        with self._lock:
            if updated:
                self._webui_meta_cache.update(updated)
            for stale in [k for k in self._webui_meta_cache if k not in live_keys]:
                self._webui_meta_cache.pop(stale, None)
        return results

    def _scan_native_cli_sessions(self, known_claude_sids: set[str] | None = None) -> list[dict[str, Any]]:
        proj_dir = self._claude_projects_dir
        if not proj_dir.is_dir():
            return []
        try:
            proj_root = proj_dir.resolve()
        except OSError:
            return []

        with self._lock:
            hidden = self._load_hidden_cli_locked()
            cache_snap = dict(self._cli_meta_cache)

        known = known_claude_sids or set()
        live_paths: set[str] = set()
        candidates: list[tuple[str, Path, os.stat_result]] = []
        cached_summaries: dict[str, dict[str, Any] | None] = {}
        to_parse: list[tuple[str, Path, os.stat_result]] = []

        try:
            with os.scandir(proj_dir) as sub_it:
                subdirs = [e for e in sub_it if e.is_dir(follow_symlinks=False)]
        except OSError:
            return []

        for sub in subdirs:
            try:
                with os.scandir(sub.path) as file_it:
                    for entry in file_it:
                        name = entry.name
                        if not name.endswith(".jsonl"):
                            continue
                        if ".orphaned-" in name or ".superseded-" in name:
                            continue
                        stem = name[:-6]
                        if not _SAFE_CLI_UUID_RE.fullmatch(stem):
                            continue
                        try:
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            fp = Path(entry.path)
                            resolved_fp = fp.resolve()
                            if not resolved_fp.is_relative_to(proj_root):
                                continue
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        key = os.path.normcase(str(resolved_fp))
                        live_paths.add(key)
                        candidates.append((key, fp, st))
                        cached = cache_snap.get(key)
                        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                            cached_summaries[key] = cached[2]
                        else:
                            to_parse.append((key, fp, st))
            except OSError:
                continue

        newly_parsed: dict[str, tuple[int, int, dict[str, Any] | None]] = {}
        if len(to_parse) >= 4:
            max_workers = min(4, len(to_parse))
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max_workers, thread_name_prefix="claude-scan"
            ) as pool:
                futs = {
                    pool.submit(_parse_cli_jsonl_summary, fp, st): (key, st)
                    for key, fp, st in to_parse
                }
                for fut, (key, st) in futs.items():
                    try:
                        summary = fut.result()
                    except Exception:
                        summary = None
                    newly_parsed[key] = (st.st_mtime_ns, st.st_size, summary)
        else:
            for key, fp, st in to_parse:
                summary = _parse_cli_jsonl_summary(fp, st=st)
                newly_parsed[key] = (st.st_mtime_ns, st.st_size, summary)

        discovered: list[dict[str, Any]] = []
        new_index: dict[str, dict[str, Any]] = {}
        dirty = bool(newly_parsed)
        cache_to_save: dict[str, tuple[int, int, dict[str, Any] | None]] | None = None

        with self._lock:
            if newly_parsed:
                self._cli_meta_cache.update(newly_parsed)
            stale_keys = [k for k in self._cli_meta_cache if k not in live_paths]
            if stale_keys:
                dirty = True
                for stale in stale_keys:
                    self._cli_meta_cache.pop(stale, None)

            for key, _fp, _st in candidates:
                if key in newly_parsed:
                    summary = newly_parsed[key][2]
                else:
                    summary = cached_summaries.get(key)
                if summary is None:
                    continue
                sid = summary["sessionId"]
                csid = summary["claudeSessionId"]
                if not _SAFE_SESSION_RE.fullmatch(sid):
                    continue
                if sid in hidden or csid in known:
                    continue
                new_index[sid] = dict(summary)
                discovered.append(dict(summary))

            self._cli_index = new_index
            if dirty:
                cache_to_save = dict(self._cli_meta_cache)

        if cache_to_save is not None:
            self._save_cli_meta_cache(cache_to_save)
        return discovered

    def _scan_native_cli_sessions_locked(self, known_claude_sids: set[str] | None = None) -> list[dict[str, Any]]:
        return self._scan_native_cli_sessions(known_claude_sids)

    def _find_native_cli_session_locked(self, session_id: str) -> dict[str, Any] | None:
        if session_id in self._cli_index:
            item = self._cli_index[session_id]
            jp = Path(str(item.get("jsonlPath") or ""))
            if jp.is_file():
                return dict(item)
        self._scan_native_cli_sessions_locked()
        item = self._cli_index.get(session_id)
        return dict(item) if item is not None else None

    def _load_prefs_locked(self) -> dict[str, str]:
        if not self._prefs_path.is_file():
            return {}
        try:
            raw = json.loads(self._prefs_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): str(v) for k, v in raw.items() if isinstance(v, str)}
        except Exception:
            pass
        return {}

    def _save_prefs_locked(self, prefs: dict[str, str]) -> None:
        atomic_write_text(self._prefs_path, json.dumps(prefs, ensure_ascii=False, indent=2))

    def _update_pref_locked(self, config_id: str, value: str) -> None:
        prefs = self._load_prefs_locked()
        changed = False
        if config_id == "model" and value in _VALID_MODELS:
            if prefs.get("model") != value:
                prefs["model"] = value
                changed = True
        elif config_id == "effort" and value in _VALID_EFFORTS:
            if prefs.get("effort") != value:
                prefs["effort"] = value
                changed = True
        elif config_id == "permission_mode" and value in _allowed_perm_modes():
            if prefs.get("permissionMode") != value:
                prefs["permissionMode"] = value
                changed = True
        if changed:
            try:
                self._save_prefs_locked(prefs)
            except OSError:
                pass

    def _effective_prefs_locked(self) -> dict[str, str]:
        raw = self._load_prefs_locked()
        model = raw.get("model", "default")
        if model not in _VALID_MODELS:
            model = "default"
        effort = raw.get("effort", "default")
        if effort not in _VALID_EFFORTS:
            effort = "default"
        perm = raw.get("permissionMode", "plan")
        if perm not in _allowed_perm_modes():
            perm = "plan"
        return {"model": model, "effort": effort, "permissionMode": perm}

    def set_default_config(self, config_id: str, value: str) -> dict[str, Any]:
        with self._lock:
            self._update_pref_locked(config_id, value)
        return {"ok": True, "configOptions": self.build_config_options(None)}

    def _ensure_session_materialized_locked(self, session_id: str) -> dict[str, Any] | None:
        sess = self._read_session_locked(session_id)
        if sess is not None:
            return sess
        native = self._find_native_cli_session_locked(session_id)
        if native is None:
            return None
        prefs = self._effective_prefs_locked()
        sess = {
            "sessionId": native["sessionId"],
            "claudeSessionId": native["claudeSessionId"],
            "started": True,
            "source": "cli",
            "jsonlPath": native["jsonlPath"],
            "title": native["title"],
            "customTitle": native.get("customTitle") or "",
            "cwd": self._resolve_safe_cwd(str(native.get("cwd") or ""), strict=False),
            "model": native.get("model") or "default",
            "effort": prefs["effort"],
            "permissionMode": prefs["permissionMode"],
            "createdAt": native.get("createdAt") or _now_iso(),
            "updatedAt": native.get("updatedAt") or _now_iso(),
            "messages": [],
            "lastUsage": dict(native.get("lastUsage") or {}),
            "totalCostUsd": float(native.get("totalCostUsd") or 0.0),
        }
        self._write_session_locked(sess)
        return sess

    def create_session(self, title: str = "", model: str = "", cwd: str = "") -> dict[str, Any]:
        sid = f"{CLAUDE_SESSION_PREFIX}{uuid.uuid4().hex[:12]}"
        now = _now_iso()
        with self._lock:
            prefs = self._effective_prefs_locked()
        chosen_model = model.strip() if model and model.strip() in _VALID_MODELS else prefs["model"]
        chosen_cwd = self._resolve_safe_cwd(cwd, strict=bool(cwd and cwd.strip()))
        sess: dict[str, Any] = {
            "sessionId": sid,
            "claudeSessionId": str(uuid.uuid4()),
            "started": False,
            "title": title.strip() or "Claude Code 對話",
            "customTitle": title.strip(),
            "cwd": chosen_cwd,
            "model": chosen_model,
            "effort": prefs["effort"],
            "permissionMode": prefs["permissionMode"],
            "createdAt": now,
            "updatedAt": now,
            "messages": [],
            "lastUsage": {},
            "totalCostUsd": 0.0,
        }
        with self._lock:
            self._write_session_locked(sess)
        return dict(sess)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            s = self._read_session_locked(session_id)
            if s is not None:
                return dict(s)
            return self._find_native_cli_session_locked(session_id)

    def list_sessions(self, query: str = "") -> list[dict[str, Any]]:
        q = (query or "").strip().lower()
        out: list[dict[str, Any]] = []
        seen_uuids: set[str] = set()
        for raw in self._load_webui_session_summaries():
            cuuid = str(raw.get("claudeSessionId") or "").strip()
            if cuuid:
                seen_uuids.add(cuuid)
            sid = str(raw.get("sessionId") or "")
            title = str(raw.get("customTitle") or raw.get("title") or sid)
            if q and q not in title.lower() and q not in sid.lower():
                continue
            out.append({
                "sessionId": sid,
                "title": title,
                "customTitle": str(raw.get("customTitle") or ""),
                "model": str(raw.get("model") or "default"),
                "cwd": str(raw.get("cwd") or self.default_cwd),
                "createdAt": str(raw.get("createdAt") or ""),
                "updatedAt": str(raw.get("updatedAt") or ""),
                "messageCount": int(raw.get("messageCount") or 0),
                "source": str(raw.get("source") or "webui"),
            })
        for raw in self._scan_native_cli_sessions(seen_uuids):
            sid = str(raw.get("sessionId") or "")
            title = str(raw.get("customTitle") or raw.get("title") or sid)
            if q and q not in title.lower() and q not in sid.lower():
                continue
            out.append({
                "sessionId": sid,
                "title": title,
                "customTitle": str(raw.get("customTitle") or ""),
                "model": str(raw.get("model") or "default"),
                "cwd": str(raw.get("cwd") or self.default_cwd),
                "createdAt": str(raw.get("createdAt") or ""),
                "updatedAt": str(raw.get("updatedAt") or ""),
                "messageCount": int(raw.get("messageCount") or 0),
                "source": "cli",
            })
        out.sort(key=lambda x: x.get("updatedAt") or "", reverse=True)
        return out

    def list_tree(
        self,
        *,
        sessions_store: Any = None,
        include_archived: bool = False,
        query: str = "",
    ) -> dict[str, Any]:
        q = (query or "").strip().lower()
        raw_items: list[dict[str, Any]] = []
        total_non_archived = 0
        archived_count = 0
        total_messages = 0
        total_in = 0
        total_out = 0
        total_cache = 0
        total_cost = 0.0

        combined_raw: list[dict[str, Any]] = []
        known_claude_sids: set[str] = set()
        proj_root: Path | None = None
        if self._claude_projects_dir.is_dir():
            try:
                proj_root = self._claude_projects_dir.resolve()
            except OSError:
                proj_root = None

        webui_summaries = self._load_webui_session_summaries()
        with self._lock:
            busy_set = set(self._busy_sessions)
            cli_cache_snap = dict(self._cli_meta_cache)
        cli_cache_updates: dict[str, tuple[int, int, dict[str, Any] | None]] = {}

        for raw in webui_summaries:
            csid = str(raw.get("claudeSessionId") or "").strip()
            if csid:
                known_claude_sids.add(csid)
            jp_str = str(raw.get("jsonlPath") or "")
            if jp_str and proj_root is not None:
                jp = Path(jp_str)
                if self._is_safe_cli_jsonl(jp, proj_root=proj_root):
                    try:
                        st = jp.stat()
                        cache_key = os.path.normcase(str(jp.resolve()))
                        cached = cli_cache_snap.get(cache_key)
                        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                            live_cli = cached[2]
                        else:
                            live_cli = _parse_cli_jsonl_summary(jp, st=st)
                            cli_cache_updates[cache_key] = (st.st_mtime_ns, st.st_size, live_cli)
                        if live_cli:
                            raw = dict(raw)
                            if (live_cli.get("updatedAt") or "") > (raw.get("updatedAt") or ""):
                                raw["updatedAt"] = live_cli["updatedAt"]
                            if live_cli.get("lastUsage"):
                                raw["lastUsage"] = live_cli["lastUsage"]
                            raw["messageCount"] = max(int(raw.get("messageCount") or 0), int(live_cli.get("messageCount") or 0))
                    except OSError:
                        pass
            combined_raw.append(raw)

        if cli_cache_updates:
            with self._lock:
                self._cli_meta_cache.update(cli_cache_updates)

        for native in self._scan_native_cli_sessions(known_claude_sids):
            combined_raw.append(native)

        for raw in combined_raw:
            sid = str(raw.get("sessionId") or "")
            if not sid:
                continue
            meta = sessions_store.get_meta(sid) if sessions_store is not None else {}
            is_archived = bool(meta.get("archived", False))
            is_pinned = bool(meta.get("pinned", False))
            if is_archived:
                archived_count += 1
            else:
                total_non_archived += 1
            msgs = raw.get("messages") or []
            msg_cnt = int(raw.get("messageCount") or len(msgs))
            usage = raw.get("lastUsage") if isinstance(raw.get("lastUsage"), dict) else {}
            in_tok = int(usage.get("input_tokens") or usage.get("inputTokens") or 0)
            out_tok = int(usage.get("output_tokens") or usage.get("outputTokens") or 0)
            cache_tok = int(usage.get("cache_read_input_tokens") or usage.get("cacheReadTokens") or 0)
            cost_usd = float(raw.get("totalCostUsd") or 0.0)
            if not is_archived:
                total_messages += msg_cnt
                total_in += in_tok
                total_out += out_tok
                total_cache += cache_tok
                total_cost += cost_usd
            if is_archived and not include_archived:
                continue
            title = str(raw.get("customTitle") or raw.get("title") or sid)
            cwd = str(raw.get("cwd") or self.default_cwd)
            ws_name = _workspace_label(cwd)
            if q and q not in title.lower() and q not in sid.lower() and q not in cwd.lower() and q not in ws_name.lower():
                continue
            model_key = str(raw.get("model") or "default")
            m_label, m_color = _MODEL_META.get(model_key, (model_key, "#d97757"))
            raw_items.append({
                "sessionId": sid,
                "title": title,
                "customTitle": str(raw.get("customTitle") or ""),
                "source": str(raw.get("source") or "webui"),
                "model": model_key,
                "modelLabel": m_label,
                "modelColor": m_color,
                "effort": str(raw.get("effort") or "default"),
                "permissionMode": str(raw.get("permissionMode") or "plan"),
                "cwd": cwd,
                "workspaceName": ws_name,
                "createdAt": str(raw.get("createdAt") or ""),
                "updatedAt": str(raw.get("updatedAt") or ""),
                "messageCount": msg_cnt,
                "pinned": is_pinned,
                "archived": is_archived,
                "costUsd": round(cost_usd, 6),
                "inputTokens": in_tok,
                "outputTokens": out_tok,
                "cacheReadTokens": cache_tok,
            })

        raw_items.sort(key=lambda x: x.get("updatedAt") or "", reverse=True)
        pinned = [s for s in raw_items if s.get("pinned")]
        normal = [s for s in raw_items if not s.get("pinned")]
        if sessions_store is not None:
            pinned = sessions_store.apply_custom_order("claude_pinned", pinned, "sessionId")
            normal = sessions_store.apply_custom_order("claude_all", normal, "sessionId")

        groups_map: dict[str, dict[str, Any]] = {}
        for s in normal:
            gkey = s.get("cwd") or "__default__"
            grp = groups_map.get(gkey)
            if grp is None:
                grp = {
                    "cwd": s.get("cwd") or "",
                    "name": s.get("workspaceName") or _workspace_label(s.get("cwd") or ""),
                    "sessions": [],
                }
                groups_map[gkey] = grp
            grp["sessions"].append(s)

        groups = list(groups_map.values())
        groups.sort(
            key=lambda g: max((s.get("updatedAt") or "" for s in g["sessions"]), default=""),
            reverse=True,
        )
        if sessions_store is not None:
            for g in groups:
                sec_key = "claude_group:" + (g["cwd"] or "__default__")
                g["sessions"] = sessions_store.apply_custom_order(sec_key, g["sessions"], "sessionId")

        sec_order = sessions_store.get_section_order("__claude_sections__") if sessions_store is not None else []
        return {
            "sessions": pinned + normal,
            "pinned": pinned,
            "groups": groups,
            "archivedCount": archived_count,
            "sectionOrder": sec_order,
            "summary": {
                "sessionCount": total_non_archived,
                "activeCount": len(busy_set),
                "totalMessages": total_messages,
                "totalInputTokens": total_in,
                "totalOutputTokens": total_out,
                "totalCacheReadTokens": total_cache,
                "totalCostUsd": round(total_cost, 4),
            },
        }

    def get_analytics_sessions(self) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Return (parsed_sessions, titles_map) in analytics_engine's exact schema."""
        parsed_list: list[dict[str, Any]] = []
        titles: dict[str, str] = {}
        with self._lock:
            known_claude_sids: set[str] = set()
            seen_jsonl_paths: set[str] = set()
            candidates: list[dict[str, Any]] = []
            for p in self.chats_dir.glob("claude_*.json"):
                try:
                    raw = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(raw, dict):
                    continue
                csid = str(raw.get("claudeSessionId") or "").strip()
                if csid:
                    known_claude_sids.add(csid)
                candidates.append(raw)
            for native in self._scan_native_cli_sessions_locked(known_claude_sids):
                candidates.append(native)

            for raw in candidates:
                sid = str(raw.get("sessionId") or "")
                if not sid:
                    continue
                titles[sid] = str(raw.get("customTitle") or raw.get("title") or sid)
                jp_str = str(raw.get("jsonlPath") or "")
                if jp_str and self._is_safe_cli_jsonl(Path(jp_str)):
                    seen_jsonl_paths.add(jp_str)
                    jp = Path(jp_str)
                    try:
                        st = jp.stat()
                        cached = self._cli_analytics_cache.get(jp_str)
                        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                            parsed = cached[2]
                        else:
                            parsed = _parse_cli_jsonl_analytics(sid, jp)
                            self._cli_analytics_cache[jp_str] = (st.st_mtime_ns, st.st_size, parsed)
                        if parsed:
                            parsed_list.append(parsed)
                        continue
                    except OSError:
                        pass

                # WebUI-only session JSON without a linked JSONL
                steps: list[dict[str, Any]] = []
                tools: list[dict[str, Any]] = []
                user_turns: list[float] = []
                first_ts = _parse_iso_ts_val(str(raw.get("createdAt") or ""))
                last_ts = _parse_iso_ts_val(str(raw.get("updatedAt") or "")) or first_ts
                last_model = str(raw.get("model") or "claude-default")
                usage = raw.get("lastUsage") if isinstance(raw.get("lastUsage"), dict) else {}
                msgs = list(raw.get("messages") or [])
                asst_indices = [i for i, m in enumerate(msgs) if isinstance(m, dict) and m.get("role") != "user"]
                last_asst_idx = asst_indices[-1] if asst_indices else -1
                for idx, m in enumerate(msgs):
                    if not isinstance(m, dict):
                        continue
                    mts = _parse_iso_ts_val(str(m.get("createdAt") or "")) or last_ts
                    if mts > 0:
                        if first_ts == 0.0 or mts < first_ts:
                            first_ts = mts
                        if mts > last_ts:
                            last_ts = mts
                    if m.get("role") == "user":
                        user_turns.append(mts)
                    else:
                        m_model = str(m.get("model") or last_model or "claude-default")
                        last_model = m_model
                        t_list = [t for t in (m.get("tools") or []) if isinstance(t, dict)]
                        call_names = [
                            str(t.get("name") or t.get("kind") or str(t.get("title") or "tool").split(":", 1)[0]).strip() or "tool"
                            for t in t_list
                        ]
                        for t, cname in zip(t_list, call_names):
                            ok_t = str(t.get("status") or "completed") != "failed"
                            tools.append({"ts": mts, "name": cname, "ok": ok_t, "err": "" if ok_t else "failed"})
                        if idx == last_asst_idx and usage:
                            in_t = int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
                            c_t = int(usage.get("cache_read_input_tokens") or 0)
                            o_t = int(usage.get("output_tokens") or 0)
                        else:
                            in_t = c_t = 0
                            o_t = max(1, len(str(m.get("text") or "")) // 4)
                        steps.append({
                            "ts": mts, "model": m_model, "in": in_t, "cache": c_t, "out": o_t,
                            "think": 0, "ans": o_t, "tools": call_names, "durSec": 0.0,
                        })
                if steps or user_turns:
                    parsed_list.append({
                        "sessionId": sid, "steps": steps, "tools": tools,
                        "subagentInvokes": {}, "compacts": [], "sysErrors": [],
                        "userTurns": user_turns, "latenciesMs": [],
                        "lastModel": last_model, "firstTs": first_ts, "lastTs": last_ts, "lastStatus": "done",
                    })
            for stale_k in [k for k in self._cli_analytics_cache if k not in seen_jsonl_paths]:
                self._cli_analytics_cache.pop(stale_k, None)
        return parsed_list, titles

    def rename_session(self, session_id: str, title: str) -> dict[str, Any]:
        clean = str(title or "").strip()[:120]
        with self._lock:
            sess = self._ensure_session_materialized_locked(session_id)
            if sess is None:
                return {"ok": False, "error": "找不到該 Claude Code 對話"}
            sess["customTitle"] = clean
            if clean:
                sess["title"] = clean
            sess["updatedAt"] = _now_iso()
            self._write_session_locked(sess)
        return {"ok": True, "sessionId": session_id, "title": sess["title"]}

    def delete_session(self, session_id: str) -> dict[str, Any]:
        self.cancel_turn(session_id)
        with self._lock:
            self._queues.pop(session_id, None)
            self._interrupt_resume_sessions.discard(session_id)
            self._live_turns.pop(session_id, None)
            existing = self._read_session_locked(session_id)
            is_native = bool((existing and existing.get("source") == "cli") or session_id in self._cli_index)
            try:
                p = self._session_path(session_id)
                if p.is_file():
                    p.unlink()
            except ValueError:
                return {"ok": False, "error": "無效的 Claude Code 對話 ID"}
            if is_native:
                hidden = self._load_hidden_cli_locked()
                hidden.add(session_id)
                self._save_hidden_cli_locked(hidden)
                self._cli_index.pop(session_id, None)
        return {"ok": True, "sessionId": session_id}

    def build_config_options(self, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            prefs = self._effective_prefs_locked()
            is_materialized = bool(session_id and self._read_session_locked(session_id) is not None)
        sess = self.get_session(session_id) if session_id else None
        if sess is None:
            cur_model = prefs["model"]
            cur_effort = prefs["effort"]
            cur_perm = prefs["permissionMode"]
        elif not is_materialized and sess.get("source") == "cli":
            cur_model = str(sess.get("model") or prefs["model"])
            cur_effort = prefs["effort"]
            cur_perm = prefs["permissionMode"]
        else:
            cur_model = str(sess.get("model") or prefs["model"])
            cur_effort = str(sess.get("effort") or prefs["effort"])
            cur_perm = str(sess.get("permissionMode") or prefs["permissionMode"])
        allowed_perms = _allowed_perm_modes()
        if cur_model not in _VALID_MODELS:
            cur_model = "default"
        if cur_effort not in _VALID_EFFORTS:
            cur_effort = "default"
        if cur_perm not in allowed_perms:
            cur_perm = "plan"
        perm_opts = list(CLAUDE_PERMISSION_MODES)
        if _bypass_allowed():
            perm_opts.append(_BYPASS_PERM_OPTION)
        return [
            {
                "id": "model",
                "name": "Claude Model",
                "type": "select",
                "currentValue": cur_model,
                "options": [{"value": v, "name": lbl} for v, lbl in CLAUDE_MODEL_OPTIONS],
            },
            {
                "id": "effort",
                "name": "Effort",
                "type": "select",
                "currentValue": cur_effort,
                "options": [{"value": v, "name": lbl} for v, lbl in CLAUDE_EFFORT_OPTIONS],
            },
            {
                "id": "permission_mode",
                "name": "Permission",
                "type": "select",
                "currentValue": cur_perm,
                "options": [{"value": v, "name": lbl} for v, lbl in perm_opts],
            },
        ]

    def set_session_config(self, session_id: str, config_id: str, value: str) -> dict[str, Any]:
        with self._lock:
            sess = self._ensure_session_materialized_locked(session_id)
            if sess is None:
                return {"ok": False, "error": "找不到該 Claude Code 對話"}
            if config_id == "model" and value in _VALID_MODELS:
                sess["model"] = value
                self._update_pref_locked(config_id, value)
            elif config_id == "effort" and value in _VALID_EFFORTS:
                sess["effort"] = value
                self._update_pref_locked(config_id, value)
            elif config_id == "permission_mode" and value in _allowed_perm_modes():
                sess["permissionMode"] = value
                self._update_pref_locked(config_id, value)
            sess["updatedAt"] = _now_iso()
            self._write_session_locked(sess)
        return {"ok": True, "configOptions": self.build_config_options(session_id)}

    def get_history(self, session_id: str, before: int | None = None, limit: int = 40) -> dict[str, Any]:
        sess = self.get_session(session_id)
        if sess is None:
            return {"ok": True, "sessionId": session_id, "items": [], "hasMore": False, "nextBefore": 0}
        jp_str = str(sess.get("jsonlPath") or "")
        msgs: list[dict[str, Any]]
        if jp_str and self._is_safe_cli_jsonl(Path(jp_str)):
            jp = Path(jp_str)
            try:
                st = jp.stat()
                sig = (st.st_mtime_ns, st.st_size)
            except OSError:
                sig = None
            cached_msgs: list[dict[str, Any]] | None = None
            if sig is not None:
                with self._lock:
                    hit = self._cli_history_cache.get(jp_str)
                    if hit is not None and hit[0] == sig[0] and hit[1] == sig[1]:
                        cached_msgs = hit[2]
            if cached_msgs is not None:
                msgs = cached_msgs
            else:
                parsed_msgs = _parse_cli_jsonl_messages(jp)
                if sig is not None:
                    with self._lock:
                        if len(self._cli_history_cache) >= 16:
                            self._cli_history_cache.pop(next(iter(self._cli_history_cache)))
                        self._cli_history_cache[jp_str] = (sig[0], sig[1], parsed_msgs)
                msgs = parsed_msgs
        else:
            msgs = list(sess.get("messages") or [])
        total = len(msgs)
        end = total if before is None else max(0, min(total, before))
        start = max(0, end - max(1, min(100, limit)))
        items: list[dict[str, Any]] = []
        for idx, m in enumerate(msgs[start:end], start=start):
            role = "user" if m.get("role") == "user" else "ai"
            thought_txt = str(m.get("thought") or "")
            items.append({
                "index": idx,
                "role": role,
                "text": str(m.get("text") or ""),
                "thoughts": [thought_txt] if thought_txt else [],
                "tools": [dict(t) for t in (m.get("tools") or []) if isinstance(t, dict)],
                "images": [],
                "createdAt": str(m.get("createdAt") or ""),
                "model": str(m.get("model") or ""),
            })
        return {
            "ok": True,
            "sessionId": session_id,
            "total": total,
            "hasMore": start > 0,
            "nextBefore": start,
            "items": items,
        }

    def get_context(self, session_id: str) -> dict[str, Any]:
        sess = self.get_session(session_id)
        max_win = 200000
        if sess is None:
            return {
                "ok": True,
                "sessionId": session_id,
                "available": False,
                "isClaude": True,
                "maxWindow": max_win,
                "model": "✦ Claude",
            }
        usage = sess.get("lastUsage") or {}
        base_in = int(usage.get("input_tokens") or 0)
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        cache_create = int(usage.get("cache_creation_input_tokens") or 0)
        prompt_tok = base_in + cache_read + cache_create
        comp_tok = int(usage.get("output_tokens") or 0)
        total_tok = prompt_tok + comp_tok
        used_pct = min(100.0, round((total_tok / max_win) * 100.0, 1)) if total_tok > 0 else 0.0
        cache_hit_pct = round((cache_read / prompt_tok) * 100.0, 1) if (prompt_tok > 0 and cache_read > 0) else 0.0
        return {
            "ok": True,
            "sessionId": session_id,
            "available": total_tok > 0,
            "isClaude": True,
            "model": f"✦ {sess.get('model') or 'Claude'}",
            "totalContextTokens": total_tok,
            "maxWindow": max_win,
            "usedPct": used_pct,
            "inputTokens": prompt_tok,
            "cacheReadTokens": cache_read,
            "outputTokens": comp_tok,
            "cacheHitPct": cache_hit_pct,
            "totalCostUsd": round(float(sess.get("totalCostUsd") or 0.0), 6),
        }

    # ------------------------------------------------------------------
    # Busy / Queue / Live Snapshot / Cancel
    # ------------------------------------------------------------------
    def is_busy(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._busy_sessions

    def get_busy_sessions(self) -> list[str]:
        with self._lock:
            return sorted(self._busy_sessions)

    def list_queue(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"id": it["id"], "preview": it["preview"], "mode": str(it.get("mode") or "queue"), "createdAt": it["createdAt"]}
                for it in self._queues.get(session_id, [])
            ]

    def remove_queued_item(self, item_id: str) -> tuple[bool, list[dict[str, Any]], str]:
        removed_sid = ""
        snap: list[dict[str, Any]] = []
        with self._lock:
            for sid, q in self._queues.items():
                for idx, it in enumerate(q):
                    if it.get("id") == item_id:
                        q.pop(idx)
                        snap = self.list_queue(sid)
                        removed_sid = sid
                        break
                if removed_sid:
                    break
        if removed_sid:
            self._broadcast("queue_update", {"sessionId": removed_sid, "queue": snap})
            return True, snap, removed_sid
        return False, [], ""

    def promote_queued_item(self, item_id: str) -> tuple[bool, list[dict[str, Any]], str]:
        target_sid = ""
        snap: list[dict[str, Any]] = []
        proc_to_kill: subprocess.Popen[str] | None = None
        dispatch_item: dict[str, Any] | None = None
        dispatch_cancel_ev: threading.Event | None = None
        with self._lock:
            for sid, q in self._queues.items():
                for idx, it in enumerate(q):
                    if it.get("id") == item_id:
                        found = q.pop(idx)
                        found["mode"] = "interrupt"
                        target_sid = sid
                        if sid in self._busy_sessions:
                            q.insert(0, found)
                            self._interrupt_resume_sessions.add(sid)
                            ev = self._cancel_flags.get(sid)
                            if ev is not None:
                                ev.set()
                            proc_to_kill = self._active_procs.get(sid)
                        else:
                            next_text = _extract_prompt_text(found.get("blocks") or [])
                            sess = self._ensure_session_materialized_locked(sid)
                            if next_text and sess is not None:
                                self._interrupt_resume_sessions.discard(sid)
                                self._busy_sessions.add(sid)
                                dispatch_cancel_ev = threading.Event()
                                self._cancel_flags[sid] = dispatch_cancel_ev
                                dispatch_item = found
                            else:
                                q.insert(0, found)
                        snap = self.list_queue(sid)
                        break
                if target_sid:
                    break
        if not target_sid:
            return False, [], ""
        if proc_to_kill is not None:
            _terminate_proc_tree(proc_to_kill)
        self._broadcast("queue_update", {"sessionId": target_sid, "queue": snap})
        if dispatch_item is not None and dispatch_cancel_ev is not None:
            next_blocks = dispatch_item.get("blocks") or []
            next_text = _extract_prompt_text(next_blocks)
            self._broadcast(
                "interject_dispatched",
                {
                    "id": dispatch_item["id"],
                    "mode": "interrupt",
                    "sessionId": target_sid,
                    "preview": dispatch_item["preview"],
                    "prompt": next_blocks,
                },
            )
            self._pool_changed()
            t = threading.Thread(
                target=self._run_turn_thread,
                args=(target_sid, next_blocks, next_text, str(dispatch_item.get("cwd") or ""), dispatch_cancel_ev),
                name=f"claude-turn-{target_sid[-6:]}",
                daemon=True,
            )
            t.start()
        return True, snap, target_sid

    def get_live_turn_snapshot(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            lt = self._live_turns.get(session_id)
            if not lt:
                return None
            return {
                "userBlocks": [dict(b) for b in (lt.get("userBlocks") or []) if isinstance(b, dict)],
                "text": str(lt.get("text") or ""),
                "thoughts": str(lt.get("thoughts") or ""),
                "tools": [dict(t) for t in (lt.get("tools") or {}).values()],
                "timeline": list(lt.get("timeline") or []),
                "startedAt": str(lt.get("startedAt") or ""),
            }

    def cancel_turn(self, session_id: str, *, resume_queue: bool = False) -> bool:
        proc: subprocess.Popen[str] | None = None
        had_turn = False
        with self._lock:
            if resume_queue:
                self._interrupt_resume_sessions.add(session_id)
            else:
                self._interrupt_resume_sessions.discard(session_id)
            ev = self._cancel_flags.get(session_id)
            if ev is not None:
                ev.set()
                had_turn = True
            proc = self._active_procs.get(session_id)
        if proc is not None:
            _terminate_proc_tree(proc)
            return True
        return had_turn

    def stop(self) -> None:
        with self._lock:
            sids = set(self._active_procs.keys()) | set(self._cancel_flags.keys())
        for sid in sids:
            self.cancel_turn(sid)

    # ------------------------------------------------------------------
    # Prompt Execution (Streaming NDJSON)
    # ------------------------------------------------------------------
    def submit_prompt(
        self,
        session_id: str,
        blocks: list[dict[str, Any]],
        cwd: str = "",
        mode: str = "queue",
    ) -> dict[str, Any]:
        prompt_text = _extract_prompt_text(blocks)
        if not prompt_text:
            raise ValueError("Empty prompt")
        norm_mode = "interrupt" if str(mode or "").strip().lower() == "interrupt" else "queue"
        proc_to_kill: subprocess.Popen[str] | None = None

        with self._lock:
            sess = self._ensure_session_materialized_locked(session_id)
            if sess is None:
                raise FileNotFoundError(f"找不到該 Claude Code 對話：{session_id}")
            if session_id in self._busy_sessions:
                item = {
                    "id": f"clq_{uuid.uuid4().hex[:8]}",
                    "blocks": blocks,
                    "cwd": cwd,
                    "mode": norm_mode,
                    "preview": prompt_text[:80],
                    "createdAt": _now_iso(),
                }
                q = self._queues.setdefault(session_id, [])
                if norm_mode == "interrupt":
                    q.insert(0, item)
                    self._interrupt_resume_sessions.add(session_id)
                    ev = self._cancel_flags.get(session_id)
                    if ev is not None:
                        ev.set()
                    proc_to_kill = self._active_procs.get(session_id)
                else:
                    q.append(item)
                snap = self.list_queue(session_id)
                queued = True
            else:
                queued = False
                self._interrupt_resume_sessions.discard(session_id)
                self._busy_sessions.add(session_id)
                cancel_ev = threading.Event()
                self._cancel_flags[session_id] = cancel_ev
        if queued:
            if proc_to_kill is not None:
                _terminate_proc_tree(proc_to_kill)
            self._broadcast("queue_update", {"sessionId": session_id, "queue": snap})
            return {
                "status": "interrupting" if norm_mode == "interrupt" else "queued",
                "sessionId": session_id,
                "isClaude": True,
                "queue": snap,
            }

        self._pool_changed()
        t = threading.Thread(
            target=self._run_turn_thread,
            args=(session_id, blocks, prompt_text, cwd, cancel_ev),
            name=f"claude-turn-{session_id[-6:]}",
            daemon=True,
        )
        t.start()
        return {"status": "dispatched", "sessionId": session_id, "isClaude": True}

    def _build_command(self, claude_bin: str, sess: dict[str, Any]) -> list[str]:
        cmd = _wrap_cli_cmd(claude_bin, [
            "-p",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
        ])
        claude_sid = str(sess.get("claudeSessionId") or "").strip()
        if claude_sid and not claude_sid.startswith("-") and _SAFE_CLI_UUID_RE.fullmatch(claude_sid):
            if sess.get("started"):
                cmd.extend(["--resume", claude_sid])
            else:
                cmd.extend(["--session-id", claude_sid])

        model = str(sess.get("model") or "default")
        if model and model != "default" and model in _VALID_MODELS:
            cmd.extend(["--model", model])

        detected_flags = _detect_claude_cli_flags(claude_bin)
        effort = str(sess.get("effort") or "default")
        if effort and effort != "default" and effort in _VALID_EFFORTS:
            if detected_flags is None or "--effort" in detected_flags:
                cmd.extend(["--effort", effort])

        perm_mode = str(sess.get("permissionMode") or "plan")
        if perm_mode not in _allowed_perm_modes():
            perm_mode = "plan"
        cmd.extend(["--permission-mode", perm_mode])
        if perm_mode != "bypassPermissions":
            if detected_flags is None or "--permission-prompts" in detected_flags:
                cmd.extend(["--permission-prompts", "none"])
        return cmd

    def _run_turn_thread(
        self,
        session_id: str,
        blocks: list[dict[str, Any]],
        prompt_text: str,
        cwd_override: str,
        cancel_ev: threading.Event,
    ) -> None:
        now_iso = _now_iso()
        try:
            with self._lock:
                sess = self._read_session_locked(session_id)
                if sess is None:
                    self._busy_sessions.discard(session_id)
                    self._cancel_flags.pop(session_id, None)
                    self._broadcast("prompt_error", {"sessionId": session_id, "error": "找不到 Claude Code 對話", "isClaude": True})
                    self._pool_changed()
                    return
                msgs = list(sess.get("messages") or [])
                if not msgs and not sess.get("customTitle"):
                    first_line = prompt_text.splitlines()[0].strip()[:48]
                    if first_line:
                        sess["title"] = first_line
                msgs.append({"role": "user", "text": prompt_text, "createdAt": now_iso})
                sess["messages"] = msgs
                sess["updatedAt"] = now_iso
                self._write_session_locked(sess)
                sess_copy = dict(sess)
                self._live_turns[session_id] = {
                    "userBlocks": [dict(b) for b in (blocks or []) if isinstance(b, dict)],
                    "text": "",
                    "thoughts": "",
                    "tools": {},
                    "timeline": [],
                    "startedAt": now_iso,
                }
        except Exception as exc:
            self._finish_turn(
                session_id,
                text="",
                thought="",
                tools=[],
                error=f"寫入 Claude Code 對話失敗：{redact_secrets(str(exc))}",
                interrupted=False,
                session_established=False,
            )
            return

        if cancel_ev.is_set():
            self._finish_turn(session_id, text="", thought="", tools=[], error="", interrupted=True, session_established=False)
            return

        claude_bin = _find_claude_binary()
        if not claude_bin:
            err_msg = "找不到 `claude` 執行檔，請先安裝 Claude Code CLI 或設定環境變數 `CLAUDE_CLI_PATH`。"
            self._finish_turn(session_id, text="", thought="", tools=[], error=err_msg, interrupted=False, session_established=False)
            return

        try:
            if cwd_override and cwd_override.strip():
                run_cwd = self._resolve_safe_cwd(cwd_override, strict=True)
            else:
                run_cwd = self._resolve_safe_cwd(str(sess_copy.get("cwd") or ""), strict=False)
        except PermissionError as exc:
            self._finish_turn(session_id, text="", thought="", tools=[], error=str(exc), interrupted=False, session_established=False)
            return

        cmd = self._build_command(claude_bin, sess_copy)
        acc_text: list[str] = []
        acc_thought: list[str] = []
        tools_map: dict[str, dict[str, Any]] = {}
        got_stream_text = False
        got_stream_thought = False
        session_established = False
        returned_claude_sid = str(sess_copy.get("claudeSessionId") or "")
        returned_model = str(sess_copy.get("model") or "default")
        usage_info: dict[str, Any] = {}
        cost_usd = 0.0
        result_error = ""
        stderr_lines: list[str] = []

        try:
            popen_kw: dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "cwd": run_cwd,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "bufsize": 1,
                "env": _build_claude_env(),
            }
            if os.name == "nt":
                popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            else:
                popen_kw["start_new_session"] = True

            proc = subprocess.Popen(cmd, **popen_kw)
            aborted_early = False
            with self._lock:
                if cancel_ev.is_set():
                    aborted_early = True
                else:
                    self._active_procs[session_id] = proc
            if aborted_early:
                _terminate_proc_tree(proc)
                self._finish_turn(session_id, text="", thought="", tools=[], error="", interrupted=True, session_established=False)
                return

            def _write_stdin() -> None:
                if proc.stdin is None:
                    return
                try:
                    proc.stdin.write(prompt_text)
                except Exception:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass

            def _drain_stderr() -> None:
                if proc.stderr is None:
                    return
                for line in proc.stderr:
                    if len(stderr_lines) < 40:
                        stderr_lines.append(line.rstrip("\r\n"))

            in_thread = threading.Thread(target=_write_stdin, daemon=True)
            err_thread = threading.Thread(target=_drain_stderr, daemon=True)
            in_thread.start()
            err_thread.start()

            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    if cancel_ev.is_set():
                        break
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(ev, dict):
                        continue

                    ev_type = ev.get("type")
                    raw_ev_sid = str(ev.get("session_id") or "").strip()
                    if raw_ev_sid and not raw_ev_sid.startswith("-") and _SAFE_CLI_UUID_RE.fullmatch(raw_ev_sid):
                        returned_claude_sid = raw_ev_sid

                    if ev_type == "system" and ev.get("subtype") == "init":
                        session_established = True
                        if ev.get("model"):
                            returned_model = str(ev["model"])

                    elif ev_type == "stream_event":
                        inner = ev.get("event")
                        if isinstance(inner, dict) and inner.get("type") == "content_block_delta":
                            delta = inner.get("delta") or {}
                            dtype = delta.get("type")
                            if dtype == "text_delta":
                                chunk = str(delta.get("text") or "")
                                if chunk:
                                    got_stream_text = True
                                    session_established = True
                                    acc_text.append(chunk)
                                    self._update_live_turn(session_id, text_delta=chunk)
                                    self._broadcast(
                                        "session_update",
                                        {"sessionId": session_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}}},
                                    )
                            elif dtype == "thinking_delta":
                                chunk = str(delta.get("thinking") or "")
                                if chunk:
                                    got_stream_thought = True
                                    session_established = True
                                    acc_thought.append(chunk)
                                    self._update_live_turn(session_id, thought_delta=chunk)
                                    self._broadcast(
                                        "session_update",
                                        {"sessionId": session_id, "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": chunk}}},
                                    )

                    elif ev_type == "assistant":
                        session_established = True
                        msg = ev.get("message") or {}
                        if msg.get("model"):
                            returned_model = str(msg["model"])
                        for blk in msg.get("content") or ():
                            if not isinstance(blk, dict):
                                continue
                            btype = blk.get("type")
                            if btype == "tool_use":
                                tid = str(blk.get("id") or f"tool_{len(tools_map)}")
                                if tid in tools_map:
                                    continue
                                tname = str(blk.get("name") or "tool")
                                preview = _format_tool_input_preview(blk.get("input"))
                                title = f"{tname}: {preview}" if preview else tname
                                raw_in_obj = blk.get("input")
                                raw_in_str = ""
                                if raw_in_obj is not None:
                                    try:
                                        raw_in_str = redact_secrets(json.dumps(raw_in_obj, ensure_ascii=False))[:4000]
                                    except Exception:
                                        raw_in_str = redact_secrets(str(raw_in_obj))[:4000]
                                tool_entry = {
                                    "toolCallId": tid,
                                    "name": tname,
                                    "title": title,
                                    "kind": tname.lower(),
                                    "status": "in_progress",
                                    "rawInput": raw_in_str,
                                    "rawOutput": "",
                                }
                                tools_map[tid] = tool_entry
                                self._update_live_turn(session_id, tool_entry=tool_entry)
                                self._broadcast(
                                    "session_update",
                                    {"sessionId": session_id, "update": {"sessionUpdate": "tool_call", "toolCallId": tid, "title": title, "status": "in_progress"}},
                                )
                            elif btype == "text" and not got_stream_text:
                                chunk = str(blk.get("text") or "")
                                if chunk:
                                    acc_text.append(chunk)
                                    self._update_live_turn(session_id, text_delta=chunk)
                                    self._broadcast(
                                        "session_update",
                                        {"sessionId": session_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}}},
                                    )
                            elif btype == "thinking" and not got_stream_thought:
                                chunk = str(blk.get("thinking") or "")
                                if chunk:
                                    acc_thought.append(chunk)
                                    self._update_live_turn(session_id, thought_delta=chunk)
                                    self._broadcast(
                                        "session_update",
                                        {"sessionId": session_id, "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": chunk}}},
                                    )

                    elif ev_type == "user":
                        msg = ev.get("message") or {}
                        for blk in msg.get("content") or ():
                            if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                                continue
                            tid = str(blk.get("tool_use_id") or "")
                            status = "failed" if blk.get("is_error") else "completed"
                            if tid in tools_map:
                                tools_map[tid]["status"] = status
                                out_val = blk.get("content")
                                if isinstance(out_val, str):
                                    tools_map[tid]["rawOutput"] = redact_secrets(out_val)[:4000]
                                elif isinstance(out_val, list):
                                    parts = [str(x.get("text") or "") for x in out_val if isinstance(x, dict) and x.get("type") == "text"]
                                    tools_map[tid]["rawOutput"] = redact_secrets("\n".join(parts))[:4000]
                            self._update_live_turn(session_id, tool_status=(tid, status))
                            self._broadcast(
                                "session_update",
                                {"sessionId": session_id, "update": {"sessionUpdate": "tool_call_update", "toolCallId": tid, "status": status}},
                            )

                    elif ev_type == "result":
                        if isinstance(ev.get("usage"), dict):
                            usage_info = dict(ev["usage"])
                        if ev.get("total_cost_usd") is not None:
                            try:
                                cost_usd = float(ev["total_cost_usd"])
                            except (TypeError, ValueError):
                                pass
                        if ev.get("is_error"):
                            result_error = redact_secrets(str(ev.get("result") or "Claude Code 回傳錯誤"))
                        else:
                            session_established = True
                            if not acc_text and ev.get("result"):
                                chunk = str(ev["result"])
                                acc_text.append(chunk)
                                self._update_live_turn(session_id, text_delta=chunk)
                                self._broadcast(
                                    "session_update",
                                    {"sessionId": session_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}}},
                                )

            if cancel_ev.is_set() and proc.poll() is None:
                _terminate_proc_tree(proc)
            rc = proc.wait()
            in_thread.join(timeout=1.0)
            err_thread.join(timeout=1.5)
            interrupted = cancel_ev.is_set()
            if not interrupted and not result_error and rc != 0:
                stderr_tail = redact_secrets(" | ".join(s for s in stderr_lines[-5:] if s))
                hint = "（若顯示未知參數，請更新 Claude Code CLI 至 v2.1.259+）" if "unknown option" in stderr_tail.lower() else ""
                result_error = f"Claude Code 執行失敗 (exit {rc}){': ' + stderr_tail if stderr_tail else ''}{hint}"

            self._finish_turn(
                session_id,
                text="".join(acc_text),
                thought="".join(acc_thought),
                tools=list(tools_map.values()),
                error=result_error,
                interrupted=interrupted,
                session_established=session_established,
                claude_sid=returned_claude_sid,
                model=returned_model,
                usage=usage_info,
                cost_usd=cost_usd,
            )
        except Exception as exc:
            self._finish_turn(
                session_id,
                text="".join(acc_text),
                thought="".join(acc_thought),
                tools=list(tools_map.values()),
                error=f"啟動 Claude Code 失敗：{redact_secrets(str(exc))}",
                interrupted=cancel_ev.is_set(),
                session_established=session_established,
            )

    def _update_live_turn(
        self,
        session_id: str,
        *,
        text_delta: str = "",
        thought_delta: str = "",
        tool_entry: dict[str, Any] | None = None,
        tool_status: tuple[str, str] | None = None,
    ) -> None:
        with self._lock:
            snap = self._live_turns.get(session_id)
            if snap is None:
                return
            if text_delta:
                snap["text"] = str(snap.get("text") or "") + text_delta
            if thought_delta:
                snap["thoughts"] = str(snap.get("thoughts") or "") + thought_delta
            if tool_entry is not None:
                tid = str(tool_entry.get("toolCallId") or "")
                snap.setdefault("tools", {})[tid] = dict(tool_entry)
            if tool_status is not None:
                tid, status = tool_status
                tools_dict = snap.get("tools") or {}
                if tid in tools_dict:
                    tools_dict[tid]["status"] = status

    def _finish_turn(
        self,
        session_id: str,
        *,
        text: str,
        thought: str,
        tools: list[dict[str, Any]],
        error: str,
        interrupted: bool,
        session_established: bool,
        claude_sid: str = "",
        model: str = "",
        usage: dict[str, Any] | None = None,
        cost_usd: float = 0.0,
    ) -> None:
        now_iso = _now_iso()
        next_item: dict[str, Any] | None = None
        next_cancel_ev: threading.Event | None = None
        queue_snap: list[dict[str, Any]] | None = None
        with self._lock:
            self._active_procs.pop(session_id, None)
            self._cancel_flags.pop(session_id, None)
            self._live_turns.pop(session_id, None)

            sess = self._read_session_locked(session_id)
            if sess is not None:
                if claude_sid and not claude_sid.startswith("-") and _SAFE_CLI_UUID_RE.fullmatch(claude_sid):
                    sess["claudeSessionId"] = claude_sid
                if session_established:
                    sess["started"] = True
                if text or thought or tools:
                    msgs = list(sess.get("messages") or [])
                    msgs.append({
                        "role": "assistant",
                        "text": text,
                        "thought": thought,
                        "tools": tools,
                        "model": model or str(sess.get("model") or "default"),
                        "createdAt": now_iso,
                    })
                    sess["messages"] = msgs
                if usage:
                    sess["lastUsage"] = usage
                if cost_usd > 0:
                    sess["totalCostUsd"] = round(float(sess.get("totalCostUsd") or 0.0) + cost_usd, 6)
                sess["updatedAt"] = now_iso
                try:
                    self._write_session_locked(sess)
                except Exception as wexc:
                    if not error:
                        error = f"保存對話狀態失敗：{redact_secrets(str(wexc))}"

            resume_after_interrupt = session_id in self._interrupt_resume_sessions
            self._interrupt_resume_sessions.discard(session_id)
            q = self._queues.get(session_id)
            if (not interrupted or resume_after_interrupt) and q and sess is not None:
                next_item = q.pop(0)
                queue_snap = self.list_queue(session_id)
                next_cancel_ev = threading.Event()
                self._cancel_flags[session_id] = next_cancel_ev
            else:
                self._busy_sessions.discard(session_id)

        if queue_snap is not None:
            self._broadcast("queue_update", {"sessionId": session_id, "queue": queue_snap})
        if error and not interrupted:
            self._broadcast("prompt_error", {"sessionId": session_id, "error": error, "isClaude": True})
        else:
            self._broadcast(
                "prompt_done",
                {"sessionId": session_id, "interrupted": interrupted, "isClaude": True, "model": model, "createdAt": now_iso},
            )

        try:
            self._broadcast("context_update", self.get_context(session_id))
        except Exception:
            pass

        if next_item is not None and next_cancel_ev is not None:
            next_blocks = next_item.get("blocks") or []
            next_text = _extract_prompt_text(next_blocks)
            if next_text:
                self._broadcast(
                    "interject_dispatched",
                    {
                        "id": next_item["id"],
                        "mode": str(next_item.get("mode") or "queue"),
                        "sessionId": session_id,
                        "preview": next_item["preview"],
                        "prompt": next_blocks,
                    },
                )
                t = threading.Thread(
                    target=self._run_turn_thread,
                    args=(session_id, next_blocks, next_text, str(next_item.get("cwd") or ""), next_cancel_ev),
                    name=f"claude-turn-{session_id[-6:]}",
                    daemon=True,
                )
                t.start()
            else:
                with self._lock:
                    self._busy_sessions.discard(session_id)
                    self._cancel_flags.pop(session_id, None)
                self._pool_changed()
        else:
            self._pool_changed()
