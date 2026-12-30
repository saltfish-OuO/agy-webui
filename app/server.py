"""AGY WebUI v0.15.0 (v2) HTTP server with durable turn delivery — modular, extensible, zero external deps."""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import queue
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

# Prevent agy CLI background auto-updater from spawning hourly console windows on Windows.
os.environ.setdefault("AGY_CLI_DISABLE_AUTO_UPDATE", "true")

from app import restart
from app.briefings import Briefings
from app.atlas import Atlas
from app.desktop import account_console, open_workspace
from app import session_usage, insights, attachments, library
from app.delivery import Delivery
from app.providers.acp_client import AcpPool, _build_cmd
from app.providers.native_claude import NativeClaudeEngine, find_claude_binary
from app.providers.native_codex import ACCESS, access_option
from app.review import explain_request
from app.btw import run_btw_explain, run_btw_verify
from app.capabilities import detect_capabilities, update_local_llm_url
from app.providers.sessions_index import history_revision, pinned_context
from app.providers.quota import get_agy_quota, get_codex_quota, get_strata_quota, invalidate_codex_account
from app.providers.sessions_index import (
    agy_tail_position, agy_turn_reports,
    delete_agy_session,
    list_agy_sessions,
    list_codex_sessions,
    read_agy_history,
    read_codex_history,
)
from app.providers.strata import StrataProvider
from app.emojis import EmojiStore
from app.upgrade import load as load_upgrade
from app.session_meta import SessionMetaStore
from app.workspaces import DATA_DIR, WorkspaceManager

WEB_DIR = APP_ROOT / "web"
CSRF_TOKEN = secrets.token_hex(24)
HOST = os.environ.get("AGY_WEBUI_HOST", "127.0.0.1").strip() or "127.0.0.1"
PORT = 7865


def _parse_allow_hosts(extra: list[str] | None = None) -> set[str]:
    raw_items = re.split(r"[,\s]+", os.environ.get("AGY_ALLOW_HOSTS", ""))
    if extra:
        raw_items.extend(extra)
    out: set[str] = set()
    for item in raw_items:
        s = item.strip().lower()
        if not s:
            continue
        if "://" in s:
            s = urllib.parse.urlsplit(s).netloc or s
        s = s.strip("/")
        if s:
            out.add(s)
    return out


EXTRA_ALLOWED_HOSTS: set[str] = _parse_allow_hosts()


def _loopback_netlocs(server_port: int) -> set[str]:
    allowed = {
        f"127.0.0.1:{server_port}",
        f"localhost:{server_port}",
        f"[::1]:{server_port}",
    }
    if server_port == 80:
        allowed.update({"127.0.0.1", "localhost", "[::1]"})
    return allowed


def _allowed_netlocs(server_port: int, extra: set[str] | None = None) -> set[str]:
    allowed = _loopback_netlocs(server_port)
    if HOST not in ("", "0.0.0.0", "::", "127.0.0.1", "localhost", "::1"):
        lit = f"[{HOST}]" if ":" in HOST and not HOST.startswith("[") else HOST
        allowed.add(f"{lit.lower()}:{server_port}")
    for entry in (EXTRA_ALLOWED_HOSTS if extra is None else extra):
        h = entry.strip().lower()
        if not h:
            continue
        if h.startswith("["):
            allowed.add(h if "]:" in h else f"{h}:{server_port}")
        elif ":" in h:
            allowed.add(h)
        else:
            allowed.add(f"{h}:{server_port}")
            if server_port == 80:
                allowed.add(h)
    return allowed

WS_MGR = WorkspaceManager(DATA_DIR)
try:
    IMPORTED = load_upgrade(DATA_DIR)
except (ValueError, OSError, RuntimeError) as exc:
    print(f"略過無法讀取的升級資料，請檢查 data/upgrade_v014.json。{exc}", file=sys.stderr)
    IMPORTED = {}
META = SessionMetaStore(DATA_DIR, IMPORTED)
EMOJIS = EmojiStore(DATA_DIR, IMPORTED)
BRIEFINGS = Briefings(DATA_DIR)
ATLAS = Atlas(DATA_DIR)
ACP_POOL = AcpPool()
STRATA = StrataProvider(DATA_DIR, api_key=os.environ.pop("AGY_LOCAL_LLM_API_KEY", ""))
CLAUDE = NativeClaudeEngine(DATA_DIR)
DISPATCH_LOG: list[dict[str, Any]] = []


# Temporary selections expire with the service. Saved access requires separate consent.
_ACCESS = {}


def _access_for(sid, cwd, provider="codex"):
    if META.remembers_full(sid, cwd, provider):
        return "full_saved"
    return _ACCESS.get((provider, sid, cwd), "ask")


def _worker(prov, sid, cwd):
    proc = ACP_POOL.get(prov, sid)
    if prov == "codex" and (not proc.session_id or not proc._alive or (proc.cwd and Path(proc.cwd) != Path(cwd))):
        proc.access = _access_for(sid, cwd)
    return proc


_REMOVING = set()  # protected by inbox().changed


def _key(prov, sid):
    if prov not in ("agy", "codex", "claude", "strata") or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", sid):
        raise ValueError("對話識別碼錯誤")
    return f"{prov}:{sid}"


