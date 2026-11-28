"""Autonomous behaviour for a rover with no wheel encoders or IMU (10 Hz).

Priority stack (the first rule that applies wins, every tick):

  1. SAFETY    stale Arduino telemetry, vision down, dead front sensor     -> FAULT (stopped)
  2. ALARM     fusion level 3 or the firmware gas lock                     -> HAZARD (stopped,
               latched; the operator acknowledges)
  3. FIRE      a fire box anywhere in the frame                             -> TRACK: turn until it
               is centred, creep forward, re-centre, stop at `standoff_cm` (front ultrasonic) or
               when the box fills `arrive_box_frac` of the frame -> HOLD at the fire, keeping it
               centred. Lost -> REACQUIRE (turn toward where it was last seen) -> LOOK.
  4. SMOKE     MQ-2 above normal, nothing visible                           -> GAS_SEARCH
  5. EXPLORE   drive legs through the room, turn away from obstacles, veer at random, and do a
               full 360 degree LOOK every few legs.

Turning without encoders: every rotation goes through `Turn`, which turns in short pulses
(sharp frames for the detector between pulses) and measures the angle with the camera
("visual gyro": image shift between frames, in the vision process). When the picture has too
little texture, it falls back to time x a turn rate that is learned from earlier good turns.

Obstacle avoidance and every Arduino interlock (SAFETY_CM, gas lock, 350 ms command timeout,
pause, hazard latch) apply in every state: this module only ever requests short movements.
"""
import logging
import random
import time

from .serial_link import DIST_FAR, DIST_FAULT

log = logging.getLogger("firesentry.nav")

DEFAULTS = {
    # exploring
    "clear_cm": 20, "open_cm": 35, "backup_rear_cm": 15, "backup_s": 0.6,
    "explore_leg_s": 4.0, "legs_per_look": 3, "veer_degrees": [20, 70],
    # turning: pulsed, angle from the visual gyro (fallback: time x learned rate)
    "turn_pulse_ms": 250, "turn_pause_ms": 250, "turn_deg_per_s": 90.0,
    "look_degrees": 360, "turn_timeout_s": 30,
    # tracking a fire
    "track_min_conf": 0.30, "center_tolerance": 0.12, "track_turn_min_ms": 130,
    "track_turn_max_ms": 320, "track_forward_s": 0.6, "track_settle_s": 0.3,
    "standoff_cm": 25, "arrive_box_frac": 0.55, "track_timeout_s": 60,
    "lost_s": 2.0, "reacquire_degrees": 120, "hold_lost_s": 8.0,
    # gas search
    "gas_search_legs": 3, "gas_leg_s": 1.5, "gas_search_cooldown_s": 120,
    # stuck / recovery
    "stuck_retry_s": 20, "stuck_max_retries": 3, "front_fault_s": 2.0, "recover_s": 3.0,
}
TARGET_FRESH_S = 0.6        # a box older than this is not steered by


def has_room(d, need):
    return d == DIST_FAR or (d != DIST_FAULT and d >= need)


def pick_target(dets, min_conf, smoke_ok=False):
    """Box to steer toward: the most confident fire. Smoke only when the MQ-2 agrees."""
    roles = ("fire", "smoke") if smoke_ok else ("fire",)
    good = [d for d in (dets or ()) if d.get("role") in roles and d.get("conf", 0) >= min_conf]
    if not good:
        return None
    fires = [d for d in good if d["role"] == "fire"]
    return max(fires or good, key=lambda d: d["conf"])


class Turn:
    """Pulsed in-place rotation of a given angle."""

    def __init__(self, nav, direction, degrees):
        self.nav, self.dir, self.target = nav, direction, float(degrees)
        self.on = True
        self.t = time.monotonic()
        self.t0 = self.t
        self.on_time = 0.0
        self.yaw0 = nav.yaw_deg()
        self.done = False

    def progress(self):
        """Degrees turned so far: visual gyro if it is tracking, else time x learned rate."""
        y = self.nav.yaw_deg()
        if y is not None and self.yaw0 is not None and self.nav.yaw_ok():
            return abs(y - self.yaw0), "camera"
        on = self.on_time + ((time.monotonic() - self.t) if self.on else 0.0)
        return on * self.nav.turn_rate, "time"

    def step(self):
        """Advance one tick. Returns True when the angle is reached."""
        if self.done:
            return True
        nav, c, now = self.nav, self.nav.c, time.monotonic()
        deg, _ = self.progress()
        if deg >= self.target or now - self.t0 > c["turn_timeout_s"]:
            self.finish()
            return True
        if self.on:
            pulse = c["turn_pulse_ms"] / 1000
            if now - self.t < pulse:
                nav.motion.request(self.dir, "nav", ttl=max(0.05, pulse - (now - self.t)))
            else:
                self.on_time += pulse
                nav.motion.halt("nav")
                self.on, self.t = False, now
        elif now - self.t >= c["turn_pause_ms"] / 1000:
            self.on, self.t = True, now
        return False

    def finish(self):
        self.done = True
        self.nav.motion.halt("nav")
        deg, src = self.progress()
        if src == "camera" and self.on_time >= 0.75 and deg > 20:     # learn the turn rate
            rate = deg / self.on_time
            self.nav.turn_rate = max(20.0, min(400.0, 0.7 * self.nav.turn_rate + 0.3 * rate))


