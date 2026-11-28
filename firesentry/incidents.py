"""Incident lifecycle + SQLite storage + notification outbox.

One hazard = one incident. Telegram gets at most three messages per incident:
OPENED and ESCALATED (FIRE DETECTED -> FIRE ALARM). "All clear" is recorded on the dashboard
but not sent to Telegram (send_resolved). Wording never claims a fire is certain. Repeated detections of the
same fire only update the open incident; they never create new alerts.
"""
import html
import json
import logging
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

from .fusion import NAMES as LEVEL_NAMES

log = logging.getLogger("firesentry.incidents")

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id TEXT PRIMARY KEY,
    opened_at REAL, updated_at REAL, resolved_at REAL,
    level INTEGER, max_level INTEGER, type TEXT, confidence REAL,
    reasons TEXT, sensors TEXT, robot TEXT, snapshot TEXT,
    acknowledged INTEGER DEFAULT 0, headline TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT, kind TEXT, text TEXT, photo TEXT,
    created_at REAL, attempts INTEGER DEFAULT 0, next_try_at REAL,
    sent_at REAL, last_error TEXT
);
"""

NOTES = {
    2: "The camera has seen it continuously for 10 seconds. Please check now.",
    3: "Camera and smoke sensor agree. Please check immediately.",
}
TAGS = {2: "🔥 FIRE DETECTED", 3: "🚨 FIRE ALARM"}


class Store:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            try:                                    # databases created before the headline column
                self.db.execute("ALTER TABLE incidents ADD COLUMN headline TEXT")
            except sqlite3.OperationalError:
                pass
            self.db.commit()

    def execute(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    def query(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]


class IncidentManager:
    def __init__(self, cfg, store, snapshot_fn, notify_min_level=2):
        self.c = cfg
        self.store = store
        self.snapshot_fn = snapshot_fn
        self.notify_min_level = notify_min_level
        self.snap_dir = Path(cfg["snapshot_dir"])
        self.snap_dir.mkdir(parents=True, exist_ok=True)
        self.active = None            # dict of the open incident
        self._none_since = None
        # an incident left open by a crash/reboot is closed on start
        self.store.execute("UPDATE incidents SET resolved_at=? WHERE resolved_at IS NULL", (time.time(),))

    def _snapshot(self, incident_id, kind):
        jpg = self.snapshot_fn()
        if not jpg:
            return None
        path = self.snap_dir / f"{incident_id}_{kind}.jpg"
        path.write_bytes(jpg)
        return str(path)

    def update(self, hazard, sensors, robot):
        level = hazard["level"]
        now = time.time()

        if self.active is None:
            if level >= self.c["open_level"]:
                self._open(hazard, sensors, robot, now)
            return

        inc = self.active
        if level > inc["max_level"]:
            inc["max_level"] = level
            inc["headline"] = hazard.get("headline") or inc.get("headline")
            photo = self._snapshot(inc["id"], "escalated")
            inc["snapshot"] = photo or inc["snapshot"]
            self._save(inc, hazard, sensors, robot, now)
            self._enqueue(inc, "ESCALATED", hazard, sensors, robot, photo)
        else:
            self._save(inc, hazard, sensors, robot, now)

        if level == 0:
            self._none_since = self._none_since or now
            if now - self._none_since >= self.c["resolve_after_s"]:
                self.store.execute("UPDATE incidents SET resolved_at=?, level=0 WHERE id=?", (now, inc["id"]))
                if self.c.get("send_resolved", False):
                    self._enqueue(inc, "RESOLVED", hazard, sensors, robot, None)
                log.info("incident %s resolved", inc["id"])
                self.active, self._none_since = None, None
        else:
            self._none_since = None

    def acknowledge(self):
        if self.active:
            self.store.execute("UPDATE incidents SET acknowledged=1 WHERE id=?", (self.active["id"],))
            self.active["acknowledged"] = 1

    def _open(self, hazard, sensors, robot, now):
        inc_id = "FS-" + datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M%S")
        photo = self._snapshot(inc_id, "opened")
        inc = {"id": inc_id, "opened_at": now, "max_level": hazard["level"], "snapshot": photo,
               "acknowledged": 0, "headline": hazard.get("headline")}
        self.store.execute(
            "INSERT INTO incidents (id, opened_at, updated_at, level, max_level, type, confidence, reasons,"
            " sensors, robot, snapshot, headline) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (inc_id, now, now, hazard["level"], hazard["level"], hazard["type"], hazard["confidence"],
             json.dumps(hazard["reasons"]), json.dumps(sensors), json.dumps(robot), photo,
             inc["headline"]))
        self.active = inc
        log.warning("incident %s opened: %s (%s)", inc_id, hazard.get("headline") or hazard["name"],
                    hazard["type"])
        self._enqueue(inc, "OPENED", hazard, sensors, robot, photo)

    def _save(self, inc, hazard, sensors, robot, now):
        self.store.execute(
            "UPDATE incidents SET updated_at=?, level=?, max_level=?, type=CASE WHEN ?='none' THEN type ELSE ? END,"
            " confidence=MAX(confidence, ?), sensors=?, robot=?, snapshot=?, headline=? WHERE id=?",
            (now, hazard["level"], inc["max_level"], hazard["type"], hazard["type"], hazard["confidence"],
             json.dumps(sensors), json.dumps(robot), inc["snapshot"], inc.get("headline"), inc["id"]))

    def _enqueue(self, inc, kind, hazard, sensors, robot, photo):
        if kind != "RESOLVED" and inc["max_level"] < self.notify_min_level:
            return
        text = format_message(inc["id"], kind, hazard, sensors, robot)
        now = time.time()
        self.store.execute(
            "INSERT INTO outbox (incident_id, kind, text, photo, created_at, next_try_at) VALUES (?,?,?,?,?,?)",
            (inc["id"], kind, text, photo, now, now))

    def recent(self, n=20):
        rows = self.store.query("SELECT * FROM incidents ORDER BY opened_at DESC LIMIT ?", (n,))
        for r in rows:
            r["reasons"] = json.loads(r["reasons"] or "[]")
            r["sensors"] = json.loads(r["sensors"] or "{}")
            r["robot"] = json.loads(r["robot"] or "{}")
            r["max_level_name"] = LEVEL_NAMES.get(r["max_level"], "?")
            r["headline"] = r.get("headline") or r["max_level_name"]
            r["snapshot"] = Path(r["snapshot"]).name if r["snapshot"] else None
        return rows


def format_message(inc_id, kind, hazard, sensors, robot):
    when = datetime.now().strftime("%d %b %Y, %H:%M:%S")
    esc = html.escape
    if kind == "RESOLVED":
        return f"✅ <b>FireSentry {esc(inc_id)}: all clear</b>\nNo hazard detected for a while. {when}"
    level = hazard["level"]
    head = hazard.get("headline") or LEVEL_NAMES.get(level, "Checking")
    gas = hazard.get("gas") or {}
    fire, smoke = hazard.get("fire") or {}, hazard.get("smoke") or {}
    lines = [
        f"<b>{'💨 SMOKE SENSOR' if hazard.get('name') == 'SMOKE SENSOR' else TAGS.get(level, 'FireSentry')}</b>",
        f"<b>{esc(head)}</b>",
        f"<i>{NOTES.get(level, 'Not confirmed.')}</i>",
        f"<b>Incident:</b> {esc(inc_id)} ({'new' if kind == 'OPENED' else 'escalated'})",
        f"<b>Type:</b> {esc(str(hazard['type']))}",
        f"<b>Time:</b> {when}",
        f"<b>Model confidence:</b> fire {fire.get('mean_conf', 0):.2f} · smoke {smoke.get('mean_conf', 0):.2f}",
        f"<b>MQ-2:</b> {gas.get('value')} (baseline {gas.get('baseline')}, Δ {gas.get('delta')})",
        f"<b>Distance:</b> front {sensors.get('front')} cm · rear {sensors.get('rear')} cm",
        f"<b>Robot:</b> {esc(str(robot.get('mode')))} / {esc(str(robot.get('state')))}",
    ]
    if hazard.get("reasons"):
        lines.append("<b>Why:</b> " + esc("; ".join(hazard["reasons"])))
    return "\n".join(lines)
