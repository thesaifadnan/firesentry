# Training the fire/smoke model (Google Colab, GPU)

Goal: a YOLO26n model that sees small flames and faint smoke **from your rover's camera**,
and stays quiet on yellow walls, lamps, reflections and steam.

## 1. Data (this matters more than the model version)

| Part | What | Why |
|---|---|---|
| D-Fire dataset | ~21k images, YOLO labels, classes `smoke`, `fire`; about half are no-fire images | broad base, built-in negatives |
| Your positives | 300–800 frames **from the HiWonder camera**: phone fire videos, candle, incense, paper in a metal tray outdoors, smoke from an incense stick | teaches your camera's colours, blur and resolution |
| Your hard negatives | 500–1500 frames from the camera with **empty label files**: yellow/orange walls, tube lights, sunlight, shiny floors, kettle steam, red objects, people | this is what kills the old false positives |

Record your own frames with the rover itself, at the height and distance it will patrol:

```bash
# on the Pi: one frame per second from the USB camera into a folder
mkdir -p ~/captures && ffmpeg -f v4l2 -input_format mjpeg -video_size 640x480 -i /dev/video0 -vf fps=1 ~/captures/neg_%05d.jpg
```

Label positives in Roboflow or CVAT (YOLO format, class 0 = smoke, 1 = fire, same order as D-Fire).
For negatives create an empty `.txt` per image.

Split **by recording session**, not by random frame, or the test score will be fake-high:
use ~15% of your sessions only for `test`.

## 2. Train (Colab, T4 GPU, ~1–2 h)

```python
!pip -q install ultralytics
from ultralytics import YOLO

# data.yaml
# path: /content/firesentry_data
# train: images/train
# val: images/val
# test: images/test
# names: {0: smoke, 1: fire}

model = YOLO("yolo26n.pt")            # COCO-pretrained nano
model.train(data="/content/firesentry_data/data.yaml",
            imgsz=416, epochs=120, patience=25, batch=64,
            hsv_h=0.01,                # keep hue jitter small: colour IS the signal for fire
            degrees=5, fliplr=0.5, mosaic=1.0, close_mosaic=15,
            project="/content/runs", name="fs26n_416")
```

Why these choices:
- **YOLO26n**: on a Pi 5 CPU it is the fastest current Ultralytics nano model and is NMS-free,
  so post-processing is cheaper. The training/export code is identical to YOLOv8/YOLO11,
  so if YOLO26 ever gives you trouble, change one string to `yolo11n.pt` and nothing else changes.
- **imgsz 416**: ~2.4x fewer pixels than 640 → roughly 2x faster on the Pi, while keeping
  more detail than 320 for small, distant flames. Train at the size you deploy.

## 3. Evaluate before you deploy

```python
best = YOLO("/content/runs/fs26n_416/weights/best.pt")
m = best.val(data="/content/firesentry_data/data.yaml", split="test", imgsz=416, conf=0.25)
print(m.box.p, m.box.r, m.box.map50)      # per-class precision, recall, mAP50
```

Record per-class precision and recall on the **test** split in your report.
Then on the Pi run `tools/evaluate_videos.py` on real clips — that measures the whole
temporal rule, which is what actually triggers alerts.

## 4. Deploy

Download `best.pt`, copy it to the Pi, then:

```bash
python tools/export_ncnn.py --weights best.pt --imgsz 416
python tools/benchmark.py --model models/best_ncnn_model --sizes 416
sudo systemctl restart firesentry-v2
```
