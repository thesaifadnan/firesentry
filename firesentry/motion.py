"""Motion arbiter: the only place that decides which movement command reaches the Arduino.

Callers request a command with a short time-to-live. A 10 Hz loop re-sends the active
command as a keep-alive (the firmware stops after 350 ms without one). When nothing is
requested, or a request expires, the robot stops. E-stop overrides everything.
"""
import logging
import threading
import time

log = logging.getLogger("firesentry.motion")


class MotionController:
    def __init__(self, link, hz=10):
        self.link = link
        self.period = 1.0 / hz
        self._lock = threading.Lock()
        self._cmd = "S"
        self._source = ""
        self._expires = 0.0
        self.estop = False
        self.hazard_latched = False
        self._last_sent = ""
        self._last_idle_send = 0.0
        self._stop = threading.Event()
        threading.Thread(target=self._run, name="motion", daemon=True).start()

    def request(self, cmd, source, ttl=0.3):
        """Ask for F/B/L/R for `ttl` seconds. Returns False if refused."""
        if cmd not in ("F", "B", "L", "R"):
            raise ValueError(cmd)
        with self._lock:
            if self.estop or self.hazard_latched:
                return False
            self._cmd, self._source, self._expires = cmd, source, time.monotonic() + ttl
        return True

    def halt(self, source=""):
        with self._lock:
            self._cmd, self._source, self._expires = "S", source, 0.0
        self.link.send("S")
        self._last_sent = "S"

    def set_estop(self, on: bool):
        with self._lock:
            self.estop = on
            self._cmd, self._expires = "S", 0.0
        if on:
            self.link.send("P")
            log.warning("E-STOP engaged")
        else:
            self.link.send("U")
            self.hazard_latched = False
            log.info("E-STOP released")
        self._last_sent = "P" if on else "U"

    def latch_hazard(self):
        with self._lock:
            self.hazard_latched = True
            self._cmd, self._expires = "S", 0.0
        self.link.send("C")
        self._last_sent = "C"

    def clear_hazard(self):
        with self._lock:
            self.hazard_latched = False
        if not self.estop:
            self.link.send("U")
            self._last_sent = "U"

    def active(self):
        with self._lock:
            if self._cmd != "S" and time.monotonic() < self._expires:
                return self._cmd, self._source
        return "S", ""

    def _run(self):
        while not self._stop.is_set():
            t0 = time.monotonic()
            with self._lock:
                estop, latched = self.estop, self.hazard_latched
                cmd = self._cmd if time.monotonic() < self._expires else "S"
            if estop:
                if t0 - self._last_idle_send > 1.0:
                    self.link.send("P")          # re-assert in case the Arduino reset
                    self._last_idle_send = t0
            elif latched:
                if t0 - self._last_idle_send > 1.0:
                    self.link.send("C")
                    self._last_idle_send = t0
            elif cmd != "S":
                self.link.send(cmd)
                self._last_sent = cmd
            elif self._last_sent != "S" or t0 - self._last_idle_send > 1.0:
                self.link.send("S")
                self._last_sent = "S"
                self._last_idle_send = t0
            time.sleep(max(0.0, self.period - (time.monotonic() - t0)))