def _stream(key, payload, stopping):
    prov, sid = key.split(":", 1)
    cwd = payload["cwd"]
    try:
        if WS_MGR.get_session_cwd(prov, sid, cwd) != cwd:
            raise ValueError("原工作區已變更")
    except Exception as exc:
        yield {"type": "error", "error": str(exc), "failed": True}
        return
    if stopping():
        yield {"type": "done", "stopReason": "cancelled"}
        return
    text, images = payload["text"], payload["images"]
    if prov == "strata":
        options = {"settings": payload["localSettings"]} if payload.get("localSettings") else {}
        for ev in STRATA.stream_chat(sid, cwd, text, payload["thinking"], images, **options):
            if ev["type"] not in ("done", "error") and stopping():
                yield {"type": "done", "stopReason": "cancelled"}
                return
            yield ev
        return
    if prov == "claude":
        for ev in CLAUDE.stream_chat(sid, cwd, text, images, stopping):
            yield ev
        return

    if (prov == "codex" and payload.get("telemetry") and not text.lstrip().startswith("/")
            and not text.startswith(("[系統狀態]", "[系統狀態 · AGY-v2]"))):
        try:
            header = session_usage.status(session_usage.snapshot(sid, lambda: get_codex_quota(allow_history=False)))
            text = header + "\n---\n" + text
        except (OSError, ValueError, TypeError, OverflowError):
            pass  # A missing counter must never drop the original message.
    blocks = [{"type": "text", "text": text}] if text else []
    blocks.extend({"type": "image", "data": i["data"], "mimeType": i["mimeType"]} for i in images)
    proc = _worker(prov, sid, cwd)
    if prov == "agy":
        offset = agy_tail_position(sid)
        latest_usage = {}
        seen_compact = seen_counts = False
        auto = _access_for(sid, cwd, prov) in ("full", "full_saved")
        events = proc.stream_prompt(cwd, sid, blocks, stopping, auto_approve=auto)
    else:
        events = proc.stream_prompt(cwd, sid, blocks, stopping)
    sent = cancelling = False
    while True:
        if sent and not cancelling and stopping():
            try:
                proc.cancel()
                cancelling = True
            except Exception as exc:
                yield {"type": "cancel_error", "error": str(exc)}
        try:
            ev = events.get(timeout=.1)
        except queue.Empty:
            continue
        if ev["type"] == "sent":
            sent = True
        if prov == "agy":
            if ev["type"] == "usage":
                latest_usage = ev.get("stats") or {}
                seen_counts |= latest_usage.get("inputTokens") is not None
            elif ev["type"] == "compacted":
                seen_compact = True
            elif (ev["type"] == "done" and not cancelling and
                  ev.get("stopReason") not in ("cancelled", "canceled") and
                  not seen_counts):
                # ACP reports the window, the local transcript supplies per-call counts.
                reports = agy_turn_reports(sid, offset, text, latest_usage.get("ctxUsed"))
                for report in reports:
                    if report["type"] == "compacted":
                        if seen_compact:
                            continue
                    elif latest_usage.get("ctxMax"):
                        report["stats"]["ctxMax"] = latest_usage["ctxMax"]
                    yield report
        yield ev
        if ev["type"] in ("done", "error"):
            return


# Lazily open the inbox after binding the HTTP port, never at import time.
_INBOX = None
_INBOX_LOCK = threading.Lock()


def inbox():
    global _INBOX
    with _INBOX_LOCK:
        if _INBOX is None:
            _INBOX = Delivery(DATA_DIR / "delivery.sqlite3", _stream)
        return _INBOX


