"""Detector interface. Swap the model or runtime here without touching the rest of the app.

Every detector returns a list of dicts:
    {"role": "fire"|"smoke", "label": str, "conf": float, "box": [x1, y1, x2, y2]}
"""
import logging
import time

log = logging.getLogger("firesentry.detector")


def tile_origins(width, height, n):
    """x offsets of `n` square, overlapping tiles (side = frame height) covering a wide frame."""
    if n <= 1 or width <= height:
        return [0]
    span = width - height
    return [round(span * i / (n - 1)) for i in range(n)]


def merge_boxes(dets, iou_thr=0.3, cover_thr=0.6):
    """Merge duplicates from overlapping tiles: same role and IoU > iou_thr, or one box mostly
    inside the other. The merged box is the union, the confidence the higher one."""
    out = []
    for d in sorted(dets, key=lambda d: -d["conf"]):
        for k in out:
            if k["role"] != d["role"]:
                continue
            a, b = k["box"], d["box"]
            ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
            iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
            inter = ix * iy
            area_a = (a[2] - a[0]) * (a[3] - a[1])
            area_b = (b[2] - b[0]) * (b[3] - b[1])
            union = area_a + area_b - inter
            if union and (inter / union > iou_thr or inter / max(1, min(area_a, area_b)) > cover_thr):
                k["box"] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                break
        else:
            out.append(dict(d))
    return out


def _role(name, fire_names, smoke_names):
    n = name.lower()
    if any(k in n for k in fire_names):
        return "fire"
    if any(k in n for k in smoke_names):
        return "smoke"
    return None


class YoloDetector:
    """Ultralytics YOLO (any version) running an NCNN export, or a .pt for testing."""

    def __init__(self, path, imgsz, conf_floor, fire_names, smoke_names, threads=3, tiles=1, smoke_floor=None):
        import os
        os.environ.setdefault("OMP_NUM_THREADS", str(threads))
        try:
            import torch
            torch.set_num_threads(threads)
        except Exception:
            pass
        from ultralytics import YOLO

        self.path = path
        self.imgsz = imgsz
        self.conf_floor = conf_floor
        self.tiles = max(1, int(tiles))
        self.floors = {"fire": conf_floor, "smoke": max(conf_floor, smoke_floor or conf_floor)}
        self.model = YOLO(path, task="detect")
        names = self.model.names if isinstance(self.model.names, dict) else dict(enumerate(self.model.names))
        self.roles = {i: _role(n, fire_names, smoke_names) for i, n in names.items()}
        self.names = names
        unmapped = [n for i, n in names.items() if self.roles[i] is None]
        log.info("Model %s loaded, classes=%s", path, names)
        if unmapped:
            log.warning("Classes with no fire/smoke role (ignored): %s", unmapped)
        # warm-up so the first real frame is not slow
        import numpy as np
        dummy = np.zeros((imgsz, imgsz, 3), dtype=np.uint8)
        for _ in range(2):
            self.model.predict(dummy, imgsz=imgsz, conf=conf_floor, verbose=False)

    @property
    def name(self):
        import os
        return os.path.basename(str(self.path).rstrip("/"))

    def detect(self, frame):
        """Wide frames are split into square, overlapping tiles (model.tiles). A 1280x720 frame
        shrunk whole to the model input loses small fires: measured on the Pi, a fire 110 px wide
        (a phone screen at ~1 m) scored 0.00 on the full frame and 0.61 with two tiles."""
        h, w = frame.shape[:2]
        out = []
        for x0 in tile_origins(w, h, self.tiles):
            part = frame if x0 == 0 and self.tiles <= 1 else frame[:, x0:x0 + h]
            r = self.model.predict(part, imgsz=self.imgsz, conf=self.conf_floor, verbose=False)[0]
            if r.boxes is None:
                continue
            for xyxy, conf, cls in zip(r.boxes.xyxy.tolist(), r.boxes.conf.tolist(), r.boxes.cls.tolist()):
                role = self.roles.get(int(cls))
                if role is None or conf < self.floors[role]:
                    continue
                x1, y1, x2, y2 = (int(v) for v in xyxy)
                out.append({"role": role, "label": self.names[int(cls)], "conf": round(float(conf), 3),
                            "box": [x1 + x0, y1, x2 + x0, y2]})
        return merge_boxes(out) if self.tiles > 1 else out


class SimDetector:
    """Returns a fake flickering fire when `fire_on` is set (dashboard sim control)."""

    name = "sim-detector"

    def __init__(self):
        self.fire_on = False
        self.smoke_on = False
        self.pose = None            # simulated world pose (sim.py), sent by the main process

    def detect(self, frame):
        import random
        time.sleep(0.03)
        out = []
        if self.fire_on:
            box = [565, 340, 715, 525]
            if self.pose:
                from .sim import fire_box
                h, w = frame.shape[:2]
                box = fire_box(self.pose, w, h)
            if box:
                out.append({"role": "fire", "label": "fire", "conf": round(random.uniform(0.5, 0.85), 3),
                            "box": box})
        if self.smoke_on:
            out.append({"role": "smoke", "label": "smoke", "conf": round(random.uniform(0.4, 0.7), 3),
                        "box": [420, 110, 860, 340]})
        return out
