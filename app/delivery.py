"""One durable inbox per provider/session. HTTP readers never own a turn."""
from __future__ import annotations

import hashlib
from .providers.strata import local_settings
from .providers.media import raster
import json
import re
import secrets
import sqlite3
import threading
import time
from collections import deque


class Feed:
    """Live updates in memory only. A new reader gets the most recent turn."""
    def __init__(self):
        self.epoch = secrets.token_hex(8)
        self.seq = 0
        self.events = deque(maxlen=2048)
        self.floor = 0
        self.retained = 0
        self.current = []
        self.current_bytes = 0
        self.permissions = {}
        self.previews = {}
        self.restore_id = None
        self.sent = False
        self.error = ""
        self.touched = time.monotonic()

    def emit(self, event):
        self.seq += 1
        self.touched = time.monotonic()
        kind = event["type"]
        if kind == "start":
            self.current = []
            self.current_bytes = 0
            self.error = ""
            self.sent = False
            self.previews.pop(event["id"], None)
        if kind == "sent":
            self.sent = True
        if kind == "permission":
            self.permissions[event["requestId"]] = event
        if kind == "finish":
            self.permissions.clear()
            self.error = ""
        if kind not in ("permission", "changed"):
            # Large pasted images must not accumulate for thousands of events.
            size = len(event.get("text", "")) + sum(len(i["data"]) for i in event.get("images", []))
            if kind == "tool":
                event = dict(event, observedMs=time.time_ns() // 1_000_000)
                size += len(json.dumps(event, ensure_ascii=False))
            self.current.append((event, size))
            self.current_bytes += size
            while len(self.current) > 2 and (self.current_bytes > 16 * 1024 * 1024 or len(self.current) > 16384):
                _, dropped = self.current.pop(1)
                self.current_bytes -= dropped
            while self.events and (len(self.events) == self.events.maxlen or self.retained + size > 16*1024*1024):
                self.floor, _, removed = self.events.popleft()
                self.retained -= removed
            self.retained += size
            self.events.append((self.seq, event, size))

    def read(self, cursor):
        epoch, _, value = cursor.partition(".")
        n = int(value) if value.isdigit() and len(value) < 18 else -1
        reset = epoch != self.epoch or n < self.floor or n > self.seq
        return dict(cursor=f"{self.epoch}.{self.seq}", reset=bool(reset),
                    events=[e for e, _ in self.current] if reset else [e for i, e, _ in self.events if i > n],
                    permissions=list(self.permissions.values()), stopError=self.error)


class Delivery:
    def __init__(self, path, stream):
        self.stream = stream
        self.changed = threading.Condition()
        self.workers = set()
        self.feeds = {}
        self._closed = False
        self.db = sqlite3.connect(path, timeout=5.0, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA busy_timeout=5000;
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            PRAGMA secure_delete=ON;
            CREATE TABLE IF NOT EXISTS turns (
                id TEXT PRIMARY KEY, session TEXT NOT NULL, digest TEXT NOT NULL,
                status TEXT NOT NULL, priority INTEGER NOT NULL, payload TEXT,
                error TEXT NOT NULL DEFAULT '', finished INTEGER);
            CREATE INDEX IF NOT EXISTS inbox ON turns(session,status,priority);
            CREATE INDEX IF NOT EXISTS desk_pending ON turns(status,session) WHERE status IN ('running','stopping','queued');
            CREATE INDEX IF NOT EXISTS desk_waiting ON turns(session) WHERE status='queued';
            CREATE INDEX IF NOT EXISTS recent ON turns(session,finished);
            CREATE INDEX IF NOT EXISTS draft_turns ON turns(session)
                WHERE status IN ('dropped','stopped') AND payload IS NOT NULL;
            CREATE TABLE IF NOT EXISTS usage_ledger (
                finished INTEGER NOT NULL, provider TEXT NOT NULL, status TEXT NOT NULL,
                elapsed_ms INTEGER NOT NULL, reports INTEGER NOT NULL,
                input_tokens INTEGER, cached_tokens INTEGER, output_tokens INTEGER,
                ctx_used INTEGER, ctx_max INTEGER, cloud_quota_cost INTEGER);
            CREATE INDEX IF NOT EXISTS usage_time ON usage_ledger(finished);
            CREATE TABLE IF NOT EXISTS holds(session TEXT PRIMARY KEY, reason TEXT NOT NULL);
        """)
        self.db.execute("CREATE TABLE IF NOT EXISTS desk_settings (name TEXT PRIMARY KEY, value INTEGER)")
        saved = self.db.execute("SELECT value FROM desk_settings WHERE name='cloud_limit'").fetchone()
        self.cloud_limit = saved[0] if saved and saved[0] in range(1, 5) else 3
        # A crash after the CLI accepted a prompt cannot prove non-delivery.
        with self.db:
            self.db.execute("""INSERT OR REPLACE INTO holds
                SELECT DISTINCT session,'服務已重新啟動，請核對前一輪再繼續'
                FROM turns WHERE status IN ('queued','running','stopping')""")
            self.db.execute("""UPDATE turns SET status='unknown', error='上輪結果待確認', finished=?
                WHERE status IN ('running','stopping')""", (time.time_ns(),))

    def _feed(self, key):
        if key not in self.feeds:
            self.feeds[key] = Feed()
        return self.feeds[key]

    def _emit(self, key, event=None):
        self._feed(key).emit(event or {"type": "changed"})
        self.changed.notify_all()

    def _hold(self, key):
        row = self.db.execute("SELECT reason FROM holds WHERE session=?", (key,)).fetchone()
        return row[0] if row else ""

    def _active(self, key):
        return self.db.execute("""SELECT id,status FROM turns WHERE session=?
            AND status IN ('running','stopping')""", (key,)).fetchone()

    def _queue(self, key):
        return [r[0] for r in self.db.execute("""SELECT id FROM turns
            WHERE session=? AND status='queued' ORDER BY priority DESC,rowid""", (key,))]

    def _drafts(self, key):
        return [row[0] for row in self.db.execute("""SELECT id FROM turns WHERE session=?
            AND status IN ('dropped','stopped') AND payload IS NOT NULL
            ORDER BY priority DESC,rowid""", (key,))]

    def draft(self, key, mid):
        with self.changed:
            if mid not in self._drafts(key):
                raise ValueError("這份撤回稿已取用或已移除")
            row = self.db.execute("SELECT payload FROM turns WHERE session=? AND id=?", (key, mid)).fetchone()
            payload = json.loads(row[0])
            return dict(text=payload["text"], images=payload["images"])

    def _consume_draft(self, key, mid):
        if mid not in self._drafts(key):
            raise ValueError("撤回稿已變更，請確認其他分頁的送出狀態")
        self.db.execute("UPDATE turns SET payload=NULL WHERE session=? AND id=?", (key, mid))

    def status(self, key, mid):
        with self.changed:
            row = self.db.execute("SELECT id,status,error FROM turns WHERE session=? AND id=?",
                                  (key, mid)).fetchone()
            return dict(row) if row else None

    def read(self, key, cursor="", wait=0):
        with self.changed:
            now = time.monotonic()
            for k, feed in list(self.feeds.items()):
                if k not in self.workers and now - feed.touched > 180:
                    del self.feeds[k]
            feed = self._feed(key)
            self.changed.wait_for(lambda: cursor != f"{feed.epoch}.{feed.seq}" or
                                  self.feeds.get(key) is not feed, timeout=min(10, max(0, wait)))
            feed = self._feed(key)
            data = feed.read(cursor)
            active = self._active(key)
            last = self.db.execute("""SELECT id,status,error FROM turns WHERE session=?
                AND finished IS NOT NULL ORDER BY finished DESC LIMIT 1""", (key,)).fetchone()
            queued = self._queue(key)
            previews = []
            for mid in queued[:3]:
                if mid not in feed.previews:
                    row = self.db.execute("SELECT payload FROM turns WHERE id=?", (mid,)).fetchone()
                    item = json.loads(row[0])
                    feed.previews[mid] = item["text"][:60] or "圖片"
                previews.append(feed.previews[mid])
            data.update(active=dict(active, sent=feed.sent) if active else None, queue=queued,
                        previews=previews, draftIds=self._drafts(key),
                        last=dict(last) if last else None, hold=self._hold(key))
            if data["hold"] and last and cursor != data["cursor"]:
                row = self.db.execute("SELECT payload FROM turns WHERE id=?", (last["id"],)).fetchone()
                if row[0]:
                    payload = json.loads(row[0])
                    data["unsent"] = dict(text=payload["text"], images=payload["images"])
            return data

    @staticmethod
    def _cloud(key):
        return not key.startswith("strata:")

    def activity(self, limit=None):
        with self.changed:
            if limit is not None:
                if type(limit) is not int or limit not in range(1, 5):
                    raise ValueError("併發上限須為 1 至 4")
                with self.db:
                    self.db.execute("INSERT OR REPLACE INTO desk_settings VALUES('cloud_limit',?)", (limit,))
                self.cloud_limit = limit
                self._schedule()
            rows = self.db.execute("""SELECT session, status, count(*) AS n FROM turns
                WHERE status IN ('running','stopping','queued') GROUP BY session,status""")
            items = [dict(r, held=bool(self._hold(r['session']))) for r in rows]
            return dict(limit=self.cloud_limit, jobs=items)

    def _schedule(self):
        # Admission and release run under the same condition lock. Reconsider
        # queued sessions oldest first after every turn, including limit changes.
        slots = self.cloud_limit - sum(map(self._cloud, self.workers))
        keys = self.db.execute("""SELECT session FROM turns WHERE status='queued'
            AND session NOT IN (SELECT session FROM holds)
            GROUP BY session ORDER BY min(rowid)""").fetchall()
        for (candidate,) in keys:
            if candidate in self.workers:
                continue
            if self._cloud(candidate):
                if slots <= 0:
                    continue
                slots -= 1
            self.workers.add(candidate)
            threading.Thread(target=self._drain, args=(candidate,), daemon=True).start()

    def submit(self, key, cwd, body):
        mid = body.get("messageId")
        if not isinstance(mid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{8,80}", mid):
            raise ValueError("訊息 ID 無效，請重新整理工作台")
        text = body.get("text", "")
        images = body.get("images", [])
        if not isinstance(text, str) or not isinstance(images, list) or not (text.strip() or images):
            raise ValueError("訊息不可空白")
        validated = []
        for img in images:
            image = (raster(img.get("data"), img.get("mimeType"), upload=True)
                     if isinstance(img, dict) and isinstance(img.get("mimeType"), str) else None)
            if not image:
                raise ValueError("圖片資料無效，請使用 PNG、JPEG、WebP 或 GIF")
            validated.append(image)
        images = validated
        target = body.get("interruptId") or ""
        if target and (not isinstance(target, str) or key.startswith("strata:")):
            raise ValueError("引擎不支援插話")
        request = dict(cwd=cwd, text=text, images=images, thinking=bool(body.get("thinking")),
                       interruptId=target)
        if key.startswith("codex:") and body.get("telemetry") is True:
            request["telemetry"] = True
        if body.get("localSettings") is not None:
            if not key.startswith("strata:"):
                raise ValueError("只有本地模型可指定取樣參數")
            if settings := local_settings(body["localSettings"]):
                request["localSettings"] = settings
        if "draftId" in body:
            request["draftId"] = body["draftId"]
        payload = json.dumps(request, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with self.changed:
            with self.db:
                prev = self.db.execute("SELECT session,digest,status FROM turns WHERE id=?", (mid,)).fetchone()
                if prev:
                    if (prev["session"], prev["digest"]) != (key, digest):
                        raise ValueError("訊息 ID 已用於不同內容或對話")
                    return dict(id=mid, status=prev["status"], duplicate=True)
                if self._hold(key):
                    raise ValueError("請先核對上一輪結果")
                if target:
                    active = self._active(key)
                    if not active or active["id"] != target or active["status"] != "running":
                        raise ValueError("目前回合已改變，插話未送出")
                    self.db.execute("UPDATE turns SET status='stopping' WHERE id=?", (target,))
                if "draftId" in request:
                    self._consume_draft(key, request["draftId"])
                self.db.execute("""INSERT INTO turns(id,session,digest,status,priority,payload)
                    VALUES(?,?,?,'queued',?,?)""", (mid, key, digest, int(bool(target)), payload))
            self._feed(key).previews[mid] = text[:60] or "圖片"
            self._emit(key)
            self._schedule()
            return dict(id=mid, status="queued", duplicate=False)

    def control(self, key, action, body):
        with self.changed:
            with self.db:
                if action == "cancel":
                    active = self._active(key)
                    if not active or active["id"] != body.get("messageId"):
                        raise ValueError("回合已改變，未停止其他回合")
                    self.db.execute("UPDATE turns SET status='stopping' WHERE id=?", (active["id"],))
                    self._feed(key).error = ""
                    self._feed(key).restore_id = active["id"]
                elif action == "promote":
                    queue = self._queue(key)
                    mid = body.get("messageId")
                    if queue != body.get("ids") or mid not in queue:
                        raise ValueError("排隊已變更，請重選")
                    self.db.execute("""UPDATE turns SET priority=1+(SELECT max(priority) FROM turns
                        WHERE session=? AND status='queued') WHERE session=? AND id=? AND status='queued'""",
                        (key,key,mid))
                elif action in ("clear", "withdraw"):
                    queue = self._queue(key)
                    if not queue or body.get("ids") != queue:
                        raise ValueError("排隊內容已變更，請重新確認")
                    # Keep originals until edited submission commits, even on disconnect.
                    ids = queue[-1:] if action == "withdraw" else queue
                    self.db.executemany("""UPDATE turns SET status='dropped'
                        WHERE session=? AND id=? AND status='queued'""", [(key, mid) for mid in ids])
                    for mid in ids:
                        self._feed(key).previews.pop(mid, None)
                elif action == "discard_draft":
                    self._consume_draft(key, body.get("messageId"))
                elif action == "resume":
                    last = self.db.execute("""SELECT id FROM turns WHERE session=? AND finished IS NOT NULL
                        ORDER BY finished DESC LIMIT 1""", (key,)).fetchone()
                    if not self._hold(key) or (last[0] if last else None) != body.get("lastId"):
                        raise ValueError("待核對的回合已變更")
                    self.db.execute("DELETE FROM holds WHERE session=?", (key,))
                    self.db.execute("""UPDATE turns SET payload=NULL WHERE session=?
                        AND status IN ('unknown','failed')""", (key,))
                else:
                    raise ValueError("未知操作")
            self._emit(key)
            self._schedule()

    def usage_summary(self, days):
        if not 1 <= days <= 3650:
            raise ValueError("天數必須介於 1 到 3650")
        since = time.time_ns() - days * 86400 * 10**9
        with self.changed:
            rows = self.db.execute("""SELECT provider, count(*) AS turns,
                sum(status='done') AS completed, sum(elapsed_ms) AS elapsedMs,
                sum(reports) AS reports, count(input_tokens) AS measuredTurns,
                sum(input_tokens) AS inputTokens, sum(cached_tokens) AS cachedTokens,
                sum(output_tokens) AS outputTokens, sum(cloud_quota_cost) AS cloudQuotaCost
                FROM usage_ledger WHERE finished>=? GROUP BY provider ORDER BY provider""", (since,))
            return dict(ok=True, days=days, providers=[dict(row) for row in rows])

    def forget(self, key):
        with self.changed:
            if self._active(key) or self._queue(key):
                raise ValueError("請先停止執行並確認排隊訊息")
            with self.db:
                self.db.execute("DELETE FROM turns WHERE session=?", (key,))
                self.db.execute("DELETE FROM holds WHERE session=?", (key,))
            self.feeds.pop(key, None)
            self.changed.notify_all()

    def answered(self, key, token):
        with self.changed:
            self._feed(key).permissions.pop(token, None)
            self._emit(key)

    def _drain(self, key):
        # Give the slot back after one turn so a queue cannot starve other sessions.
        try:
            with self.changed:
                row = self.db.execute("""SELECT id,payload FROM turns WHERE session=? AND status='queued'
                    ORDER BY priority DESC,rowid LIMIT 1""", (key,)).fetchone()
                if not row or self._hold(key):
                    return
                mid = row["id"]
                payload = json.loads(row["payload"])
                with self.db:
                    self.db.execute("UPDATE turns SET status='running' WHERE id=?", (mid,))
                self._emit(key, dict(type="start", id=mid, text=payload["text"], images=payload["images"]))
            self._execute(key, mid, payload)
        finally:
            with self.changed:
                self.workers.remove(key)
                self._schedule()
                self.changed.notify_all()

    def _execute(self, key, mid, payload):
        started = time.monotonic()
        reports = 0
        text_start = None
        plain_reply = True
        output_reports = 0
        reply_sample = None
        counters = {}
        def stopping():
            with self.changed:
                active = self._active(key)
                return bool(active and active["status"] == "stopping")

        status, error = "unknown", "引擎未回報終態"
        try:
            for ev in self.stream(key, payload, stopping):
                kind = ev["type"]
                if kind == "text" and ev.get("text") and text_start is None:
                    text_start = time.monotonic()
                elif kind in ("thought", "tool", "permission", "compacted", "image"):
                    plain_reply = False
                if kind == "usage" and isinstance(ev.get("stats"), dict):
                    reports += 1
                    if type(ev["stats"].get("outputTokens")) is int:
                        output_reports += 1
                        reply_sample = ev["stats"].get("replySample")
                    for field in ("inputTokens", "cachedTokens", "outputTokens", "ctxUsed", "ctxMax"):
                        value = ev["stats"].get(field)
                        if type(value) is int and 0 <= value <= 10**12:
                            if field.startswith("ctx"):
                                counters[field] = value
                            else:
                                counters[field] = counters.get(field, 0) + value
                if kind == "done":
                    status = "stopped" if ev.get("stopReason") in ("cancelled", "canceled") else "done"
                    error = ""
                    break
                if kind == "error":
                    status = "failed" if ev.get("failed") else "unknown"
                    error = ev.get("error") or error
                    break
                with self.changed:
                    if kind == "cancel_error":
                        with self.db:
                            self.db.execute("UPDATE turns SET status='running' WHERE id=?", (mid,))
                        self._feed(key).restore_id = None
                        self._feed(key).error = str(ev["error"])
                        self._emit(key)
                    else:
                        self._emit(key, ev)
        except Exception as exc:
            error = str(exc) or error
        ended = time.monotonic()
        elapsed = int(1000 * (ended-started))
        timing = {}
        if status == "done" and elapsed > 0 and counters.get("outputTokens"):
            timing["turnSample"] = dict(tokens=counters["outputTokens"], ms=elapsed)
            if reply_sample:
                timing["replySample"] = reply_sample
            elif key.startswith("agy:") and plain_reply and output_reports == 1 and text_start is not None:
                # First text to completion is a streaming estimate, not server decoding time.
                text_ms = round(1000 * (ended-text_start))
                if text_ms >= 250:
                    timing["replySample"] = dict(tokens=counters["outputTokens"], ms=text_ms)
        with self.changed:
            with self.db:
                if error:
                    self.db.execute("INSERT OR REPLACE INTO holds VALUES(?,?)", (key, error))
                # Same commit as the terminal state. No session, message, path or prompt.
                provider = key.partition(":")[0]
                self.db.execute("INSERT INTO usage_ledger VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (time.time_ns(), provider if provider in ("agy","codex","claude","strata") else "other",
                     status, elapsed, reports,
                     counters.get("inputTokens"), counters.get("cachedTokens"),
                     counters.get("outputTokens"), counters.get("ctxUsed"), counters.get("ctxMax"),
                     0 if provider == "strata" else None))
                # Automatic interjections must not resurrect the interrupted prompt.
                restore = status == "stopped" and self._feed(key).restore_id == mid
                self._feed(key).restore_id = None
                self.db.execute("""UPDATE turns SET status=?,error=?,finished=?,
                    payload=CASE WHEN ? THEN payload ELSE NULL END WHERE id=?""",
                    (status, error, time.time_ns(), bool(error) or restore, mid))
            self._emit(key, dict(type="finish", id=mid, status=status, error=error, **timing))

    def close(self):
        with self.changed:
            if self._closed:
                return
            self._closed = True
        try:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        self.db.close()