def _grouped_sessions() -> dict[str, Any]:
    workspaces = WS_MGR.list_workspaces()
    default_cwd = str(APP_ROOT)
    bindings = WS_MGR.bindings()
    meta = META.snapshot()
    retained = meta["archived"] | meta["restored"] | meta["pinned"] | set(meta["categories"])
    def keep(provider):
        return {key.partition(":")[2] for key in retained if key.startswith(provider+":")}
    raw_sessions = (
        list_agy_sessions(default_cwd, keep("agy"))
        + list_codex_sessions(default_cwd, keep("codex"))
        + CLAUDE.list_sessions(default_cwd, keep("claude"))
        + STRATA.list_sessions()
    )

    # Native providers need not publish an empty session until its first turn.
    indexed = {(s["provider"], s["id"]) for s in raw_sessions}
    for workspace in workspaces:
        provider, sid = workspace.get("provider"), workspace.get("sessionId")
        if provider and sid and (provider, sid) not in indexed:
            raw_sessions.append({"provider": provider, "id": sid, "cwd": workspace["path"],
                                 "title": workspace["name"], "updatedAt": workspace["createdAt"]})

    all_sessions: list[dict[str, Any]] = []
    for s in raw_sessions:
        k = f"{s['provider']}:{s['id']}"
        if k in meta["deleted"]:
            continue
        if k in meta["titles"]:
            s["title"] = meta["titles"][k]
        s["pinned"] = k in meta["pinned"]
        s["archived"] = k in meta["archived"]
        s["category"] = meta["categories"].get(k,"")
        all_sessions.append(s)

    all_sessions.sort(key=lambda s: (not s.get("pinned", False), str(s.get("updatedAt") or "")), reverse=False)
    pinned_first = sorted([s for s in all_sessions if s.get("pinned")], key=lambda s: s.get("updatedAt") or "", reverse=True)
    normal = sorted([s for s in all_sessions if not s.get("pinned")], key=lambda s: s.get("updatedAt") or "", reverse=True)
    rank_pins = {k:i for i,k in enumerate(meta["pinOrder"])}
    for s in pinned_first:
        s["pinRank"]=rank_pins.get(f"{s['provider']}:{s['id']}",999999)
    pinned_first.sort(key=lambda s:s["pinRank"])
    ordered = pinned_first + normal

    # A private session directory is its execution boundary, not its sidebar group.
    by_ws: dict[str, dict[str, Any]] = {}
    hidden = WS_MGR.hidden_keys()
    homes = {}
    independent = dict(id="independent", kind="independent", name="獨立對話", path="", sessions=[])
    for w in workspaces:
        if w["kind"] == "session":
            homes[(w["provider"], w["sessionId"])] = w
            continue
        key = os.path.normcase(w["path"])
        if key not in hidden:
            by_ws[key] = {**w, "sessions": [], "registered": True}

    discovered_roots: list[str] = []
    for s in ordered:
        try:
            cwd = WS_MGR.get_session_cwd(s["provider"], s["id"], s.get("cwd") or default_cwd,
                                         bindings=bindings)
        except ValueError as exc:
            s["workspaceError"] = str(exc)
            cwd = bindings.get(f"{s['provider']}:{s['id']}") or bindings.get(s["id"]) or s.get("cwd") or ""
        s["cwd"] = cwd
        pair = (s["provider"], s["id"])
        if f"{pair[0]}:{pair[1]}" in bindings:
            home = homes.get(pair) or {}
            parent = by_ws.get(os.path.normcase(home.get("project") or ""))
            if not parent or not parent.get("registered"):
                parent = independent
            s["project"] = parent["path"]
            s["hasHome"] = True
            parent["sessions"].append(s)
            continue
        key = os.path.normcase(cwd)
        if cwd and key not in hidden:
            discovered_roots.append(cwd)
        if key not in by_ws:
            p = Path(cwd)
            by_ws[key] = {
                "id": f"ws_{hashlib.sha256(key.encode('utf-8')).hexdigest()[:10]}",
                "name": p.name or cwd,
                "path": cwd,
                "kind": "external",
                "hasAgentsMd": not s.get("workspaceError") and (p / "AGENTS.md").is_file(),
                "hasGeminiMd": not s.get("workspaceError") and (p / "GEMINI.md").is_file(),
                "sessions": [],
            }
        by_ws[key]["sessions"].append(s)
    WS_MGR.allow_session_roots(discovered_roots)

    custom_order = meta.get("customOrder") or {}
    groups = list(by_ws.values())
    if independent["sessions"]:
        groups.insert(0, independent)
    for g in groups:
        ord_list = custom_order.get(os.path.normcase(g["path"] or "@independent")) or []
        if ord_list and len(g["sessions"]) > 1:
            rank = {k: i for i, k in enumerate(ord_list)}
            g["sessions"].sort(key=lambda s: (not s.get("pinned", False), rank.get(f"{s['provider']}:{s['id']}", 999999)))

    return {"workspaces": groups, "totalSessions": len(ordered)}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        frame = getattr(self, "_preview_frame", False)
        self.send_header("X-Frame-Options", "SAMEORIGIN" if frame else "DENY")
        if frame:
            # Only this fixed, empty renderer allows opt-in scripts, in an opaque origin.
            policy = ("sandbox allow-scripts; frame-ancestors 'self'; default-src 'none'; "
                      "base-uri 'none'; form-action 'none'; img-src data: blob:; font-src data:; "
                      "style-src 'unsafe-inline'; script-src 'unsafe-inline'")
        elif getattr(self, "_pair_page", None):
            script = self._pair_page.split(b"<script>", 1)[1].split(b"</script>", 1)[0]
            digest = base64.b64encode(hashlib.sha256(script).digest()).decode("ascii")
            policy = ("frame-ancestors 'none'; default-src 'none'; base-uri 'none'; form-action 'none'; "
                      f"connect-src 'self'; style-src 'unsafe-inline'; script-src 'sha256-{digest}'")
        else:
            policy = ("default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; "
                      "script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; "
                      "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self' data: blob:; "
                      "worker-src 'self' blob:; frame-src 'self'")
        self.send_header("Content-Security-Policy", policy)
        super().end_headers()

    def parse_request(self):
        self._preview_frame = False
        if not super().parse_request():
            return False
        sizes = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or len(sizes) > 1
                or (sizes and not re.fullmatch(r"[0-9]{1,15}", sizes[0]))):
            self.close_connection = True
            self._send_json(dict(ok=False, error="請提供單一有效的內容長度"), 400)
            return False
        return True

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send_json(self, obj: Any, status: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        try:
            self.end_headers()
            self.wfile.write(raw)
        except ConnectionError:
            # A detached long poll must not attempt a second HTTP response.
            self.close_connection = True

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length > 16 * 1024 * 1024:
            self.close_connection = True
            raise ValueError("訊息與圖片合計超過 16 MiB，請縮小圖片")
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _check_request_origin(self, mutating: bool = False) -> bool:
        allowed = _allowed_netlocs(self.server.server_port)
        host = (self.headers.get("Host") or "").strip().lower()
        if not host or host not in allowed:
            self._send_json({"ok": False, "error": "Invalid Host header"}, 403)
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            if origin.lower() == "null":
                self._send_json({"ok": False, "error": "Origin not allowed"}, 403)
                return False
            parsed_origin = urllib.parse.urlsplit(origin)
            if parsed_origin.scheme not in ("http", "https") or parsed_origin.netloc.lower() not in allowed:
                self._send_json({"ok": False, "error": "Origin not allowed"}, 403)
                return False
        sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_site and sec_site not in ("same-origin", "none"):
            if mutating or self.path.startswith("/api/"):
                self._send_json({"ok": False, "error": "Cross-site request blocked"}, 403)
                return False
        return True

    def _local_confirmation(self) -> bool:
        # Extra allowed hosts must not gain desktop permission controls.
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return False
        local = _loopback_netlocs(self.server.server_port)
        host = (self.headers.get("Host") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip().lower()
        return host in local and origin == "http://" + host

    def _check_csrf(self) -> bool:
        token = self.headers.get("X-AGY-Token") or ""
        if not hmac.compare_digest(token.encode("utf-8"), CSRF_TOKEN.encode("utf-8")):
            self.close_connection = True
            self._send_json({"ok": False, "error": "Invalid CSRF token"}, 403)
            return False
        return True

    def _serve_file(self, path: Path) -> None:
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        # User files are returned via JSON, never as same-origin HTML or SVG.
        self._preview_frame = path == WEB_DIR / "preview-frame.html"
        if path != WEB_DIR / "index.html" and not self._preview_frame and path.suffix.lower() not in {
                ".css", ".js", ".woff2", ".txt", ".md"}:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if path.suffix.lower() == ".js":
            ctype = "application/javascript; charset=utf-8"
            raw = path.read_bytes()
        elif path.name == "index.html":
            ctype = "text/html; charset=utf-8"
            raw = path.read_text(encoding="utf-8").replace("__CSRF_TOKEN__", CSRF_TOKEN).encode("utf-8")
        else:
            ctype, _ = mimetypes.guess_type(str(path))
            raw = path.read_bytes()
            if ctype and ctype.startswith("text/"):
                ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if not self._check_request_origin(mutating=False):
            return
        parsed = urllib.parse.urlsplit(self.path)
        p = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        q1 = lambda k, d="": (qs.get(k) or [d])[0]

        try:
            if p in ("/", "/index.html"):
                self._serve_file(WEB_DIR / "index.html")
                return
            if p.startswith("/web/"):
                rel = p[len("/web/"):].strip("/")
                target = (WEB_DIR / rel).resolve()
                if WEB_DIR.resolve() not in target.parents:
                    self.send_error(403)
                    return
                self._serve_file(target)
                return
            if p == "/api/activity":
                self._send_json({"ok": True, **inbox().activity()})
                return
            if p == "/api/legacy-pins":
                from app.legacy_pins import pins
                sid=q1("sid")
                provider = q1("provider") or "agy"
                key = _key(provider, sid)
                if key in _REMOVING or key in META.snapshot()["deleted"]:
                    self._send_json(dict(ok=True, pins=[], upgradePins=[]))
                    return
                original = pins(sid) if provider == "agy" else []
                self._send_json(dict(ok=True, pins=original, upgradePins=IMPORTED.get("pins", {}).get(key, [])))
                return
            if p == "/api/analytics/atlas":
                self._send_json(ATLAS.report(BRIEFINGS))
                return
            if p == "/api/analytics/agy":
                self._send_json(insights.agy_calls(int(q1("days","7"))))
                return
            if p == "/api/analytics/hourly":
                self._send_json(insights.buckets(inbox(), int(q1("days", "7"))))
                return
            if p == "/api/context/inspect":
                prov, sid = q1("provider"), q1("sid")
                _key(prov, sid)
                WS_MGR.get_session_cwd(prov, sid, q1("cwd"))
                self._send_json(insights.inspect(prov, sid, STRATA))
                return
            if p == "/api/analytics/summary":
                self._send_json(inbox().usage_summary(int(q1("days", "7"))))
                return
            if p == "/api/system/capabilities":
                self._send_json(detect_capabilities(
                    strata=STRATA,
                    acp_pool=ACP_POOL,
                    activity=inbox().activity(),
                    build_cmd_fn=_build_cmd,
                    claude_available=bool(find_claude_binary()),
                ))
                return
            if p == "/api/health":
                self._send_json({"ok": True, "version": "0.15.0"})
                return
            if p == "/api/bootstrap":
                data = _grouped_sessions()
                data["ok"] = True
                data["version"] = "0.15.0"
                data["workspaceUploads"] = True
                data["library"] = True
                # Engine health is fetched independently via /api/quota/strata.
                self._send_json(data)
                return
            if p == "/api/workspace/tree":
                self._send_json(WS_MGR.list_tree(q1("cwd"), q1("rel")))
                return
            if p == "/api/workspace/search":
                self._send_json(WS_MGR.search_files(q1("cwd"), q1("q")))
                return
            if p == "/api/workspace/file":
                self._send_json(WS_MGR.read_file(q1("cwd"), q1("rel")))
                return
            if p.startswith("/api/quota/"):
                prov = p.split("/")[-1]
                if prov == "agy":
                    quota = get_agy_quota(force=q1("force") == "1")
                    ATLAS.sample(quota)
                    if getattr(self, "phone", False):
                        raw = quota
                        quota = {k: raw[k] for k in ("provider","plan","updatedAt","stale","source") if k in raw}
                        quota["account"] = "AGY"
                        for pool in ("gemini","claude"):
                            window = raw.get(pool)
                            if isinstance(window, dict):
                                quota[pool] = {k: window.get(k) for k in
                                               ("week","weekResetAt","fiveH","fiveHResetAt")}
                    self._send_json({"ok": True, **quota})
                elif prov == "codex":
                    quota = get_codex_quota(force=q1("force") == "1")
                    if getattr(self, "phone", False):
                        quota = {k: quota[k] for k in ("provider","plan","updatedAt","source","status",
                                  "fiveH","fiveHResetAt","week","weekResetAt") if k in quota}
                        quota["account"] = "Codex"
                    self._send_json({"ok": True, **quota})
                elif prov == "claude":
                    self._send_json({"ok": True, **CLAUDE.get_quota(force=q1("force") == "1")})
                elif prov == "strata":
                    self._send_json({"ok": True, **get_strata_quota(STRATA)})
                else:
                    self._send_json({"ok": False, "error": "unknown provider"}, 404)
                return
            if p == "/api/emojis":
                key = _key(q1("provider"), q1("sid"))
                self._send_json(EMOJIS.read(key))
                return
            if p.startswith("/api/sessions/") and p.endswith("/turns"):
                _, _, prov, sid, _ = p.strip("/").split("/")
                key = _key(prov, sid)
                if q1("messageId"):
                    self._send_json({"ok": True, "turn": inbox().status(key, q1("messageId"))})
                else:
                    self._send_json({"ok": True, **inbox().read(key, q1("cursor"), float(q1("wait", "0")))})
                return
            if p.startswith("/api/sessions/") and p.endswith("/history"):
                parts = p.strip("/").split("/")
                if len(parts) == 5:
                    prov, sid = parts[2], parts[3]
                    _key(prov, sid)
                    stats: dict[str, Any] = {}
                    if q1("around"):
                        WS_MGR.get_session_cwd(prov, sid, q1("cwd"))
                        self._send_json({"ok": True, **pinned_context(
                            prov, sid, q1("around"), q1("end"), q1("image"), q1("view"))})
                        return
                    limit = int(q1("limit", "36") or "36")
                    def _rev() -> str:
                        return CLAUDE.history_revision(sid) if prov == "claude" else history_revision(prov, sid, STRATA)
                    revision = _rev() if not q1("before") and limit == 36 else ""
                    unchanged = bool(revision and revision == q1("revision"))
                    if unchanged:
                        msgs = []
                    elif prov == "agy":
                        msgs, stats = read_agy_history(sid, limit=limit, before=q1("before"))
                    elif prov == "codex":
                        msgs, stats = read_codex_history(sid, limit=limit, before=q1("before"))
                    elif prov == "claude":
                        msgs, stats = CLAUDE.read_history(sid, limit=limit, before=q1("before"))
                    elif prov == "strata":
                        msgs = STRATA.get_history(sid)
                        stats = {"model": (msgs[-1].get("model") if msgs else None) or "local:strata"}
                        if msgs and isinstance(msgs[-1].get("stats"), dict):
                            stats.update(msgs[-1]["stats"])
                    else:
                        msgs = []
                    cwd = WS_MGR.get_session_cwd(prov, sid, q1("cwd"))
                    if revision and not unchanged and _rev() != revision:
                        revision = ""
                    if prov == "claude":
                        cfg = CLAUDE.build_config_options(sid)
                    else:
                        existing = ACP_POOL._procs.get((prov, sid))
                        cfg = existing.config_options if existing else []
                    if prov == "codex" and existing and (not existing._alive or Path(existing.cwd) != Path(cwd)):
                        cfg = []
                    if prov == "codex" and not cfg:
                        try:
                            if _build_cmd(prov)[1:] == ["app-server"]:
                                cfg = [access_option(_access_for(sid, cwd))]
                        except (RuntimeError, ValueError):
                            pass
                    self._send_json({
                        "ok": True,
                        "provider": prov,
                        "sessionId": sid,
                        "cwd": cwd,
                        "revision": revision,
                        "unchanged": unchanged,
                        "messages": msgs,
                        "stats": stats,
                        "configOptions": cfg,
                        "agyAccess": _access_for(sid, cwd, prov) if prov == "agy" else None,
                    })
                    return
            if p == "/api/dispatches":
                self._send_json({"ok": True, "dispatches": DISPATCH_LOG[:30]})
                return
            self.send_error(404)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)

    @restart.gate.mutation
    def do_POST(self) -> None:
        if not self._check_request_origin(mutating=True) or not self._check_csrf():
            return
        parsed = urllib.parse.urlsplit(self.path)
        p = parsed.path
        try:
            upload = re.fullmatch(r"/api/sessions/(agy|codex)/([a-zA-Z0-9_-]{1,80})/attachment", p)
            if upload:
                self.close_connection = True
                if not self._local_confirmation():
                    self._send_json(dict(ok=False, error="儲存原檔僅限本機桌面"), 403)
                    return
                if self.headers.get_content_type() != "application/octet-stream" or self.headers.get("Transfer-Encoding"):
                    raise ValueError("請使用原檔上傳")
                prov, sid = upload.groups()
                key = _key(prov, sid)
                if key in _REMOVING or key in META.snapshot()["deleted"]:
                    raise ValueError("對話已移除")
                qs = urllib.parse.parse_qs(parsed.query)
                cwd = WS_MGR.get_session_cwd(prov, sid, qs.get("cwd", [""])[0])
                name = urllib.parse.unquote(self.headers.get("X-File-Name", ""))
                self.connection.settimeout(60)
                self._send_json(attachments.save(WS_MGR, cwd, name, self.rfile,
                                                 int(self.headers.get("Content-Length", "0"))))
                return
            body = self._read_json()
            if p in ("/api/library/agents", "/api/library/skills", "/api/library/pins"):
                if not self._local_confirmation():
                    self._send_json(dict(error="僅限本機桌面"),403)
                    return
                from app import agent_history
                if p.endswith("/skills"):
                    cwd = body.get("cwd")
                    root = WS_MGR._resolve_root(cwd) if cwd else None
                    result = dict(skills=library.skills(root))
                else:
                    sid = str(body.get("sid") or "")
                    key = _key(str(body.get("provider") or "agy"),sid)
                    if p.endswith("/agents"):
                        result = dict(agents=agent_history.inspect(sid,body.get("child")))
                    else:
                        # Serialize the deleted check and pin writes with session removal.
                        with inbox().changed:
                            if key in _REMOVING or key in META.snapshot()["deleted"]:
                                raise ValueError("對話已移除")
                            result = library.pin_action(DATA_DIR,key,body)
                self._send_json(dict(ok=True,**result))
                return
            if p == "/api/briefings":
                if not self._local_confirmation():
                    self._send_json({"ok":False,"error":"請從本機桌面工作台操作"},403)
                    return
                self._send_json(BRIEFINGS.action(body))
                return
            if p == "/api/activity":
                self._send_json({"ok": True, **inbox().activity(body.get("limit", 0))})
                return
            if p == "/api/mobile":
                host=f"127.0.0.1:{self.server.server_port}"
                if (self.client_address[0]!="127.0.0.1" or self.headers.get("Host")!=host
                        or self.headers.get("Origin")!="http://"+host):
                    self._send_json(dict(error="僅限本機管理"),403)
                    return
                from app import mobile
                try:
                    self._send_json(mobile.manage(body,LocalServer,Handler))
                except ImportError:
                    self._send_json(dict(error="請安裝 app/requirements-mobile.txt"),503)
                return
            if p == "/api/system/local_config":
                if not self._local_confirmation():
                    self._send_json(dict(error="請從本機桌面工作台操作"), 403)
                    return
                self._send_json(update_local_llm_url(DATA_DIR, STRATA, str(body.get("localLlmUrl") or ""), inbox=inbox()))
                return
            if p == "/api/account/console":
                host = f"127.0.0.1:{self.server.server_port}"
                if (self.client_address[0] != "127.0.0.1" or self.headers.get("Host") != host or
                        self.headers.get("Origin") != "http://" + host):
                    self._send_json({"ok": False, "error": "請從本機 127.0.0.1 工作台操作"}, 403)
                    return
                account_console(body.get("provider"), body.get("action"))
                if body.get("provider") == "codex" and body.get("action") in ("login", "switch"):
                    invalidate_codex_account()
                self._send_json({"ok": True, "started": True})
                return
            if p == "/api/emojis":
                prov, sid = str(body.get("provider", "")), str(body.get("sid", ""))
                key = _key(prov, sid)
                if body.get("action") == "history":
                    WS_MGR.get_session_cwd(prov, sid, body.get("cwd", ""))
                    stats = {}
                    if prov == "strata":
                        rows = STRATA.get_history(sid)
                    else:
                        reader = read_agy_history if prov == "agy" else read_codex_history
                        rows, stats = reader(sid, limit=200, before=body.get("before", ""))
                    self._send_json({"ok": True, "nextCursor": stats.get("nextCursor"), "texts": [r["text"] for r in reversed(rows)
                        if r.get("role") == "user" and isinstance(r.get("text"), str) and len(r["text"]) <= 8000]})
                elif body.get("action") in ("remove","react","merge","add"):
                    self._send_json(EMOJIS.change(key, body))
                else:
                    raise ValueError("未知表情操作")
                return
            if p == "/api/workspaces":
                ws = WS_MGR.create_workspace(
                    name=str(body.get("name") or ""),
                    path=str(body.get("path") or ""),
                    kind=str(body.get("kind") or "managed"),
                )
                self._send_json({"ok": True, "workspace": ws})
                return
            if p == "/api/workspaces/rename":
                self._send_json(WS_MGR.rename_workspace(str(body.get("path") or ""), str(body.get("name") or "")))
                return
            if p == "/api/workspaces/remove":
                self._send_json(WS_MGR.remove_workspace(str(body.get("path") or "")))
                return
            if p == "/api/workspaces/reorder":
                self._send_json(WS_MGR.reorder_workspaces(body.get("paths") or []))
                return
            if p == "/api/sessions/reorder":
                if body.get("cwd")=="@pinned":
                    META.order_pins(body.get("keys"))
                else:
                    META.set_order(os.path.normcase(str(body.get("cwd") or "")), body.get("keys") or [])
                self._send_json({"ok": True})
                return
            if p == "/api/workspace/init_rules":
                self._send_json(WS_MGR.ensure_rules_files(str(body.get("cwd") or "")))
                return
            if p == "/api/workspace/file":
                self._send_json(WS_MGR.write_file(str(body.get("cwd") or ""), str(body.get("rel") or ""), str(body.get("content") or "")))
                return
            if p == "/api/workspace/create":
                self._send_json(WS_MGR.create_entry(
                    str(body.get("cwd") or ""),
                    str(body.get("rel") or ""),
                    str(body.get("name") or ""),
                    str(body.get("kind") or "file"),
                ))
                return
            if p == "/api/workspace/open":
                self._send_json(WS_MGR.open_explorer(str(body.get("cwd") or "")))
                return
            if p == "/api/sessions/create":
                prov = str(body.get("provider") or "agy")
                # The project is only a reference. It never owns the conversation.
                project = str(body.get("project") or body.get("cwd") or "")
                if project:
                    projects = {os.path.normcase(w["path"]): w["path"]
                                for w in WS_MGR.list_workspaces() if w["kind"] != "session"}
                    project = projects.get(os.path.normcase(project))
                    if not project:
                        raise ValueError("請選擇已登記的專案")
                home = WS_MGR.new_home(prov)
                cwd = str(home)
                if prov == "strata":
                    rec = STRATA.create_session(cwd, str(body.get("title") or "本地對話"))
                    WS_MGR.bind_home(prov, rec["id"], home, project)
                    self._send_json({"ok": True, "session": dict(rec, project=project, hasHome=True), "configOptions": []})
                    return
                if prov == "claude":
                    rec = CLAUDE.create_session(cwd, str(body.get("title") or "新對話 (CLAUDE)"))
                    WS_MGR.bind_home(prov, rec["id"], home, project)
                    self._send_json({
                        "ok": True,
                        "session": dict(rec, project=project, hasHome=True),
                        "configOptions": CLAUDE.build_config_options(rec["id"]),
                    })
                    return
                tmp_key = f"new_{time.time_ns()}"
                proc = ACP_POOL.get(prov, tmp_key)
                info = proc.open_session(cwd, "")
                sid = info["sessionId"]
                ACP_POOL.rebind(prov, tmp_key, sid)
                WS_MGR.bind_home(prov, sid, home, project)
                self._send_json({
                    "ok": True,
                    "session": {
                        "id": sid,
                        "provider": prov,
                        "title": f"新對話 ({prov.upper()})",
                        "project": project, "hasHome": True,
                        "cwd": cwd,
                        "updatedAt": time.strftime("%Y-%m-%d %H:%M"),
                    },
                    "configOptions": info.get("configOptions") or [],
                })
                return
            if p in ("/api/strata/explain", "/api/btw/explain"):
                agy_cmd: list[str] = []
                try:
                    agy_cmd = _build_cmd("agy")
                except Exception:
                    agy_cmd = []
                cwd = ""
                if str(body.get("engine") or "").strip().lower() == "cloud" and body.get("cwd"):
                    cwd = str(WS_MGR._resolve_root(body["cwd"]))
                res = run_btw_explain(STRATA, body, agy_cmd=agy_cmd, cwd=cwd)
                self._send_json(res, 200)
                return
            if p == "/api/btw/verify":
                if body.get("webConfirmed") is not True:
                    self._send_json({"ok": False, "error": "請先確認將搜尋詞送至公開搜尋服務"}, 403)
                    return
                res = run_btw_verify(STRATA, body)
                self._send_json(res, 200)
                return
            if p.startswith("/api/sessions/"):
                parts = p.strip("/").split("/")
                if len(parts) == 5:
                    prov, sid, action = parts[2], parts[3], parts[4]
                    key = _key(prov, sid)
                    if key in _REMOVING:
                        raise ValueError("正在移除此對話")
                    cwd = "" if action in ("meta", "cancel", "permission", "explain_permission", "resume", "clear", "withdraw", "promote", "draft", "discard_draft") else WS_MGR.get_session_cwd(prov, sid, str(body.get("cwd") or ""))
                    if action == "forward":
                        if not self._local_confirmation() or prov not in ("agy","codex","claude"):
                            raise ValueError("請在桌面選擇可讀取工作區的引擎")
                        path = WS_MGR.save_forward(cwd,body.get("text"))
                        self._send_json({"ok":True,"path":str(path)})
                        return
                    if action == "project":
                        if not isinstance(body.get("project"), str):
                            raise ValueError("請指定關聯專案")
                        WS_MGR.set_project(prov, sid, body["project"])
                        self._send_json({"ok": True})
                        return
                    if action == "meta":
                        if "archived" in body or "category" in body:
                            META.organize(prov,sid,body)
                        if "title" in body:
                            META.set_title(prov, sid, str(body.get("title") or ""))
                        if "pinned" in body:
                            META.set_pinned(prov, sid, bool(body.get("pinned")))
                        self._send_json({"ok": True})
                        return
                    if action == "attach":
                        if prov == "strata":
                            self._send_json({"ok": True, "configOptions": []})
                            return
                        if prov == "claude":
                            self._send_json({"ok": True, "sessionId": sid, "configOptions": CLAUDE.build_config_options(sid)})
                            return
                        info = _worker(prov, sid, cwd).open_session(cwd, sid)
                        self._send_json({"ok": True, "sessionId": info["sessionId"], "configOptions": info.get("configOptions") or []})
                        return
                    if action == "config":
                        option, value = str(body.get("configId") or ""), str(body.get("value") or "")
                        if prov == "claude":
                            if option == "permission_mode" and value == "bypassPermissions":
                                if body.get("confirmFull") is not True or not self._local_confirmation():
                                    raise ValueError("請從本機工作台確認略過全部權限檢查（bypassPermissions）")
                            opts = CLAUDE.set_config(sid, option, value, cwd=cwd)
                            self._send_json({"ok": True, "configOptions": opts})
                            return
                        agy_access = option == "agy_access"
                        if agy_access and (prov != "agy" or value not in ("ask", "full", "full_saved")):
                            raise ValueError("無效的 AGY 放行設定")
                        if (agy_access or option == "access") and value in ("full", "full_saved"):
                            if value == "full_saved" and ((not agy_access and prov != "codex") or body.get("rememberFull") is not True):
                                raise ValueError("請明確確認記住此對話的全部放行權限")
                            if body.get("confirmFull") is not True or not self._local_confirmation():
                                raise ValueError("請從本機工作台確認這串對話的全部放行權限")
                        # AGY approval is a workbench policy. Never send a synthetic mode to the CLI.
                        proc = None if agy_access else _worker(prov, sid, cwd)
                        if proc is not None:
                            proc.open_session(cwd, sid)
                        if agy_access or (proc.native and option == "access"):
                            box = inbox()
                            with box.changed:
                                if key in box.workers or box._queue(key) or box._hold(key):
                                    raise ValueError("請先結束執行中、排隊或待核對的回合再切換權限")
                                if (not agy_access and value not in ACCESS) or key in _REMOVING or key in META.snapshot()["deleted"]:
                                    raise ValueError("無效的權限或對話")
                                META.remember_full(sid, cwd if value == "full_saved" else None, prov)
                                if not agy_access:
                                    opts = proc.set_config(option, value)
                                if value in ("full_saved", "ask"):
                                    _ACCESS.pop((prov, sid, cwd), None)
                                else:
                                    _ACCESS[(prov, sid, cwd)] = value
                            if agy_access:
                                self._send_json({"ok": True, "agyAccess": value})
                                return
                        else:
                            opts = proc.set_config(option, value)
                        self._send_json({"ok": True, "configOptions": opts})
                        return
                    if action == "explain_permission":
                        token = body.get("requestId")
                        box = inbox()
                        with box.changed:
                            req = box._feed(key).permissions.get(token)
                            if not req:
                                raise ValueError("這筆請求已結束")
                        answer = explain_request(STRATA, req)
                        self._send_json({"ok": True, "answer": answer, "requestId": token})
                        return
                    if action == "permission":
                        token = str(body.get("requestId") or "")
                        proc = ACP_POOL.get(prov, sid)
                        if "answers" in body:
                            if not self._local_confirmation():
                                raise ValueError("請在本機回答")
                            proc.answer_permission(token, body.get("allow") is True, body["answers"])
                        else:
                            proc.answer_permission(token, body.get("allow") is True)
                        inbox().answered(key, token)
                        self._send_json({"ok": True})
                        return
                    if action == "draft":
                        self._send_json({"ok": True, **inbox().draft(key, body.get("messageId"))})
                        return
                    if action in ("cancel", "resume", "clear", "withdraw", "promote", "discard_draft"):
                        inbox().control(key, action, body)
                        self._send_json({"ok": True})
                        return
                    if action == "prompt":
                        box = inbox()
                        with box.changed:
                            if key in _REMOVING or key in META.snapshot()["deleted"]:
                                raise ValueError("對話已移除")
                            receipt = box.submit(key, cwd, body)
                        self._send_json({"ok": True, **receipt}, 202)
                        return
            self.send_error(404)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)

    @restart.gate.mutation
    def do_DELETE(self) -> None:
        if not self._check_request_origin(mutating=True) or not self._check_csrf():
            return
        parsed = urllib.parse.urlsplit(self.path)
        parts = parsed.path.strip("/").split("/")
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if "home" in qs and (len(qs["home"]) != 1 or not qs["home"][0]):
            self._send_json({"ok":False, "error":"專屬目錄識別不明"},400)
            return
        purge = (qs.get("purge") or ["0"])[0] == "1"
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "sessions":
            prov, sid = parts[2], parts[3]
            try:
                box = inbox()
                key = _key(prov, sid)
                with box.changed:
                    if key in _REMOVING or box._active(key) or box._queue(key) or key in box.workers:
                        raise ValueError("請先等本輪結束並清空排隊訊息")
                    _REMOVING.add(key)
                try:
                    # _REMOVING blocks pin writes during preflight and deletion.
                    # Validate again at unlink time in case files changed externally.
                    library.remove_session_pins(DATA_DIR, key, validate_only=True)
                    if "home" in qs:
                        ACP_POOL.close_session(prov, sid)
                        WS_MGR.remove_home(prov, sid, qs["home"][0])
                    if prov == "strata":
                        STRATA.delete_session(sid)
                    elif prov == "claude":
                        CLAUDE.delete_session(sid)
                    elif prov == "agy" and purge:
                        delete_agy_session(sid)
                    library.remove_session_pins(DATA_DIR, key)
                    with box.changed:
                        box.forget(key)
                        META.mark_deleted(prov, sid)
                        EMOJIS.forget(key)
                        for pair in list(_ACCESS):
                            if pair[:2] == (prov, sid):
                                _ACCESS.pop(pair, None)
                finally:
                    with box.changed:
                        _REMOVING.discard(key)
            except (ValueError, RuntimeError, OSError) as exc:
                msg = str(exc) if isinstance(exc, ValueError) else "清理未完成，部分檔案可能已移除。請檢查檔案占用及權限。"
                self._send_json({"ok": False, "error": msg}, 409)
                return
            self._send_json({"ok": True})
            return
        self.send_error(404)


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = os.name == 'posix'  # allow handover after TCP TIME_WAIT

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def main(argv: list[str] | None = None) -> None:
    global HOST, PORT, EXTRA_ALLOWED_HOSTS, BRIEFINGS
    parser = argparse.ArgumentParser(description="AGY WebUI v0.15.0 Server")
    parser.add_argument("--host", default=HOST, help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=os.environ.get("AGY_WEBUI_PORT") or PORT, help="Bind port (default: 7865)")
    parser.add_argument("--allow-host", action="append", default=[], help="Additional allowed Host/Origin entry")
    parser.add_argument("--ask-discord",action="store_true",help="Read the Discord notification URL privately at startup")
    parser.add_argument("--restart", action="store_true", help="Restart an idle instance from this directory")
    args = parser.parse_args(argv)
    HOST = (args.host or HOST).strip() or "127.0.0.1"
    if not 1 <= args.port <= 65535:
        parser.error("連接埠請填入 1 至 65535")
    PORT = args.port
    EXTRA_ALLOWED_HOSTS = _parse_allow_hosts(args.allow_host)

    discord_url = os.environ.pop("AGY_DISCORD_WEBHOOK", "")
    if args.ask_discord:
        if not sys.stdin or not sys.stdin.isatty():
            parser.error("請在本機終端機輸入 Discord 通知網址")
        import getpass
        discord_url = getpass.getpass("Discord 通知網址（隱藏輸入，留空停用） ")
    BRIEFINGS = Briefings(DATA_DIR, discord_url)
    if discord_url and not BRIEFINGS.discord_ready:
        print("Discord 通知網址格式不正確，這次未啟用通知。",flush=True)
    del discord_url
    if args.restart and HOST != "127.0.0.1":
        parser.error("--restart 僅支援 127.0.0.1")
    marker = DATA_DIR / f".restart-{PORT}"
    srv = restart.bind(lambda: LocalServer((HOST, PORT), Handler), marker, args.restart)
    inbox()
    BRIEFINGS.start()
    url = f"http://{HOST}:{srv.server_port}/"
    print(f"AGY WebUI v0.15.0 running at {url}", flush=True)
    if os.environ.get("AGY_WEBUI_NO_OPEN") != "1":
        use_cdp = os.environ.get("AGY_WEBUI_CDP_OPEN", "1").strip() != "0"
        threading.Timer(0.6, lambda: open_workspace(url, prefer_cdp=use_cdp)).start()
    try:
        def busy():
            box = inbox()
            with box.changed:
                return (bool(box.workers) or bool(box.activity()["jobs"])
                        or getattr(sys.modules.get("app.mobile"), "SERVER", None) is not None)
        if HOST == "127.0.0.1":
            restart.serve(srv, marker, busy)
        else:
            srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        BRIEFINGS.shutdown.set()
        ACP_POOL.close_all()
        if _INBOX is not None:
            _INBOX.close()
        srv.server_close()


if __name__ == "__main__":
    main()
