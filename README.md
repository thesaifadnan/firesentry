# FireSentry V2

Autonomous edge-AI fire and smoke patrol rover. Raspberry Pi 5 (4 GB, CPU only) + Arduino Uno.
Everything runs on the robot. The internet is only needed to deliver Telegram alerts.

## The decisions, and why

| Area | Choice | Why this and not the alternatives |
|---|---|---|
| Model | **YOLO26n**, retrained on D-Fire + your own camera footage | Fastest current Ultralytics nano model on a Pi 5 CPU and NMS-free. Same training/export code as YOLOv8/11, so switching costs one string. The old `best.pt` must be retrained anyway (no measured precision/recall, known false positives). |
| Runtime | **NCNN** through Ultralytics | Fastest Ultralytics export format on the Pi 5's Arm CPU. ONNX/LiteRT are about 2x slower. The Arm-optimised runtime is faster still but adds a custom build: not worth the risk now. |
| Input size | **416** | About 2x faster than 640 and keeps more detail than 320 for small flames. One number in `config.yaml`, checked by `tools/benchmark.py`. |
| Processes | **2 processes**: vision (camera, inference, overlay, JPEG) and main (web, serial, navigation, fusion, alerts) | Inference cannot stall motor control or the web server: they don't share a GIL. If the vision process crashes, it restarts and the rover stops while it's down. |
| Frames | Only the latest frame is processed; inference capped at 8 FPS; stream at 12 FPS; one shared JPEG for all viewers | CPU stays predictable, the video stays smooth even when inference is slower. |
| Safety | **Arduino stays the last line of defence** (350 ms command timeout, sensor interlocks, gas interlock, pause and hazard latch). Pi side: one motion arbiter, telemetry staleness check, vision health check | The rover stops even if the Pi freezes, Wi-Fi drops or Python crashes. |
| Navigation | Finite state machine: short forward burst → stop → rotate in 8 steps with a pause at each → repeat; pulse-turn to avoid obstacles; back up if boxed in; stop after repeated failures | No encoders/IMU, so no fake "mapping". Stopping at each step gives the model sharp, stationary frames, which helps detection more than moving does. |
| Autonomy | Priority stack: safety -> alarm latch -> **fire in view: TRACK** (turn until centred, creep forward, re-centre, stop at `standoff_cm` or when it fills the view) -> **HOLD** at the fire -> smoke-sensor search -> **EXPLORE** (drive legs, turn away from obstacles, veer, full 360 LOOK every few legs). Turns are measured by a **visual gyro** (camera image shift, phase correlation) with a learned time fallback | No encoders/IMU on this rover: the camera measures the turn, so "look all around" really is 360 degrees. End-to-end tests drive the real navigator in a virtual room (`tests/test_autopilot.py`). |
| Alerts | Level 1 *Checking* (fire seen, countdown) -> level 2 **Fire detected** after **15 s** of continuous sightings (short gaps allowed) -> level 3 **Fire alarm** when the MQ-2 agrees. Camera smoke is ignored unless the MQ-2 is up | The smoke class fires on shadows; one-frame blips must not reach Telegram; alerts work in manual mode too. |
| Login | Sign-in page with a signed, HttpOnly, SameSite=Strict session cookie (7 days if "keep me signed in"); 8 wrong passwords block that address for 10 min; scripts may use Basic Auth. `DASHBOARD_USER` / `DASHBOARD_PASS` in `.env`, the app refuses to start without them | Plain HTTP is not encrypted: fine on your own network, use Tailscale for remote access. |
| Live link | One WebSocket for state (5/s) and driving, one for video. Holding a drive button sends the command every 100 ms; the motors run while commands arrive (0.6 s dead-man) and stop at once on release or disconnect | No stop-start "pulsing" on a jittery hotspot, and still safe if the phone drops off. |
| Video | Camera 1280x720 MJPEG at its own rate (~16 fps indoors); stream profiles SD / HD / 720p; the browser asks for each next frame, so delay stays low and only the frame rate drops on a slow link; boxes drawn by the browser | Through a phone hotspot (Pi -> phone -> laptop) we measured ~1.6 Mbit/s: SD ~10 fps, HD ~4 fps. The dashboard drops to SD by itself when HD cannot keep up. |
| Lookalikes | Local flicker (pixel change inside the fire box minus change around it, while stationary). A still "fire" (wallpaper, lamp, picture) is held at "Possible hazard": no alert | Brightness-only flicker was fooled by a monitor + auto-exposure. |
| Alerts | One incident per hazard; Telegram gets at most OPENED, ESCALATED and RESOLVED; SQLite outbox with retry | Fixes the 10–15 duplicate messages. Alerts made offline are sent when the connection returns. |
| Dashboard | **Plain HTML/CSS/JS** served by Flask; canvas chart; no CDN | A React static build would also cost nothing at runtime, but it adds a build toolchain for no gain on one page. Works with no internet. |

