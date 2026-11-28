"""Main-process side of the vision process: starts it, restarts it, keeps the latest frame/detections."""
import logging
import multiprocessing as mp
import threading
import time

log = logging.getLogger("firesentry.vision")


class VisionClient:
    def __init__(self, cfg, sim=False, on_detection=None):
        self.cfg = cfg
        self.sim = sim
        self.on_detection = on_detection
        self._ctx = mp.get_context("spawn")
        self._proc = None
        self._conn = None
        self._lock = threading.Lock()
        self.frame_cond = threading.Condition()
        self.jpeg = None
        self.jpeg_seq = 0
        self.jpeg_ts = 0.0              # wall time the frame was captured
        self.jpeg_size = (0, 0)
        self.annot = None               # last frame with boxes drawn (evidence photo)
        self.yaw = None                 # visual gyro {"deg", "ok", "ts"}
        self.yaw_mono = 0.0
        self.annot_mono = 0.0
        self.last_det = None
        self.last_det_mono = 0.0
        self.status = {}
        self.last_status_mono = 0.0
        self.restarts = 0
        self._stop = threading.Event()
        self._sim_state = {"fire": False, "smoke": False}

    def start(self):
        threading.Thread(target=self._supervise, name="vision-supervisor", daemon=True).start()

    def stop(self):
        self._stop.set()
        try:
            if self._conn:
                self._conn.send(("stop", None))
        except Exception:
            pass
        if self._proc:
            self._proc.join(timeout=3)
            if self._proc.is_alive():
                self._proc.terminate()

    def set_stream(self, profile):
        """profile: {"width", "quality", "fps"}"""
        try:
            self._conn.send(("stream", dict(profile)))
            return True
        except Exception:
            return False

    def gyro(self):
        """Latest visual-gyro reading, or None if stale."""
        if self.yaw and time.monotonic() - self.yaw_mono < 0.5:
            return self.yaw
        return None

    def send_sim_pose(self, pose):
        try:
            self._conn.send(("sim_pose", dict(pose)))
        except Exception:
            pass

    def set_sim(self, fire=None, smoke=None):
        if fire is not None:
            self._sim_state["fire"] = bool(fire)
        if smoke is not None:
            self._sim_state["smoke"] = bool(smoke)
        try:
            self._conn.send(("sim", dict(self._sim_state)))
        except Exception:
            pass

    # ---- health ----
    def detection_age(self):
        return time.monotonic() - self.last_det_mono if self.last_det_mono else float("inf")

    def healthy(self):
        return (self._proc is not None and self._proc.is_alive()
                and self.detection_age() < self.cfg["vision"]["stale_after_s"])

    def snapshot(self):
        """Evidence photo: the latest frame with detection boxes if one is recent, else the live frame."""
        if self.annot and time.monotonic() - self.annot_mono < 3.0:
            return self.annot
        with self.frame_cond:
            return self.jpeg

    def summary(self):
        s = dict(self.status)
        s.update({"alive": bool(self._proc and self._proc.is_alive()), "restarts": self.restarts,
                  "detection_age_s": None if not self.last_det_mono else round(self.detection_age(), 2),
                  "healthy": self.healthy()})
        return s

    # ---- internals ----
    def _spawn(self):
        from .vision import vision_main
        parent, child = self._ctx.Pipe(duplex=True)
        proc = self._ctx.Process(target=vision_main, args=(dict(_plain(self.cfg)), child, self.sim),
                                 name="firesentry-vision", daemon=True)
        proc.start()
        child.close()
        self._proc, self._conn = proc, parent
        log.info("vision process started (pid %s)", proc.pid)
        if self.sim:
            self.set_sim()

    def _supervise(self):
        while not self._stop.is_set():
            if self._proc is None or not self._proc.is_alive():
                if self._proc is not None:
                    self.restarts += 1
                    log.error("vision process died (exit %s); restarting", self._proc.exitcode)
                    self._stop.wait(3.0)
                self._spawn()
            try:
                if not self._conn.poll(0.5):
                    continue
                kind, payload = self._conn.recv()
            except (EOFError, OSError):
                self._proc.join(timeout=1)
                if self._proc.is_alive():
                    self._proc.terminate()
                continue
            if kind == "frame":
                jpg, ts, w, h = payload
                with self.frame_cond:
                    self.jpeg, self.jpeg_ts, self.jpeg_size = jpg, ts, (w, h)
                    self.jpeg_seq += 1
                    self.frame_cond.notify_all()
            elif kind == "yaw":
                self.yaw, self.yaw_mono = payload, time.monotonic()
            elif kind == "annot":
                self.annot, self.annot_mono = payload, time.monotonic()
            elif kind == "det":
                self.last_det, self.last_det_mono = payload, time.monotonic()
                if self.on_detection:
                    try:
                        self.on_detection(payload)
                    except Exception:
                        log.exception("detection handler failed")
            elif kind == "status":
                self.status, self.last_status_mono = payload, time.monotonic()


def _plain(obj):
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_plain(v) for v in obj]
    return obj
