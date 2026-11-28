"""Vision process: camera capture, inference, stream encoding.

Runs in its own OS process so heavy inference can never stall the control loop,
the serial link or the web server (no shared GIL). Talks to the main process over a Pipe:

child -> parent  ("frame", (jpeg_bytes, capture_wall_ts, w, h))   stream frame, at the stream profile fps
                 ("annot", jpeg_bytes)       frame with boxes drawn, only when something is detected
                 ("det", result_dict)        one per inference
                 ("yaw", {"deg", "ok", "ts"}) visual gyro, ~15x per second
                 ("status", status_dict)     once per second
parent -> child  ("stream", {"width": int, "quality": int, "fps": int})
                 ("sim", {"fire": bool, "smoke": bool})
                 ("stop", None)

Latency notes
  * The camera is read in MJPEG with the driver's default buffering (a single buffer halves
    the frame rate on UVC webcams) by a thread that never stops reading, so the newest frame
    is always the one used.
  * When the camera allows it, frames are taken as the camera's own JPEG bytes ("raw"): the
    stream can pass them through untouched, and only frames that are actually used for
    inference or a smaller stream are decoded.
  * Boxes are not burned into the stream: the dashboard draws them from the detection data.
"""
import collections
import logging
import threading
import time

COLORS = {"fire": (40, 96, 240), "smoke": (200, 190, 170)}   # BGR, snapshots only


def _iou(a, b):
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    area = lambda r: max(0, r[2] - r[0]) * max(0, r[3] - r[1])
    union = area(a) + area(b) - inter
    return inter / union if union else 0.0


