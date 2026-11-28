"""FireSentry V2 main application.

    python -m firesentry.app            # on the rover
    python -m firesentry.app --sim      # no hardware: simulated Arduino, camera and detector

Login: every page, API call, WebSocket, video and snapshot needs the dashboard login
(DASHBOARD_USER / DASHBOARD_PASS from .env). The browser signs in on /login and gets a signed,
HttpOnly, SameSite=Strict session cookie; scripts may send HTTP Basic Auth instead. The app
refuses to start without the login set. Repeated failed logins from one address are blocked.

Remote access (Tailscale Funnel or any reverse proxy on the Pi itself): requests that arrive
from 127.0.0.1 / ::1 carry the real visitor address in X-Forwarded-For; it is trusted only
from loopback, so nobody on the network can fake it. Internet logins also share a global
brake: 40 failures in 10 minutes pause internet logins for 10 minutes (Wi-Fi logins still work).

Live connection (dashboard)
  /ws        JSON both ways: state pushed 5x per second; drive / stop / ping from the browser.
             Holding a drive button sends the command every 100 ms; the motors keep running
             as long as they arrive (0.6 s dead-man), and stop at once on release or disconnect.
  /ws/video  JPEG frames. The browser asks for the next frame after it has shown the previous
             one, so frames never queue up on a slow link: the delay stays low and only the
             frame rate drops.

Process layout
  main process   Flask web server, Arduino serial link, motion arbiter, navigation FSM,
                 hazard fusion, incidents, Telegram worker, system monitor (all light threads)
  vision process camera capture, YOLO inference, JPEG encoding (heavy, isolated)
"""
import argparse
import collections
import hmac
import html
import json
import logging
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, Response, abort, jsonify, redirect, request, send_from_directory, session

from .config import ROOT, load_config
from .fusion import HazardFusion, apply_alert
from .incidents import IncidentManager, Store
from .logbuf import recent, setup_logging
from .monitor import SystemMonitor
from .motion import MotionController
from .navigator import Navigator
from .notifier import TelegramNotifier
from .serial_link import ArduinoLink
from .vision_client import VisionClient

log = logging.getLogger("firesentry.app")

MANUAL_TTL_S = 0.6          # dead-man: manual motion stops this long after the last command