## What was wrong before (found in the code you shared)

1. **Python gas threshold of 100 with a normal reading of about 115**: the old app treated clean air as fire and stopped autonomous mode. The new code learns a baseline after MQ-2 warm-up and works on the rise above it.
2. **Ultrasonic "0" in open space**: the diagnostics firmware returns 0 when the echo takes longer than 15 ms (about 2.5 m), and 0 blocks forward movement. In a big room the rover refuses to drive. Firmware V3 reports `999` for "nothing in range" and `-1` for "sensor fault".
3. **Repeated F commands restarted the motors each time**, causing stutter. V3 treats a repeated command as a keep-alive.
4. **Navigation acted on raw single-frame detections**: now navigation only acts on the fused, time-checked level.
5. **Separate fire and gas alert paths with their own cooldowns** caused the duplicate messages. They are now one incident pipeline.

## Layout

```
firesentry_v2/
├── firmware/FireSentry_Firmware_V3/   Arduino sketch (flash this first)
├── firesentry/                        Python package
│   ├── app.py            Flask + orchestrator (python -m firesentry.app)
│   ├── serial_link.py    only owner of /dev/ttyUSB0
│   ├── motion.py         motion arbiter + keep-alive
│   ├── navigator.py      patrol state machine
│   ├── vision.py         vision process (camera, YOLO, overlay, flicker)
│   ├── vision_client.py  starts/restarts the vision process
│   ├── detector.py       model wrapper: swap model/runtime here only
│   ├── fusion.py         hazard levels
│   ├── incidents.py      incidents + SQLite + outbox
│   ├── notifier.py       Telegram worker
│   ├── monitor.py        CPU / RAM / temp / undervoltage
│   └── sim.py            fake Arduino for --sim
├── web/                  dashboard
├── tools/                benchmark.py, export_ncnn.py, evaluate_videos.py, TRAINING.md
├── deploy/               install.sh, systemd unit
├── tests/                pytest (no hardware needed)
└── config.yaml           every threshold in one place
```

## Setup on the Pi

```bash
# from the Mac
scp firesentry_v2.zip <user>@<pi-ip>:~
# on the Pi
cd ~ && unzip firesentry_v2.zip && cd firesentry_v2
bash deploy/install.sh                     # reuses ~/firesentry/venv
nano .env                                  # Telegram token + chat id + DASHBOARD_USER / DASHBOARD_PASS
```

1. **Flash the firmware**: open `firmware/FireSentry_Firmware_V3/FireSentry_Firmware_V3.ino` in the Arduino IDE and upload. Check it in Serial Monitor at **115200** baud: you should see `FIRESENTRY_FW_V3` and telemetry lines.
2. **Install the current model** (works today, before retraining):
   `~/firesentry/venv/bin/python tools/export_ncnn.py --weights ~/firesentry/best.pt --imgsz 416`
