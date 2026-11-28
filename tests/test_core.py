"""Hardware-free tests:  python -m pytest -q"""
import time

import yaml
import pytest

from firesentry.config import ROOT
from firesentry.fusion import HazardFusion
from firesentry.incidents import IncidentManager, Store
from firesentry.navigator import Navigator, has_room
from firesentry.serial_link import Telemetry, parse_telemetry

CFG = yaml.safe_load(open(ROOT / "config.yaml"))


# ---------- serial protocol ----------
def test_parse_v3_and_v2_lines():
    t = parse_telemetry("F_DIST:45,B_DIST:999,GAS:115,LOCK:0,PAUSE:1,HAZ:0,MOVE:F")
    assert (t.front, t.rear, t.gas, t.paused, t.move) == (45, 999, 115, True, "F")
    old = parse_telemetry("garbageF_DIST:12,B_DIST:-1,GAS:640")
    assert (old.front, old.rear, old.gas, old.gas_lock) == (12, -1, 640, False)
    assert parse_telemetry("ACK:F") is None
    assert parse_telemetry("F_DIST:x,B_DIST:1,GAS:1") is None


def test_has_room():
    assert has_room(999, 45) and has_room(60, 45)
    assert not has_room(-1, 45) and not has_room(30, 45)


# ---------- fusion ----------
def _fusion():
    f = HazardFusion(CFG["fusion"])
    t0 = 1000.0
    for i in range(700):                       # 70 s of normal gas -> warm-up done
        f.add_gas(115, False, now=t0 + i * 0.1)
    return f, t0 + 70


FIRE = [{"role": "fire", "conf": 0.7, "box": [0, 0, 10, 10]}]
WAIT = CFG["fusion"]["fire_alert_after_s"]          # seconds of continuous fire before alerting
SMOKE = [{"role": "smoke", "conf": 0.7, "box": [0, 0, 10, 10]}]


def _see(f, dets, t0, secs, gas=None, step=0.2):
    """Feed detections (and optionally gas) for `secs`, evaluating as the app does."""
    s = None
    for i in range(int(secs / step)):
        t = t0 + i * step
        if gas is not None:
            f.add_gas(gas, False, now=t)
        f.add_detections(dets, None, True, now=t)
        s = f.evaluate(now=t)
    return s


def test_quiet_when_nothing_seen():
    f, t = _fusion()
    s = _see(f, [], t, 3)
    assert s["level"] == 0 and s["headline"] == "All clear"


def test_single_false_positive_is_only_checking():
    f, t = _fusion()
    for i in range(8):
        f.add_detections(FIRE if i in (2, 5) else [], None, True, now=t + i * 0.12)
    assert f.evaluate(now=t + 1)["level"] == 1


def test_fire_alerts_only_after_the_timer():
    f, t = _fusion()
    s = _see(f, FIRE, t, WAIT - 3)
    assert s["level"] == 1 and "alert in" in s["headline"]
    s = _see(f, FIRE, t + WAIT - 3, 4)
    assert s["level"] == 2 and s["headline"] == "Fire detected by the camera" and s["name"] == "FIRE DETECTED"


def test_short_gap_does_not_restart_the_timer_but_long_gap_does():
    f, t = _fusion()
    half = WAIT / 2
    _see(f, FIRE, t, half)
    _see(f, [], t + half, 1.0)                 # 1 s of missed frames
    s = _see(f, FIRE, t + half + 1, half + 1)
    assert s["level"] == 2
    f, t = _fusion()
    _see(f, FIRE, t, half)
    _see(f, [], t + half, 6)                   # gone for 6 s: start again
    s = _see(f, FIRE, t + half + 6, half + 1)
    assert s["level"] == 1


def test_fire_plus_smoke_sensor_is_fire_alarm():
    f, t = _fusion()
    s = _see(f, FIRE, t, 6, gas=115 + 80)
    assert s["level"] == 3 and s["headline"] == "Fire alarm: camera and smoke sensor agree"


def test_gas_rise_alone_warns_and_lock_is_alarm():
    f, t = _fusion()
    s = _see(f, [], t, 5, gas=115 + 130)
    assert s["level"] == 2 and s["name"] == "SMOKE SENSOR"
    f.add_gas(650, True, now=t + 5.1)
    s = f.evaluate(now=t + 5.2)
    assert s["level"] == 3 and s["headline"] == "Fire alarm: very high smoke level"


def test_gas_ignored_during_warmup():
    f = HazardFusion(CFG["fusion"])
    for i in range(50):
        f.add_gas(300 if i > 10 else 115, False, now=i * 0.1)
    assert f.evaluate(now=5)["level"] == 0


def test_camera_smoke_ignored_without_the_smoke_sensor():
    f, t = _fusion()
    s = _see(f, SMOKE, t, 20)                  # a dark corner the model calls smoke
    assert s["level"] == 0 and not s["smoke"]["counted"]


def test_camera_smoke_counts_with_the_smoke_sensor():
    f, t = _fusion()
    s = _see(f, SMOKE, t, 6, gas=115 + 80)
    assert s["smoke"]["counted"] and s["level"] >= 1


