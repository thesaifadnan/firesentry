"""Simulated Arduino (firmware V3 behaviour) in a small virtual room, for running the app
without hardware.

Run `python -m firesentry.app --sim` on the Mac or the Pi to test the dashboard, autonomous
behaviour, fusion, incidents and Telegram without the rover.

The room is 4 x 4 m with the rover starting in the middle facing +x. Turning changes the
heading, driving moves the rover; front/rear distances are ray-cast to the walls and to the
fire (a 15 cm round object). The simulated camera shows the fire where it really is relative
to the rover, so tracking and approach can be tested end to end.
"""
import math
import queue
import random
import threading
import time

WORLD = {"gas_boost": 0, "x": 0.0, "y": 0.0, "heading": 0.0, "fire_xy": (150.0, 110.0)}
ROOM = 200.0           # half size of the room, cm
FIRE_R = 15.0
SPEED = 35.0           # cm/s
TURN_RATE = 80.0       # deg/s
HFOV = 70.0


def _ray(x, y, ang_deg, fire_xy=None):
    """Distance from (x, y) along ang_deg to the room walls (and the fire, if given)."""
    a = math.radians(ang_deg)
    dx, dy = math.cos(a), math.sin(a)
    best = 1e9
    for t in ((ROOM - x) / dx if dx > 1e-9 else None, (-ROOM - x) / dx if dx < -1e-9 else None,
              (ROOM - y) / dy if dy > 1e-9 else None, (-ROOM - y) / dy if dy < -1e-9 else None):
        if t is not None and t > 0:
            best = min(best, t)
    if fire_xy:
        fx, fy = fire_xy[0] - x, fire_xy[1] - y
        along = fx * dx + fy * dy
        if along > 0:
            off = abs(fx * dy - fy * dx)
            if off < FIRE_R:
                best = min(best, along - math.sqrt(FIRE_R ** 2 - off ** 2))
    return best


def fire_box(pose, w, h):
    """Where the fire appears in a w x h camera frame for this pose, or None if out of view."""
    fx, fy = pose["fire_xy"][0] - pose["x"], pose["fire_xy"][1] - pose["y"]
    dist = max(1.0, math.hypot(fx, fy))
    rel = (math.degrees(math.atan2(fy, fx)) - pose["heading"] + 180) % 360 - 180   # + = to the left
    if abs(rel) > HFOV / 2:
        return None
    cx = w / 2 - rel / HFOV * w
    bh = min(h * 0.95, 26000.0 / dist * h / 720)
    bw = bh * 0.8
    cy = h * 0.6
    return [int(cx - bw / 2), int(max(0, cy - bh / 2)), int(cx + bw / 2), int(min(h, cy + bh / 2))]


class SimSerial:
    SAFETY_CM = 10
    TIMEOUT = 0.35

    def __init__(self):
        self._out = queue.Queue()
        self._lock = threading.Lock()
        self.front = 150.0
        self.rear = 120.0
        self.cmd = "S"
        self.last_move = 0.0
        self.paused = False
        self.hazard = False
        self.lock = False
        self.gas = 115.0
        self._closed = False
        self._out.put(b"FIRESENTRY_FW_V3_SIM\n")
        threading.Thread(target=self._world, daemon=True).start()

    # pyserial-like API
    def write(self, data: bytes):
        for ch in data.decode():
            self._handle(ch)
        return len(data)

    def readline(self):
        try:
            return self._out.get(timeout=0.2)
        except queue.Empty:
            return b""

    def reset_input_buffer(self):
        pass

    def close(self):
        self._closed = True

    # firmware logic
    def _blocked(self, c):
        if self.paused:
            return "PAUSED"
        if self.hazard:
            return "HAZARD"
        if self.lock:
            return "GAS"
        if c == "F" and self.front < self.SAFETY_CM:
            return "FRONT"
        if c == "B" and self.rear < self.SAFETY_CM:
            return "REAR"
        return None

    def _handle(self, c):
        with self._lock:
            if c == "S":
                self.cmd = "S"; self._reply("ACK:S")
            elif c == "P":
                self.paused = True; self.cmd = "S"; self._reply("ACK:P")
            elif c == "C":
                self.hazard = True; self.cmd = "S"; self._reply("ACK:C")
            elif c == "U":
                self.paused = self.hazard = False; self.cmd = "S"; self._reply("ACK:U")
            elif c == "V":
                self._reply("FIRESENTRY_FW_V3_SIM")
            elif c in "FBLR":
                reason = self._blocked(c)
                if reason:
                    self.cmd = "S"; self._reply("BLOCKED:" + reason)
                    return
                self.last_move = time.monotonic()
                if c != self.cmd:
                    self.cmd = c; self._reply("ACK:" + c)

    def _reply(self, s):
        self._out.put((s + "\n").encode())

    def _world(self):
        last_t = time.monotonic()
        last_tel = 0.0
        while not self._closed:
            time.sleep(0.05)
            now = time.monotonic()
            dt, last_t = now - last_t, now
            with self._lock:
                if self.cmd != "S" and (now - self.last_move > self.TIMEOUT or self._blocked(self.cmd)):
                    self.cmd = "S"
                hd = WORLD["heading"]
                fire = WORLD["fire_xy"] if WORLD.get("fire_on") else None
                if self.cmd in "FB":
                    step = SPEED * dt * (1 if self.cmd == "F" else -1)
                    nx = WORLD["x"] + step * math.cos(math.radians(hd))
                    ny = WORLD["y"] + step * math.sin(math.radians(hd))
                    if abs(nx) < ROOM - 8 and abs(ny) < ROOM - 8:
                        WORLD["x"], WORLD["y"] = nx, ny
                elif self.cmd == "L":
                    WORLD["heading"] = hd + TURN_RATE * dt
                elif self.cmd == "R":
                    WORLD["heading"] = hd - TURN_RATE * dt
                hd = WORLD["heading"]
                self.front = max(3.0, _ray(WORLD["x"], WORLD["y"], hd, fire) - 8 + random.uniform(-1, 1))
                self.rear = max(3.0, _ray(WORLD["x"], WORLD["y"], hd + 180) - 8 + random.uniform(-1, 1))
                target = 115 + WORLD["gas_boost"]
                self.gas += (target - self.gas) * min(1.0, dt * 0.8) + random.uniform(-1.5, 1.5)
                if self.gas >= 600:
                    self.lock = True
                elif self.gas < 450:
                    self.lock = False
                if now - last_tel >= 0.1:
                    last_tel = now
                    f = 999 if self.front > 340 else int(self.front)
                    r = 999 if self.rear > 340 else int(self.rear)
                    self._reply(
                        f"F_DIST:{f},B_DIST:{r},GAS:{int(self.gas)},LOCK:{int(self.lock)},"
                        f"PAUSE:{int(self.paused)},HAZ:{int(self.hazard)},MOVE:{self.cmd}"
                    )
