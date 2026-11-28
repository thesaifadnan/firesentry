"""Hazard fusion: camera detections + MQ-2 trend -> one hazard level with plain-language reasons.

Levels (honest wording - the system never claims certainty it does not have)
  0 ALL CLEAR
  1 CHECKING       fire seen, not yet for long enough; or the MQ-2 slightly above normal.
                   The headline counts down to the alert. No Telegram.
  2 FIRE DETECTED  the camera has seen fire continuously for `fire_alert_after_s` (15 s, short
                   gaps allowed). Telegram + dashboard alert with a photo.
                   Gas only: "Smoke sensor rising (source not visible)".
  3 FIRE ALARM     camera fire AND the MQ-2 above normal ("camera and smoke sensor agree"),
                   or the MQ-2 very high / at the firmware interlock on its own.

Camera smoke is weak evidence for this model: it fires on shadows, dark corners and
reflections. Camera smoke is ignored completely unless the MQ-2 is above normal too; then it
counts like fire for the alert timer ("smoke seen and smoke sensor rising").

Flicker (pixel change inside the fire box, measured by the vision process while the rover is
stationary) is reported for information but does not raise the level: a fire video on a phone
flickers too, and a real flame photographed still does not.
"""
import collections
import time

NAMES = {0: "ALL CLEAR", 1: "CHECKING", 2: "FIRE DETECTED", 3: "FIRE ALARM"}

H_CLEAR = "All clear"
H_POSSIBLE = "Possible fire - confirming"
H_POTENTIAL = "Fire detected by the camera"
H_SMOKE = "Smoke seen and smoke sensor rising"
H_GAS_ONLY = "Smoke sensor rising (source not visible)"
H_AGREE = "Fire alarm: camera and smoke sensor agree"
H_HIGH_SMOKE = "Fire alarm: very high smoke level"
H_FLICKER = H_AGREE        # kept for older imports


def apply_alert(hazard, alert):
    """Merge an alert raised by the navigator into the fused hazard. The higher level wins;
    fusion's own evidence and reasons are kept."""
    if not alert or alert["level"] <= hazard["level"]:
        return dict(hazard, fusion_level=hazard["level"])
    h = dict(hazard, fusion_level=hazard["level"])
    h.update(level=alert["level"], name=alert.get("name") or NAMES[alert["level"]],
             headline=alert["headline"], reasons=[alert["reason"]] + list(hazard["reasons"]))
    if h["type"] == "none":
        h["type"] = alert.get("type") or "none"
    return h


