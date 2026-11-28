"""Export a trained .pt to NCNN and install it as the model the app uses.

    python tools/export_ncnn.py --weights ~/firesentry/best.pt --imgsz 416

Result: models/best_ncnn_model/  (the path in config.yaml). Restart the app afterwards.
Export on the Pi itself or on the Mac; the NCNN files are portable.

The weights are copied into models/ first and exported from the copy: Ultralytics writes its
export next to the .pt file, and the original (e.g. ~/firesentry/best.pt) must not be touched.
"""
import argparse
import os
import shutil
from pathlib import Path

from ultralytics import YOLO

ap = argparse.ArgumentParser()
ap.add_argument("--weights", required=True)
ap.add_argument("--imgsz", type=int, default=416)
ap.add_argument("--name", default="best_ncnn_model")
args = ap.parse_args()

root = Path(__file__).resolve().parent.parent
dest = root / "models" / args.name
work = root / "models" / "_export"
work.mkdir(parents=True, exist_ok=True)
src = work / Path(os.path.expanduser(args.weights)).name
shutil.copy2(os.path.expanduser(args.weights), src)
model = YOLO(str(src))
print("classes:", model.names)
out = model.export(format="ncnn", imgsz=args.imgsz)
if dest.exists():
    shutil.rmtree(dest)
shutil.move(out, dest)
print(f"installed -> {dest}  (set model.imgsz: {args.imgsz} in config.yaml)")
