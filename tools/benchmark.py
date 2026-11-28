"""Benchmark a YOLO model on the Pi: NCNN at several input sizes, plus PyTorch baseline.

    python tools/benchmark.py --model ~/firesentry/best.pt --sizes 320 416 640
    python tools/benchmark.py --model models/best_ncnn_model --sizes 416      # already exported

Reports per configuration: mean / p95 latency, FPS, process CPU %, RSS, SoC temperature
and throttling. Uses camera frames by default (--source cam) or an image (--source test.jpg).
Results are also written to benchmarks/<timestamp>.json.
"""
import argparse
import json
import os
import statistics
import subprocess
import time
from pathlib import Path

import psutil


def temp_c():
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
    except OSError:
        return None


def throttled():
    try:
        return subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True).stdout.strip()
    except OSError:
        return "n/a"


def frames(source, n):
    import cv2
    if source == "cam":
        cap = cv2.VideoCapture(0, cv2.CAP_V4L2)
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        out = []
        for _ in range(n):
            ok, f = cap.read()
            if ok:
                out.append(f)
        cap.release()
        if not out:
            raise SystemExit("camera gave no frames; use --source test.jpg")
        return out
    img = cv2.imread(source)
    if img is None:
        raise SystemExit(f"cannot read {source}")
    return [img] * n


def run(model_path, imgsz, imgs, label):
    from ultralytics import YOLO
    proc = psutil.Process()
    model = YOLO(model_path, task="detect")
    for f in imgs[:5]:
        model.predict(f, imgsz=imgsz, verbose=False)
    proc.cpu_percent(None)
    t_start = temp_c()
    times = []
    for f in imgs:
        t0 = time.perf_counter()
        model.predict(f, imgsz=imgsz, verbose=False)
        times.append((time.perf_counter() - t0) * 1000)
    cpu = proc.cpu_percent(None)
    times.sort()
    res = {
        "config": label, "imgsz": imgsz,
        "mean_ms": round(statistics.mean(times), 1),
        "p95_ms": round(times[int(len(times) * 0.95) - 1], 1),
        "fps": round(1000 / statistics.mean(times), 1),
        "proc_cpu_pct": round(cpu, 0),           # 400 = all four cores busy
        "rss_mb": round(proc.memory_info().rss / 2**20),
        "temp_start": t_start, "temp_end": temp_c(), "throttled": throttled(),
    }
    print(f'{label:<22} {imgsz:>4}  {res["mean_ms"]:>7} ms  p95 {res["p95_ms"]:>7}  '
          f'{res["fps"]:>5} fps  cpu {res["proc_cpu_pct"]:>4}%  rss {res["rss_mb"]} MB  '
          f'{res["temp_end"]} C  {res["throttled"]}')
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True, help=".pt file or *_ncnn_model folder")
    ap.add_argument("--sizes", type=int, nargs="+", default=[320, 416, 640])
    ap.add_argument("--frames", type=int, default=100)
    ap.add_argument("--source", default="cam")
    ap.add_argument("--torch", action="store_true", help="also benchmark the .pt with PyTorch (slow)")
    args = ap.parse_args()

    imgs = frames(args.source, args.frames)
    results = []
    model = Path(args.model).expanduser()
    out_dir = Path("models")
    out_dir.mkdir(exist_ok=True)
    if model.suffix == ".pt":
        # export from a copy: Ultralytics writes next to the .pt and the original must not change
        work = out_dir / "_bench"
        work.mkdir(exist_ok=True)
        copy = work / model.name
        if not copy.exists():
            import shutil
            shutil.copy2(model, copy)
        model = copy
    for size in args.sizes:
        if model.suffix == ".pt":
            from ultralytics import YOLO
            target = out_dir / f"{model.stem}_{size}_ncnn_model"
            if not target.exists():
                print(f"exporting NCNN imgsz={size} ...")
                exported = YOLO(str(model)).export(format="ncnn", imgsz=size)
                os.replace(exported, target)
            results.append(run(str(target), size, imgs, "ncnn"))
            if args.torch:
                results.append(run(str(model), size, imgs, "pytorch"))
        else:
            results.append(run(str(model), size, imgs, "ncnn(prebuilt)"))
    Path("benchmarks").mkdir(exist_ok=True)
    out = Path("benchmarks") / time.strftime("bench_%Y%m%d_%H%M%S.json")
    out.write_text(json.dumps(results, indent=2))
    print(f"\nsaved {out}")


if __name__ == "__main__":
    main()