class HazardFusion:
    def __init__(self, cfg):
        self.c = cfg
        self.window = collections.deque()
        self.gas_hist = collections.deque()
        self.gas_start = None
        self.baseline = None
        self.gas = None
        self.gas_lock = False
        self._above = {}            # threshold name -> monotonic time it was first exceeded
        self._seen_since = None     # visual evidence continuously present since
        self._seen_last = None
        self._level = 0
        self._candidate_low_since = None
        self._label = ("ALL CLEAR", H_CLEAR, "none")
        self.state = self._empty()

    # ---------- inputs ----------
    def add_detections(self, dets, flicker, stationary, now=None):
        now = now if now is not None else time.monotonic()
        best = {"fire": 0.0, "smoke": 0.0}
        for d in dets:
            if d["conf"] > best[d["role"]]:
                best[d["role"]] = d["conf"]
        self.window.append((now, stationary, best, flicker))
        while len(self.window) > self.c["window"]:
            self.window.popleft()

    def add_gas(self, gas, gas_lock, now=None):
        now = now if now is not None else time.monotonic()
        if self.gas_start is None:
            self.gas_start = now
            self.baseline = float(gas)
        self.gas, self.gas_lock = gas, gas_lock
        self.gas_hist.append((now, gas))
        while self.gas_hist and now - self.gas_hist[0][0] > 6.0:
            self.gas_hist.popleft()
        delta = gas - self.baseline
        if self.warming_up(now):
            self.baseline += 0.1 * (gas - self.baseline)
        elif delta < self.c["gas_suspect_delta"]:
            self.baseline += self.c["gas_baseline_alpha"] * (gas - self.baseline)

    def warming_up(self, now=None):
        now = now if now is not None else time.monotonic()
        return self.gas_start is None or now - self.gas_start < self.c["gas_warmup_s"]

    # ---------- evaluation ----------
    def _visual(self, role, now):
        c = self.c
        thr = c["fire_conf_hit"] if role == "fire" else c["smoke_conf_hit"]
        recent = [w for w in self.window if now - w[0] <= c["window_max_age_s"]]
        hits = [w[2][role] for w in recent if w[2][role] >= thr]
        mean = sum(hits) / len(hits) if hits else 0.0
        flick = [w[3] for w in recent if w[1] and w[3] is not None]
        return {
            "hits": len(hits), "frames": len(recent), "mean_conf": round(mean, 3),
            "flicker": max(flick) if flick else None,
            "suspect": len(hits) >= c["suspect_hits"],
            "confirmed": len(hits) >= c["confirm_hits"] and mean >= c["confirm_mean_conf"],
        }

    def _sustained(self, name, condition, now):
        if condition:
            self._above.setdefault(name, now)
            return now - self._above[name] >= self.c["gas_sustain_s"]
        self._above.pop(name, None)
        return False

    def _gas(self, now):
        c = self.c
        if self.gas is None:
            return {"value": None, "baseline": None, "delta": 0, "rate": 0.0, "warmup": True,
                    "suspect": False, "warning": False, "critical": False, "lock": False}
        delta = self.gas - self.baseline
        rate = 0.0
        if len(self.gas_hist) >= 2:
            t0, g0 = self.gas_hist[0]
            t1, g1 = self.gas_hist[-1]
            if t1 - t0 >= 2.0:
                rate = (g1 - g0) / (t1 - t0)
        warm = self.warming_up(now)
        suspect = not warm and self._sustained("suspect", delta >= c["gas_suspect_delta"], now)
        warning = not warm and (self._sustained("warning", delta >= c["gas_warning_delta"], now)
                                or rate >= c["gas_rise_rate"])
        critical = self.gas_lock or (not warm and delta >= c["gas_critical_delta"])
        return {"value": self.gas, "baseline": round(self.baseline, 1), "delta": round(delta, 1),
                "rate": round(rate, 1), "warmup": warm, "suspect": suspect, "warning": warning,
                "critical": critical, "lock": self.gas_lock}

    def _seen_for(self, present, now):
        """Seconds the visual evidence has been present, allowing short gaps (missed frames,
        the rover turning)."""
        gap = self.c.get("fire_gap_s", 3.0)
        if present:
            if self._seen_since is None or (self._seen_last is not None and now - self._seen_last > gap):
                self._seen_since = now
            self._seen_last = now
        elif self._seen_last is not None and now - self._seen_last > gap:
            self._seen_since = self._seen_last = None
        return 0.0 if self._seen_since is None else now - self._seen_since

    def evaluate(self, now=None):
        now = now if now is not None else time.monotonic()
        c = self.c
        fire, smoke, gas = self._visual("fire", now), self._visual("smoke", now), self._gas(now)
        gas_up = gas["suspect"] or gas["warning"] or gas["critical"]
        # camera smoke counts only together with the MQ-2
        smoke_ok = gas_up and smoke["suspect"]
        smoke["counted"] = smoke_ok
        present = fire["confirmed"] or (smoke_ok and smoke["confirmed"])
        seen_s = self._seen_for(present, now)
        alert_after = c.get("fire_alert_after_s", 15.0)
        sustained = present and seen_s >= alert_after

        level = 0
        if fire["suspect"] or smoke_ok or gas["suspect"]:
            level = 1
        if sustained or gas["warning"]:
            level = 2
        if (fire["confirmed"] and gas_up) or gas["critical"]:
            level = 3

        reasons, sources = [], set()
        if fire["suspect"]:
            sources.add("fire")
            reasons.append(f'fire seen in {fire["hits"]}/{fire["frames"]} frames (mean {fire["mean_conf"]:.2f})')
        if present and not sustained:
            reasons.append(f"seen for {seen_s:.0f} of {alert_after:.0f} s before alerting")
        elif sustained:
            reasons.append(f"seen continuously for {seen_s:.0f} s")
        if smoke_ok:
            sources.add("smoke")
            reasons.append(f'smoke seen in {smoke["hits"]}/{smoke["frames"]} frames (mean {smoke["mean_conf"]:.2f})')
        if gas["lock"]:
            sources.add("gas")
            reasons.append(f'MQ-2 at firmware interlock ({gas["value"]})')
        elif gas_up:
            sources.add("gas")
            reasons.append(f'MQ-2 +{gas["delta"]:.0f} over normal, {gas["rate"]:+.1f}/s')

        # hysteresis: rise immediately, fall only after clear_hold_s
        if level >= self._level:
            self._level, self._candidate_low_since = level, None
        else:
            if self._candidate_low_since is None:
                self._candidate_low_since = now
            if now - self._candidate_low_since >= c["clear_hold_s"]:
                self._level, self._candidate_low_since = level, None

        typ = "+".join(sorted(sources)) or "none"
        if self._level == level:
            self._label = self._words(level, fire, smoke_ok, gas, gas_up, present, seen_s, alert_after) + (typ,)
        name, head, held_typ = self._label
        self.state = {
            "level": self._level, "name": name, "raw_level": level, "headline": head,
            "type": typ if typ != "none" else held_typ, "reasons": reasons,
            "fire": fire, "smoke": smoke, "gas": gas, "ts": time.time(),
            "seen_s": round(seen_s, 1), "alert_after_s": alert_after,
            "confidence": max(fire["mean_conf"], smoke["mean_conf"] if smoke_ok else 0.0),
        }
        return self.state

    @staticmethod
    def _words(level, fire, smoke_ok, gas, gas_up, present, seen_s, alert_after):
        if level == 0:
            return NAMES[0], H_CLEAR
        if level == 1:
            if present or fire["suspect"]:
                left = max(0, alert_after - seen_s)
                return NAMES[1], (f"{H_POSSIBLE}, alert in {left:.0f} s" if present else H_POSSIBLE)
            return NAMES[1], "Smoke sensor slightly above normal"
        if level == 2:
            if fire["confirmed"]:
                return NAMES[2], H_POTENTIAL
            if smoke_ok:
                return NAMES[2], H_SMOKE
            return "SMOKE SENSOR", H_GAS_ONLY
        if fire["confirmed"] and gas_up:
            return NAMES[3], H_AGREE
        return NAMES[3], H_HIGH_SMOKE

    def _empty(self):
        return {"level": 0, "name": "ALL CLEAR", "raw_level": 0, "headline": H_CLEAR, "type": "none",
                "reasons": [], "fire": {}, "smoke": {}, "gas": {}, "ts": time.time(), "confidence": 0.0,
                "seen_s": 0.0, "alert_after_s": 15.0}