class LocalFlicker:
    """How much the pixels inside the strongest fire box change between inferences, minus how
    much the ring around the box changes.

    Real flames change shape all the time, so pixels inside the box change a lot. Things that
    fool a fire detector - orange wallpaper, a lamp, a printed picture, a static image on a
    monitor - do not. Subtracting the surrounding ring removes what changes everywhere: camera
    noise, auto-exposure steps and screen refresh. The result is in grey levels / 255
    (0 = static). Only meaningful while the rover is stationary (fusion enforces that).

    A box that moves as a whole (a phone or picture held in a hand) is not flicker: readings
    are only taken while the box stays put (centre moves < 12% of its size between frames).
    """

    def __init__(self, n=8, width=320):
        self.n = n
        self.width = width
        self.prev = None
        self.box = None
        self.values = collections.deque(maxlen=n)

    def update(self, frame, dets):
        import cv2
        import numpy as np
        h, w = frame.shape[:2]
        sw = self.width
        sh = max(1, int(h * sw / w))
        gray = cv2.cvtColor(cv2.resize(frame, (sw, sh), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (3, 3), 0)
        prev, self.prev = self.prev, gray
        fires = [d for d in dets if d["role"] == "fire"]
        if not fires:
            self.box, self.values = None, collections.deque(maxlen=self.n)
            return None
        best = max(fires, key=lambda d: d["conf"])["box"]
        prev_box = self.box
        if prev_box is None or _iou(prev_box, best) < 0.3:
            self.values = collections.deque(maxlen=self.n)
        self.box = best
        if prev_box is not None:
            size = max(1.0, ((best[2] - best[0]) ** 2 + (best[3] - best[1]) ** 2) ** 0.5)
            shift = (((best[0] + best[2]) - (prev_box[0] + prev_box[2])) ** 2
                     + ((best[1] + best[3]) - (prev_box[1] + prev_box[3])) ** 2) ** 0.5 / 2
            if shift > 0.12 * size:                    # the object itself is moving
                return round(float(np.median(list(self.values))), 4) if len(self.values) >= 3 else None
        if prev is None or prev.shape != gray.shape:
            return None
        k = sw / w
        x1, y1, x2, y2 = (int(round(v * k)) for v in best)
        x1, y1, x2, y2 = max(0, x1), max(0, y1), min(sw, x2), min(sh, y2)
        if x2 - x1 < 3 or y2 - y1 < 3:
            return None
        diff = cv2.absdiff(gray, prev).astype(np.float32)
        bw, bh = x2 - x1, y2 - y1
        ex1, ey1 = max(0, x1 - bw // 2), max(0, y1 - bh // 2)
        ex2, ey2 = min(sw, x2 + bw // 2), min(sh, y2 + bh // 2)
        inner_sum = float(diff[y1:y2, x1:x2].sum())
        inner_n = bw * bh
        outer = diff[ey1:ey2, ex1:ex2]
        ring_n = outer.size - inner_n
        ring = (float(outer.sum()) - inner_sum) / ring_n if ring_n > 0 else 0.0
        value = max(0.0, inner_sum / inner_n - ring) / 255.0
        self.values.append(value)
        if len(self.values) < 3:
            return None
        return round(float(np.median(list(self.values))), 4)


class VisualGyro:
    """Rotation of the rover measured from the camera (no IMU on board).

    Consecutive frames are shrunk to a small greyscale image and phase-correlated; the
    horizontal shift, times the camera's horizontal field of view, is the angle turned.
    Positive = turned left (the picture moves right). `ok` is False when the picture has too
    little texture to trust (blank wall, darkness); the navigator then uses time x turn rate.
    """

    def __init__(self, hfov_deg=70.0, width=160, min_response=0.08):
        self.hfov, self.width, self.min_response = hfov_deg, width, min_response
        self.prev = None
        self.window = None
        self.deg = 0.0
        self.recent = collections.deque(maxlen=6)    # recent measurement quality

    def update(self, frame):
        import cv2
        import numpy as np
        h, w = frame.shape[:2]
        sh = max(8, int(h * self.width / w))
        g = cv2.cvtColor(cv2.resize(frame, (self.width, sh), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        g = np.float32(g)
        if self.window is None or self.window.shape != g.shape:
            self.window = cv2.createHanningWindow((g.shape[1], g.shape[0]), cv2.CV_32F)
        prev, self.prev = self.prev, g
        if prev is None or prev.shape != g.shape:
            return
        (dx, dy), resp = cv2.phaseCorrelate(prev, g, self.window)
        good = resp >= self.min_response and abs(dx) < self.width * 0.4
        self.recent.append(good)
        if good and abs(dx) >= 0.25:          # dead band: sensor noise while standing still
            self.deg += dx / self.width * self.hfov

    @property
    def ok(self):
        return len(self.recent) >= 3 and sum(self.recent) >= len(self.recent) - 1


class _Camera:
    def __init__(self, cfg, sim):
        import cv2
        self.cv2 = cv2
        self.cfg = cfg
        self.sim = sim
        self.cap = None
        self.lock = threading.Lock()
        self.jpeg = None            # camera's own JPEG (raw mode) or None
        self.bgr = None             # decoded frame (when not raw) or decode cache
        self.frame_id = 0
        self.ts = 0.0               # wall time of capture
        self.size = (cfg.get("width", 640), cfg.get("height", 480))
        self.raw = False
        self.ok = False
        self.error = ""
        self.sim_fire = False
        self.sim_pose = None
        self.grab_fps = 0.0
        self._decoded_id = -1

    def open(self):
        cv2 = self.cv2
        if self.sim:
            self.ok, self.raw, self.size = True, True, (1280, 720)
            return
        cap = cv2.VideoCapture(int(self.cfg["device"]), cv2.CAP_V4L2)
        if not cap.isOpened():
            cap = cv2.VideoCapture(int(self.cfg["device"]))
        if not cap.isOpened():
            raise RuntimeError("camera not found")
        if self.cfg.get("fourcc"):
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*self.cfg["fourcc"]))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.cfg["width"])
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.cfg["height"])
        cap.set(cv2.CAP_PROP_FPS, self.cfg["fps"])
        # NOTE: no CAP_PROP_BUFFERSIZE=1 - on UVC webcams it halves the frame rate. This thread
        # reads continuously, so the driver queue never holds stale frames.
        want_raw = self.cfg.get("raw_mjpeg", True) and (self.cfg.get("fourcc") or "").upper() == "MJPG"
        if want_raw:
            cap.set(cv2.CAP_PROP_CONVERT_RGB, 0)
        ok, f = cap.read()
        if not ok:
            cap.release()
            raise RuntimeError("camera read failed")
        self.raw = want_raw and f.ndim == 2 and f.shape[0] == 1
        if want_raw and not self.raw:
            cap.set(cv2.CAP_PROP_CONVERT_RGB, 1)
        if self.raw:
            img = cv2.imdecode(f.reshape(-1), cv2.IMREAD_COLOR)
            self.size = (img.shape[1], img.shape[0])
        else:
            self.size = (f.shape[1], f.shape[0])
        self.cap = cap
        self.ok = True

    def _sim_frame(self, t):
        import numpy as np
        cv2 = self.cv2
        img = np.zeros((720, 1280, 3), np.uint8)
        img[:] = (40, 36, 30)
        cv2.rectangle(img, (0, 500), (1280, 720), (58, 54, 50), -1)
        cv2.putText(img, "Simulated camera", (40, 70), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (200, 200, 200), 2)
        if self.sim_pose:            # walls drift past as the rover turns (texture for the gyro)
            off = int(self.sim_pose["heading"] / 70.0 * 1280)
            for k in range(-4, 30):
                x = (k * 90 + off) % 2400 - 560
                cv2.line(img, (x, 120), (x, 500), (70 + (k * 37) % 60, 66, 60), 6)
        if self.sim_fire:
            box = [565, 340, 715, 525]
            if self.sim_pose:
                from .sim import fire_box
                box = fire_box(self.sim_pose, 1280, 720)
            if box:
                cx, cy = (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
                r = max(8, (box[2] - box[0]) // 2) + int(abs(np.sin(t * 9)) * 6)
                cv2.ellipse(img, (cx, cy), (r, int(r * 1.3)), 0, 0, 360, (20, 110, 255), -1)
                cv2.ellipse(img, (cx, cy + r // 4), (r // 2, int(r * 0.7)), 0, 0, 360, (80, 220, 255), -1)
        return img

    def run(self, stop):
        cv2 = self.cv2
        frames, t_last = 0, time.monotonic()
        while not stop.is_set():
            try:
                if self.cap is None and not self.sim:
                    self.open()
                if self.sim:
                    if not self.ok:
                        self.open()
                    time.sleep(1 / 30)
                    ok, jpg = cv2.imencode(".jpg", self._sim_frame(time.monotonic()), [cv2.IMWRITE_JPEG_QUALITY, 85])
                    frame, raw = jpg, True
                else:
                    ok, frame = self.cap.read()
                    raw = self.raw
                if not ok:
                    raise RuntimeError("camera read failed")
                with self.lock:
                    if raw:
                        self.jpeg, self.bgr = frame.reshape(-1).tobytes(), None
                    else:
                        self.jpeg, self.bgr = None, frame
                    self.frame_id += 1
                    self.ts = time.time()
                self.ok, self.error = True, ""
                frames += 1
                now = time.monotonic()
                if now - t_last >= 1.0:
                    self.grab_fps, frames, t_last = frames / (now - t_last), 0, now
            except Exception as exc:
                self.ok, self.error = False, str(exc)
                if self.cap is not None:
                    self.cap.release()
                    self.cap = None
                stop.wait(2.0)

    def latest_id(self):
        with self.lock:
            return self.frame_id

    def latest_jpeg(self):
        """(jpeg bytes or None, frame_id, ts) - camera JPEG when in raw mode."""
        with self.lock:
            return self.jpeg, self.frame_id, self.ts

    def latest_bgr(self):
        """(decoded frame, frame_id, ts). Decodes at most once per camera frame."""
        import numpy as np
        with self.lock:
            fid, ts, jpeg, bgr = self.frame_id, self.ts, self.jpeg, self.bgr
            if bgr is not None and (jpeg is None or self._decoded_id == fid):
                return bgr, fid, ts
        if jpeg is None:
            return None, fid, ts
        img = self.cv2.imdecode(np.frombuffer(jpeg, np.uint8), self.cv2.IMREAD_COLOR)
        with self.lock:
            if self.frame_id == fid:
                self.bgr, self._decoded_id = img, fid
        return img, fid, ts


def _draw_boxes(cv2, img, dets):
    for d in dets:
        x1, y1, x2, y2 = d["box"]
        c = COLORS[d["role"]]
        t = max(2, img.shape[1] // 400)
        cv2.rectangle(img, (x1, y1), (x2, y2), c, t)
        label = f'{d["role"]} {d["conf"]:.2f}'
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.7, 2)
        cv2.rectangle(img, (x1, max(0, y1 - th - 12)), (x1 + tw + 12, y1), c, -1)
        cv2.putText(img, label, (x1 + 6, max(th + 4, y1 - 7)), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                    (255, 255, 255), 2, cv2.LINE_AA)
    return img


def vision_main(cfg, conn, sim=False):
    """Entry point of the vision process."""
    import cv2
    cv2.setNumThreads(1)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s vision: %(message)s",
                        datefmt="%H:%M:%S")
    log = logging.getLogger("vision")

    stop = threading.Event()
    send_lock = threading.Lock()

    def send(msg):
        with send_lock:
            try:
                conn.send(msg)
            except (BrokenPipeError, EOFError, OSError):
                stop.set()

    cam = _Camera(cfg["camera"], sim)
    threading.Thread(target=cam.run, args=(stop,), daemon=True).start()

    vcfg = cfg["vision"]
    profiles = vcfg.get("stream_profiles") or {}
    default = profiles.get(vcfg.get("stream_profile", "hd")) or {"width": 960, "quality": 78, "fps": 15}
    stream = dict(default)
    stats = {"infer_ms": 0.0, "infer_fps": 0.0, "stream_fps": 0.0, "stream_kb": 0.0, "encode_ms": 0.0,
             "model": "", "model_error": ""}

    # ---- detector ----
    detector = None
    try:
        if sim:
            from .detector import SimDetector
            detector = SimDetector()
        else:
            from .detector import YoloDetector
            m = cfg["model"]
            detector = YoloDetector(m["path"], m["imgsz"], m["conf_floor"], m["fire_names"],
                                    m["smoke_names"], m.get("threads", 3), m.get("tiles", 1),
                                    m.get("smoke_conf_floor"))
        stats["model"] = detector.name
    except Exception as exc:
        stats["model_error"] = f"{type(exc).__name__}: {exc}"
        log.error("Model failed to load: %s", stats["model_error"])

    # ---- stream encoder thread ----
    def encoder():
        sent, t_last, last_id, kb = 0, time.monotonic(), -1, 0.0
        while not stop.is_set():
            t0 = time.monotonic()
            period = 1.0 / max(1, int(stream.get("fps", 15)))
            fid = cam.latest_id()
            if fid != last_id and cam.ok:
                last_id = fid
                cw, ch = cam.size
                width = int(stream.get("width", 960))
                te = time.perf_counter()
                jpg, ts, out_w, out_h = None, time.time(), cw, ch
                raw, _, ts_raw = cam.latest_jpeg()
                if raw is not None and width >= cw:
                    jpg, ts = raw, ts_raw                       # camera's own JPEG, untouched
                else:
                    img, _, ts = cam.latest_bgr()
                    if img is not None:
                        if width < img.shape[1]:
                            out_w, out_h = width, int(img.shape[0] * width / img.shape[1])
                            img = cv2.resize(img, (out_w, out_h), interpolation=cv2.INTER_AREA)
                        ok, enc = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), int(stream.get("quality", 78))])
                        jpg = enc.tobytes() if ok else None
                if jpg is not None:
                    stats["encode_ms"] = (time.perf_counter() - te) * 1000
                    send(("frame", (jpg, ts, out_w, out_h)))
                    sent += 1
                    kb += len(jpg) / 1024
            now = time.monotonic()
            if now - t_last >= 1.0:
                stats["stream_fps"] = sent / (now - t_last)
                stats["stream_kb"] = kb / max(1, sent)
                sent, kb, t_last = 0, 0.0, now
            time.sleep(max(0.0, period - (time.monotonic() - t0)))

    threading.Thread(target=encoder, daemon=True).start()

    # ---- visual gyro thread: every camera frame (shares the decode with the stream) ----
    gyro = VisualGyro(cfg["camera"].get("hfov_deg", 70.0))
    sim_yaw = {"deg": None}

    def gyro_loop():
        last_id = -1
        while not stop.is_set():
            if sim:
                if sim_yaw["deg"] is not None:
                    send(("yaw", {"deg": sim_yaw["deg"], "ok": True, "ts": time.time()}))
                time.sleep(0.07)
                continue
            fid = cam.latest_id()
            if fid == last_id or not cam.ok:
                time.sleep(0.01)
                continue
            last_id = fid
            img, _, _ = cam.latest_bgr()
            if img is None:
                continue
            try:
                gyro.update(img)
            except Exception as exc:
                log.error("gyro: %s", exc)
                time.sleep(0.5)
                continue
            send(("yaw", {"deg": round(gyro.deg, 2), "ok": gyro.ok, "ts": time.time()}))

    threading.Thread(target=gyro_loop, daemon=True).start()

    # ---- control messages from parent ----
    def control():
        while not stop.is_set():
            try:
                if conn.poll(0.5):
                    kind, payload = conn.recv()
                    if kind == "stop":
                        stop.set()
                    elif kind == "stream" and isinstance(payload, dict):
                        stream.update({k: int(v) for k, v in payload.items() if k in ("width", "quality", "fps")})
                        log.info("stream profile -> %s", stream)
                    elif kind == "sim" and sim and detector is not None:
                        detector.fire_on = bool(payload.get("fire"))
                        detector.smoke_on = bool(payload.get("smoke"))
                        cam.sim_fire = detector.fire_on
                    elif kind == "sim_pose" and sim and detector is not None:
                        # simulated world: where the fire is relative to the rover
                        sim_yaw["deg"] = payload.get("heading")
                        detector.pose = payload
                        cam.sim_pose = payload
            except (EOFError, OSError):
                stop.set()

    threading.Thread(target=control, daemon=True).start()

    # ---- inference loop (this thread) ----
    flicker = LocalFlicker()
    min_period = 1.0 / vcfg["infer_max_fps"]
    last_id, n_inf, t_fps, t_status, t_annot = -1, 0, time.monotonic(), 0.0, 0.0
    while not stop.is_set():
        t0 = time.monotonic()
        if t0 - t_status >= 1.0:
            t_status = t0
            send(("status", {"camera_ok": cam.ok, "camera_error": cam.error,
                             "grab_fps": round(cam.grab_fps, 1), "camera_size": list(cam.size),
                             "camera_raw": cam.raw,
                             "infer_fps": round(stats["infer_fps"], 1), "infer_ms": round(stats["infer_ms"], 1),
                             "stream_fps": round(stats["stream_fps"], 1), "stream_kb": round(stats["stream_kb"], 1),
                             "encode_ms": round(stats["encode_ms"], 1), "stream": dict(stream),
                             "model": stats["model"], "model_error": stats["model_error"]}))
        if detector is None or cam.latest_id() == last_id:
            time.sleep(0.01)
            continue
        frame, fid, ts = cam.latest_bgr()
        if frame is None:
            time.sleep(0.01)
            continue
        last_id = fid
        try:
            ti = time.perf_counter()
            dets = detector.detect(frame)
            stats["infer_ms"] = (time.perf_counter() - ti) * 1000
        except Exception as exc:
            log.error("inference failed: %s", exc)
            stats["model_error"] = str(exc)
            time.sleep(0.5)
            continue
        flick = flicker.update(frame, dets)
        h, w = frame.shape[:2]
        send(("det", {"dets": dets, "flicker": flick, "ts": ts, "w": w, "h": h,
                      "infer_ms": round(stats["infer_ms"], 1)}))
        now = time.monotonic()
        if dets and now - t_annot >= 0.5:               # evidence photo for incidents/Telegram
            t_annot = now
            ok, enc = cv2.imencode(".jpg", _draw_boxes(cv2, frame.copy(), dets), [int(cv2.IMWRITE_JPEG_QUALITY), 85])
            if ok:
                send(("annot", enc.tobytes()))
        n_inf += 1
        if now - t_fps >= 1.0:
            stats["infer_fps"], n_inf, t_fps = n_inf / (now - t_fps), 0, now
        time.sleep(max(0.0, min_period - (time.monotonic() - t0)))
