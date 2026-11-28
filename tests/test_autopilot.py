"""End-to-end tests of the autonomous behaviour in a virtual room (no hardware, fake clock).

A small kinematic model plays the rover: it executes whatever motion the navigator requests
(F/B/L/R with time-to-live, exactly like the real motion arbiter), and the front/rear
distances, camera detections and visual-gyro angle are computed from its pose in a 4 x 4 m
room (firesentry/sim.py). The navigator is the real one.
"""
import math
import types

import pytest

import firesentry.navigator as navmod
from firesentry import sim
from firesentry.navigator import Navigator
from firesentry.serial_link import Telemetry

from test_core import CFG

W, H = 1280, 720


class World:
    """Robot + clock. Implements the MotionController interface the navigator uses."""

    def __init__(self, fire_xy=None, heading=0.0, x=0.0, y=0.0, texture=True):
        self.t = 1000.0
        self.x, self.y, self.heading = x, y, heading
        self.fire_xy = fire_xy
        self.texture = texture                  # False: blank walls, gyro unavailable
        self.cmd, self.until = "S", 0.0
        self.hazard_latched = False
        self.log = []
        self.forward_fronts = []                # front reading each time F was requested

    # --- motion interface ---
    def request(self, cmd, source, ttl=0.3):
        if self.hazard_latched:
            return False
        self.cmd, self.until = cmd, self.t + ttl
        self.log.append(cmd)
        if cmd == "F":
            self.forward_fronts.append(self.tel().front)
        return True

    def halt(self, source=""):
        self.cmd, self.until = "S", 0.0

    def latch_hazard(self):
        self.hazard_latched = True
        self.halt()

    def clear_hazard(self):
        self.hazard_latched = False

    # --- physics ---
    def step(self, dt):
        cmd = self.cmd if self.t < self.until else "S"
        if cmd in "FB":
            s = sim.SPEED * dt * (1 if cmd == "F" else -1)
            nx = self.x + s * math.cos(math.radians(self.heading))
            ny = self.y + s * math.sin(math.radians(self.heading))
            front_room = self.front()
            if cmd == "F" and front_room < 10:           # firmware SAFETY_CM
                return
            if abs(nx) < sim.ROOM - 8 and abs(ny) < sim.ROOM - 8:
                self.x, self.y = nx, ny
        elif cmd == "L":
            self.heading += sim.TURN_RATE * dt
        elif cmd == "R":
            self.heading -= sim.TURN_RATE * dt
        self.t += dt

    def front(self):
        return sim._ray(self.x, self.y, self.heading, self.fire_xy) - 8

    def tel(self):
        f, r = self.front(), sim._ray(self.x, self.y, self.heading + 180) - 8
        cap = lambda d: 999 if d > 340 else int(max(3, d))
        return Telemetry(front=cap(f), rear=cap(r), gas=115, ts=self.t)

    def dets(self):
        if not self.fire_xy:
            return []
        box = sim.fire_box({"x": self.x, "y": self.y, "heading": self.heading, "fire_xy": self.fire_xy}, W, H)
        return [{"role": "fire", "conf": 0.7, "box": box}] if box else []

    def gyro(self):
        return {"deg": self.heading, "ok": True} if self.texture else {"deg": 0.0, "ok": False}

    def fire_distance(self):
        return math.hypot(self.fire_xy[0] - self.x, self.fire_xy[1] - self.y) - sim.FIRE_R


def hazard(level=0, dets=()):
    fire = {"suspect": bool(dets), "confirmed": bool(dets)}
    return {"level": level, "fire": fire, "smoke": {}, "gas": {"warmup": False}}


@pytest.fixture
def world(monkeypatch):
    holder = {}

    def make(**kw):
        w = World(**kw)
        monkeypatch.setattr(navmod, "time", types.SimpleNamespace(monotonic=lambda: w.t))
        nav = Navigator(CFG["navigation"], w, CFG["fusion"])
        nav.set_mode("auto")
        holder["w"], holder["nav"] = w, nav
        return w, nav
    return make


def run(w, nav, secs, until=None, level=0, dt=0.1):
    """Advance the world in 10 Hz ticks, like the app's control loop."""
    for _ in range(int(secs / dt)):
        d = w.dets()
        nav.tick(w.tel(), True, True, hazard(level, d), dets=d, frame_size=(W, H), yaw=w.gyro())
        w.step(dt)
        if until and until():
            return True
    return False


