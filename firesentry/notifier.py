"""Telegram delivery worker. Reads the SQLite outbox, sends, retries with backoff.

Nothing here is in the control path: if the internet is down, messages wait in the
outbox and go out when it comes back. Detection and safety keep working offline.
"""
import logging
import threading
import time

log = logging.getLogger("firesentry.telegram")


class TelegramNotifier:
    def __init__(self, store, token, chat_id, retry_max_s=300, min_gap_s=30):
        self.store = store
        self.token = token
        self.chat_id = chat_id
        self.retry_max_s = retry_max_s
        self.min_gap_s = min_gap_s       # at least this long between two messages (queued, never dropped)
        self._last_send = 0.0
        self.enabled = bool(token and chat_id)
        self.last_ok = None
        self.last_error = "" if self.enabled else "TELEGRAM_TOKEN / TELEGRAM_CHAT_ID not set"
        self._wake = threading.Event()
        threading.Thread(target=self._run, name="telegram", daemon=True).start()

    def kick(self):
        self._wake.set()

    def pending(self):
        return self.store.query("SELECT COUNT(*) AS n FROM outbox WHERE sent_at IS NULL")[0]["n"]

    def summary(self):
        return {"enabled": self.enabled, "pending": self.pending(),
                "last_ok": self.last_ok, "last_error": self.last_error}

    def send_test(self):
        now = time.time()
        self.store.execute("INSERT INTO outbox (incident_id, kind, text, created_at, next_try_at)"
                           " VALUES ('TEST', 'TEST', ?, ?, ?)",
                           ("✅ FireSentry test message — Telegram alerts are working.", now, now))
        self.kick()

    def _send(self, row):
        import requests
        base = f"https://api.telegram.org/bot{self.token}"
        if row["photo"]:
            with open(row["photo"], "rb") as fh:
                r = requests.post(f"{base}/sendPhoto", timeout=20,
                                  data={"chat_id": self.chat_id, "caption": row["text"][:1024],
                                        "parse_mode": "HTML"},
                                  files={"photo": fh})
        else:
            r = requests.post(f"{base}/sendMessage", timeout=15,
                              data={"chat_id": self.chat_id, "text": row["text"], "parse_mode": "HTML"})
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")

    def _run(self):
        while True:
            self._wake.wait(2.0)
            self._wake.clear()
            if not self.enabled:
                continue
            rows = self.store.query(
                "SELECT * FROM outbox WHERE sent_at IS NULL AND next_try_at <= ? ORDER BY id LIMIT 5",
                (time.time(),))
            for row in rows:
                wait = self.min_gap_s - (time.time() - self._last_send)
                if wait > 0 and row["kind"] != "TEST":
                    self._wake.wait(wait)                  # pace messages; nothing is dropped
                    self._wake.clear()
                try:
                    self._send(row)
                    self._last_send = time.time()
                    self.store.execute("UPDATE outbox SET sent_at=?, attempts=attempts+1 WHERE id=?",
                                       (time.time(), row["id"]))
                    self.last_ok, self.last_error = time.time(), ""
                    log.info("telegram sent %s %s", row["incident_id"], row["kind"])
                except Exception as exc:
                    attempts = row["attempts"] + 1
                    delay = min(self.retry_max_s, 5 * 2 ** min(attempts, 8))
                    self.store.execute(
                        "UPDATE outbox SET attempts=?, next_try_at=?, last_error=? WHERE id=?",
                        (attempts, time.time() + delay, str(exc)[:300], row["id"]))
                    self.last_error = str(exc)[:200]
                    log.warning("telegram failed (%s); retry in %ss", exc, delay)
                    break
