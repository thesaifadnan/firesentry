"""Logging to stdout (journald under systemd) plus an in-memory ring for the dashboard."""
import collections
import logging
import threading
import time

_ring = collections.deque(maxlen=300)
_lock = threading.Lock()


class _RingHandler(logging.Handler):
    def emit(self, record):
        with _lock:
            _ring.append({
                "t": time.strftime("%H:%M:%S", time.localtime(record.created)),
                "level": record.levelname,
                "src": record.name.replace("firesentry.", ""),
                "msg": record.getMessage(),
            })


def setup_logging(level=logging.INFO):
    root = logging.getLogger()
    if any(isinstance(h, _RingHandler) for h in root.handlers):
        return
    root.setLevel(level)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")
    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    root.addHandler(stream)
    root.addHandler(_RingHandler())
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


def recent(n=100):
    with _lock:
        return list(_ring)[-n:]
