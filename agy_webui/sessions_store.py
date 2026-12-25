"""Cross-workspace session index and overlay metadata store for AGY WebUI v0.5."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from paths_config import ANTIGRAVITY_ROOT, BRAIN_DIR as BRAIN_ROOT
CONVERSATIONS_ROOT = ANTIGRAVITY_ROOT / "conversations"
SUMMARIES_DB = ANTIGRAVITY_ROOT / "conversation_summaries.db"
SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>")
GENERIC_TITLES = {"", "ending current session", "/compact", "/status"}
INTERNAL_PROMPT_PREFIXES = (
    "你是「AutoDream 記憶整合引擎」",
    "你是使用者的早報編輯",
    "你是使用者的 4N AI 助手早報編輯",
    "你是使用者的 4H AI 助手早報編輯",
    "你正在參加「Gemini 四成員小圓桌會議」",
    "你是 \U0001fa75 Gemini 4 Hydrogen（Gemini 4 Hydrogen）",
    "你是 💙 Gemini 4 Hydrogen（Gemini 4 Hydrogen）",
    "你是 ❤️ Gemini 4 Argon（Gemini 4 Argon）",
    "你是 💎 Gemini 4 Carbon（Gemini 4 Carbon）",
    "你是 ⚡ Gemini 3.8 Flash（Gemini 3.8 Flash）",
    "你是「使用者側寫分析師」",
    "你是「自我畫像執筆模式」",
    "你正在參加「多模型助手每日睡前圓桌討論」",
    "【助手空間聊天室】",
)


def _normalize_workspace_uri(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("file://"):
        parsed = urlparse(s)
        path = unquote(parsed.path or "")
        if os.name == "nt" and len(path) >= 3 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        return str(Path(path)) if path else ""
    if os.name == "nt" and len(s) >= 3 and s[0] == "/" and s[2] == ":":
        s = s[1:]
    return str(Path(s))


def _workspace_label(ws_path: str) -> str:
    if not ws_path:
        return "未分類工作區"
    p = Path(ws_path)
    return p.name or ws_path


def _peek_first_user_title(session_id: str) -> str:
    """Fast head-scan of transcript.jsonl for a readable fallback title."""
    if not SAFE_SESSION_RE.match(session_id or ""):
        return ""
    tpath = BRAIN_ROOT / session_id / ".system_generated" / "logs" / "transcript.jsonl"
    if tpath.is_symlink() or not tpath.is_file():
        return ""
    try:
        with tpath.open("r", encoding="utf-8", errors="replace") as f:
            for i, raw_line in enumerate(f):
                if i > 40:
                    break
                if '"USER_INPUT"' not in raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") != "USER_INPUT":
                    continue
                content = str(obj.get("content") or "")
                m = USER_REQ_RE.search(content)
                text = (m.group(1) if m else content.split("<ADDITIONAL_METADATA>")[0]).strip()
                first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
                if first_line and first_line.lower() not in GENERIC_TITLES:
                    return first_line[:60]
    except OSError:
        pass
    return ""


class SessionsStore:
    """Read-only index over Antigravity's DB + safe local overlay for rename/pin/archive/delete."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.meta_path = self.data_dir / "sessions_meta.json"
        self._lock = threading.Lock()
        self._title_cache: dict[str, str] = {}
        self._last_model_cache: dict[str, tuple[int, int, str, bool]] = {}
        self._meta: dict[str, Any] = self._load_meta()

    def _load_meta(self) -> dict[str, Any]:
        default = {"titles": {}, "pinned": [], "archived": [], "deleted": [], "sessionPrefs": {}, "customOrder": {}}
        if not self.meta_path.is_file():
            return default
        try:
            raw = json.loads(self.meta_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw_ord = raw.get("customOrder")
                custom_order = {
                    str(k): [str(x) for x in v if isinstance(x, str)]
                    for k, v in (raw_ord.items() if isinstance(raw_ord, dict) else [])
                    if isinstance(v, list)
                }
                return {
                    "titles": dict(raw.get("titles") or {}),
                    "pinned": list(dict.fromkeys(raw.get("pinned") or [])),
                    "archived": list(dict.fromkeys(raw.get("archived") or [])),
                    "deleted": list(dict.fromkeys(raw.get("deleted") or [])),
                    "sessionPrefs": dict(raw.get("sessionPrefs") or {}),
                    "customOrder": custom_order,
                }
        except Exception:
            pass
        return default

    def get_meta(self, session_id: str) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        if not sid:
            return {}
        with self._lock:
            custom_title = str((self._meta.get("titles") or {}).get(sid) or "").strip()
            cached_title = str(self._title_cache.get(sid) or "").strip()
            pinned = sid in (self._meta.get("pinned") or [])
            archived = sid in (self._meta.get("archived") or [])
            prefs = dict((self._meta.get("sessionPrefs") or {}).get(sid) or {})
        return {
            "sessionId": sid,
            "customTitle": custom_title,
            "title": custom_title or cached_title,
            "pinned": pinned,
            "archived": archived,
            "prefs": prefs,
        }

    def apply_custom_order(self, section: str, items: list[dict[str, Any]], id_key: str = "sessionId") -> list[dict[str, Any]]:
        """Apply persisted manual drag-and-drop order for a sidebar section while keeping brand-new items on top."""
        with self._lock:
            order_list = list((self._meta.get("customOrder") or {}).get(section) or [])
        if not order_list or len(items) <= 1:
            return items
        rank = {sid: idx for idx, sid in enumerate(order_list)}
        unlisted = [it for it in items if str(it.get(id_key) or "") not in rank]
        listed = [it for it in items if str(it.get(id_key) or "") in rank]
        listed.sort(key=lambda it: rank[str(it.get(id_key) or "")])
        return unlisted + listed

    def reorder(
        self,
        section: str,
        order: list[str],
        *,
        pin_session_id: str = "",
        pinned: bool | None = None,
    ) -> dict[str, Any]:
        sec = str(section or "").strip()[:240]
        if not sec:
            raise ValueError("Missing section")
        clean_order: list[str] = []
        seen: set[str] = set()
        id_rx = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
        for sid in order or []:
            s = str(sid or "").strip()[:260]
            if not s or s in seen:
                continue
            if sec in ("__sections__", "__claude_sections__") or id_rx.match(s):
                seen.add(s)
                clean_order.append(s)
        with self._lock:
            co = self._meta.setdefault("customOrder", {})
            co[sec] = clean_order[:400]
            if pin_session_id and SAFE_SESSION_RE.match(pin_session_id) and pinned is not None:
                arr = [x for x in self._meta["pinned"] if x != pin_session_id]
                if pinned:
                    arr.insert(0, pin_session_id)
                self._meta["pinned"] = arr
            self._save_meta_locked()
        return {"ok": True, "section": sec, "order": clean_order}

    def get_section_order(self, key: str = "__sections__") -> list[str]:
        with self._lock:
            return list((self._meta.get("customOrder") or {}).get(key) or [])

    def get_session_prefs(self, session_id: str) -> dict[str, str]:
        if not SAFE_SESSION_RE.match(session_id or ""):
            return {}
        with self._lock:
            prefs = self._meta.get("sessionPrefs", {}).get(session_id)
            return dict(prefs) if isinstance(prefs, dict) else {}

    def set_session_pref(self, session_id: str, config_id: str, value: str) -> dict[str, Any]:
        if not SAFE_SESSION_RE.match(session_id or ""):
            raise ValueError("Invalid sessionId")
        cid = str(config_id or "").strip()
        val = str(value or "").strip()
        if not cid or not val:
            return {"ok": False}
        with self._lock:
            sp = self._meta.setdefault("sessionPrefs", {})
            cur = dict(sp.get(session_id) or {})
            cur[cid] = val
            cur["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            sp[session_id] = cur
            self._save_meta_locked()
        return {"ok": True, "sessionId": session_id, "prefs": cur}

    def _peek_last_raw_model(self, session_id: str) -> tuple[str, bool]:
        """Cached 128 KB tail-scan of transcript.jsonl -> (raw_model, fully_scanned)."""
        if not SAFE_SESSION_RE.match(session_id or ""):
            return ("", True)
        tpath = BRAIN_ROOT / session_id / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            if tpath.is_symlink() or not tpath.is_file():
                return ("", True)
            st = tpath.stat()
        except OSError:
            return ("", True)
        with self._lock:
            cached = self._last_model_cache.get(session_id)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return (cached[2], cached[3])
        found = ""
        fully_scanned = st.st_size <= 131072
        try:
            read_bytes = min(st.st_size, 131072)
            with tpath.open("rb") as f:
                if st.st_size > read_bytes:
                    f.seek(st.st_size - read_bytes)
                chunk = f.read(read_bytes).decode("utf-8", errors="replace")
            for raw_line in reversed(chunk.splitlines()):
                if '"PLANNER_RESPONSE"' not in raw_line or '"model"' not in raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") == "PLANNER_RESPONSE" and obj.get("model"):
                    found = str(obj["model"])
                    break
        except Exception:
            pass
        with self._lock:
            self._last_model_cache[session_id] = (st.st_mtime_ns, st.st_size, found, fully_scanned)
        return (found, fully_scanned)

    def peek_last_model(self, session_id: str) -> tuple[str, str]:
        """Tail-scan transcript.jsonl for last PLANNER_RESPONSE model -> (acp_model_id, thought_level)."""
        if not SAFE_SESSION_RE.match(session_id or ""):
            return ("", "")
        tpath = BRAIN_ROOT / session_id / ".system_generated" / "logs" / "transcript.jsonl"
        if not tpath.is_file():
            return ("", "")
        try:
            size = tpath.stat().st_size
            read_bytes = min(size, 131072)
            with tpath.open("rb") as f:
                if size > read_bytes:
                    f.seek(size - read_bytes)
                chunk = f.read(read_bytes).decode("utf-8", errors="replace")
            for raw_line in reversed(chunk.splitlines()):
                if '"PLANNER_RESPONSE"' not in raw_line or '"model"' not in raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") == "PLANNER_RESPONSE" and obj.get("model"):
                    from analytics_engine import normalize_acp_model_id
                    return normalize_acp_model_id(str(obj["model"]))
        except Exception:
            pass
        return ("", "")

    def _save_meta_locked(self) -> None:
        tmp = self.meta_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._meta, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.meta_path)

    def _read_db_rows(self) -> list[dict[str, Any]]:
        if not SUMMARIES_DB.is_file():
            return []
        rows_out: list[dict[str, Any]] = []
        con = None
        try:
            con = sqlite3.connect(f"file:{SUMMARIES_DB}?mode=ro", uri=True, timeout=2.0)
            cur = con.execute(
                """
                SELECT conversation_id, title, preview, step_count, last_modified_time,
                       workspace_uris, parent_conversation_id, nesting_depth, source
                FROM conversation_summaries
                ORDER BY last_modified_time DESC
                LIMIT 300
                """
            )
            for r in cur.fetchall():
                sid = str(r[0] or "")
                if not SAFE_SESSION_RE.match(sid):
                    continue
                ws_list: list[str] = []
                raw_ws = r[5] or ""
                if raw_ws:
                    try:
                        parsed_ws = json.loads(raw_ws)
                        if isinstance(parsed_ws, list):
                            ws_list = [_normalize_workspace_uri(str(x)) for x in parsed_ws if x]
                    except Exception:
                        ws_list = [_normalize_workspace_uri(str(raw_ws))]
                primary_ws = ws_list[0] if ws_list else ""
                rows_out.append(
                    {
                        "sessionId": sid,
                        "rawTitle": str(r[1] or "").strip(),
                        "preview": str(r[2] or "").strip(),
                        "stepCount": int(r[3] or 0),
                        "updatedAt": str(r[4] or ""),
                        "cwd": primary_ws,
                        "workspaces": ws_list,
                        "parentId": str(r[6] or ""),
                        "nestingDepth": int(r[7] or 0),
                        "source": str(r[8] or ""),
                    }
                )
        except Exception:
            return []
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
        return rows_out

    def _resolve_display_title(self, sid: str, raw_title: str, preview: str, custom_titles: dict[str, str]) -> str:
        if sid in custom_titles and custom_titles[sid].strip():
            return custom_titles[sid].strip()
        if raw_title and raw_title.lower() not in GENERIC_TITLES:
            return raw_title
        if sid not in self._title_cache:
            peeked = _peek_first_user_title(sid)
            self._title_cache[sid] = peeked
        if self._title_cache[sid]:
            return self._title_cache[sid]
        if preview:
            return preview.splitlines()[0].strip()[:60]
        if raw_title:
            return raw_title
        return f"對話 {sid[:8]}"

    def list_tree(
        self,
        acp_sessions: list[dict[str, Any]] | None = None,
        *,
        include_archived: bool = False,
        include_subagents: bool = False,
        query: str = "",
        default_cwd: str = "",
        cat_rooms: list[dict[str, Any]] | None = None,
        analytics: Any = None,
    ) -> dict[str, Any]:
        with self._lock:
            custom_titles = dict(self._meta["titles"])
            pinned_set = set(self._meta["pinned"])
            archived_set = set(self._meta["archived"])
            deleted_set = set(self._meta["deleted"])
            session_prefs = dict(self._meta.get("sessionPrefs") or {})

        merged: dict[str, dict[str, Any]] = {}
        for row in self._read_db_rows():
            merged[row["sessionId"]] = row

        for s in acp_sessions or []:
            sid = str(s.get("sessionId") or "")
            if not SAFE_SESSION_RE.match(sid):
                continue
            cwd_norm = _normalize_workspace_uri(str(s.get("cwd") or "")) or default_cwd
            if sid not in merged:
                merged[sid] = {
                    "sessionId": sid,
                    "rawTitle": str(s.get("title") or "").strip(),
                    "preview": "",
                    "stepCount": 1,
                    "updatedAt": str(s.get("updatedAt") or ""),
                    "cwd": cwd_norm,
                    "workspaces": [cwd_norm] if cwd_norm else [],
                    "parentId": "",
                    "nestingDepth": 0,
                    "source": "acp",
                }
            else:
                if not merged[sid]["cwd"] and cwd_norm:
                    merged[sid]["cwd"] = cwd_norm
                if s.get("updatedAt") and str(merged[sid]["updatedAt"]).startswith("0001-"):
                    merged[sid]["updatedAt"] = str(s.get("updatedAt"))

        # Build subagent folder tree grouped by parentId (read-only, 0-Token)
        children_by_parent: dict[str, list[dict[str, Any]]] = {}
        roles_cache: dict[str, dict[str, Any]] = {}
        from analytics_engine import classify_model

        for sid, row in merged.items():
            if sid in deleted_set:
                continue
            pid = str(row.get("parentId") or "")
            if not pid:
                continue
            tpath = BRAIN_ROOT / sid / ".system_generated" / "logs" / "transcript.jsonl"
            if not tpath.is_file() and row["stepCount"] == 0:
                continue
            if analytics is not None and pid not in roles_cache:
                try:
                    roles_cache[pid] = analytics.get_subagent_roles_for_parent(pid)
                except Exception:
                    roles_cache[pid] = {}
            rmeta = (roles_cache.get(pid) or {}).get(sid) or {}
            parsed_sub = analytics.get_session_parsed(sid) if analytics is not None else None
            sub_model = (parsed_sub or {}).get("lastModel") or ""
            _, m_label, m_emoji, m_color = classify_model(sub_model)
            sub_tokens = sum(
                (st["in"] + st["cache"] + st["out"]) for st in ((parsed_sub or {}).get("steps") or [])
            )
            sub_status = "done"
            if tpath.is_file():
                try:
                    age = time.time() - tpath.stat().st_mtime
                    if age < 15.0:
                        sub_status = "running"
                    elif (parsed_sub or {}).get("lastStatus") == "error":
                        sub_status = "error"
                except OSError:
                    pass
            updated = str(row.get("updatedAt") or "")
            if updated.startswith("0001-") and tpath.is_file():
                try:
                    updated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(tpath.stat().st_mtime))
                except OSError:
                    updated = ""
            role_name = rmeta.get("role") or row.get("rawTitle") or _peek_first_user_title(sid) or f"子代理 {sid[:8]}"
            children_by_parent.setdefault(pid, []).append(
                {
                    "sessionId": sid,
                    "parentId": pid,
                    "role": role_name[:64],
                    "typeName": rmeta.get("typeName") or "subagent",
                    "model": m_label,
                    "modelEmoji": m_emoji,
                    "modelColor": m_color,
                    "stepCount": int(row.get("stepCount") or len((parsed_sub or {}).get("steps") or [])),
                    "totalTokens": sub_tokens,
                    "status": sub_status,
                    "updatedAt": updated,
                }
            )
        for pid, clist in children_by_parent.items():
            clist.sort(key=lambda x: x.get("updatedAt") or "", reverse=True)

        cat_room_list: list[dict[str, Any]] = []
        cat_sids: set[str] = set()
        for r in cat_rooms or []:
            rc = dict(r)
            rsid = str(rc.get("sessionId") or "")
            if rsid:
                cat_sids.add(rsid)
                if rsid in merged:
                    rc["cwd"] = merged[rsid].get("cwd") or default_cwd
                    rc["updatedAt"] = merged[rsid].get("updatedAt") or rc.get("lastDiaryAt") or ""
                    rc["stepCount"] = merged[rsid].get("stepCount") or 0
                else:
                    rc["cwd"] = default_cwd
                    rc["updatedAt"] = rc.get("lastDiaryAt") or ""
                rc["children"] = children_by_parent.get(rsid, [])
            else:
                rc["cwd"] = default_cwd
                rc["updatedAt"] = rc.get("lastDiaryAt") or ""
                rc["children"] = []
            cat_room_list.append(rc)

        q = (query or "").strip().lower()
        items: list[dict[str, Any]] = []
        archived_count = 0

        for sid, row in merged.items():
            if sid in deleted_set or sid in cat_sids:
                continue
            is_subagent = bool(row["parentId"]) or row["nestingDepth"] > 0
            if is_subagent and not include_subagents:
                continue
            # Filter out empty ghost records from one-shot print commands
            tpath = BRAIN_ROOT / sid / ".system_generated" / "logs" / "transcript.jsonl"
            is_ghost = row["stepCount"] == 0 and str(row["updatedAt"]).startswith("0001-") and not tpath.is_file()
            if is_ghost:
                continue

            if sid not in self._title_cache:
                self._title_cache[sid] = _peek_first_user_title(sid)
            if any(self._title_cache[sid].startswith(pref) for pref in INTERNAL_PROMPT_PREFIXES):
                continue

            is_archived = sid in archived_set
            if is_archived:
                archived_count += 1
                if not include_archived:
                    continue

            display_title = self._resolve_display_title(sid, row["rawTitle"], row["preview"], custom_titles)
            ws_path = row["cwd"] or default_cwd
            ws_name = _workspace_label(ws_path)
            updated = str(row["updatedAt"] or "")
            if updated.startswith("0001-") and tpath.is_file():
                try:
                    updated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(tpath.stat().st_mtime))
                except OSError:
                    updated = ""

            child_list = children_by_parent.get(sid, [])
            if q:
                child_hay = " ".join(c["role"] for c in child_list)
                hay = f"{display_title} {row['preview']} {ws_name} {ws_path} {sid} {child_hay}".lower()
                if q not in hay:
                    continue

            sp = session_prefs.get(sid) or {}
            saved_model = str(sp.get("model") or "")
            if not saved_model:
                peeked_model, fully_scanned = self._peek_last_raw_model(sid)
                if peeked_model:
                    saved_model = peeked_model
                elif not fully_scanned and analytics is not None:
                    ps = analytics.get_session_parsed(sid)
                    if ps and ps.get("lastModel"):
                        saved_model = str(ps["lastModel"])
            _, m_label, m_emoji, m_color = classify_model(saved_model) if saved_model else ("", "", "", "")

            items.append(
                {
                    "sessionId": sid,
                    "title": display_title,
                    "rawTitle": row["rawTitle"],
                    "customTitle": custom_titles.get(sid),
                    "preview": row["preview"][:140],
                    "cwd": ws_path,
                    "workspaceName": ws_name,
                    "updatedAt": updated,
                    "stepCount": row["stepCount"],
                    "pinned": sid in pinned_set,
                    "archived": is_archived,
                    "isSubagent": is_subagent,
                    "savedModel": saved_model,
                    "modelLabel": m_label,
                    "modelEmoji": m_emoji,
                    "modelColor": m_color,
                    "children": child_list,
                }
            )

        items.sort(key=lambda x: (not x["pinned"], x["updatedAt"] or ""), reverse=False)
        # Sort pinned first, then updatedAt descending within pinned and unpinned, then apply manual drag order
        pinned_items = sorted([x for x in items if x["pinned"]], key=lambda x: x["updatedAt"] or "", reverse=True)
        pinned_items = self.apply_custom_order("pinned", pinned_items, "sessionId")
        normal_items = sorted([x for x in items if not x["pinned"]], key=lambda x: x["updatedAt"] or "", reverse=True)
        normal_items = self.apply_custom_order("all", normal_items, "sessionId")
        cat_room_list = self.apply_custom_order("cat_rooms", cat_room_list, "catId")
        ordered = pinned_items + normal_items

        groups_map: dict[str, dict[str, Any]] = {}
        for item in normal_items:
            key = item["cwd"] or "__default__"
            if key not in groups_map:
                groups_map[key] = {
                    "cwd": item["cwd"],
                    "name": item["workspaceName"],
                    "sessions": [],
                    "latestAt": item["updatedAt"],
                }
            groups_map[key]["sessions"].append(item)
            if (item["updatedAt"] or "") > (groups_map[key]["latestAt"] or ""):
                groups_map[key]["latestAt"] = item["updatedAt"]

        groups = sorted(groups_map.values(), key=lambda g: g["latestAt"] or "", reverse=True)
        for g in groups:
            g_sec = "group:" + (g["cwd"] or "__default__")
            g["sessions"] = self.apply_custom_order(g_sec, g["sessions"], "sessionId")

        with self._lock:
            sec_order = list((self._meta.get("customOrder") or {}).get("__sections__") or [])

        return {
            "ok": True,
            "sessions": ordered,
            "pinned": pinned_items,
            "catRooms": cat_room_list,
            "groups": groups,
            "sectionOrder": sec_order,
            "total": len(ordered),
            "archivedCount": archived_count,
        }

    def rename(self, session_id: str, title: str) -> dict[str, Any]:
        if not SAFE_SESSION_RE.match(session_id or ""):
            raise ValueError("Invalid sessionId")
        clean = (title or "").strip()[:120]
        with self._lock:
            if clean:
                self._meta["titles"][session_id] = clean
            else:
                self._meta["titles"].pop(session_id, None)
            self._save_meta_locked()
        return {"ok": True, "sessionId": session_id, "title": clean}

    def set_pinned(self, session_id: str, pinned: bool) -> dict[str, Any]:
        if not SAFE_SESSION_RE.match(session_id or ""):
            raise ValueError("Invalid sessionId")
        with self._lock:
            arr = [x for x in self._meta["pinned"] if x != session_id]
            if pinned:
                arr.insert(0, session_id)
            self._meta["pinned"] = arr
            self._save_meta_locked()
        return {"ok": True, "sessionId": session_id, "pinned": pinned}

    def set_archived(self, session_id: str, archived: bool) -> dict[str, Any]:
        if not SAFE_SESSION_RE.match(session_id or ""):
            raise ValueError("Invalid sessionId")
        with self._lock:
            arr = [x for x in self._meta["archived"] if x != session_id]
            if archived:
                arr.append(session_id)
                self._meta["pinned"] = [x for x in self._meta["pinned"] if x != session_id]
            self._meta["archived"] = arr
            self._save_meta_locked()
        return {"ok": True, "sessionId": session_id, "archived": archived}

    def delete(self, session_id: str, purge_disk: bool = False) -> dict[str, Any]:
        if not SAFE_SESSION_RE.match(session_id or ""):
            raise ValueError("Invalid sessionId")
        purged_paths: list[str] = []
        if purge_disk:
            brain_raw = BRAIN_ROOT / session_id
            if not brain_raw.is_symlink():
                brain_target = brain_raw.resolve()
                if BRAIN_ROOT.resolve() in brain_target.parents and brain_target.is_dir():
                    shutil.rmtree(brain_target, ignore_errors=True)
                    purged_paths.append(str(brain_target))
            conv_raw = CONVERSATIONS_ROOT / f"{session_id}.pb"
            if not conv_raw.is_symlink():
                conv_pb = conv_raw.resolve()
                if CONVERSATIONS_ROOT.resolve() in conv_pb.parents and conv_pb.is_file():
                    try:
                        conv_pb.unlink()
                        purged_paths.append(str(conv_pb))
                    except OSError:
                        pass
        with self._lock:
            if session_id not in self._meta["deleted"]:
                self._meta["deleted"].append(session_id)
            self._meta["pinned"] = [x for x in self._meta["pinned"] if x != session_id]
            self._meta["archived"] = [x for x in self._meta["archived"] if x != session_id]
            self._meta["titles"].pop(session_id, None)
            self._meta.get("sessionPrefs", {}).pop(session_id, None)
            self._save_meta_locked()
        return {"ok": True, "sessionId": session_id, "purged": purge_disk, "purgedPaths": purged_paths}
