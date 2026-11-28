#!/usr/bin/env bash
# One-time setup on the Pi. Builds its own venv in ./venv and never touches ~/firesentry.
# Package versions match the old, working ~/firesentry/venv (read only, to copy versions).
#   cd ~/firesentry_v2 && bash deploy/install.sh
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
VENV="${VENV:-$DIR/venv}"
PY="$VENV/bin/python"
OLD="$HOME/firesentry/venv/bin/python"

if [ ! -x "$PY" ]; then
  python3 -m venv "$VENV"
fi
echo "Using $PY"

# Seed from the old, known-working venv by COPYING its packages (the old venv is only read).
# No download of torch/opencv/ultralytics. Note: torch from PyPI on aarch64 now pulls GBs of
# CUDA wheels, so never pip-install torch here without --index-url https://download.pytorch.org/whl/cpu
SP_NEW=$("$PY" -c "import sysconfig; print(sysconfig.get_paths()['purelib'])")
if [ -x "$OLD" ] && [ ! -f "$VENV/.seeded_from_old" ]; then
  SP_OLD=$("$OLD" -c "import sysconfig; print(sysconfig.get_paths()['purelib'])")
  if [ "$("$OLD" -c 'import sys; print(sys.version_info[:2])')" = "$("$PY" -c 'import sys; print(sys.version_info[:2])')" ]; then
    echo "Copying packages from $SP_OLD"
    rsync -a --exclude "pip/" --exclude "pip-*.dist-info/" "$SP_OLD"/ "$SP_NEW"/
    touch "$VENV/.seeded_from_old"
  fi
fi
# only what is still missing (ncnn, pytest) gets downloaded
"$PY" -m pip install -r "$DIR/requirements.txt"

for g in dialout video plugdev; do
  id -nG "$USER" | grep -qw "$g" || sudo usermod -aG "$g" "$USER"
done
# let the dashboard shut down / restart the Pi: exactly these two commands, no password
RULE="$USER ALL=(root) NOPASSWD: /usr/sbin/shutdown -h now, /usr/sbin/shutdown -r now"
echo "$RULE" > /tmp/firesentry-power
if sudo visudo -cf /tmp/firesentry-power >/dev/null; then
  sudo install -m 0440 -o root -g root /tmp/firesentry-power /etc/sudoers.d/firesentry-power
fi
rm -f /tmp/firesentry-power
mkdir -p "$DIR/models" "$DIR/data/snapshots"
[ -f "$DIR/.env" ] || { cp "$DIR/.env.example" "$DIR/.env"; chmod 600 "$DIR/.env"; }

sed -e "s#__USER__#$USER#" -e "s#__DIR__#$DIR#" -e "s#__PYTHON__#$PY#" \
  "$DIR/deploy/firesentry-v2.service" | sudo tee /etc/systemd/system/firesentry-v2.service >/dev/null
sudo systemctl daemon-reload

echo
echo "Done. Next:"
echo "  0. stop anything else using the Arduino or camera:"
echo "       sudo systemctl disable --now firesentry    # old app service, if it exists"
echo "       (and stop diagnostics.py)"
echo "  1. edit $DIR/.env (Telegram token + chat id + DASHBOARD_USER / DASHBOARD_PASS)"
echo "  2. $PY tools/export_ncnn.py --weights ~/firesentry/best.pt --imgsz 416"
echo "  3. run once by hand:  $PY -m firesentry.app"
echo "  4. then on boot:      sudo systemctl enable --now firesentry-v2"
