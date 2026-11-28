"""Configuration loading: config.yaml + .env secrets."""
import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


class Cfg(dict):
    """dict with attribute access, recursively."""

    def __getattr__(self, name):
        try:
            value = self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc
        return Cfg(value) if isinstance(value, dict) else value


def _load_env(path: Path):
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_config(path=None) -> Cfg:
    _load_env(ROOT / ".env")
    path = Path(path) if path else ROOT / "config.yaml"
    with open(path) as fh:
        data = yaml.safe_load(fh)
    cfg = Cfg(data)
    # resolve relative paths against the project root
    for section, key in (("model", "path"), ("incidents", "db_path"), ("incidents", "snapshot_dir")):
        p = Path(cfg[section][key])
        if not p.is_absolute():
            cfg[section][key] = str(ROOT / p)
    cfg["telegram"]["token"] = os.getenv("TELEGRAM_TOKEN", "")
    cfg["telegram"]["chat_id"] = os.getenv("TELEGRAM_CHAT_ID", "")
    cfg["dashboard"] = {"user": os.getenv("DASHBOARD_USER", ""), "password": os.getenv("DASHBOARD_PASS", "")}
    if os.getenv("ARDUINO_PORT"):
        cfg["arduino"]["port"] = os.getenv("ARDUINO_PORT")
    return cfg
