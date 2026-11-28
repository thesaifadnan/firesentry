"""Single owner of the Arduino serial port.

One reader thread parses telemetry; every write goes through send().
Reconnects automatically. Nothing else in the app touches the port.

Silent-board recovery: the firmware sends telemetry 10x per second. If nothing at all arrives
for SILENT_RESET_S while the port is open (the board froze, e.g. a motor-current dip during a
hard reverse), the port is closed and reopened. Opening the port pulses DTR, which resets the
Uno; it boots with the motors stopped.
"""
import logging
import threading
import time
from dataclasses import dataclass, asdict

log = logging.getLogger("firesentry.serial")

DIST_FAULT = -1
DIST_FAR = 999
SILENT_RESET_S = 2.0


@dataclass
class Telemetry:
    front: int = DIST_FAULT
    rear: int = DIST_FAULT
    gas: int = 0
    gas_lock: bool = False
    paused: bool = False
    hazard_latched: bool = False
    move: str = "S"
    ts: float = 0.0          # time.monotonic() when received

    def age(self):
        return time.monotonic() - self.ts if self.ts else float("inf")

    def to_dict(self):
        d = asdict(self)
        d["age_s"] = round(self.age(), 2) if self.ts else None
        return d


def parse_telemetry(line: str):
    """Parse 'F_DIST:45,B_DIST:32,GAS:115[,LOCK:0,PAUSE:0,HAZ:0,MOVE:S]'. Returns Telemetry or None."""
    if "F_DIST:" not in line:
        return None
    line = line[line.index("F_DIST:"):]
    try:
        fields = dict(item.split(":", 1) for item in line.split(",") if ":" in item)
        return Telemetry(
            front=int(fields["F_DIST"]),
            rear=int(fields["B_DIST"]),
            gas=int(fields["GAS"]),
            gas_lock=fields.get("LOCK", "0") == "1",
            paused=fields.get("PAUSE", "0") == "1",
            hazard_latched=fields.get("HAZ", "0") == "1",
            move=fields.get("MOVE", "S")[:1] or "S",
            ts=time.monotonic(),
        )
    except (KeyError, ValueError):
        return None


class ArduinoLink:
    VALID = set("FBLRSPCUV")

    def __init__(self, port, baud, sim=False):
        self.port = port
        self.baud = baud
        self.sim = sim
        self._ser = None
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._telemetry = Telemetry()
        self.connected = False
        self.firmware = ""
        self.last_reply = ""
        self.last_blocked = ""
        self.last_blocked_mono = 0.0
        self.lines_rx = 0
        self.resets = 0                  # silent-board recoveries
        self.last_reset_reason = ""
        self.boot_info = ""              # reset cause reported by the firmware banner
        self._last_rx = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="serial", daemon=True)

    # ---- public API ----
    def start(self):
        self._thread.start()

    def stop(self):
        try:
            self.send("S")
        finally:
            self._stop.set()

    def blocked_recently(self, within=0.6):
        """The firmware's refusal reason if it refused a move in the last `within` seconds."""
        return self.last_blocked if time.monotonic() - self.last_blocked_mono < within else ""

    def telemetry(self) -> Telemetry:
        with self._state_lock:
            return Telemetry(**asdict(self._telemetry))

    def send(self, cmd: str) -> bool:
        if cmd not in self.VALID:
            raise ValueError(f"invalid command {cmd!r}")
        ser = self._ser
        if ser is None:
            return False
        try:
            with self._write_lock:
                ser.write(cmd.encode())
            return True
        except Exception as exc:  # serial.SerialException, OSError
            log.error("write failed: %s", exc)
            self._drop()
            return False

    # ---- internals ----
    def _open(self):
        if self.sim:
            from .sim import SimSerial
            return SimSerial()
        import serial
        ser = serial.Serial(self.port, self.baud, timeout=0.2, write_timeout=0.2)
        time.sleep(2.0)                 # Uno resets when the port opens
        ser.reset_input_buffer()
        return ser

    def _drop(self):
        ser, self._ser = self._ser, None
        self.connected = False
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass

    def _run(self):
        while not self._stop.is_set():
            if self._ser is None:
                try:
                    self._ser = self._open()
                    self.connected = True
                    self._last_rx = time.monotonic()
                    log.info("Arduino connected on %s", "SIM" if self.sim else self.port)
                    self.send("S")
                    self.send("V")
                except Exception as exc:
                    log.warning("Arduino not available (%s); retrying in 2 s", exc)
                    self._drop()
                    self._stop.wait(2.0)
                    continue
            try:
                raw = self._ser.readline()
            except Exception as exc:
                log.error("Arduino read failed: %s", exc)
                self._drop()
                continue
            if not raw:
                if time.monotonic() - self._last_rx > SILENT_RESET_S:
                    self.resets += 1
                    self.last_reset_reason = f"no data for {SILENT_RESET_S:.0f} s"
                    log.error("Arduino silent for %.0f s - reopening the port to reset it (recovery #%d)",
                              SILENT_RESET_S, self.resets)
                    self._drop()
                continue
            self._last_rx = time.monotonic()
            line = raw.decode(errors="ignore").strip()
            self.lines_rx += 1
            t = parse_telemetry(line)
            if t is not None:
                with self._state_lock:
                    self._telemetry = t
            elif line.startswith("ACK:"):
                self.last_reply = line
            elif line.startswith("BLOCKED:"):
                self.last_reply = line
                self.last_blocked = line[8:]
                self.last_blocked_mono = time.monotonic()
            elif line.startswith("FIRESENTRY_"):
                self.firmware = line.split()[0]
                if "RESET:" in line:
                    self.boot_info = line.split("RESET:", 1)[1].strip()
                log.info("Firmware: %s", line)
        self._drop()