3. **Benchmark once**: `~/firesentry/venv/bin/python tools/benchmark.py --model ~/firesentry/best.pt --sizes 320 416 640`
4. **Stop the old app and diagnostics** (they hold the serial port and camera), then run:
   `bash deploy/run.sh start` (also `stop`, `restart`, `status`, `log`) and open `http://<pi-ip>:5002`
5. When it works, start it on boot: `sudo systemctl enable --now firesentry-v2`

The export and benchmark tools copy the `.pt` into `models/` first, so nothing is written next to the
original weights (`~/firesentry` stays untouched).

**Phone:** open the dashboard and use "Add to Home Screen" (`web/manifest.json`). Over plain HTTP, Android
adds a shortcut rather than a full app, and iOS may ask for the login again.

Try it without hardware (Mac or Pi): `DASHBOARD_USER=... DASHBOARD_PASS=... python -m firesentry.app --sim` gives a fake Arduino, camera and detector, plus buttons for fire, smoke and gas.

## Access from anywhere (Tailscale Funnel)

The dashboard is published on the internet with HTTPS by Tailscale Funnel, which works behind
phone hotspots (no port forwarding). Set up once on the Pi:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --hostname=firesentry          # open the printed link, sign in
sudo tailscale funnel --bg 5002                  # first time: open the printed link, enable Funnel
```

Address: `https://firesentry.<tailnet>.ts.net` (browser or the Android app), same login as on Wi-Fi.
Both Tailscale and Funnel start on boot. Turn it off with `sudo tailscale funnel --https=443 off`.
The app trusts the forwarded visitor address only from the Pi itself; internet logins share a
global limit (40 failures / 10 min) on top of the per-visitor lockout. Over the internet the
round trip is ~0.4-0.5 s, so the dashboard keeps several video frames in flight (~7 fps).

## Android app

`bash android/build.sh` builds `android/build/FireSentry.apk` (no Gradle; uses the Android SDK's
aapt2/d8/apksigner) and copies it to `web/FireSentry.apk`, so a phone can download it from the
rover: sign in at `http://<rover-ip>:5002` in the phone's browser, then open
`http://<rover-ip>:5002/static/FireSentry.apk`. The app finds the rover on the Wi-Fi by itself
("Find my rover"), remembers it and the login, and keeps the screen on. Back -> Reload / Change rover / Exit.

## Calibrate on the real rover (in this order, wheels raised first)

| Step | How | Config key |
|---|---|---|
| Approach / standoff | Candle on the floor 3 m away, wheels down, auto mode, hand on E-STOP: it should centre, creep and stop at ~1 m | `navigation.approach_*`, `center_tolerance`, `standoff_*` |
| Rotation per scan step | Start auto mode, watch one scan step, aim for about 45° | `navigation.scan_turn_ms` |
| Obstacle distance | Drive at a wall in auto mode; it should stop and turn without touching | `navigation.clear_cm`, firmware `SAFETY_CM` |
| MQ-2 baseline | Leave it powered 2–3 min; dashboard shows baseline and Δ | `fusion.gas_*` |
| Flicker | Point at a candle and at a yellow wall while stationary; read FLICKER on the dashboard | `fusion.flicker_min` |
| Detection | `tools/evaluate_videos.py` on positive/negative clips | `fusion.*_conf_hit`, `confirm_hits` |

## Power: fix this before trusting any benchmark

The earlier freeze with `0x50005` was undervoltage. Under sustained inference the Pi 5 can draw more than at idle.
Use the official 27 W (5 V / 5 A) USB-C supply on the bench. On batteries, use a 5 V buck converter rated
**5 A or more** (a 3 A LM2596-style board is not enough), on its own battery pack separate from the motors.
The dashboard SYSTEM card shows throttle flags live: any "under-voltage" flag means the numbers are not valid.

## Tests

```bash
python -m pytest -q          # fusion, incidents/dedup, navigator, serial protocol
```
