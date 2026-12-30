"""Build an offline preview from an explicit list. Never include local state or tools."""
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
NAME = "AGY-WebUI-0.15.0"
GROUPS = {
    "": "README.md README.zh-TW.md LICENSE THIRD_PARTY.md SECURITY.md CHANGELOG.md DAILY_GUIDE.md UPGRADE_V014.md start_webui.bat upgrade_v014.bat start_webui.sh",
    "app": "__init__.py agent_history.py library.py attachments.py atlas.py briefings.py btw.py capabilities.py delivery.py desktop.py emojis.py insights.py legacy_pins.py local_transport.py mobile.py review.py restart.py server.py session_meta.py session_usage.py upgrade.py web_search_free.py workspaces.py requirements-mobile.txt",
    "app/providers": "__init__.py acp_client.py media.py native_claude.py native_codex.py quota.py sequence.py sessions_index.py strata.py turn_timing.py usage.py",
    "web": "index.html preview-frame.html app.css atlas.css briefings.css daily.css insights.css monitor.css ux.css",
    "web/vendor/katex": "LICENSE katex.min.css katex.js",
    "web/vendor/katex/fonts": "KaTeX_AMS-Regular.woff2 KaTeX_Caligraphic-Bold.woff2 KaTeX_Caligraphic-Regular.woff2 KaTeX_Fraktur-Bold.woff2 KaTeX_Fraktur-Regular.woff2 KaTeX_Main-Bold.woff2 KaTeX_Main-BoldItalic.woff2 KaTeX_Main-Italic.woff2 KaTeX_Main-Regular.woff2 KaTeX_Math-BoldItalic.woff2 KaTeX_Math-Italic.woff2 KaTeX_SansSerif-Bold.woff2 KaTeX_SansSerif-Italic.woff2 KaTeX_SansSerif-Regular.woff2 KaTeX_Script-Regular.woff2 KaTeX_Size1-Regular.woff2 KaTeX_Size2-Regular.woff2 KaTeX_Size3-Regular.woff2 KaTeX_Size4-Regular.woff2 KaTeX_Typewriter-Regular.woff2",
    "web/vendor/pdfjs": "LICENSE README.txt pdf.min.js pdf.worker.min.js",
    "web/js": "library.js boot.js attachments.js attachment_preview.js annotator.js api.js atlas.js atlas_stats.js briefings.js bubble_nav.js card_shelf.js chat.js daily.js delivery.js emojis.js insights.js local.js main.js markdown.js mobile.js modals.js monitor.js pin_view.js review.js settings_hub.js sidebar.js text_attachment.js tool_cards.js tool_summary.js turn_ux.js workspace_pane.js",
}

def check_preview(folder, manifest):
    """Exercise the extracted tree without inheriting local profiles, services or installed packages."""
    base = folder.parent
    home = base / "空白使用者 home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items()
           if k.upper() in {"SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT"}}
    env.update({name: str(home) for name in
                ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "CODEX_HOME", "PATH")})
    env.update(AGY_WEBUI_NO_OPEN="1", AGY_LOCAL_LLM_URL="http://127.0.0.1:1/v1")
    python = [sys.executable, "-S", "-B", "-X", "utf8"]
    if json.loads((folder/"manifest.json").read_bytes()) != manifest:
        raise ValueError("Invalid manifest")
    for name, digest in manifest.items():
        if hashlib.sha256((folder/name).read_bytes()).hexdigest() != digest:
            raise ValueError("Checksum mismatch: "+name)
    if b"\r" in (folder/"start_webui.sh").read_bytes():
        raise ValueError("Shell launcher needs LF line endings")

    old = base / "舊版 sample" / "agy_webui" / "data"
    old.mkdir(parents=True)
    fixture = old / "sessions_meta.json"
    before = b'{"titles":{"demo":"Example"},"pinned":["demo"]}'
    fixture.write_bytes(before)
    wizard = python + ["-m", "app.upgrade", "--wizard"]
    for choice in ("NO", "YES", "YES"):
        subprocess.run(wizard, cwd=folder, env=env, check=True, timeout=10,
                       input=(str(old)+"\n"+choice+"\n").encode(), stdout=subprocess.DEVNULL)
        dest = folder / "data/upgrade_v014.json"
        if fixture.read_bytes()!=before or dest.exists()!=(choice=="YES"):
            raise ValueError("Migration changed the source or ignored user choice")
        if dest.exists() and json.loads(dest.read_bytes())["titles"]!={"agy:demo":"Example"}:
            raise ValueError("Missing imported title")
    # Use a clean copy for the launch. The archive was already closed before testing.
    dest.unlink()
    smoke = """
import json, threading, urllib.request
from app import server
from app.providers.sessions_index import _is_internal
assert not _is_internal('請只回答四個字，今天如何？')
assert not _is_internal('你是友善精練的繁體中文編輯')
assert _is_internal('你是友善精練的繁體中文（台灣用語）隨堂解惑（/btw）助手。')
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with server.LocalServer(("127.0.0.1",0),server.Handler) as http:
    threading.Thread(target=http.serve_forever,daemon=True).start()
    try:
        url="http://127.0.0.1:%d" % http.server_port
        def get(path):
            with opener.open(url+path,timeout=5) as r:
                assert r.status==200
                return r.read()
        assert get("/") and json.loads(get("/api/health"))["version"] == "0.15.0"
        boot = json.loads(get("/api/bootstrap"))
        assert boot["ok"] and boot["totalSessions"] == 0 and boot["workspaceUploads"]
        tools = json.loads(get("/api/system/capabilities"))["tools"]
        assert not any(tools[k] for k in ("agyCli","codexCli","localLlm"))
        for name in json.loads(open("manifest.json","rb").read()):
            if name.startswith("web/") and not name.endswith("/LICENSE"):
                assert get("/"+name), name
    finally:
        http.shutdown()
"""
    subprocess.run(python+["-c",smoke], cwd=folder, check=True, timeout=25, env=env)
    print("PASS extracted checksums / synthetic upgrade / isolated bootstrap without CLIs / web assets")

