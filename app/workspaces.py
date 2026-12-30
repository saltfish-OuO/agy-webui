"""Workspace-first manager for AGY WebUI v0.15.0 (Clean v2).

Every workspace is a real directory with its own AGENTS.md / GEMINI.md.
Managed workspaces live under ../workspaces/<name>; external workspaces
are never deleted and only referenced safely.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import stat
import subprocess
import threading
import time
import uuid
from pathlib import Path, PureWindowsPath
from typing import Any

APP_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = APP_ROOT / "data"
MANAGED_ROOT = APP_ROOT / "workspaces"
_LOCK = threading.Lock()
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".mypy_cache"}
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+")

DEFAULT_AGENTS_TEMPLATE = """# 對話工作區規則

本目錄專屬於此對話。只處理本對話及使用者明確授權的專案。
請用繁體中文回答，分清實測結果和推測。
"""


def _is_link(path: Path) -> bool:
    try:
        return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return True


def protected(name: str) -> bool:
    n = name.casefold().rstrip(" .")
    return (n in {".git", ".ssh", ".aws", ".gnupg", ".azure", ".netrc", ".npmrc", ".pypirc",
                  ".git-credentials", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "credentials.json",
                  "auth.json", "secrets.json", ".env"}
            or n.startswith(".env.") or n.endswith((".pem", ".key", ".p12", ".pfx", ".ppk")))


def _network_path(raw):
    return str(raw).replace(chr(92), "/").startswith("//")


def _norm_path(raw: str) -> str:
    s = str(raw or "").strip().strip('"').strip("'")
    if not s or _network_path(s):
        return ""
    try:
        return str(Path(s).expanduser().resolve())
    except OSError:
        return str(Path(s))


def _ws_id(key: str) -> str:
    return f"ws_{hashlib.sha256(key.encode('utf-8')).hexdigest()[:10]}"


class WorkspaceManager:
    def __init__(self, data_dir: Path = DATA_DIR, managed_root: Path = MANAGED_ROOT) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store_path = self.data_dir / "workspaces.json"
        self.managed_root = Path(managed_root)
        # Only retain the sibling root for installations that actually used it.
        if self.managed_root == MANAGED_ROOT and self.store_path.is_file():
            legacy = APP_ROOT.parent / "workspaces"
            data = self._load()
            paths = [*data["sessionBindings"].values(),
                     *(w["path"] for w in data["workspaces"] if w.get("kind") == "managed")]
            if any(Path(p).parent == legacy for p in paths):
                self.managed_root = legacy
        if os.path.lexists(self.managed_root) and _is_link(self.managed_root):
            raise ValueError("工作區根目錄不可為連結")
        self.managed_root.mkdir(parents=True, exist_ok=True)
        self._session_roots: set[str] = set()

    def _load(self) -> dict[str, Any]:
        if not self.store_path.is_file():
            return {"workspaces": [], "sessionBindings": {}, "hiddenPaths": []}
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("workspaces", [])
                raw.setdefault("sessionBindings", {})
                raw.setdefault("hiddenPaths", [])
                return raw
        except (OSError, ValueError) as exc:
            raise RuntimeError("無法讀取工作區資料，已停止寫入") from exc
        raise ValueError("工作區格式錯誤")

    def _save(self, data: dict[str, Any]) -> None:
        tmp = self.store_path.with_name(f"{self.store_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            for attempt in range(5):
                try:
                    tmp.replace(self.store_path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.015 * (attempt + 1))
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _seed_rules(self, folder: Path, provider: str = "") -> None:
        names = ("AGENTS.md", "GEMINI.md") if not provider else (
            "GEMINI.md" if provider == "agy" else ("CLAUDE.md" if provider == "claude" else "AGENTS.md"),
        )
        for name in names:
            try:
                with (folder / name).open("x", encoding="utf-8") as out:
                    out.write(DEFAULT_AGENTS_TEMPLATE)
            except FileExistsError:
                continue

    def new_home(self, provider: str) -> Path:
        if provider not in ("agy", "codex", "claude", "strata"):
            raise ValueError("未知引擎")
        if _is_link(self.managed_root):
            raise ValueError("工作區根目錄不可為連結")
        folder = self.managed_root.resolve(strict=True) / ("session_" + uuid.uuid4().hex)
        folder.mkdir()
        self._seed_rules(folder, provider)
        return folder

    def rename_workspace(self, ws_path: str, new_name: str) -> dict[str, Any]:
        norm = _norm_path(ws_path)
        key = os.path.normcase(norm)
        clean = (new_name or "").strip()[:64]
        if not clean:
            raise ValueError("名稱不可空白")
        with _LOCK:
            data = self._load()
            for w in data["workspaces"]:
                if os.path.normcase(_norm_path(w.get("path", ""))) == key:
                    w["name"] = clean
                    self._save(data)
                    return {"ok": True, "workspace": w}
            rec = {"id": _ws_id(key), "name": clean, "path": norm, "kind": "external", "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S")}
            data["workspaces"].append(rec)
            self._save(data)
            return {"ok": True, "workspace": rec}

    def remove_workspace(self, ws_path: str) -> dict[str, Any]:
        norm = _norm_path(ws_path)
        key = os.path.normcase(norm)
        with _LOCK:
            data = self._load()
            data["workspaces"] = [w for w in data["workspaces"] if os.path.normcase(_norm_path(w.get("path", ""))) != key]
            hp = data.setdefault("hiddenPaths", [])
            if norm and all(os.path.normcase(_norm_path(x)) != key for x in hp):
                hp.append(norm)
            self._session_roots.discard(key)
            self._save(data)
        return {"ok": True, "removed": norm}

    def reorder_workspaces(self, paths: list[str]) -> dict[str, Any]:
        order = [os.path.normcase(_norm_path(p)) for p in (paths or []) if p]
        rank = {k: i for i, k in enumerate(order)}
        with _LOCK:
            data = self._load()
            known = {os.path.normcase(_norm_path(w["path"])): w for w in data["workspaces"] if w.get("path")}
            # Register any discovered external paths included in drag order
            for raw_p in paths or []:
                norm = _norm_path(raw_p)
                k = os.path.normcase(norm)
                if k not in known and Path(norm).is_dir():
                    rec = {"id": _ws_id(k), "name": Path(norm).name or norm, "path": norm, "kind": "external", "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S")}
                    data["workspaces"].append(rec)
                    known[k] = rec
            data["workspaces"].sort(key=lambda w: rank.get(os.path.normcase(_norm_path(w.get("path", ""))), 999999))
            self._save(data)
        return {"ok": True}

    def hidden_keys(self) -> set[str]:
        with _LOCK:
            data = self._load()
        return {os.path.normcase(_norm_path(x)) for x in data.get("hiddenPaths") or [] if x}

    def list_workspaces(self) -> list[dict[str, Any]]:
        with _LOCK:
            data = self._load()
        out: list[dict[str, Any]] = []
        for w in data["workspaces"]:
            p = Path(w.get("path") or "")
            if _network_path(p) or not p.is_dir():
                continue
            out.append({
                **w,
                "hasAgentsMd": (p / "AGENTS.md").is_file(),
                "hasGeminiMd": (p / "GEMINI.md").is_file(),
            })
        return out

    def create_workspace(self, name: str = "", path: str = "", kind: str = "managed") -> dict[str, Any]:
        if kind == "external":
            norm = _norm_path(path)
            target = Path(norm)
            if not norm or protected(target.name) or not target.is_dir() or _is_link(target):
                raise ValueError("資料夾不存在或無法存取")
            ws_name = (name or target.name or norm).strip()[:64]
        else:
            slug = _SAFE_NAME_RE.sub("_", (name or "").strip()).strip("_") or f"space_{int(time.time())}"
            if re.fullmatch(r"session_[0-9a-f]{32}", slug, re.I):
                raise ValueError("保留名稱")
            target = (self.managed_root / slug).resolve()
            if target.parent != self.managed_root.resolve():
                raise ValueError("無效的工作區名稱")
            target.mkdir(parents=True, exist_ok=True)
            self._seed_rules(target)
            norm = str(target)
            ws_name = (name or slug).strip()[:64]

        key = os.path.normcase(norm)
        with _LOCK:
            data = self._load()
            for existing in data["workspaces"]:
                if os.path.normcase(_norm_path(existing.get("path", ""))) == key:
                    return {**existing, "hasAgentsMd": (target / "AGENTS.md").is_file(), "hasGeminiMd": (target / "GEMINI.md").is_file()}
            rec = {
                "id": _ws_id(key),
                "name": ws_name,
                "path": norm,
                "kind": kind,
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            data["workspaces"].insert(0, rec)
            self._save(data)
        return {**rec, "hasAgentsMd": (target / "AGENTS.md").is_file(), "hasGeminiMd": (target / "GEMINI.md").is_file()}

    def ensure_rules_files(self, ws_path: str) -> dict[str, Any]:
        root = self._resolve_root(ws_path)
        self._seed_rules(root)
        return {"ok": True, "path": str(root), "hasAgentsMd": (root / "AGENTS.md").is_file(), "hasGeminiMd": (root / "GEMINI.md").is_file()}

    def bind_home(self, provider: str, sid: str, home: Path, project: str = "") -> None:
        if (not sid or not home.is_dir() or _is_link(home)
                or home.parent != self.managed_root.resolve(strict=True)
                or not re.fullmatch(r"session_[0-9a-f]{32}", home.name)):
            raise ValueError("對話工作區無效")
        key = f"{provider}:{sid}"
        with _LOCK:
            data = self._load()
            bindings = data["sessionBindings"]
            if key in bindings or sid in bindings or str(home) in bindings.values():
                raise ValueError("對話或工作區已綁定")
            bindings[key] = str(home)
            data["workspaces"].insert(0, {
                "id": home.name, "path": str(home), "kind": "session",
                "name": f"{'本地模型' if provider == 'strata' else provider.upper()} · {sid[:8]}", "project": project,
                "provider": provider, "sessionId": sid,
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
            })
            self._save(data)

    def remove_home(self, provider, sid, expected):
        """Only a bound, exclusively owned direct child may be removed."""
        key = f"{provider}:{sid}"
        with _LOCK:
            data = self._load()
            bindings = data["sessionBindings"]
            raw = bindings.get(key)
            if not raw or _is_link(self.managed_root):
                raise ValueError("無法確認專屬目錄")
            home = Path(raw)
            rows = [w for w in data["workspaces"] if w.get("kind") == "session"
                    and w.get("provider") == provider and w.get("sessionId") == sid]
            if (len(rows) != 1 or rows[0].get("path") != raw or rows[0].get("id") != home.name
                    or expected != home.name or not re.fullmatch("session_[0-9a-f]{32}", home.name)
                    or home.parent != self.managed_root.resolve(strict=True)
                    or _is_link(home) or not home.is_dir() or home.resolve(strict=True) != home):
                raise ValueError("工作區不符，已拒絕刪除")
            others = [v for k,v in bindings.items() if k != key]
            others.extend(w["path"] for w in data["workspaces"] if w is not rows[0])
            others.extend(w.get("project") for w in data["workspaces"])
            others.extend(self._session_roots)
            if any(Path(_norm_path(v)).is_relative_to(home) for v in others if v):
                raise ValueError("其他專案或對話仍在使用此目錄")

            # Preflight the entire tree before deleting any file. Never follow reparse points.
            def check(path):
                if _is_link(path) or not path.resolve(strict=True).is_relative_to(home):
                    raise ValueError("目錄含連結或無法安全讀取，已停止清理")
            paths = []
            pending = [home]
            while pending:
                folder = pending.pop()
                check(folder)
                paths.append(folder)
                for child in folder.iterdir():
                    check(child)
                    if child.is_dir():
                        pending.append(child)
                    else:
                        paths.append(child)
            for path in reversed(paths):
                for attempt in range(4):
                    check(path)
                    try:
                        if path.is_dir():
                            path.rmdir()
                        else:
                            path.unlink()
                        break
                    except PermissionError:
                        if attempt == 3:
                            raise
                        time.sleep(0.04 * (attempt+1))
            del bindings[key]
            data["workspaces"].remove(rows[0])
            self._session_roots.discard(os.path.normcase(raw))
            self._save(data)

    def set_project(self, provider: str, sid: str, project: str) -> None:
        """Change only the sidebar relationship. Never rebind or move a session."""
        with _LOCK:
            data = self._load()
            homes = data["workspaces"]
            bound = data["sessionBindings"].get(f"{provider}:{sid}")
            home = next((w for w in homes if w.get("kind") == "session" and
                         w.get("provider") == provider and w.get("sessionId") == sid and
                         w.get("path") == bound), None)
            if not home or not bound:
                raise ValueError("此對話沒有獨立工作區")
            if project:
                match = next((w for w in homes if w.get("kind") != "session" and
                              os.path.normcase(w["path"]) == os.path.normcase(project)), None)
                if not match or not Path(match["path"]).is_dir():
                    raise ValueError("請選擇已登記的專案")
                project = match["path"]
            home["project"] = project
            self._save(data)

    def bindings(self) -> dict[str, str]:
        with _LOCK:
            return self._load()["sessionBindings"]

    def get_session_cwd(self, provider: str, sid: str, fallback: str = "",
                        *, bindings: dict[str, str] | None = None) -> str:
        mapping = self.bindings() if bindings is None else bindings
        key = f"{provider}:{sid}"
        private = mapping.get(key)
        raw = private or mapping.get(sid) or fallback
        if not raw or _network_path(raw) or not Path(raw).is_absolute():
            raise ValueError("找不到對話工作區，請先確認原始路徑")
        folder = Path(raw)
        if not private and re.fullmatch(r"session_[0-9a-f]{32}", folder.resolve().name, re.I):
            raise ValueError("專屬目錄缺少相符的對話綁定")
        if private and (_is_link(self.managed_root) or folder.parent != self.managed_root.resolve()
                        or not re.fullmatch(r"session_[0-9a-f]{32}", folder.name)):
            raise ValueError("專屬工作區路徑異常")
        if not folder.is_dir() or _is_link(folder):
            raise ValueError("原工作區遺失或為連結，請先修復")
        return str(folder.resolve(strict=True))

    def allow_session_roots(self, paths: Any) -> None:
        hidden = self.hidden_keys()
        allowed: set[str] = set()
        for raw in paths or ():
            norm = _norm_path(str(raw or ""))
            if not norm:
                continue
            p = Path(norm)
            key = os.path.normcase(norm)
            if key not in hidden and p.is_dir() and not _is_link(p):
                allowed.add(key)
        with _LOCK:
            self._session_roots = allowed

    def _is_allowed_root(self, key: str) -> bool:
        with _LOCK:
            data = self._load()
            if key in self._session_roots:
                hidden = {os.path.normcase(_norm_path(x)) for x in data.get("hiddenPaths") or [] if x}
                if key not in hidden:
                    return True
            for w in data.get("workspaces") or []:
                p = w.get("path")
                if p and os.path.normcase(_norm_path(p)) == key:
                    return True
            for p in (data.get("sessionBindings") or {}).values():
                if p and os.path.normcase(_norm_path(p)) == key:
                    return True
        return False

    def _resolve_root(self, ws_path: str) -> Path:
        norm = _norm_path(ws_path)
        if not norm:
            raise ValueError("缺少工作區路徑")
        root = Path(norm)
        if protected(root.name) or not root.is_dir() or _is_link(root):
            raise ValueError("工作區目錄不存在")
        resolved = root.resolve(strict=True)
        if not self._is_allowed_root(os.path.normcase(str(resolved))):
            raise ValueError("工作區未登記或無存取權限")
        return resolved

    def _safe_rel(self, root: Path, rel: str) -> tuple[Path, str]:
        if _network_path(rel):
            raise ValueError("不支援網路分享路徑")
        clean = (rel or "").replace("\\", "/").strip("/")
        target = root
        for part in clean.split("/") if clean else []:
            if (not part or part in (".", "..") or ":" in part or "\0" in part
                    or protected(part) or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()):
                raise ValueError("無效的路徑")
            target = target / part
            if os.path.lexists(target) and _is_link(target):
                raise ValueError("不支援符號連結")
        resolved = target.resolve()
        if resolved != root and not resolved.is_relative_to(root):
            raise ValueError("路徑超出工作區範圍")
        return resolved, clean

    def list_tree(self, ws_path: str, rel: str = "") -> dict[str, Any]:
        root = self._resolve_root(ws_path)
        folder, clean = self._safe_rel(root, rel)
        if not folder.is_dir():
            raise ValueError("目標不是資料夾")
        entries: list[dict[str, Any]] = []
        for item in folder.iterdir():
            try:
                if protected(item.name) or item.name.casefold() in _SKIP_DIRS or _is_link(item):
                    continue
                st = item.stat()
                is_dir = stat.S_ISDIR(st.st_mode)
                if not is_dir and not stat.S_ISREG(st.st_mode):
                    continue
                entries.append({
                    "name": item.name,
                    "rel": item.relative_to(root).as_posix(),
                    "isDir": is_dir,
                    "size": 0 if is_dir else st.st_size,
                    "mtime": int(st.st_mtime),
                })
            except OSError:
                continue
        entries.sort(key=lambda e: (not e["isDir"], e["name"].casefold()))
        return {"ok": True, "cwd": str(root), "rel": clean, "entries": entries[:300]}

    def search_files(self, ws_path: str, query: str) -> dict[str, Any]:
        root = self._resolve_root(ws_path)
        term = (query or "").strip().casefold()
        if not term:
            return {"ok": True, "cwd": str(root), "entries": []}
        matches: list[dict[str, Any]] = []
        stack = [root]
        while stack and len(matches) < 60:
            cur = stack.pop()
            try:
                for item in cur.iterdir():
                    if protected(item.name) or item.name.casefold() in _SKIP_DIRS or _is_link(item):
                        continue
                    if item.is_dir():
                        stack.append(item)
                    elif term in item.name.casefold():
                        matches.append({
                            "name": item.name,
                            "rel": item.relative_to(root).as_posix(),
                            "isDir": False,
                            "size": item.stat().st_size,
                        })
                        if len(matches) >= 60:
                            break
            except OSError:
                continue
        return {"ok": True, "cwd": str(root), "entries": matches}

    def read_file(self, ws_path: str, rel: str, max_bytes: int = 131072) -> dict[str, Any]:
        root = self._resolve_root(ws_path)
        target, clean = self._safe_rel(root, rel)
        if not target.is_file():
            raise ValueError("找不到檔案")
        size = target.stat().st_size
        with target.open("rb") as stream:
            raw = stream.read(max_bytes)
        binary = b"\x00" in raw[:1024]
        preview = None
        if size <= 4*1024*1024 and target.suffix.lower() in (".png",".jpg",".jpeg",".gif",".webp"):
            from app.providers.media import raster
            import base64
            with target.open("rb") as stream:
                img = raster(base64.b64encode(stream.read(4*1024*1024+1)).decode(), None)
            if img:
                preview = "data:"+img["mimeType"]+";base64,"+img["data"]
                binary = True
        return {
            "ok": True,
            "cwd": str(root),
            "rel": clean,
            "fullPath": str(target),
            "binary": binary, "preview": preview,
            "size": size,
            "truncated": size > max_bytes and preview is None,
            "content": "(二進位檔案)" if binary else raw.decode("utf-8", errors="replace"),
        }

    def write_file(self, ws_path: str, rel: str, content: str) -> dict[str, Any]:
        root = self._resolve_root(ws_path)
        target, clean = self._safe_rel(root, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content or "", encoding="utf-8")
        return {"ok": True, "cwd": str(root), "rel": clean, "size": target.stat().st_size}

    def save_forward(self, cwd, text):
        from app.attachments import save_forward
        return save_forward(self, cwd, text)

    def create_entry(self, ws_path: str, rel: str, name: str, kind: str = "file") -> dict[str, Any]:
        root = self._resolve_root(ws_path)
        parent, _ = self._safe_rel(root, rel)
        clean_name = (name or "").strip().strip("/\\")
        if not clean_name or "/" in clean_name or "\\" in clean_name or clean_name in (".", ".."):
            raise ValueError("無效的名稱")
        target, clean_rel = self._safe_rel(root, f"{rel}/{clean_name}" if rel else clean_name)
        if target.exists():
            raise ValueError("同名項目已存在")
        if kind == "dir":
            target.mkdir(parents=True, exist_ok=False)
        else:
            target.touch(exist_ok=False)
        return {"ok": True, "rel": clean_rel, "isDir": kind == "dir"}

    def open_explorer(self, ws_path: str) -> dict[str, Any]:
        root = self._resolve_root(ws_path)
        opener = "explorer.exe" if os.name == "nt" else "open" if sys.platform == "darwin" else "xdg-open"
        try:
            subprocess.Popen([opener, str(root)])
        except OSError:
            raise ValueError("無法開啟檔案管理員，請複製工作區路徑") from None
        return {"ok": True, "cwd": str(root)}