class Navigator:
    def __init__(self, cfg, motion, fusion_cfg=None):
        self.c = {**DEFAULTS, **(cfg or {})}
        self.motion = motion
        self.mode = "manual"
        self.state = "MANUAL"
        self.detail = ""
        self.fault_reason = ""
        self.alert = None                       # kept for app.py; fusion raises all alerts now
        self.turn_rate = float(self.c["turn_deg_per_s"])
        self._t = time.monotonic()
        self._state_since = self._t
        self._phase = ""
        self._turn = None
        self._pulse = ("S", 0.0)
        self._nudge = "L"
        self._legs = 0
        self._look_dir = "R"
        self._away_dir = "L"
        self._away_tries = 0
        self._stuck_retries = 0
        self._healthy_since = None
        self._front_fault_since = None
        self._ack = False
        self._hz = {}
        self._yaw = None
        self._frame = (1280, 720)
        self._target = None
        self._target_seen = 0.0
        self._track_start = 0.0
        self._gas = {}
        self._gas_cooldown_until = 0.0

    # ---------- external controls ----------
    def set_mode(self, mode):
        if mode not in ("manual", "auto"):
            raise ValueError(mode)
        self.mode = mode
        self.motion.halt("nav")
        self._stuck_retries = 0
        if mode == "manual":
            self._go("MANUAL")
        else:
            self._legs = 0
            self._go("LOOK", "looking all around first")
        log.info("mode -> %s", mode)

    def acknowledge_hazard(self):
        """Operator has checked the scene. Manual: the latch clears now. Auto: it clears once
        fusion is below level 3, then the rover looks around again."""
        if self.mode == "manual":
            self.motion.clear_hazard()
            self._ack = False
        else:
            self._ack = True
            self.detail = "acknowledged - resumes when the alarm clears"

    # ---------- helpers ----------
    def _go(self, state, detail=""):
        if state != self.state:
            log.info("nav %s -> %s %s", self.state, state, detail)
            self._state_since = time.monotonic()
        self.state, self.detail = state, detail
        self._t, self._phase, self._turn = time.monotonic(), "", None
        self.motion.halt("nav")

    def _elapsed(self):
        return time.monotonic() - self._t

    def _restart(self, phase):
        self._phase, self._t = phase, time.monotonic()

    def yaw_deg(self):
        return None if not self._yaw else self._yaw.get("deg")

    def yaw_ok(self):
        return bool(self._yaw) and bool(self._yaw.get("ok", False))

    def _box(self, now=None):
        now = now if now is not None else time.monotonic()
        if self._target is not None and now - self._target_seen <= TARGET_FRESH_S:
            return self._target["box"]
        return None

    def _gas_info(self):
        return self._hz.get("gas") or {}

    # ---------- main tick ----------
    def tick(self, tel, tel_fresh, vision_ok, hazard, dets=(), frame_size=None, yaw=None):
        """hazard: fusion state dict (or a bare level int). dets: latest detections (only pass
        fresh ones). frame_size: (w, h) of the detection frame. yaw: {"deg", "ok"} visual gyro."""
        if self.mode != "auto":
            return
        now = time.monotonic()
        c = self.c
        hz = hazard if isinstance(hazard, dict) else {"level": int(hazard)}
        level = hz.get("level", 0)
        self._hz, self._yaw = hz, yaw
        if frame_size:
            self._frame = frame_size
        g = self._gas_info()
        gas_up = bool(g.get("suspect") or g.get("warning")) and not g.get("warmup", True)
        target = pick_target(dets, c["track_min_conf"], smoke_ok=gas_up)
        if target is not None:
            self._target, self._target_seen = target, now

        # 1. safety
        problem = None
        if not tel_fresh:
            problem = "Arduino not answering"
        elif not vision_ok:
            problem = "camera/detection not running"
        elif tel.front == DIST_FAULT:
            self._front_fault_since = self._front_fault_since or now
            if now - self._front_fault_since > c["front_fault_s"]:
                problem = "front distance sensor not answering"
        else:
            self._front_fault_since = None
        if tel_fresh and tel.paused and self.state not in ("HAZARD", "FAULT"):
            problem = "Arduino paused (emergency stop)"
        if problem:
            self._healthy_since = None
            if self.state != "FAULT" or self.fault_reason != problem:
                self.fault_reason = problem
                self._go("FAULT", problem)
            return
        if self.state == "FAULT":
            self._fault_recover(now)
            return

        # 2. alarm: stop and latch
        if self.state == "HAZARD" and self._ack and level < 3 and not tel.gas_lock:
            self._ack = False
            self.motion.clear_hazard()
            self._go("LOOK", "acknowledged - looking around")
            return
        if level >= 3 or self.motion.hazard_latched or tel.gas_lock:
            if self.state != "HAZARD":
                self.motion.latch_hazard()
                self._ack = False
                self._go("HAZARD", "fire alarm - holding position until acknowledged")
            return
        if self.state == "HAZARD":
            return

        # 3. fire in view -> go to it
        if target is not None and self.state not in ("TRACK", "HOLD", "BACKUP"):
            self._track_start = now
            log.info("fire seen (%.2f) - tracking it", target["conf"])
            self._go("TRACK", "fire seen - turning toward it")

        # 4. smoke sensor up, nothing in view -> search
        elif (gas_up and self._box(now) is None and self.state in ("EXPLORE", "LOOK")
              and now >= self._gas_cooldown_until):
            self._gas = {"phase": "scan", "leg": 0, "samples": []}
            log.warning("smoke sensor +%s over normal, nothing visible - searching", g.get("delta"))
            self._go("GAS_SEARCH", "smoke sensor up, nothing visible - searching")

        # 5. run the current state
        getattr(self, "_" + self.state.lower(), self._look)(tel)

    def _fault_recover(self, now):
        c = self.c
        if self.fault_reason == "stuck":
            if self._stuck_retries < c["stuck_max_retries"] and self._elapsed() >= c["stuck_retry_s"]:
                self._stuck_retries += 1
                self.fault_reason = ""
                self._away_tries = 0
                self._go("LOOK", f"trying again after being stuck ({self._stuck_retries})")
            elif self._stuck_retries >= c["stuck_max_retries"]:
                self.detail = "stuck - switch to Manual and back to Patrol to retry"
            else:
                self.detail = f"stuck - trying again in {c['stuck_retry_s'] - self._elapsed():.0f} s"
            return
        self._healthy_since = self._healthy_since or now
        if now - self._healthy_since >= c["recover_s"]:
            self.fault_reason = ""
            self._go("LOOK", "recovered")

    # ---------- exploring ----------
    def _look(self, tel):
        """Full turn on the spot, looking for fire (any detection switches to TRACK)."""
        if self.state != "LOOK":
            self._go("LOOK")
        if self._turn is None:
            self._look_dir = "R" if self._look_dir == "L" else "L"
            self._turn = Turn(self, self._look_dir, self.c["look_degrees"])
        if self._turn.step():
            self._legs = 0
            self._go("EXPLORE", "nothing seen - exploring")
            return
        deg, src = self._turn.progress()
        how = "measured by camera" if src == "camera" else "estimated"
        self.detail = f"looking around: {deg:.0f} of {self._turn.target:.0f} degrees ({how})"

    def _explore(self, tel):
        c = self.c
        if self._phase == "":
            self._restart("drive")
        if self._phase == "drive":
            if not has_room(tel.front, c["clear_cm"]):
                self.motion.halt("nav")
                self._away_dir = random.choice("LR")
                self._go("TURN_AWAY", f"obstacle at {tel.front} cm")
                return
            if self._elapsed() >= c["explore_leg_s"]:
                self.motion.halt("nav")
                self._legs += 1
                self._stuck_retries = 0
                if self._legs >= c["legs_per_look"]:
                    self._go("LOOK", "time for a look around")
                    return
                lo, hi = c["veer_degrees"]
                self._turn = Turn(self, random.choice("LR"), random.uniform(lo, hi))
                self._restart("veer")
                return
            self.motion.request("F", "nav", ttl=0.3)
            self.detail = f"exploring, leg {self._legs + 1}, front {self._fmt(tel.front)}"
        elif self._phase == "veer":
            if self._turn.step():
                self._turn = None
                self._restart("drive")
            else:
                self.detail = "changing direction"

    def _turn_away(self, tel):
        """Turn until there is open space ahead. Checked between pulses (sharp sensor readings)."""
        c = self.c
        if self._turn is None:
            self._turn = Turn(self, self._away_dir, 360)
        t = self._turn
        if not t.on and has_room(tel.front, c["open_cm"]) and time.monotonic() - t.t > 0.15:
            self._away_tries = 0
            self._go("EXPLORE", "open space ahead")
            return
        if t.step():                                    # a full turn and no way out
            self._away_tries += 1
            if self._away_tries >= 3:
                self.fault_reason = "stuck"
                log.warning("stuck: no open space after %d full turns", self._away_tries)
                self._go("FAULT", "stuck")
            elif has_room(tel.rear, c["backup_rear_cm"]):
                self._go("BACKUP", "boxed in - backing up")
            else:
                self._away_dir = "R" if self._away_dir == "L" else "L"
                self._turn = None
            return
        deg, _ = t.progress()
        side = "left" if t.dir == "L" else "right"
        self.detail = f"turning {side} for open space ({deg:.0f} degrees), front {self._fmt(tel.front)}"

    def _backup(self, tel):
        c = self.c
        if self._elapsed() < c["backup_s"] and has_room(tel.rear, max(5, c["backup_rear_cm"] - 5)):
            self.motion.request("B", "nav", ttl=0.3)
            self.detail = f"backing up, rear {self._fmt(tel.rear)}"
        else:
            self._away_dir = "R" if self._away_dir == "L" else "L"
            self._go("TURN_AWAY", "after backing up")

    # ---------- going to a fire ----------
    def _arrived(self, tel, box):
        c = self.c
        fh = self._frame[1]
        if tel.front not in (DIST_FAULT, DIST_FAR) and tel.front <= c["standoff_cm"]:
            return f"{tel.front} cm from it"
        if box is not None and (box[3] - box[1]) >= c["arrive_box_frac"] * fh:
            return "it fills the view"
        return None

    def _offset(self, box):
        return ((box[0] + box[2]) / 2 - self._frame[0] / 2) / self._frame[0]     # -0.5 .. +0.5

    def _track(self, tel):
        c = self.c
        now = time.monotonic()
        box = self._box(now)
        why = self._arrived(tel, box)
        if why:
            log.info("reached the fire (%s) - holding", why)
            self._go("HOLD", f"at the fire ({why})")
            return
        if now - self._target_seen > c["lost_s"]:
            self._go("REACQUIRE", "lost sight of the fire - turning back toward it")
            return
        if now - self._track_start > c["track_timeout_s"]:
            self._go("HOLD", "could not get closer - holding here")
            return
        if self._phase == "":
            self._restart("look")
        if self._phase == "look":
            if box is None:
                self.detail = "waiting for a fresh view of the fire"
                return
            off = self._offset(box)
            if abs(off) > c["center_tolerance"]:
                d = "R" if off > 0 else "L"
                frac = min(1.0, abs(off) / 0.5)
                ms = c["track_turn_min_ms"] + frac * (c["track_turn_max_ms"] - c["track_turn_min_ms"])
                self._pulse = (d, ms / 1000)
                self._restart("turn")
                self.motion.request(d, "nav", ttl=ms / 1000)
                side = "right" if d == "R" else "left"
                self.detail = f"centring the fire ({side}, {abs(off):.0%} off centre)"
                return
            if not has_room(tel.front, c["standoff_cm"]):
                self.detail = "front sensor unsure - waiting"
                return
            self._pulse = ("F", c["track_forward_s"])
            self._restart("forward")
            self.motion.request("F", "nav", ttl=c["track_forward_s"])
            self.detail = f"driving to the fire, front {self._fmt(tel.front)}"
        elif self._phase in ("turn", "forward"):
            cmd, dur = self._pulse
            left = dur - self._elapsed()
            drifted = (self._phase == "forward" and box is not None
                       and abs(self._offset(box)) > 2 * c["center_tolerance"])
            if left > 0 and not drifted and (cmd != "F" or has_room(tel.front, c["standoff_cm"])):
                self.motion.request(cmd, "nav", ttl=left)
            else:
                self.motion.halt("nav")
                self._restart("settle")
        elif self._phase == "settle" and self._elapsed() >= c["track_settle_s"]:
            self._restart("look")

    def _hold(self, tel):
        """At the fire: stay, keep it centred. Fusion raises the alert (15 s rule)."""
        c = self.c
        now = time.monotonic()
        box = self._box(now)
        if now - self._target_seen > c["hold_lost_s"]:
            self._go("REACQUIRE", "fire no longer visible - looking for it")
            return
        if box is not None and not self._arrived(tel, box) and has_room(tel.front, c["standoff_cm"] + 15):
            self._track_start = now                     # it moved away: follow it
            self._go("TRACK", "fire moved - following")
            return
        if self._phase == "":
            self._restart("watch")
        if self._phase == "watch":
            if box is not None and abs(self._offset(box)) > 2 * c["center_tolerance"]:
                self._nudge = "R" if self._offset(box) > 0 else "L"
                self._restart("nudge")
                self.motion.request(self._nudge, "nav", ttl=c["track_turn_min_ms"] / 1000)
            seen = self._hz.get("seen_s", 0)
            self.detail = f"at the fire, front {self._fmt(tel.front)}, seen for {seen:.0f} s"
        elif self._phase == "nudge":
            if self._elapsed() < c["track_turn_min_ms"] / 1000:
                self.motion.request(self._nudge, "nav", ttl=0.1)
            elif self._elapsed() >= c["track_turn_min_ms"] / 1000 + c["track_settle_s"]:
                self._restart("watch")
            else:
                self.motion.halt("nav")

    def _reacquire(self, tel):
        """Turn toward the side the fire was last seen on; then a full look."""
        if self._turn is None:
            side = "L"
            if self._target is not None:
                side = "R" if self._offset(self._target["box"]) > 0 else "L"
            self._turn = Turn(self, side, self.c["reacquire_degrees"])
        if self._turn.step():
            self._go("LOOK", "fire not found nearby - looking all around")
            return
        deg, _ = self._turn.progress()
        self.detail = f"looking for the fire ({deg:.0f} degrees)"

    # ---------- smoke sensor search ----------
    # One MQ-2 gives only weak direction information (slow to react and to recover, and it
    # reads air that has already drifted). Readings per direction are a hint; the camera,
    # watching during every turn, is the main tool - any fire box switches to TRACK.
    def _gas_search(self, tel):
        c = self.c
        s = self._gas
        if s["phase"] == "scan":
            if self._turn is None:
                self._turn = Turn(self, "L", 360)
            deg, _ = self._turn.progress()
            if not self._turn.on:
                s["samples"].append((deg, tel.gas))
            if self._turn.step():
                if s["leg"] >= c["gas_search_legs"] or not s["samples"]:
                    log.warning("gas search done after %d legs: source not visible", s["leg"])
                    self._gas_cooldown_until = time.monotonic() + c["gas_search_cooldown_s"]
                    self._go("EXPLORE", "smoke source not found - exploring")
                    return
                best = max(s["samples"], key=lambda p: p[1])[0] % 360
                d, ang = ("L", best) if best <= 180 else ("R", 360 - best)
                log.info("gas scan %d: strongest at %.0f degrees", s["leg"] + 1, best)
                self._turn = Turn(self, d, ang)
                s["phase"] = "face"
            else:
                self.detail = f"smoke search {s['leg'] + 1}: {deg:.0f} degrees, MQ-2 {tel.gas}"
        elif s["phase"] == "face":
            if self._turn.step():
                self._turn = None
                s["phase"] = "leg"
                self._restart("leg")
            else:
                self.detail = "turning toward the strongest smoke reading"
        elif s["phase"] == "leg":
            if not has_room(tel.front, c["clear_cm"]) or self._elapsed() >= c["gas_leg_s"]:
                self.motion.halt("nav")
                s.update(phase="scan", leg=s["leg"] + 1, samples=[])
                self._turn = None
            else:
                self.motion.request("F", "nav", ttl=0.3)
                self.detail = f"moving toward the smoke, front {self._fmt(tel.front)}"

    # ---------- reporting ----------
    @staticmethod
    def _fmt(d):
        return "fault" if d == DIST_FAULT else ("clear" if d == DIST_FAR else f"{d} cm")

    def summary(self):
        box = self._box()
        return {"mode": self.mode, "state": self.state, "detail": self.detail,
                "fault": self.fault_reason, "alert": None,
                "turn_rate": round(self.turn_rate), "yaw_ok": self.yaw_ok(),
                "target": {"role": self._target["role"], "box": box,
                           "offset": round(self._offset(box), 2)} if box is not None else None}
