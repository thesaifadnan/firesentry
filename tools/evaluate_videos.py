"""Measure the detector on your own labelled test videos, the way the robot uses it.

Put clips in folders by expected outcome:
    eval/positive/   fire or smoke is present (phone fire videos, candle, incense, smoke machine)
    eval/negative/   no hazard (yellow walls, lamps, sunlight, reflections, steam, people)

    python tools/evaluate_videos.py --model models/best_ncnn_model --imgsz 416 --dir eval

For each clip it reports whether the same temporal rule the app uses (>= confirm_hits of the
last `window` frames) fired. Clip-level recall on positives and false-alarm rate on negatives
are the two numbers to put in your report.
"""
import argparse
import collections
from pathlib import Path

import cv2
import yaml
from ultralytics import YOLO

ap = argparse.ArgumentParser()
ap.add_argument("--model", required=True)
ap.add_argument("--imgsz", type=int, default=416)
ap.add_argument("--dir", default="eval")
ap.add_argument("--every", type=int, default=3, help="use every Nth frame (~8-10 fps from 30 fps video)")
args = ap.parse_args()

cfg = yaml.safe_load(open(Path(__file__).resolve().parent.parent / "config.yaml"))
fu, m = cfg["fusion"], cfg["model"]
model = YOLO(args.model, task="detect")
names = model.names


def role(i):
    n = names[i].lower()
    if any(k in n for k in m["fire_names"]):
        return "fire"
    if any(k in n for k in m["smoke_names"]):
        return "smoke"
    return None


def clip_fires(path):
    cap = cv2.VideoCapture(str(path))
    win = collections.deque(maxlen=fu["window"])
    i, triggered_at = 0, None
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        i += 1
        if i % args.every:
            continue
        r = model.predict(frame, imgsz=args.imgsz, conf=m["conf_floor"], verbose=False)[0]
        hit = False
        for c, cls in zip(r.boxes.conf.tolist(), r.boxes.cls.tolist()):
            rl = role(int(cls))
            thr = fu["fire_conf_hit"] if rl == "fire" else fu["smoke_conf_hit"]
            if rl and c >= thr:
                hit = True
        win.append(hit)
        if sum(win) >= fu["confirm_hits"] and triggered_at is None:
            triggered_at = i
    cap.release()
    return triggered_at


root = Path(args.dir)
summary = {}
for label in ("positive", "negative"):
    clips = sorted(p for p in (root / label).glob("*") if p.suffix.lower() in (".mp4", ".mov", ".avi", ".mkv"))
    fired = 0
    for c in clips:
        t = clip_fires(c)
        fired += t is not None
        print(f"{label:<9} {'ALERT' if t else 'quiet':<6} {c.name}" + (f"  (frame {t})" if t else ""))
    summary[label] = (fired, len(clips))

p, n = summary.get("positive", (0, 0)), summary.get("negative", (0, 0))
print("\nclip recall      :", f"{p[0]}/{p[1]}" if p[1] else "no positive clips")
print("clip false alarms:", f"{n[0]}/{n[1]}" if n[1] else "no negative clips")
