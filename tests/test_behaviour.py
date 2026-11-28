"""Dashboard login, Telegram wording, tiled detection and flicker. Hardware-free."""
import sys
import types

import pytest

from firesentry.fusion import H_AGREE, H_POTENTIAL
from firesentry.incidents import format_message


def test_telegram_text_never_claims_certainty():
    base = {"type": "fire", "reasons": ["a <b> tag"], "gas": {}, "fire": {}, "smoke": {}, "confidence": 0.5}
    two = format_message("FS-1", "OPENED", dict(base, level=2, headline=H_POTENTIAL), {}, {})
    three = format_message("FS-1", "ESCALATED", dict(base, level=3, headline=H_AGREE), {}, {})
    assert "Fire detected by the camera" in two and "FIRE DETECTED" in two and "10 seconds" in two
    assert "Fire alarm: camera and smoke sensor agree" in three and "FIRE ALARM" in three
    for text in (two, three):
        assert "CRITICAL" not in text and "confirmed fire" not in text.lower()
        assert "&lt;b&gt;" in text                # reasons are HTML-escaped


@pytest.fixture
def client():
    from firesentry.app import create_app
    app = create_app(types.SimpleNamespace(cfg=None), "admin", "s3cret-pass", secret_key=b"k" * 32)
    return app.test_client()


