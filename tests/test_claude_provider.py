"""Unit tests for the Claude Code CLI provider (app/providers/native_claude.py) and HTTP integration."""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.providers import native_claude as nc
from app.providers.native_claude import NativeClaudeEngine


class ClaudeProviderUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.data_dir = self.base / "data"
        self.data_dir.mkdir()
        self.projects_dir = self.base / "claude_projects"
        self.projects_dir.mkdir()
        self.engine = NativeClaudeEngine(self.data_dir, claude_projects_dir=self.projects_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_env_allowlist_strips_sensitive_and_nested_vars(self) -> None:
        fake_env = {
            "PATH": "/usr/bin",
            "HOME": str(self.base),
            "COMPUTERNAME": "TEST-PC",
            "API_TIMEOUT_MS": "300000",
            "ANTHROPIC_API_KEY": "sk-ant-test-key",
            "CLAUDECODE": "1",
            "AGY_DISCORD_BOT_TOKEN": "secret-discord",
            "AWS_SECRET_ACCESS_KEY": "secret-aws",
            "GITHUB_TOKEN": "ghp_secret",
        }
        with mock.patch.dict(os.environ, fake_env, clear=True):
            env_with_creds = nc._build_claude_env(include_credentials=True)
            self.assertEqual(env_with_creds.get("COMPUTERNAME"), "TEST-PC")
            self.assertEqual(env_with_creds.get("API_TIMEOUT_MS"), "300000")
            self.assertEqual(env_with_creds.get("ANTHROPIC_API_KEY"), "sk-ant-test-key")
            self.assertNotIn("CLAUDECODE", env_with_creds)
            self.assertNotIn("AGY_DISCORD_BOT_TOKEN", env_with_creds)
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", env_with_creds)
            self.assertNotIn("GITHUB_TOKEN", env_with_creds)

            env_no_creds = nc._build_claude_env(include_credentials=False)
            self.assertNotIn("ANTHROPIC_API_KEY", env_no_creds)

    def test_session_id_path_traversal_and_flag_injection_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.engine._session_path("../escape")
        with self.assertRaises(ValueError):
            self.engine._session_path("-badflag")
        with self.assertRaises(ValueError):
            self.engine._session_path("a/b")

        # Symlink session file must not be read or overwritten
        if os.name == "posix":
            target = self.base / "outside.json"
            target.write_text('{"id":"sym"}', encoding="utf-8")
            link = self.engine.chats_dir / "sym_sess.json"
            os.symlink(target, link)
            self.assertIsNone(self.engine._read_session_locked("sym_sess"))

    def test_bypass_permissions_is_fail_closed(self) -> None:
        rec = self.engine.create_session(str(self.base), "Test Claude")
        sid = rec["id"]
        with mock.patch.dict(os.environ, {"AGY_CLAUDE_ALLOW_BYPASS": "0"}, clear=False):
            opts = self.engine.build_config_options(sid)
            perm_opt = next(o for o in opts if o["id"] == "permission_mode")
            values = [o["value"] for o in perm_opt["options"]]
            self.assertNotIn("bypassPermissions", values)
            with self.assertRaises(ValueError):
                self.engine.set_config(sid, "permission_mode", "bypassPermissions")

        with mock.patch.dict(os.environ, {"AGY_CLAUDE_ALLOW_BYPASS": "1"}, clear=False):
            opts = self.engine.set_config(sid, "permission_mode", "bypassPermissions")
            perm_opt = next(o for o in opts if o["id"] == "permission_mode")
            self.assertEqual(perm_opt["currentValue"], "bypassPermissions")

    def test_prefs_persistence_across_new_sessions(self) -> None:
        rec1 = self.engine.create_session(str(self.base), "First")
        self.engine.set_config(rec1["id"], "model", "opus")
        self.engine.set_config(rec1["id"], "effort", "high")
        self.engine.set_config(rec1["id"], "permission_mode", "acceptEdits")

        # New engine instance picks up persisted _prefs.json
        engine2 = NativeClaudeEngine(self.data_dir, claude_projects_dir=self.projects_dir)
        rec2 = engine2.create_session(str(self.base), "Second")
        opts = {o["id"]: o["currentValue"] for o in engine2.build_config_options(rec2["id"])}
        self.assertEqual(opts["model"], "opus")
        self.assertEqual(opts["effort"], "high")
        self.assertEqual(opts["permission_mode"], "acceptEdits")

    def test_cli_jsonl_discovery_meta_cache_and_history(self) -> None:
        proj = self.projects_dir / "demo-project"
        proj.mkdir()
        jsonl = proj / "abc12345-1234-1234-1234-1234567890ab.jsonl"
        lines = [
            json.dumps({
                "type": "user",
                "cwd": str(self.base),
                "timestamp": "2026-12-30T10:00:00Z",
                "message": {"role": "user", "content": "Hello from native CLI"},
            }),
            json.dumps({
                "type": "assistant",
                "timestamp": "2026-12-30T10:00:02Z",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [
                        {"type": "thinking", "thinking": "Checking..."},
                        {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a.py"}},
                        {"type": "text", "text": "Hi there!"},
                    ],
                    "usage": {"input_tokens": 120, "output_tokens": 30, "cache_read_input_tokens": 10},
                },
            }),
        ]
        jsonl.write_text("\n".join(lines) + "\n", encoding="utf-8")

        sessions = self.engine.list_sessions(str(self.base))
        self.assertEqual(len(sessions), 1)
        sid = sessions[0]["id"]
        self.assertEqual(sid, "abc12345-1234-1234-1234-1234567890ab")
        self.assertEqual(sessions[0]["provider"], "claude")
        self.assertIn("Hello from native CLI", sessions[0]["title"])

        # Cache file exists and has 0o600 permissions on POSIX
        cache_file = self.engine._cli_meta_cache_path
        self.assertTrue(cache_file.is_file())
        if os.name == "posix":
            mode = stat.S_IMODE(cache_file.stat().st_mode)
            self.assertEqual(mode, 0o600)

        # Corrupt cache falls back cleanly
        cache_file.write_text("{corrupt json", encoding="utf-8")
        engine_reload = NativeClaudeEngine(self.data_dir, claude_projects_dir=self.projects_dir)
        sessions2 = engine_reload.list_sessions(str(self.base))
        self.assertEqual(len(sessions2), 1)

        # Read history
        msgs, stats = engine_reload.read_history(sid)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["role"], "user")
        self.assertEqual(msgs[1]["role"], "assistant")
        self.assertEqual(msgs[1]["text"], "Hi there!")
        self.assertEqual(msgs[1]["thought"], "Checking...")
        self.assertEqual(len(msgs[1]["tools"]), 1)
        self.assertEqual(stats.get("inputTokens"), 120)
        self.assertEqual(stats.get("outputTokens"), 30)

        # Build command uses --resume with safe session id
        with self.engine._lock:
            sess = self.engine._ensure_session_locked(sid, cwd=str(self.base))
            cmd = self.engine._build_command("/usr/bin/claude", sess)
        self.assertIn("--resume", cmd)
        self.assertIn(sid, cmd)

    def test_stream_chat_and_stopping_cancellation(self) -> None:
        mock_cli = self.base / "mock_claude.py"
        mock_cli.write_text(
            textwrap.dedent(
                """\
                import json, sys, time
                prompt = sys.stdin.read().strip()
                if "SLOW" in prompt:
                    print(json.dumps({"type": "system", "subtype": "init", "session_id": "cli-slow-1"}), flush=True)
                    for i in range(50):
                        time.sleep(0.05)
                    sys.exit(0)
                print(json.dumps({"type": "system", "subtype": "init", "session_id": "cli-ok-1"}), flush=True)
                print(json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hmm"}}}), flush=True)
                print(json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello "}}}), flush=True)
                print(json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "world!"}}}), flush=True)
                print(json.dumps({"type": "result", "subtype": "success", "session_id": "cli-ok-1", "usage": {"input_tokens": 50, "output_tokens": 12}}), flush=True)
                """
            ),
            encoding="utf-8",
        )

        rec = self.engine.create_session(str(self.base), "Stream test")
        sid = rec["id"]

        def _fake_wrap(_binary: str, args: list[str]) -> list[str]:
            return [sys.executable, str(mock_cli), *args]

        with mock.patch.object(nc, "find_claude_binary", return_value=str(mock_cli)), \
             mock.patch.object(nc, "_wrap_cli_cmd", side_effect=_fake_wrap):
            events = list(self.engine.stream_chat(sid, str(self.base), "Hi", [], lambda: False))
            types = [e["type"] for e in events]
            self.assertIn("sent", types)
            self.assertIn("thought", types)
            self.assertIn("text", types)
            self.assertIn("usage", types)
            self.assertEqual(events[-1]["type"], "done")
            self.assertEqual(events[-1]["stopReason"], "end_turn")
            text_out = "".join(e["text"] for e in events if e["type"] == "text")
            self.assertEqual(text_out, "Hello world!")

            # Persisted history & claudeSessionId
            msgs, _ = self.engine.read_history(sid)
            self.assertEqual(len(msgs), 2)
            self.assertEqual(msgs[1]["text"], "Hello world!")

            # Test stopping() cancellation
            stop_flag = threading.Event()
            def _trigger_stop() -> None:
                time.sleep(0.15)
                stop_flag.set()
            t = threading.Thread(target=_trigger_stop, daemon=True)
            t.start()
            cancel_events = list(self.engine.stream_chat(sid, str(self.base), "SLOW", [], stop_flag.is_set))
            t.join(timeout=2)
            self.assertEqual(cancel_events[-1]["type"], "done")
            self.assertEqual(cancel_events[-1]["stopReason"], "cancelled")


    def test_bypass_permissions_not_persisted_globally(self) -> None:
        rec1 = self.engine.create_session(str(self.base), "Bypass session")
        sid1 = rec1["id"]
        with mock.patch.dict(os.environ, {"AGY_CLAUDE_ALLOW_BYPASS": "1"}, clear=False):
            self.engine.set_config(sid1, "permission_mode", "bypassPermissions")
            # A newly created session must NOT inherit bypassPermissions
            rec2 = self.engine.create_session(str(self.base), "New session")
            opts2 = {o["id"]: o["currentValue"] for o in self.engine.build_config_options(rec2["id"])}
            self.assertNotEqual(opts2["permission_mode"], "bypassPermissions")
            # Even if _prefs.json is manually tampered with bypassPermissions, ignore it
            self.engine._prefs_path.write_text(json.dumps({"permissionMode": "bypassPermissions"}), encoding="utf-8")
            rec3 = self.engine.create_session(str(self.base), "Tampered pref session")
            opts3 = {o["id"]: o["currentValue"] for o in self.engine.build_config_options(rec3["id"])}
            self.assertNotEqual(opts3["permission_mode"], "bypassPermissions")

    def test_result_error_emits_failed_and_cleans_up(self) -> None:
        mock_cli = self.base / "mock_err.py"
        mock_cli.write_text(
            textwrap.dedent(
                """\
                import json, sys
                sys.stdin.read()
                print(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [], "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 3}}}), flush=True)
                print(json.dumps({"type": "result", "is_error": True, "result": "boom", "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 3}}), flush=True)
                """
            ),
            encoding="utf-8",
        )
        rec = self.engine.create_session(str(self.base), "Error test")
        sid = rec["id"]
        with mock.patch.object(nc, "find_claude_binary", return_value=str(mock_cli)), \
             mock.patch.object(nc, "_wrap_cli_cmd", side_effect=lambda _b, a: [sys.executable, str(mock_cli), *a]):
            events = list(self.engine.stream_chat(sid, str(self.base), "Trigger", [], lambda: False))
        err_ev = events[-1]
        self.assertEqual(err_ev["type"], "error")
        self.assertTrue(err_ev.get("failed"))
        self.assertEqual(err_ev["error"], "boom")
        # Usage emitted exactly once (no double counting) and contains cachedTokens
        usage_evs = [e for e in events if e["type"] == "usage"]
        self.assertEqual(len(usage_evs), 1)
        self.assertEqual(usage_evs[0]["stats"]["inputTokens"], 10)
        self.assertEqual(usage_evs[0]["stats"]["outputTokens"], 5)
        self.assertEqual(usage_evs[0]["stats"]["cachedTokens"], 3)

    def test_large_prompt_and_heavy_stderr_do_not_deadlock(self) -> None:
        mock_cli = self.base / "mock_big.py"
        mock_cli.write_text(
            textwrap.dedent(
                """\
                import json, sys
                # Emit >128KB to stderr while reading stdin to test async draining
                sys.stderr.write("E" * 131072)
                sys.stderr.flush()
                data = sys.stdin.read()
                print(json.dumps({"type": "result", "subtype": "success", "usage": {"input_tokens": len(data), "output_tokens": 1}}), flush=True)
                """
            ),
            encoding="utf-8",
        )
        rec = self.engine.create_session(str(self.base), "Big IO")
        sid = rec["id"]
        big_prompt = "X" * 100000
        with mock.patch.object(nc, "find_claude_binary", return_value=str(mock_cli)), \
             mock.patch.object(nc, "_wrap_cli_cmd", side_effect=lambda _b, a: [sys.executable, str(mock_cli), *a]):
            events = list(self.engine.stream_chat(sid, str(self.base), big_prompt, [], lambda: False))
        self.assertEqual(events[-1]["type"], "done")
        usage_evs = [e for e in events if e["type"] == "usage"]
        self.assertEqual(len(usage_evs), 1)
        self.assertEqual(usage_evs[0]["stats"]["inputTokens"], len(big_prompt))