def test_level_falls_only_after_hold():
    f, t = _fusion()
    _see(f, FIRE, t, WAIT + 1)
    assert f.evaluate(now=t + WAIT + 1)["level"] == 2
    e = t + WAIT + 5
    for i in range(8):
        f.add_detections([], None, True, now=e + i * 0.12)
    assert f.evaluate(now=e + 1)["level"] == 2          # still holding
    assert f.evaluate(now=e + 7)["level"] == 0


# ---------- incidents: one hazard, one incident ----------
def test_incident_dedup(tmp_path):
    cfg = dict(CFG["incidents"], snapshot_dir=str(tmp_path / "snaps"), resolve_after_s=0.2)
    store = Store(str(tmp_path / "db.sqlite"))
    im = IncidentManager(cfg, store, lambda: b"\xff\xd8jpeg", notify_min_level=2)
    hz = {"level": 2, "name": "WARNING", "type": "fire", "reasons": ["x"], "confidence": 0.6,
          "gas": {}, "fire": {}, "smoke": {}}
    for _ in range(30):                                  # same fire seen 30 times
        im.update(hz, {"front": 50}, {"mode": "auto", "state": "HAZARD"})
    im.update(dict(hz, level=3, name="CRITICAL"), {}, {})
    for _ in range(5):
        im.update(dict(hz, level=3, name="CRITICAL"), {}, {})
    im.update(dict(hz, level=0, name="NONE", type="none"), {}, {})
    time.sleep(0.25)
    im.update(dict(hz, level=0, name="NONE", type="none"), {}, {})
    kinds = [r["kind"] for r in store.query("SELECT kind FROM outbox ORDER BY id")]
    assert kinds == ["OPENED", "ESCALATED"]            # no "all clear" message to Telegram
    inc = store.query("SELECT resolved_at FROM incidents")[0]
    assert inc["resolved_at"] is not None                # but it is recorded as resolved
    assert len(store.query("SELECT id FROM incidents")) == 1


# ---------- navigator ----------
class FakeMotion:
    def __init__(self):
        self.log, self.hazard_latched = [], False

    def request(self, cmd, source, ttl=0.3):
        self.log.append(cmd)
        return True

    def halt(self, source=""):
        self.log.append("S")

    def latch_hazard(self):
        self.hazard_latched = True

    def clear_hazard(self):
        self.hazard_latched = False


def test_nav_latches_on_alarm_and_faults_on_stale():
    m = FakeMotion()
    nav = Navigator(CFG["navigation"], m)
    nav.set_mode("auto")
    tel = Telemetry(front=200, rear=200, gas=115, ts=time.monotonic())
    nav.tick(tel, True, True, 0)
    assert nav.state == "LOOK"
    nav.tick(tel, True, True, 3)
    assert nav.state == "HAZARD" and m.hazard_latched
    nav.acknowledge_hazard()                  # alarm still on: stays latched
    nav.tick(tel, True, True, 3)
    assert m.hazard_latched and nav.state == "HAZARD"
    nav.tick(tel, True, True, 0)              # alarm gone: latch clears, look around
    assert not m.hazard_latched and nav.state == "LOOK"
    nav.tick(tel, False, True, 0)
    assert nav.state == "FAULT"


def test_nav_turns_away_from_obstacle():
    m = FakeMotion()
    nav = Navigator(CFG["navigation"], m)
    nav.set_mode("auto")
    nav._go("EXPLORE")
    nav.tick(Telemetry(front=CFG["navigation"]["clear_cm"] - 5, rear=200, ts=time.monotonic()), True, True, 0)
    assert nav.state == "TURN_AWAY"
    assert "F" not in m.log


def test_silent_arduino_is_reset(monkeypatch):
    """A board that stops talking (froze) gets its port reopened, which resets it."""
    import firesentry.serial_link as sl
    monkeypatch.setattr(sl, "SILENT_RESET_S", 0.3)
    opened = []

    class Silent:
        def __init__(self):
            opened.append(self)
        def readline(self):
            time.sleep(0.05)
            return b"F_DIST:50,B_DIST:50,GAS:100\n" if len(opened) > 1 else b""
        def write(self, b): return len(b)
        def close(self): pass

    link = sl.ArduinoLink("/dev/null", 115200)
    monkeypatch.setattr(link, "_open", lambda: Silent())
    link.start()
    deadline = time.time() + 3
    while time.time() < deadline and link.telemetry().front != 50:
        time.sleep(0.05)
    link._stop.set()
    assert link.resets >= 1 and len(opened) >= 2 and link.telemetry().front == 50


def test_telegram_messages_are_spaced_out(tmp_path):
    from firesentry.notifier import TelegramNotifier
    store = Store(str(tmp_path / "db.sqlite"))
    sent = []
    n = TelegramNotifier(store, "token", "chat", min_gap_s=0.6)
    n._send = lambda row: sent.append((time.time(), row["kind"]))
    now = time.time()
    for kind in ("OPENED", "ESCALATED"):
        store.execute("INSERT INTO outbox (incident_id, kind, text, created_at, next_try_at) VALUES ('X', ?, 't', ?, ?)",
                      (kind, now, now))
    n.kick()
    deadline = time.time() + 4
    while len(sent) < 2 and time.time() < deadline:
        time.sleep(0.05)
    assert [k for _, k in sent] == ["OPENED", "ESCALATED"]      # both delivered, in order
    assert sent[1][0] - sent[0][0] >= 0.55                       # but spaced out
