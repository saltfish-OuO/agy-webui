"""Zero-dependency OpenAI v1 compatible client & local zero-quota chat store for AGY WebUI (Strata / LAN LLMs)."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import fnmatch
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from security_utils import (
    CrossOriginAuthStripRedirectHandler,
    atomic_write_text,
    build_safe_child_env,
    is_cloud_metadata_or_unspecified_host,
)

_MAX_LLM_RESP_BYTES = 16 * 1024 * 1024  # 16 MB JSON response cap
_MAX_SSE_LINE_BYTES = 2 * 1024 * 1024   # 2 MB single SSE line cap


def _validate_llm_http_url(url: str) -> tuple[bool, str]:
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme.lower() not in ("http", "https"):
        return False, f"不支援的連線協定：{parsed.scheme or '(empty)'}"
    if parsed.username or parsed.password:
        return False, "不允許在本地模型 URL 夾帶帳密"
    host = parsed.hostname or ""
    blocked, reason = is_cloud_metadata_or_unspecified_host(host, resolve_dns=True)
    if blocked:
        return False, reason
    return True, ""


def _safe_llm_urlopen(req: urllib.request.Request, *, timeout: float) -> Any:
    ok, reason = _validate_llm_http_url(req.full_url)
    if not ok:
        raise ValueError(f"模型端點 URL 被安全規則攔截：{reason}")
    opener = urllib.request.build_opener(CrossOriginAuthStripRedirectHandler(validator=_validate_llm_http_url))
    return opener.open(req, timeout=timeout)

from local_harness import (
    SessionFileTracker,
    cdp_read_page_silent,
    cdp_verify_canvas_html,
    check_command_safety,
    collect_web_sources_from_tool,
    create_goal_state,
    discover_scoped_rules,
    finalize_web_sources,
    format_clock_receipt,
    format_goal_banner,
    format_todo_board,
    normalize_todos,
    parse_time_budget_seconds,
    resolve_local_model_profile,
    run_post_edit_hook,
    should_continue_goal_loop,
    should_request_budget_review,
    spill_large_output,
    update_goal_state,
    upsert_canvas_doc,
    write_research_note_safe,
)

LOCAL_SID_RE = re.compile(r"^local_[A-Za-z0-9_-]{4,64}$")
THINK_BLOCK_RE = re.compile(r"<think>([\s\S]*?)</think>", re.IGNORECASE)
UPLOAD_LINK_RE = re.compile(r"\[[^\]]+\]\(file:///([^)\s]+)\)")
MAX_TOOL_ROUNDS = 32
MAX_TOOL_ROUNDS_BUDGET = 64
# AGY-style lossless prefix-immutable context window for local Strata:
# Never silently drop messages by turn count; keep 100% of messages after compactAnchor
# so messages[1:] stays prefix-identical (90%+ KV-Cache hits) until capacity hits 80% (auto-compact) or manual /compact.
LOCAL_WINDOW_HARD_MAX = 0  # 0 = unlimited by message count (pure token-budget compaction)
LOCAL_WINDOW_STRIDE = 0
LOCAL_AUTO_COMPACT_RATIO = 0.80
LOCAL_HOT_TIER_MSGS = 6  # newest 3 turns (6 messages) retain compact tool recaps & images

LOCAL_THOUGHT_LEVELS: list[tuple[str, str]] = [
    ("default", "Default（預設）"),
    ("off", "Off（關閉思考）"),
    ("low", "Low（精簡）"),
    ("medium", "Medium（標準）"),
    ("high", "High（深度）"),
    ("xhigh", "Xhigh（極致）"),
]
VALID_THOUGHT_LEVELS = {k for k, _ in LOCAL_THOUGHT_LEVELS}

LOCAL_AGENT_MODES: list[tuple[str, str]] = [
    ("agent_auto", "🤖 Agent 自動（讀寫＋聯網＋指令）"),
    ("agent_readonly", "🔒 Agent 唯讀（讀檔＋搜尋＋聯網）"),
    ("chat_only", "💬 純聊天（無工具）"),
]
VALID_AGENT_MODES = {k for k, _ in LOCAL_AGENT_MODES}

LOCAL_AGENT_TOOLS_READONLY: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List files/dirs (supports '~' and relative paths).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "show_hidden": {"type": "boolean"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read UTF-8 file lines with line numbers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "description": "1-based (default 1)"},
                    "end_line": {"type": "integer", "description": "1-based inclusive (default 200)"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "Case-insensitive text/regex search in a dir or file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the public web for up-to-date facts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": "integer", "description": "1-10 (default 6)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": "Fetch plain text from a public http/https URL.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "max_chars": {"type": "integer", "description": "Default 6000"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_video",
            "description": "Inspect local video: start with action='pack' (4x3 overview + transcript), then optional sheet/burst/frame/asr.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "action": {"type": "string", "enum": ["pack", "sheet", "burst", "frame", "asr"]},
                    "asr": {"type": "boolean"},
                    "model": {"type": "string", "description": "auto|sensevoice|firered2-aed"},
                    "lang": {"type": "string"},
                    "mode": {"type": "string", "description": "sheet:uniform|scene; asr:compact|ultra|verbatim"},
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "duration": {"type": "number"},
                    "at": {"type": "string", "description": "Timestamp(s) for frame, e.g. '01:23'"},
                    "crop": {"type": "string", "description": "tl|tr|bl|br|center|top|bottom|left|right|x,y,w,h"},
                    "cols": {"type": "integer"},
                    "rows": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "view_image",
            "description": "Load local image(s) into vision input.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "paths": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "view_pdf",
            "description": "Load a batch of PDF pages as images into vision input (auto-cached; paginate with start_page).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_page": {"type": "integer", "description": "1-based (default 1)"},
                    "end_page": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "todo_write",
            "description": "Update session task checklist.",
            "parameters": {
                "type": "object",
                "properties": {
                    "todos": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "content": {"type": "string"},
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "in_progress", "completed", "cancelled"],
                                },
                            },
                            "required": ["content", "status"],
                        },
                    },
                },
                "required": ["todos"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_subagent",
            "description": "Delegate high-noise read-only research to an isolated subagent (call 2-4 in parallel in one turn).",
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "context_hint": {"type": "string"},
                },
                "required": ["task"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule_manage",
            "description": "List/create/delete local daily scheduled tasks.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "create", "delete"]},
                    "name": {"type": "string"},
                    "time": {"type": "string", "description": "24h HH:MM"},
                    "prompt": {"type": "string"},
                    "task_id": {"type": "string"},
                    "enabled": {"type": "boolean"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "goal_manage",
            "description": "Manage a persistent multi-phase Goal; call complete/blocked when done or stuck.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["create", "get", "edit", "pause", "resume", "complete", "blocked", "clear"],
                    },
                    "objective": {"type": "string"},
                    "budget_minutes": {"type": "number", "description": "Optional time budget in minutes (0 to clear)"},
                    "max_goal_rounds": {"type": "integer", "description": "1-40 (default 12)"},
                    "summary": {"type": "string"},
                    "blocked_reason": {"type": "string"},
                    "expected_revision": {"type": "integer"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cdp_read_page",
            "description": "Read a JS-rendered public webpage via silent background Chrome tab (fallback when fetch_url returns empty JS shell).",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "wait_s": {"type": "number", "description": "1-15 (default 4)"},
                    "max_chars": {"type": "integer", "description": "1000-24000 (default 12000)"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_research_note",
            "description": "Save a sandboxed file (.md/.txt/.json/.csv/.html/.svg) in this session's research folder.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string"},
                    "content": {"type": "string"},
                    "mode": {"type": "string", "enum": ["overwrite", "append"]},
                },
                "required": ["filename", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_question",
            "description": "Show 1-3 multiple-choice clarifying cards and PAUSE turn for user reply (recommended option first with '(Recommended) '; omit 'Other'; do not repeat in text).",
            "parameters": {
                "type": "object",
                "properties": {
                    "questions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "question": {"type": "string"},
                                "options": {"type": "array", "items": {"type": "string"}},
                                "is_multi_select": {"type": "boolean"},
                            },
                            "required": ["question", "options"],
                        },
                    }
                },
                "required": ["questions"],
            },
        },
    },
]

LOCAL_AGENT_TOOLS_WRITE: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "present_canvas",
            "description": "Create/update an interactive Canvas in the right-hand drawer (.md tables auto-sort/CSV; .html/.svg renders live in sandboxed preview).",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "content": {"type": "string"},
                    "filename": {"type": "string"},
                    "doc_id": {"type": "string"},
                },
                "required": ["title", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a UTF-8 text file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact substring in a text file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "target": {"type": "string"},
                    "replacement": {"type": "string"},
                },
                "required": ["path", "target", "replacement"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a local Windows PowerShell command (30s timeout).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "cwd": {"type": "string"},
                },
                "required": ["command"],
            },
        },
    },
]

DANGEROUS_CMD_RE = re.compile(
    r"(?i)("
    r"format\s+[a-z]:|"
    r"remove-item\s+.*-recurse|"
    r"\b(?:ri|rm|del|erase)\s+.*(?:-r\b|-recurse|-rf\b|/s\b)|"
    r"\b(?:rd|rmdir)\s+.*(?:/s\b|-recurse)|"
    r"rm\s+-rf\s+/(\s|$)|"
    r"shutdown\s+/|restart-computer|stop-computer|bcdedit|diskpart|reg\s+delete"
    r")"
)


SAFE_READONLY_CMD_PREFIXES = (
    "git status",
    "git diff",
    "git log",
    "git branch",
    "git show",
    "ls",
    "dir",
    "pwd",
)
SAFE_READONLY_CMD_EXACT = (
    "python --version",
    "python -V",
    "node --version",
    "node -v",
)
_SHELL_META_RE = re.compile(r"[;|&`$><()\r\n]")


def _is_safe_readonly_command(cmd: str) -> bool:
    s = str(cmd or "").strip()
    if not s or _SHELL_META_RE.search(s):
        return False
    norm = re.sub(r"\s+", " ", s)
    parts = norm.split(" ")
    norm_cmd_low = " ".join([parts[0].lower(), *parts[1:]]) if parts else ""
    if norm_cmd_low in SAFE_READONLY_CMD_EXACT:
        return True
    norm_low = norm.lower()
    for pref in SAFE_READONLY_CMD_PREFIXES:
        pl = pref.lower()
        if norm_low == pl or norm_low.startswith(pl + " "):
            return True
    return False


_SENSITIVE_FILE_NAMES = frozenset({
    ".env",
    "local_provider.json",
    "local_llm_config.json",
    "discord_config.json",
    "gemini_api_config.json",
    "cookies.txt",
    "id_ed25519",
    "id_rsa",
})
_SENSITIVE_FILE_GLOBS = (
    ".env.*",
    "*.pem",
    "*.key",
    "*.pfx",
    "*.p12",
)


def _is_sensitive_secret_file(path: Path) -> bool:
    name = path.name.lower()
    if name in _SENSITIVE_FILE_NAMES:
        return True
    return any(fnmatch.fnmatch(name, pat) for pat in _SENSITIVE_FILE_GLOBS)


def _resolve_user_path(raw_path: str, base_cwd: str) -> Path:
    s = str(raw_path or ".").strip() or "."
    root = (Path(base_cwd) if base_cwd else Path.cwd()).resolve()
    if s.startswith("~"):
        p = Path(os.path.expanduser(s))
    else:
        p = Path(s)
        if not p.is_absolute():
            p = root / p
    resolved = p.resolve()
    if os.environ.get("AGY_LOCAL_UNSAFE_FS") != "1":
        if not resolved.is_relative_to(root):
            raise PermissionError(
                f"安全沙盒阻擋：路徑 `{resolved}` 超出目前工作區 `{root}`。"
                "若確認需要存取工作區外檔案，請設定環境變數 AGY_LOCAL_UNSAFE_FS=1 後重啟。"
            )
    return resolved


def _tool_media_cache_dir(target: Path, tag: str) -> Path:
    st = target.stat()
    key = hashlib.sha1(f"{target}|{st.st_size}|{int(st.st_mtime)}|{tag}".encode("utf-8", errors="ignore")).hexdigest()[:12]
    d = Path(__file__).resolve().parent / "data" / "tmp_media" / "strata_video" / key
    d.mkdir(parents=True, exist_ok=True)
    return d


def _prepare_tool_image_item(img_path: Path, label: str = "") -> dict[str, str] | None:
    if not img_path.is_file():
        return None
    use_path = img_path
    try:
        if img_path.stat().st_size > 4_000_000:
            import media_prep

            resized = _tool_media_cache_dir(img_path, "resize") / f"{img_path.stem}_1920.png"
            if not resized.is_file():
                media_prep.resize_image(img_path, resized, max_edge=1920)
            if resized.is_file():
                use_path = resized
    except Exception:
        use_path = img_path
    mime = mimetypes.guess_type(use_path.name)[0] or "image/png"
    if not mime.startswith("image/"):
        mime = "image/png"
    return {
        "path": str(use_path).replace("\\", "/"),
        "mimeType": mime,
        "label": label or img_path.name,
    }


def _run_inspect_video_tool(args: dict[str, Any], base_cwd: str) -> tuple[bool, str, list[dict[str, str]]]:
    import media_prep

    target = _resolve_user_path(str(args.get("path") or ""), base_cwd)
    if not target.is_file():
        return False, f"影片／字幕檔不存在：{target}", []

    action = str(args.get("action") or "pack").strip().lower()
    if action not in ("pack", "sheet", "burst", "frame", "asr"):
        return False, f"不支援的 inspect_video action：{action}（支援 pack/sheet/burst/frame/asr）", []

    imgs: list[dict[str, str]] = []
    ext = target.suffix.lower()

    # Allow compacting standalone subtitle files directly
    if ext in (".srt", ".vtt", ".lrc"):
        import media_asr

        out_dir = _tool_media_cache_dir(target, f"subs_{action}")
        cmode = str(args.get("mode") or "compact").strip().lower()
        if cmode not in ("compact", "ultra", "verbatim"):
            cmode = "compact"
        res = media_asr.compact_subtitle_file(target, out_dir / f"{target.stem}_compact.txt", mode=cmode)
        txt_path = Path(res["path"])
        body = txt_path.read_text(encoding="utf-8", errors="replace")
        clipped = body[:14_000]
        more_note = f"\n...(字數較長，完整純文字已存於 `{res['path']}`，可用 read_file 續讀)" if len(body) > 14_000 else ""
        summary = (
            f"字幕已精簡完成：{target.name}（{res.get('segmentCount')} 段 / {res.get('lineCount')} 行 / "
            f"省 {res.get('savedPct')}% Token）\n"
            f"精簡路徑：{res['path']}\n\n{clipped}{more_note}"
        )
        return True, summary, []

    if action == "pack":
        run_asr = bool(args.get("asr", True))
        asr_model = str(args.get("model") or "auto").strip() or "auto"
        asr_lang = str(args.get("lang") or "").strip()
        out_dir = _tool_media_cache_dir(target, f"pack_{int(run_asr)}_{asr_model}_{asr_lang}")
        # Strictly run_txt2png=False for Strata (raw [MM:SS] text ONLY for local LLM!)
        pk = media_prep.make_video_pack(
            target,
            out_dir,
            run_triage=False,
            run_asr=run_asr,
            asr_model=asr_model,
            asr_lang=asr_lang,
            run_txt2png=False,
        )
        ov_path = Path(str((pk.get("overview") or {}).get("path") or ""))
        im_item = _prepare_tool_image_item(ov_path, f"4x3 總覽圖 ({target.name})")
        if im_item:
            imgs.append(im_item)

        meta = pk.get("meta") or {}
        lines = [
            f"🎬 影片偵察包已就緒：{target.name}",
            f"- 規格：片長 {meta.get('durationSec')}s · {meta.get('width')}×{meta.get('height')} · {meta.get('fps')} fps · 內嵌字幕：{'有' if meta.get('hasSubtitles') else '無'}",
            f"- 總覽圖（已直接載入你的視覺輸入）：`{ov_path.as_posix()}`",
        ]
        # Attach compact raw text transcript (soft subs preferred, else local CPU ASR)
        transcript_path: Path | None = None
        transcript_src = ""
        subs_c = pk.get("subtitlesCompact") or {}
        asr_r = pk.get("asr") or {}
        if subs_c.get("ok") and subs_c.get("path"):
            transcript_path = Path(str(subs_c["path"]))
            transcript_src = f"內嵌軟字幕精簡稿（{subs_c.get('lineCount')} 行）"
        elif asr_r.get("ok") and asr_r.get("transcriptPath"):
            transcript_path = Path(str(asr_r["transcriptPath"]))
            transcript_src = (
                f"本機 CPU ASR 逐字稿（模型 `{asr_r.get('model')}` · {asr_r.get('inferSec')}s / "
                f"{asr_r.get('speedup')}× · {asr_r.get('lineCount')} 行）"
            )
        elif asr_r.get("degraded"):
            lines.append(f"- 語音轉文字狀態：{asr_r.get('note') or '本機尚未安裝 ASR 模型，僅提供視覺總覽圖。'}")

        if transcript_path and transcript_path.is_file():
            body = transcript_path.read_text(encoding="utf-8", errors="replace").strip()
            lines.append(f"- 逐字稿來源：{transcript_src}（路徑：`{transcript_path.as_posix()}`）")
            if body:
                clipped = body[:14_000]
                lines.append("\n[精簡 [MM:SS] 純文字逐字稿]")
                lines.append(clipped)
                if len(body) > 14_000:
                    lines.append(f"...(全文共 {len(body)} 字元，剩餘可用 read_file 讀取 `{transcript_path.as_posix()}`)")
            else:
                lines.append("- 逐字稿內容：（無明顯人聲語音）")
        lines.append("\n若需看清特定秒數畫面細節、簡報換頁或快速動作，可再呼叫 inspect_video 的 sheet / burst / frame。")
        return True, "\n".join(lines), imgs

    if action == "sheet":
        mode = str(args.get("mode") or "uniform").strip().lower()
        if mode not in ("uniform", "scene"):
            mode = "uniform"
        start_s = media_prep._parse_timestamp(str(args.get("start") or "0"))
        end_raw = args.get("end")
        end_s = media_prep._parse_timestamp(str(end_raw)) if end_raw not in (None, "") else None
        cols = max(1, min(6, int(args.get("cols") or 4)))
        rows = max(1, min(6, int(args.get("rows") or 3)))
        out_dir = _tool_media_cache_dir(target, f"sheet_{mode}_{start_s}_{end_s}_{cols}x{rows}")
        res = media_prep.make_video_sheet(
            target,
            out_dir / "sheet.png",
            cols=cols,
            rows=rows,
            mode=mode,
            start_sec=start_s,
            end_sec=end_s,
            max_sheets=3,
        )
        sheets = res.get("sheets") or [{"path": res.get("path"), "timestampsLabel": res.get("timestampsLabel") or []}]
        lines = [f"🖼️ 雪碧圖切幀完成（模式={mode}，共 {len(sheets)} 張，已直接載入視覺輸入）："]
        for sh in sheets[:3]:
            sp = Path(str(sh.get("path") or ""))
            im_item = _prepare_tool_image_item(sp, f"雪碧圖 #{sh.get('index', 1)}")
            if im_item:
                imgs.append(im_item)
            ts_lbl = ", ".join(sh.get("timestampsLabel") or [])
            lines.append(f"- `{sp.as_posix()}` | 時間點：{ts_lbl}")
        return True, "\n".join(lines), imgs

    if action == "burst":
        start_s = media_prep._parse_timestamp(str(args.get("start") or "0"))
        dur_s = max(0.5, min(30.0, float(args.get("duration") or 6.0)))
        cols = max(1, min(6, int(args.get("cols") or 4)))
        rows = max(1, min(6, int(args.get("rows") or 3)))
        out_dir = _tool_media_cache_dir(target, f"burst_{start_s}_{dur_s}_{cols}x{rows}")
        res = media_prep.make_video_burst(target, start_s, dur_s, out_dir / "burst.png", cols=cols, rows=rows)
        bp = Path(str(res.get("path") or ""))
        im_item = _prepare_tool_image_item(bp, f"連拍條 {start_s}s+{dur_s}s")
        if im_item:
            imgs.append(im_item)
        ts_lbl = ", ".join(res.get("timestampsLabel") or [])
        return True, f"🎬 高頻連拍條已就緒（{res.get('effectiveFps')} fps，已直接載入視覺輸入）：\n- `{bp.as_posix()}`\n- 時間點：{ts_lbl}", imgs

    if action == "frame":
        at_spec = str(args.get("at") or "0").strip()
        crop = str(args.get("crop") or "").strip() or None
        out_dir = _tool_media_cache_dir(target, f"frame_{at_spec}_{crop or 'full'}")
        res = media_prep.grab_video_frame(target, at_spec, out_dir=out_dir, crop=crop)
        raw_items = res.get("files") or res.get("frames")
        items = raw_items if isinstance(raw_items, list) else [res]
        lines = [f"🔍 1:1 靜態幀切圖完成（共 {len(items)} 張，前 {min(4, len(items))} 張已直接載入視覺輸入）："]
        for it in items[:4]:
            fp = Path(str(it.get("path") or ""))
            im_item = _prepare_tool_image_item(fp, f"影格 @{it.get('atLabel')}")
            if im_item:
                imgs.append(im_item)
            lines.append(f"- @{it.get('atLabel')} ({it.get('width')}×{it.get('height')})：`{fp.as_posix()}`")
        return True, "\n".join(lines), imgs

    # action == "asr"
    import media_asr

    ffmpeg = media_prep.find_ffmpeg_tool("ffmpeg")
    if not ffmpeg:
        return False, "本機找不到 ffmpeg，無法執行語音轉文字。", []
    asr_model = str(args.get("model") or "auto").strip() or "auto"
    asr_lang = str(args.get("lang") or "").strip()
    cmode = str(args.get("mode") or "compact").strip().lower()
    if cmode not in ("compact", "ultra", "verbatim"):
        cmode = "compact"
    out_dir = _tool_media_cache_dir(target, f"asr_{asr_model}_{asr_lang}_{cmode}")
    asr_r = media_asr.transcribe_media(
        target,
        ffmpeg,
        out_dir=out_dir,
        model=asr_model,
        language=asr_lang,
        compact_mode=cmode,
        save_json=False,
    )
    if not asr_r.get("ok"):
        return False, str(asr_r.get("note") or asr_r.get("reason") or "ASR 執行失敗"), []
    tp = Path(str(asr_r.get("transcriptPath") or ""))
    body = tp.read_text(encoding="utf-8", errors="replace").strip() if tp.is_file() else ""
    clipped = body[:14_000]
    more = f"\n...(全文共 {len(body)} 字元，完整檔在 `{tp.as_posix()}` 可用 read_file 續讀)" if len(body) > 14_000 else ""
    header = (
        f"🎙️ 本地 CPU ASR 完成（模型 `{asr_r.get('model')}` · 片長 {asr_r.get('audioDurationSec')}s · "
        f"耗時 {asr_r.get('inferSec')}s / {asr_r.get('speedup')}× · {asr_r.get('lineCount')} 行）\n"
        f"路徑：`{tp.as_posix()}`\n\n"
    )
    return True, header + (clipped or "（未偵測到明顯語音）") + more, []


def _calc_round_image_limit(max_ctx: int = 0, model_name: str = "") -> int:
    """Scale per-round multimodal tool image batch size safely with context window."""
    ml = (model_name or "").lower()
    if max_ctx >= 500_000 or "qwen4" in ml:
        return 20
    if max_ctx >= 200_000:
        return 8
    return 4


def _run_view_pdf_tool(
    args: dict[str, Any],
    base_cwd: str,
    max_images: int = 8,
) -> tuple[bool, str, list[dict[str, str]]]:
    import media_prep

    target = _resolve_user_path(str(args.get("path") or ""), base_cwd)
    if not target.is_file():
        return False, f"PDF 檔案不存在：{target}", []
    if target.suffix.lower() != ".pdf":
        return False, f"檔案不是 PDF：{target}", []

    try:
        start_page = max(1, int(args.get("start_page") or 1))
    except Exception:
        start_page = 1
    batch_cap = max(1, min(24, int(max_images or 8)))
    raw_end = args.get("end_page")
    try:
        req_end = int(raw_end) if raw_end is not None else (start_page + batch_cap - 1)
    except Exception:
        req_end = start_page + batch_cap - 1
    if req_end < start_page:
        req_end = start_page
    end_page = min(req_end, start_page + batch_cap - 1)

    cache_dir = _tool_media_cache_dir(target, "pdf_pages")
    res = media_prep.extract_pdf_images(
        target,
        cache_dir,
        pages_spec=f"{start_page}-{end_page}",
        compact_orphan=False,
    )
    total = int(res.get("totalImageObjects") or 0)
    if total <= 0:
        return (
            False,
            f"此 PDF 未偵測到內嵌圖片頁（totalImageObjects=0）：`{target.as_posix()}`。若為純文字 PDF，請改用文字抽取方式讀取。",
            [],
        )
    if start_page > total:
        return (
            True,
            f"📄 `{target.name}` 共 {total} 頁，請求起始頁 p{start_page:03d} 已超出總頁數（全部頁碼均已讀完）。",
            [],
        )

    files = res.get("files") or []
    imgs: list[dict[str, str]] = []
    loaded_indices: list[int] = []
    for it in files[:batch_cap]:
        fp = Path(str(it.get("path") or ""))
        idx = int(it.get("index") or 0)
        im_item = _prepare_tool_image_item(fp, f"{target.stem} p{idx:03d}")
        if im_item:
            imgs.append(im_item)
            loaded_indices.append(idx)

    if not imgs:
        return False, f"PDF p{start_page:03d}–p{end_page:03d} 無法載入任何圖片頁（共 {total} 頁）。", []

    first_p = loaded_indices[0]
    last_p = loaded_indices[-1]
    remaining = max(0, total - last_p)
    next_hint = (
        f"；剩餘 {remaining} 頁（p{last_p + 1:03d}–p{total:03d}），若需續讀請直接呼叫 "
        f"`view_pdf(path='{target.as_posix()}', start_page={last_p + 1}, end_page={min(total, last_p + batch_cap)})`"
        if remaining > 0
        else "；已達最後一頁！"
    )
    clip_note = f"（單批上限 {batch_cap} 頁，已自動分段）" if req_end > end_page else ""
    summary = (
        f"📄 PDF 批次載入完成：`{target.name}`（共 {total} 頁）\n"
        f"- 本批已載入視覺輸入：**p{first_p:03d}–p{last_p:03d}**（共 {len(imgs)} 張）{clip_note}{next_hint}\n"
        f"- 快取目錄：`{cache_dir.as_posix()}`\n"
        f"- 提醒：載入的頁圖僅在本輪對話可見，跨輪不會重傳原圖；重要劇情、數據或進度請直接寫進回覆或筆記檔。"
    )
    return True, summary, imgs


def _execute_local_tool_rich(
    name: str,
    args: dict[str, Any],
    base_cwd: str,
    allow_write: bool,
    max_images: int = 8,
) -> tuple[bool, str, list[dict[str, str]]]:
    """Execute a local agent tool and optionally return multimodal images for the model to view."""
    try:
        if name == "inspect_video":
            return _run_inspect_video_tool(args, base_cwd)
        if name == "view_pdf":
            return _run_view_pdf_tool(args, base_cwd, max_images=max_images)
        if name == "view_image":
            raw_paths: list[str] = []
            if isinstance(args.get("paths"), list):
                raw_paths.extend(str(p or "").strip() for p in args["paths"] if str(p or "").strip())
            single_p = str(args.get("path") or "").strip()
            if single_p and single_p not in raw_paths:
                raw_paths.insert(0, single_p)
            if not raw_paths:
                return False, "請提供 `path` 或 `paths` 圖片路徑。", []
            cap = max(1, min(24, int(max_images or 8)))
            imgs: list[dict[str, str]] = []
            loaded_names: list[str] = []
            errors: list[str] = []
            for rp in raw_paths[:cap]:
                target = _resolve_user_path(rp, base_cwd)
                if not target.is_file():
                    errors.append(f"不存在：{target}")
                    continue
                if target.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
                    errors.append(f"不支援副檔名：{target.name}")
                    continue
                im_item = _prepare_tool_image_item(target, target.name)
                if not im_item:
                    errors.append(f"無法載入：{target.name}")
                    continue
                imgs.append(im_item)
                loaded_names.append(im_item["path"])
            if not imgs:
                return False, "無法載入任何圖片：" + "；".join(errors), []
            if len(imgs) == 1 and not errors and len(raw_paths) == 1:
                return True, f"🖼️ 已將圖片載入你的視覺輸入：`{loaded_names[0]}`（請直接看圖回答）", imgs
            more_note = f"（請求 {len(raw_paths)} 張，本批載入前 {cap} 張）" if len(raw_paths) > cap else ""
            err_note = ("\n- 略過：" + "；".join(errors)) if errors else ""
            return (
                True,
                f"🖼️ 已批次載入 {len(imgs)} 張圖片至視覺輸入{more_note}：\n"
                + "\n".join(f"- `{p}`" for p in loaded_names)
                + err_note,
                imgs,
            )
    except Exception as exc:
        return False, f"工具執行失敗（{name}）：{exc}", []
    ok, txt = _execute_local_tool(name, args, base_cwd, allow_write=allow_write)
    return ok, txt, []


def _execute_local_tool(name: str, args: dict[str, Any], base_cwd: str, allow_write: bool) -> tuple[bool, str]:
    """Execute a local agent tool safely and return (ok, output_text)."""
    try:
        if name == "list_dir":
            target = _resolve_user_path(str(args.get("path") or "."), base_cwd)
            show_hidden = bool(args.get("show_hidden", True))
            if not target.exists():
                return False, f"目錄不存在：{target}"
            if not target.is_dir():
                return False, f"路徑不是目錄：{target}"
            entries = sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
            lines = [f"目錄：{target}"]
            count = 0
            for ent in entries:
                if not show_hidden and ent.name.startswith("."):
                    continue
                count += 1
                if count > 160:
                    lines.append(f"...(共 {len(entries)} 項，僅顯示前 160 項)")
                    break
                try:
                    st = ent.stat()
                    tag = "[DIR] " if ent.is_dir() else f"{st.st_size:>10d} B  "
                except OSError:
                    tag = "[DIR] " if ent.is_dir() else "         ? B  "
                lines.append(f"  {tag}{ent.name}")
            if count == 0:
                lines.append("  (空目錄)")
            return True, "\n".join(lines)

        if name == "read_file":
            target = _resolve_user_path(str(args.get("path") or ""), base_cwd)
            if _is_sensitive_secret_file(target):
                return False, f"安全沙盒阻擋：禁止讀取敏感設定或金鑰檔案 `{target.name}`。"
            if not target.is_file():
                return False, f"檔案不存在：{target}"
            start_ln = max(1, int(args.get("start_line") or 1))
            end_ln = max(start_ln, min(start_ln + 399, int(args.get("end_line") or (start_ln + 199))))
            raw_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            total = len(raw_lines)
            slice_lines = raw_lines[start_ln - 1 : end_ln]
            out = [f"檔案：{target}（第 {start_ln}–{min(end_ln, total)} 行 / 共 {total} 行）"]
            buf_len = 0
            for idx, ln in enumerate(slice_lines, start=start_ln):
                row = f"{idx:4d}: {ln}"
                buf_len += len(row) + 1
                if buf_len > 24_000:
                    out.append("...(超過 24KB 單次讀取上限，請縮小行號範圍)")
                    break
                out.append(row)
            return True, "\n".join(out)

        if name == "search_files":
            pat_str = str(args.get("pattern") or "").strip()
            if not pat_str:
                return False, "pattern 不可為空"
            root = _resolve_user_path(str(args.get("path") or "."), base_cwd)
            if not root.exists():
                return False, f"搜尋路徑不存在：{root}"
            try:
                rx = re.compile(pat_str, re.IGNORECASE)
            except re.error:
                rx = re.compile(re.escape(pat_str), re.IGNORECASE)
            skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
            hits: list[str] = []
            scanned = 0
            if root.is_file():
                if _is_sensitive_secret_file(root):
                    return False, f"安全沙盒阻擋：禁止搜尋敏感設定或金鑰檔案 `{root.name}`。"
                scanned = 1
                try:
                    for lno, ln in enumerate(root.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                        if rx.search(ln):
                            hits.append(f"{root.name}:{lno}: {ln.strip()[:180]}")
                            if len(hits) >= 60:
                                break
                except OSError as exc:
                    return False, f"無法讀取檔案 {root}：{exc}"
                if not hits:
                    return True, f"在檔案 {root.name} 找不到符合 `{pat_str}` 的行。"
                return True, f"在檔案 {root.name} 找到 {len(hits)} 筆符合：\n" + "\n".join(hits)
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in skip_dirs]
                for fn in filenames:
                    fp = Path(dirpath) / fn
                    if _is_sensitive_secret_file(fp):
                        continue
                    scanned += 1
                    if scanned > 1200:
                        break
                    try:
                        if fp.stat().st_size > 400_000:
                            continue
                        rel = str(fp.relative_to(root))
                    except Exception:
                        continue
                    if rx.search(fn):
                        hits.append(f"[檔名] {rel}")
                    if fp.suffix.lower() in TEXT_ATTACH_EXTS or fp.suffix == "":
                        try:
                            for lno, ln in enumerate(fp.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                                if rx.search(ln):
                                    hits.append(f"{rel}:{lno}: {ln.strip()[:180]}")
                                    if len(hits) >= 60:
                                        break
                        except OSError:
                            pass
                    if len(hits) >= 60:
                        break
                if len(hits) >= 60 or scanned > 1200:
                    break
            if not hits:
                return True, f"在 {root} 找不到符合 `{pat_str}` 的項目（已掃描 {scanned} 檔）。"
            return True, f"在 {root} 找到 {len(hits)} 筆符合：\n" + "\n".join(hits)

        if name == "web_search":
            import web_search_free as wsf
            q = str(args.get("query") or "").strip()
            mr = int(args.get("max_results") or 6)
            res = wsf.web_search(q, max_results=mr)
            return bool(res.get("ok")), wsf.format_search_results(res)

        if name == "fetch_url":
            import web_search_free as wsf
            url = str(args.get("url") or "").strip()
            mc = int(args.get("max_chars") or 6000)
            return wsf.fetch_url(url, max_chars=mc)

        if name == "cdp_read_page":
            url = str(args.get("url") or "").strip()
            ws = float(args.get("wait_s") or 4.0)
            mc = int(args.get("max_chars") or 12000)
            return cdp_read_page_silent(url, wait_s=ws, max_chars=mc)

        if name == "write_file":
            if not allow_write:
                return False, "目前為「唯讀 Agent 模式」，已拒絕 write_file（請切到「🤖 Agent 自動」再試）。"
            target = _resolve_user_path(str(args.get("path") or ""), base_cwd)
            content = str(args.get("content") or "")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return True, f"已寫入檔案：{target}（{len(content)} 字元）"

        if name == "edit_file":
            if not allow_write:
                return False, "目前為「唯讀 Agent 模式」，已拒絕 edit_file（請切到「🤖 Agent 自動」再試）。"
            target = _resolve_user_path(str(args.get("path") or ""), base_cwd)
            if not target.is_file():
                return False, f"檔案不存在：{target}"
            old = str(args.get("target") or "")
            new = str(args.get("replacement") or "")
            if not old:
                return False, "target 不可為空"
            txt = target.read_text(encoding="utf-8", errors="replace")
            cnt = txt.count(old)
            if cnt == 0:
                return False, f"在 {target.name} 中找不到完全符合的 target 內容"
            target.write_text(txt.replace(old, new), encoding="utf-8")
            return True, f"已在 {target} 完成 {cnt} 處替換"

        if name == "run_command":
            if not allow_write:
                return False, "目前為「唯讀 Agent 模式」，已拒絕 run_command（請切到「🤖 Agent 自動」再試）。"
            cmd = str(args.get("command") or "").strip()
            if not cmd:
                return False, "command 不可為空"
            if DANGEROUS_CMD_RE.search(cmd):
                return False, "出於安全保護，已阻擋高風險系統破壞指令"
            allow_shell = os.environ.get("AGY_LOCAL_ALLOW_SHELL") == "1"
            if not allow_shell and not _is_safe_readonly_command(cmd):
                return (
                    False,
                    "安全沙盒阻擋：預設僅允許安全唯讀指令白名單（git status/diff/log/branch/show、ls、dir、pwd、python --version、node --version），"
                    "且禁止串接、子殼層或重導向符號（; | & ` $ > < ( )）。若確認需要執行任意本機 Shell 指令，請設定環境變數 AGY_LOCAL_ALLOW_SHELL=1 後重啟。",
                )
            run_cwd = str(_resolve_user_path(str(args.get("cwd") or "."), base_cwd))
            if not Path(run_cwd).is_dir():
                run_cwd = base_cwd or str(Path.cwd())
            run_kwargs: dict[str, Any] = {}
            if os.name == "nt":
                run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if allow_shell:
                exec_argv = (
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd]
                    if os.name == "nt"
                    else ["/bin/sh", "-c", cmd]
                )
            else:
                try:
                    argv = shlex.split(cmd, posix=(os.name != "nt"))
                except ValueError as exc:
                    return False, f"指令語法解析失敗：{exc}"
                if not argv:
                    return False, "command 不可為空"
                if os.name == "nt" and argv[0].lower() == "dir":
                    exec_argv = ["cmd", "/c", *argv]
                else:
                    exec_argv = argv
            proc = subprocess.run(
                exec_argv,
                shell=False,
                cwd=run_cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                env=build_safe_child_env(allow_agy=False, allow_gemini=False, allow_google=False, allow_anthropic=False),
                **run_kwargs,
            )
            combined = ""
            if proc.stdout:
                combined += proc.stdout
            if proc.stderr:
                combined += ("\n[stderr]\n" if combined else "[stderr]\n") + proc.stderr
            combined = combined.strip() or "(指令完成，無輸出)"
            if len(combined) > 16_000:
                combined = combined[:16_000] + "\n...(輸出已截斷至 16KB)"
            return proc.returncode == 0, f"[exit={proc.returncode}]\n{combined}"

        return False, f"未知工具：{name}"
    except subprocess.TimeoutExpired:
        return False, "指令執行超過 30 秒已逾時終止"
    except Exception as exc:
        return False, f"工具執行錯誤：{exc}"
TEXT_ATTACH_EXTS = {
    ".txt",
    ".md",
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".csv",
    ".log",
    ".html",
    ".css",
    ".xml",
    ".sql",
    ".sh",
    ".ps1",
    ".bat",
    ".ini",
    ".cfg",
}


def is_local_session_id(session_id: str | None) -> bool:
    return bool(session_id and LOCAL_SID_RE.match(str(session_id)))


def is_local_model_spec(model_spec: str | None) -> bool:
    return str(model_spec or "").strip().lower().startswith("local:")


def _normalize_urls(base_url: str) -> tuple[str, str]:
    """Return (v1_base_url, root_url) without trailing slashes."""
    from paths_config import DEFAULT_LOCAL_LLM_BASE_URL
    raw = str(base_url or DEFAULT_LOCAL_LLM_BASE_URL).strip().rstrip("/")
    if not raw.startswith(("http://", "https://")):
        raw = "http://" + raw
    if raw.lower().endswith("/v1"):
        return raw, raw[:-3].rstrip("/")
    return raw + "/v1", raw


def split_think_tags(text: str) -> tuple[str, str]:
    """Extract <think>...</think> blocks from a completed text string -> (clean_text, thought_text)."""
    if not text:
        return "", ""
    thoughts: list[str] = []

    def _collect(m: re.Match[str]) -> str:
        inner = m.group(1).strip()
        if inner:
            thoughts.append(inner)
        return ""

    cleaned = THINK_BLOCK_RE.sub(_collect, text)
    # Handle unclosed <think> if model hit token limit mid-thought
    low = cleaned.lower()
    open_idx = low.find("<think>")
    if open_idx >= 0:
        thoughts.append(cleaned[open_idx + 7 :].strip())
        cleaned = cleaned[:open_idx]
    return cleaned.strip(), "\n\n".join(thoughts).strip()


TOOL_CALL_BLOCK_RE = re.compile(r"<tool_call>([\s\S]*?)</tool_call>", re.IGNORECASE)
XML_FUNC_RE = re.compile(r"<function=([A-Za-z0-9_.-]+)>([\s\S]*?)</function>", re.IGNORECASE)
XML_PARAM_RE = re.compile(r"<parameter=([A-Za-z0-9_.-]+)>([\s\S]*?)</parameter>", re.IGNORECASE)


def _parse_inline_tool_calls(blocks: list[str]) -> list[dict[str, Any]]:
    """Parse leaked Qwen XML/JSON <tool_call> blocks into OpenAI tool_call dicts."""
    out: list[dict[str, Any]] = []
    for raw in blocks:
        body = (raw or "").strip()
        if not body:
            continue
        fm = XML_FUNC_RE.search(body)
        if fm:
            fname = fm.group(1).strip()
            inner = fm.group(2)
            args_dict: dict[str, Any] = {}
            for pm in XML_PARAM_RE.finditer(inner):
                pk = pm.group(1).strip()
                pv = pm.group(2).strip()
                if pv in ("true", "false"):
                    args_dict[pk] = pv == "true"
                elif re.fullmatch(r"-?\d+", pv):
                    try:
                        args_dict[pk] = int(pv)
                    except ValueError:
                        args_dict[pk] = pv
                elif (pv.startswith("[") and pv.endswith("]")) or (pv.startswith("{") and pv.endswith("}")):
                    try:
                        args_dict[pk] = json.loads(pv)
                    except Exception:
                        args_dict[pk] = pv
                else:
                    args_dict[pk] = pv
            out.append(
                {
                    "id": f"xml_tc_{secrets.token_hex(3)}",
                    "type": "function",
                    "function": {"name": fname, "arguments": json.dumps(args_dict, ensure_ascii=False)},
                }
            )
            continue
        try:
            obj = json.loads(body)
            if isinstance(obj, dict) and obj.get("name"):
                args = obj.get("arguments")
                if not isinstance(args, str):
                    args = json.dumps(args if args is not None else {}, ensure_ascii=False)
                out.append(
                    {
                        "id": f"json_tc_{secrets.token_hex(3)}",
                        "type": "function",
                        "function": {"name": str(obj["name"]).strip(), "arguments": args},
                    }
                )
        except Exception:
            continue
    return out


class ThinkStreamSplitter:
    """Incremental parser separating inline <think>...</think> and capturing leaked <tool_call>...</tool_call> tags."""

    def __init__(self) -> None:
        self._mode = "text"  # "text" | "think" | "tool_call"
        self._buf = ""
        self._cur_tc: list[str] = []
        self.tool_blocks: list[str] = []

    def feed(self, chunk: str) -> tuple[str, str]:
        """Return (visible_text_delta, thought_delta); leaked <tool_call> blocks are captured in self.tool_blocks."""
        if not chunk:
            return "", ""
        self._buf += chunk
        vis_parts: list[str] = []
        th_parts: list[str] = []

        while self._buf:
            low = self._buf.lower()
            if self._mode == "text":
                idx_th = low.find("<think>")
                idx_tc = low.find("<tool_call>")
                cands = [(i, tag) for i, tag in ((idx_th, "<think>"), (idx_tc, "<tool_call>")) if i >= 0]
                if cands:
                    idx, tag = min(cands, key=lambda x: x[0])
                    if idx > 0:
                        vis_parts.append(self._buf[:idx])
                    self._buf = self._buf[idx + len(tag) :]
                    if tag == "<think>":
                        self._mode = "think"
                    else:
                        self._mode = "tool_call"
                        self._cur_tc = []
                    continue
                keep = max(
                    self._partial_suffix_len(low, "<think>"),
                    self._partial_suffix_len(low, "<tool_call>"),
                )
                if keep:
                    if len(self._buf) > keep:
                        vis_parts.append(self._buf[:-keep])
                        self._buf = self._buf[-keep:]
                    break
                vis_parts.append(self._buf)
                self._buf = ""
            elif self._mode == "think":
                idx = low.find("</think>")
                if idx >= 0:
                    if idx > 0:
                        th_parts.append(self._buf[:idx])
                    self._buf = self._buf[idx + 8 :]
                    self._mode = "text"
                    continue
                keep = self._partial_suffix_len(low, "</think>")
                if keep:
                    if len(self._buf) > keep:
                        th_parts.append(self._buf[:-keep])
                        self._buf = self._buf[-keep:]
                    break
                th_parts.append(self._buf)
                self._buf = ""
            else:
                idx = low.find("</tool_call>")
                if idx >= 0:
                    if idx > 0:
                        self._cur_tc.append(self._buf[:idx])
                    self.tool_blocks.append("".join(self._cur_tc))
                    self._cur_tc = []
                    self._buf = self._buf[idx + 12 :]
                    self._mode = "text"
                    continue
                keep = self._partial_suffix_len(low, "</tool_call>")
                if keep:
                    if len(self._buf) > keep:
                        self._cur_tc.append(self._buf[:-keep])
                        self._buf = self._buf[-keep:]
                    break
                self._cur_tc.append(self._buf)
                self._buf = ""

        return "".join(vis_parts), "".join(th_parts)

    def flush(self) -> tuple[str, str]:
        rem = self._buf
        self._buf = ""
        if self._mode == "think":
            self._mode = "text"
            return "", rem
        if self._mode == "tool_call":
            if rem:
                self._cur_tc.append(rem)
            if self._cur_tc:
                self.tool_blocks.append("".join(self._cur_tc))
                self._cur_tc = []
            self._mode = "text"
            return "", ""
        return rem, ""

    @staticmethod
    def _partial_suffix_len(text: str, tag: str) -> int:
        max_k = min(len(text), len(tag) - 1)
        for k in range(max_k, 0, -1):
            if text.endswith(tag[:k]):
                return k
        return 0


def _estimate_tokens_cjk(text: str) -> int:
    """Accurate zero-dependency CJK + ASCII token estimator for fallback when endpoint omits usage."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff" or "\uac00" <= ch <= "\ud7af")
    other = len(text) - cjk
    return max(1, int(cjk * 0.68 + other * 0.27))


