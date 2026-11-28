"""Raspberry Pi health: CPU, RAM, temperature, throttling (undervoltage)."""
import os
import subprocess
import threading
import time

import psutil

THROTTLE_BITS = {
    0: "under-voltage now", 1: "freq capped now", 2: "throttled now", 3: "soft temp limit now",
    16: "under-voltage occurred", 17: "freq cap occurred", 18: "throttling occurred",
    19: "soft temp limit occurred",
}


def _temp_c():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as fh:
            return round(int(fh.read()) / 1000, 1)
    except OSError:
        return None


def _throttled():
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=2).stdout
        value = int(out.strip().split("=")[1], 16)
        flags = [txt for bit, txt in THROTTLE_BITS.items() if value & (1 << bit)]
        return hex(value), flags
    except Exception:
        return None, []


class SystemMonitor:
    def __init__(self, period=2.0):
        self.period = period
        self.data = {}
        self._proc = psutil.Process(os.getpid())
        psutil.cpu_percent(None)
        threading.Thread(target=self._run, name="monitor", daemon=True).start()

    def _run(self):
        n = 0
        throttled, flags = None, []
        while True:
            vm = psutil.virtual_memory()
            if n % 5 == 0:
                throttled, flags = _throttled()
            rss = self._proc.memory_info().rss
            for child in self._proc.children(recursive=True):
                try:
                    rss += child.memory_info().rss
                except psutil.Error:
                    pass
            self.data = {
                "cpu": psutil.cpu_percent(None),
                "cpu_per_core": psutil.cpu_percent(None, percpu=True),
                "ram_used_mb": round((vm.total - vm.available) / 2**20),
                "ram_total_mb": round(vm.total / 2**20),
                "ram_pct": vm.percent,
                "app_rss_mb": round(rss / 2**20),
                "temp_c": _temp_c(),
                "throttled": throttled,
                "throttle_flags": flags,
                "load": [round(x, 2) for x in os.getloadavg()],
            }
            n += 1
            time.sleep(self.period)