if __name__ == "__main__":
    unittest.main()


class ClaudeHttpIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        import app.server as srv
        from http.client import HTTPConnection

        self._srv = srv
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self._orig = (srv.DATA_DIR, srv.WS_MGR, srv.META, srv.CLAUDE, srv._INBOX)
        srv.DATA_DIR = self.base
        srv.WS_MGR = srv.WorkspaceManager(self.base)
        srv.META = srv.SessionMetaStore(self.base, {})
        srv.CLAUDE = NativeClaudeEngine(self.base, claude_projects_dir=self.base / "claude_projects")
        srv._INBOX = None
        self.httpd = srv.LocalServer(("127.0.0.1", 0), srv.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self._conn_cls = HTTPConnection

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        if self._srv._INBOX is not None:
            self._srv._INBOX.close()
        (self._srv.DATA_DIR, self._srv.WS_MGR, self._srv.META, self._srv.CLAUDE, self._srv._INBOX) = self._orig
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        conn = self._conn_cls("127.0.0.1", self.port, timeout=5)
        headers = {
            "Host": f"127.0.0.1:{self.port}",
            "Origin": f"http://127.0.0.1:{self.port}",
            "X-AGY-Token": self._srv.CSRF_TOKEN, "Sec-Fetch-Site": "same-origin",
        }
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body).encode("utf-8")
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        conn.close()
        return resp.status, json.loads(raw) if raw else {}

    def test_claude_session_lifecycle_via_http(self) -> None:
        status, quota = self._req("GET", "/api/quota/claude")
        self.assertEqual(status, 200)
        self.assertTrue(quota.get("ok"))
        self.assertEqual(quota.get("provider"), "claude")

        status, cap = self._req("GET", "/api/system/capabilities")
        self.assertEqual(status, 200)
        self.assertIn("claudeCli", cap.get("tools", {}))

        status, created = self._req("POST", "/api/sessions/create", {"provider": "claude", "title": "HTTP Claude"})
        self.assertEqual(status, 200)
        self.assertTrue(created.get("ok"))
        sess = created["session"]
        sid = sess["id"]
        self.assertEqual(sess["provider"], "claude")
        self.assertTrue((Path(sess["cwd"]) / "CLAUDE.md").is_file())
        self.assertTrue(len(created.get("configOptions") or []) >= 3)

        # Config update succeeds for model
        status, cfg = self._req("POST", f"/api/sessions/claude/{sid}/config", {"cwd": sess["cwd"], "configId": "model", "value": "haiku"})
        self.assertEqual(status, 200)
        model_opt = next(o for o in cfg["configOptions"] if o["id"] == "model")
        self.assertEqual(model_opt["currentValue"], "haiku")

        # bypassPermissions rejected without confirmFull / env
        status, denied = self._req("POST", f"/api/sessions/claude/{sid}/config", {"cwd": sess["cwd"], "configId": "permission_mode", "value": "bypassPermissions"})
        self.assertEqual(status, 400)
        self.assertFalse(denied.get("ok"))

        # History endpoint works
        status, hist = self._req("GET", f"/api/sessions/claude/{sid}/history")
        self.assertEqual(status, 200)
        self.assertEqual(hist.get("provider"), "claude")
        self.assertEqual(hist.get("messages"), [])

        # Delete session
        status, deleted = self._req("DELETE", f"/api/sessions/claude/{sid}")
        self.assertEqual(status, 200)
        self.assertTrue(deleted.get("ok"))