# ---------------- looking around ----------------
def test_look_turns_a_full_circle_measured_by_the_gyro(world):
    w, nav = world()
    start = w.heading
    assert nav.state == "LOOK"
    assert run(w, nav, 40, until=lambda: nav.state != "LOOK")
    turned = abs(w.heading - start)
    assert 350 <= turned <= 380, turned
    assert nav.state == "EXPLORE"


def test_look_falls_back_to_time_on_blank_walls(world):
    w, nav = world(texture=False)
    nav.turn_rate = sim.TURN_RATE                # as if learned earlier
    start = w.heading
    run(w, nav, 40, until=lambda: nav.state != "LOOK")
    assert 270 <= abs(w.heading - start) <= 450      # time-based: approximate by nature


def test_gyro_teaches_the_turn_rate(world):
    w, nav = world()
    nav.turn_rate = 30.0                          # wrong guess
    run(w, nav, 40, until=lambda: nav.state != "LOOK")
    assert nav.turn_rate > 40                     # moved toward the real 80 deg/s


# ---------------- going to a fire ----------------
@pytest.mark.parametrize("fire_xy, heading", [
    ((150.0, 0.0), 0.0),          # straight ahead
    ((150.0, 80.0), 0.0),         # near the edge of the view
    ((-150.0, 40.0), 0.0),        # behind: found during the look-around
])
def test_finds_centres_and_drives_to_the_fire(world, fire_xy, heading):
    w, nav = world(fire_xy=fire_xy, heading=heading)
    start_d = w.fire_distance()
    assert run(w, nav, 90, until=lambda: nav.state == "HOLD"), (nav.state, nav.detail)
    d = w.fire_distance()
    assert d < start_d - 50
    assert CFG["navigation"]["standoff_cm"] - 12 <= d <= CFG["navigation"]["standoff_cm"] + 30, d
    off = nav._offset(w.dets()[0]["box"])
    assert abs(off) <= 2 * CFG["navigation"]["center_tolerance"] + 0.02


def test_holds_at_the_fire_and_does_not_drive_into_it(world):
    w, nav = world(fire_xy=(150.0, 20.0))
    run(w, nav, 90, until=lambda: nav.state == "HOLD")
    d0 = w.fire_distance()
    w.log.clear()
    run(w, nav, 20)
    assert nav.state == "HOLD" and "F" not in w.log
    assert abs(w.fire_distance() - d0) < 2


def test_reacquires_when_the_fire_moves_out_of_view(world):
    w, nav = world(fire_xy=(150.0, 0.0))
    run(w, nav, 90, until=lambda: nav.state == "HOLD")
    w.fire_xy = (w.x + 120 * math.cos(math.radians(w.heading + 100)),
                 w.y + 120 * math.sin(math.radians(w.heading + 100)))     # now off to the left
    assert run(w, nav, 120, until=lambda: nav.state in ("TRACK", "HOLD") and w.dets())
    assert run(w, nav, 90, until=lambda: nav.state == "HOLD")


def test_alarm_latches_while_tracking(world):
    w, nav = world(fire_xy=(150.0, 0.0))
    run(w, nav, 3, until=lambda: nav.state == "TRACK")
    run(w, nav, 0.2, level=3)
    assert nav.state == "HAZARD" and w.hazard_latched


# ---------------- exploring ----------------
def test_explores_and_never_drives_at_an_obstacle(world):
    w, nav = world()
    positions = set()
    for _ in range(60):
        run(w, nav, 2)
        positions.add((round(w.x / 50), round(w.y / 50)))
    assert len(positions) >= 4, positions             # it actually travels the room
    clear = CFG["navigation"]["clear_cm"]
    assert w.forward_fronts and min(w.forward_fronts) >= clear, min(w.forward_fronts)
    assert nav.state != "FAULT"


def test_obstacle_turns_away_then_continues(world):
    w, nav = world(x=sim.ROOM - 45, heading=0.0)      # facing a wall 37 cm away
    nav._go("EXPLORE")
    assert run(w, nav, 10, until=lambda: nav.state == "TURN_AWAY")
    assert run(w, nav, 20, until=lambda: nav.state == "EXPLORE")
    assert w.front() >= CFG["navigation"]["open_cm"] - 2
