#!/usr/bin/env bash
# Run FireSentry V2 by hand (without systemd).  bash deploy/run.sh start|stop|restart|status|log [--sim]
DIR="$(cd "$(dirname "$0")/.." && pwd)"
PY="$DIR/venv/bin/python"
PIDF="$DIR/data/app.pid"
LOG="$DIR/data/app.log"
mkdir -p "$DIR/data"

# the PID file must point at the python process itself (checked via its command line)
running() { [ -f "$PIDF" ] && grep -q "firesentry.app" "/proc/$(cat "$PIDF")/cmdline" 2>/dev/null; }

# When the systemd service is enabled (starts on boot), it owns the app: use systemctl instead.
if systemctl is-enabled --quiet firesentry-v2 2>/dev/null && [ "${1:-status}" != "log" ]; then
  echo "FireSentry runs as a service (starts on boot). Use:"
  echo "  sudo systemctl ${1/status/status} firesentry-v2      # start | stop | restart | status"
  echo "  journalctl -u firesentry-v2 -f                       # live log"
  systemctl is-active firesentry-v2
  exit 0
fi

case "${1:-status}" in
  start)
    if running; then echo "already running (pid $(cat "$PIDF"))"; exit 0; fi
    cd "$DIR" || exit 1
    setsid nohup "$PY" -m firesentry.app "${@:2}" >"$LOG" 2>&1 </dev/null &   # simple command: $! is python
    echo $! >"$PIDF"; sleep 3
    running && echo "started (pid $(cat "$PIDF")), log: $LOG" || { echo "failed:"; tail -5 "$LOG"; exit 1; }
    ;;
  stop)
    if running; then
      kill -TERM "$(cat "$PIDF")"            # app halts motors on SIGTERM
      for _ in $(seq 20); do running || break; sleep 0.5; done
      running && kill -KILL "$(cat "$PIDF")"
      echo "stopped"
    else echo "not running"; fi
    rm -f "$PIDF"
    ;;
  restart) "$0" stop; "$0" start "${@:2}" ;;
  status)  running && echo "running (pid $(cat "$PIDF"))" || echo "not running" ;;
  log)     tail -n "${2:-40}" "$LOG" | grep -v werkzeug ;;
  *) echo "usage: $0 start|stop|restart|status|log [--sim]"; exit 2 ;;
esac