class FireSentry:
    def __init__(self, cfg, sim=False):
        self.cfg = cfg
        self.sim = sim
        self.started = time.time()
        self.link = ArduinoLink(cfg.arduino.port, cfg.arduino.baud, sim=sim)
        self.motion = MotionController(self.link)
        self.nav = Navigator(cfg["navigation"], self.motion, cfg["fusion"])
        self.fusion = HazardFusion(cfg["fusion"])
        self._fusion_lock = threading.Lock()
        self.fused = self.fusion.state          # fusion only
        self.hazard = apply_alert(self.fused, None)   # fusion + navigator alerts (what users see)
        self.vision = VisionClient(cfg, sim=sim, on_detection=self._on_detection)
        self.store = Store(cfg.incidents.db_path)
        self.incidents = IncidentManager(cfg["incidents"], self.store, self.vision.snapshot,
                                         notify_min_level=cfg.telegram.notify_min_level)
        self.notifier = TelegramNotifier(self.store, cfg.telegram.token, cfg.telegram.chat_id,
                                         cfg.telegram.retry_max_s, cfg["telegram"].get("min_gap_s", 30))
        self.monitor = SystemMonitor()
        self.gas_history = collections.deque(maxlen=300)    # 5 min at 1 Hz
        self.nav_history = collections.deque(maxlen=12)
        self._last_moving = time.monotonic()
        self._last_gas_ts = 0.0
        self._last_nav_state = None
        self.loop_hz = 0.0
        self.stream_profile = cfg["vision"].get("stream_profile", "hd")
        self.clients = 0

    # ---- lifecycle ----
    def start(self):
        self.link.start()
        self.vision.start()
        threading.Thread(target=self._loop, name="control", daemon=True).start()
        log.info("FireSentry started%s", " in SIM mode" if self.sim else "")

    def shutdown(self):
        log.info("shutting down")
        self.nav.set_mode("manual")
        self.motion.halt("shutdown")
        self.link.stop()
        self.vision.stop()

    # ---- control loop (10 Hz) ----
    def stationary(self):
        return time.monotonic() - self._last_moving > 0.4

    def _on_detection(self, payload):
        with self._fusion_lock:
            self.fusion.add_detections(payload["dets"], payload.get("flicker"), self.stationary())

    def _fresh_detections(self, max_age=1.0):
        """Latest detections for steering (empty if older than max_age) and the frame size."""
        det = self.vision.last_det
        size = (self.cfg.camera.width, self.cfg.camera.height)
        if not det:
            return [], size
        size = (det.get("w") or size[0], det.get("h") or size[1])
        return (det["dets"] if self.vision.detection_age() < max_age else []), size

    def _loop(self):
        period, n, t_rate, last_inc, last_hist = 0.1, 0, time.monotonic(), 0.0, 0.0
        while True:
            t0 = time.monotonic()
            try:
                tel = self.link.telemetry()
                fresh = tel.age() < self.cfg.arduino.stale_after_s
                if self.motion.active()[0] != "S" or (fresh and tel.move != "S"):
                    self._last_moving = t0
                with self._fusion_lock:
                    if fresh and tel.ts != self._last_gas_ts:
                        self._last_gas_ts = tel.ts
                        self.fusion.add_gas(tel.gas, tel.gas_lock)
                    self.fused = self.fusion.evaluate()
                dets, frame_size = self._fresh_detections()
                if self.sim:
                    from .sim import WORLD
                    WORLD["fire_on"] = self.vision._sim_state.get("fire", False)
                    self.vision.send_sim_pose({k: WORLD[k] for k in ("x", "y", "heading", "fire_xy")})
                self.nav.tick(tel, fresh, self.vision.healthy(), self.fused, dets=dets,
                              frame_size=frame_size, yaw=self.vision.gyro())
                self.hazard = apply_alert(self.fused, self.nav.alert)
                if self.nav.state != self._last_nav_state:
                    self._last_nav_state = self.nav.state
                    self.nav_history.appendleft({"t": time.time(), "state": self.nav.state,
                                                 "detail": self.nav.detail})
                if t0 - last_hist >= 1.0 and fresh:
                    last_hist = t0
                    self.gas_history.append([round(time.time()), tel.gas,
                                             self.hazard["gas"].get("baseline")])
                if t0 - last_inc >= 0.5:
                    last_inc = t0
                    before = self.notifier.pending()
                    self.incidents.update(self.hazard, self._sensors(tel), self.nav.summary())
                    if self.notifier.pending() != before:
                        self.notifier.kick()
            except Exception:
                log.exception("control loop error")
                self.motion.halt("loop-error")
            n += 1
            if t0 - t_rate >= 2.0:
                self.loop_hz, n, t_rate = n / (t0 - t_rate), 0, t0
            time.sleep(max(0.0, period - (time.monotonic() - t0)))

    def _sensors(self, tel):
        return {"front": tel.front, "rear": tel.rear, "gas": tel.gas, "gas_lock": tel.gas_lock}

    # ---- commands from the dashboard ----
    def manual_drive(self, cmd, ttl=0.35):
        """Manual motion. The operator is in charge: a detection does not block driving, but the
        E-STOP, the hazard latch and every Arduino interlock (obstacles, gas lock) still do."""
        if self.nav.mode != "manual":
            return False, "switch to manual to drive"
        if self.motion.estop:
            return False, "E-STOP is on"
        if self.motion.hazard_latched:
            return False, "hazard latched - acknowledge first"
        tel = self.link.telemetry()
        if tel.age() > self.cfg.arduino.stale_after_s:
            return False, "Arduino offline"
        ok = self.motion.request(cmd, "manual", ttl=ttl)
        return ok, "moving" if ok else "refused"

    def _shown_detections(self):
        """Boxes for the dashboard: camera smoke only when the MQ-2 agrees (it fires on shadows)."""
        dets = (self.vision.last_det or {}).get("dets", [])
        smoke_ok = bool((self.fused.get("smoke") or {}).get("counted"))
        return [d for d in dets if d["role"] == "fire" or smoke_ok]

    POWER_CMDS = {"shutdown": ["sudo", "-n", "/usr/sbin/shutdown", "-h", "now"],
                  "reboot": ["sudo", "-n", "/usr/sbin/shutdown", "-r", "now"]}

    def power(self, action):
        """Shut down or restart the Pi from the dashboard. Motors are locked first. Needs the
        sudoers rule from deploy/install.sh (exactly these two commands, no password)."""
        if self.sim:
            return False, "not available in simulation"
        cmd = self.POWER_CMDS[action]
        allowed = subprocess.run(["sudo", "-n", "-l"] + cmd[2:], capture_output=True).returncode == 0
        if not allowed:
            return False, "the rover is not allowed to do this yet - run deploy/install.sh on the Pi"
        log.warning("%s requested from the dashboard - locking motors", action)
        self.nav.set_mode("manual")
        self.motion.set_estop(True)

        def later():
            time.sleep(1.5)                     # let the dashboard get its answer first
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                log.error("%s failed: %s", action, (r.stderr or r.stdout).strip())
        threading.Thread(target=later, daemon=True).start()
        return True, "shutting down" if action == "shutdown" else "restarting"

    def set_stream_profile(self, name):
        prof = (self.cfg["vision"].get("stream_profiles") or {}).get(name)
        if not prof:
            return False
        self.vision.set_stream(prof)
        self.stream_profile = name
        return True

    def state(self):
        tel = self.link.telemetry()
        v = self.vision.summary()
        v["profile"] = self.stream_profile
        v["frame_size"] = list(self.vision.jpeg_size)
        return {
            "time": time.time(),
            "uptime_s": round(time.time() - self.started),
            "sim": self.sim,
            "arduino": {"connected": self.link.connected,
                        "fresh": tel.age() < self.cfg.arduino.stale_after_s,
                        "firmware": self.link.firmware, "last_reply": self.link.last_reply,
                        "last_blocked": self.link.last_blocked, "blocked_now": self.link.blocked_recently(),
                        "recoveries": self.link.resets, "boot_info": self.link.boot_info,
                        "telemetry": tel.to_dict()},
            "motion": {"active": self.motion.active()[0], "source": self.motion.active()[1],
                       "estop": self.motion.estop,
                       "hazard_latched": self.motion.hazard_latched, "stationary": self.stationary()},
            "nav": self.nav.summary(),
            "nav_history": list(self.nav_history),
            "hazard": self.hazard,
            "vision": v,
            "detections": self._shown_detections(),
            "det_frame": [(self.vision.last_det or {}).get("w"), (self.vision.last_det or {}).get("h")],
            "det_age_s": None if not self.vision.last_det_mono else round(self.vision.detection_age(), 2),
            "incident": self.incidents.active and {"id": self.incidents.active["id"],
                                                   "max_level": self.incidents.active["max_level"],
                                                   "acknowledged": self.incidents.active["acknowledged"]},
            "telegram": self.notifier.summary(),
            "system": self.monitor.data,
            "loop_hz": round(self.loop_hz, 1),
            "limits": {"safety_cm": self.cfg["arduino"].get("safety_cm", 20), "clear_cm": self.cfg["navigation"]["clear_cm"],
                       "standoff_cm": self.cfg["navigation"].get("standoff_cm", 25)},
            "gyro": self.vision.gyro(),
            "clients": self.clients,
        }