def _basic(u, p):
    import base64
    return {"Authorization": "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()}


@pytest.mark.parametrize("path", ["/api/state", "/api/logs", "/video.mjpg", "/frame.jpg", "/snapshots/x.jpg",
                                  "/ws", "/ws/video"])
def test_api_video_and_snapshots_need_login(client, path):
    assert client.get(path).status_code == 401
    assert client.post("/api/estop", json={"on": True}).status_code == 401
    assert client.get(path, headers=_basic("admin", "wrong")).status_code == 401
    assert client.get(path, headers=_basic("root", "s3cret-pass")).status_code == 401


@pytest.mark.parametrize("path", ["/", "/static/app.js", "/static/style.css", "/no-such-page"])
def test_pages_redirect_to_login(client, path):
    r = client.get(path)
    assert r.status_code == 302 and r.headers["Location"].startswith("/login")


def test_login_form_sets_session(client):
    page = client.get("/login")
    assert page.status_code == 200 and b'name="password"' in page.data
    bad = client.post("/login", data={"username": "admin", "password": "nope"})
    assert bad.status_code == 401 and b"Wrong username or password" in bad.data
    assert client.get("/api/logs").status_code == 401
    ok = client.post("/login?next=/", data={"username": "admin", "password": "s3cret-pass"})
    assert ok.status_code == 302 and ok.headers["Location"] == "/"
    cookie = ok.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert client.get("/api/logs").status_code == 200
    assert b'rel="manifest"' in client.get("/").data
    client.post("/logout")
    assert client.get("/api/logs").status_code == 401


def test_login_rejects_open_redirect(client):
    r = client.post("/login?next=//evil.example", data={"username": "admin", "password": "s3cret-pass"})
    assert r.headers["Location"] == "/"


def test_login_blocks_after_repeated_failures(client, monkeypatch):
    import firesentry.app as appmod
    monkeypatch.setattr(appmod.time, "sleep", lambda s: None)
    for _ in range(8):
        client.post("/login", data={"username": "admin", "password": "guess"})
    r = client.post("/login", data={"username": "admin", "password": "s3cret-pass"})
    assert r.status_code == 429


def test_basic_auth_still_works_for_scripts(client):
    assert client.get("/api/logs", headers=_basic("admin", "s3cret-pass")).status_code == 200


def test_public_assets_for_login_page(client):
    assert client.get("/static/login.css").status_code == 200
    r = client.get("/static/manifest.json")
    assert r.status_code == 200 and r.get_json()["short_name"] == "FireSentry"


def test_refuses_to_start_without_login(monkeypatch):
    from firesentry import app as appmod, config
    with pytest.raises(RuntimeError):
        appmod.create_app(types.SimpleNamespace(cfg=None), "", "")
    monkeypatch.setattr(config, "_load_env", lambda path: None)
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASS", raising=False)
    monkeypatch.setattr(sys, "argv", ["firesentry", "--sim"])
    monkeypatch.setattr(appmod, "FireSentry", lambda *a, **k: pytest.fail("must not start"))
    with pytest.raises(SystemExit) as exc:
        appmod.main()
    assert "DASHBOARD_USER" in str(exc.value)


def test_tiles_cover_wide_frames():
    from firesentry.detector import tile_origins
    assert tile_origins(1280, 720, 2) == [0, 560]
    assert tile_origins(1280, 720, 3) == [0, 280, 560]
    assert tile_origins(640, 480, 1) == [0] and tile_origins(480, 640, 2) == [0]


def test_tile_duplicates_merge():
    from firesentry.detector import merge_boxes
    a = {"role": "fire", "conf": 0.7, "box": [600, 100, 700, 200]}      # in the overlap, seen twice
    b = {"role": "fire", "conf": 0.5, "box": [605, 105, 705, 210]}
    far = {"role": "fire", "conf": 0.4, "box": [100, 100, 150, 150]}
    smoke = {"role": "smoke", "conf": 0.6, "box": [600, 100, 700, 200]}
    out = merge_boxes([a, b, far, smoke])
    fires = [d for d in out if d["role"] == "fire"]
    assert len(fires) == 2 and len(out) == 3
    top = max(fires, key=lambda d: d["conf"])
    assert top["conf"] == 0.7 and top["box"] == [600, 100, 705, 210]


def test_flicker_ignores_hand_held_picture():
    import numpy as np
    from firesentry.vision import LocalFlicker
    rng = np.random.default_rng(0)
    still, moving = LocalFlicker(), LocalFlicker()
    for i in range(10):
        img = np.full((720, 1280, 3), 60, np.uint8)
        img[300:420, 600:720] = rng.integers(0, 255, (120, 120, 3), dtype=np.uint8)   # changing "flame"
        vs = still.update(img, [{"role": "fire", "conf": 0.8, "box": [600, 300, 720, 420]}])
        x = 300 + i * 60                                     # same picture swept across the view
        img2 = np.full((720, 1280, 3), 60, np.uint8)
        img2[300:420, x:x + 120] = 200
        vm = moving.update(img2, [{"role": "fire", "conf": 0.8, "box": [x, 300, x + 120, 420]}])
    assert vs is not None and vs > 0.01           # still box: flicker measured
    assert vm is None


def test_power_actions_need_login_and_are_refused_in_sim(client):
    assert client.post("/api/system/power", json={"action": "shutdown"}).status_code == 401
    import base64
    ok = {"Authorization": "Basic " + base64.b64encode(b"admin:s3cret-pass").decode()}
    assert client.post("/api/system/power", json={"action": "format"}, headers=ok).status_code == 400


# ---------------- internet access through a local tunnel ----------------
def test_forwarded_address_only_trusted_from_the_pi_itself(client, monkeypatch):
    import firesentry.app as appmod
    monkeypatch.setattr(appmod.time, "sleep", lambda s: None)
    bad = {"username": "admin", "password": "guess"}
    # a LAN client faking X-Forwarded-For does not escape its own lockout
    for i in range(8):
        client.post("/login", data=bad, headers={"X-Forwarded-For": f"203.0.113.{i}"},
                    environ_base={"REMOTE_ADDR": "192.168.1.50"})
    r = client.post("/login", data={"username": "admin", "password": "s3cret-pass"},
                    environ_base={"REMOTE_ADDR": "192.168.1.50"})
    assert r.status_code == 429


def test_tunnel_visitors_are_limited_separately_and_globally(client, monkeypatch):
    import firesentry.app as appmod
    monkeypatch.setattr(appmod.time, "sleep", lambda s: None)
    bad = {"username": "admin", "password": "guess"}
    tunnel = {"REMOTE_ADDR": "127.0.0.1"}
    for i in range(8):                                     # one internet visitor locks only itself
        client.post("/login", data=bad, headers={"X-Forwarded-For": "198.51.100.7"}, environ_base=tunnel)
    assert client.post("/login", data=bad, headers={"X-Forwarded-For": "198.51.100.7"},
                       environ_base=tunnel).status_code == 429
    ok = client.post("/login", data={"username": "admin", "password": "s3cret-pass"},
                     headers={"X-Forwarded-For": "198.51.100.8", "X-Forwarded-Proto": "https"}, environ_base=tunnel)
    assert ok.status_code == 302
    for i in range(40):                                    # many addresses guessing together
        client.post("/login", data=bad, headers={"X-Forwarded-For": f"203.0.113.{i}"}, environ_base=tunnel)
    assert client.post("/login", data={"username": "admin", "password": "s3cret-pass"},
                       headers={"X-Forwarded-For": "198.51.100.9"}, environ_base=tunnel).status_code == 429
    lan = client.post("/login", data={"username": "admin", "password": "s3cret-pass"},
                      environ_base={"REMOTE_ADDR": "192.168.1.60"})
    assert lan.status_code == 302                          # the owner on Wi-Fi still gets in


def test_android_app_download_is_public():
    from pathlib import Path
    from firesentry.app import create_app
    from firesentry.config import ROOT
    if not (ROOT / "web" / "FireSentry.apk").exists():
        pytest.skip("APK not built (bash android/build.sh)")
    c = create_app(types.SimpleNamespace(cfg=None), "admin", "s3cret-pass", secret_key=b"k" * 32).test_client()
    r = c.get("/app")
    assert r.status_code == 200 and r.mimetype == "application/vnd.android.package-archive"
    assert "attachment" in r.headers["Content-Disposition"] and r.data[:2] == b"PK"
    assert b'href="/app"' in c.get("/login").data
