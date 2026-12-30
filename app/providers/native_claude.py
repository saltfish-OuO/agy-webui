"""Zero-dependency Claude Code CLI (`claude -p --output-format stream-json`) provider for AGY WebUI v0.15.0.

Pure Python 3.10+ stdlib. Safely degrades when `claude` CLI is not installed.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

_SAFE_SID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$")
_SAFE_CLI_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_MAX_JSONL_BYTES = 128 * 1024 * 1024
_MAX_JSONL_LINE_CHARS = 2 * 1024 * 1024
_CLI_META_CACHE_VERSION = 1
_CLI_META_CACHE_MAX_ENTRIES = 5000
_JSONL_TS_RE = re.compile(r'"timestamp"\s*:\s*"([^"]{1,64})"')
_XML_NOISE_RE = re.compile(r"<(?:system-reminder|command-name|command-message|command-args|local-command-stdout|local-command-caveat)>[\s\S]*?</[^>]+>", re.I)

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
    ("default", "預設模型"),
    ("sonnet", "Claude Sonnet"),
    ("opus", "Claude Opus"),
    ("haiku", "Claude Haiku"),
]
_VALID_MODELS = {v for v, _ in CLAUDE_MODEL_OPTIONS}

CLAUDE_EFFORT_OPTIONS: list[tuple[str, str]] = [
    ("default", "預設思考深度"),
    ("low", "低 (Low)"),
    ("medium", "中 (Medium)"),
    ("high", "高 (High)"),
    ("max", "最高 (Max)"),
]
_VALID_EFFORTS = {v for v, _ in CLAUDE_EFFORT_OPTIONS}

CLAUDE_PERM_OPTIONS: list[tuple[str, str]] = [
    ("plan", "唯讀計畫 (plan)"),
    ("default", "預設詢問 (default)"),
    ("acceptEdits", "自動允許編輯 (acceptEdits)"),
    ("bypassPermissions", "全部放行 (bypassPermissions)"),
]

_SAFE_ENV_KEYS = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "COMPUTERNAME", "USERDOMAIN", "PROGRAMDATA", "ALLUSERSPROFILE",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES", "PUBLIC",
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
    "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "COLORTERM",
    "TZ", "SHELL", "USER", "USERNAME", "LOGNAME", "OS",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
    "CLAUDE_CONFIG_DIR", "API_TIMEOUT_MS",
})
_SAFE_ENV_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_")
_EXCLUDED_ENV_KEYS = frozenset({"CLAUDECODE", "AGY_DISCORD_BOT_TOKEN"})


def _allow_bypass() -> bool:
    return os.environ.get("AGY_CLAUDE_ALLOW_BYPASS", "").strip() == "1"


def _allowed_perm_modes() -> set[str]:
    modes = {"plan", "default", "acceptEdits"}
    if _allow_bypass():
        modes.add("bypassPermissions")
    return modes


def _default_claude_projects_dir() -> Path:
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return (Path(cfg) / "projects") if cfg else (Path.home() / ".claude" / "projects")


def find_claude_binary() -> str:
    override = os.environ.get("CLAUDE_CLI_BIN", "").strip()
    if override and Path(override).is_file():
        return override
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


def _wrap_cli_cmd(binary: str, args: list[str]) -> list[str]:
    if os.name == "nt" and binary.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/d", "/c", binary, *args]
    return [binary, *args]


def _build_claude_env(*, include_credentials: bool = True) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if ku in _EXCLUDED_ENV_KEYS:
            continue
        if ku in _SAFE_ENV_KEYS:
            out[k] = v
        elif include_credentials and any(ku.startswith(pref) for pref in _SAFE_ENV_PREFIXES):
            out[k] = v
    if include_credentials and not any(k.upper() == "API_TIMEOUT_MS" for k in out):
        out["API_TIMEOUT_MS"] = "1800000"
    return out


def _atomic_write_text(path: Path, text: str, *, secret: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    mode = 0o600 if secret else 0o644
    try:
        fd = os.open(str(tmp), flags, mode)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        if os.name != "nt" and secret:
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if os.name != "nt" or attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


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
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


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


def _local_ts_from_str_or_mtime(raw_ts: str, mtime: float) -> str:
    s = str(raw_ts or "").strip()
    if s:
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt.astimezone().strftime("%Y-%m-%d %H:%M")
        except ValueError:
            pass
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))


def _extract_cli_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return _XML_NOISE_RE.sub("", content).strip()
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text":
                t = _XML_NOISE_RE.sub("", str(blk.get("text") or "")).strip()
                if t:
                    parts.append(t)
        return "\n".join(parts).strip()
    return ""


def _format_tool_preview(inp: Any) -> str:
    if isinstance(inp, dict):
        for k in ("command", "file_path", "path", "pattern", "query", "url", "description"):
            val = inp.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()[:120]
    return ""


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
    msg_count = 0

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if len(line) > _MAX_JSONL_LINE_CHARS:
                    continue
                line = line.strip()
                if not line:
                    continue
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
                    content = msg.get("content")
                    if (isinstance(content, list) and content) or (isinstance(content, str) and content.strip()):
                        msg_count += 1
    except OSError:
        return None

    if msg_count <= 0:
        return None

    title = custom_title or first_user_title or f"Claude {claude_sid[:8]}"
    return {
        "id": claude_sid,
        "claudeSessionId": claude_sid,
        "jsonlPath": str(path),
        "title": title,
        "cwd": cwd,
        "model": raw_model or _map_model_alias(raw_model),
        "modelAlias": _map_model_alias(raw_model),
        "updatedAt": _local_ts_from_str_or_mtime(updated_at, st.st_mtime),
        "updatedEpoch": st.st_mtime,
        "messageCount": msg_count,
    }


class NativeClaudeEngine:
    """First-class Claude Code CLI provider for AGY WebUI v0.15.0."""

    def __init__(
        self,
        data_dir: Path,
        *,
        default_cwd: str = "",
        claude_projects_dir: Path | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.chats_dir = self.data_dir / "claude_chats"
        self.chats_dir.mkdir(parents=True, exist_ok=True)
        self._claude_projects_dir = (
            Path(claude_projects_dir) if claude_projects_dir is not None else _default_claude_projects_dir()
        )
        self._prefs_path = self.chats_dir / "_prefs.json"
        self._cli_meta_cache_path = self.chats_dir / "_cli_meta_cache.json"
        self.default_cwd = default_cwd or str(Path.cwd())

        self._lock = threading.RLock()
        self._meta_cache_write_lock = threading.Lock()
        self._cli_meta_cache: dict[str, tuple[int, int, dict[str, Any] | None]] = {}
        self._webui_meta_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
        self._cli_index: dict[str, dict[str, Any]] = {}
        self._status_cache: dict[str, Any] | None = None
        self._status_cache_ts: float = 0.0
        self._load_cli_meta_cache()

    # ------------------------------------------------------------------
    # Paths & Preferences
    # ------------------------------------------------------------------
    def _session_path(self, sid: str) -> Path:
        if not _SAFE_SID_RE.fullmatch(sid or ""):
            raise ValueError(f"無效的 Claude 對話 ID：{sid}")
        base = self.chats_dir.resolve()
        target = (base / f"{sid}.json").resolve()
        if not target.is_relative_to(base):
            raise ValueError("拒絕存取目錄外的對話檔案")
        return target

    def _load_prefs_locked(self) -> dict[str, str]:
        if not self._prefs_path.is_file() or self._prefs_path.is_symlink():
            return {}
        try:
            raw = json.loads(self._prefs_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): str(v) for k, v in raw.items() if isinstance(v, str)}
        except Exception:
            pass
        return {}

    def _effective_prefs_locked(self) -> dict[str, str]:
        raw = self._load_prefs_locked()
        model = raw.get("model", "default")
        if model not in _VALID_MODELS:
            model = "default"
        effort = raw.get("effort", "default")
        if effort not in _VALID_EFFORTS:
            effort = "default"
        perm = raw.get("permissionMode", "plan")
        if perm == "bypassPermissions" or perm not in _allowed_perm_modes():
            perm = "plan"
        return {"model": model, "effort": effort, "permissionMode": perm}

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
        elif config_id == "permission_mode" and value in _allowed_perm_modes() and value != "bypassPermissions":
            if prefs.get("permissionMode") != value:
                prefs["permissionMode"] = value
                changed = True
        if changed:
            try:
                _atomic_write_text(self._prefs_path, json.dumps(prefs, ensure_ascii=False, indent=2), secret=True)
            except OSError:
                pass

    def _read_session_locked(self, sid: str) -> dict[str, Any] | None:
        try:
            p = self._session_path(sid)
        except ValueError:
            return None
        if not p.is_file() or p.is_symlink():
            return None
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else None
        except Exception:
            return None

    def _write_session_locked(self, data: dict[str, Any]) -> None:
        sid = str(data.get("id") or "")
        p = self._session_path(sid)
        _atomic_write_text(p, json.dumps(data, ensure_ascii=False, indent=2), secret=True)

    # ------------------------------------------------------------------
    # Persistent CLI Metadata Cache & Fast Scanning
    # ------------------------------------------------------------------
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
            m, sz, sm = v.get("mtimeNs"), v.get("size"), v.get("summary")
            if isinstance(m, int) and isinstance(sz, int) and (sm is None or isinstance(sm, dict)):
                loaded[k] = (m, sz, sm)
        with self._lock:
            self._cli_meta_cache.update(loaded)

    def _save_cli_meta_cache(self, snapshot: dict[str, tuple[int, int, dict[str, Any] | None]]) -> None:
        items = list(snapshot.items())
        if len(items) > _CLI_META_CACHE_MAX_ENTRIES:
            items.sort(key=lambda kv: kv[1][0], reverse=True)
            items = items[:_CLI_META_CACHE_MAX_ENTRIES]
        payload = {
            "version": _CLI_META_CACHE_VERSION,
            "entries": {k: {"mtimeNs": m, "size": sz, "summary": sm} for k, (m, sz, sm) in items},
        }
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._meta_cache_write_lock:
            try:
                _atomic_write_text(self._cli_meta_cache_path, text, secret=True)
            except OSError:
                pass

    def _scan_native_cli_sessions(self) -> dict[str, dict[str, Any]]:
        proj_dir = self._claude_projects_dir
        if not proj_dir.is_dir():
            return {}
        try:
            proj_root = proj_dir.resolve()
        except OSError:
            return {}

        with self._lock:
            cache_snap = dict(self._cli_meta_cache)

        live_keys: set[str] = set()
        candidates: list[tuple[str, Path, os.stat_result]] = []
        cached_summaries: dict[str, dict[str, Any] | None] = {}
        to_parse: list[tuple[str, Path, os.stat_result]] = []

        try:
            with os.scandir(proj_dir) as sub_it:
                subdirs = [e for e in sub_it if e.is_dir(follow_symlinks=False)]
        except OSError:
            return {}

        for sub in subdirs:
            try:
                with os.scandir(sub.path) as file_it:
                    for entry in file_it:
                        name = entry.name
                        if not name.endswith(".jsonl") or ".orphaned-" in name or ".superseded-" in name:
                            continue
                        if not _SAFE_CLI_UUID_RE.fullmatch(name[:-6]):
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
                        live_keys.add(key)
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
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(4, len(to_parse)), thread_name_prefix="claude-scan"
            ) as pool:
                futs = {pool.submit(_parse_cli_jsonl_summary, fp, st): (key, st) for key, fp, st in to_parse}
                for fut, (key, st) in futs.items():
                    try:
                        sm = fut.result()
                    except Exception:
                        sm = None
                    newly_parsed[key] = (st.st_mtime_ns, st.st_size, sm)
        else:
            for key, fp, st in to_parse:
                newly_parsed[key] = (st.st_mtime_ns, st.st_size, _parse_cli_jsonl_summary(fp, st=st))

        new_index: dict[str, dict[str, Any]] = {}
        dirty = bool(newly_parsed)
        cache_to_save: dict[str, tuple[int, int, dict[str, Any] | None]] | None = None

        with self._lock:
            if newly_parsed:
                self._cli_meta_cache.update(newly_parsed)
            stale_keys = [k for k in self._cli_meta_cache if k not in live_keys]
            if stale_keys:
                dirty = True
                for stale in stale_keys:
                    self._cli_meta_cache.pop(stale, None)
            for key, _fp, _st in candidates:
                sm = newly_parsed[key][2] if key in newly_parsed else cached_summaries.get(key)
                if sm is None:
                    continue
                sid = str(sm.get("id") or "")
                if _SAFE_SID_RE.fullmatch(sid):
                    new_index[sid] = dict(sm)
            self._cli_index = new_index
            if dirty:
                cache_to_save = dict(self._cli_meta_cache)

        if cache_to_save is not None:
            self._save_cli_meta_cache(cache_to_save)
        return new_index

    def _load_webui_summaries(self) -> list[dict[str, Any]]:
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
            if not name.endswith(".json") or name.startswith("_") or name.startswith("."):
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
            sid = str(raw.get("id") or Path(name).stem)
            if not _SAFE_SID_RE.fullmatch(sid):
                continue
            sm = {
                "id": sid,
                "claudeSessionId": str(raw.get("claudeSessionId") or ""),
                "cwd": str(raw.get("cwd") or self.default_cwd),
                "title": str(raw.get("title") or f"Claude {sid[:8]}"),
                "model": str(raw.get("rawModel") or raw.get("model") or "default"),
                "updatedAt": str(raw.get("updatedAt") or time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))),
                "updatedEpoch": st.st_mtime,
                "jsonlPath": str(raw.get("jsonlPath") or ""),
            }
            updated[key] = (st.st_mtime_ns, st.st_size, sm)
            results.append(dict(sm))
        with self._lock:
            if updated:
                self._webui_meta_cache.update(updated)
            for stale in [k for k in self._webui_meta_cache if k not in live_keys]:
                self._webui_meta_cache.pop(stale, None)
        return results

    # ------------------------------------------------------------------
    # Public Provider API (v0.15.0 contract)
    # ------------------------------------------------------------------
    def list_sessions(self, default_cwd: str = "", keep: Any = ()) -> list[dict[str, Any]]:
        fallback_cwd = default_cwd or self.default_cwd
        webui = self._load_webui_summaries()
        native_idx = self._scan_native_cli_sessions()
        seen_ids: set[str] = set()
        seen_csids: set[str] = set()
        out: list[dict[str, Any]] = []

        for item in webui:
            sid = item["id"]
            seen_ids.add(sid)
            if item.get("claudeSessionId"):
                seen_csids.add(item["claudeSessionId"])
            out.append({
                "provider": "claude",
                "id": sid,
                "cwd": item.get("cwd") or fallback_cwd,
                "title": item.get("title") or f"Claude {sid[:8]}",
                "updatedAt": item.get("updatedAt") or "",
                "model": item.get("model") or "default",
                "_epoch": float(item.get("updatedEpoch") or 0.0),
            })

        for sid, item in native_idx.items():
            if sid in seen_ids or sid in seen_csids:
                continue
            out.append({
                "provider": "claude",
                "id": sid,
                "cwd": item.get("cwd") or fallback_cwd,
                "title": item.get("title") or f"Claude {sid[:8]}",
                "updatedAt": item.get("updatedAt") or "",
                "model": item.get("model") or "default",
                "_epoch": float(item.get("updatedEpoch") or 0.0),
            })

        out.sort(key=lambda x: x.get("_epoch", 0.0), reverse=True)
        for item in out:
            item.pop("_epoch", None)
        return out

    def create_session(self, cwd: str, title: str = "") -> dict[str, Any]:
        sid = str(uuid.uuid4())
        now_str = time.strftime("%Y-%m-%d %H:%M")
        with self._lock:
            prefs = self._effective_prefs_locked()
            rec: dict[str, Any] = {
                "id": sid,
                "claudeSessionId": sid,
                "started": False,
                "cwd": cwd,
                "title": (title or "").strip() or "新對話 (CLAUDE)",
                "model": prefs["model"],
                "effort": prefs["effort"],
                "permissionMode": prefs["permissionMode"],
                "updatedAt": now_str,
                "messages": [],
            }
            self._write_session_locked(rec)
        return {
            "id": sid,
            "provider": "claude",
            "title": rec["title"],
            "cwd": cwd,
            "updatedAt": now_str,
            "model": prefs["model"],
        }

    def _ensure_session_locked(self, sid: str, cwd: str = "") -> dict[str, Any]:
        sess = self._read_session_locked(sid)
        if sess is not None:
            return sess
        native = self._cli_index.get(sid)
        if native is None:
            self._scan_native_cli_sessions()
            native = self._cli_index.get(sid)
        prefs = self._effective_prefs_locked()
        if native is not None:
            sess = {
                "id": sid,
                "claudeSessionId": str(native.get("claudeSessionId") or sid),
                "started": True,
                "jsonlPath": str(native.get("jsonlPath") or ""),
                "cwd": cwd or str(native.get("cwd") or self.default_cwd),
                "title": str(native.get("title") or f"Claude {sid[:8]}"),
                "model": str(native.get("modelAlias") or prefs["model"]),
                "rawModel": str(native.get("model") or ""),
                "effort": prefs["effort"],
                "permissionMode": prefs["permissionMode"],
                "updatedAt": str(native.get("updatedAt") or time.strftime("%Y-%m-%d %H:%M")),
                "messages": [],
            }
            self._write_session_locked(sess)
            return sess
        sess = {
            "id": sid,
            "claudeSessionId": sid if _SAFE_CLI_UUID_RE.fullmatch(sid) else str(uuid.uuid4()),
            "started": False,
            "cwd": cwd or self.default_cwd,
            "title": f"Claude {sid[:8]}",
            "model": prefs["model"],
            "effort": prefs["effort"],
            "permissionMode": prefs["permissionMode"],
            "updatedAt": time.strftime("%Y-%m-%d %H:%M"),
            "messages": [],
        }
        self._write_session_locked(sess)
        return sess

    def build_config_options(self, sid: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            prefs = self._effective_prefs_locked()
            sess = self._read_session_locked(sid) if sid else None
            if sess is None and sid and sid in self._cli_index:
                native = self._cli_index[sid]
                cur_model = str(native.get("modelAlias") or prefs["model"])
                cur_effort = prefs["effort"]
                cur_perm = prefs["permissionMode"]
            else:
                cur_model = str((sess or {}).get("model") or prefs["model"])
                cur_effort = str((sess or {}).get("effort") or prefs["effort"])
                cur_perm = str((sess or {}).get("permissionMode") or prefs["permissionMode"])
        if cur_model not in _VALID_MODELS:
            cur_model = "default"
        if cur_effort not in _VALID_EFFORTS:
            cur_effort = "default"
        allowed_perms = _allowed_perm_modes()
        if cur_perm not in allowed_perms:
            cur_perm = "plan"
        perm_opts = [{"value": v, "name": lbl} for v, lbl in CLAUDE_PERM_OPTIONS if v in allowed_perms]
        return [
            {
                "id": "model",
                "name": "模型",
                "category": "model",
                "type": "select",
                "currentValue": cur_model,
                "options": [{"value": v, "name": lbl} for v, lbl in CLAUDE_MODEL_OPTIONS],
            },
            {
                "id": "effort",
                "name": "思考深度",
                "type": "select",
                "currentValue": cur_effort,
                "options": [{"value": v, "name": lbl} for v, lbl in CLAUDE_EFFORT_OPTIONS],
            },
            {
                "id": "permission_mode",
                "name": "權限模式",
                "type": "select",
                "currentValue": cur_perm,
                "options": perm_opts,
            },
        ]

    def set_config(self, sid: str, config_id: str, value: str, *, cwd: str = "") -> list[dict[str, Any]]:
        val = str(value or "").strip()
        if config_id == "model" and val not in _VALID_MODELS:
            raise ValueError(f"無效的 Claude 模型：{val}")
        if config_id == "effort" and val not in _VALID_EFFORTS:
            raise ValueError(f"無效的思考深度：{val}")
        if config_id == "permission_mode" and val not in _allowed_perm_modes():
            raise ValueError("此權限模式未啟用（bypassPermissions 需設 AGY_CLAUDE_ALLOW_BYPASS=1）")
        with self._lock:
            sess = self._ensure_session_locked(sid, cwd=cwd)
            if config_id == "model":
                sess["model"] = val
            elif config_id == "effort":
                sess["effort"] = val
            elif config_id == "permission_mode":
                sess["permissionMode"] = val
            self._write_session_locked(sess)
            self._update_pref_locked(config_id, val)
        return self.build_config_options(sid)

    def _safe_jsonl_path(self, raw_path: str) -> Path | None:
        if not raw_path:
            return None
        try:
            root = self._claude_projects_dir.resolve()
            jp = Path(raw_path)
            if not jp.is_file() or jp.is_symlink():
                return None
            resolved = jp.resolve()
            if not resolved.is_relative_to(root):
                return None
            return resolved
        except OSError:
            return None

    def history_revision(self, sid: str) -> str:
        import hashlib
        parts: list[str] = []
        sess: dict[str, Any] | None = None
        try:
            p = self._session_path(sid)
            if p.is_file() and not p.is_symlink():
                st = p.stat()
                parts.append(f"w:{st.st_mtime_ns}:{st.st_size}")
        except (ValueError, OSError):
            pass
        with self._lock:
            native = self._cli_index.get(sid)
            if not native:
                sess = self._read_session_locked(sid)
        jp = self._safe_jsonl_path(str((native or {}).get("jsonlPath") or (sess or {}).get("jsonlPath") or ""))
        if jp is not None:
            try:
                st = jp.stat()
                parts.append(f"c:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                pass
        if not parts:
            return ""
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]

    def _read_cli_jsonl_messages(self, jsonl_path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        msgs: list[dict[str, Any]] = []
        stats: dict[str, Any] = {"model": "", "ctxUsed": None, "ctxMax": 200000, "cacheHitPct": None}
        if not jsonl_path.is_file() or jsonl_path.is_symlink():
            return msgs, stats
        try:
            with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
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
                    ts = _local_ts_from_str_or_mtime(str(ev.get("timestamp") or ""), time.time())
                    if ev_type == "user" and not ev.get("isMeta"):
                        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                        txt = _extract_cli_text_from_content(msg.get("content"))
                        if txt:
                            msgs.append({"role": "user", "text": txt, "ts": ts})
                    elif ev_type == "assistant":
                        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                        m_name = str(msg.get("model") or "").strip()
                        if m_name:
                            stats["model"] = m_name
                        u = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                        if u:
                            inp = int(u.get("input_tokens") or 0)
                            out_tok = int(u.get("output_tokens") or 0)
                            cache_r = int(u.get("cache_read_input_tokens") or 0)
                            cache_c = int(u.get("cache_creation_input_tokens") or 0)
                            ctx_used = inp + cache_r + cache_c
                            if inp > 0:
                                stats["inputTokens"] = inp
                            if out_tok > 0:
                                stats["outputTokens"] = out_tok
                            if ctx_used > 0:
                                stats["ctxUsed"] = ctx_used
                                stats["cacheHitPct"] = round(cache_r * 100.0 / ctx_used, 1)
                        content = msg.get("content")
                        text_parts: list[str] = []
                        thought_parts: list[str] = []
                        tools: list[dict[str, Any]] = []
                        if isinstance(content, str) and content.strip():
                            text_parts.append(content.strip())
                        elif isinstance(content, list):
                            for blk in content:
                                if not isinstance(blk, dict):
                                    continue
                                bt = blk.get("type")
                                if bt == "text" and blk.get("text"):
                                    text_parts.append(str(blk["text"]))
                                elif bt == "thinking" and blk.get("thinking"):
                                    thought_parts.append(str(blk["thinking"]))
                                elif bt == "tool_use":
                                    tname = str(blk.get("name") or "tool")
                                    prev = _format_tool_preview(blk.get("input"))
                                    tools.append({
                                        "callId": str(blk.get("id") or ""),
                                        "title": f"{tname}: {prev}" if prev else tname,
                                        "status": "done",
                                    })
                        if text_parts or thought_parts or tools:
                            entry: dict[str, Any] = {
                                "role": "assistant",
                                "text": "\n".join(text_parts),
                                "ts": ts,
                                "model": m_name or stats["model"] or "Claude",
                            }
                            if thought_parts:
                                entry["thought"] = "\n".join(thought_parts)
                            if tools:
                                entry["tools"] = tools
                            msgs.append(entry)
        except OSError:
            pass
        return msgs, stats

    def read_history(self, sid: str, limit: int = 36, before: str = "") -> tuple[list[dict[str, Any]], dict[str, Any]]:
        with self._lock:
            sess = self._read_session_locked(sid)
            native = self._cli_index.get(sid)
        jp_str = str((sess or {}).get("jsonlPath") or (native or {}).get("jsonlPath") or "")
        msgs: list[dict[str, Any]] = []
        stats: dict[str, Any] = {"model": str((sess or {}).get("rawModel") or (sess or {}).get("model") or "Claude"), "ctxUsed": None, "ctxMax": 200000, "cacheHitPct": None}

        jp = self._safe_jsonl_path(jp_str)
        if jp is not None:
            msgs, cli_stats = self._read_cli_jsonl_messages(jp)
            stats.update({k: v for k, v in cli_stats.items() if v is not None and v != ""})

        if not msgs and sess and isinstance(sess.get("messages"), list):
            msgs = list(sess["messages"])

        total = len(msgs)
        stats["totalMessages"] = total
        end_idx = total
        if before:
            try:
                end_idx = max(0, min(total, int(before)))
            except ValueError:
                pass
        start_idx = max(0, end_idx - max(1, limit))
        page = msgs[start_idx:end_idx]
        if start_idx > 0:
            stats["hasMore"] = True
            stats["nextBefore"] = str(start_idx)
        else:
            stats["hasMore"] = False
            stats["nextBefore"] = ""
        return page, stats

    def delete_session(self, sid: str) -> None:
        with self._lock:
            try:
                p = self._session_path(sid)
                self._webui_meta_cache.pop(str(p), None)
                if p.is_file():
                    p.unlink()
            except (ValueError, OSError):
                pass
            self._cli_index.pop(sid, None)

    def get_quota(self, force: bool = False) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            if not force and self._status_cache is not None and (now - self._status_cache_ts) < 60.0:
                return dict(self._status_cache)
        binary = find_claude_binary()
        version = ""
        available = False
        if binary:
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
                proc = subprocess.run(_wrap_cli_cmd(binary, ["--version"]), **kw)
                if proc.returncode == 0:
                    lines = (proc.stdout or proc.stderr or "").strip().splitlines()
                    version = lines[0] if lines else ""
                    available = True
            except Exception:
                pass
        res = {
            "provider": "claude",
            "account": "Claude Code CLI",
            "plan": version or ("已安裝" if available else "未偵測到 claude CLI"),
            "available": available,
            "version": version,
            "updatedAt": time.strftime("%Y-%m-%d %H:%M"),
        }
        with self._lock:
            self._status_cache = dict(res)
            self._status_cache_ts = now
        return res

    # ------------------------------------------------------------------
    # Command Construction & Streaming Turn Execution
    # ------------------------------------------------------------------
    def _build_command(self, binary: str, sess: dict[str, Any]) -> list[str]:
        args = ["-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        csid = str(sess.get("claudeSessionId") or "").strip()
        if _SAFE_CLI_UUID_RE.fullmatch(csid):
            if sess.get("started"):
                args.extend(["--resume", csid])
            else:
                args.extend(["--session-id", csid])
        model = str(sess.get("model") or "default").strip()
        if model in _VALID_MODELS and model != "default":
            args.extend(["--model", model])
        effort = str(sess.get("effort") or "default").strip()
        if effort in _VALID_EFFORTS and effort != "default":
            args.extend(["--effort", effort])
        perm = str(sess.get("permissionMode") or "plan").strip()
        if perm not in _allowed_perm_modes():
            perm = "plan"
        if perm != "default":
            args.extend(["--permission-mode", perm])
        return _wrap_cli_cmd(binary, args)

    def stream_chat(
        self,
        sid: str,
        cwd: str,
        text: str,
        images: list[dict[str, Any]],
        stopping: Callable[[], bool],
    ) -> Iterator[dict[str, Any]]:
        binary = find_claude_binary()
        if not binary:
            yield {"type": "error", "failed": True, "error": "找不到 `claude` CLI，請確認已安裝並加入 PATH（或設定 CLAUDE_CLI_BIN）。"}
            return
        if stopping():
            yield {"type": "done", "stopReason": "cancelled"}
            return

        with self._lock:
            sess = self._ensure_session_locked(sid, cwd=cwd)
            cmd = self._build_command(binary, sess)

        prompt_text = text or ""
        if images:
            prompt_text = (prompt_text + "\n" if prompt_text else "") + f"[已附加 {len(images)} 張圖片（Claude Code CLI 文字串流模式暫不直接傳送 inline 圖片位元組）]"

        kw: dict[str, Any] = {
            "cwd": cwd,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "env": _build_claude_env(include_credentials=True),
        }
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kw["start_new_session"] = True

        try:
            proc = subprocess.Popen(cmd, **kw)
        except OSError as exc:
            yield {"type": "error", "failed": True, "error": f"無法啟動 Claude Code CLI：{exc}"}
            return

        yield {"type": "sent"}

        ev_q: queue.Queue[tuple[str, Any]] = queue.Queue()
        stderr_chunks: list[str] = []
        stderr_len = 0
        stderr_limit = 16384

        def _write_stdin() -> None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write(prompt_text)
                    proc.stdin.close()
            except OSError:
                pass

        def _read_stdout() -> None:
            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    ev_q.put(("line", raw_line))
            except Exception as exc:
                ev_q.put(("err", str(exc)))
            finally:
                ev_q.put(("eof", None))

        def _read_stderr() -> None:
            nonlocal stderr_len
            try:
                if proc.stderr is None:
                    return
                while True:
                    chunk = proc.stderr.read(4096)
                    if not chunk:
                        break
                    stderr_chunks.append(chunk)
                    stderr_len += len(chunk)
                    while stderr_len > stderr_limit and len(stderr_chunks) > 1:
                        stderr_len -= len(stderr_chunks.pop(0))
            except Exception:
                pass

        writer = threading.Thread(target=_write_stdin, name=f"claude-stdin-{sid[:8]}", daemon=True)
        reader = threading.Thread(target=_read_stdout, name=f"claude-stdout-{sid[:8]}", daemon=True)
        err_reader = threading.Thread(target=_read_stderr, name=f"claude-stderr-{sid[:8]}", daemon=True)
        writer.start()
        reader.start()
        err_reader.start()

        acc_text: list[str] = []
        acc_thought: list[str] = []
        acc_tools: list[dict[str, Any]] = []
        raw_model = str(sess.get("rawModel") or "")
        latest_stats: dict[str, Any] = {}
        emitted_usage = False
        result_error: str | None = None
        new_csid = str(sess.get("claudeSessionId") or "")
        got_deltas = False
        cancelled = False
        rc: int | None = None

        def _build_usage_stats(u: dict[str, Any]) -> dict[str, Any]:
            inp = int(u.get("input_tokens") or 0)
            out_tok = int(u.get("output_tokens") or 0)
            cache_r = int(u.get("cache_read_input_tokens") or 0)
            cache_c = int(u.get("cache_creation_input_tokens") or 0)
            ctx_used = inp + cache_r + cache_c
            return {
                "model": raw_model or "Claude",
                "inputTokens": inp,
                "outputTokens": out_tok,
                "cachedTokens": cache_r,
                "cacheReadTokens": cache_r,
                "ctxUsed": ctx_used if ctx_used > 0 else None,
                "ctxMax": 200000,
                "cacheHitPct": round(cache_r * 100.0 / ctx_used, 1) if ctx_used > 0 else None,
            }

        try:
            while True:
                if not cancelled and stopping():
                    cancelled = True
                    _terminate_proc_tree(proc)
                    break
                try:
                    kind, item = ev_q.get(timeout=0.1)
                except queue.Empty:
                    if proc.poll() is not None and not reader.is_alive():
                        break
                    continue
                if kind == "eof":
                    break
                if kind == "err":
                    continue
                line = str(item or "").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue

                if ev.get("session_id"):
                    cand = str(ev["session_id"]).strip()
                    if _SAFE_CLI_UUID_RE.fullmatch(cand):
                        new_csid = cand

                etype = str(ev.get("type") or "")
                if etype == "stream_event":
                    inner = ev.get("event") if isinstance(ev.get("event"), dict) else {}
                    itype = str(inner.get("type") or "")
                    if itype == "content_block_delta":
                        delta = inner.get("delta") if isinstance(inner.get("delta"), dict) else {}
                        dtype = str(delta.get("type") or "")
                        if dtype == "text_delta" and delta.get("text"):
                            got_deltas = True
                            chunk = str(delta["text"])
                            acc_text.append(chunk)
                            yield {"type": "text", "text": chunk}
                        elif dtype == "thinking_delta" and delta.get("thinking"):
                            chunk = str(delta["thinking"])
                            acc_thought.append(chunk)
                            yield {"type": "thought", "text": chunk}
                elif etype == "assistant":
                    msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                    if msg.get("model"):
                        raw_model = str(msg["model"])
                    u = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                    if u:
                        latest_stats = _build_usage_stats(u)
                    content = msg.get("content")
                    if isinstance(content, list):
                        for blk in content:
                            if not isinstance(blk, dict):
                                continue
                            bt = blk.get("type")
                            if bt == "text" and blk.get("text") and not got_deltas:
                                chunk = str(blk["text"])
                                acc_text.append(chunk)
                                yield {"type": "text", "text": chunk}
                            elif bt == "tool_use":
                                tname = str(blk.get("name") or "tool")
                                prev = _format_tool_preview(blk.get("input"))
                                tinfo = {
                                    "callId": str(blk.get("id") or uuid.uuid4().hex[:8]),
                                    "title": f"{tname}: {prev}" if prev else tname,
                                    "kind": tname,
                                    "status": "done",
                                }
                                acc_tools.append(tinfo)
                                yield {"type": "tool", **tinfo}
                elif etype == "result":
                    u = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
                    if u:
                        latest_stats = _build_usage_stats(u)
                    if latest_stats and not emitted_usage:
                        emitted_usage = True
                        yield {"type": "usage", "stats": latest_stats}
                    if ev.get("is_error") and ev.get("result"):
                        result_error = str(ev["result"])
                        break
        finally:
            if proc.poll() is None:
                _terminate_proc_tree(proc)
            try:
                rc = proc.wait(timeout=3.0)
            except Exception:
                rc = proc.poll()
            for th in (writer, reader, err_reader):
                th.join(timeout=1.0)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

            # Persist turn to local session metadata JSON
            now_str = time.strftime("%Y-%m-%d %H:%M")
            with self._lock:
                sess = self._ensure_session_locked(sid, cwd=cwd)
                if new_csid:
                    sess["claudeSessionId"] = new_csid
                if not cancelled and result_error is None and rc == 0:
                    sess["started"] = True
                if raw_model:
                    sess["rawModel"] = raw_model
                if sess.get("title") in ("", "新對話 (CLAUDE)") and text:
                    sess["title"] = text.strip().splitlines()[0][:64]
                sess["updatedAt"] = now_str
                msgs = list(sess.get("messages") or [])
                msgs.append({"role": "user", "text": text, "ts": now_str})
                if acc_text or acc_thought or acc_tools:
                    entry: dict[str, Any] = {
                        "role": "assistant",
                        "text": "".join(acc_text),
                        "ts": now_str,
                        "model": raw_model or sess.get("model") or "Claude",
                    }
                    if acc_thought:
                        entry["thought"] = "".join(acc_thought)
                    if acc_tools:
                        entry["tools"] = acc_tools
                    if latest_stats:
                        entry["stats"] = latest_stats
                    msgs.append(entry)
                sess["messages"] = msgs[-200:]
                self._write_session_locked(sess)

        stderr_txt = "".join(stderr_chunks).strip()
        if latest_stats and not emitted_usage and not cancelled:
            yield {"type": "usage", "stats": latest_stats}
        if cancelled:
            yield {"type": "done", "stopReason": "cancelled"}
            return
        if result_error is not None:
            yield {"type": "error", "failed": True, "error": result_error}
            return
        if rc not in (0, None) and not acc_text:
            err_msg = stderr_txt[:500] if stderr_txt else f"Claude Code CLI 異常結束（exit code {rc}）"
            yield {"type": "error", "failed": True, "error": err_msg}
            return
        yield {"type": "done", "stopReason": "end_turn"}