# ---------------------------------------------------------------- login

class LoginGuard:
    """Blocks an address after `limit` failed logins within `window_s`. Logins that came through
    the internet tunnel also share a global limit, so many addresses cannot guess together."""

    def __init__(self, limit=8, window_s=600, remote_limit=40):
        self.limit, self.window_s, self.remote_limit = limit, window_s, remote_limit
        self.fails = collections.defaultdict(collections.deque)
        self.remote_fails = collections.deque()
        self.lock = threading.Lock()

    def _trim(self, q):
        while q and time.time() - q[0] > self.window_s:
            q.popleft()

    def blocked(self, addr, remote=False):
        with self.lock:
            q = self.fails[addr]
            self._trim(q)
            self._trim(self.remote_fails)
            return len(q) >= self.limit or (remote and len(self.remote_fails) >= self.remote_limit)

    def fail(self, addr, remote=False):
        with self.lock:
            self.fails[addr].append(time.time())
            if remote:
                self.remote_fails.append(time.time())

    def ok(self, addr):
        with self.lock:
            self.fails.pop(addr, None)


LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")


class TrustLocalProxy:
    """WSGI wrapper: honour X-Forwarded-For/-Proto/-Host only from a proxy on this machine
    (Tailscale Funnel / serve). Marks such requests as coming from the internet."""

    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        environ["firesentry.remote"] = False
        if environ.get("REMOTE_ADDR") in LOOPBACK and environ.get("HTTP_X_FORWARDED_FOR"):
            client = environ["HTTP_X_FORWARDED_FOR"].split(",")[-1].strip()
            if client:
                environ["REMOTE_ADDR"] = client
                environ["firesentry.remote"] = True
            proto = environ.get("HTTP_X_FORWARDED_PROTO", "").split(",")[-1].strip()
            if proto in ("http", "https"):
                environ["wsgi.url_scheme"] = proto
            host = environ.get("HTTP_X_FORWARDED_HOST", "").split(",")[-1].strip()
            if host:
                environ["HTTP_HOST"] = host
        return self.app(environ, start_response)


