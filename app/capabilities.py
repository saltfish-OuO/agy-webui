"""Zero-leak local environment capabilities, subprocess monitor & local LLM endpoint config."""
from __future__ import annotations

import json
import shutil
from .local_transport import endpoint
from pathlib import Path
from typing import Any


def detect_capabilities(
    *,
    strata: Any,
    acp_pool: Any,
    activity: dict[str, Any],
    build_cmd_fn: Any,
    claude_available: bool = False,
) -> dict[str, Any]:
    def _has_cli(prov: str) -> bool:
        try:
            cmd = build_cmd_fn(prov)
            return bool(cmd)
        except Exception:
            return False

    st = strata.health(timeout=0.6)
    procs: list[dict[str, Any]] = []
    for (prov, sid), client in list(getattr(acp_pool, "_procs", {}).items()):
        p = getattr(client, "proc", None)
        alive = bool(p is not None and p.poll() is None)
        procs.append({
            "provider": prov,
            "sessionShort": str(sid)[:10],
            "sessionKey": f"{prov}:{sid}",
            "pid": getattr(p, "pid", None) if alive else None,
            "alive": alive,
            "transport": "app-server" if getattr(client,"native",None) else "ACP",
        })

    return {
        "ok": True,
        "tools": {
            "agyCli": _has_cli("agy"),
            "codexCli": _has_cli("codex"),
            "claudeCli": bool(claude_available),
            "localLlm": bool(st.get("online")),
            "rg": bool(shutil.which("rg")),
            "ffmpeg": bool(shutil.which("ffmpeg")),
        },
        "localLlm": {
            "online": bool(st.get("online")),
            "model": st.get("model") or "",
            "latencyMs": st.get("latencyMs"),
            "baseUrl": strata.base_url if not any(c in strata.base_url for c in "@?#") else "",
            "fixed": getattr(strata, "fixed_url", False),
        },
        "processes": procs,
        "activity": activity,
    }


def update_local_llm_url(data_dir: Path, strata: Any, raw_url: str, *, inbox=None) -> dict[str, Any]:
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        url = "http://127.0.0.1:8069/v1"
    if getattr(strata, "fixed_url", False):
        raise ValueError("已由 AGY_LOCAL_LLM_URL 指定，請修改啟動環境後重新啟動")
    endpoint(url)
    if inbox is None:
        _save_url(data_dir, strata, url)
    else:
        with inbox.changed:
            if inbox.db.execute("""SELECT 1 FROM turns WHERE session LIKE 'strata:%'
                    AND status IN ('running','stopping','queued') LIMIT 1""").fetchone():
                raise ValueError("本地對話仍在執行或排隊，請等候完成再更換模型服務")
            _save_url(data_dir, strata, url)
    return {"ok": True, "baseUrl": url, "health": strata.health()}


def _save_url(data_dir, strata, url):
    cfg_path = Path(data_dir) / "local_config.json"
    cfg: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8")) or {}
        except Exception:
            cfg = {}
    cfg["localLlmUrl"] = url
    tmp = cfg_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(cfg_path)
    strata._model_cache = ""
    strata._contexts = {}
    strata.base_url = url