class ToolLoopGuard:
    """Model-agnostic circuit breaker preventing repeated identical tool calls in a single turn."""

    def __init__(self, max_identical: int = 2, max_total_trips: int = 3) -> None:
        self.max_identical = max(1, int(max_identical))
        self.max_total_trips = max(1, int(max_total_trips))
        self._counts: dict[str, int] = {}
        self.total_trips = 0

    @staticmethod
    def signature(fn_name: str, parsed_args: dict[str, Any]) -> str:
        try:
            canon = json.dumps(parsed_args or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except Exception:
            canon = str(parsed_args)
        return f"{fn_name}::{canon}"

    def check_and_record(self, fn_name: str, parsed_args: dict[str, Any]) -> tuple[bool, int]:
        """Return (tripped, repeat_count). Allows up to `max_identical` identical calls before tripping."""
        sig = self.signature(fn_name, parsed_args)
        cnt = self._counts.get(sig, 0) + 1
        self._counts[sig] = cnt
        if cnt > self.max_identical:
            self.total_trips += 1
            return True, cnt
        return False, cnt

    @property
    def should_force_wrapup(self) -> bool:
        return self.total_trips >= self.max_total_trips


class StreamRepetitionGuard:
    """Model-agnostic streaming repetition circuit breaker (catches phrase & line loops without polluting KV)."""

    def __init__(self, window_chars: int = 1400, min_unit: int = 14, max_unit: int = 180, min_repeats: int = 4) -> None:
        self.window_chars = window_chars
        self.min_unit = min_unit
        self.max_unit = max_unit
        self.min_repeats = min_repeats
        self._buf = ""
        self._since_check = 0
        self.tripped = False
        self.reason = ""
        self.repeat_unit = ""
        self.repeat_count = 0

    def feed(self, chunk: str) -> bool:
        """Feed a new stream delta; returns True the moment a repetition loop is detected."""
        if not chunk or self.tripped:
            return self.tripped
        self._buf += chunk
        if len(self._buf) > self.window_chars:
            self._buf = self._buf[-self.window_chars :]
        self._since_check += len(chunk)
        if self._since_check < 24 or len(self._buf) < self.min_unit * self.min_repeats:
            return False
        self._since_check = 0
        return self._detect()

    def _detect(self) -> bool:
        buf = self._buf
        n = len(buf)
        # 1. Exact tail block repetition: unit * k (k >= min_repeats)
        max_l = min(self.max_unit, n // self.min_repeats)
        for length in range(self.min_unit, max_l + 1):
            unit = buf[n - length :]
            if not unit.strip() or len(set(unit.strip())) <= 2:
                continue
            reps = 1
            pos = n - length
            while pos >= length and buf[pos - length : pos] == unit:
                reps += 1
                pos -= length
            if reps >= self.min_repeats and (reps * length) >= 48:
                self.tripped = True
                self.repeat_unit = unit
                self.repeat_count = reps
                self.reason = f"偵測到相同片段連續重複 {reps} 次（{length} 字元）"
                return True
        # 2. Identical non-empty line repetition (>= 5 consecutive lines)
        lines = [ln.strip() for ln in buf.splitlines() if len(ln.strip()) >= 10]
        if len(lines) >= 5:
            last = lines[-1]
            consec = 1
            for i in range(len(lines) - 2, -1, -1):
                if lines[i] == last:
                    consec += 1
                else:
                    break
            if consec >= 5:
                self.tripped = True
                self.repeat_unit = last
                self.repeat_count = consec
                self.reason = f"偵測到相同行連續復讀 {consec} 次"
                return True
        return False

    def trim_tail(self, full_text: str) -> str:
        """Strip excess repeated tail loops so clean text is persisted to history without polluting KV."""
        if not self.tripped or not full_text or not self.repeat_unit:
            return full_text
        unit = self.repeat_unit
        if full_text.endswith(unit):
            trimmed = full_text
            removed = 0
            while trimmed.endswith(unit) and len(trimmed) > len(unit):
                trimmed = trimmed[: -len(unit)]
                removed += 1
            if removed >= 2:
                return (trimmed + unit).rstrip()
        # Line-based fallback trim
        lines = full_text.splitlines()
        if len(lines) >= 5 and lines[-1].strip() == unit:
            end = len(lines)
            while end > 1 and lines[end - 1].strip() == unit:
                end -= 1
            if len(lines) - end >= 3:
                return "\n".join(lines[: end + 1]).rstrip()
        return full_text


class LocalOpenAIEngine:
    """Manages LAN OpenAI v1 provider (e.g. Strata) for zero-quota chat, AutoDream, and Scheduler."""

    def __init__(
        self,
        data_dir: Path,
        broadcast_fn: Callable[[str, Any], None],
        memory_engine: Any = None,
        persona_engine: Any = None,
        pool_changed_fn: Callable[[], None] | None = None,
        default_cwd: str = "",
    ) -> None:
        self.data_dir = data_dir
        self.chats_dir = data_dir / "local_chats"
        self.uploads_dir = (data_dir / "uploads").resolve()
        self.chats_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = data_dir / "local_provider.json"
        self._broadcast = broadcast_fn
        self._memory = memory_engine
        self._personas = persona_engine
        self._pool_changed_fn = pool_changed_fn
        self._default_cwd = default_cwd or str(Path.cwd())
        self._cfg_lock = threading.Lock()
        self._store_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._turn_lock = threading.Lock()
        self._usage_log_lock = threading.Lock()
        self.usage_log_path = data_dir / "local_3090_usage.jsonl"

        self._config: dict[str, Any] = self._load_config()
        self._status_cache: dict[str, Any] | None = None
        self._status_cache_at = 0.0
        self._probe_inflight = False

        # Active streaming turns & per-room queues keyed by local session_id
        self._busy_sessions: set[str] = set()
        self._deleted_sessions: set[str] = set()
        self._cancel_events: dict[str, threading.Event] = {}
        self._live_turns: dict[str, dict[str, Any]] = {}
        self._list_meta_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
        self._queues: dict[str, list[dict[str, Any]]] = {}
        self._queue_seq = 0
        # Active synchronous complete() background calls (AutoDream / Radar / Diary / DM)
        self._active_bg_calls: dict[str, dict[str, Any]] = {}
        self._bg_call_seq = 0
        # Claude Code / Pi grade local harness state (strictly scoped to local track)
        self._file_tracker = SessionFileTracker()
        self._spill_root = data_dir / "tmp_media" / "_tool_spills"
        self._research_root = data_dir / "research"
        self._scheduler: Any = None
        self._turn_complete_hook: Callable[..., None] | None = None

    def set_scheduler(self, scheduler: Any) -> None:
        self._scheduler = scheduler

    def set_turn_complete_hook(self, hook: Callable[..., None] | None) -> None:
        self._turn_complete_hook = hook

    def _notify_turn_complete(
        self,
        session_id: str,
        turn_text: str,
        *,
        ok: bool = True,
        error: str = "",
        turn_token: str = "",
    ) -> None:
        tok = str(turn_token or "").strip()
        if not tok:
            return
        hook = self._turn_complete_hook
        if hook is None:
            return
        try:
            hook(session_id, turn_text, ok=ok, error=error, turn_token=tok)
        except TypeError:
            try:
                hook(session_id, turn_text, ok=ok, error=error)
            except Exception:
                pass
        except Exception:
            pass

    def _default_config(self) -> dict[str, Any]:
        from paths_config import get_local_llm_base_url
        from profile_loader import load_profile
        prof = load_profile(self.data_dir)
        return {
            "enabled": True,
            "name": str(prof.get("localLlmName") or "本地 OpenAI v1 模型"),
            "baseUrl": get_local_llm_base_url(self.data_dir),
            "apiKey": "",
            "model": "local-model",
            "maxContext": 262144,
            "temperature": 0.7,
            "thoughtLevel": "default",
            "agentMode": "agent_auto",
            "systemPrompt": "你是透過 OpenAI v1 介面接入本機 AGY WebUI 的本地 AI 助手，負責零雲端額度協助整理、翻譯、摘要、讀寫檔案與日常對話；請使用繁體中文、直接精準且自然友善地回覆。",
        }

    def _load_config(self) -> dict[str, Any]:
        default = self._default_config()
        if not self.config_path.is_file():
            return default
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = dict(default)
                for k in (
                    "enabled",
                    "name",
                    "baseUrl",
                    "apiKey",
                    "model",
                    "maxContext",
                    "temperature",
                    "thoughtLevel",
                    "agentMode",
                    "systemPrompt",
                ):
                    if k in raw:
                        merged[k] = raw[k]
                merged["enabled"] = bool(merged["enabled"])
                merged["maxContext"] = max(4096, min(2_000_000, int(merged.get("maxContext") or 262144)))
                merged["temperature"] = max(0.0, min(2.0, float(merged.get("temperature", 0.7))))
                if str(merged.get("thoughtLevel") or "") not in VALID_THOUGHT_LEVELS:
                    merged["thoughtLevel"] = "default"
                if str(merged.get("agentMode") or "") not in VALID_AGENT_MODES:
                    merged["agentMode"] = "agent_auto"
                return merged
        except Exception:
            pass
        return default

    def _save_config_locked(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            self.config_path,
            json.dumps(self._config, ensure_ascii=False, indent=2),
            secret=True,
        )

    def get_config(self, *, mask_key: bool = True) -> dict[str, Any]:
        with self._cfg_lock:
            cfg = dict(self._config)
        if mask_key:
            has_key = bool(cfg.get("apiKey"))
            cfg["hasApiKey"] = has_key
            cfg["apiKey"] = ""
        return cfg

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._cfg_lock:
            if "enabled" in patch:
                self._config["enabled"] = bool(patch["enabled"])
            if "name" in patch:
                self._config["name"] = str(patch["name"] or "Strata").strip()[:60]
            if "baseUrl" in patch:
                v1, _ = _normalize_urls(str(patch["baseUrl"] or ""))
                ok_u, reason_u = _validate_llm_http_url(v1)
                if not ok_u:
                    raise ValueError(f"無效的本地模型 baseUrl：{reason_u}")
                self._config["baseUrl"] = v1
            if "apiKey" in patch:
                # Only update if explicitly passed; allow "__CLEAR__" to remove saved key
                val = str(patch.get("apiKey") or "")
                if val == "__CLEAR__":
                    self._config["apiKey"] = ""
                elif val.strip():
                    self._config["apiKey"] = val.strip()
            if "model" in patch and str(patch["model"] or "").strip():
                self._config["model"] = str(patch["model"]).strip()[:120]
            if "maxContext" in patch:
                try:
                    self._config["maxContext"] = max(4096, min(2_000_000, int(patch["maxContext"])))
                except (TypeError, ValueError):
                    pass
            if "temperature" in patch:
                try:
                    self._config["temperature"] = max(0.0, min(2.0, float(patch["temperature"])))
                except (TypeError, ValueError):
                    pass
            if "systemPrompt" in patch:
                self._config["systemPrompt"] = str(patch["systemPrompt"] or "")[:2000]
            self._save_config_locked()
        status = self.probe_status(force=True)
        self._broadcast("local_status", status)
        return status

    def _auth_headers(self) -> dict[str, str]:
        with self._cfg_lock:
            api_key = str(self._config.get("apiKey") or "").strip()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "AGY-WebUI/0.8",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _trigger_bg_probe(self) -> None:
        with self._status_lock:
            if self._probe_inflight:
                return
            self._probe_inflight = True

        def _worker() -> None:
            try:
                res = self.probe_status(force=True)
                if self._broadcast:
                    try:
                        self._broadcast("local_status", res)
                    except Exception:
                        pass
            except Exception:
                pass
            finally:
                with self._status_lock:
                    self._probe_inflight = False

        threading.Thread(target=_worker, name="local-llm-probe", daemon=True).start()

    def get_cached_status(self) -> dict[str, Any]:
        """Never block HTTP /api/status: return cache immediately and refresh asynchronously in background."""
        now = time.time()
        with self._status_lock:
            cached = dict(self._status_cache) if self._status_cache is not None else None
            age = now - self._status_cache_at
        if cached is not None:
            ttl = 20.0 if cached.get("online") else 45.0
            if age >= ttl:
                self._trigger_bg_probe()
            return cached
        cfg = self.get_config(mask_key=True)
        if not cfg.get("enabled", True):
            return {
                "ok": True,
                "enabled": False,
                "online": False,
                "latencyMs": 0,
                "config": cfg,
                "models": [],
                "health": {},
                "error": "已停用本地模型連線",
            }
        self._trigger_bg_probe()
        return {
            "ok": True,
            "enabled": True,
            "online": False,
            "probing": True,
            "latencyMs": 0,
            "config": cfg,
            "models": [],
            "health": {},
            "error": "背景偵測中…",
        }

    def probe_status(self, force: bool = False) -> dict[str, Any]:
        with self._status_lock:
            if not force and self._status_cache is not None:
                ttl = 15.0 if self._status_cache.get("online") else 35.0
                if (time.time() - self._status_cache_at) < ttl:
                    return dict(self._status_cache)

        cfg = self.get_config(mask_key=True)
        v1_url, root_url = _normalize_urls(cfg["baseUrl"])
        headers = self._auth_headers()
        t0 = time.monotonic()

        online = False
        models: list[dict[str, Any]] = []
        health_info: dict[str, Any] = {}
        err_msg = ""

        if not cfg.get("enabled", True):
            res = {
                "ok": True,
                "enabled": False,
                "online": False,
                "latencyMs": 0,
                "config": cfg,
                "models": [],
                "health": {},
                "error": "已停用本地模型連線",
            }
            with self._status_lock:
                self._status_cache = res
                self._status_cache_at = time.time()
            return res

        # 1. Fast LAN /health probe (short 1.0s timeout; short-circuit if host is unreachable/timed out)
        host_unreachable = False
        try:
            req = urllib.request.Request(f"{root_url}/health", headers=headers, method="GET")
            with _safe_llm_urlopen(req, timeout=1.0) as resp:
                raw = json.loads(resp.read(65536).decode("utf-8", errors="replace"))
                if isinstance(raw, dict):
                    health_info = raw
                    if str(raw.get("status") or "").lower() in ("ok", "healthy", "ready") or raw.get("loaded"):
                        online = True
        except urllib.error.HTTPError:
            # Server is reachable (just no /health route, e.g., Ollama/vLLM); continue to /v1/models
            health_info = {}
        except Exception as exc:
            health_info = {}
            err_msg = str(exc)
            host_unreachable = True

        # 2. Standard OpenAI /v1/models probe (skip if host already timed out / refused connection)
        if not host_unreachable:
            try:
                req = urllib.request.Request(f"{v1_url}/models", headers=headers, method="GET")
                with _safe_llm_urlopen(req, timeout=1.2) as resp:
                    raw = json.loads(resp.read(262144).decode("utf-8", errors="replace"))
                    data_list = raw.get("data") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
                    for item in data_list or []:
                        if isinstance(item, dict) and item.get("id"):
                            models.append(
                                {
                                    "id": str(item["id"]),
                                    "n_ctx": int(item.get("n_ctx") or item.get("context_length") or health_info.get("max_context") or cfg["maxContext"]),
                                    "images": bool(
                                        "image" in (item.get("input_modalities") or [])
                                        or health_info.get("images")
                                    ),
                                }
                            )
                    online = True
            except Exception as exc:
                err_msg = str(exc)

        latency_ms = int((time.monotonic() - t0) * 1000)

        # Auto-update maxContext & default model if discovered from server (supports seamless switching e.g. Qwen3.8FN 256K <-> Qwen4-35B 1M)
        discovered_ctx = int(health_info.get("max_context") or (models[0]["n_ctx"] if models else cfg["maxContext"]) or cfg["maxContext"])
        discovered_model = str(health_info.get("model") or (models[0]["id"] if models else cfg["model"]) or cfg["model"]).strip()
        if online:
            need_save = False
            with self._cfg_lock:
                if discovered_model and discovered_model != self._config.get("model"):
                    self._config["model"] = discovered_model
                    need_save = True
                if discovered_ctx and discovered_ctx != self._config.get("maxContext"):
                    self._config["maxContext"] = max(4096, min(2_000_000, discovered_ctx))
                    need_save = True
                if need_save:
                    self._save_config_locked()
            if need_save:
                cfg = self.get_config(mask_key=True)

        service_name = str(health_info.get("service") or "openai-v1")
        is_strata = "strata" in service_name.lower() or "strata" in str(health_info.get("engine") or "").lower() or bool(health_info.get("strata_prefix") or health_info.get("cache_prompt"))
        capabilities = {
            "isStrata": is_strata,
            "cachePrompt": bool(is_strata or health_info.get("cache_prompt") or "llama" in service_name.lower()),
            "strataPrefix": bool(health_info.get("strata_prefix")),
            "countTokens": bool(health_info.get("count_tokens")),
        }

        res = {
            "ok": True,
            "enabled": True,
            "online": online,
            "latencyMs": latency_ms,
            "config": cfg,
            "models": models,
            "activeModel": cfg["model"] or discovered_model,
            "maxContext": discovered_ctx,
            "images": bool(health_info.get("images") or any(m.get("images") for m in models)),
            "service": service_name,
            "capabilities": capabilities,
            "health": health_info,
            "error": "" if online else (err_msg or "無法連線至本地模型服務"),
        }
        with self._status_lock:
            self._status_cache = res
            self._status_cache_at = time.time()
        return res

    def _resolve_model(self, requested_model: str | None = None) -> str:
        # Auto-sync live model & maxContext from 11434 every 30s so switching Qwen3.8FN <-> Qwen4-35B needs zero manual clicks
        with self._status_lock:
            stale = (time.time() - self._status_cache_at) > 30.0
        if stale:
            try:
                self.probe_status(force=False)
            except Exception:
                pass
        with self._cfg_lock:
            default_m = str(self._config.get("model") or "local-model")
        req = str(requested_model or "").strip()
        if not req:
            return default_m
        if req.lower().startswith("local:"):
            sub = req[6:].strip()
            if not sub or sub.lower() in ("strata", "default", "auto"):
                return default_m
            return sub
        return req

    # =========================================================
    # Synchronous Completion (For AutoDream & Scheduler Jobs)
    # =========================================================
    def complete(
        self,
        prompt: str,
        *,
        system: str = "",
        model: str | None = None,
        temperature: float = 0.4,
        max_tokens: int = 4096,
        reasoning_effort: str | None = None,
        timeout: float = 180.0,
        images: list[dict[str, str]] | None = None,
        job_label: str = "",
    ) -> tuple[str, dict[str, Any]]:
        """Non-streaming OpenAI /v1/chat/completions call returning (clean_text, meta)."""
        with self._cfg_lock:
            if not self._config.get("enabled", True):
                raise RuntimeError("本地 OpenAI v1 連線目前處於停用狀態")
            v1_url, _ = _normalize_urls(self._config["baseUrl"])
        use_model = self._resolve_model(model)
        messages: list[dict[str, Any]] = []
        if system.strip():
            messages.append({"role": "system", "content": system.strip()})
        if images:
            parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
            for im in images[:4]:
                b64 = str((im or {}).get("dataBase64") or "").strip()
                mime = str((im or {}).get("mimeType") or "image/png").strip()
                if b64:
                    parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
            messages.append({"role": "user", "content": parts})
        else:
            messages.append({"role": "user", "content": prompt})

        eff_norm = str(reasoning_effort or "").strip().lower()
        if eff_norm == "medium":
            eff_norm = "high"  # Qwen4 native 4 tiers (off/low/high/xhigh): map legacy 'medium' -> 'high'
        # Official Qwen4/Strata thinking floors so reasoning never truncates mid-thought
        eff_floor = {"low": 8192, "high": 32768, "xhigh": 65536}.get(eff_norm, 0)
        eff_max_tokens = max(int(max_tokens), eff_floor) if eff_floor else int(max_tokens)
        eff_timeout = max(120.0, float(timeout), {"high": 300.0, "xhigh": 480.0}.get(eff_norm, 0.0))

        payload: dict[str, Any] = {
            "model": use_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": eff_max_tokens,
            "stream": False,
        }
        if eff_norm not in ("", "default"):
            payload["reasoning_effort"] = eff_norm
        req = urllib.request.Request(
            f"{v1_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self._auth_headers(),
            method="POST",
        )
        with self._turn_lock:
            self._bg_call_seq += 1
            call_id = f"lbg_{self._bg_call_seq}"
            self._active_bg_calls[call_id] = {
                "id": call_id,
                "label": str(job_label or "").strip() or "🏠 本地模型 背景推論",
                "model": use_model,
                "startedAt": time.time(),
            }
        if self._pool_changed_fn:
            try:
                self._pool_changed_fn()
            except Exception:
                pass
        t0 = time.monotonic()
        try:
            with _safe_llm_urlopen(req, timeout=eff_timeout) as resp:
                body = json.loads(resp.read(_MAX_LLM_RESP_BYTES).decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            detail = exc.read(1024).decode("utf-8", errors="replace")
            raise RuntimeError(f"Strata HTTP {exc.code}: {detail[:200]}") from exc
        except Exception as exc:
            raise RuntimeError(f"無法連線至本地模型 ({v1_url}): {exc}") from exc
        finally:
            with self._turn_lock:
                self._active_bg_calls.pop(call_id, None)
            if self._pool_changed_fn:
                try:
                    self._pool_changed_fn()
                except Exception:
                    pass

        elapsed = max(0.05, time.monotonic() - t0)
        choice = (body.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        raw_content = str(msg.get("content") or "")
        reasoning = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
        clean_text, inline_think = split_think_tags(raw_content)
        full_think = "\n\n".join(x for x in (reasoning.strip(), inline_think) if x)

        usage = body.get("usage") or {}
        prompt_tok = int(usage.get("prompt_tokens") or 0)
        det = usage.get("prompt_tokens_details") or {}
        timings = body.get("timings") or {}
        cached_tok = min(prompt_tok, max(0, int(det.get("cached_tokens") or timings.get("cache_n") or 0)))
        comp_tok = int(usage.get("completion_tokens") or 0)
        if comp_tok <= 0:
            comp_tok = max(1, (len(clean_text) + len(full_think)) // 2)
        tps = round(comp_tok / elapsed, 1)
        actual_model = str(body.get("model") or use_model)
        self._append_local_3090_usage(
            source=self._classify_bg_source(job_label),
            label=str(job_label or "").strip(),
            model=actual_model,
            prompt_tokens=prompt_tok,
            cached_tokens=cached_tok,
            completion_tokens=comp_tok,
            elapsed_sec=round(elapsed, 2),
        )
        return clean_text, {
            "model": actual_model,
            "promptTokens": prompt_tok,
            "cachedTokens": cached_tok,
            "completionTokens": comp_tok,
            "tps": tps,
            "elapsedSec": round(elapsed, 2),
            "reasoning": full_think,
        }

    @staticmethod
    def _classify_bg_source(job_label: str) -> str:
        low = str(job_label or "").lower()
        if any(k in low for k in ("雷達", "radar", "熱度", "linux.do", "reddit", "nga")):
            return "radar"
        if any(k in low for k in ("助手空間", "私訊", "聊天", "dm", "chatroom")):
            return "chatroom"
        if any(k in low for k in ("日記", "diary", "夢", "dream", "記憶", "memory", "畫像")):
            return "memory_diary"
        if any(k in low for k in ("早報", "briefing", "快報")):
            return "briefing"
        return "bg_complete"

    def _append_local_3090_usage(
        self,
        *,
        source: str,
        label: str,
        model: str,
        prompt_tokens: int,
        cached_tokens: int,
        completion_tokens: int,
        elapsed_sec: float,
    ) -> None:
        if prompt_tokens <= 0 and completion_tokens <= 0:
            return
        rec = {
            "ts": round(time.time(), 3),
            "source": str(source or "bg_complete")[:40],
            "label": str(label or "")[:80],
            "model": str(model or "local-strata")[:120],
            "promptTokens": max(0, int(prompt_tokens)),
            "cachedTokens": min(max(0, int(prompt_tokens)), max(0, int(cached_tokens))),
            "completionTokens": max(0, int(completion_tokens)),
            "elapsedSec": round(max(0.05, float(elapsed_sec or 0.05)), 2),
        }
        try:
            with self._usage_log_lock:
                self.usage_log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.usage_log_path.open("a", encoding="utf-8") as fp:
                    fp.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        except Exception:
            pass

    # =========================================================
    # Local Zero-Quota Chat Session Store & Streaming
    # =========================================================
    def _session_path(self, session_id: str) -> Path:
        if not is_local_session_id(session_id):
            raise ValueError(f"Invalid local session id: {session_id}")
        return (self.chats_dir / f"{session_id}.json").resolve()

    def _media_dir(self, session_id: str) -> Path:
        if not is_local_session_id(session_id):
            raise ValueError(f"Invalid local session id: {session_id}")
        d = (self.chats_dir / f"{session_id}_media").resolve()
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _read_session_locked(self, session_id: str) -> dict[str, Any] | None:
        p = self._session_path(session_id)
        if not p.is_file():
            return None
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None

    def _write_session_locked(self, data: dict[str, Any]) -> None:
        sid = str(data.get("sessionId") or "")
        if sid and sid in self._deleted_sessions:
            return
        p = self._session_path(sid)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)

    def create_session(self, title: str = "", model: str = "", cwd: str = "") -> dict[str, Any]:
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
        sid = f"local_{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}"
        use_model = self._resolve_model(model)
        with self._cfg_lock:
            max_ctx = int(self._config.get("maxContext") or 262144)
            th_lv = str(self._config.get("thoughtLevel") or "default")
            ag_mode = str(self._config.get("agentMode") or "agent_auto")
        obj = {
            "sessionId": sid,
            "title": (title or "").strip() or f"Strata 本地對話 {time.strftime('%m/%d %H:%M')}",
            "customTitle": "",
            "model": use_model,
            "thoughtLevel": th_lv if th_lv in VALID_THOUGHT_LEVELS else "default",
            "agentMode": ag_mode if ag_mode in VALID_AGENT_MODES else "agent_auto",
            "cwd": (cwd or "").strip() or self._default_cwd,
            "maxContext": max_ctx,
            "createdAt": now_iso,
            "updatedAt": now_iso,
            "lastUsage": {"promptTokens": 0, "completionTokens": 0, "tps": 0.0},
            "messages": [],
        }
        with self._store_lock:
            self._write_session_locked(obj)
        return obj

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._store_lock:
            return self._read_session_locked(session_id)

    def append_assistant_message(
        self,
        session_id: str,
        text: str,
        model: str = "",
        tps: float = 0.0,
        thought: str = "",
        elapsed_sec: float = 0.0,
        completion_tokens: int = 0,
    ) -> dict[str, Any]:
        """Public append of one assistant message into a local room (PersonaEngine writes diaries through this, never private locks)."""
        body = str(text or "").strip()
        if not body:
            raise ValueError("assistant 訊息內容不可為空")
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
        comp_tok = int(completion_tokens or 0)
        if comp_tok <= 0:
            comp_tok = max(1, len(body) // 2)
        with self._store_lock:
            sess = self._read_session_locked(session_id)
            if sess is None:
                raise FileNotFoundError("找不到本地對話")
            use_model = str(model or sess.get("model") or self._resolve_model("local:strata"))
            th_lv = str(sess.get("thoughtLevel") or "default")
            ag_mode = str(sess.get("agentMode") or "agent_auto")
            sess.setdefault("messages", []).append(
                {
                    "role": "assistant",
                    "text": body,
                    "finalText": body,
                    "thought": str(thought or ""),
                    "tools": [],
                    "segments": [{"kind": "text", "text": body}],
                    "model": use_model,
                    "thoughtLevel": th_lv if th_lv in VALID_THOUGHT_LEVELS else "default",
                    "agentMode": ag_mode if ag_mode in VALID_AGENT_MODES else "agent_auto",
                    "tps": round(float(tps or 0.0), 1),
                    "promptTokens": 0,
                    "completionTokens": comp_tok,
                    "elapsedSec": round(float(elapsed_sec or 0.0), 2),
                    "interrupted": False,
                    "createdAt": now_iso,
                }
            )
            sess["updatedAt"] = now_iso
            sess["lastUsage"] = {
                "promptTokens": int(sess.get("lastUsage", {}).get("promptTokens") or 0),
                "completionTokens": comp_tok,
                "tps": round(float(tps or 0.0), 1),
            }
            self._write_session_locked(sess)
            title = sess.get("title") or ""
        self._broadcast("prompt_done", {"sessionId": session_id, "interrupted": False, "isLocal": True, "createdAt": now_iso})
        try:
            self._broadcast("context_update", self.get_context(session_id))
        except Exception:
            pass
        return {"ok": True, "sessionId": session_id, "title": title, "createdAt": now_iso}

    def rename_session(self, session_id: str, title: str) -> dict[str, Any]:
        clean = (title or "").strip()[:80]
        with self._store_lock:
            sess = self._read_session_locked(session_id)
            if sess is None:
                raise FileNotFoundError("找不到本地對話")
            sess["customTitle"] = clean
            if clean:
                sess["title"] = clean
            sess["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            self._write_session_locked(sess)
        return {"ok": True, "sessionId": session_id, "title": sess["title"]}

    def set_session_model(self, session_id: str, model: str) -> dict[str, Any]:
        return self.set_session_config(session_id, "model", model)

    def set_session_config(self, session_id: str, config_id: str, value: str) -> dict[str, Any]:
        cid = str(config_id or "").strip()
        val = str(value or "").strip()
        with self._store_lock:
            sess = self._read_session_locked(session_id)
            if sess is None:
                raise FileNotFoundError("找不到本地對話")
            if cid == "model":
                sess["model"] = self._resolve_model(val)
            elif cid == "thought_level":
                if val not in VALID_THOUGHT_LEVELS:
                    raise ValueError(f"不支援的思考程度：{val}")
                sess["thoughtLevel"] = val
                with self._cfg_lock:
                    self._config["thoughtLevel"] = val
                    self._save_config_locked()
            elif cid == "local_mode":
                if val not in VALID_AGENT_MODES:
                    raise ValueError(f"不支援的代理模式：{val}")
                sess["agentMode"] = val
                with self._cfg_lock:
                    self._config["agentMode"] = val
                    self._save_config_locked()
            self._write_session_locked(sess)
        return {
            "ok": True,
            "sessionId": session_id,
            "configId": cid,
            "value": val,
            "configOptions": self.build_config_options(session_id),
        }

    def delete_session(self, session_id: str) -> dict[str, Any]:
        with self._store_lock:
            self._deleted_sessions.add(session_id)
            p = self._session_path(session_id)
            if p.is_file():
                p.unlink(missing_ok=True)
            tmp_p = p.with_suffix(".tmp")
            if tmp_p.is_file():
                tmp_p.unlink(missing_ok=True)
        with self._turn_lock:
            self._queues.pop(session_id, None)
        self.cancel_turn(session_id)
        self._file_tracker.clear_session(session_id)
        safe_sid = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(session_id or "")).strip("._")
        removed_dirs: list[str] = []
        candidates: list[tuple[Path, Path]] = [
            (self.chats_dir.resolve(), (self.chats_dir / f"{session_id}_media").resolve()),
        ]
        if safe_sid:
            candidates.append((self._research_root.resolve(), (self._research_root / safe_sid).resolve()))
            candidates.append((self._spill_root.resolve(), (self._spill_root / safe_sid).resolve()))
        for root_dir, target_dir in candidates:
            if target_dir.is_dir() and root_dir in target_dir.parents:
                shutil.rmtree(target_dir, ignore_errors=True)
                removed_dirs.append(target_dir.name)
        return {"ok": True, "sessionId": session_id, "removedDirs": removed_dirs}

    def _run_isolated_subagent(
        self,
        *,
        task: str,
        context_hint: str,
        use_cwd: str,
        use_model: str,
        max_ctx: int,
        cancel_ev: threading.Event,
        session_id: str = "",
        sources_map: dict[str, dict[str, Any]] | None = None,
        sources_lock: threading.Lock | None = None,
    ) -> tuple[bool, str]:
        """Isolated deep-research subagent: runs up to 32 rounds / 15 min in a clean zero-history window."""
        task_str = (task or "").strip()
        if not task_str:
            return False, "缺少 task 參數"
        with self._cfg_lock:
            v1_url, _ = _normalize_urls(self._config["baseUrl"])
        profile = resolve_local_model_profile(use_model, max_ctx=max_ctx)
        sub_tools = [
            t for t in LOCAL_AGENT_TOOLS_READONLY
            if str((t.get("function") or {}).get("name") or "") not in ("ask_subagent", "todo_write", "schedule_manage", "goal_manage", "present_canvas", "ask_question")
        ]
        sub_sys = (
            "你是主代理派出的「深度研究隔離子代理（Isolated Research Subagent）」。\n"
            f"工作目錄：{use_cwd}\n"
            "任務守則：\n"
            "1. 你可使用工具：`list_dir`、`read_file`、`search_files`、`web_search`、`fetch_url`、`cdp_read_page`、`write_research_note`、`view_image`、`view_pdf`、`inspect_video`。\n"
            "2. 聯網韌性：若 `web_search` 遇到反爬、429 或無結果，不要直接放棄！請主動改試不同關鍵字、直接 `fetch_url` 已知官網／GitHub raw／HN Algolia API (`https://hn.algolia.com/api/v1/search?query=...`)，遇到 JS 渲染排行榜或 SPA 頁面請改用 `cdp_read_page`。\n"
            "3. 筆記落盤：深度查證若產出大量一手資料，請優先用 `write_research_note(filename='tmp/...')` 存成結構化 Markdown 筆記，防止資料遺失。\n"
            "4. 事實紀律：所有關鍵數字與事件務必標明「來源與截至日期」；查不到、被擋或僅為社群轉述未驗證的項目，請單獨列在「查不到／未驗證」段落老實明說，嚴禁腦補。\n"
            "5. 完成後請用繁體中文輸出高密度的精煉報告交回主對話（若有落盤筆記，請附檔名）。"
        )
        user_prompt = task_str
        if (context_hint or "").strip():
            user_prompt += f"\n\n[主對話補充線索]\n{context_hint.strip()}"
        sub_msgs: list[dict[str, Any]] = [
            {"role": "system", "content": sub_sys},
            {"role": "user", "content": user_prompt},
        ]
        max_sub_rounds = 32
        max_sub_wall_sec = 900.0  # Up to 15 minutes per deep-research subagent
        t0 = time.monotonic()
        total_p_tok = 0
        total_c_tok = 0
        total_cached = 0
        final_answer = ""
        tool_steps = 0

        for s_round in range(max_sub_rounds):
            if cancel_ev.is_set():
                return False, "[隔離子代理已中止]"
            is_last = (s_round == max_sub_rounds - 1) or ((time.monotonic() - t0) >= max_sub_wall_sec)
            payload: dict[str, Any] = {
                "model": use_model,
                "messages": sub_msgs,
                "reasoning_effort": "low",
                "max_tokens": 4096,
                "stream": False,
            }
            if profile["isQwen4"]:
                payload["temperature"] = 1.0
                payload["top_p"] = 0.95
                payload["top_k"] = 20
                payload["presence_penalty"] = 0.0
                payload["chat_template_kwargs"] = {"reasoning_effort": "low", "preserve_thinking": True}
            else:
                payload["temperature"] = 0.3
            if not is_last:
                payload["tools"] = sub_tools
                payload["tool_choice"] = "auto"
            else:
                sub_msgs.append({"role": "user", "content": "已達子代理工具上限，請立刻整理目前查到的所有重點與確切路徑，輸出最終精簡報告。"})

            req = urllib.request.Request(
                f"{v1_url}/chat/completions",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=self._auth_headers(),
                method="POST",
            )
            try:
                with _safe_llm_urlopen(req, timeout=180.0) as resp:
                    body = json.loads(resp.read(_MAX_LLM_RESP_BYTES).decode("utf-8", errors="replace"))
            except Exception as exc:
                return False, f"隔離子代理請求失敗：{exc}"

            usage = body.get("usage") or {}
            det = usage.get("prompt_tokens_details") or {}
            timings = body.get("timings") or {}
            p_tok = int(usage.get("prompt_tokens") or 0)
            c_tok = int(usage.get("completion_tokens") or 0)
            total_p_tok += p_tok
            total_c_tok += c_tok
            total_cached += min(p_tok, max(0, int(det.get("cached_tokens") or timings.get("cache_n") or 0)))

            choice = (body.get("choices") or [{}])[0]
            msg_obj = choice.get("message") or {}
            raw_c = str(msg_obj.get("content") or "")
            raw_r = str(msg_obj.get("reasoning_content") or msg_obj.get("reasoning") or "")
            clean_c, think_c = split_think_tags(raw_c)
            merged_r = (raw_r + ("\n" + think_c if think_c else "")).strip()
            tcs = msg_obj.get("tool_calls") or []

            # Recover Qwen4 leaked <tool_call> inside reasoning if any
            if not tcs and not clean_c.strip() and "<tool_call>" in merged_r.lower():
                leaked_blocks = re.findall(r"<tool_call>([\s\S]*?)</tool_call>", merged_r, flags=re.IGNORECASE)
                leaked = _parse_inline_tool_calls(leaked_blocks) if leaked_blocks else []
                if leaked:
                    tcs = leaked
                    merged_r = re.sub(r"\s*<tool_call>[\s\S]*?</tool_call>\s*", "", merged_r, flags=re.IGNORECASE).strip()

            if not tcs or is_last:
                final_answer = clean_c.strip() or "(子代理未產出文字結論)"
                break

            asst_entry: dict[str, Any] = {"role": "assistant", "content": clean_c or None, "tool_calls": tcs}
            if merged_r:
                asst_entry["reasoning_content"] = merged_r[:3000]
            sub_msgs.append(asst_entry)

            round_imgs: list[dict[str, str]] = []
            for tc in tcs:
                tc_id = str(tc.get("id") or f"sub_tc_{s_round}_{secrets.token_hex(2)}")
                fn = str((tc.get("function") or {}).get("name") or "").strip()
                raw_a = str((tc.get("function") or {}).get("arguments") or "{}")
                try:
                    p_args = json.loads(raw_a) if raw_a.strip() else {}
                    if not isinstance(p_args, dict):
                        p_args = {}
                except json.JSONDecodeError:
                    p_args = {}
                if fn in ("write_file", "edit_file", "run_command", "ask_subagent", "todo_write", "schedule_manage", "goal_manage", "present_canvas", "ask_question"):
                    ok_s, out_s, imgs_s = False, f"隔離子代理不支援 `{fn}`（研究筆記請改用 `write_research_note`）", []
                elif fn == "write_research_note":
                    ok_s, out_s, meta_n = write_research_note_safe(
                        self._research_root,
                        session_id or "subagent",
                        str(p_args.get("filename") or ""),
                        str(p_args.get("content") or ""),
                        mode=str(p_args.get("mode") or "overwrite"),
                    )
                    imgs_s = []
                    if ok_s and meta_n and session_id:
                        with self._store_lock:
                            sess_n = self._read_session_locked(session_id)
                            if isinstance(sess_n, dict):
                                rfiles = [f for f in (sess_n.get("researchFiles") or []) if isinstance(f, dict) and f.get("filename") != meta_n["filename"]]
                                rfiles.append(meta_n)
                                sess_n["researchFiles"] = rfiles[-30:]
                                self._write_session_locked(sess_n)
                else:
                    ok_s, out_s, imgs_s = _execute_local_tool_rich(
                        fn, p_args, use_cwd, allow_write=False, max_images=min(8, int(profile["roundImageLimit"]))
                    )
                    if sources_map is not None and fn in ("web_search", "fetch_url", "cdp_read_page"):
                        if sources_lock is not None:
                            with sources_lock:
                                collect_web_sources_from_tool(sources_map, fn, p_args, out_s, ok_tool=ok_s)
                        else:
                            collect_web_sources_from_tool(sources_map, fn, p_args, out_s, ok_tool=ok_s)
                    out_s, _ = spill_large_output(
                        self._spill_root, "subagent", fn, out_s, threshold=int(profile["spillThresholdChars"])
                    )
                tool_steps += 1
                if imgs_s:
                    round_imgs.extend(imgs_s[: max(0, 8 - len(round_imgs))])
                sub_msgs.append({"role": "tool", "tool_call_id": tc_id, "name": fn, "content": out_s})

            if round_imgs:
                parts: list[dict[str, Any]] = [{"type": "text", "text": f"[子代理視覺輸入：共 {len(round_imgs)} 張圖，請擷取重點]"}]
                loaded_any = False
                for im in round_imgs:
                    try:
                        b64_s = str(im.get("data") or "")
                        if not b64_s and im.get("path"):
                            b64_s = base64.b64encode(Path(im["path"]).read_bytes()).decode("ascii")
                        if not b64_s:
                            continue
                        mime_s = str(im.get("mimeType") or "image/png")
                        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime_s};base64,{b64_s}"}})
                        loaded_any = True
                    except Exception:
                        continue
                if loaded_any:
                    sub_msgs.append({"role": "user", "content": parts})

        elapsed = round(max(0.05, time.monotonic() - t0), 2)
        self._append_local_3090_usage(
            source="subagent",
            label=f"🛰️ 隔離子代理（{tool_steps} 次工具）",
            model=use_model,
            prompt_tokens=total_p_tok,
            cached_tokens=total_cached,
            completion_tokens=total_c_tok,
            elapsed_sec=elapsed,
        )
        header = f"[🛰️ 隔離子代理報告 · 耗時 {elapsed}s · 執行 {tool_steps} 次唯讀工具 · 主對話零污染]\n"
        return True, header + final_answer

    def _execute_tool_with_harness(
        self,
        *,
        session_id: str,
        fn_name: str,
        parsed_args: dict[str, Any],
        use_cwd: str,
        allow_write: bool,
        max_images: int,
        use_model: str,
        max_ctx: int,
        cancel_ev: threading.Event,
        sources_map: dict[str, dict[str, Any]] | None = None,
        sources_lock: threading.Lock | None = None,
    ) -> tuple[bool, str, list[dict[str, str]]]:
        """Run a local tool wrapped in Claude Code / Pi harness guards & hooks."""
        profile = resolve_local_model_profile(use_model, max_ctx=max_ctx)
        ws_root = Path(use_cwd or self._default_cwd).resolve()

        # 1. Built-in Task State Machine (`todo_write`)
        if fn_name == "todo_write":
            todos = normalize_todos(parsed_args.get("todos"))
            with self._store_lock:
                sess = self._read_session_locked(session_id)
                if sess is not None:
                    sess["todos"] = todos
                    sess["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    self._write_session_locked(sess)
            self._broadcast("local_todos_update", {"sessionId": session_id, "todos": todos})
            return True, format_todo_board(todos), []

        # 1.5 Long-Horizon Goal State Machine (`goal_manage`)
        if fn_name == "goal_manage":
            act = str(parsed_args.get("action") or "get").strip().lower()
            with self._store_lock:
                sess = self._read_session_locked(session_id)
                cur_goal = sess.get("goal") if isinstance(sess, dict) else None
                if act == "get":
                    return True, format_goal_banner(cur_goal), []
                if act == "create":
                    obj = str(parsed_args.get("objective") or "").strip()
                    if not obj:
                        return False, "建立長期目標必須提供 `objective` 參數。", []
                    new_goal = create_goal_state(
                        obj,
                        parsed_args.get("max_goal_rounds") or 12,
                        budget_minutes=parsed_args.get("budget_minutes"),
                    )
                    if parsed_args.get("summary"):
                        new_goal["summary"] = str(parsed_args.get("summary") or "").strip()[:400]
                    if sess is not None:
                        sess["goal"] = new_goal
                        sess["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                        self._write_session_locked(sess)
                    self._broadcast("local_goal_update", {"sessionId": session_id, "goal": new_goal})
                    return True, f"✅ 已建立長期目標：\n{format_goal_banner(new_goal)}", []
                ok_g, next_goal, msg_g = update_goal_state(
                    cur_goal,
                    act,
                    objective=str(parsed_args.get("objective") or ""),
                    max_goal_rounds=parsed_args.get("max_goal_rounds"),
                    budget_minutes=parsed_args.get("budget_minutes"),
                    blocked_reason=str(parsed_args.get("blocked_reason") or ""),
                    summary=str(parsed_args.get("summary") or ""),
                    expected_revision=parsed_args.get("expected_revision"),
                )
                if not ok_g:
                    return False, msg_g, []
                if sess is not None:
                    if next_goal is None:
                        sess.pop("goal", None)
                    else:
                        sess["goal"] = next_goal
                    sess["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    self._write_session_locked(sess)
            self._broadcast("local_goal_update", {"sessionId": session_id, "goal": next_goal})
            if next_goal is None:
                return True, msg_g or "已清除長期目標。", []
            return True, f"✅ 目標已更新：\n{format_goal_banner(next_goal)}", []

        # 1.8 Sandboxed Research Notes (`write_research_note`) & Live Interactive Canvas (`present_canvas`)
        if fn_name == "write_research_note":
            ok_n, msg_n, meta_n = write_research_note_safe(
                self._research_root,
                session_id,
                str(parsed_args.get("filename") or ""),
                str(parsed_args.get("content") or ""),
                mode=str(parsed_args.get("mode") or "overwrite"),
            )
            if ok_n and meta_n:
                with self._store_lock:
                    sess_n = self._read_session_locked(session_id)
                    if isinstance(sess_n, dict):
                        rfiles = [f for f in (sess_n.get("researchFiles") or []) if isinstance(f, dict) and f.get("filename") != meta_n["filename"]]
                        rfiles.append(meta_n)
                        sess_n["researchFiles"] = rfiles[-30:]
                        sess_n["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                        self._write_session_locked(sess_n)
            return ok_n, msg_n, []

        if fn_name == "present_canvas":
            if not allow_write:
                return False, "安全護欄：唯讀模式 (agent_readonly) 禁止寫入畫布或啟動 CDP 驗證，請切換至完整代理模式後重試。", []
            c_title = str(parsed_args.get("title") or "研究畫布").strip()
            c_content = str(parsed_args.get("content") or "")
            c_doc_id = str(parsed_args.get("doc_id") or "").strip()
            c_head = c_content.lstrip()[:64].lower()
            default_ext = ".html" if (c_head.startswith("<!doctype html") or c_head.startswith("<html")) else (".svg" if c_head.startswith("<svg") else ".md")
            c_fname = str(parsed_args.get("filename") or "").strip() or f"{c_title}{default_ext}"
            ok_n, msg_n, meta_n = write_research_note_safe(
                self._research_root,
                session_id,
                c_fname,
                c_content,
                mode="overwrite",
            )
            if not ok_n or not meta_n:
                return False, f"建立互動畫布失敗：{msg_n}", []
            with self._store_lock:
                sess_c = self._read_session_locked(session_id)
                cur_canvases = sess_c.get("canvases") if isinstance(sess_c, dict) else []
                next_canvases, active_doc = upsert_canvas_doc(
                    cur_canvases,
                    doc_id=c_doc_id or meta_n["filename"],
                    title=c_title,
                    content=c_content,
                    filename=meta_n["filename"],
                    file_path=meta_n["path"],
                )
                if isinstance(sess_c, dict):
                    sess_c["canvases"] = next_canvases
                    rfiles = [f for f in (sess_c.get("researchFiles") or []) if isinstance(f, dict) and f.get("filename") != meta_n["filename"]]
                    rfiles.append(meta_n)
                    sess_c["researchFiles"] = rfiles[-30:]
                    sess_c["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    self._write_session_locked(sess_c)
            self._broadcast(
                "local_canvas_update",
                {"sessionId": session_id, "canvases": next_canvases, "activeId": active_doc["id"]},
            )
            ret_msg = (
                f"✅ 已推送至右側互動畫布「{active_doc['title']}」（{active_doc['lines']} 行 · {active_doc['chars']} 字元 · 已同步落盤至 `{meta_n['path']}`）"
            )
            ret_imgs: list[dict[str, str]] = []
            if str(meta_n.get("filename") or "").lower().endswith((".html", ".htm", ".svg")):
                v_ok, v_png, v_errs, v_diag = cdp_verify_canvas_html(Path(meta_n["path"]))
                if v_ok and v_png:
                    img_item = _prepare_tool_image_item(v_png, label=f"canvas:{active_doc['title']}")
                    if img_item:
                        ret_imgs.append(img_item)
                    if v_errs or v_diag:
                        err_block = "\n".join(f"  - {e}" for e in v_errs[:8])
                        ret_msg += (
                            f"\n⚠️ 畫布自動視覺自檢發現異常（{v_diag}）：\n"
                            + (f"{err_block}\n" if err_block else "")
                            + "請目視附圖與報錯自行判斷是否修正後再次呼叫 `present_canvas`（傳相同 `doc_id` 即可覆蓋更新）。"
                        )
                    else:
                        ret_msg += (
                            "\n👁️ 已附上畫布實機渲染截圖（無 JS 報錯），請目視確認畫面與排版；若發現瑕疵可直接修正並再次 `present_canvas` 更新。"
                        )
            return True, ret_msg, ret_imgs

        # 1.9 Interactive Clarifying Question Card (`ask_question`)
        if fn_name == "ask_question":
            raw_qs = parsed_args.get("questions")
            if isinstance(raw_qs, str):
                try:
                    raw_qs = json.loads(raw_qs)
                except Exception:
                    raw_qs = []
            if not isinstance(raw_qs, list) or not raw_qs:
                return False, "ask_question 需要非空的 questions 陣列（每題含 question 與 options）", []
            norm_qs: list[dict[str, Any]] = []
            for item in raw_qs[:4]:
                if not isinstance(item, dict):
                    continue
                q_txt = str(item.get("question") or "").strip()
                raw_opts = item.get("options")
                if isinstance(raw_opts, str):
                    try:
                        raw_opts = json.loads(raw_opts)
                    except Exception:
                        raw_opts = [x.strip() for x in raw_opts.splitlines() if x.strip()]
                opts: list[str] = []
                if isinstance(raw_opts, list):
                    for o in raw_opts:
                        if isinstance(o, dict):
                            lbl = str(o.get("label") or o.get("text") or o.get("title") or o.get("value") or "").strip()
                            desc = str(o.get("description") or "").strip()
                            s_opt = f"{lbl}（{desc}）" if (lbl and desc and desc not in lbl) else lbl
                        else:
                            s_opt = str(o).strip()
                        if s_opt:
                            opts.append(s_opt)
                opts = opts[:6]
                if not q_txt or len(opts) < 2:
                    continue
                norm_qs.append(
                    {
                        "question": q_txt,
                        "options": opts,
                        "is_multi_select": bool(item.get("is_multi_select") or item.get("isMultiSelect")),
                    }
                )
            if not norm_qs:
                return False, "ask_question 至少需要 1 題包含 question 與 2 個以上 options 的有效問題", []
            parsed_args["questions"] = norm_qs
            return (
                True,
                f"✅ 已向使用者顯示互動選擇卡片（共 {len(norm_qs)} 題）。本輪將立即暫停等待使用者點選回覆；請勿自行作答或繼續派工。",
                [],
            )

        # 2. Serial Isolated Subagent (`ask_subagent`)
        if fn_name == "ask_subagent":
            ok_sub, txt_sub = self._run_isolated_subagent(
                task=str(parsed_args.get("task") or ""),
                context_hint=str(parsed_args.get("context_hint") or ""),
                use_cwd=use_cwd,
                use_model=use_model,
                max_ctx=max_ctx,
                cancel_ev=cancel_ev,
                session_id=session_id,
                sources_map=sources_map,
                sources_lock=sources_lock,
            )
            return ok_sub, txt_sub, []

        # 2.5 Zero-Quota Local Scheduler (`schedule_manage`)
        if fn_name == "schedule_manage":
            if not self._scheduler:
                return False, "排程器尚未掛載，無法操作定時任務。", []
            act = str(parsed_args.get("action") or "list").strip().lower()
            try:
                if act == "list":
                    res = self._scheduler.list_tasks()
                    tasks = res.get("tasks") or []
                    if not tasks:
                        return True, "目前排程清單為空。", []
                    lines = [f"⏰ 目前排程任務（共 {len(tasks)} 個）："]
                    for t in tasks:
                        st = "啟用" if t.get("enabled") else "停用"
                        lines.append(
                            f"- [{t.get('id')}] {t.get('time')} · {t.get('name')} ({st} · {t.get('model')} · {t.get('kind')})"
                        )
                    return True, "\n".join(lines), []
                if act in ("create", "delete") and not allow_write:
                    return (
                        False,
                        "🔒 目前為 Agent 唯讀模式，僅允許查詢排程（action='list'），禁止新增、覆蓋或刪除系統排程。請切換為「Agent 全自動」模式後再操作。",
                        [],
                    )
                if act == "create":
                    saved = self._scheduler.save_task(
                        {
                            "id": str(parsed_args.get("task_id") or "").strip(),
                            "name": str(parsed_args.get("name") or "").strip(),
                            "kind": "custom_prompt",
                            "time": str(parsed_args.get("time") or "").strip(),
                            "model": "local:strata",
                            "enabled": bool(parsed_args.get("enabled", True)),
                            "prompt": str(parsed_args.get("prompt") or "").strip(),
                        }
                    )
                    tk = saved.get("task") or {}
                    return (
                        True,
                        f"✅ 已建立本地 0 額度排程：[{tk.get('id')}] 每日 {tk.get('time')} · {tk.get('name')} (model={tk.get('model')})",
                        [],
                    )
                if act == "delete":
                    tid = str(parsed_args.get("task_id") or "").strip()
                    if not tid:
                        return False, "刪除排程需要提供 task_id", []
                    res = self._scheduler.delete_task(tid)
                    return True, (f"✅ 已刪除排程 `{tid}`" if res.get("removed") else f"找不到排程 `{tid}`"), []
                return False, f"不支援的 action：{act}", []
            except Exception as exc:
                return False, f"排程操作失敗：{exc}", []

        # 3. PreToolUse Safety Guard for `run_command`
        if fn_name == "run_command":
            safe_ok, safe_msg = check_command_safety(str(parsed_args.get("command") or ""))
            if not safe_ok:
                return False, safe_msg, []

        # 4. Read-Before-Edit & Stale Check for `edit_file` / overwriting `write_file`
        target_path: Path | None = None
        raw_p = str(parsed_args.get("path") or "").strip()
        if raw_p and fn_name in ("read_file", "list_dir", "write_file", "edit_file"):
            try:
                target_path = _resolve_user_path(raw_p, use_cwd)
            except Exception:
                target_path = None

        if target_path is not None and allow_write:
            if fn_name == "edit_file":
                ok_chk, chk_msg = self._file_tracker.check_before_edit(session_id, target_path, allow_new=False)
                if not ok_chk:
                    return False, chk_msg, []
            elif fn_name == "write_file" and target_path.exists():
                ok_chk, chk_msg = self._file_tracker.check_before_edit(session_id, target_path, allow_new=True)
                if not ok_chk:
                    return False, chk_msg, []

        # 5. Execute underlying local tool
        ok_tool, out_text, out_imgs = _execute_local_tool_rich(
            fn_name,
            parsed_args,
            use_cwd,
            allow_write=allow_write,
            max_images=max_images,
        )

        # 6. Post-Read tracking & Post-Edit verification Hook (`py_compile` / JSON check)
        if ok_tool and target_path is not None:
            if fn_name == "read_file":
                self._file_tracker.record_read(session_id, target_path)
            elif fn_name in ("write_file", "edit_file"):
                self._file_tracker.record_write(session_id, target_path)
                hook_note = run_post_edit_hook(target_path)
                if hook_note:
                    out_text += hook_note

        # 7. Hierarchical Scoped Rules lazy discovery (once per rule file per session)
        if ok_tool and target_path is not None and fn_name in ("list_dir", "read_file", "write_file", "edit_file"):
            scoped_note = discover_scoped_rules(target_path, ws_root, self._file_tracker, session_id)
            if scoped_note:
                out_text += scoped_note

        # 8. Spill-to-Disk for oversized tool outputs (no silent data loss, no context flood)
        if out_text:
            out_text, _ = spill_large_output(
                self._spill_root,
                session_id,
                fn_name,
                out_text,
                threshold=int(profile["spillThresholdChars"]),
            )

        return ok_tool, out_text, out_imgs

    def list_sessions(self, query: str = "") -> list[dict[str, Any]]:
        q = (query or "").strip().lower()
        out: list[dict[str, Any]] = []
        default_model = str(self._config.get("model") or "Strata")

        file_stats: list[tuple[int, int, str]] = []
        live_paths: set[str] = set()
        try:
            with os.scandir(self.chats_dir) as it:
                for entry in it:
                    name = entry.name
                    if not (name.startswith("local_") and name.endswith(".json")):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    live_paths.add(entry.path)
                    file_stats.append((st.st_mtime_ns, st.st_size, entry.path))
        except OSError:
            return []

        file_stats.sort(key=lambda t: t[0], reverse=True)
        with self._store_lock:
            cache_snap = dict(self._list_meta_cache)

        cache_updates: dict[str, tuple[int, int, dict[str, Any]]] = {}
        for mtime_ns, size, path_str in file_stats[:60]:
            cached = cache_snap.get(path_str)
            if cached is not None and cached[0] == mtime_ns and cached[1] == size:
                item = dict(cached[2])
            else:
                try:
                    obj = json.loads(Path(path_str).read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(obj, dict) or not obj.get("sessionId"):
                    continue
                title = str(obj.get("customTitle") or obj.get("title") or obj["sessionId"])
                raw_model = str(obj.get("model") or "")
                lu = obj.get("lastUsage") or {}
                item = {
                    "sessionId": obj["sessionId"],
                    "title": title,
                    "customTitle": obj.get("customTitle") or "",
                    "model": raw_model,
                    "updatedAt": obj.get("updatedAt") or "",
                    "messageCount": len(obj.get("messages") or []),
                    "lastTps": float(lu.get("tps") or 0.0),
                    "lastPromptTokens": int(lu.get("promptTokens") or 0),
                    "isLocal": True,
                }
                cache_updates[path_str] = (mtime_ns, size, item)
                item = dict(item)
            if not item.get("model"):
                item["model"] = default_model
            if q and q not in item["title"].lower() and q not in item["model"].lower():
                continue
            out.append(item)

        with self._store_lock:
            if cache_updates:
                self._list_meta_cache.update(cache_updates)
            for stale in [k for k in self._list_meta_cache if k not in live_paths]:
                self._list_meta_cache.pop(stale, None)
        return out

    def build_config_options(self, session_id: str | None = None) -> list[dict[str, Any]]:
        """Build ACP-compatible configOptions dropdowns (Model + Thinking Level + Agent Mode) for local rooms."""
        st = self.get_cached_status()
        sess = self.get_session(session_id) if session_id else None
        cur_model = (sess or {}).get("model") or st.get("activeModel") or self._config.get("model") or "local-model"
        cur_thought = str((sess or {}).get("thoughtLevel") or self._config.get("thoughtLevel") or "default")
        if cur_thought not in VALID_THOUGHT_LEVELS:
            cur_thought = "default"
        cur_mode = str((sess or {}).get("agentMode") or self._config.get("agentMode") or "agent_auto")
        if cur_mode not in VALID_AGENT_MODES:
            cur_mode = "agent_auto"
        model_ids = [m["id"] for m in (st.get("models") or []) if m.get("id")]
        if cur_model not in model_ids:
            model_ids.insert(0, cur_model)
        return [
            {
                "id": "model",
                "name": "Local Model",
                "type": "select",
                "currentValue": cur_model,
                "options": [{"value": mid, "name": f"🏠 {mid} (0額度)"} for mid in model_ids],
            },
            {
                "id": "thought_level",
                "name": "Thinking",
                "type": "select",
                "currentValue": cur_thought,
                "options": [{"value": v, "name": lbl} for v, lbl in LOCAL_THOUGHT_LEVELS],
            },
            {
                "id": "local_mode",
                "name": "Local Agent",
                "type": "select",
                "currentValue": cur_mode,
                "options": [{"value": v, "name": lbl} for v, lbl in LOCAL_AGENT_MODES],
            },
        ]

    def get_history(self, session_id: str, before: int | None = None, limit: int = 40) -> dict[str, Any]:
        sess = self.get_session(session_id)
        if sess is None:
            return {"ok": True, "sessionId": session_id, "items": [], "hasMore": False, "nextBefore": 0}
        msgs = list(sess.get("messages") or [])
        total = len(msgs)
        end = total if before is None else max(0, min(total, before))
        start = max(0, end - max(1, min(100, limit)))
        slice_msgs = msgs[start:end]
        items: list[dict[str, Any]] = []
        for m in slice_msgs:
            role = "user" if m.get("role") == "user" else "ai"
            imgs = []
            for idx, im in enumerate(m.get("images") or [], start=1):
                fname = im.get("file") or ""
                if fname:
                    imgs.append(
                        {
                            "id": idx,
                            "mimeType": im.get("mimeType") or "image/png",
                            "url": f"/api/local/media?sessionId={session_id}&file={fname}",
                        }
                    )
            model_lbl = ""
            if role == "ai":
                base_m = str(m.get("model") or sess.get("model") or "Strata")
                tps = m.get("tps")
                th_tag = m.get("thoughtLevel")
                th_lbl = f" · 🧠 {th_tag}" if th_tag and th_tag != "default" else ""
                model_lbl = f"🏠 {base_m} · 0額度{th_lbl}" + (f" · ⚡ {tps} t/s" if tps else "")
            if m.get("role") == "divider":
                items.append(
                    {
                        "role": "divider",
                        "text": str(m.get("text") or "🗜️ 已壓縮上下文"),
                        "compactSummary": str(m.get("compactSummary") or ""),
                        "compactStats": m.get("compactStats") or None,
                        "createdAt": m.get("createdAt") or "",
                    }
                )
                continue
            item_obj: dict[str, Any] = {
                "role": role,
                "text": str(m.get("text") or ""),
                "thoughts": [str(m["thought"])] if m.get("thought") else [],
                "tools": list(m.get("tools") or []),
                "images": imgs,
                "model": model_lbl,
                "createdAt": m.get("createdAt") or "",
            }
            if role == "ai" and isinstance(m.get("elapsedSec"), (int, float)) and float(m["elapsedSec"]) > 0:
                item_obj["elapsedSec"] = round(float(m["elapsedSec"]), 2)
            if isinstance(m.get("segments"), list) and m["segments"]:
                item_obj["segments"] = m["segments"]
            if isinstance(m.get("sources"), list) and m["sources"]:
                item_obj["sources"] = m["sources"]
            elif role == "ai" and m.get("tools"):
                # Backfill verified web sources for earlier local turns on the fly
                backfill_map: dict[str, dict[str, Any]] = {}
                for t in m.get("tools") or []:
                    if not isinstance(t, dict):
                        continue
                    t_title = str(t.get("title") or "").replace("🏠", "").strip()
                    if t_title in ("web_search", "fetch_url", "cdp_read_page"):
                        collect_web_sources_from_tool(
                            backfill_map,
                            t_title,
                            t.get("rawInput") if isinstance(t.get("rawInput"), dict) else {},
                            str(t.get("rawOutput") or ""),
                            ok_tool=(t.get("status") != "failed"),
                        )
                bf_list = finalize_web_sources(backfill_map, limit=16)
                if bf_list:
                    item_obj["sources"] = bf_list
            if isinstance(m.get("guardrails"), list) and m["guardrails"]:
                item_obj["guardrails"] = m["guardrails"]
            items.append(item_obj)
        return {
            "ok": True,
            "sessionId": session_id,
            "total": total,
            "hasMore": start > 0,
            "nextBefore": start,
            "items": items,
            "todos": list(sess.get("todos") or []),
            "goal": sess.get("goal") if isinstance(sess.get("goal"), dict) else None,
            "canvases": list(sess.get("canvases") or []),
            "researchFiles": list(sess.get("researchFiles") or []),
            "isLocal": True,
        }

    def resolve_media_path(self, session_id: str, filename: str) -> Path:
        clean = Path(filename or "").name
        if not clean or not is_local_session_id(session_id):
            raise ValueError("Invalid media path")
        base = (self.chats_dir / f"{session_id}_media").resolve()
        target = (base / clean).resolve()
        if base not in target.parents or not target.is_file():
            raise FileNotFoundError("Media not found")
        return target

    @staticmethod
    def _window_limits(max_ctx: int = 0, model_name: str = "") -> tuple[int, int]:
        ml = (model_name or "").lower()
        if max_ctx >= 500_000 or "qwen4" in ml:
            return 240, 60
        return LOCAL_WINDOW_HARD_MAX, LOCAL_WINDOW_STRIDE

    @classmethod
    def _select_window_history(
        cls,
        sess: dict[str, Any],
        *,
        max_ctx: int = 0,
        model_name: str = "",
    ) -> tuple[list[dict[str, Any]], int, int, int]:
        """Single source of truth for Strata's AGY-style lossless prefix-immutable history slice.

        Returns (window_history, total_chat_count, after_anchor_count, dropped_uncompacted).
        Never drops messages by turn count; relies solely on 80% capacity auto-compact or manual /compact
        so Prefix KV-Cache stays 100% intact and no conversation turns are silently discarded.
        """
        raw_all = list(sess.get("messages") or [])
        all_chat_count = sum(1 for m in raw_all if m.get("role") in ("user", "assistant"))
        anchor = int(sess.get("compactAnchor") or 0)
        if anchor < 0 or anchor > len(raw_all):
            anchor = 0
        after_anchor = [m for m in raw_all[anchor:] if m.get("role") in ("user", "assistant")]
        n_after = len(after_anchor)
        return after_anchor, all_chat_count, n_after, 0

    def _build_system_parts(
        self,
        sess: dict[str, Any],
        *,
        agent_mode: str = "agent_auto",
        cwd: str = "",
        inject_memory: bool = True,
        log_errors: bool = False,
    ) -> tuple[list[str], str]:
        """Single source of truth for Strata's system message parts vs compact memory capsule block."""
        with self._cfg_lock:
            sys_prompt = str(self._config.get("systemPrompt") or "").strip()

        sys_parts: list[str] = []
        if sys_prompt:
            sys_parts.append(sys_prompt)
        tone_anchor = (
            "[風格] 一律使用台灣繁體中文，自然簡短像熟人聊天；勿用 AI 套話（接住／我認／已上工／公關排比／雞湯收尾），閒聊勿亂套標題或表格。"
        )
        if agent_mode in ("agent_auto", "agent_readonly"):
            use_cwd = cwd or sess.get("cwd") or self._default_cwd
            mode_tag = "完整模式" if agent_mode == "agent_auto" else "唯讀模式（不可改寫專案檔或跑指令）"
            sys_parts.append(
                f"[本機 Agent｜{mode_tag}] cwd: {use_cwd}\n"
                f"規則：\n"
                f"1. 實打實呼叫工具，嚴禁偽造搜尋或工具結果；引用具體數字／職稱／細節前須先 `fetch_url` 或 `cdp_read_page` 讀原文，讀不到就明說。\n"
                f"2. 深度研究流程：先跑 1～2 次廣域 `web_search` 摸底（禁憑舊記憶鎖定名單）→ 題目寬泛且未給明確範圍／預算時用 `ask_question` 釐清並暫停 → 開工後用 `goal_manage`＋平行 `ask_subagent`＋`present_canvas` 交付 → 交卷前跨來源對帳、補查缺口，再 `goal_manage(action='complete')`。閒聊勿亂開 `goal_manage`/`ask_question`。\n"
                f"3. 長期記憶索引若列有相關筆記（`agy_webui/data/memory/notes/*.md`），直接 `read_file` 按需展開。\n"
                f"{tone_anchor}"
            )
        else:
            sys_parts.append(tone_anchor)

        if inject_memory:
            # Freeze memory + persona snapshot per session epoch so background MEMORY.md / persona mood updates
            # never mutate messages[0] mid-session and break Strata Prefix KV-Cache (refreshed on /compact).
            frozen_mem = sess.get("frozenMemoryBlock")
            if isinstance(frozen_mem, str):
                if frozen_mem:
                    sys_parts.append(frozen_mem)
            else:
                mem_chunks: list[str] = []
                if self._memory is not None:
                    try:
                        mem_txt = self._memory.build_core_memory_prompt(max_chars=3200)
                        if mem_txt:
                            mem_chunks.append(mem_txt)
                    except Exception as exc:
                        if log_errors:
                            self._broadcast("acp_log", {"stream": "local", "line": f"[warn] 注入核心記憶失敗：{exc}"})
                if self._personas is not None:
                    try:
                        # Pass "local:strata" so we inject ONLY Master's user profile + Strata's own persona
                        up = self._personas.build_persona_injection("local:strata")
                        if up:
                            mem_chunks.append(up)
                    except Exception as exc:
                        if log_errors:
                            self._broadcast("acp_log", {"stream": "local", "line": f"[warn] 注入使用者畫像失敗：{exc}"})
                joined_mem = "\n\n".join(mem_chunks)
                sess["frozenMemoryBlock"] = joined_mem
                if joined_mem:
                    sys_parts.append(joined_mem)

        compact_summary = str(sess.get("compactSummary") or "").strip()
        capsule_block = ""
        if compact_summary:
            # Stable prefix right inside system message -> maximizes llama.cpp KV-cache hit rate!
            sess_id_hint = str(sess.get("sessionId") or "").strip()
            trace_hint = (
                f"（若對膠囊中某個數字／細節的來源存疑，可直接查閱本對話完整原始紀錄檔 `agy_webui/data/local_chats/{sess_id_hint}.json` 溯源，無須猜測）"
                if sess_id_hint
                else ""
            )
            capsule_block = (
                "[前情提要：已完成無損上下文壓縮的記憶膠囊]\n"
                f"以下是本對話較早輪次的濃縮記憶，請自然延續其中的事實、來源出處、檔案路徑、約束與互動口吻，切勿遺忘{trace_hint}：\n\n"
                + compact_summary
            )
        return sys_parts, capsule_block

    def _compute_context_breakdown(self, sess: dict[str, Any], reported_prompt_tok: int, output_tok: int) -> dict[str, Any]:
        """Compute exact per-layer token breakdown aligned 1:1 with _build_openai_messages."""
        with self._cfg_lock:
            default_mode = str(self._config.get("agentMode") or "agent_auto")

        agent_mode = str(sess.get("agentMode") or default_mode)
        if agent_mode not in VALID_AGENT_MODES:
            agent_mode = "agent_auto"
        inject_mem = bool(sess.get("lastInjectMemory", True))

        # 1 & 2. Exact system prompt + memory/persona + Compact Memory Capsule (same builder as actual send!)
        sys_parts, capsule_block = self._build_system_parts(
            sess,
            agent_mode=agent_mode,
            cwd=str(sess.get("cwd") or self._default_cwd),
            inject_memory=inject_mem,
            log_errors=False,
        )
        sys_est = self._estimate_tokens("\n\n".join(sys_parts)) if sys_parts else 0
        capsule_est = self._estimate_tokens(capsule_block) if capsule_block else 0

        # 3. Tools JSON Schema
        tools_schema: list[dict[str, Any]] = []
        if agent_mode == "agent_auto":
            tools_schema = LOCAL_AGENT_TOOLS_READONLY + LOCAL_AGENT_TOOLS_WRITE
        elif agent_mode == "agent_readonly":
            tools_schema = list(LOCAL_AGENT_TOOLS_READONLY)
        tools_est = self._estimate_tokens(json.dumps(tools_schema, ensure_ascii=False)) if tools_schema else 0

        # 4 & 5. Exact same block-aligned history slice as _build_openai_messages!
        with self._cfg_lock:
            max_ctx_now = int(self._config.get("maxContext") or 262144)
            model_now = str(sess.get("model") or self._config.get("model") or "")
        hard_max, stride = self._window_limits(max_ctx_now, model_now)
        history, total_chat_count, after_anchor_count, dropped_uncompacted = self._select_window_history(
            sess, max_ctx=max_ctx_now, model_name=model_now
        )
        n_hist = len(history)
        all_chat = [m for m in (sess.get("messages") or []) if m.get("role") in ("user", "assistant")]

        dialogue_est = 0
        tool_io_est = 0
        raw_untrimmed_est = 0

        # Estimate raw full-history cost if we hadn't compacted or trimmed tool payloads
        for m in all_chat:
            raw_untrimmed_est += self._estimate_tokens(str(m.get("text") or ""))
            for tc in m.get("tools") or []:
                raw_untrimmed_est += self._estimate_tokens(str(tc.get("rawInput") or ""))
                raw_untrimmed_est += self._estimate_tokens(str(tc.get("rawOutput") or ""))
            raw_untrimmed_est += len(m.get("images") or []) * 700

        for idx, m in enumerate(history):
            if m.get("role") == "assistant":
                txt = str(m.get("text") or "")
                dialogue_est += self._estimate_tokens(txt)
                if m.get("tools"):
                    for tc in (m.get("tools") or [])[:24]:
                        tout = " | ".join(ln.strip() for ln in str(tc.get("rawOutput") or "").splitlines() if ln.strip())[:420]
                        tool_io_est += self._estimate_tokens(tout) + 45
            else:
                dialogue_est += self._estimate_tokens(str(m.get("text") or "")) + 8
                if m.get("images"):
                    tool_io_est += len(m.get("images") or []) * 700

        # Reconcile proportionally with llama.cpp real prompt_tokens (tokenizer delta vs heuristic)
        # Skip scaling right after /compact (compactedPending) because no real post-compact LLM call has run yet.
        compacted_pending = bool((sess.get("lastUsage") or {}).get("compactedPending"))
        est_sum = sys_est + capsule_est + tools_est + dialogue_est + tool_io_est
        if reported_prompt_tok > 0 and est_sum > 0 and not compacted_pending:
            static_est = sys_est + capsule_est + tools_est
            dyn_est = dialogue_est + tool_io_est
            if reported_prompt_tok >= static_est:
                # Keep static prefix estimates (system / capsule / tool JSON schemas) uninflated;
                # reconcile surplus or delta against dynamic conversation & tool-I/O payloads.
                rem = reported_prompt_tok - static_est
                if dyn_est > 0:
                    last_ai = next((m for m in reversed(history) if m.get("role") == "assistant"), None)
                    if rem > dyn_est and last_ai and (last_ai.get("tools") or []):
                        tool_io_est += rem - dyn_est
                    else:
                        d_scale = rem / dyn_est
                        tool_io_est = int(round(tool_io_est * d_scale))
                        dialogue_est = max(0, rem - tool_io_est)
                else:
                    dialogue_est = rem
            else:
                scale = reported_prompt_tok / est_sum
                sys_est = int(round(sys_est * scale))
                capsule_est = int(round(capsule_est * scale))
                tools_est = int(round(tools_est * scale))
                tool_io_est = int(round(tool_io_est * scale))
                dialogue_est = max(0, reported_prompt_tok - (sys_est + capsule_est + tools_est + tool_io_est))

        active_content_est = capsule_est + dialogue_est + tool_io_est
        saved_est = max(0, raw_untrimmed_est - active_content_est)

        segs: list[dict[str, Any]] = [
            {"key": "system", "label": "系統與人設", "tokens": sys_est, "color": "#94a3b8"},
        ]
        if capsule_est > 0:
            segs.append({"key": "capsule", "label": "記憶膠囊", "tokens": capsule_est, "color": "#2dd4bf"})
        if tools_est > 0:
            segs.append({"key": "tools", "label": f"工具定義 ({len(tools_schema)}支)", "tokens": tools_est, "color": "#a78bfa"})
        segs.append({"key": "messages", "label": "乾淨對話消息", "tokens": dialogue_est, "color": "#38bdf8"})
        if tool_io_est > 0:
            segs.append({"key": "tool_io", "label": "近期工具與附圖", "tokens": tool_io_est, "color": "#f59e0b"})
        if output_tok > 0:
            segs.append({"key": "output", "label": "本輪輸出", "tokens": output_tok, "color": "#34d399"})

        return {
            "exact": True,
            "segments": segs,
            "windowMsgs": n_hist,
            "totalMsgs": total_chat_count,
            "afterAnchorMsgs": after_anchor_count,
            "droppedUncompacted": dropped_uncompacted,
            "windowHardMax": hard_max,
            "windowStride": stride,
            "savedByWindow": saved_est,
            "hasCapsule": bool(capsule_block),
            "toolCount": len(tools_schema),
            "note": f"AGY 同款無損快取視窗（不按輪數偷丟記憶 · 空間達 {int(LOCAL_AUTO_COMPACT_RATIO * 100)}% 自動整理或隨時 /compact）",
        }

    def get_context(self, session_id: str) -> dict[str, Any]:
        sess = self.get_session(session_id)
        with self._cfg_lock:
            max_win = int(self._config.get("maxContext") or 262144)
            default_m = str(self._config.get("model") or "Strata")
        if sess is None:
            return {
                "ok": True,
                "sessionId": session_id,
                "available": False,
                "isLocal": True,
                "maxWindow": max_win,
                "model": default_m,
            }
        lu = sess.get("lastUsage") or {}
        prompt_tok = int(lu.get("promptTokens") or 0)
        comp_tok = int(lu.get("completionTokens") or 0)
        cached_tok = int(lu.get("cachedTokens") or 0)
        total_tok = prompt_tok + comp_tok
        used_pct = round((total_tok / max(1, max_win)) * 100.0, 1) if total_tok else 0.0
        cache_hit_pct = round((cached_tok / max(1, prompt_tok)) * 100.0, 1) if (prompt_tok > 0 and cached_tok > 0) else 0.0
        breakdown = self._compute_context_breakdown(sess, prompt_tok, comp_tok)
        # When freshly compacted (no real LLM call yet), report exact estimated breakdown sum instead of stale pre-call value
        post_est = int(lu.get("postCompactEstTokens") or 0)
        if lu.get("compactedPending") and breakdown.get("segments"):
            est_total = sum(int(s.get("tokens") or 0) for s in breakdown["segments"])
            if est_total > 0:
                total_tok = est_total
                post_est = est_total
                used_pct = round((total_tok / max(1, max_win)) * 100.0, 1)
        return {
            "ok": True,
            "sessionId": session_id,
            "available": total_tok > 0 or bool(lu.get("compactedPending")),
            "isLocal": True,
            "model": f"🏠 {sess.get('model') or default_m}",
            "totalContextTokens": total_tok,
            "maxWindow": max_win,
            "usedPct": used_pct,
            "inputTokens": prompt_tok,
            "cacheReadTokens": cached_tok,
            "outputTokens": comp_tok,
            "cacheHitPct": cache_hit_pct,
            "localTps": float(lu.get("tps") or 0.0),
            "compactedPending": bool(lu.get("compactedPending")),
            "postCompactEstTokens": post_est,
            "breakdown": breakdown,
        }

    def get_busy_sessions(self) -> list[str]:
        with self._turn_lock:
            return sorted(self._busy_sessions)

    def get_active_bg_calls(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._turn_lock:
            out: list[dict[str, Any]] = []
            for item in self._active_bg_calls.values():
                started = float(item.get("startedAt") or now)
                out.append({
                    "id": item.get("id", ""),
                    "label": item.get("label", "🏠 本地模型 背景推論"),
                    "model": item.get("model", ""),
                    "elapsedSec": max(0, int(round(now - started))),
                })
            return out

    def is_busy(self, session_id: str) -> bool:
        with self._turn_lock:
            return session_id in self._busy_sessions

    def get_live_turn_snapshot(self, session_id: str) -> dict[str, Any] | None:
        with self._turn_lock:
            lt = self._live_turns.get(session_id)
            if not lt:
                return None
            return {
                "userBlocks": list(lt.get("userBlocks") or []),
                "text": str(lt.get("text") or ""),
                "thoughts": str(lt.get("thoughts") or ""),
                "tools": list((lt.get("tools") or {}).values()),
                "timeline": list(lt.get("timeline") or []),
            }

    def cancel_turn(self, session_id: str) -> None:
        with self._turn_lock:
            ev = self._cancel_events.get(session_id)
            if ev:
                ev.set()

    def _inline_uploaded_text_files(self, text: str) -> str:
        """For local models (no read_file tool), safely inline small uploaded text/code files."""
        extras: list[str] = []
        seen: set[str] = set()
        for m in UPLOAD_LINK_RE.finditer(text or ""):
            raw_p = m.group(1)
            if raw_p in seen:
                continue
            seen.add(raw_p)
            try:
                p = Path(raw_p).resolve()
                if self.uploads_dir not in p.parents or not p.is_file():
                    continue
                if p.suffix.lower() not in TEXT_ATTACH_EXTS:
                    continue
                raw_bytes = p.read_bytes()
                if len(raw_bytes) > 48_000:
                    snippet = raw_bytes[:48_000].decode("utf-8", errors="replace") + "\n...(檔案過大，已截斷前 48KB)"
                else:
                    snippet = raw_bytes.decode("utf-8", errors="replace")
                extras.append(f"\n\n--- [附件檔案內容: {p.name}] ---\n{snippet}\n--- [附件結束] ---")
            except Exception:
                continue
        return (text or "") + "".join(extras[:3])

    def _save_turn_images(self, session_id: str, blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        saved: list[dict[str, Any]] = []
        mdir: Path | None = None
        for idx, b in enumerate(blocks):
            if b.get("type") != "image" or not b.get("data"):
                continue
            mime = str(b.get("mimeType") or "image/png")
            ext = {"image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(mime.lower(), ".png")
            if mdir is None:
                mdir = self._media_dir(session_id)
            fname = f"img_{int(time.time() * 1000)}_{idx}{ext}"
            try:
                (mdir / fname).write_bytes(base64.b64decode(b["data"], validate=False))
                saved.append({"file": fname, "mimeType": mime})
            except Exception:
                continue
        return saved

    @staticmethod
    def _sanitize_assistant_history_text(text: str) -> str:
        """Strip legacy/contaminated '[近期工具查證參考...]' fake-tool blocks so the model never mimics them."""
        raw = str(text or "")
        if "[近期工具查證參考" not in raw:
            return raw
        lines = raw.splitlines()
        cleaned: list[str] = []
        in_fake_block = False
        for ln in lines:
            st = ln.strip()
            if st.startswith("[近期工具查證參考"):
                in_fake_block = True
                continue
            if in_fake_block:
                if not st:
                    in_fake_block = False
                    continue
                if re.match(r"^-\s*(web_search|fetch_url|read_file|list_dir|search_files|write_file|edit_file|run_command)\s*\(", st):
                    continue
                if st.startswith(("網頁搜尋結果：", "網頁：", "URL：", "摘要:", "1. ", "2. ", "3. ", "4. ", "5. ", "6. ", "7. ", "8. ")):
                    continue
                in_fake_block = False
            cleaned.append(ln)
        return "\n".join(cleaned).strip()

    @staticmethod
    def _format_msg_time(iso_str: str | None) -> str:
        raw = str(iso_str or "").strip()
        if not raw:
            return ""
        # "2026-11-23T04:44:01" -> "2026-11-23 04:44"
        s = raw.replace("T", " ")
        return s[:16] if len(s) >= 16 else s

    @staticmethod
    def _format_time_gap(prev_iso: str | None, cur_iso: str | None) -> str:
        p = str(prev_iso or "").strip()[:19]
        c = str(cur_iso or "").strip()[:19]
        if not p or not c:
            return ""
        try:
            dt_p = datetime.fromisoformat(p)
            dt_c = datetime.fromisoformat(c)
            secs = int((dt_c - dt_p).total_seconds())
            if secs < 0:
                return ""
            if secs < 60:
                return f"距上條 {secs} 秒"
            mins = secs // 60
            if mins < 60:
                return f"距上條 {mins} 分鐘"
            hrs = mins // 60
            rem_m = mins % 60
            if hrs < 24:
                return f"距上條 {hrs} 小時 {rem_m} 分鐘" if rem_m else f"距上條 {hrs} 小時"
            days = hrs // 24
            rem_h = hrs % 24
            return f"距上條 {days} 天 {rem_h} 小時" if rem_h else f"距上條 {days} 天"
        except Exception:
            return ""

    @staticmethod
    def _format_transition_markers(prev_mode: str, cur_mode: str, prev_model: str, cur_model: str) -> str:
        lines: list[str] = []
        pm, cm = str(prev_mode or "").strip(), str(cur_mode or "").strip()
        if pm and cm and pm != cm:
            mode_desc = {
                "agent_auto": "完整模式（已解鎖 write_file / edit_file / run_command 等全部工具）",
                "agent_readonly": "唯讀模式（僅保留讀檔／搜尋／聯網／沙盒筆記，禁止改寫專案檔或執行指令）",
                "chat_only": "純聊天模式（已關閉所有工具）",
            }
            lines.append(f"[系統標記：權限模式已由「{mode_desc.get(pm, pm)}」切換為「{mode_desc.get(cm, cm)}」]")
        pmd, cmd = str(prev_model or "").strip(), str(cur_model or "").strip()
        if pmd and cmd and pmd.lower() != cmd.lower():
            lines.append(f"[系統標記：模型已由「{pmd}」切換為「{cmd}」，上方較早對話為前一顆模型所回覆]")
        return "\n".join(lines)

    def _build_openai_messages(
        self,
        sess: dict[str, Any],
        inject_memory: bool = False,
        current_blocks: list[dict[str, Any]] | None = None,
        *,
        agent_mode: str = "agent_auto",
        cwd: str = "",
        current_time_iso: str = "",
    ) -> list[dict[str, Any]]:
        sys_parts, capsule_block = self._build_system_parts(
            sess,
            agent_mode=agent_mode,
            cwd=cwd,
            inject_memory=inject_memory,
            log_errors=True,
        )
        all_sys = list(sys_parts)
        if capsule_block:
            all_sys.append(capsule_block)

        messages: list[dict[str, Any]] = []
        if all_sys:
            messages.append({"role": "system", "content": "\n\n".join(all_sys)})

        # Prefix-Immutable Block-Aligned Context Window (shared with _compute_context_breakdown):
        # - Never mutate/strip mid-history tool calls or images after N turns, so Strata's Prefix KV-Cache stays 95-99% hot!
        # - Beyond hard_max (240 msgs on 1M / 120 on 256K): advance in fixed stride blocks, or shrink via manual /compact.
        with self._cfg_lock:
            max_ctx_now = int(self._config.get("maxContext") or 262144)
            model_now = str(sess.get("model") or self._config.get("model") or "")
        history, _, _, _ = self._select_window_history(sess, max_ctx=max_ctx_now, model_name=model_now)
        allowed_replay_tools = (
            {"list_dir", "read_file", "search_files", "web_search", "fetch_url", "cdp_read_page", "write_research_note", "present_canvas", "ask_question", "inspect_video", "view_image", "view_pdf", "todo_write", "ask_subagent", "schedule_manage", "goal_manage", "write_file", "edit_file", "run_command"}
            if agent_mode == "agent_auto"
            else ({"list_dir", "read_file", "search_files", "web_search", "fetch_url", "cdp_read_page", "write_research_note", "ask_question", "inspect_video", "view_image", "view_pdf", "todo_write", "ask_subagent", "schedule_manage", "goal_manage"} if agent_mode == "agent_readonly" else set())
        )
        last_asst_mode = ""
        last_asst_model = ""
        prev_msg_iso = ""
        for idx, m in enumerate(history):
            role = "user" if m.get("role") == "user" else "assistant"
            if role == "assistant":
                m_mode = str(m.get("agentMode") or "").strip()
                m_model = str(m.get("model") or "").strip()
                if m_mode:
                    last_asst_mode = m_mode
                if m_model:
                    last_asst_model = m_model
                if m.get("createdAt"):
                    prev_msg_iso = str(m.get("createdAt"))
                # Claude Code / Codex Append-Only Trace Replay:
                # If this assistant turn recorded its exact native multi-step OpenAI trace (oaTrace),
                # replay it verbatim in original order so Prefix KV-Cache stays locked across turns!
                oa_trace = m.get("oaTrace")
                if isinstance(oa_trace, list) and oa_trace:
                    allowed_ids: set[str] = set()
                    replayed_any = False
                    for tr in oa_trace:
                        if not isinstance(tr, dict):
                            continue
                        tr_role = tr.get("role")
                        if tr_role == "assistant":
                            tcs = tr.get("tool_calls")
                            if isinstance(tcs, list) and tcs:
                                if not allowed_replay_tools:
                                    continue
                                kept_tcs = [
                                    tc for tc in tcs
                                    if str((tc.get("function") or {}).get("name") or "").strip() in allowed_replay_tools
                                ]
                                if not kept_tcs:
                                    continue
                                for tc in kept_tcs:
                                    if tc.get("id"):
                                        allowed_ids.add(str(tc["id"]))
                                msg_copy: dict[str, Any] = {
                                    "role": "assistant",
                                    "content": tr.get("content"),
                                    "tool_calls": kept_tcs,
                                }
                                if tr.get("reasoning_content"):
                                    msg_copy["reasoning_content"] = str(tr["reasoning_content"])[:4000]
                                messages.append(msg_copy)
                                replayed_any = True
                            else:
                                txt_c = self._sanitize_assistant_history_text(str(tr.get("content") or ""))
                                if txt_c:
                                    msg_copy = {"role": "assistant", "content": txt_c}
                                    if tr.get("reasoning_content"):
                                        msg_copy["reasoning_content"] = str(tr["reasoning_content"])[:4000]
                                    messages.append(msg_copy)
                                    replayed_any = True
                        elif tr_role == "tool":
                            tid = str(tr.get("tool_call_id") or "")
                            tname = str(tr.get("name") or "")
                            if tid and tid in allowed_ids and tname in allowed_replay_tools:
                                messages.append(
                                    {
                                        "role": "tool",
                                        "tool_call_id": tid,
                                        "name": tname,
                                        "content": str(tr.get("content") or ""),
                                    }
                                )
                                replayed_any = True
                    if replayed_any:
                        continue

                # Legacy fallback for older messages without oaTrace:
                # Always sanitize legacy/contaminated fake tool-recap headers so the model never imitates them in prose!
                raw_txt = str(m.get("text") or "")
                text = self._sanitize_assistant_history_text(raw_txt)
                # Keep native OpenAI tool_calls + tool role messages intact across the entire window so Prefix KV-Cache never breaks!
                if m.get("tools") and allowed_replay_tools:
                    replay_tcs: list[dict[str, Any]] = []
                    replay_tool_msgs: list[dict[str, Any]] = []
                    for ti, tc in enumerate((m.get("tools") or [])[:24]):
                        tname = str(tc.get("title") or "").replace("🏠 ", "").strip()
                        if tname not in allowed_replay_tools:
                            continue
                        tc_id = str(tc.get("toolCallId") or f"hist_tc_{idx}_{ti}")
                        tinp = tc.get("rawInput")
                        if isinstance(tinp, dict):
                            args_json = json.dumps(tinp, ensure_ascii=False)
                        else:
                            args_json = json.dumps({"input": str(tinp or "")}, ensure_ascii=False)
                        tout_lines = [ln.strip() for ln in str(tc.get("rawOutput") or "").splitlines() if ln.strip()]
                        compact_out = "\n".join(tout_lines[:6])[:420] or f"({tc.get('status') or 'completed'})"
                        replay_tcs.append(
                            {
                                "id": tc_id,
                                "type": "function",
                                "function": {"name": tname, "arguments": args_json},
                            }
                        )
                        replay_tool_msgs.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc_id,
                                "name": tname,
                                "content": compact_out,
                            }
                        )
                    if replay_tcs:
                        asst_tc_msg: dict[str, Any] = {"role": "assistant", "content": None, "tool_calls": replay_tcs}
                        if m.get("thought"):
                            asst_tc_msg["reasoning_content"] = str(m["thought"])[:4000]
                        messages.append(asst_tc_msg)
                        messages.extend(replay_tool_msgs)
                if text:
                    asst_txt_msg: dict[str, Any] = {"role": "assistant", "content": text}
                    if m.get("thought") and not (m.get("tools") and allowed_replay_tools):
                        asst_txt_msg["reasoning_content"] = str(m["thought"])[:4000]
                    messages.append(asst_txt_msg)
                continue

            text = self._inline_uploaded_text_files(str(m.get("text") or ""))
            cur_iso = str(m.get("createdAt") or "")
            ts_lbl = self._format_msg_time(cur_iso)
            gap_lbl = self._format_time_gap(prev_msg_iso, cur_iso)
            if cur_iso:
                prev_msg_iso = cur_iso
            # Deterministic inline transition marker (matches exact mode/model recorded on the replying assistant turn)
            next_asst = history[idx + 1] if (idx + 1 < len(history) and history[idx + 1].get("role") == "assistant") else None
            trans_lbl = ""
            if next_asst is not None:
                trans_lbl = self._format_transition_markers(
                    last_asst_mode,
                    str(next_asst.get("agentMode") or ""),
                    last_asst_model,
                    str(next_asst.get("model") or ""),
                )
            hdr = f"[{ts_lbl} · {gap_lbl}]" if (ts_lbl and gap_lbl) else (f"[{ts_lbl}]" if ts_lbl else "")
            prefix_parts = [p for p in (hdr, trans_lbl) if p]
            if prefix_parts:
                pref = "\n".join(prefix_parts)
                text = f"{pref}\n{text}" if text else pref
            imgs = m.get("images") or []
            # Keep user images stable in place across the window so Prefix KV-Cache is never invalidated mid-chat
            if imgs:
                content_parts: list[dict[str, Any]] = []
                if text:
                    content_parts.append({"type": "text", "text": text})
                for im in imgs[:6]:
                    try:
                        p = self.resolve_media_path(sess["sessionId"], im.get("file") or "")
                        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                        mime = im.get("mimeType") or "image/png"
                        content_parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
                    except Exception:
                        continue
                messages.append({"role": "user", "content": content_parts or text})
            else:
                messages.append({"role": "user", "content": text})

        # If current_blocks has direct base64 images (already appended to history? No, caller appends after or before)
        if current_blocks:
            text_parts = [str(b.get("text") or "") for b in current_blocks if b.get("type") == "text"]
            u_text = self._inline_uploaded_text_files("\n".join(text_parts).strip())
            now_cur_iso = current_time_iso or time.strftime("%Y-%m-%dT%H:%M:%S")
            cur_ts_lbl = self._format_msg_time(now_cur_iso)
            cur_gap_lbl = self._format_time_gap(prev_msg_iso, now_cur_iso)
            cur_trans_lbl = self._format_transition_markers(last_asst_mode, agent_mode, last_asst_model, model_now)
            cur_hdr = f"[{cur_ts_lbl} · {cur_gap_lbl}]" if (cur_ts_lbl and cur_gap_lbl) else (f"[{cur_ts_lbl}]" if cur_ts_lbl else "")
            cur_prefix_parts = [p for p in (cur_hdr, cur_trans_lbl) if p]
            if cur_prefix_parts:
                cur_pref = "\n".join(cur_prefix_parts)
                u_text = f"{cur_pref}\n{u_text}" if u_text else cur_pref
            # Prefix-safe active goal & todo reminder (attached only to newest user turn so prefix KV-cache stays 100% locked)
            active_goal = sess.get("goal") if isinstance(sess.get("goal"), dict) else None
            if active_goal and active_goal.get("status") in ("active", "paused", "blocked"):
                gb = format_goal_banner(active_goal, compact=True)
                u_text = f"{gb}\n\n{u_text}" if u_text else gb
            active_todos = [t for t in (sess.get("todos") or []) if isinstance(t, dict) and t.get("status") in ("pending", "in_progress")]
            if active_todos:
                u_text = f"{format_todo_board(sess.get('todos') or [], compact=True)}\n\n{u_text}" if u_text else format_todo_board(sess.get("todos") or [], compact=True)
            img_blocks = [b for b in current_blocks if b.get("type") == "image" and b.get("data")]
            if img_blocks:
                content_parts = []
                if u_text:
                    content_parts.append({"type": "text", "text": u_text})
                for ib in img_blocks[:6]:
                    mime = str(ib.get("mimeType") or "image/png")
                    content_parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{ib['data']}"}})
                messages.append({"role": "user", "content": content_parts})
            else:
                messages.append({"role": "user", "content": u_text})

        return messages

    def list_queue(self, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._turn_lock:
            if session_id:
                items = list(self._queues.get(session_id) or [])
            else:
                items = [it for lst in self._queues.values() for it in lst]
        return [
            {
                "id": it["id"],
                "mode": it["mode"],
                "sessionId": it["sessionId"],
                "preview": it["preview"],
                "imageCount": it["imageCount"],
            }
            for it in items
        ]

    def remove_queued_item(self, item_id: str) -> tuple[bool, list[dict[str, Any]], str]:
        with self._turn_lock:
            for sid, lst in list(self._queues.items()):
                before = len(lst)
                new_lst = [x for x in lst if x["id"] != item_id]
                if len(new_lst) != before:
                    if new_lst:
                        self._queues[sid] = new_lst
                    else:
                        self._queues.pop(sid, None)
                    snap = [
                        {k: x[k] for k in ("id", "mode", "sessionId", "preview", "imageCount")}
                        for x in new_lst
                    ]
                    self._broadcast("queue_update", {"sessionId": sid, "queue": snap})
                    return True, snap, sid
        return False, [], ""

    def submit_prompt(
        self,
        session_id: str,
        blocks: list[dict[str, Any]],
        *,
        inject_memory: bool = False,
        cwd: str = "",
        turn_token: str = "",
        force_agent_mode: str = "",
    ) -> dict[str, Any]:
        sess = self.get_session(session_id)
        if sess is None:
            raise FileNotFoundError(f"找不到本地對話：{session_id}")

        text_parts = [str(b.get("text") or "") for b in blocks if b.get("type") == "text"]
        img_count = sum(1 for b in blocks if b.get("type") == "image")
        preview = (" ".join(text_parts).strip() or f"[圖片 x{img_count}]")[:160]
        use_cwd = (cwd or "").strip() or str(sess.get("cwd") or self._default_cwd)
        forced_mode = force_agent_mode if force_agent_mode in VALID_AGENT_MODES else ""

        with self._turn_lock:
            if session_id in self._busy_sessions:
                self._queue_seq += 1
                item = {
                    "id": f"locq_{self._queue_seq}",
                    "mode": "queue",
                    "sessionId": session_id,
                    "prompt": list(blocks),
                    "injectMemory": inject_memory,
                    "cwd": use_cwd,
                    "turnToken": str(turn_token or ""),
                    "forceAgentMode": forced_mode,
                    "preview": preview,
                    "imageCount": img_count,
                }
                self._queues.setdefault(session_id, []).append(item)
                snap = [
                    {k: x[k] for k in ("id", "mode", "sessionId", "preview", "imageCount")}
                    for x in self._queues[session_id]
                ]
                self._broadcast("queue_update", {"sessionId": session_id, "queue": snap})
                return {
                    "status": "queued",
                    "sessionId": session_id,
                    "isLocal": True,
                    "item": {k: item[k] for k in ("id", "mode", "sessionId", "preview", "imageCount")},
                    "queue": snap,
                }
            self._busy_sessions.add(session_id)
            cancel_ev = threading.Event()
            self._cancel_events[session_id] = cancel_ev
            self._live_turns[session_id] = {
                "userBlocks": list(blocks),
                "text": "",
                "thoughts": "",
                "tools": {},
                "timeline": [],
            }

        if self._pool_changed_fn:
            self._pool_changed_fn()

        threading.Thread(
            target=self._run_stream_turn,
            args=(session_id, blocks, inject_memory, cancel_ev, use_cwd, str(turn_token or ""), forced_mode),
            daemon=True,
        ).start()
        return {"status": "dispatched", "sessionId": session_id, "isLocal": True}

    def _append_live_timeline(self, session_id: str, kind: str, *, text: str = "", tool: dict[str, Any] | None = None) -> None:
        now_ms = int(time.time() * 1000)
        with self._turn_lock:
            lt = self._live_turns.get(session_id)
            if not lt:
                return
            tl: list[dict[str, Any]] = lt.setdefault("timeline", [])
            # Finalize previous open thought segment when transitioning to text/tool
            if kind != "thought" and tl and tl[-1].get("kind") == "thought" and not tl[-1].get("endedAt"):
                sa = int(tl[-1].get("startedAt") or now_ms)
                tl[-1]["endedAt"] = now_ms
                tl[-1]["durationMs"] = max(0, now_ms - sa)
            if kind in ("thought", "text"):
                if not text:
                    return
                if kind == "thought":
                    lt["thoughts"] = str(lt.get("thoughts") or "") + text
                else:
                    lt["text"] = str(lt.get("text") or "") + text
                if tl and tl[-1].get("kind") == kind:
                    tl[-1]["text"] += text
                    if kind == "thought":
                        sa = int(tl[-1].get("startedAt") or now_ms)
                        tl[-1]["durationMs"] = max(0, now_ms - sa)
                else:
                    seg_obj: dict[str, Any] = {"kind": kind, "text": text}
                    if kind == "thought":
                        seg_obj["startedAt"] = now_ms
                        seg_obj["durationMs"] = 0
                    tl.append(seg_obj)
            elif kind == "tool" and tool is not None:
                tid = str(tool.get("toolCallId") or "")
                lt.setdefault("tools", {})[tid] = dict(tool)
                for seg in tl:
                    if seg.get("kind") == "tool" and (seg.get("tool") or {}).get("toolCallId") == tid:
                        seg["tool"] = dict(tool)
                        return
                tl.append({"kind": "tool", "tool": dict(tool)})

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        if not text:
            return 0
        # Blended CJK (~1.3 char/tok) + ASCII (~3.6 char/tok) estimator
        cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
        other = len(text) - cjk
        return max(1, int(cjk * 0.8 + other / 3.5))

    def _run_compact_turn(
        self,
        session_id: str,
        focus: str,
        cancel_ev: threading.Event,
        *,
        silent_auto: bool = False,
    ) -> None:
        """Zero-quota prefix-immutable compaction tailored for Strata (compresses older turns while keeping newest tail verbatim with full tool trace)."""
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
        try:
            with self._store_lock:
                sess = self._read_session_locked(session_id)
                if sess is None:
                    if not silent_auto:
                        self._broadcast("prompt_error", {"sessionId": session_id, "error": "找不到本地對話", "isLocal": True})
                    return
                all_msgs = list(sess.get("messages") or [])
                prev_anchor = int(sess.get("compactAnchor") or 0)
                if prev_anchor < 0 or prev_anchor > len(all_msgs):
                    prev_anchor = 0
                prev_summary = str(sess.get("compactSummary") or "").strip()
                use_model = str(sess.get("model") or self._config.get("model") or "local-model")
                lu = dict(sess.get("lastUsage") or {})

            # Find real chat indices (excluding divider markers) since prev_anchor
            active_indices = [
                i for i in range(prev_anchor, len(all_msgs))
                if all_msgs[i].get("role") in ("user", "assistant")
            ]
            if len(active_indices) < 2:
                if not silent_auto:
                    msg = "目前可壓縮的對話輪次還太少（至少需要 1 輪以上對話），暫時不需要壓縮喔～"
                    self._broadcast(
                        "session_update",
                        {"sessionId": session_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": msg}}},
                    )
                    self._broadcast("prompt_done", {"sessionId": session_id, "interrupted": False, "isLocal": True})
                return

            # 3-Tier Retention Rule (1 輪 = user + assistant = 2 messages):
            # - Long chat (>= 14 uncompacted msgs / 7+ turns): keep newest 6 turns (12 msgs: 3 hot + 3 warm pure prose)
            # - Medium chat (8..13 msgs / 4..6 turns): keep newest 3 turns (6 msgs)
            # - Short chat (4..7 msgs / 2..3 turns): keep newest 1 turn (2 msgs)
            # - Very short chat (2..3 msgs): keep 0
            if len(active_indices) >= 14:
                keep_tail = 12
            elif len(active_indices) >= 8:
                keep_tail = 6
            elif len(active_indices) >= 4 and not silent_auto:
                keep_tail = 2
            elif not silent_auto:
                keep_tail = 0
            else:
                return
            compress_indices = active_indices[: len(active_indices) - keep_tail] if keep_tail > 0 else active_indices
            new_anchor = active_indices[len(active_indices) - keep_tail] if keep_tail > 0 else len(all_msgs)

            # Build compact digest: clean natural dialogue + concise tool progress breadcrumbs (no raw base64/huge outputs)
            transcript_chunks: list[str] = []
            if prev_summary:
                transcript_chunks.append(f"=== [既有前情壓縮記憶（請合併保留未過時的核心事實與人設；若下方較新對話已更新或推翻舊說法，務必以最新事實覆蓋並移除過時項目）] ===\n{prev_summary}\n")
            transcript_chunks.append("=== [本次要壓縮的較早對話（含關鍵工具進度摘要）] ===")
            for idx in compress_indices:
                m = all_msgs[idx]
                role_lbl = "Master" if m.get("role") == "user" else "Strata"
                ts_lbl = self._format_msg_time(m.get("createdAt"))
                header_lbl = f"[{role_lbl} · {ts_lbl}]" if ts_lbl else f"[{role_lbl}]"
                txt = str(m.get("finalText") or m.get("text") or "").strip() if role_lbl == "Strata" else str(m.get("text") or "").strip()
                parts: list[str] = []
                imgs = m.get("images") or []
                if imgs:
                    parts.append(f"[附圖 x{len(imgs)}]")
                if role_lbl == "Strata":
                    m_tools = m.get("tools") or []
                    if m_tools:
                        tool_briefs: list[str] = []
                        for t in m_tools[:10]:
                            t_title = str(t.get("title") or "").strip()
                            t_raw = t.get("rawInput") or {}
                            if isinstance(t_raw, dict):
                                t_path = str(t_raw.get("path") or t_raw.get("url") or "").strip()
                                sp = t_raw.get("start_page")
                                ep = t_raw.get("end_page")
                                if t_path and sp is not None:
                                    t_brief = f"{t_title}({os.path.basename(t_path)} p{sp}-{ep})"
                                elif t_path:
                                    t_brief = f"{t_title}({os.path.basename(t_path)})"
                                else:
                                    t_brief = t_title
                            else:
                                t_brief = t_title
                            if t_brief:
                                tool_briefs.append(t_brief)
                        if len(m_tools) > 10:
                            tool_briefs.append(f"…共 {len(m_tools)} 次工具")
                        if tool_briefs:
                            parts.append("[本輪工具: " + ", ".join(tool_briefs) + "]")
                if txt:
                    parts.append(txt[:4000] + ("…(略)" if len(txt) > 4000 else ""))
                transcript_chunks.append(f"{header_lbl}: " + "\n".join(parts))

            digest_text = "\n\n".join(transcript_chunks)
            if len(digest_text) > 65_000:
                digest_text = digest_text[:20_000] + "\n\n...(中間較舊細節已折疊)...\n\n" + digest_text[-42_000:]

            focus_line = f"\n- **使用者特別指定必須保留的重點**：{focus.strip()}\n" if focus.strip() else ""
            compact_prompt = (
                "你是「Strata 本地上下文無損交接壓縮引擎」。請將下方既有記憶與較早對話濃縮成一份高密度、有溫度、繁體中文的「記憶膠囊」，"
                "讓接下來接續對話的 Strata 在縮減舊歷史、維持前綴快取與滿速生成的同時，"
                "**完全不會失憶、不會重複已完成的步驟，也不會遺失原本的互動溫度與口吻**。\n"
                f"{focus_line}\n"
                "### 壓縮紀律（務必遵守）\n"
                "1. **新蓋舊、汰過時**：若較新對話已更新、修正或推翻既有記憶裡的舊結論、舊數值、舊工具限制或舊進度，**務必以最新事實直接覆蓋並刪除過時說法**，切勿新舊並陳造成誤導。\n"
                "2. **進度精準不重做**：進行中的多步驟任務（如分批讀檔、閱讀 PDF、除錯、修改程式碼）必須明確記錄「已完成到哪裡／確切檔案與頁碼範圍／剩餘待辦」，避免後續從頭重做。\n"
                "3. **嚴禁腦補**：所有檔案路徑、數據、結論必須來自下方紀錄，勿憑空推測或補完。\n\n"
                "請嚴格依照以下 7 個欄位輸出（精簡高密度，總長 500–1000 字以內；只保留關鍵事實、確切路徑／進度與互動溫度，不要貼冗長工具原始 JSON）：\n"
                "### 🎯 1. 對話主軸與目前目標\n"
                "### ✅ 2. 已完成事項與關鍵結論\n"
                "### 📁 3. 真實檔案路徑 / 重要數值與出處（原樣保留，勿編造；關鍵數字／日期／地點／結論後請括號保留極短來源，例如 `(使用者截圖)`、`(實測輸出)`、`(網頁查詢)`，以防後續誤以為是幻覺；已過時的舊數值請淘汰）\n"
                "### 🔧 4. 目前系統狀態與進度（寫明目前實際進度、已讀／已改範圍與剩餘項目）\n"
                "### 🐾 5. 互動人設、稱呼、口吻與專屬梗（最高優先級！保留活人感與AI 助手溫度）\n"
                "### ⚠️ 6. 使用者明確指示的規則／偏好／禁忌\n"
                "### 🔜 7. 尚未結束的線索與下一步\n\n"
                f"{digest_text}"
            )

            mode_tag = "自動滾動壓縮" if silent_auto else "手動壓縮"
            self._broadcast(
                "acp_log",
                {"stream": "local", "line": f"🗜️ Strata {mode_tag}中（濃縮 {len(compress_indices)} 則較早對話，完整保留最近 {keep_tail} 則原文與工具脈絡）…"},
            )
            if not silent_auto:
                self._broadcast(
                    "session_update",
                    {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": f"正在以零 Google 額度濃縮 {len(compress_indices)} 則較早對話，並完整保留最近 {keep_tail} 則原文與工具脈絡（前綴不變快取窗口）…"},
                        },
                    },
                )

            with self._cfg_lock:
                v1_url, _ = _normalize_urls(self._config["baseUrl"])

            is_qwen4 = "qwen4" in use_model.lower()
            payload = {
                "model": use_model,
                "messages": [
                    {"role": "system", "content": "你是精準且重視語氣溫度的繁體中文記憶壓縮器，只輸出結構化記憶膠囊，不加開場白或結尾客套。"},
                    {"role": "user", "content": compact_prompt},
                ],
                "reasoning_effort": "low",
                "max_tokens": 8192,
                "stream": False,
            }
            if is_qwen4:
                payload["temperature"] = 1.0
                payload["top_p"] = 0.95
                payload["top_k"] = 20
                payload["presence_penalty"] = 0.0
                payload["chat_template_kwargs"] = {"reasoning_effort": "low"}
            else:
                payload["temperature"] = 0.25
            req = urllib.request.Request(
                f"{v1_url}/chat/completions",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=self._auth_headers(),
                method="POST",
            )
            t0 = time.monotonic()
            with _safe_llm_urlopen(req, timeout=180.0) as resp:
                body = json.loads(resp.read(_MAX_LLM_RESP_BYTES).decode("utf-8", errors="replace"))
            if cancel_ev.is_set():
                if not silent_auto:
                    self._broadcast("prompt_done", {"sessionId": session_id, "interrupted": True, "isLocal": True})
                return

            elapsed = max(0.05, time.monotonic() - t0)
            choice = (body.get("choices") or [{}])[0]
            raw_content = str((choice.get("message") or {}).get("content") or "")
            summary_text, _ = split_think_tags(raw_content)
            summary_text = summary_text.strip()
            if not summary_text:
                raise RuntimeError("模型未回傳有效的壓縮摘要")

            usage = body.get("usage") or {}
            comp_prompt_tok = int(usage.get("prompt_tokens") or 0)
            comp_det = usage.get("prompt_tokens_details") or {}
            comp_timings = body.get("timings") or {}
            comp_cached_tok = min(comp_prompt_tok, max(0, int(comp_det.get("cached_tokens") or comp_timings.get("cache_n") or 0)))
            comp_tok = int(usage.get("completion_tokens") or self._estimate_tokens(summary_text))
            tps = round(comp_tok / elapsed, 1)
            self._append_local_3090_usage(
                source="compact",
                label=f"🗜️ Strata {mode_tag}",
                model=str(body.get("model") or use_model),
                prompt_tokens=comp_prompt_tok,
                cached_tokens=comp_cached_tok,
                completion_tokens=comp_tok,
                elapsed_sec=round(elapsed, 2),
            )

            pre_tok = max(
                int(lu.get("promptTokens") or 0) + int(lu.get("completionTokens") or 0),
                self._estimate_tokens(digest_text),
            )
            # Preserve persisted research notes & canvases across compaction so nothing on disk is forgotten
            r_files = [f for f in (sess.get("researchFiles") or []) if isinstance(f, dict) and f.get("path")]
            c_docs = [c for c in (sess.get("canvases") or []) if isinstance(c, dict) and c.get("title")]
            if (r_files or c_docs) and "本對話已落盤研究檔" not in summary_text:
                disk_lines = ["\n\n📁 **本對話已落盤研究檔與互動畫布（壓縮後原封不動保留在磁碟）**"]
                for c in c_docs[-8:]:
                    disk_lines.append(f"- 🖼️ 畫布「{c.get('title')}」：`{c.get('filePath') or c.get('filename')}`（{c.get('lines', 0)} 行）")
                seen_p = {str(c.get("filePath") or "") for c in c_docs}
                for rf in r_files[-12:]:
                    if str(rf.get("path") or "") not in seen_p:
                        disk_lines.append(f"- 📝 筆記 `{rf.get('filename')}`：`{rf.get('path')}`（{rf.get('lines', 0)} 行）")
                summary_text = summary_text.rstrip() + "\n".join(disk_lines)

            # Estimate realistic post-compact context including system prompt, tools schema, capsule, and retained tail
            tail_chars = sum(len(str(all_msgs[i].get("finalText") or all_msgs[i].get("text") or "")) for i in active_indices[len(compress_indices) :])
            tmp_sess = dict(sess)
            tmp_sess["compactSummary"] = summary_text
            tmp_sess["compactAnchor"] = new_anchor
            tmp_sess["lastUsage"] = {"compactedPending": True}
            try:
                tmp_bd = self._compute_context_breakdown(tmp_sess, 0, 0)
                post_est_tok = sum(int(s.get("tokens") or 0) for s in (tmp_bd.get("segments") or []))
            except Exception:
                post_est_tok = 0
            if post_est_tok <= 0:
                post_est_tok = self._estimate_tokens(summary_text) + self._estimate_tokens("x" * tail_chars) + 250
            saved_pct = round(max(0.0, (1.0 - post_est_tok / max(1, pre_tok)) * 100.0), 1)

            fmt_k = lambda n: f"{n/1000:.1f}K" if n >= 1000 else str(n)
            div_label = (
                f"🗜️ Strata {mode_tag}完成（濃縮 {len(compress_indices)} 則 · 保留近 {keep_tail} 則原文 · "
                f"{fmt_k(pre_tok)} → 約 {fmt_k(post_est_tok)} tok，省 {saved_pct:.0f}% · ⚡ {tps} t/s · 0 額度）"
            )
            stats_obj = {
                "mode": "auto" if silent_auto else "manual",
                "compressedCount": len(compress_indices),
                "keptTail": keep_tail,
                "preTokens": pre_tok,
                "postEstTokens": post_est_tok,
                "savedPct": saved_pct,
                "tps": tps,
                "elapsedSec": round(elapsed, 2),
                "focus": focus.strip(),
            }

            with self._store_lock:
                sess = self._read_session_locked(session_id)
                if sess is not None:
                    sess["compactSummary"] = summary_text
                    sess.pop("frozenMemoryBlock", None)
                    sess["compactAnchor"] = new_anchor
                    sess.setdefault("compactions", []).append({"at": now_iso, **stats_obj, "summary": summary_text})
                    sess["compactions"] = sess["compactions"][-20:]
                    sess.setdefault("messages", []).append(
                        {
                            "role": "divider",
                            "text": div_label,
                            "compactSummary": summary_text,
                            "compactStats": stats_obj,
                            "createdAt": now_iso,
                        }
                    )
                    sess["updatedAt"] = now_iso
                    sess["lastUsage"] = {
                        "promptTokens": post_est_tok,
                        "completionTokens": 0,
                        "cachedTokens": 0,
                        "tps": tps,
                        "compactedPending": True,
                        "preCompactTokens": pre_tok,
                        "postCompactEstTokens": post_est_tok,
                    }
                    self._write_session_locked(sess)

            self._broadcast("context_update", self.get_context(session_id))
            self._broadcast("acp_log", {"stream": "local", "line": div_label})
            if not silent_auto:
                reply_md = (
                    f"**{div_label}**\n\n"
                    f"> ✨ 前綴不變記憶窗口已生效：最近 {keep_tail} 則完整保留原文與工具脈絡（全程不斷裂 KV 快取），更早的 {len(compress_indices)} 則已濃縮為下方記憶膠囊（所有歷史原文仍完整保留在上方可翻閱）！\n\n"
                    f"{summary_text}"
                )
                self._broadcast(
                    "session_update",
                    {
                        "sessionId": session_id,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply_md}},
                    },
                )
                self._broadcast(
                    "prompt_done",
                    {
                        "sessionId": session_id,
                        "interrupted": False,
                        "isLocal": True,
                        "isCompact": True,
                        "tps": tps,
                        "model": use_model,
                        "promptTokens": post_est_tok,
                        "completionTokens": comp_tok,
                    },
                )
        except Exception as exc:
            if not silent_auto:
                self._broadcast(
                    "prompt_error",
                    {"sessionId": session_id, "error": f"本地上下文壓縮失敗：{exc}", "isLocal": True},
                )
            else:
                self._broadcast("acp_log", {"stream": "local", "line": f"[warn] 背景自動滾動壓縮失敗：{exc}"})
        finally:
            if not silent_auto:
                self._finish_turn(session_id)

    def _run_stream_turn(
        self,
        session_id: str,
        blocks: list[dict[str, Any]],
        inject_memory: bool,
        cancel_ev: threading.Event,
        cwd: str = "",
        turn_token: str = "",
        force_agent_mode: str = "",
    ) -> None:
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
        u_text = "\n".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text").strip()
        # Intercept `/compact` or `/compact <focus>` for zero-quota local Strata compaction!
        if re.match(r"^/compact(?:\s|$)", u_text, re.IGNORECASE):
            focus = re.sub(r"^/compact\s*", "", u_text, count=1, flags=re.IGNORECASE).strip()
            self._run_compact_turn(session_id, focus, cancel_ev)
            return
        saved_imgs = self._save_turn_images(session_id, blocks)

        with self._store_lock:
            sess = self._read_session_locked(session_id)
            if sess is None:
                self._finish_turn(session_id)
                return
            use_cwd = (cwd or "").strip() or str(sess.get("cwd") or self._default_cwd)
            sess["cwd"] = use_cwd
            use_model = str(sess.get("model") or self._config.get("model") or "local-model")
            thought_level = str(sess.get("thoughtLevel") or self._config.get("thoughtLevel") or "default")
            if thought_level not in VALID_THOUGHT_LEVELS:
                thought_level = "default"
            agent_mode = (
                force_agent_mode
                if force_agent_mode in VALID_AGENT_MODES
                else str(sess.get("agentMode") or self._config.get("agentMode") or "agent_auto")
            )
            if agent_mode not in VALID_AGENT_MODES:
                agent_mode = "agent_auto"

            oa_messages = self._build_openai_messages(
                sess,
                inject_memory=inject_memory,
                current_blocks=blocks,
                agent_mode=agent_mode,
                cwd=use_cwd,
                current_time_iso=now_iso,
            )
            # Persist user turn right away
            if not sess.get("customTitle") and not sess.get("messages") and u_text:
                first_ln = next((ln.strip() for ln in u_text.splitlines() if ln.strip()), "")
                if first_ln:
                    sess["title"] = first_ln[:48]
            sess.setdefault("messages", []).append(
                {
                    "role": "user",
                    "text": u_text,
                    "images": saved_imgs,
                    "createdAt": now_iso,
                }
            )
            sess["lastInjectMemory"] = bool(inject_memory)
            sess["updatedAt"] = now_iso
            self._write_session_locked(sess)

        with self._cfg_lock:
            v1_url, _ = _normalize_urls(self._config["baseUrl"])
            temperature = float(self._config.get("temperature", 0.7))
            max_ctx_cfg = int(self._config.get("maxContext") or 0)
        round_image_limit = _calc_round_image_limit(max_ctx_cfg, use_model)

        tools_schema: list[dict[str, Any]] = []
        if agent_mode == "agent_auto":
            tools_schema = LOCAL_AGENT_TOOLS_READONLY + LOCAL_AGENT_TOOLS_WRITE
        elif agent_mode == "agent_readonly":
            tools_schema = list(LOCAL_AGENT_TOOLS_READONLY)

        all_text_parts: list[str] = []
        all_thought_parts: list[str] = []
        all_tools: list[dict[str, Any]] = []
        turn_trace: list[dict[str, Any]] = []
        segments: list[dict[str, Any]] = []

        def _push_seg(kind: str, *, text: str = "", tool: dict[str, Any] | None = None) -> None:
            if kind in ("thought", "text"):
                if not text:
                    return
                if segments and segments[-1].get("kind") == kind:
                    segments[-1]["text"] += text
                else:
                    segments.append({"kind": kind, "text": text})
            elif kind == "tool" and tool is not None:
                tid = str(tool.get("toolCallId") or "")
                for seg in segments:
                    if seg.get("kind") == "tool" and (seg.get("tool") or {}).get("toolCallId") == tid:
                        seg["tool"] = dict(tool)
                        return
                segments.append({"kind": "tool", "tool": dict(tool)})

        last_prompt_tokens = 0
        last_cached_tokens = 0
        total_completion_tokens = 0
        total_pred_n = 0
        total_pred_ms = 0.0
        last_pred_tps = 0.0
        actual_model = use_model
        interrupted = False
        t0 = time.monotonic()

        # Model-owned budget & continuation: never guess or inherit time budgets from prior turns via regex.
        # Time budget comes ONLY from an explicit budget in THIS prompt, or from an active Goal that the model
        # itself created/resumed via `goal_manage(budget_minutes=...)`.
        prompt_budget_sec = parse_time_budget_seconds(u_text)
        init_goal = sess.get("goal") if isinstance(sess.get("goal"), dict) else None
        has_active_goal = isinstance(init_goal, dict) and init_goal.get("status") == "active"
        init_goal_budget = int(init_goal.get("budget_sec") or 0) if has_active_goal else 0
        effective_max_rounds = MAX_TOOL_ROUNDS_BUDGET if (prompt_budget_sec > 0 or has_active_goal or init_goal_budget > 0) else MAX_TOOL_ROUNDS
        budget_reviews_done = 0
        goal_nudges_done = 0
        fact_check_done = False
        paused_for_user_question = False
        canvas_audit_nudged = False
        subagent_calls_done = 0
        fetch_calls_done = 0
        web_sources_map: dict[str, dict[str, Any]] = {}
        web_sources_lock = threading.Lock()
        tool_loop_guard = ToolLoopGuard(max_identical=2, max_total_trips=3)
        guardrail_events: list[dict[str, Any]] = []
        force_guardrail_wrapup = False

        def _record_guardrail(kind: str, label: str, detail: str = "") -> None:
            existing_ev = next((g for g in guardrail_events if g.get("kind") == kind and g.get("label") == label), None)
            if existing_ev is not None:
                existing_ev["count"] = int(existing_ev.get("count") or 1) + 1
                if detail:
                    existing_ev["detail"] = detail
            else:
                guardrail_events.append(
                    {
                        "kind": kind,
                        "label": label,
                        "detail": detail,
                        "count": 1,
                        "at": time.strftime("%H:%M:%S"),
                    }
                )
            self._broadcast(
                "session_update",
                {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "guardrail_notice",
                        "guardrails": list(guardrail_events),
                    },
                },
            )

        with self._status_lock:
            server_caps = dict((self._status_cache or {}).get("capabilities") or {})

        try:
            for round_idx in range(effective_max_rounds + 1):
                if cancel_ev.is_set():
                    interrupted = True
                    break

                is_final_wrapup = (round_idx == effective_max_rounds) or force_guardrail_wrapup
                if is_final_wrapup:
                    wrapup_reason = (
                        "護欄已偵測到連續重複呼叫相同工具（工具已暫時關閉）。"
                        if force_guardrail_wrapup
                        else "本輪已達最大連續工具步驟數（工具已暫時關閉）。"
                    )
                    oa_messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"[系統提示：{wrapup_reason}"
                                "請立刻用台灣繁體中文簡要條列回報目前已完成進度、已寫入的檔案／筆記，以及下一步建議，切勿輸出空白。]"
                            ),
                        }
                    )

                # Model-aware official sampling harness:
                # - Qwen4 (OpenCode / llama.cpp / official model card):
                #   Thinking mode (low/high/xhigh) requires temperature=1.0, top_p=0.95, top_k=20, presence_penalty=0.0
                #   + chat_template_kwargs.preserve_thinking=True (low temp 0.3 stalls Qwen4 reasoning & causes copy loops!)
                #   Non-thinking mode (off): temperature=0.7, top_p=0.80, top_k=20, presence_penalty=1.5
                # - Legacy Qwen3.8 IQ3_S: keep tool-mode temperature cap <= 0.3 to curb fabrication.
                is_qwen4 = "qwen4" in use_model.lower()
                if is_qwen4:
                    q4_eff = "high" if thought_level in ("default", "medium") else thought_level
                    if q4_eff == "off":
                        payload: dict[str, Any] = {
                            "model": use_model,
                            "messages": oa_messages,
                            "temperature": 0.7,
                            "top_p": 0.80,
                            "top_k": 20,
                            "presence_penalty": 1.5,
                            "reasoning_effort": "off",
                            "chat_template_kwargs": {"enable_thinking": False, "reasoning_effort": "off"},
                            "stream": True,
                            "stream_options": {"include_usage": True},
                        }
                    else:
                        payload = {
                            "model": use_model,
                            "messages": oa_messages,
                            "temperature": 1.0,
                            "top_p": 0.95,
                            "top_k": 20,
                            "presence_penalty": 0.0,
                            "reasoning_effort": q4_eff,
                            "chat_template_kwargs": {"preserve_thinking": True, "reasoning_effort": q4_eff},
                            "stream": True,
                            "stream_options": {"include_usage": True},
                        }
                else:
                    effective_temp = min(temperature, 0.3) if tools_schema else temperature
                    payload = {
                        "model": use_model,
                        "messages": oa_messages,
                        "temperature": effective_temp,
                        "stream": True,
                        "stream_options": {"include_usage": True},
                    }
                    if thought_level != "default":
                        payload["reasoning_effort"] = thought_level
                if tools_schema and not is_final_wrapup:
                    payload["tools"] = tools_schema
                    payload["tool_choice"] = "auto"
                # Feature-detected server cache optimization (strictly opt-in; never sent to generic OpenAI endpoints)
                if server_caps.get("cachePrompt"):
                    payload["cache_prompt"] = True
                if server_caps.get("strataPrefix"):
                    payload["strata_prefix"] = True

                req = urllib.request.Request(
                    f"{v1_url}/chat/completions",
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers=self._auth_headers(),
                    method="POST",
                )

                splitter = ThinkStreamSplitter()
                text_rep_guard = StreamRepetitionGuard()
                thought_rep_guard = StreamRepetitionGuard()
                round_rep_tripped = False
                round_text: list[str] = []
                round_thought: list[str] = []
                tc_acc: dict[int, dict[str, Any]] = {}
                round_comp_tok = 0

                with _safe_llm_urlopen(req, timeout=300.0) as resp:
                    while True:
                        raw_line = resp.readline(_MAX_SSE_LINE_BYTES + 1)
                        if not raw_line:
                            break
                        if len(raw_line) > _MAX_SSE_LINE_BYTES:
                            raise ValueError("串流單行資料超過 2 MB 上限")
                        if cancel_ev.is_set():
                            interrupted = True
                            break
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line or line.startswith(":") or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if chunk.get("model"):
                            actual_model = str(chunk["model"])
                        timings = chunk.get("timings")
                        if isinstance(timings, dict):
                            if timings.get("cache_n") is not None and last_cached_tokens <= 0:
                                last_cached_tokens = int(timings.get("cache_n") or 0)
                            p_n = int(timings.get("predicted_n") or 0)
                            p_ms = float(timings.get("predicted_ms") or 0.0)
                            if p_n > 0 and p_ms > 0:
                                total_pred_n += p_n
                                total_pred_ms += p_ms
                            if timings.get("predicted_per_second"):
                                last_pred_tps = float(timings["predicted_per_second"])
                        usage = chunk.get("usage")
                        if isinstance(usage, dict):
                            if usage.get("prompt_tokens"):
                                last_prompt_tokens = int(usage["prompt_tokens"])
                            if usage.get("completion_tokens"):
                                round_comp_tok = int(usage["completion_tokens"])
                            det = usage.get("prompt_tokens_details") or {}
                            if isinstance(det, dict) and det.get("cached_tokens") is not None:
                                last_cached_tokens = int(det.get("cached_tokens") or 0)
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}

                        # 1. Explicit reasoning_content / reasoning field
                        r_chunk = delta.get("reasoning_content") or delta.get("reasoning") or ""
                        if r_chunk:
                            if thought_rep_guard.feed(r_chunk):
                                round_rep_tripped = True
                                _record_guardrail("repetition_loop", "已煞車思考復讀循環", thought_rep_guard.reason)
                                break
                            round_thought.append(r_chunk)
                            _push_seg("thought", text=r_chunk)
                            self._append_live_timeline(session_id, "thought", text=r_chunk)
                            self._broadcast(
                                "session_update",
                                {
                                    "sessionId": session_id,
                                    "update": {
                                        "sessionUpdate": "agent_thought_chunk",
                                        "content": {"type": "text", "text": r_chunk},
                                    },
                                },
                            )

                        # 2. Visible text content (also splits inline <think>)
                        c_chunk = delta.get("content") or ""
                        if c_chunk:
                            vis_d, th_d = splitter.feed(c_chunk)
                            if th_d:
                                if thought_rep_guard.feed(th_d):
                                    round_rep_tripped = True
                                    _record_guardrail("repetition_loop", "已煞車思考復讀循環", thought_rep_guard.reason)
                                    break
                                round_thought.append(th_d)
                                _push_seg("thought", text=th_d)
                                self._append_live_timeline(session_id, "thought", text=th_d)
                                self._broadcast(
                                    "session_update",
                                    {
                                        "sessionId": session_id,
                                        "update": {
                                            "sessionUpdate": "agent_thought_chunk",
                                            "content": {"type": "text", "text": th_d},
                                        },
                                    },
                                )
                            if vis_d:
                                if text_rep_guard.feed(vis_d):
                                    round_rep_tripped = True
                                    _record_guardrail("repetition_loop", "已煞車輸出復讀循環", text_rep_guard.reason)
                                    break
                                round_text.append(vis_d)
                                _push_seg("text", text=vis_d)
                                self._append_live_timeline(session_id, "text", text=vis_d)
                                self._broadcast(
                                    "session_update",
                                    {
                                        "sessionId": session_id,
                                        "update": {
                                            "sessionUpdate": "agent_message_chunk",
                                            "content": {"type": "text", "text": vis_d},
                                        },
                                    },
                                )

                        # 3. Streaming OpenAI tool_calls deltas
                        for tc_delta in delta.get("tool_calls") or []:
                            if not isinstance(tc_delta, dict):
                                continue
                            idx = int(tc_delta.get("index") or 0)
                            ent = tc_acc.setdefault(
                                idx,
                                {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                            )
                            if tc_delta.get("id"):
                                ent["id"] = str(tc_delta["id"])
                            fn = tc_delta.get("function") or {}
                            if fn.get("name"):
                                ent["function"]["name"] += str(fn["name"])
                            if fn.get("arguments"):
                                ent["function"]["arguments"] += str(fn["arguments"])

                vis_rem, th_rem = splitter.flush()
                if th_rem:
                    round_thought.append(th_rem)
                    _push_seg("thought", text=th_rem)
                    self._append_live_timeline(session_id, "thought", text=th_rem)
                    self._broadcast(
                        "session_update",
                        {
                            "sessionId": session_id,
                            "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": th_rem}},
                        },
                    )
                if vis_rem:
                    round_text.append(vis_rem)
                    _push_seg("text", text=vis_rem)
                    self._append_live_timeline(session_id, "text", text=vis_rem)
                    self._broadcast(
                        "session_update",
                        {
                            "sessionId": session_id,
                            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": vis_rem}},
                        },
                    )

                r_txt_str = "".join(round_text)
                r_th_str = "".join(round_thought)
                if round_rep_tripped:
                    if text_rep_guard.tripped:
                        r_txt_str = text_rep_guard.trim_tail(r_txt_str)
                    if thought_rep_guard.tripped:
                        r_th_str = thought_rep_guard.trim_tail(r_th_str)
                    tc_acc.clear()
                # Fallback interceptor: if llama.cpp failed to parse raw Qwen <tool_call> XML (e.g. disallowed tool after mode switch,
                # or Qwen4 forgot to close </think> so <tool_call> leaked inside reasoning_content), recover them cleanly into tc_acc!
                if not tc_acc and splitter.tool_blocks:
                    parsed_inline = _parse_inline_tool_calls(splitter.tool_blocks)
                    for idx_i, ptc in enumerate(parsed_inline):
                        tc_acc[idx_i] = ptc
                if not tc_acc and not r_txt_str.strip() and r_th_str and "<tool_call>" in r_th_str.lower():
                    leaked_blocks = re.findall(r"<tool_call>([\s\S]*?)</tool_call>", r_th_str, flags=re.IGNORECASE)
                    if leaked_blocks:
                        parsed_th_tcs = _parse_inline_tool_calls(leaked_blocks)
                        if parsed_th_tcs:
                            for idx_i, ptc in enumerate(parsed_th_tcs):
                                tc_acc[idx_i] = ptc
                            # Strip leaked XML from stored reasoning_content so next turn doesn't imitate it
                            r_th_str = re.sub(
                                r"\s*<tool_call>[\s\S]*?</tool_call>\s*",
                                "",
                                r_th_str,
                                flags=re.IGNORECASE,
                            ).strip()
                if r_txt_str.strip():
                    all_text_parts.append(r_txt_str.strip())
                if r_th_str.strip():
                    all_thought_parts.append(r_th_str.strip())
                if round_comp_tok <= 0:
                    round_comp_tok = max(1, _estimate_tokens_cjk(r_txt_str) + _estimate_tokens_cjk(r_th_str))
                total_completion_tokens += round_comp_tok

                # Live context_update after each tool round so the topbar Ctx bar & cache% grow in real time!
                if not interrupted and tc_acc and last_prompt_tokens > 0:
                    try:
                        live_tps = round(total_pred_n / (total_pred_ms / 1000.0), 1) if (total_pred_n > 0 and total_pred_ms > 0) else round(last_pred_tps, 1)
                        live_sess = dict(sess)
                        live_sess["lastUsage"] = {
                            "promptTokens": last_prompt_tokens,
                            "completionTokens": total_completion_tokens,
                            "cachedTokens": last_cached_tokens,
                            "tps": live_tps,
                            "compactedPending": False,
                        }
                        live_bd = self._compute_context_breakdown(live_sess, last_prompt_tokens, total_completion_tokens)
                        live_total = last_prompt_tokens + total_completion_tokens
                        live_max = max(1, max_ctx_cfg or 262144)
                        self._broadcast(
                            "context_update",
                            {
                                "ok": True,
                                "sessionId": session_id,
                                "available": True,
                                "isLocal": True,
                                "model": f"🏠 {actual_model}",
                                "totalContextTokens": live_total,
                                "maxWindow": live_max,
                                "usedPct": round((live_total / live_max) * 100.0, 1),
                                "inputTokens": last_prompt_tokens,
                                "cacheReadTokens": last_cached_tokens,
                                "outputTokens": total_completion_tokens,
                                "cacheHitPct": round((last_cached_tokens / max(1, last_prompt_tokens)) * 100.0, 1) if last_cached_tokens > 0 else 0.0,
                                "localTps": live_tps,
                                "compactedPending": False,
                                "postCompactEstTokens": 0,
                                "breakdown": live_bd,
                            },
                        )
                    except Exception:
                        pass

                if interrupted or is_final_wrapup or not tc_acc:
                    # Time-Budgeted Deep Work Verification:
                    # Respect the model's own judgment — if the model already marked the session goal
                    # completed/paused/blocked, do NOT override it with a budget nudge.
                    if not interrupted and not is_final_wrapup and not tc_acc and tools_schema:
                        with self._store_lock:
                            sess_b = self._read_session_locked(session_id)
                            cur_goal_b = sess_b.get("goal") if isinstance(sess_b, dict) else None
                        goal_status_b = str(cur_goal_b.get("status") or "") if isinstance(cur_goal_b, dict) else ""
                        if goal_status_b in ("completed", "paused", "blocked"):
                            live_budget_sec = 0
                        elif goal_status_b == "active" and int(cur_goal_b.get("budget_sec") or 0) > 0:
                            live_budget_sec = int(cur_goal_b.get("budget_sec") or 0)
                        else:
                            live_budget_sec = prompt_budget_sec
                    else:
                        live_budget_sec = 0

                    if not interrupted and not is_final_wrapup and not tc_acc and tools_schema and live_budget_sec > 0:
                        review_prompt, is_fact_check = should_request_budget_review(
                            elapsed_sec=time.monotonic() - t0,
                            budget_sec=live_budget_sec,
                            review_count=budget_reviews_done,
                            round_idx=round_idx,
                            max_rounds=effective_max_rounds,
                            subagent_calls=subagent_calls_done,
                            fetch_calls=fetch_calls_done,
                            fact_check_done=fact_check_done,
                        )
                        if review_prompt:
                            if is_fact_check:
                                fact_check_done = True
                            else:
                                budget_reviews_done += 1
                            draft_msg: dict[str, Any] = {"role": "assistant", "content": r_txt_str.strip() or "(草稿階段)"}
                            if r_th_str.strip():
                                draft_msg["reasoning_content"] = r_th_str.strip()[:4000]
                            oa_messages.append(draft_msg)
                            oa_messages.append({"role": "user", "content": review_prompt})
                            continue
                    # Long-Horizon Goal Verification Loop: if an active Goal is still open, nudge agent to verify or complete it.
                    if not interrupted and not is_final_wrapup and not tc_acc and tools_schema:
                        with self._store_lock:
                            sess_now = self._read_session_locked(session_id)
                            cur_goal = sess_now.get("goal") if isinstance(sess_now, dict) else None
                        goal_nudge = should_continue_goal_loop(
                            cur_goal,
                            round_idx=round_idx,
                            max_rounds=effective_max_rounds,
                            goal_nudges_done=goal_nudges_done,
                        )
                        if goal_nudge and isinstance(cur_goal, dict):
                            goal_nudges_done += 1
                            with self._store_lock:
                                sess_g = self._read_session_locked(session_id)
                                if isinstance(sess_g, dict) and isinstance(sess_g.get("goal"), dict):
                                    sess_g["goal"]["rounds_used"] = int(sess_g["goal"].get("rounds_used") or 0) + 1
                                    sess_g["goal"]["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                                    self._write_session_locked(sess_g)
                                    updated_g = dict(sess_g["goal"])
                                else:
                                    updated_g = None
                            if updated_g is not None:
                                self._broadcast("local_goal_update", {"sessionId": session_id, "goal": updated_g})
                            draft_msg_g: dict[str, Any] = {"role": "assistant", "content": r_txt_str.strip() or "(目標進度檢查中)"}
                            if r_th_str.strip():
                                draft_msg_g["reasoning_content"] = r_th_str.strip()[:4000]
                            oa_messages.append(draft_msg_g)
                            oa_messages.append({"role": "user", "content": goal_nudge})
                            continue
                    if r_txt_str.strip():
                        final_asst_tr: dict[str, Any] = {"role": "assistant", "content": r_txt_str.strip()}
                        if r_th_str.strip():
                            final_asst_tr["reasoning_content"] = r_th_str.strip()[:4000]
                        turn_trace.append(final_asst_tr)
                    break

                # Execute requested local tools and loop back into Strata!
                ordered_tcs = [tc_acc[i] for i in sorted(tc_acc.keys())]
                assistant_tcs: list[dict[str, Any]] = []
                for idx_i, tc in enumerate(ordered_tcs):
                    tc_id = tc.get("id") or f"loc_tc_{round_idx}_{idx_i}_{secrets.token_hex(2)}"
                    tc["id"] = tc_id
                    assistant_tcs.append(tc)

                asst_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": r_txt_str or None,
                    "tool_calls": assistant_tcs,
                }
                if r_th_str:
                    asst_msg["reasoning_content"] = r_th_str[:4000]
                oa_messages.append(asst_msg)
                trace_asst: dict[str, Any] = {
                    "role": "assistant",
                    "content": r_txt_str or None,
                    "tool_calls": assistant_tcs,
                }
                if r_th_str:
                    trace_asst["reasoning_content"] = r_th_str[:4000]
                turn_trace.append(trace_asst)

                allow_write = agent_mode == "agent_auto"
                round_tool_images: list[dict[str, str]] = []

                # Parse all tool calls in this round upfront so read-only network/subagent fan-outs can run in parallel!
                prepared_tcs: list[tuple[dict[str, Any], str, str, dict[str, Any]]] = []
                blocked_tcs: dict[str, str] = {}
                for tc in assistant_tcs:
                    tc_id = tc["id"]
                    fn_name = str((tc.get("function") or {}).get("name") or "").strip()
                    raw_args_str = str((tc.get("function") or {}).get("arguments") or "{}")
                    try:
                        parsed_args = json.loads(raw_args_str) if raw_args_str.strip() else {}
                        if not isinstance(parsed_args, dict):
                            parsed_args = {"value": parsed_args}
                    except json.JSONDecodeError:
                        parsed_args = {"_raw": raw_args_str}
                    tripped_loop, rep_cnt = tool_loop_guard.check_and_record(fn_name, parsed_args)
                    if tripped_loop:
                        blocked_tcs[tc_id] = (
                            f"[護欄攔截] 相同工具 `{fn_name}` 與相同參數在本輪已重複呼叫 {rep_cnt} 次，"
                            "為避免鬼打牆已短路略過。請直接運用既有結果回答，或改用不同參數。"
                        )
                        _record_guardrail(
                            "tool_loop",
                            f"已攔截重複工具呼叫 ({fn_name})",
                            f"同參數連續嘗試第 {rep_cnt} 次，已短路保護上下文",
                        )
                        if tool_loop_guard.should_force_wrapup:
                            force_guardrail_wrapup = True
                    prepared_tcs.append((tc, tc_id, fn_name, parsed_args))

                _PARALLEL_SAFE = {"ask_subagent", "web_search", "fetch_url", "cdp_read_page"}
                exec_tcs = [it for it in prepared_tcs if it[1] not in blocked_tcs]
                can_parallel = len(exec_tcs) >= 2 and all(fn in _PARALLEL_SAFE for _, _, fn, _ in exec_tcs)

                results_map: dict[str, tuple[bool, str, list[dict[str, str]]]] = {}
                for tc, tc_id, fn_name, parsed_args in prepared_tcs:
                    if tc_id in blocked_tcs:
                        results_map[tc_id] = (False, blocked_tcs[tc_id], [])
                if can_parallel:
                    # Broadcast all tool_call starts at once so UI lights up all parallel branches together!
                    for _, tc_id, fn_name, parsed_args in exec_tcs:
                        tc_start = {
                            "toolCallId": tc_id,
                            "title": f"🏠 {fn_name}",
                            "status": "in_progress",
                            "rawInput": parsed_args,
                        }
                        _push_seg("tool", tool=tc_start)
                        self._append_live_timeline(session_id, "tool", tool=tc_start)
                        self._broadcast(
                            "session_update",
                            {"sessionId": session_id, "update": {"sessionUpdate": "tool_call", **tc_start}},
                        )

                    def _run_one(item_tuple: tuple[dict[str, Any], str, str, dict[str, Any]]):
                        _, t_id, f_name, p_args = item_tuple
                        res = self._execute_tool_with_harness(
                            session_id=session_id,
                            fn_name=f_name,
                            parsed_args=p_args,
                            use_cwd=use_cwd,
                            allow_write=allow_write,
                            max_images=round_image_limit,
                            use_model=use_model,
                            max_ctx=max_ctx_cfg or 262144,
                            cancel_ev=cancel_ev,
                            sources_map=web_sources_map,
                            sources_lock=web_sources_lock,
                        )
                        return t_id, f_name, p_args, res

                    with ThreadPoolExecutor(max_workers=min(4, len(exec_tcs))) as pool:
                        futs = [pool.submit(_run_one, it) for it in exec_tcs]
                        for fut in as_completed(futs):
                            try:
                                t_id, f_name, p_args, (ok_t, out_t, imgs_t) = fut.result()
                            except Exception as exc:
                                continue
                            results_map[t_id] = (ok_t, out_t, imgs_t)
                            tc_done = {
                                "toolCallId": t_id,
                                "title": f"🏠 {f_name}",
                                "status": "completed" if ok_t else "failed",
                                "rawInput": p_args,
                                "rawOutput": out_t,
                            }
                            all_tools.append(tc_done)
                            _push_seg("tool", tool=tc_done)
                            self._append_live_timeline(session_id, "tool", tool=tc_done)
                            self._broadcast(
                                "session_update",
                                {"sessionId": session_id, "update": {"sessionUpdate": "tool_call_update", **tc_done}},
                            )

                for tc, tc_id, fn_name, parsed_args in prepared_tcs:
                    if cancel_ev.is_set() and tc_id not in results_map:
                        interrupted = True
                        break
                    if tc_id in results_map:
                        ok_tool, out_text, out_imgs = results_map[tc_id]
                    else:
                        tc_start = {
                            "toolCallId": tc_id,
                            "title": f"🏠 {fn_name}",
                            "status": "in_progress",
                            "rawInput": parsed_args,
                        }
                        _push_seg("tool", tool=tc_start)
                        self._append_live_timeline(session_id, "tool", tool=tc_start)
                        self._broadcast(
                            "session_update",
                            {
                                "sessionId": session_id,
                                "update": {"sessionUpdate": "tool_call", **tc_start},
                            },
                        )

                        ok_tool, out_text, out_imgs = self._execute_tool_with_harness(
                            session_id=session_id,
                            fn_name=fn_name,
                            parsed_args=parsed_args,
                            use_cwd=use_cwd,
                            allow_write=allow_write,
                            max_images=round_image_limit,
                            use_model=use_model,
                            max_ctx=max_ctx_cfg or 262144,
                            cancel_ev=cancel_ev,
                            sources_map=web_sources_map,
                            sources_lock=web_sources_lock,
                        )
                        tc_done = {
                            "toolCallId": tc_id,
                            "title": f"🏠 {fn_name}",
                            "status": "completed" if ok_tool else "failed",
                            "rawInput": parsed_args,
                            "rawOutput": out_text,
                        }
                        all_tools.append(tc_done)
                        _push_seg("tool", tool=tc_done)
                        self._append_live_timeline(session_id, "tool", tool=tc_done)
                        self._broadcast(
                            "session_update",
                            {
                                "sessionId": session_id,
                                "update": {"sessionUpdate": "tool_call_update", **tc_done},
                            },
                        )
                    if fn_name == "ask_subagent" and ok_tool:
                        subagent_calls_done += 1
                    elif fn_name in ("fetch_url", "cdp_read_page") and ok_tool:
                        fetch_calls_done += 1
                    elif fn_name == "ask_question" and ok_tool:
                        paused_for_user_question = True
                    if fn_name in ("web_search", "fetch_url", "cdp_read_page"):
                        with web_sources_lock:
                            collect_web_sources_from_tool(web_sources_map, fn_name, parsed_args, out_text, ok_tool=ok_tool)
                    if out_imgs:
                        for im in out_imgs:
                            if len(round_tool_images) < round_image_limit:
                                round_tool_images.append(im)
                    oa_tool_content = out_text
                    if fn_name == "present_canvas" and ok_tool and subagent_calls_done >= 1 and not canvas_audit_nudged:
                        canvas_audit_nudged = True
                        oa_tool_content += (
                            "\n\n[交卷前通用自檢]\n"
                            "在呼叫 goal_manage(action='complete') 結案前，請快速核對兩點：\n"
                            "1. 跨來源對帳：各分支或資料來源中出現的重要對象，是否都已查證是否符合本次篩選條件（勿憑舊記憶直接排除）並納入主體整理？\n"
                            "2. 可補缺口：尚未驗證的項目裡，是否有 1～2 次查證即可補齊的核心資訊？若有請先補查並更新畫布；若皆已核實即可直接結案。"
                        )
                    if tc is assistant_tcs[-1]:
                        with self._store_lock:
                            sess_ck = self._read_session_locked(session_id)
                            cur_g_ck = sess_ck.get("goal") if isinstance(sess_ck, dict) else None
                        if isinstance(cur_g_ck, dict) and cur_g_ck.get("status") == "active" and int(cur_g_ck.get("budget_sec") or 0) > 0:
                            clock_budget_sec = int(cur_g_ck.get("budget_sec") or 0)
                        elif isinstance(cur_g_ck, dict) and cur_g_ck.get("status") in ("completed", "paused", "blocked"):
                            clock_budget_sec = 0
                        else:
                            clock_budget_sec = prompt_budget_sec
                        oa_tool_content += format_clock_receipt(
                            time.monotonic() - t0,
                            round_idx,
                            effective_max_rounds,
                            clock_budget_sec,
                        )
                    oa_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "name": fn_name,
                            "content": oa_tool_content,
                        }
                    )
                    turn_trace.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "name": fn_name,
                            "content": oa_tool_content,
                        }
                    )

                if paused_for_user_question:
                    break

                # Attach any visual images produced by tools (e.g. inspect_video / view_image) as a clean multimodal turn
                if round_tool_images and not interrupted:
                    img_parts: list[dict[str, Any]] = [
                        {
                            "type": "text",
                            "text": "[工具視覺回傳] 以下為剛才工具產出的圖片（共 "
                            + str(len(round_tool_images))
                            + " 張："
                            + "、".join(im.get("label") or "image" for im in round_tool_images)
                            + "），請直接檢視畫面內容並回答，或視需要繼續呼叫工具檢視後續頁碼／放大局部細節：",
                        }
                    ]
                    loaded_any = False
                    for im in round_tool_images:
                        try:
                            raw_b = Path(im["path"]).read_bytes()
                            b64_s = base64.b64encode(raw_b).decode("ascii")
                            mime_s = str(im.get("mimeType") or "image/png")
                            img_parts.append({"type": "image_url", "image_url": {"url": f"data:{mime_s};base64,{b64_s}"}})
                            loaded_any = True
                        except Exception:
                            continue
                    if loaded_any:
                        oa_messages.append({"role": "user", "content": img_parts})

            elapsed = max(0.05, time.monotonic() - t0)
            final_text = "\n\n".join(all_text_parts).strip()
            if not final_text and all_tools and not interrupted and not paused_for_user_question:
                final_text = f"（本輪已連續執行 {len(all_tools)} 次工具呼叫並完成階段工作；若需接續進度，請回覆「繼續」即可。）"
                _push_seg("text", text=final_text)
                self._broadcast(
                    "session_update",
                    {
                        "sessionId": session_id,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": final_text}},
                    },
                )
                turn_trace.append({"role": "assistant", "content": final_text})
            pure_final_text = (all_text_parts[-1].strip() if all_text_parts else final_text)
            final_thought = "\n\n".join(all_thought_parts).strip()
            if total_completion_tokens <= 0:
                total_completion_tokens = max(1, _estimate_tokens_cjk(final_text) + _estimate_tokens_cjk(final_thought))
            if last_prompt_tokens <= 0:
                last_prompt_tokens = max(1, sum(_estimate_tokens_cjk(str(m.get("content") or "")) for m in oa_messages))
            if total_pred_n > 0 and total_pred_ms > 0:
                tps = round(total_pred_n / (total_pred_ms / 1000.0), 1)
            elif last_pred_tps > 0:
                tps = round(last_pred_tps, 1)
            else:
                tps = round(total_completion_tokens / elapsed, 1)

            verified_sources = finalize_web_sources(web_sources_map, limit=16)
            should_auto_compact = False
            with self._cfg_lock:
                auto_max_win = int(self._config.get("maxContext") or 262144)
            with self._store_lock:
                sess = self._read_session_locked(session_id)
                if sess is not None:
                    asst_record: dict[str, Any] = {
                        "role": "assistant",
                        "text": final_text,
                        "finalText": pure_final_text,
                        "thought": final_thought,
                        "tools": all_tools,
                        "oaTrace": turn_trace,
                        "segments": segments,
                        "model": actual_model,
                        "thoughtLevel": thought_level,
                        "agentMode": agent_mode,
                        "tps": tps,
                        "promptTokens": last_prompt_tokens,
                        "cachedTokens": last_cached_tokens,
                        "completionTokens": total_completion_tokens,
                        "elapsedSec": round(elapsed, 2),
                        "interrupted": interrupted,
                        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    }
                    if verified_sources:
                        asst_record["sources"] = verified_sources
                    if guardrail_events:
                        asst_record["guardrails"] = list(guardrail_events)
                    sess.setdefault("messages", []).append(asst_record)
                    sess["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    sess["lastUsage"] = {
                        "promptTokens": last_prompt_tokens,
                        "completionTokens": total_completion_tokens,
                        "cachedTokens": last_cached_tokens,
                        "tps": tps,
                        "compactedPending": False,
                    }
                    self._write_session_locked(sess)
                    if not interrupted and auto_max_win > 0:
                        total_used_tok = last_prompt_tokens + total_completion_tokens
                        if total_used_tok >= int(auto_max_win * LOCAL_AUTO_COMPACT_RATIO):
                            anc = int(sess.get("compactAnchor") or 0)
                            raw_m = sess.get("messages") or []
                            active_cnt = sum(1 for m in raw_m[anc:] if m.get("role") in ("user", "assistant"))
                            if active_cnt >= 8:
                                should_auto_compact = True

            done_payload: dict[str, Any] = {
                "sessionId": session_id,
                "interrupted": interrupted,
                "isLocal": True,
                "tps": tps,
                "model": actual_model,
                "thoughtLevel": thought_level,
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "promptTokens": last_prompt_tokens,
                "completionTokens": total_completion_tokens,
            }
            if verified_sources:
                done_payload["sources"] = verified_sources
            if guardrail_events:
                done_payload["guardrails"] = list(guardrail_events)
            self._broadcast("prompt_done", done_payload)
            self._broadcast("context_update", self.get_context(session_id))
            self._notify_turn_complete(
                session_id,
                (pure_final_text or final_text or "").strip(),
                ok=not interrupted,
                error="本地對話回合已中斷" if interrupted else "",
                turn_token=turn_token,
            )
            tool_tag = f" · 🔧 {len(all_tools)}工具" if all_tools else ""
            self._broadcast(
                "acp_log",
                {
                    "stream": "local",
                    "line": f"🏠 Strata 回覆完成：{actual_model} ({thought_level}{tool_tag}) · {total_completion_tokens} tok · ⚡ {tps} t/s（0 Google 額度）",
                },
            )
            # AGY-style auto-compaction: trigger cleanly once real context usage reaches 80%
            if should_auto_compact and not cancel_ev.is_set():
                self._run_compact_turn(session_id, "", cancel_ev, silent_auto=True)
        except Exception as exc:
            self._broadcast(
                "prompt_error",
                {"sessionId": session_id, "error": f"本地模型呼叫失敗：{exc}", "isLocal": True},
            )
            self._notify_turn_complete(
                session_id,
                "",
                ok=False,
                error=f"本地模型呼叫失敗：{exc}",
                turn_token=turn_token,
            )
        finally:
            self._finish_turn(session_id)

    def _finish_turn(self, session_id: str) -> None:
        next_item: dict[str, Any] | None = None
        next_ev: threading.Event | None = None
        snap: list[dict[str, Any]] = []
        with self._turn_lock:
            q = self._queues.get(session_id)
            if q:
                next_item = q.pop(0)
                if not q:
                    self._queues.pop(session_id, None)
                snap = [
                    {k: x[k] for k in ("id", "mode", "sessionId", "preview", "imageCount")}
                    for x in (self._queues.get(session_id) or [])
                ]
                next_ev = threading.Event()
                self._cancel_events[session_id] = next_ev
                self._live_turns[session_id] = {
                    "userBlocks": list(next_item["prompt"]),
                    "text": "",
                    "thoughts": "",
                    "tools": {},
                    "timeline": [],
                }
            else:
                self._busy_sessions.discard(session_id)
                self._cancel_events.pop(session_id, None)
                self._live_turns.pop(session_id, None)
        if self._pool_changed_fn:
            self._pool_changed_fn()
        if next_item is not None and next_ev is not None:
            self._broadcast("queue_update", {"sessionId": session_id, "queue": snap})
            self._broadcast(
                "interject_dispatched",
                {
                    "id": next_item["id"],
                    "mode": next_item["mode"],
                    "sessionId": session_id,
                    "preview": next_item["preview"],
                    "prompt": next_item["prompt"],
                },
            )
            threading.Thread(
                target=self._run_stream_turn,
                args=(
                    session_id,
                    next_item["prompt"],
                    bool(next_item.get("injectMemory", False)),
                    next_ev,
                    str(next_item.get("cwd") or ""),
                    str(next_item.get("turnToken") or ""),
                    str(next_item.get("forceAgentMode") or ""),
                ),
                daemon=True,
            ).start()