def _secret_key(path):
    """Session signing key, created once and kept in data/ (so logins survive restarts)."""
    p = Path(path)
    if p.exists() and len(p.read_bytes()) >= 32:
        return p.read_bytes()
    p.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
    return key


# The Android app holds no secrets (no address, no login), so it can be downloaded before signing in.
PUBLIC = {"/login", "/static/login.css", "/static/manifest.json", "/static/icon.svg", "/favicon.ico",
          "/static/FireSentry.apk", "/app"}
API_PREFIXES = ("/api/", "/ws", "/video", "/frame.jpg", "/snapshots/")


def create_app(fs, user=None, password=None, secret_key=None):
    if user is None and password is None:
        user, password = fs.cfg.dashboard.user, fs.cfg.dashboard.password
    if not user or not password:
        raise RuntimeError("DASHBOARD_USER and DASHBOARD_PASS must be set in .env")
    user_b, pass_b = user.encode(), password.encode()
    web = ROOT / "web"
    app = Flask(__name__, static_folder=None)
    app.wsgi_app = TrustLocalProxy(app.wsgi_app)
    app.secret_key = secret_key or _secret_key(ROOT / "data" / "secret_key")
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict",
                      SESSION_COOKIE_NAME="firesentry", PERMANENT_SESSION_LIFETIME=timedelta(days=7))
    guard = LoginGuard()
    session_tag = hmac.new(app.secret_key, user_b + b"\0" + pass_b, "sha256").hexdigest()[:16]

    def check(u, p):
        # compare both (no short-circuit) in constant time
        ok_u = hmac.compare_digest((u or "").encode(), user_b)
        ok_p = hmac.compare_digest((p or "").encode(), pass_b)
        return ok_u and ok_p

    def signed_in():
        # the tag changes when the password changes, which signs out every old session
        if session.get("tag") == session_tag:
            return True
        auth = request.authorization
        return bool(auth and auth.type == "basic" and check(auth.username, auth.password))

    def same_origin():
        origin = request.headers.get("Origin")
        if not origin:
            return True
        origins = {o.strip() for o in origin.split(",")}        # some clients repeat the header
        return len(origins) == 1 and urlparse(origins.pop()).netloc == request.host

    @app.before_request
    def require_login():
        if request.path in PUBLIC or signed_in():
            return None
        if request.path.startswith(API_PREFIXES):
            return jsonify(ok=False, msg="sign in required"), 401
        nxt = request.full_path if request.query_string else request.path
        return redirect("/login?next=" + nxt)

    @app.after_request
    def headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp

    # ---- login ----
    def login_page(error="", status=200, username=""):
        page = (web / "login.html").read_text()
        page = page.replace("{{error}}", html.escape(error)).replace("{{username}}", html.escape(username))
        page = page.replace("{{error_class}}", "" if error else "hidden")
        return Response(page, status, mimetype="text/html")

    @app.get("/login")
    def login_get():
        if signed_in():
            return redirect("/")
        return login_page()

    @app.post("/login")
    def login_post():
        addr = request.remote_addr or "?"
        remote = bool(request.environ.get("firesentry.remote"))
        if not same_origin():
            abort(403)
        if guard.blocked(addr, remote):
            return login_page("Too many failed attempts. Try again in 10 minutes.", 429)
        u, p = request.form.get("username", ""), request.form.get("password", "")
        if not check(u, p):
            guard.fail(addr, remote)
            log.warning("failed dashboard login from %s%s", addr, " (internet)" if remote else "")
            time.sleep(0.6)                                   # slow down guessing
            return login_page("Wrong username or password.", 401, u)
        guard.ok(addr)
        session.clear()
        session["tag"] = session_tag
        session.permanent = request.form.get("remember") == "on"
        log.info("dashboard login from %s%s", addr, " (internet)" if remote else "")
        nxt = request.args.get("next", "/")
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/"
        return redirect(nxt)

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect("/login")

    # ---- pages and files ----
    @app.get("/")
    def index():
        resp = send_from_directory(web, "index.html")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/static/<path:name>")
    def static_files(name):
        return send_from_directory(web, name)

    @app.get("/app")
    def android_app():
        """Short link for the Android app: http(s)://<rover>/app"""
        return send_from_directory(web, "FireSentry.apk", as_attachment=True, download_name="FireSentry.apk",
                                   mimetype="application/vnd.android.package-archive")

    @app.get("/favicon.ico")
    def favicon():
        return send_from_directory(web, "icon.svg", mimetype="image/svg+xml")

    @app.get("/snapshots/<name>")
    def snapshot(name):
        if "/" in name or ".." in name:
            abort(404)
        return send_from_directory(Path(fs.cfg.incidents.snapshot_dir), name)

    @app.get("/video.mjpg")
    def video():
        """Plain MJPEG fallback (and for other tools). The dashboard uses /ws/video."""
        def gen():
            last = -1
            while True:
                with fs.vision.frame_cond:
                    fs.vision.frame_cond.wait_for(lambda: fs.vision.jpeg_seq != last, timeout=2.0)
                    jpg, last = fs.vision.jpeg, fs.vision.jpeg_seq
                if jpg:
                    yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                           + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
        return Response(gen(), mimetype="multipart/x-mixed-replace; boundary=frame",
                        headers={"Cache-Control": "no-store"})

    @app.get("/frame.jpg")
    def frame():
        with fs.vision.frame_cond:
            jpg = fs.vision.jpeg
        if not jpg:
            abort(503)
        return Response(jpg, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})

    # ---- REST API ----
    @app.get("/api/state")
    def api_state():
        return jsonify(fs.state())

    @app.get("/api/gas_history")
    def api_gas():
        return jsonify(list(fs.gas_history))

    @app.get("/api/incidents")
    def api_incidents():
        return jsonify(fs.incidents.recent(20))

    @app.get("/api/logs")
    def api_logs():
        return jsonify(recent(120))

    @app.post("/api/drive")
    def api_drive():
        cmd = (request.get_json(silent=True) or {}).get("cmd", "")
        if cmd not in ("F", "B", "L", "R"):
            return jsonify(ok=False, msg="bad command"), 400
        ok, msg = fs.manual_drive(cmd)
        return jsonify(ok=ok, msg=msg, blocked=fs.link.blocked_recently()), (200 if ok else 409)

    @app.post("/api/stop")
    def api_stop():
        fs.motion.halt("dashboard")
        return jsonify(ok=True)

    @app.post("/api/estop")
    def api_estop():
        on = bool((request.get_json(silent=True) or {}).get("on", True))
        if on:
            fs.nav.set_mode("manual")
        fs.motion.set_estop(on)
        return jsonify(ok=True, estop=on)

    @app.post("/api/mode")
    def api_mode():
        mode = (request.get_json(silent=True) or {}).get("mode")
        if mode not in ("manual", "auto"):
            return jsonify(ok=False, msg="mode must be manual or auto"), 400
        if mode == "auto" and fs.motion.estop:
            return jsonify(ok=False, msg="release E-STOP first"), 409
        fs.nav.set_mode(mode)
        return jsonify(ok=True, mode=mode)

    @app.post("/api/stream")
    def api_stream():
        name = (request.get_json(silent=True) or {}).get("profile")
        if not fs.set_stream_profile(name):
            return jsonify(ok=False, msg="unknown profile"), 400
        return jsonify(ok=True, profile=name)

    @app.post("/api/system/power")
    def api_power():
        action = (request.get_json(silent=True) or {}).get("action")
        if action not in ("shutdown", "reboot"):
            return jsonify(ok=False, msg="action must be shutdown or reboot"), 400
        ok, msg = fs.power(action)
        return jsonify(ok=ok, msg=msg), (200 if ok else 409)

    @app.post("/api/hazard/ack")
    def api_ack():
        fs.nav.acknowledge_hazard()
        fs.incidents.acknowledge()
        return jsonify(ok=True)

    @app.post("/api/telegram/test")
    def api_tg_test():
        fs.notifier.send_test()
        return jsonify(ok=True, enabled=fs.notifier.enabled)

    @app.post("/api/sim")
    def api_sim():
        if not fs.sim:
            return jsonify(ok=False, msg="not in sim mode"), 400
        from .sim import WORLD
        body = request.get_json(silent=True) or {}
        fs.vision.set_sim(fire=body.get("fire"), smoke=body.get("smoke"))
        if "gas_boost" in body:
            WORLD["gas_boost"] = int(body["gas_boost"])
        return jsonify(ok=True)

    # ---- WebSockets ----
    try:
        from flask_sock import Sock
    except ImportError:                     # dashboard falls back to polling
        log.warning("flask-sock not installed: live connection disabled")
        return app
    sock = Sock(app)

    @sock.route("/ws")
    def ws_control(ws):
        if not same_origin():
            log.warning("websocket refused: Origin=%s Host=%s XFF=%s XFH=%s remote=%s",
                        request.headers.get("Origin"), request.host, request.headers.get("X-Forwarded-For"),
                        request.headers.get("X-Forwarded-Host"), request.environ.get("REMOTE_ADDR"))
            ws.close()
            return
        send_lock, stop = threading.Lock(), threading.Event()
        fs.clients += 1

        def send(obj):
            with send_lock:
                ws.send(json.dumps(obj, default=str))

        def pusher():
            while not stop.is_set():
                try:
                    send({"t": "state", "d": fs.state()})
                except Exception:
                    break
                stop.wait(0.2)

        threading.Thread(target=pusher, daemon=True).start()
        try:
            while True:
                raw = ws.receive()
                if raw is None:
                    continue
                try:
                    m = json.loads(raw)
                except ValueError:
                    continue
                t = m.get("t")
                if t == "drive" and m.get("cmd") in ("F", "B", "L", "R"):
                    ok, msg = fs.manual_drive(m["cmd"], ttl=MANUAL_TTL_S)
                    if not ok:
                        send({"t": "drive", "ok": ok, "msg": msg, "cmd": m["cmd"]})
                elif t == "stop":
                    fs.motion.halt("dashboard")
                elif t == "ping":
                    send({"t": "pong", "id": m.get("id")})
        except Exception:
            pass                                       # client went away
        finally:
            stop.set()
            fs.clients = max(0, fs.clients - 1)
            if fs.motion.active()[1] == "manual":
                fs.motion.halt("dashboard disconnected")
                log.info("dashboard disconnected while driving - stopped")

    @sock.route("/ws/video")
    def ws_video(ws):
        if not same_origin():
            ws.close()
            return
        last = -1
        try:
            while True:
                if ws.receive() is None:               # the browser asks for each frame
                    continue
                with fs.vision.frame_cond:
                    fs.vision.frame_cond.wait_for(lambda: fs.vision.jpeg_seq != last, timeout=2.0)
                    jpg, last = fs.vision.jpeg, fs.vision.jpeg_seq
                if jpg:
                    ws.send(jpg)
        except Exception:
            pass

    return app


def main():
    parser = argparse.ArgumentParser(description="FireSentry V2")
    parser.add_argument("--sim", action="store_true", help="run without hardware")
    parser.add_argument("--config", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    setup_logging()
    cfg = load_config(args.config)
    if not cfg.dashboard.user or not cfg.dashboard.password:
        sys.exit("Refusing to start: set DASHBOARD_USER and DASHBOARD_PASS in .env (see .env.example)")
    fs = FireSentry(cfg, sim=args.sim)
    app = create_app(fs)
    fs.start()

    def _term(*_):
        fs.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _term)
    try:
        app.run(host=cfg.server.host, port=args.port or cfg.server.port, threaded=True, use_reloader=False)
    finally:
        fs.shutdown()


if __name__ == "__main__":
    main()