# Never recurse into a development checkout to collect source files.
SOURCE_ONLY = """
.gitattributes
.github/workflows/ci.yml
.gitignore
scripts/build_release.py
scripts/smoke_test.py
tests/atlas_check.mjs
tests/attachment_check.mjs
tests/bench_history.py
tests/browser_atlas.py
tests/browser_delivery.mjs
tests/browser_delivery.py
tests/browser_pair.py
tests/browser_preview.py
tests/browser_smoke.py
tests/large_upload.py
tests/native_smoke.py
tests/test_atlas.py
tests/test_attachments.py
tests/test_briefings.py
tests/test_delivery.py
tests/test_http.py
tests/test_insights.py
tests/test_library.py
tests/test_mobile_legacy.py
tests/test_phase3.py
tests/test_phase4.py
tests/test_phase_a.py
tests/test_phase_b.py
tests/test_preview2.py
tests/test_restart.py
tests/test_review.py
tests/test_sequence.py
tests/test_turn_timing.py
tests/test_upgrade.py
tests/test_workspace.py
""".split()

SENSITIVE = re.compile(
    rb"(?i)(?:[a-z]:[\\/]+users[\\/]|/(?:home|Users)/[^/\s]+/|"
    rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
    rb"discord(?:app)?\.com/api/webhooks/\d{12,}/[\w-]{30,}|"
    rb"\b(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-|AIza)[\w-]{24,}|"
    rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\beyJ[\w-]{20,}\.[\w-]{12,}\.|"
    rb"https?://[^\s/@]+:[^\s/@]+@(?!example\.org\b))"
)
EMAIL = re.compile(rb"[\w.+-]+@([\w.-]+\.[a-z]{2,})", re.I)


def release_data(rel):
    path = ROOT / rel
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError(rel)
    data = path.read_bytes()
    if SENSITIVE.search(data):
        raise ValueError("Check private material in " + rel)
    if not rel.startswith("web/vendor/"):
        for domain in EMAIL.findall(data):
            if not (rel.startswith("tests/") and domain in (b"example.invalid", b"example.org")):
                raise ValueError("Check email in " + rel)
    return data


def put(z, name, data):
    # Fixed timestamp and host metadata. Never embed local filesystem attributes.
    info = ZipInfo(name)
    info.create_system = 3
    info.external_attr = (0o100755 if name.endswith(".sh") else 0o100644) << 16
    z.writestr(info, data, compress_type=ZIP_DEFLATED)


def source_package(output, temp, runtime, manifest):
    name = NAME + "-source"
    src = temp / (name + ".zip")
    with ZipFile(runtime) as packaged, ZipFile(src, "x") as z:
        for rel in manifest:
            put(z, name+"/"+rel, packaged.read(NAME+"/"+rel))
        for rel in SOURCE_ONLY:
            put(z, name+"/"+rel, release_data(rel))
    with ZipFile(src) as z:
        if z.testzip() or len(set(z.namelist())) != len(manifest)+len(SOURCE_ONLY):
            raise ValueError("Check source ZIP entries")
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    check = src.with_suffix(".zip.sha256")
    check.write_bytes(f"{digest}  {src.name}\n".encode())
    os.replace(src, output/src.name)
    os.replace(check, output/check.name)
    print("PASS", name, len(manifest)+len(SOURCE_ONLY), "source files")


def build():
    output = ROOT / "_previews"
    output.mkdir(exist_ok=True)
    archive = output / (NAME + ".zip")
    with tempfile.TemporaryDirectory(dir=output) as directory:
        temp = Path(directory)
        src = temp / "preview.zip"
        manifest = {}
        with ZipFile(src, "x", compression=ZIP_DEFLATED) as z:
            for folder, names in GROUPS.items():
                for name in names.split():
                    rel = (Path(folder)/name).as_posix()
                    data = release_data(rel)
                    manifest[rel] = hashlib.sha256(data).hexdigest()
                    put(z, NAME+"/"+rel,data)
            put(z, NAME+"/manifest.json",json.dumps(manifest, indent=2))
        with ZipFile(src) as z:
            if z.testzip():
                raise ValueError("ZIP integrity check failed")
            z.extractall(temp)
        check_preview(temp/NAME, manifest)
        digest = hashlib.sha256(src.read_bytes()).hexdigest()
        check = temp / "preview.sha256"
        check.write_bytes(f"{digest}  {archive.name}\n".encode())
        if "--source" in sys.argv:
            source_package(output, temp, src, manifest)
        os.replace(src,archive)
        os.replace(check,archive.with_suffix(".zip.sha256"))
    print("PASS",archive,len(manifest),"files plus manifest")

if __name__ == "__main__":
    build()
