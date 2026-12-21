"""v0.2.1 stabilization tests — hardware-commissioning fixes (MM-001..MM-010).

These are LOGIC tests. Parser fixtures are the real diagnostic outputs
captured on the physical Pi 3 (Trixie/Wayland, rotated 1024x600 → 600x1024).
No real display, compositor, or libvlc instance is required — mocked-backend
tests are marked as such in their docstrings and must NOT be taken as proof
of physical correctness.
"""

import base64
import struct
import sys
import threading
import time
import types
import zlib
from unittest.mock import patch

import pytest

from tests.conftest import AUTH
from runtime import diagnostics
from runtime.display import (black_png_bytes, calibration_pattern_png,
                             validate_png, render_geometry)
from runtime.screenshot import ScreenshotUnavailable, capture

# -- real outputs captured on the physical Pi 3 -----------------------------

XRANDR_REAL = """Screen 0: minimum 16 x 16, current 600 x 1024, maximum 8192 x 8192
HDMI-A-1 connected 600x1024+0+0 right (normal left inverted right x axis y axis) 0mm x 0mm
   1024x600     59.85*+
"""

WLR_RANDR_REAL = """HDMI-A-1
  Enabled: yes
  Modes:
    1024x600 px, 59.993000 Hz (preferred, current)
  Position: 0,0
  Transform: 270
  Scale: 1.000000
"""

# The corrupt 70-byte black PNG that shipped in v0.2.0 (no IEND, bad IDAT).
_CORRUPT_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAAPElEQVR4nO3PQQ0A"
    "IQDAsMB/5xsppTgVnLlzAwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAADwBHEB"
    "A1nD5dMAAAAASUVORK5CYII=")


class _RunResult:
    def __init__(self, stdout="", returncode=0):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = b""


# --------------------------------------------------------------------------
# MM-003/004 — display geometry + session detection
# --------------------------------------------------------------------------

def test_xrandr_effective_geometry_not_native_mode():
    """Real xrandr: connected line is 600x1024+0+0 right; the mode line is
    native 1024x600. Effective geometry must win (MM-004)."""
    info = diagnostics._parse_xrandr(XRANDR_REAL)
    assert info["width"] == 600 and info["height"] == 1024
    assert info["native_width"] == 1024 and info["native_height"] == 600
    assert info["rotation_degrees"] == 270
    assert info["rotation"] == "right"
    assert info["output"] == "HDMI-A-1"
    assert abs(info["refresh_hz"] - 59.85) < 0.01


def test_wlr_randr_transform_swaps_dimensions():
    """Real wlr-randr: native 1024x600 + Transform 270 → effective 600x1024.
    Rotation must NOT be double-applied (MM-003)."""
    outputs = diagnostics._parse_wlr_randr(WLR_RANDR_REAL)
    out = outputs["HDMI-A-1"]
    assert out["enabled"] is True
    assert out["native_width"] == 1024 and out["native_height"] == 600
    assert out["width"] == 600 and out["height"] == 1024
    assert out["rotation_degrees"] == 270
    assert abs(out["refresh_hz"] - 59.993) < 0.01


def test_wlr_randr_no_transform_keeps_native():
    text = WLR_RANDR_REAL.replace("Transform: 270", "Transform: normal")
    out = diagnostics._parse_wlr_randr(text)["HDMI-A-1"]
    assert (out["width"], out["height"]) == (1024, 600)
    assert out["rotation_degrees"] == 0


def test_session_env_discovers_wayland_from_ssh(monkeypatch, tmp_path):
    """SSH-launched runtime has no WAYLAND_DISPLAY/XDG_RUNTIME_DIR — the
    compositor socket under /run/user/* must be found on disk (MM-003)."""
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    sock = tmp_path / "wayland-0"
    sock.touch()
    with patch("runtime.diagnostics.glob.glob",
               return_value=[str(sock)]), \
         patch("runtime.diagnostics.os.path.exists", return_value=True):
        session, env = diagnostics.session_env()
    assert session == "wayland"
    assert env["WAYLAND_DISPLAY"] == "wayland-0"
    assert env["XDG_RUNTIME_DIR"] == str(tmp_path)
    assert env["DISPLAY"] == ":0"  # XWayland fallback stays available


def test_probe_prefers_wlr_randr_on_wayland(monkeypatch):
    """End-to-end probe on the real Pi setup: wayland session + wlr-randr →
    600x1024 portrait, transform reported."""
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")

    def fake_run(cmd, **kw):
        if cmd[0] == "wlr-randr":
            return _RunResult(WLR_RANDR_REAL)
        return _RunResult("", returncode=1)

    with patch("runtime.diagnostics.shutil.which",
               side_effect=lambda t: "/usr/bin/" + t), \
         patch("runtime.diagnostics._wayland_socket",
               return_value=("/run/user/1000", "wayland-0")), \
         patch("runtime.diagnostics.subprocess.run", side_effect=fake_run):
        info = diagnostics.probe_display()

    assert info["source"] == "wlr-randr"
    assert info["width"] == 600 and info["height"] == 1024
    assert info["orientation"] == "portrait"
    assert info["native_width"] == 1024 and info["native_height"] == 600
    assert info["rotation_degrees"] == 270
    assert info["transform"] == "270"


def test_probe_falls_back_to_xrandr_without_wayland(monkeypatch):
    """Pure X11 session (no wayland socket) → xrandr effective geometry."""
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")

    def fake_run(cmd, **kw):
        if cmd[0] == "xrandr":
            return _RunResult(XRANDR_REAL)
        return _RunResult("", returncode=1)

    with patch("runtime.diagnostics.shutil.which",
               side_effect=lambda t: "/usr/bin/" + t
               if t == "xrandr" else None), \
         patch("runtime.diagnostics._wayland_socket", return_value=None), \
         patch("runtime.diagnostics.subprocess.run", side_effect=fake_run):
        info = diagnostics.probe_display()

    assert info["source"] == "xrandr"
    assert info["width"] == 600 and info["height"] == 1024
    assert info["orientation"] == "portrait"
    assert info["rotation_degrees"] == 270


# --------------------------------------------------------------------------
# MM-001/002 — black frame integrity
# --------------------------------------------------------------------------

def test_generated_black_png_is_valid():
    ok, info = validate_png(black_png_bytes(64, 64))
    assert ok, info
    assert info["width"] == 64 and info["height"] == 64


def test_corrupt_black_blob_is_detected():
    """The exact base64 blob from v0.2.0 must fail real-decode validation."""
    ok, info = validate_png(base64.b64decode(_CORRUPT_B64))
    assert not ok
    assert "reason" in info


def test_engine_regenerates_corrupt_cached_black(tmp_path):
    """An invalid cached .black.png from an older version is replaced at
    startup — not trusted because the file merely exists (MM-001)."""
    from runtime.media_engine import MediaEngine
    from runtime.config import Config
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    bad = media_dir / ".black.png"
    bad.write_bytes(base64.b64decode(_CORRUPT_B64))
    cfg = Config({"media_dir": str(media_dir), "player": "null",
                  "log_file": str(tmp_path / "l.log"),
                  "state_timeouts": {}})
    eng = MediaEngine(cfg)
    ok, info = validate_png(bad.read_bytes())
    assert ok, f"black frame was not regenerated: {info}"


def test_black_plays_internal_surface(runtime_ctx):
    """black() reports a successful black surface and hides it from the
    playback lifecycle (internal frame)."""
    eng = runtime_ctx.media
    result = eng.black()
    assert result["black"] is True
    assert result["surface"] in ("underlay", "black_frame")
    assert eng.tracker.internal is True
    assert eng.tracker.status == "stopped"


def test_black_endpoint_reports_surface(runtime_client):
    r = runtime_client.post("/api/v1/playback/black", headers=AUTH)
    d = r.get_json()["data"]
    assert d["black"] is True
    assert d["surface"] in ("underlay", "black_frame")
    assert d["state"] == "DORMANT"


# --------------------------------------------------------------------------
# MM-005 — refresh
# --------------------------------------------------------------------------

def test_display_refresh_endpoint(runtime_client):
    with patch("runtime.diagnostics.probe_display",
               return_value={"width": 600, "height": 1024,
                             "source": "wlr-randr",
                             "session_type": "wayland",
                             "orientation": "portrait"}):
        r = runtime_client.post("/api/v1/display/refresh", headers=AUTH)
    d = r.get_json()["data"]
    assert d["refreshed"] is True
    assert d["detection"]["width"] == 600
    assert d["display"]["size"]["h"] == 1024


def test_refresh_updates_engine_display_size(runtime_ctx):
    eng = runtime_ctx.media
    with patch("runtime.diagnostics.probe_display",
               return_value={"width": 1920, "height": 1080,
                             "source": "xrandr"}):
        eng.refresh_display()
    assert eng.display_size["w"] == 1920


# --------------------------------------------------------------------------
# MM-006/007 — calibration reaches the backend
# --------------------------------------------------------------------------

def test_config_dicts_mutated_not_rebound(runtime_ctx):
    """Regression for the v0.2.0 defect: backend holds refs to the engine's
    dicts — set_display_config must update them in place."""
    eng = runtime_ctx.media
    cfg_ref = eng.backend._display_cfg
    size_ref = eng.backend._display_size
    eng.set_display_config({"scaling_mode": "fill"})
    assert eng.display_cfg is cfg_ref      # same object, mutated
    assert eng.display_cfg["scaling_mode"] == "fill"
    eng.set_display_config({"resolution": "600x1024"})
    assert eng.display_size is size_ref
    assert eng.display_size["w"] == 600


def test_calibration_reaches_backend_geometry(runtime_ctx, tmp_path):
    """After applying config while playing, the backend's last_geometry
    reflects the calibrated render (mocked backend — logic only)."""
    eng = runtime_ctx.media
    eng.display_size.update(w=600, h=1024)
    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"\x00")
    eng.play(vid, meta={"width": 720, "height": 1280, "duration_ms": 100})
    eng.set_display_config({"scaling_mode": "fit", "scale_percent": 100})
    eng.backend.reapply_geometry()
    g = eng.backend.last_geometry
    assert g["displayed"]["w"] == 576 and g["displayed"]["h"] == 1024
    assert abs(g["scale"] - 0.8) < 0.001


def test_render_geometry_offsets_and_stretch():
    g = render_geometry("stretch", 720, 1280, 600, 1024,
                        offset_x=50, offset_y=-20)
    assert g["aspect"] == "600:1024"          # forced display AR = stretch
    assert g["pads"]["paddleft"] > 0          # +x shifts right via left pad
    assert g["crop"]["croptop"] > 0           # -y shifts up — top cropped
    # content rect in display px: centered + offset
    assert g["content_rect"][0] == 50
    assert g["content_rect"][1] < 0           # top pushed off-canvas
    assert g["filter"].startswith("crop{")    # crop before pad
    assert ":croppadd{" in g["filter"]


def test_display_config_response_reports_applied(runtime_client):
    r = runtime_client.post("/api/v1/display/config", headers=AUTH,
                            json={"scaling_mode": "fill",
                                  "background_color": "#112233"})
    d = r.get_json()["data"]
    assert d["configured"]["scaling_mode"] == "fill"
    # non-black letterbox colour honestly reported as unsupported
    assert any("background_color" in s for s in d["applied"]["unsupported"])


# --------------------------------------------------------------------------
# MM-008 — test display
# --------------------------------------------------------------------------

def test_test_pattern_is_valid_png_with_content():
    data = calibration_pattern_png(600, 1024)
    ok, info = validate_png(data)
    assert ok, info
    assert info["width"] == 600 and info["height"] == 1024
    # pattern is not a solid color — boundary/crosshair rendered
    assert len(set(data)) > 4


def test_test_display_executes_and_restores(runtime_ctx):
    eng = runtime_ctx.media
    result = eng.test_display(seconds=1)
    assert result["tested"] is True
    assert eng.test_frame.exists()
    ok, _ = validate_png(eng.test_frame.read_bytes())
    assert ok
    eng._restore_after_test(eng._generation)   # simulate timer expiry
    assert eng.tracker.internal is True        # back on the black surface


def test_test_display_refused_during_maintenance(runtime_ctx):
    eng = runtime_ctx.media
    eng.release_surface()
    result = eng.test_display()
    assert result["tested"] is False
    assert "maintenance" in result["error"]


def test_test_display_endpoint(runtime_client):
    r = runtime_client.post("/api/v1/display/test",
                            json={"seconds": 3}, headers=AUTH)
    d = r.get_json()["data"]
    assert d["tested"] is True and d["seconds"] == 3
    assert d["pattern"]


# --------------------------------------------------------------------------
# MM-009 — screenshot reporting
# --------------------------------------------------------------------------

def test_screenshot_wayland_requires_grim(monkeypatch):
    """On Wayland without grim the capture fails with an actionable message
    rather than returning a misleading X11 image."""
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    with patch("runtime.diagnostics._wayland_socket",
               return_value=("/run/user/1000", "wayland-0")), \
         patch("runtime.screenshot.shutil.which", return_value=None):
        with pytest.raises(ScreenshotUnavailable) as e:
            capture()
    assert "grim" in str(e.value)


def test_screenshot_grim_success(monkeypatch, tmp_path):
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    png = black_png_bytes(8, 8)

    def fake_run(cmd, env=None, capture_output=False, timeout=8):
        if cmd[0] == "grim":
            with open(cmd[-1], "wb") as f:
                f.write(png)
            return _RunResult()
        return _RunResult("", returncode=1)

    with patch("runtime.diagnostics._wayland_socket",
               return_value=("/run/user/1000", "wayland-0")), \
         patch("runtime.screenshot.shutil.which",
               side_effect=lambda t: "/usr/bin/grim" if t == "grim" else None), \
         patch("runtime.screenshot.subprocess.run", side_effect=fake_run):
        data, meta = capture()
    assert data == png
    assert meta["method"] == "grim"
    assert meta["warning"]  # hw-plane honesty warning present


# --------------------------------------------------------------------------
# MM-010 — maintenance lifecycle
# --------------------------------------------------------------------------

def test_maintenance_releases_and_resume_restores(runtime_ctx):
    ctx = runtime_ctx
    ctx.media.black()
    on = ctx.enter_maintenance()
    assert on["surface_released"] is True
    assert ctx.media._surface_released is True
    assert ctx.sm.state == "MAINTENANCE"
    off = ctx.exit_maintenance()
    assert off["black"] is True
    assert ctx.media._surface_released is False
    assert ctx.sm.state == "DORMANT"


def test_maintenance_resume_endpoints(runtime_client):
    r = runtime_client.post("/api/v1/system/maintenance", headers=AUTH)
    assert r.get_json()["data"]["maintenance"] is True
    assert r.get_json()["data"]["surface_released"] is True
    r = runtime_client.post("/api/v1/system/resume", headers=AUTH)
    d = r.get_json()["data"]
    assert d["maintenance"] is False
    assert d["black"] is True
    assert d["state"] == "DORMANT"


def test_sensor_wake_suppressed_in_maintenance(runtime_ctx):
    ctx = runtime_ctx
    ctx.enter_maintenance()
    result = ctx.handle_simulated_event("presence", {})
    assert result.get("suppressed") == "maintenance"
    assert ctx.sm.state == "MAINTENANCE"


# --------------------------------------------------------------------------
# auto-black on playback end (safe display state, MM-002)
# --------------------------------------------------------------------------

def test_end_black_returns_to_safe_surface(runtime_ctx, tmp_path):
    """A non-looping clip that ends on its own must hand the surface back
    to black, not freeze the last frame (logic test, null backend)."""
    eng = runtime_ctx.media
    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"\x00")
    eng.play(vid, loop=False,
             meta={"width": 720, "height": 1280, "duration_ms": 50})
    assert eng._end_black is True
    eng._on_event("ended", {})     # simulate backend end event
    import time
    time.sleep(0.5)                # auto-black timer is 0.2s
    assert eng.tracker.internal is True


def test_looping_clip_does_not_auto_black(runtime_ctx, tmp_path):
    eng = runtime_ctx.media
    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"\x00")
    eng.play(vid, loop=True,
             meta={"width": 720, "height": 1280})
    assert eng._end_black is False


# --------------------------------------------------------------------------
# MM-011 — media_type inference (image-duration handling must not depend on
# callers remembering to pass media_type)
# --------------------------------------------------------------------------

def test_infer_media_type_from_extension():
    from runtime.media_engine import infer_media_type
    assert infer_media_type("/m/idle.png") == "image"
    assert infer_media_type("/m/logo.JPEG") == "image"
    assert infer_media_type("/m/song.mp3") == "audio"
    assert infer_media_type("/m/clip.mp4") is None
    assert infer_media_type("/m/x.png", {"media_type": "video"}) == "video"


def test_play_infers_image_type(runtime_ctx, tmp_path):
    """A .png played without media_type must reach the backend as image —
    regression for the silent media_type=none path (animation engine,
    sequence engine, ad-hoc path plays)."""
    eng = runtime_ctx.media
    img = tmp_path / "still.png"
    img.write_bytes(b"\x00")
    captured = {}
    orig = eng.backend.play
    def spy(path, loop=False, media_type=None, meta=None):
        captured["media_type"] = media_type
        return orig(path, loop=loop, media_type=media_type, meta=meta)
    eng.backend.play = spy
    eng.play(img)
    assert captured["media_type"] == "image"


def test_play_explicit_media_type_wins(runtime_ctx, tmp_path):
    eng = runtime_ctx.media
    vid = tmp_path / "clip.png"
    vid.write_bytes(b"\x00")
    captured = {}
    orig = eng.backend.play
    def spy(path, loop=False, media_type=None, meta=None):
        captured["media_type"] = media_type
        return orig(path, loop=loop, media_type=media_type, meta=meta)
    eng.backend.play = spy
    eng.play(vid, media_type="video")
    assert captured["media_type"] == "video"


def test_play_meta_media_type_used(runtime_ctx, tmp_path):
    """Asset meta carrying media_type is honored when no explicit arg."""
    eng = runtime_ctx.media
    f = tmp_path / "asset.bin"
    f.write_bytes(b"\x00")
    captured = {}
    orig = eng.backend.play
    def spy(path, loop=False, media_type=None, meta=None):
        captured["media_type"] = media_type
        return orig(path, loop=loop, media_type=media_type, meta=meta)
    eng.backend.play = spy
    eng.play(f, meta={"media_type": "image"})
    assert captured["media_type"] == "image"


# --------------------------------------------------------------------------
# MM-011 regression — real LibVlcBackend with a mocked vlc module
#
# Commit 9b9a112 added infer_media_type() but _media_with_options() was
# still missing media_type from its signature — the reference on its
# image-duration line raised NameError on the very first play() (the
# startup black frame), crashing the Runtime on device. These tests run
# the ACTUAL LibVlcBackend code against a stub `vlc` module so that class
# of defect (undefined name inside backend methods) is caught here.
# --------------------------------------------------------------------------

class _FakeVlcEventManager:
    def __init__(self):
        self.cbs = {}

    def event_attach(self, et, cb, *args, **kwargs):
        self.cbs[et] = cb

    def fire(self, et, value=None):
        e = types.SimpleNamespace(u=types.SimpleNamespace(
            new_length=value, new_time=value))
        if et in self.cbs:
            self.cbs[et](e)


class _FakeVlcPlayer:
    """Faithful state model — get_state()/get_media() report what real
    libvlc would, so the backend's observable-state verification is
    exercised identically in tests. Events injected via em.fire() do
    NOT mutate state (they model libvlc's advisory notifications,
    including stale ones); tests set .state explicitly to model the
    underlying transition."""
    def __init__(self):
        self.media = None
        self.played = False
        self.stopped = False
        self.released = False
        self.volume = None
        self.fullscreen = []
        self.aspect_ratio = "unset"
        self.scale = None
        self.paused = None
        self.state = "idle"
        self.em = _FakeVlcEventManager()

    def event_manager(self):
        return self.em

    def get_state(self):
        return self.state

    def get_media(self):
        return self.media

    def set_pause(self, flag):
        self.paused = flag
        self.state = "paused" if flag else "playing"
        self.em.fire(2)          # libvlc emits MediaPlayerPaused on
                                 # BOTH transitions — toggled, not one-way

    def audio_set_volume(self, v):
        self.volume = v

    def set_media(self, m):
        self.media = m
        self.state = "idle"

    def play(self):
        self.played = True
        self.state = "playing"

    def stop(self):
        self.stopped = True
        self.state = "stopped"
        self.stop_thread = threading.current_thread().name

    def set_fullscreen(self, flag):
        self.fullscreen.append(flag)

    def release(self):
        self.released = True

    def video_get_size(self, num=0):
        return (0, 0)  # no real vout in tests

    def video_set_aspect_ratio(self, ar):
        self.aspect_ratio = ar

    def video_set_scale(self, s):
        self.scale = s

    def get_time(self):
        return 0

    def get_length(self):
        return 0


class _FakeVlcMedia:
    """Records add_option() calls — that's where media_type handling lives."""
    def __init__(self, path):
        self.path = path
        self.options = []

    def add_option(self, opt):
        self.options.append(opt)

    def get_mrl(self):
        return "file://" + str(self.path)


class _FakeVlcMediaList:
    def __init__(self):
        self.medias = []

    def add_media(self, m):
        self.medias.append(m)
        return 0


NEXT_ITEM_SET = 9            # fake EventType.MediaListPlayerNextItemSet


class _FakeVlcMediaListPlayer:
    """One list player wrapping ONE media_player — the single-vout
    model the production backend drives, with REAL libvlc event
    semantics:
    - play() fires NextItemSet for item 0 (initial item set — real
      libvlc does this; event-counting drifts off-by-one on hardware)
    - next() emits the outgoing item's terminal events SYNCHRONOUSLY
      inside the call (callbacks during native ops) with the hostile
      superset multiplicity: Stopped + NextItemSet
    - set_media_list() on a live player implicitly stops — a Stopped
      the old code had to count, verify now retires
    - get_state() reports the sequence-level truth — item transitions
      never flip it to Stopped, only real stops/ends do."""
    def __init__(self, mp):
        self.mp = mp
        self.ml = None
        self.item = 0
        self.played = False
        self.play_calls = 0
        self.stopped = False
        self.released = False
        self.state = "idle"
        self.playback_mode = None
        self.em = _FakeVlcEventManager()

    def event_manager(self):
        return self.em

    def get_state(self):
        return self.state

    def get_media_player(self):
        return self.mp

    def set_playback_mode(self, mode):
        self.playback_mode = mode

    def play_item_at_index(self, idx):
        if self.ml is None or not (0 <= idx < len(self.ml.medias)):
            return -1
        self.item = idx
        self.mp.set_media(self.ml.medias[idx])
        self.play()
        return 0

    def set_media_list(self, ml):
        if self.played:
            # Replacing a live list stops it — the implicit terminal
            # event real libvlc emits mid-transition.
            self.mp.state = "stopped"
            self.mp.em.fire(3)
        self.ml = ml
        self.item = 0
        if ml.medias:
            self.mp.set_media(ml.medias[0])

    def play(self):
        self.played = True
        self.play_calls += 1
        self.state = "playing"
        self.mp.played = True
        self.mp.state = "playing"
        self.em.fire(NEXT_ITEM_SET)      # initial item — real libvlc
                                         # emits this too (not just
                                         # on item CHANGES)

    def next(self):
        if self.ml is None or self.item + 1 >= len(self.ml.medias):
            return -1
        # The outgoing item's terminal event arrives SYNCHRONOUSLY
        # inside the control call — before the new item's NextItemSet.
        self.mp.em.fire(3)
        self.item += 1
        self.mp.set_media(self.ml.medias[self.item])
        self.mp.state = "playing"        # the sequence stays Playing
        self.state = "playing"           # even from an Ended sequence,
        self.em.fire(NEXT_ITEM_SET)      # next() resumes it — MLP-level
        return 0                         # truth, per real libvlc

    def stop(self):
        self.stopped = True
        self.state = "stopped"
        self.mp.stopped = True
        self.mp.state = "stopped"
        self.mp.em.fire(3)   # real libvlc emits MediaPlayerStopped for
                             # the stopped item — verified against the
                             # (now genuinely stopped) sequence state


class _FakeVlcInstance:
    def __init__(self, *args):
        self.args = args
        self.medias = []
        self.lists = []
        self.mlps = []
        self.players = []
        self.player = None

    def media_new(self, path):
        m = _FakeVlcMedia(path)
        self.medias.append(m)
        return m

    def media_list_new(self):
        ml = _FakeVlcMediaList()
        self.lists.append(ml)
        return ml

    def media_player_new(self):
        self.player = _FakeVlcPlayer()
        self.players.append(self.player)
        return self.player

    def media_list_player_new(self):
        self.player = _FakeVlcPlayer()
        self.players.append(self.player)
        mlp = _FakeVlcMediaListPlayer(self.player)
        self.mlps.append(mlp)
        return mlp


def _fake_vlc_module():
    return types.SimpleNamespace(
        Instance=_FakeVlcInstance,
        EventType=types.SimpleNamespace(
            MediaPlayerPlaying=1, MediaPlayerPaused=2, MediaPlayerStopped=3,
            MediaPlayerEndReached=4, MediaPlayerEncounteredError=5,
            MediaPlayerLengthChanged=6, MediaPlayerTimeChanged=7,
            MediaPlayerVout=8, MediaListPlayerNextItemSet=NEXT_ITEM_SET),
        State=types.SimpleNamespace(
            Idle="idle", Opening="opening", Buffering="buffering",
            Playing="playing", Paused="paused", Stopped="stopped",
            Ended="ended", Error="error"),
        PlaybackMode=types.SimpleNamespace(
            default="default", loop="loop", repeat="repeat"),
    )


def _libvlc_backend(monkeypatch, display_cfg=None, display_size=None):
    """Real LibVlcBackend against the stub vlc module."""
    monkeypatch.setitem(sys.modules, "vlc", _fake_vlc_module())
    from runtime.media_engine import LibVlcBackend, PlaybackTracker

    class _Cfg:
        volume = 60
        display_env = {}

    cfg = {"hide_cursor": False, "fullscreen": True}
    cfg.update(display_cfg or {})
    tracker = PlaybackTracker("libvlc")
    backend = LibVlcBackend(_Cfg(), tracker, cfg,
                            display_size or {"w": 600, "h": 1024},
                            lambda *a: None)
    backend._exec.wait_idle()       # drain init_player command
    return backend, tracker


def _play(backend, *args, **kwargs):
    """backend.play is async (executor thread) — wait for execution."""
    h = backend.play(*args, **kwargs)
    backend._exec.wait_idle()
    return h


def test_libvlc_backend_play_no_nameerror(monkeypatch, tmp_path):
    """MM-011: play() must not raise NameError — the missing media_type
    parameter crashed the first play (startup black frame) on device."""
    backend, tracker = _libvlc_backend(monkeypatch)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00")
    handle = _play(backend, clip, media_type="video")
    assert handle is not None
    assert backend._player.played is True


def test_libvlc_image_gets_image_duration(monkeypatch, tmp_path):
    """media_type='image' must produce image-duration=-1 in media options."""
    backend, _ = _libvlc_backend(monkeypatch)
    img = tmp_path / "still.png"
    img.write_bytes(b"\x00")
    _play(backend, img, media_type="image")
    opts = backend._inst.medias[-1].options
    assert "image-duration=-1" in opts


def test_libvlc_video_no_image_duration(monkeypatch, tmp_path):
    """Videos must NOT get image-duration — reserved for the image demux."""
    backend, _ = _libvlc_backend(monkeypatch)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")
    opts = backend._inst.medias[-1].options
    assert not any(o.startswith("image-duration") for o in opts)


def test_libvlc_omitted_media_type_no_image_duration(monkeypatch, tmp_path):
    """No media_type (backend called directly) → video path, no crash."""
    backend, _ = _libvlc_backend(monkeypatch)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00")
    _play(backend, clip)
    opts = backend._inst.medias[-1].options
    assert not any(o.startswith("image-duration") for o in opts)


def test_libvlc_loop_option(monkeypatch, tmp_path):
    backend, _ = _libvlc_backend(monkeypatch)
    clip = tmp_path / "idle.mp4"
    clip.write_bytes(b"\x00")
    _play(backend, clip, loop=True, media_type="video")
    opts = backend._inst.medias[-1].options
    assert "input-repeat=-1" in opts
    # Per-media input-repeat is ignored by libvlc's list player on the
    # commissioned build; MLP repeat-current is the authoritative loop.
    assert backend._mlp.playback_mode == "repeat"
    _play(backend, tmp_path / "next.mp4", loop=False, media_type="video")
    assert backend._mlp.playback_mode == "default"


def test_libvlc_loop_end_restarts_item_not_completed(
        monkeypatch, tmp_path):
    """R0053: a looping clip's EndReached/Stopped pair is a boundary,
    never a playback completion, and stale trailing events cannot kill
    the restarted iteration."""
    backend, tracker = _libvlc_backend(monkeypatch)
    events = []
    backend._on_event = lambda n, s: events.append(n)
    _play(backend, _clip(tmp_path, "idle.mp4"), loop=True,
          media_type="video")
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    serial = backend._play_serial
    backend._mp.state = "ended"
    backend._mlp.state = "ended"
    _fire(backend, EVT.ENDED)
    assert _wait(lambda: tracker.loop_iterations == 1)
    assert tracker.status in (C.PB_STARTING, C.PB_ACTIVE)
    assert backend._play_serial == serial + 1
    backend._exec.wait_idle()
    assert backend._mlp.item == 0
    assert backend._mlp.play_calls >= 2
    assert "loop_boundary" in events
    assert "ended" not in events
    # The trailing stopped notification was tagged with the retired
    # generation and cannot terminate iteration two.
    _fire(backend, EVT.STOPPED)
    backend._exec.wait_idle()
    assert tracker.status != C.PB_STOPPED


def test_libvlc_loop_replace_clears_repeat_before_advance(
        monkeypatch, tmp_path):
    """R0073–R0077: replacing a looping item must clear the MLP repeat
    mode BEFORE next() — with repeat armed the native player replays
    the outgoing item once (~full clip duration) before the appended
    item maps. The appended item must become the live native item."""
    backend, tracker = _libvlc_backend(monkeypatch)
    _play(backend, _clip(tmp_path, "idle.mp4"), loop=True,
          media_type="video")
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    assert backend._mlp.playback_mode == "repeat"
    modes_at_next = []
    orig_next = backend._mlp.next
    def _observed_next():
        modes_at_next.append(backend._mlp.playback_mode)
        return orig_next()
    backend._mlp.next = _observed_next
    _play(backend, _clip(tmp_path, "resp.mp4"), loop=False,
          media_type="video")
    assert modes_at_next == ["default"]
    assert backend._mlp.item == 1
    assert backend._item_pos == 1
    assert tracker.item_index == 1
    assert backend._mp.get_media() is backend._inst.medias[-1]
    assert backend._mlp.playback_mode == "default"


def test_libvlc_loop_replace_stalled_next_forces_index(
        monkeypatch, tmp_path):
    """A next() that reports success without changing the native item
    is advisory only — the seam must force the appended item via
    play_item_at_index rather than accept the stalled advance."""
    backend, tracker = _libvlc_backend(monkeypatch)
    _play(backend, _clip(tmp_path, "idle.mp4"), loop=True,
          media_type="video")
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    backend._mlp.next = lambda: 0     # advisory success, no advance
    _play(backend, _clip(tmp_path, "resp.mp4"), loop=False,
          media_type="video")
    assert backend._mlp.item == 1
    assert backend._item_pos == 1
    assert tracker.item_index == 1
    assert backend._mp.get_media() is backend._inst.medias[-1]


def test_libvlc_loop_replace_unadvanceable_falls_back_fresh_list(
        monkeypatch, tmp_path):
    """If neither next() nor play_item_at_index can advance, the seam
    falls back to a fresh one-item list — never leaves the outgoing
    loop item replaying."""
    backend, tracker = _libvlc_backend(monkeypatch)
    _play(backend, _clip(tmp_path, "idle.mp4"), loop=True,
          media_type="video")
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    backend._mlp.next = lambda: 0
    backend._mlp.play_item_at_index = lambda i: -1
    _play(backend, _clip(tmp_path, "resp.mp4"), loop=False,
          media_type="video")
    assert backend._mlp.item == 0
    assert backend._item_pos == 0
    assert backend._mrls == ["file://" +
                             str(tmp_path / "resp.mp4")]
    assert backend._mp.get_media() is backend._inst.medias[-1]


def test_libvlc_stale_playing_dropped_while_outgoing_item_native(
        monkeypatch, tmp_path):
    """A 'playing' advisory observed while the native player is still
    on the OUTGOING item must not arm the incoming generation — that
    verdict is what released the response audio ~8s early on Pi."""
    backend, tracker = _libvlc_backend(monkeypatch)
    backend._reconcile = lambda: None    # isolate the verify gate
    events = []
    backend._on_event = lambda n, s: events.append(n)
    _play(backend, _clip(tmp_path, "idle.mp4"), loop=True,
          media_type="video")
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    outgoing = backend._mp.get_media()
    events.clear()
    _play(backend, _clip(tmp_path, "resp.mp4"), loop=False,
          media_type="video")
    assert tracker.status == C.PB_STARTING
    # Mid-advance window: native player still observably Playing the
    # OUTGOING item — state truth alone would satisfy the old verdict;
    # only the identity gate can drop it.
    backend._mp.set_media(outgoing)
    backend._mp.state = "playing"
    _fire(backend, EVT.PLAYING)
    backend._exec.wait_idle()
    time.sleep(0.15)
    assert tracker.status == C.PB_STARTING
    assert "playing" not in events
    # Native catches up — the SAME state now arms the generation.
    backend._mp.set_media(backend._inst.medias[-1])
    backend._mp.state = "playing"
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    assert "playing" in events


def test_libvlc_replace_retires_pending_loop_restart(
        monkeypatch, tmp_path):
    """A replacement arriving around a loop boundary must leave the
    incoming item as the live native item — a queued loop-restart op
    owned by the retired generation can never replay the outgoing
    clip over it."""
    backend, tracker = _libvlc_backend(monkeypatch)
    _play(backend, _clip(tmp_path, "idle.mp4"), loop=True,
          media_type="video")
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    # Fire the boundary and replace IMMEDIATELY — whichever ordering
    # the drain/executor resolves, the replacement owns the surface.
    backend._mp.state = "ended"
    backend._mlp.state = "ended"
    _fire(backend, EVT.ENDED)
    _play(backend, _clip(tmp_path, "resp.mp4"), loop=False,
          media_type="video")
    backend._exec.wait_idle()
    time.sleep(0.3)
    assert tracker.loop is False
    assert backend._mlp.playback_mode == "default"
    assert backend._mp.get_media() is backend._inst.medias[-1]
    # no second restart may sneak the outgoing item back in
    assert backend._item_pos == len(backend._mrls) - 1


def test_libvlc_identity_mismatch_diagnostic(monkeypatch, tmp_path):
    """A requested-vs-observed native item mismatch persisting past
    the bounded window must emit an actionable journal diagnostic —
    all five defective Pi runs reported zero warnings."""
    backend, tracker = _libvlc_backend(monkeypatch)
    events = []
    backend._on_event = lambda n, s: events.append((n, s))
    _play(backend, _clip(tmp_path, "idle.mp4"), loop=True,
          media_type="video")
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    outgoing = backend._mp.get_media()
    _play(backend, _clip(tmp_path, "resp.mp4"), loop=False,
          media_type="video")
    # Hold the native player on the outgoing item and age the window.
    backend._mp.set_media(outgoing)
    backend._mismatch_since = time.monotonic() - 2.0
    assert _wait(lambda: any(
        n == "identity_mismatch" for n, s in events), timeout=3.0)
    snap = [s for n, s in events if n == "identity_mismatch"][0]
    assert snap["expected_item"] == 1
    assert snap["observed_item"] == 0


def test_libvlc_engine_startup_black(monkeypatch, tmp_path):
    """The actual crash path: MediaEngine.black() → _play_internal →
    _play(backend, loop=True, media_type='image'). Previously NameError."""
    monkeypatch.setitem(sys.modules, "vlc", _fake_vlc_module())
    from runtime.media_engine import MediaEngine
    from runtime.config import Config as RuntimeConfig

    cfg = RuntimeConfig({
        "device_id": "t", "api_token": "t",
        "media_dir": str(tmp_path / "m"),
        "log_file": str(tmp_path / "l" / "r.log"),
        "player": "libvlc", "state_timeouts": {},
        "display": {"resolution": "600x1024",
                    "persistent_underlay": False},
    })
    eng = MediaEngine(cfg)
    assert eng.backend.name == "libvlc"
    result = eng.black()
    assert result["black"] is True
    eng.backend._exec.wait_idle()
    opts = eng.backend._inst.medias[-1].options
    assert "image-duration=-1" in opts
    assert "input-repeat=-1" in opts  # internal surfaces loop


def test_libvlc_engine_return_to_black(monkeypatch, tmp_path):
    """Return to Black after a clip ends — end_black path replays the
    internal black image; must not crash and must re-set image options."""
    monkeypatch.setitem(sys.modules, "vlc", _fake_vlc_module())
    from runtime.media_engine import MediaEngine
    from runtime.config import Config as RuntimeConfig

    cfg = RuntimeConfig({
        "device_id": "t", "api_token": "t",
        "media_dir": str(tmp_path / "m"),
        "log_file": str(tmp_path / "l" / "r.log"),
        "player": "libvlc", "state_timeouts": {},
        "display": {"resolution": "600x1024",
                    "persistent_underlay": False},
    })
    eng = MediaEngine(cfg)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00")
    eng.play(clip, media_type="video")
    eng.backend._exec.wait_idle()
    assert not any(o.startswith("image-duration")
                   for o in eng.backend._inst.medias[-1].options)
    result = eng.black()
    assert result["black"] is True
    eng.backend._exec.wait_idle()
    assert "image-duration=-1" in eng.backend._inst.medias[-1].options


def test_libvlc_geometry_options_still_applied(monkeypatch, tmp_path):
    """Calibration intact: offsets still produce croppadd and the
    aspect/scale calls reach the player."""
    backend, _ = _libvlc_backend(
        monkeypatch, display_cfg={"offset_x": 10, "offset_y": 0,
                                  "scaling_mode": "fit"})
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video",
                 meta={"width": 720, "height": 1280})
    opts = backend._inst.medias[-1].options
    vf = [o for o in opts if o.startswith("video-filter=croppadd")]
    assert vf, f"expected croppadd option, got {opts}"
    backend._apply_geometry_now()
    assert backend.last_geometry is not None
    assert backend._player.scale is not None


# --------------------------------------------------------------------------
# Studio ↔ adapter integration (simulated adapter surface)
# --------------------------------------------------------------------------

def _sim_device_id(client):
    devices = client.get("/devices/api").get_json()["data"]["devices"]
    return [d for d in devices if d["mode"] == "simulated"][0]["id"]


def test_studio_display_refresh_proxy(client):
    did = _sim_device_id(client)
    r = client.post(f"/devices/api/{did}/display/refresh", json={})
    assert r.status_code == 200
    assert r.get_json()["data"]["refreshed"] is True


def test_studio_display_test_passes_seconds(client):
    did = _sim_device_id(client)
    r = client.post(f"/devices/api/{did}/display/test",
                    json={"seconds": 5})
    assert r.status_code == 200
    assert r.get_json()["data"]["seconds"] == 5


def test_studio_screenshot_returns_valid_png(client):
    did = _sim_device_id(client)
    r = client.get(f"/devices/api/{did}/screenshot")
    assert r.status_code == 200
    ok, _ = validate_png(r.data)
    assert ok, "simulator screenshot PNG failed validation"


def test_studio_apply_reports_runtime_result(client):
    did = _sim_device_id(client)
    r = client.post(f"/devices/api/{did}/display",
                    json={"scaling_mode": "fill", "apply": True})
    d = r.get_json()["data"]
    assert d["saved"]["scaling_mode"] == "fill"
    assert "runtime" in d and "applied" in d["runtime"]


def test_studio_save_only_does_not_apply(client):
    did = _sim_device_id(client)
    r = client.post(f"/devices/api/{did}/display",
                    json={"scaling_mode": "stretch", "apply": False})
    d = r.get_json()["data"]
    assert d["saved"]["scaling_mode"] == "stretch"
    assert "runtime" not in d


def test_runtime_client_display_refresh_method():
    """Live adapter calls the right endpoint with auth (mocked transport)."""
    from studio.services.device_client import RuntimeClient
    calls = {}

    class FakeResp:
        status_code = 200
        content = b"{}"

        def json(self):
            return {"ok": True, "data": {"refreshed": True}}

    def fake_request(method, url, headers=None, **kw):
        calls["method"] = method
        calls["url"] = url
        calls["auth"] = headers.get("Authorization")
        return FakeResp()

    client = RuntimeClient("http://pi:8080", "tok")
    with patch("studio.services.device_client.requests.request",
               side_effect=fake_request):
        out = client.display_refresh()
    assert calls["method"] == "POST"
    assert calls["url"].endswith("/api/v1/display/refresh")
    assert calls["auth"] == "Bearer tok"
    assert out["data"]["refreshed"] is True


def test_runtime_client_test_sends_seconds():
    from studio.services.device_client import RuntimeClient
    seen = {}

    class FakeResp:
        status_code = 200

        def json(self):
            return {"ok": True, "data": {"tested": True}}

    def fake_request(method, url, headers=None, **kw):
        seen["json"] = kw.get("json")
        return FakeResp()

    client = RuntimeClient("http://pi:8080", "tok")
    with patch("studio.services.device_client.requests.request",
               side_effect=fake_request):
        client.display_test(seconds=9)
    assert seen["json"] == {"seconds": 9}


# --------------------------------------------------------------------------
# v0.6.1 display stabilization — persistent black underlay
#
# Root cause of the Pi 5 desktop flash: libvlc destroys its video window on
# every stop(), and play() always stops first — every transition had a
# window-less gap exposing the desktop. The underlay is a second player on
# its own Instance looping the black frame fullscreen for the runtime's
# lifetime, so gaps show black, never the desktop.
# --------------------------------------------------------------------------

def _black(tmp_path):
    p = tmp_path / ".black.png"
    p.write_bytes(b"\x89PNG")
    return p


def test_underlay_created_on_first_play(monkeypatch, tmp_path):
    """Underlay must exist before the first content window can unmap —
    a fullscreen looping black image on a SEPARATE instance/player."""
    backend, _ = _libvlc_backend(monkeypatch)
    backend.set_underlay_source(_black(tmp_path))
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")
    assert backend._u_player is not None
    assert backend._u_inst is not backend._inst       # isolated instance
    opts = backend._u_inst.medias[-1].options
    assert "image-duration=-1" in opts
    assert "input-repeat=-1" in opts                  # loops forever
    assert str(backend._u_inst.medias[-1].path).endswith(".black.png")
    assert backend._u_player.played is True
    assert backend._u_player.fullscreen == [True]


def test_underlay_maps_before_content(monkeypatch, tmp_path):
    """The underlay must be created before the content player plays —
    otherwise the first clip's window could sit under it."""
    order = []
    backend, _ = _libvlc_backend(monkeypatch)
    backend.set_underlay_source(_black(tmp_path))
    orig = backend.ensure_underlay
    backend.ensure_underlay = lambda: (order.append("u"), orig())[1]
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")
    assert order == ["u"]


def test_underlay_persists_across_transitions(monkeypatch, tmp_path):
    """play→black→play: the underlay surface is created once and never
    torn down with the content vout."""
    backend, _ = _libvlc_backend(monkeypatch)
    backend.set_underlay_source(_black(tmp_path))
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")
    u = backend._u_player
    _play(backend, clip, media_type="video")
    _play(backend, tmp_path / ".black.png", loop=True, media_type="image")
    assert backend._u_player is u                    # same surface
    assert len(backend._u_inst.medias) == 1          # never re-created


def test_underlay_released_in_maintenance(monkeypatch, tmp_path):
    """Maintenance mode intentionally exposes the desktop — the underlay
    must drop too, and come back on the next play/black."""
    backend, _ = _libvlc_backend(monkeypatch)
    backend.set_underlay_source(_black(tmp_path))
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")
    u = backend._u_player
    backend.release()
    backend._exec.wait_idle()
    assert u.released is True
    assert backend._u_player is None
    _play(backend, clip, media_type="video")           # rebuilt on resume
    assert backend._u_player is not None


def test_underlay_disabled_by_config(monkeypatch, tmp_path):
    backend, _ = _libvlc_backend(
        monkeypatch, display_cfg={"persistent_underlay": False})
    backend.set_underlay_source(_black(tmp_path))
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")
    assert backend._u_player is None


def test_underlay_skipped_when_windowed(monkeypatch, tmp_path):
    """fullscreen=False means deliberate windowed playback — a fullscreen
    underlay would cover it."""
    backend, _ = _libvlc_backend(
        monkeypatch, display_cfg={"fullscreen": False})
    backend.set_underlay_source(_black(tmp_path))
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")
    assert backend._u_player is None
    # Re-enabling fullscreen live must restore the underlay.
    backend._display_cfg["fullscreen"] = True
    backend.reapply_geometry()
    backend._exec.wait_idle()
    assert backend._u_player is not None


def test_engine_startup_underlay(monkeypatch, tmp_path):
    """MediaEngine wires the black frame as the underlay source at boot —
    the underlay exists before the first play/black command."""
    monkeypatch.setitem(sys.modules, "vlc", _fake_vlc_module())
    from runtime.media_engine import MediaEngine
    from runtime.config import Config as RuntimeConfig

    cfg = RuntimeConfig({
        "device_id": "t", "api_token": "t",
        "media_dir": str(tmp_path / "m"),
        "log_file": str(tmp_path / "l" / "r.log"),
        "player": "libvlc", "state_timeouts": {},
        "display": {"resolution": "600x1024"},
    })
    eng = MediaEngine(cfg)
    eng.backend._exec.wait_idle()
    assert eng.backend._u_player is not None
    assert str(eng.backend._u_inst.medias[-1].path).endswith(".black.png")


def test_underlay_live_toggle(monkeypatch, tmp_path):
    """set_display_config persistent_underlay applies immediately."""
    monkeypatch.setitem(sys.modules, "vlc", _fake_vlc_module())
    from runtime.media_engine import MediaEngine
    from runtime.config import Config as RuntimeConfig

    cfg = RuntimeConfig({
        "device_id": "t", "api_token": "t",
        "media_dir": str(tmp_path / "m"),
        "log_file": str(tmp_path / "l" / "r.log"),
        "player": "libvlc", "state_timeouts": {},
        "display": {"resolution": "600x1024"},
    })
    eng = MediaEngine(cfg)
    eng.backend._exec.wait_idle()
    assert eng.backend._u_player is not None
    problems, applied = eng.set_display_config({"persistent_underlay": False})
    assert not problems
    assert "persistent_underlay" in applied["applied_now"]
    eng.backend._exec.wait_idle()
    assert eng.backend._u_player is None
    eng.set_display_config({"persistent_underlay": True})
    eng.backend._exec.wait_idle()
    assert eng.backend._u_player is not None


def test_display_config_validates_underlay_key():
    from runtime.display import validate_display_config
    cfg, problems = validate_display_config({"persistent_underlay": False})
    assert cfg["persistent_underlay"] is False
    assert not problems
    cfg, _ = validate_display_config({})
    assert cfg["persistent_underlay"] is True     # default on


# --------------------------------------------------------------------------
# v0.6.3 — canvas offsets: filter spec, diagnostics, honest unsupported
# --------------------------------------------------------------------------

def test_libvlc_offsets_attach_canvas_filter(monkeypatch, tmp_path):
    """Y+100 on 720×1280@600×1024 fit: vy=125 video px — crop bottom,
    pad top. The filter spec must be exact, not the old ×2 pad."""
    backend, _ = _libvlc_backend(
        monkeypatch, display_cfg={"offset_y": 100})
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video",
                 meta={"width": 720, "height": 1280})
    vf = [o for o in backend._inst.medias[-1].options
          if o.startswith("video-filter=")]
    assert vf == ["video-filter=crop{cropbottom=125}"
                  ":croppadd{paddleft=15,paddtop=125,paddright=15}"]
    assert backend._last_filter is not None


def test_libvlc_offsets_skipped_when_dims_unknown(monkeypatch, tmp_path):
    """No meta dims + non-image → honest skip, not a silent no-op."""
    backend, _ = _libvlc_backend(
        monkeypatch, display_cfg={"offset_y": 50})
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")
    assert backend._offsets_skipped
    assert not any(o.startswith("video-filter")
                   for o in backend._inst.medias[-1].options)
    backend._apply_geometry_now()
    assert backend.last_geometry["offsets_skipped"]


def test_libvlc_image_offset_uses_ihdr_dims(monkeypatch, tmp_path):
    """PNGs carry their dims in IHDR — offsets work for image assets
    even with no probed metadata."""
    from runtime import display as dmod
    backend, _ = _libvlc_backend(
        monkeypatch, display_cfg={"offset_x": 40})
    img = tmp_path / "still.png"
    img.write_bytes(dmod.black_png_bytes(100, 200))
    _play(backend, img, media_type="image")
    vf = [o for o in backend._inst.medias[-1].options
          if o.startswith("video-filter=")]
    assert vf, "expected a crop/pad filter for image offsets"


def test_last_geometry_reports_offset_diagnostics(monkeypatch, tmp_path):
    backend, _ = _libvlc_backend(
        monkeypatch, display_cfg={"offset_y": 30})
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video",
                 meta={"width": 720, "height": 1280})
    backend._apply_geometry_now()
    g = backend.last_geometry
    assert g["offset_requested"] == [0, 30]
    assert g["content_rect"][1] == 30       # display-px position
    assert g["canvas"] == [750, 1280]       # 600/0.8 x 1024/0.8


# ---------------------------------------------------------------------------
# Canvas bake path — positioning_mode="bake" (v0.6.3 physical failure fix)
# ---------------------------------------------------------------------------

def _bake_backend(monkeypatch, tmp_path, extra_cfg=None):
    cfg = {"hide_cursor": False, "fullscreen": True,
           "positioning_mode": "bake", "offset_y": 100}
    cfg.update(extra_cfg or {})
    return _libvlc_backend(monkeypatch, display_cfg=cfg,
                           display_size={"w": 1080, "h": 1920}), cfg


def test_bake_plan_produced_when_enabled(monkeypatch, tmp_path):
    """bake mode + offsets + known dims => async bake plan, no video-filter."""
    (backend, tracker), _ = _bake_backend(monkeypatch, tmp_path)
    backend._canvas_dir = tmp_path / ".canvas"
    clip = tmp_path / "c.mp4"; clip.write_bytes(b"\x00")
    meta = {"width": 720, "height": 1280}
    spec, plan = backend._media_spec(
        clip, False, meta, media_type="video")
    assert plan is not None and "skipped" not in plan
    assert plan["spec"]["canvas"] == [1080, 1920]
    assert plan["spec"]["y"] == 100
    assert plan["dst"].parent == tmp_path / ".canvas"
    assert not any(o.startswith("video-filter") for o in spec["options"])


def test_bake_plan_none_without_need(monkeypatch, tmp_path):
    """bake mode but zero offsets + defaults => no bake, plain media."""
    (backend, _), _ = _bake_backend(
        monkeypatch, tmp_path,
        {"offset_y": 0, "offset_x": 0, "scale_percent": 100,
         "scaling_mode": "fit"})
    clip = tmp_path / "c.mp4"; clip.write_bytes(b"\x00")
    spec, plan = backend._media_spec(
        clip, False, {"width": 720, "height": 1280}, media_type="video")
    assert plan is None
    assert not any(o.startswith("video-filter") for o in spec["options"])


def test_bake_plan_skips_when_dims_unknown(monkeypatch, tmp_path):
    """No meta + no ffprobe + non-PNG => honest skip diagnostic."""
    (backend, _), _ = _bake_backend(monkeypatch, tmp_path)
    monkeypatch.setattr("runtime.media_engine.dmod.ffprobe_dims",
                        lambda p: (0, 0))
    clip = tmp_path / "c.mp4"; clip.write_bytes(b"\x00")
    spec, plan = backend._media_spec(clip, False, {},
                                              media_type="video")
    assert plan is None   # bake collapsed to honest skip diagnostic
    assert "dimensions unknown" in backend._offsets_skipped


def test_source_dims_ffprobe_fallback(monkeypatch, tmp_path):
    """The v0.6.3 silent-skip fix: empty meta falls back to runtime ffprobe."""
    monkeypatch.setattr("runtime.media_engine.dmod.ffprobe_dims",
                        lambda p: (720, 1280))
    w, h, src = backend_dims(tmp_path / "c.mp4", {})
    assert (w, h, src) == (720, 1280, "ffprobe")


def backend_dims(path, meta):
    from runtime.media_engine import _source_dims
    return _source_dims(path, meta)


def test_internal_frames_skip_positioning(monkeypatch, tmp_path):
    """Internal surfaces (black frame / test pattern) must never carry
    filters or bakes — a stray bake of .black.png would stall the surface."""
    (backend, tracker), _ = _bake_backend(monkeypatch, tmp_path)
    tracker.internal = True
    img = tmp_path / ".black.png"
    img.write_bytes(__import__("runtime.display", fromlist=["dmod"])
                    .black_png_bytes(64, 64))
    spec, plan = backend._media_spec(img, True, {},
                                              media_type="image")
    assert plan is None
    assert not any(o.startswith("video-filter") for o in spec["options"])


def test_bake_then_play_swaps_canvas(monkeypatch, tmp_path):
    """Full async bake flow: play() -> bake thread -> baked file plays,
    geometry apply neutralized (scale 0)."""
    (backend, tracker), _ = _bake_backend(monkeypatch, tmp_path)
    backend._canvas_dir = tmp_path / ".canvas"
    clip = tmp_path / "c.mp4"; clip.write_bytes(b"\x00")

    class _Proc:
        returncode = 0
        def __init__(self, args, **kw):
            # simulate ffmpeg writing the dst file
            args[-1] and open(args[-1], "wb").write(b"baked")
        def communicate(self, timeout=None):
            return "", ""
        def poll(self):
            return self.returncode
    monkeypatch.setattr("runtime.media_engine.subprocess.Popen", _Proc)

    handle = _play(backend, clip, media_type="video",
                          meta={"width": 720, "height": 1280})
    for _ in range(100):          # let the bake thread run
        if backend._player.played and backend._baked:
            break
        __import__("time").sleep(0.02)
    assert backend._baked == (1080, 1920)
    played_path = backend._inst.medias[-1].path
    assert ".canvas" in str(played_path)

    # geometry apply on a baked file: scale 0 (autoscale), no filter
    backend._apply_geometry_now()
    g = backend.last_geometry
    assert g["positioning"] == "bake"
    assert backend._player.scale == 0
    assert g["offset_requested"] == [0, 100]


def test_bake_failure_falls_back_to_original(monkeypatch, tmp_path):
    (backend, tracker), _ = _bake_backend(monkeypatch, tmp_path)
    backend._canvas_dir = tmp_path / ".canvas"
    clip = tmp_path / "c.mp4"; clip.write_bytes(b"\x00")

    class _BadProc:
        returncode = 1
        def __init__(self, *a, **kw): pass
        def communicate(self, timeout=None):
            return "", "encode exploded"
        def poll(self):
            return self.returncode
    monkeypatch.setattr("runtime.media_engine.subprocess.Popen", _BadProc)

    _play(backend, clip, media_type="video",
                 meta={"width": 720, "height": 1280})
    for _ in range(100):
        if "bake failed" in str(backend._offsets_skipped or ""):
            break
        __import__("time").sleep(0.02)
    assert "bake failed" in backend._offsets_skipped
    assert backend._baked is None
    assert backend._player.played  # original played unpositioned


def test_filter_mode_still_attaches_video_filter(monkeypatch, tmp_path):
    """positioning_mode=filter keeps the video-filter path (explicit
    selection — bake is the new-config default but stored filter wins)."""
    cfg = {"hide_cursor": False, "fullscreen": True, "offset_y": 100}
    backend, _ = _libvlc_backend(monkeypatch, display_cfg=cfg,
                                 display_size={"w": 1080, "h": 1920})
    clip = tmp_path / "c.mp4"; clip.write_bytes(b"\x00")
    spec, plan = backend._media_spec(
        clip, False, {"width": 720, "height": 1280}, media_type="video")
    assert plan is None
    filt = [o for o in spec["options"] if o.startswith("video-filter")]
    assert filt and "croppadd" in filt[0]


def test_dynamic_offset_limits_at_engine(monkeypatch, tmp_path):
    """API boundary: offsets up to ±display-dimension accepted and stored;
    beyond clamps to the dimension — the fixed ±500 cap is gone."""
    monkeypatch.setitem(sys.modules, "vlc", _fake_vlc_module())
    from runtime.media_engine import MediaEngine
    from runtime.config import Config as RuntimeConfig

    cfg = RuntimeConfig({
        "device_id": "t", "api_token": "t",
        "media_dir": str(tmp_path / "m"),
        "log_file": str(tmp_path / "l" / "r.log"),
        "player": "libvlc", "state_timeouts": {},
        "display": {"resolution": "1080x1920"},
    })
    eng = MediaEngine(cfg)
    problems, _ = eng.set_display_config(
        {"offset_x": 1080, "offset_y": -1920})
    assert not problems
    assert eng.display_cfg["offset_x"] == 1080
    assert eng.display_cfg["offset_y"] == -1920
    # beyond the display dims -> clamped to the axis limit, not rejected
    eng.set_display_config({"offset_x": 1500, "offset_y": -5000})
    assert eng.display_cfg["offset_x"] == 1080
    assert eng.display_cfg["offset_y"] == -1920


def test_resolution_change_expands_limits_same_request(monkeypatch, tmp_path):
    """A payload that sets a bigger resolution AND a wide offset must
    validate against the NEW dims, not the previous ones."""
    monkeypatch.setitem(sys.modules, "vlc", _fake_vlc_module())
    from runtime.media_engine import MediaEngine
    from runtime.config import Config as RuntimeConfig

    cfg = RuntimeConfig({
        "device_id": "t", "api_token": "t",
        "media_dir": str(tmp_path / "m"),
        "log_file": str(tmp_path / "l" / "r.log"),
        "player": "libvlc", "state_timeouts": {},
        "display": {"resolution": "600x1024"},
    })
    eng = MediaEngine(cfg)
    eng.set_display_config({"resolution": "1080x1920",
                            "offset_y": 1500})
    assert eng.display_cfg["offset_y"] == 1500  # within ±1920 now


# ---------------------------------------------------------------------------
# libvlc event-thread decoupling (v0.6.7 physical deadlock)
# ---------------------------------------------------------------------------

def test_libvlc_callback_never_blocks(monkeypatch, tmp_path):
    """_evt runs on libvlc's input thread — if it blocks (e.g. on
    director._lock held by a thread waiting inside player.stop()), the
    input thread wedges and stop() deadlocks forever. The callback must
    enqueue and return instantly even when _on_event is wedged."""
    backend, tracker = _libvlc_backend(monkeypatch)
    gate = threading.Event()
    backend._on_event = lambda *a: gate.wait()   # simulate blocked fan-out
    # Model a real end-of-clip: a live item that observably reached
    # Ended — under verify-then-act the notification alone is advisory.
    _play(backend, _clip(tmp_path, "a.mp4"), media_type="video")
    backend._mp.state = "ended"
    backend._inst.mlps[-1].state = "ended"
    t0 = time.time()
    backend._evt("ended")
    elapsed = time.time() - t0
    gate.set()
    assert elapsed < 0.5, f"_evt blocked {elapsed:.2f}s on the event thread"
    assert _wait(lambda: tracker.status == "completed"), \
        "verified 'ended' never applied"


def test_libvlc_events_delivered_in_order(monkeypatch, tmp_path):
    """Queued events reach _on_event FIFO, off the libvlc thread."""
    backend, _ = _libvlc_backend(monkeypatch)
    seen = []
    backend._on_event = lambda n, s: seen.append(n)
    # Notifications are advisory — model a real clip lifecycle, then
    # each verified apply is delivered FIFO, off the libvlc thread.
    _play(backend, _clip(tmp_path, "a.mp4"), media_type="video")
    # A fresh list's own NextItemSet is delivered first — real libvlc
    # emits it for the list's initial item too. Let it drain.
    assert _wait(lambda: seen == ["next_item"])
    seen.clear()
    backend._evt("playing")
    assert _wait(lambda: seen == ["playing"])
    backend._mp.state = "ended"
    backend._inst.mlps[-1].state = "ended"
    backend._evt("ended")
    assert _wait(lambda: seen == ["playing", "ended"])
    backend._mp.state = "stopped"
    backend._inst.mlps[-1].state = "stopped"
    backend._evt("stopped")
    assert _wait(lambda: seen == ["playing", "ended", "stopped"])


# ---------------------------------------------------------------------------
# Seamless transitions (v0.6.8) — dual-player handoff + end-of-clip hold
# ---------------------------------------------------------------------------

def _evt_types(backend):
    ET = backend._vlc.EventType
    return ET


SEAM_CFG = {"seamless_transitions": True}


def test_transition_advances_inside_one_vout(monkeypatch, tmp_path):
    """PoC-C mechanism: play() during a live play must NOT create a
    second player or tear down the vout — the incoming clip is appended
    to the live list and the list player advances inside the same
    window. No black gap is possible."""
    backend, _ = _libvlc_backend(monkeypatch, display_cfg=SEAM_CFG)
    c1, c2 = tmp_path / "a.mp4", tmp_path / "b.mp4"
    c1.write_bytes(b"\x00"); c2.write_bytes(b"\x00")
    _play(backend, c1, media_type="video")
    mp = backend._mp
    _play(backend, c2, media_type="video")
    assert backend._mp is mp, "a second play must reuse the one vout"
    assert mp.stopped is False,         "player stopped during an in-list advance — black gap"
    mlp = backend._inst.mlps[-1]
    assert len(mlp.ml.medias) == 2       # B appended to A's list
    assert mlp.item == 1                 # advanced inside the same vout
    assert backend.item_index() == 1     # NextItemSet event counted


def test_stop_releases_list_player(monkeypatch, tmp_path):
    """stop() tears down the live list through the executor — the one
    content player stops and the list bookkeeping resets."""
    backend, _ = _libvlc_backend(monkeypatch)
    c1 = tmp_path / "a.mp4"; c1.write_bytes(b"\x00")
    _play(backend, c1, media_type="video")
    mp = backend._mp
    backend.stop()
    backend._exec.wait_idle()
    assert backend._inst.mlps[-1].stopped and mp.stopped
    assert backend._list is None and backend._mrls == []


def test_stale_item_events_ignored(monkeypatch, tmp_path):
    """Events from the outgoing ITEM must not corrupt the incoming
    clip's tracker — a dying 'stopped' while the new clip is STARTING
    is dropped (adapter cue completion would read STOPPED as done)."""
    backend, tracker = _libvlc_backend(monkeypatch, display_cfg=SEAM_CFG)
    ET = _evt_types(backend)
    c1, c2 = tmp_path / "a.mp4", tmp_path / "b.mp4"
    c1.write_bytes(b"\x00"); c2.write_bytes(b"\x00")
    _play(backend, c1, media_type="video")
    _play(backend, c2, media_type="video")
    backend._mp.em.fire(ET.MediaPlayerStopped)   # outgoing item's dying
    backend._exec.wait_idle()                    # verify observes a live
    time.sleep(0.2)                              # sequence → advisory drop
    assert tracker.status == "starting"          # untouched


def test_end_hold_pauses_and_completes(monkeypatch, tmp_path):
    """Within HOLD_EARLY_MS of EOF the player pauses (frame held on
    screen), the tracker reports COMPLETED, and 'ended' is delivered —
    a follow-up play() then swaps over the held frame with no gap."""
    backend, tracker = _libvlc_backend(monkeypatch, display_cfg=SEAM_CFG)
    clip = tmp_path / "a.mp4"; clip.write_bytes(b"\x00")
    delivered = []
    backend._on_event = lambda n, s: delivered.append(n)
    _play(backend, clip, media_type="video")
    tracker.status = "active"
    tracker.duration_ms = 10000
    tracker.position_ms = 9700              # 300ms from end < 450ms
    backend._maybe_hold()
    backend._exec.wait_idle()
    assert backend._player.paused == 1
    assert tracker.status == "completed"
    assert backend._holding is True
    # 'ended' is re-queued through the drain thread — wait bounded
    for _ in range(50):
        if "ended" in delivered:
            break
        time.sleep(0.02)
    assert "ended" in delivered             # completion reaches the engine


def test_end_hold_skipped_for_loop_and_short_clip(monkeypatch, tmp_path):
    backend, tracker = _libvlc_backend(monkeypatch, display_cfg=SEAM_CFG)
    clip = tmp_path / "a.mp4"; clip.write_bytes(b"\x00")
    _play(backend, clip, loop=True, media_type="video")
    tracker.status = "active"
    tracker.loop = True
    tracker.duration_ms = 10000
    tracker.position_ms = 9700
    backend._maybe_hold()
    backend._exec.wait_idle()
    assert backend._player.paused is None   # looping — no hold
    assert backend._holding is False


# -- R0351: clock-armed end-hold (position ticks are coarse; the 450ms
# event window missed on hardware → natural end → vout teardown →
# black flash). Container duration + played_at backstop the window.

def test_clock_armed_hold_fires_without_position_tick(
        monkeypatch, tmp_path):
    """No TimeChanged in the last 450ms → the clock timer still pauses
    before EOF: container duration (file truth) + played_at (clock
    anchor) carry the arm the event path missed."""
    backend, tracker = _libvlc_backend(monkeypatch, display_cfg=SEAM_CFG)
    clip = tmp_path / "a.mp4"; clip.write_bytes(b"\x00")
    delivered = []
    backend._on_event = lambda n, s: delivered.append(n)
    _play(backend, clip, media_type="video")
    tracker.status = "active"
    tracker.duration_ms = 2000
    tracker.position_ms = None              # tick-less stream
    backend._item_played_at = time.monotonic() - 1.8
    backend._schedule_end_hold()
    deadline = time.monotonic() + 4
    while not backend._holding and time.monotonic() < deadline:
        backend._exec.wait_idle()
        time.sleep(0.05)
    backend._exec.wait_idle()
    assert backend._holding is True
    assert backend._player.paused == 1
    assert tracker.status == "completed"
    for _ in range(60):
        if "ended" in delivered:
            break
        time.sleep(0.02)
    assert "ended" in delivered


def test_timed_hold_defers_to_fresh_position_margin(
        monkeypatch, tmp_path):
    """A fresh position well outside the window means the clock ran
    ahead (pause drift the wall clock can't see) — re-arm, never
    freeze early."""
    backend, tracker = _libvlc_backend(monkeypatch, display_cfg=SEAM_CFG)
    clip = tmp_path / "a.mp4"; clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")
    tracker.status = "active"
    tracker.duration_ms = 20000
    tracker.position_ms = 5000              # margin 15s — far outside
    backend._item_played_at = time.monotonic() - 20
    serial = backend._play_serial
    backend._exec.submit("t", lambda:
                         backend._timed_hold(serial))
    backend._exec.wait_idle()
    assert backend._player.paused is None
    assert backend._holding is False
    assert backend._end_hold_timer is not None   # re-armed for later
    backend._end_hold_timer.cancel()


def test_timed_hold_reschedules_inside_slack_band(
        monkeypatch, tmp_path):
    """Margin inside (EARLY, EARLY+SLACK] — position is ahead of the
    arm window but the clock is early: re-probe once the margin closes
    instead of freezing ~slack ms early."""
    backend, tracker = _libvlc_backend(monkeypatch, display_cfg=SEAM_CFG)
    clip = tmp_path / "a.mp4"; clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")
    tracker.status = "active"
    tracker.duration_ms = 10000
    tracker.position_ms = 10000 - (C.MEDIA_END_HOLD_EARLY_MS + 500)
    backend._item_played_at = time.monotonic() - 20
    serial = backend._play_serial
    backend._exec.submit("t", lambda:
                         backend._timed_hold(serial))
    backend._exec.wait_idle()
    assert backend._player.paused is None
    assert backend._holding is False
    tm = backend._end_hold_timer
    assert tm is not None                   # bounded re-probe queued
    tm.cancel()


def test_timed_hold_stale_serial_never_pauses(monkeypatch, tmp_path):
    """A hold timer from a superseded generation must be inert — the
    new item's playback is not its pause target."""
    backend, tracker = _libvlc_backend(monkeypatch, display_cfg=SEAM_CFG)
    clip = tmp_path / "a.mp4"; clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")
    tracker.status = "active"
    tracker.duration_ms = 2000
    backend._exec.submit("t", lambda:
                         backend._timed_hold(backend._play_serial + 9))
    backend._exec.wait_idle()
    assert backend._player.paused is None
    assert backend._holding is False


def test_schedule_end_hold_skips_loop_internal_early(
        monkeypatch, tmp_path):
    """The clock arm inherits the position path's exclusions: loops
    (no EOF) and internal frames (system surfaces) never schedule."""
    backend, tracker = _libvlc_backend(monkeypatch, display_cfg=SEAM_CFG)
    clip = tmp_path / "a.mp4"; clip.write_bytes(b"\x00")
    _play(backend, clip, loop=True, media_type="video")
    tracker.status = "active"
    tracker.loop = True
    tracker.duration_ms = 2000
    backend._item_played_at = time.monotonic() - 1.8
    backend._schedule_end_hold()
    assert backend._end_hold_timer is None
    tracker.loop = False
    tracker.internal = True
    backend._schedule_end_hold()
    assert backend._end_hold_timer is None


def test_play_and_stop_cancel_end_hold_timer(monkeypatch, tmp_path):
    backend, tracker = _libvlc_backend(monkeypatch, display_cfg=SEAM_CFG)
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    a.write_bytes(b"\x00"); b.write_bytes(b"\x00")
    _play(backend, a, media_type="video")
    tracker.status = "active"
    tracker.duration_ms = 20000
    backend._item_played_at = time.monotonic()
    backend._schedule_end_hold()
    assert backend._end_hold_timer is not None
    _play(backend, b, media_type="video")   # supersede — timer dies
    assert backend._end_hold_timer is None
    tracker.duration_ms = 20000
    backend._item_played_at = time.monotonic()
    backend._schedule_end_hold()
    assert backend._end_hold_timer is not None
    backend.stop()
    backend._exec.wait_idle()
    assert backend._end_hold_timer is None


def test_paused_event_doesnt_clobber_completed_during_hold(
        monkeypatch, tmp_path):
    """Our own hold-pause fires a 'paused' event — it must not flip the
    tracker back to paused."""
    backend, tracker = _libvlc_backend(monkeypatch, display_cfg=SEAM_CFG)
    ET = _evt_types(backend)
    clip = tmp_path / "a.mp4"; clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")
    tracker.status = "active"
    tracker.duration_ms = 10000
    tracker.position_ms = 9700
    backend._maybe_hold()
    backend._exec.wait_idle()
    backend._player.em.fire(ET.MediaPlayerPaused)
    assert tracker.status == "completed"


def test_stop_covers_transitioning_list(monkeypatch, tmp_path):
    backend, _ = _libvlc_backend(monkeypatch, display_cfg=SEAM_CFG)
    c1, c2 = tmp_path / "a.mp4", tmp_path / "b.mp4"
    c1.write_bytes(b"\x00"); c2.write_bytes(b"\x00")
    _play(backend, c1, media_type="video")
    _play(backend, c2, media_type="video")       # mid-advance
    backend.stop()
    backend._exec.wait_idle()
    assert backend._inst.mlps[-1].stopped
    assert backend._list is None


def test_engine_defers_black_during_hold(runtime_ctx):
    """end_black semantics preserved: while the backend holds the final
    frame, 'ended' defers the black surface; a new play cancels it via
    the generation counter; expiry restores black."""
    eng = runtime_ctx.media
    eng.tracker.internal = False
    eng._end_black = True
    eng.backend._holding = True              # simulate libvlc hold
    eng._on_event("ended", {"status": "completed"})
    assert eng._black_timer is not None     # black deferred, not immediate
    # new play arrives → generation bumps → deferred black no-ops
    called = []
    orig_black = eng.black
    eng.black = lambda _gen=None: called.append(True) or orig_black()
    eng.play("x.mp4", media_type="video")
    eng._deferred_black(eng._generation - 1)  # stale generation
    assert not called
    # timer expiry with matching generation → black restored
    eng._deferred_black(eng._generation)
    assert called == [True]


def test_vout_event_does_not_stop_player(monkeypatch, tmp_path):
    """The single vout survives its own 'vout' event mid-transition —
    under the list-advance mechanism nothing is ever released on an
    incoming frame (there is no outgoing window to retire)."""
    backend, _ = _libvlc_backend(monkeypatch)
    ET = _evt_types(backend)
    c1, c2 = tmp_path / "a.mp4", tmp_path / "b.mp4"
    c1.write_bytes(b"\x00"); c2.write_bytes(b"\x00")
    _play(backend, c1, media_type="video")
    _play(backend, c2, media_type="video")
    mp = backend._mp
    mp.em.fire(ET.MediaPlayerVout)
    backend._exec.wait_idle()
    assert mp.stopped is False


# ---------------------------------------------------------------------------
# v0.6.9 — request threads must never block on native libvlc calls
# ---------------------------------------------------------------------------

def test_tracker_position_never_calls_libvlc(monkeypatch, tmp_path):
    """A permanently blocked get_time()/get_length() (the physical
    v0.6.9 wedge — held input holding the native lock) must not touch
    the status path: tracker_position serves the event-cached values."""
    backend, tracker = _libvlc_backend(monkeypatch)
    clip = tmp_path / "a.mp4"; clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")

    def hang(*a):
        threading.Event().wait()            # blocks forever
    backend._mp.get_time = hang
    backend._mp.get_length = hang
    tracker.position_ms = 4200
    tracker.duration_ms = 10000
    t0 = time.time()
    pos, dur = backend.tracker_position()
    assert time.time() - t0 < 0.5
    assert (pos, dur) == (4200, 10000)


def test_status_polling_concurrent_with_handoffs(monkeypatch, tmp_path):
    """Rapid status polls during repeated in-list transitions — the
    failure shape that accumulated 49 wedged HTTP threads on the Pi."""
    backend, tracker = _libvlc_backend(monkeypatch, display_cfg=SEAM_CFG)
    clips = []
    for i in range(6):
        c = tmp_path / f"c{i}.mp4"; c.write_bytes(b"\x00"); clips.append(c)
    stop = threading.Event()
    errors = []

    def poll():
        while not stop.is_set():
            try:
                backend.tracker_position()
            except Exception as e:
                errors.append(e)

    threads = [threading.Thread(target=poll, daemon=True)
               for _ in range(8)]
    for t in threads:
        t.start()
    for c in clips:
        _play(backend, c, media_type="video")
    stop.set()
    for t in threads:
        t.join(timeout=2)
    assert not errors


def test_set_volume_no_native_calls(monkeypatch, tmp_path):
    """--no-audio players have no aout — set_volume stores the level
    for reporting but must issue NO per-player audio_set_volume (the
    predecoded source's mixer gain is the real volume path)."""
    backend, _ = _libvlc_backend(monkeypatch)
    clip = tmp_path / "a.mp4"; clip.write_bytes(b"\x00")
    _play(backend, clip, media_type="video")
    p = backend._player
    p.volume = None
    backend.set_volume(42)
    backend._exec.wait_idle()
    assert backend.volume == 42              # stored for reporting
    assert p.volume is None                  # nothing pushed to VLC


def test_seamless_off_disables_end_hold(monkeypatch, tmp_path):
    """display.seamless_transitions=False → the end-of-clip hold window
    is off (the operator escape hatch), but the single-vout advance is
    unconditional — it IS the commissioned transition mechanism."""
    backend, tracker = _libvlc_backend(
        monkeypatch, display_cfg={"seamless_transitions": False})
    c1, c2 = tmp_path / "a.mp4", tmp_path / "b.mp4"
    c1.write_bytes(b"\x00"); c2.write_bytes(b"\x00")
    _play(backend, c1, media_type="video")
    mp = backend._mp
    _play(backend, c2, media_type="video")
    assert backend._mp is mp               # still one vout — no teardown
    assert mp.stopped is False
    # but the end-hold is disabled
    tracker.status = "active"
    tracker.duration_ms = 10000
    tracker.position_ms = 9700
    backend._maybe_hold()
    backend._exec.wait_idle()
    assert mp.paused in (None, 0)
    assert backend._holding is False


# ---------------------------------------------------------------------------
# v0.6.10 — executor containment: blocked native calls must not wedge callers
# ---------------------------------------------------------------------------

def test_blocked_stop_contained_by_executor(monkeypatch, tmp_path):
    """The v0.6.9 physical wedge: a native stop() that never returns. The
    executor owns the call — callers (director/API threads) must return
    immediately, status stays cached-serving, and the watchdog reports
    the stall instead of piling up blocked threads."""
    backend, tracker = _libvlc_backend(
        monkeypatch, display_cfg=SEAM_CFG)
    backend._exec._stall_s = 0.4          # shrink the watchdog window
    stalls = []
    backend._on_event = (
        lambda n, s: stalls.append(n) if n == "executor_stall" else None)
    c1 = tmp_path / "a.mp4"; c1.write_bytes(b"\x00")
    _play(backend, c1, media_type="video")
    wedge = threading.Event()
    backend._mlp.stop = lambda: wedge.wait()  # native hang — never returns

    t0 = time.time()
    backend.stop()                          # control path stays responsive
    assert time.time() - t0 < 0.5
    # status surface is cached — never touches the wedged player
    t0 = time.time()
    backend.tracker_position()
    assert time.time() - t0 < 0.5
    # watchdog surfaces the stall honestly — the watchdog sleeps 1s per
    # tick; under suite load a tick can outrun a short deadline
    deadline = time.time() + 8
    while time.time() < deadline and "executor_stall" not in stalls:
        time.sleep(0.05)
    assert "executor_stall" in stalls
    assert backend.executor_state()["in_flight"] == "stop"
    wedge.set()


def test_blocked_set_media_list_contained_by_executor(monkeypatch,
                                                      tmp_path):
    """A wedged native list operation — play() itself must return fast,
    the queue bounds further commands, and control calls stay
    sub-second."""
    backend, _ = _libvlc_backend(monkeypatch)
    backend._exec._stall_s = 60             # no watchdog wait in this test
    clip = tmp_path / "a.mp4"; clip.write_bytes(b"\x00")
    wedge = threading.Event()
    backend._mlp.set_media_list = lambda m: wedge.wait()
    t0 = time.time()
    handle = backend.play(clip, media_type="video")
    assert time.time() - t0 < 0.5          # submission only — non-blocking
    t0 = time.time()
    backend.stop()
    backend.set_volume(50)
    backend.reapply_geometry()
    assert time.time() - t0 < 0.5          # all control paths bounded
    # the wedged play is in-flight (or about to be after the control-
    # priority stop jumps the queue) — poll for the executor to show it
    deadline = time.time() + 2
    while time.time() < deadline:
        st = backend.executor_state()
        if st["in_flight"] == "play" or (
                st["in_flight"] is None and st["queue_depth"] == 0):
            break
        time.sleep(0.02)
    wedge.set()
    backend._exec.wait_idle()
    assert backend._inst.mlps[-1].played is True  # completes after unwedge


def test_executor_queue_full_rejects_honestly(monkeypatch, tmp_path):
    """When the native path is wedged, submissions past the bound must
    fail fast — never accumulate blocked callers like v0.6.9's 49
    wedged HTTP threads."""
    backend, _ = _libvlc_backend(monkeypatch)
    backend._exec._stall_s = 60
    clip = tmp_path / "a.mp4"; clip.write_bytes(b"\x00")
    wedge = threading.Event()
    backend._mlp.set_media_list = lambda m: wedge.wait()
    backend._mlp.stop = lambda: wedge.wait()
    backend.play(clip, media_type="video")   # wedges the executor
    time.sleep(0.2)
    assert backend._exec._in_flight is not None
    rejected = False
    for _ in range(backend._exec._q.maxsize + 10):
        if not backend._exec.submit("flood", lambda: None):
            rejected = True
            break
    assert rejected                          # bounded queue rejects
    wedge.set()


# ---------------------------------------------------------------------------
# v0.6.11 — display config persistence: partial updates must not reset
# positioning/calibration; bake is the new-config default
# ---------------------------------------------------------------------------

def test_partial_display_config_preserves_calibration(runtime_ctx):
    """Toggling seamless_transitions (or any single key) must NOT reset
    positioning_mode, offsets, scaling, scale — the physical bake→filter
    revert. set_display_config merges over the stored config."""
    eng = runtime_ctx.media
    problems, _ = eng.set_display_config({
        "positioning_mode": "filter", "offset_x": 25, "offset_y": -150,
        "scaling_mode": "fill", "scale_percent": 110})
    assert not problems
    problems, applied = eng.set_display_config(
        {"seamless_transitions": True})
    assert not problems
    assert "seamless_transitions (next playback)" in applied["applied_now"]
    c = eng.display_cfg
    assert c["positioning_mode"] == "filter"
    assert c["offset_x"] == 25 and c["offset_y"] == -150
    assert c["scaling_mode"] == "fill" and c["scale_percent"] == 110
    assert c["seamless_transitions"] is True


def test_display_config_survives_restart(runtime_ctx):
    """Stored .display.json reload restores the user's positioning mode —
    upgrades/restarts never fall back to the default for a config that
    explicitly selected one."""
    eng = runtime_ctx.media
    eng.set_display_config({"positioning_mode": "filter", "offset_y": 77})
    runtime_ctx.save_display_config()
    # corrupt the live config, then reload from disk
    eng.display_cfg["positioning_mode"] = "bake"
    eng.display_cfg["offset_y"] = 0
    runtime_ctx._load_display_config()
    assert eng.display_cfg["positioning_mode"] == "filter"
    assert eng.display_cfg["offset_y"] == 77


def test_studio_partial_display_save_preserves_mode(client):
    """Studio POST /devices/api/<id>/display with ONLY a toggle (the
    seamless switch) must merge over stored config — not inject defaults
    (positioning_mode reverted bake→filter physically)."""
    r = client.get("/devices/api")
    sim = [d for d in r.get_json()["data"]["devices"]
           if d["mode"] == "simulated"][0]
    did = sim["id"]
    r = client.post(f"/devices/api/{did}/display", json={
        "positioning_mode": "bake", "offset_y": 150,
        "offset_x": -30, "apply": False})
    assert r.status_code == 200
    # partial save — only the seamless toggle
    r = client.post(f"/devices/api/{did}/display", json={
        "seamless_transitions": True, "apply": False})
    assert r.status_code == 200
    saved = r.get_json()["data"]["saved"]
    assert saved["positioning_mode"] == "bake"
    assert saved["offset_y"] == 150 and saved["offset_x"] == -30
    assert saved["seamless_transitions"] is True
    # and it persists in the DB, not just the response
    r = client.get(f"/devices/api/{did}/display")
    saved2 = r.get_json()["data"]["saved"]
    assert saved2["positioning_mode"] == "bake"
    assert saved2["offset_y"] == 150


def test_studio_saved_reflects_runtime_config(client):
    """After a successful push, Studio's saved copy mirrors what the
    runtime reports as configured — the page can't drift to stale
    values and push them back on the next save."""
    r = client.get("/devices/api")
    sim = [d for d in r.get_json()["data"]["devices"]
           if d["mode"] == "simulated"][0]
    did = sim["id"]
    r = client.post(f"/devices/api/{did}/display", json={
        "positioning_mode": "bake", "offset_x": 40, "apply": True})
    assert r.status_code == 200
    data = r.get_json()["data"]
    assert data["saved"]["positioning_mode"] == "bake"
    assert data["saved"]["offset_x"] == 40
    assert data["runtime"]["configured"]["positioning_mode"] == "bake"


def test_prebake_warms_canvas_cache(monkeypatch, tmp_path):
    """prebake_canvases renders each deployed asset's baked canvas under
    the current geometry — first-play transcode happens at deploy time.
    Pure ffmpeg path; no libvlc, safe alongside playback."""
    monkeypatch.setitem(sys.modules, "vlc", _fake_vlc_module())
    from runtime.media_engine import MediaEngine
    from runtime.config import Config as RuntimeConfig

    def _run(args, **kw):     # run_bake_sync uses subprocess.run
        open(args[-1], "wb").write(b"baked")
        return types.SimpleNamespace(returncode=0, stderr="")
    monkeypatch.setattr("runtime.media_engine.subprocess.run", _run)

    cfg = RuntimeConfig({
        "device_id": "t", "api_token": "t",
        "media_dir": str(tmp_path / "m"),
        "log_file": str(tmp_path / "l" / "r.log"),
        "player": "libvlc", "state_timeouts": {},
        "display": {"resolution": "600x1024",
                    "positioning_mode": "bake", "offset_y": 100},
    })
    eng = MediaEngine(cfg)
    clip = tmp_path / "m" / "santa.mp4"
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(b"\x00")
    res = eng.prebake_canvases([{
        "path": clip, "asset_id": "santa",
        "meta": {"width": 720, "height": 1280}}])
    assert res["started"] and res["total"] == 1
    for _ in range(200):
        if not eng._prebake["running"]:
            break
        time.sleep(0.02)
    assert eng._prebake["done"] == 1 and eng._prebake["failed"] == 0
    assert list((tmp_path / "m" / ".canvas").glob("*.mp4"))
    # a second run sees the cache — nothing left to bake
    res2 = eng.prebake_canvases([{
        "path": clip, "asset_id": "santa",
        "meta": {"width": 720, "height": 1280}}])
    assert res2["total"] == 0 and res2["skipped"] == 1


def test_prebake_noop_in_filter_mode(runtime_ctx):
    """prebake is honest when bake isn't configured — filter mode has no
    canvas cache to warm."""
    runtime_ctx.media.set_display_config({"positioning_mode": "filter"})
    res = runtime_ctx.media.prebake_canvases([{"path": "x.mp4"}])
    assert res["started"] is False


# --------------------------------------------------------------------------
# ONP transition defects — stale terminal events from the outgoing media,
# boot player warm-up, and vout-grace swap commits.
#
# (1) Farewell skip: legacy (non-seamless) plays reuse slot 0 and queue the
# old player's stop() immediately before _exec_play — the dying player's
# Stopped lands AFTER play() marked the tracker STARTING. Pre-fix it wrote
# PB_STOPPED, which adapter-tracked cue completion reads as done: the scene
# advanced and recovery's media.black killed the launch mid-arm.
# (2) Cold-run flash: content players never decoded at boot (the underlay
# serves black on its own instance) — the first transition paid full
# codec/vout-init cost inside the handoff window, and swap commit fired on
# 'playing' before the incoming frame actually mapped.
# --------------------------------------------------------------------------

from shared import constants as C  # noqa: E402

EVT = types.SimpleNamespace(PLAYING=1, PAUSED=2, STOPPED=3, ENDED=4,
                            ERROR=5, LENGTH=6, TIME=7, VOUT=8)


def _fire(backend, et):
    backend._mp.em.fire(et)


def _clip(tmp_path, name):
    p = tmp_path / name
    p.write_bytes(b"\x00")
    return p


def test_stale_stop_does_not_clobber_arming_play(monkeypatch, tmp_path):
    """The outgoing clip's dying Stopped lands after the next play()
    armed the tracker — it must not mark the incoming clip stopped
    (adapter cue completion reads STOPPED as done → scene skips)."""
    backend, tracker = _libvlc_backend(monkeypatch)
    _play(backend, _clip(tmp_path, "a.mp4"), media_type="video")
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    # Model A's real end: player + sequence observably Ended.
    backend._mp.state = "ended"
    backend._inst.mlps[-1].state = "ended"
    _fire(backend, EVT.ENDED)
    assert _wait(lambda: tracker.status == C.PB_COMPLETED)
    backend.play(_clip(tmp_path, "b.mp4"), media_type="video")
    assert tracker.status == C.PB_STARTING
    _fire(backend, EVT.STOPPED)        # outgoing media's dying event —
                                       # verify sees the sequence Playing
    backend._exec.wait_idle()
    time.sleep(0.2)
    assert tracker.status == C.PB_STARTING
    _fire(backend, EVT.PLAYING)        # the incoming clip's real events
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    backend._mp.state = "ended"
    backend._inst.mlps[-1].state = "ended"
    _fire(backend, EVT.ENDED)
    assert _wait(lambda: tracker.status == C.PB_COMPLETED)


def test_stale_ended_does_not_complete_arming_play(monkeypatch, tmp_path):
    backend, tracker = _libvlc_backend(monkeypatch)
    _play(backend, _clip(tmp_path, "a.mp4"), media_type="video")
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    backend.play(_clip(tmp_path, "b.mp4"), media_type="video")
    assert tracker.status == C.PB_STARTING
    _fire(backend, EVT.ENDED)          # stale 'ended' — the player is
                                       # observably Playing the new item
    backend._exec.wait_idle()
    time.sleep(0.2)
    assert tracker.status == C.PB_STARTING


def test_legit_stop_and_pause_still_apply(monkeypatch, tmp_path):
    backend, tracker = _libvlc_backend(monkeypatch)
    _play(backend, _clip(tmp_path, "a.mp4"), media_type="video")
    _fire(backend, EVT.STOPPED)      # supersession residue — verify sees
                                     # the sequence observably Playing
    backend._exec.wait_idle()
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    backend._mp.set_pause(1)         # the real pause op — state + event
    assert _wait(lambda: tracker.status == C.PB_PAUSED)
    backend._mp.state = "stopped"    # model the player's own stop
    backend._inst.mlps[-1].state = "stopped"
    _fire(backend, EVT.STOPPED)
    assert _wait(lambda: tracker.status == C.PB_STOPPED)


def test_boot_warmup_decodes_player_without_tracker(
        monkeypatch, tmp_path):
    backend, tracker = _libvlc_backend(monkeypatch)
    backend._exec.wait_idle()              # init → the one list player
    assert backend._mp is not None
    backend.warm_players(str(tmp_path / "black.png"))
    backend._exec.wait_idle()
    assert backend._warming is True
    mp = backend._mp
    assert mp.played and mp.media is not None
    assert "image-duration=-1" in mp.media.options
    _fire(backend, EVT.VOUT)               # first mapped frame → stop
    backend._exec.wait_idle()
    assert mp.stopped
    # warm cycles never touch the tracker or emit lifecycle events
    assert tracker.status is None
    _fire(backend, EVT.STOPPED)
    assert backend._warming is False


def test_warm_stop_cannot_kill_rearmed_player(monkeypatch, tmp_path):
    """A warm_stop queued just as a real play re-arms the player must
    no-op — stopping there would kill live playback."""
    backend, _ = _libvlc_backend(
        monkeypatch, display_cfg={"seamless_transitions": True})
    backend.warm_players(str(tmp_path / "black.png"))
    backend._exec.wait_idle()
    backend.play(_clip(tmp_path, "a.mp4"), media_type="video")
    backend._exec.wait_idle()              # exec_play armed real media
    backend._warm_stop()                   # stale warm-stop — must no-op
    backend._exec.wait_idle()
    assert not backend._mp.stopped


def test_advance_keeps_one_vout(monkeypatch, tmp_path):
    """The committed architecture: a transition never instantiates a
    second player and never stops the live one — the item change is an
    in-list advance; NextItemSet drives the index for the TransSeq."""
    backend, _ = _libvlc_backend(
        monkeypatch, display_cfg={"seamless_transitions": True})
    _play(backend, _clip(tmp_path, "a.mp4"), media_type="video")
    _fire(backend, EVT.PLAYING)
    mp = backend._mp
    backend.play(_clip(tmp_path, "b.mp4"), media_type="video")
    backend._exec.wait_idle()
    assert backend._mp is mp and not mp.stopped
    mlp = backend._inst.mlps[-1]
    assert mlp.item == 1
    assert backend.item_index() == 1
    # and the incoming clip's own events now drive the tracker
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: backend._tracker.status == "active")


def test_mid_list_item_end_is_not_completion(monkeypatch, tmp_path):
    """A queued item ending is an in-vout advance, NOT a completed
    play — playback_completed must fire only for the LAST item."""
    backend, tracker = _libvlc_backend(
        monkeypatch, display_cfg={"seamless_transitions": True})
    clips = [_clip(tmp_path, n) for n in ("a.mp4", "b.mp4")]
    specs = [{"path": str(c), "options": []} for c in clips]
    backend.play_list(specs)
    backend._exec.wait_idle()
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    backend._mp.state = "ended"            # item A's real EOF
    _fire(backend, EVT.ENDED)
    backend._exec.wait_idle()              # verified: Ended but NOT the
    time.sleep(0.2)                        # last item → not completion
    assert tracker.status == "active"
    # libvlc auto-advances the list → NextItemSet, then B's events
    backend._inst.mlps[-1].next()
    backend._exec.wait_idle()
    _fire(backend, EVT.PLAYING)            # item B playing
    backend._mp.state = "ended"
    backend._inst.mlps[-1].state = "ended"  # sequence finished
    _fire(backend, EVT.ENDED)              # LAST item → completion
    assert _wait(lambda: tracker.status == C.PB_COMPLETED)


# --------------------------------------------------------------------------
# Gate B1 regression — the production silence (commit c6319c7 on Pi 5):
# every play() after the dormant surface advances inside the ONE vout via
# mlp.next(); libVLC emits MediaListPlayerNextItemSet for it AND the
# superseded item's 'stopped' can lag the new item's 'playing'. The
# production journal showed `src#N END frames=25 underruns=0` — the armed
# source cancelled ~300 ms in. Root causes fixed: promote_next demoted
# the live inst on any next_item (even with no queued attach), and a
# superseded item's late terminal event reached _av_release once the
# tracker left the STARTING window.
# --------------------------------------------------------------------------

def _gate_b1_stack(monkeypatch, tmp_path):
    """MediaEngine (real LibVlcBackend on the stub vlc) + real
    AudioEngine/MixerAudioBackend (NullOutput) + real AvLink wired via
    attach_audio — the production playback path minus native VLC/ALSA."""
    from runtime.media_engine import MediaEngine
    from runtime.config import Config as RuntimeConfig
    from runtime.audio_engine import AudioEngine, MixerAudioBackend
    from runtime import audio_mixer as M

    monkeypatch.setitem(sys.modules, "vlc", _fake_vlc_module())
    cfg = RuntimeConfig({
        "device_id": "t", "api_token": "t",
        "media_dir": str(tmp_path / "m"),
        "log_file": str(tmp_path / "l" / "r.log"),
        "player": "libvlc", "state_timeouts": {},
        "display": {"resolution": "600x1024",
                    "persistent_underlay": False},
        "audio": {"av_sync_ms": 0},
    })
    eng = MediaEngine(cfg)
    aeng = AudioEngine(MixerAudioBackend(
        output_factory=lambda d: M.NullOutput()), auto_thread=False)
    eng.attach_audio(aeng)
    # ffprobe is absent on this box — the attach probes are stubbed to
    # what the Pi reports for an audible asset.
    monkeypatch.setattr(M, "audio_stream_present", lambda p: True)
    monkeypatch.setattr(M, "audio_start_offset", lambda p: 0.0)
    monkeypatch.setattr(M, "audio_duration_frames", lambda p: 75)
    return eng, aeng


def _gate_b1_wav(path, dur_s=1.5, hz=330):
    """Real 48k stereo s16 WAV — MixSource decodes it natively."""
    import wave
    import struct
    import math
    from runtime import audio_mixer as M
    w = wave.open(str(path), "wb")
    w.setframerate(M.RATE)
    w.setsampwidth(M.SW)
    w.setnchannels(M.CH)
    w.writeframes(b"".join(
        struct.pack("<hh",
                    int(4000 * math.sin(2 * math.pi * hz * i / M.RATE)),
                    int(4000 * math.sin(2 * math.pi * hz * i / M.RATE)))
        for i in range(int(M.RATE * dur_s))))
    w.close()
    return str(path)


def _wait(pred, timeout=5.0, tick=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(tick)
    return False


def _played_for(backend, seconds):
    """Honest elapsed-time simulation: backdate the live item's 'playing'
    stamp so injected position events respect the position-ownership
    bound (a real position can never exceed start + elapsed + slack)."""
    backend._item_played_at = time.monotonic() - seconds


def test_live_advance_does_not_orphan_or_kill_attach(
        monkeypatch, tmp_path):
    """B plays after A inside the one vout: NextItemSet must not demote
    B's attach, A's delayed 'stopped' must not release it, and the full
    expected PCM must be delivered — nonzero output for an audible
    fixture, 'eof' end reason, nothing discarded."""
    eng, aeng = _gate_b1_stack(monkeypatch, tmp_path)
    pa = _gate_b1_wav(tmp_path / "a.wav", dur_s=0.5)
    pb = _gate_b1_wav(tmp_path / "b.wav", dur_s=1.5)
    mp = eng.backend._inst.player.em          # fake player event mgr

    # Clip A attaches + arms normally.
    eng.play(pa, media_type="video")
    eng.backend._exec.wait_idle()
    mp.fire(1)                                 # MediaPlayerPlaying
    assert _wait(lambda: eng._av.armed)

    # Clip B supersedes: live advance via mlp.next() — the fake emits
    # NextItemSet inside next(), then we deliver 'playing' and A's
    # lagging 'stopped' exactly as libVLC did on the Pi.
    eng.play(pb, media_type="video")
    eng.backend._exec.wait_idle()
    assert eng.backend._item_pos == 1          # advanced in-list
    b_src = eng._av.src
    b_inst = eng._av.inst
    mp.fire(1)                                 # B 'playing'
    assert _wait(lambda: eng._av.armed)
    mp.fire(3)                                 # A's delayed 'stopped'
    time.sleep(0.3)
    assert eng._av.inst is b_inst              # not released
    assert eng._av.src is b_src and b_src.armed is True
    assert b_inst.id in aeng._instances
    assert eng.tracker.status == "active"

    # Deliver the whole clip at real cadence — wait for the mixer
    # loop's own pop so end_reason is settled.
    assert _wait(lambda: b_src.state == "finished", timeout=8)
    aeng.pump()
    assert aeng.backend.is_done(b_inst) is True
    row = next((s for s in aeng.backend.mixer.history
                if s.id == b_src.id), b_src)
    assert row.end_reason == "eof"
    assert row.discarded == 0
    assert abs(row.frames - 75) <= 2
    assert row.nz > 0
    aeng.shutdown()


def test_carryover_time_cannot_trigger_end_hold(
        monkeypatch, tmp_path):
    """libvlc's first TimeChanged for a new item carries the OUTGOING
    item's position — feeding it to _maybe_hold made the hold (pause +
    synthesized 'ended') fire on a healthy mid-play clip. The first
    post-change position is carryover: dropped. 'length' is handled
    separately — validated against the container's probed duration (the
    file is the identity), never blind-dropped."""
    eng, aeng = _gate_b1_stack(monkeypatch, tmp_path)
    pa = _gate_b1_wav(tmp_path / "a.wav", dur_s=0.5)
    pb = _gate_b1_wav(tmp_path / "b.wav", dur_s=10.0)
    mp = eng.backend._inst.player.em
    eng.play(pa, media_type="video")
    eng.backend._exec.wait_idle()
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    eng.play(pb, media_type="video")
    eng.backend._exec.wait_idle()
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    # A's values carried into B's first events — dropped, never fed to
    # the end-hold heuristic (A ended at 480/500ms — inside the window).
    mp.fire(6, 500)
    mp.fire(7, 480)
    time.sleep(0.3)
    assert not eng.backend._holding, \
        "stale carryover position triggered an end-hold on the new item"
    assert eng.backend._mp.paused in (None, 0)
    assert eng.tracker.status == "active"
    # B's own first real values land on the SECOND event of each kind.
    mp.fire(6, 10000)
    mp.fire(7, 30)
    assert _wait(lambda: eng.tracker.duration_ms == 10000
                 and eng.tracker.position_ms == 30)


def test_superseded_end_hold_cannot_kill_next_item(
        monkeypatch, tmp_path):
    """_maybe_hold's executor-side pause + COMPLETED + synthesized
    'ended' are item-owned: a play() issued after the hold was queued
    must leave the hold dead — no pause on the new item, no COMPLETED
    clobber, no queued 'ended' reaching the fresh AV attach."""
    eng, aeng = _gate_b1_stack(monkeypatch, tmp_path)
    eng.backend._display_cfg["seamless_transitions"] = True
    pa = _gate_b1_wav(tmp_path / "a.wav", dur_s=8.0)
    pb = _gate_b1_wav(tmp_path / "b.wav", dur_s=1.0)
    mp = eng.backend._inst.player.em
    eng.play(pa, media_type="video")
    eng.backend._exec.wait_idle()
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    # first pair = carryover (dropped); second lands A at 7700/8000 —
    # inside the end-hold window → the hold gets queued on the executor.
    _played_for(eng.backend, 8.0)      # A has honestly played 8s
    mp.fire(6, 8000); mp.fire(7, 7700)
    mp.fire(6, 8000); mp.fire(7, 7700)
    assert _wait(lambda: eng.backend._holding)
    # Supersede before the executor runs the queued hold.
    eng.play(pb, media_type="video")
    eng.backend._exec.wait_idle()
    assert eng.backend._mp.paused in (None, 0), \
        "queued end-hold paused the NEW item's player"
    assert eng.tracker.status != "completed"
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    b_inst = eng._av.inst
    time.sleep(0.3)
    assert eng._av.inst is b_inst, \
        "superseded generation's synthesized 'ended' released the " \
        "fresh attach"
    assert eng.tracker.status == "active"


def test_queued_synth_ended_dies_with_its_generation(
        monkeypatch, tmp_path):
    """The sibling order: the hold's _do EXECUTES under its own
    generation (legit pause + COMPLETED for A) — but its synthesized
    'ended' drains only after B's play() bumped the serial, so the
    tagged event is dropped instead of releasing B's attach."""
    eng, aeng = _gate_b1_stack(monkeypatch, tmp_path)
    eng.backend._display_cfg["seamless_transitions"] = True
    pa = _gate_b1_wav(tmp_path / "a.wav", dur_s=8.0)
    pb = _gate_b1_wav(tmp_path / "b.wav", dur_s=1.0)
    mp = eng.backend._inst.player.em
    eng.play(pa, media_type="video")
    eng.backend._exec.wait_idle()
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    _played_for(eng.backend, 8.0)      # A has honestly played 8s
    mp.fire(6, 8000); mp.fire(7, 7700)
    mp.fire(6, 8000); mp.fire(7, 7700)
    assert _wait(lambda: eng.backend._holding)
    eng.backend._exec.wait_idle()          # _do runs under A's serial
    assert eng.backend._mp.paused == 1     # A's hold legitimately held
    assert eng.tracker.status == "completed"
    eng.play(pb, media_type="video")       # serial bumps — tagged
    eng.backend._exec.wait_idle()          # 'ended' must now be dead
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    b_inst = eng._av.inst
    time.sleep(0.4)                        # drain window for the tag
    assert eng._av.inst is b_inst
    assert eng.tracker.status == "active"


def test_four_consecutive_clips_survive_reordered_terminal_events(
        monkeypatch, tmp_path):
    """4 sequential plays through the production advance path: each
    clip's own events drive its lifecycle; a superseded item's lagging
    'stopped' never kills the fresh attach; serials advance
    monotonically; the last clip delivers its full PCM."""
    eng, aeng = _gate_b1_stack(monkeypatch, tmp_path)
    mp = eng.backend._inst.player.em
    paths = [_gate_b1_wav(tmp_path / f"c{i}.wav", dur_s=0.5)
             for i in range(4)]
    serials = []
    for i, p in enumerate(paths):
        eng.play(p, media_type="video")
        eng.backend._exec.wait_idle()
        serials.append(eng.backend._play_serial)
        mp.fire(1)                            # clip i's 'playing'
        assert _wait(lambda: eng._av.armed), f"clip {i} never armed"
        inst = eng._av.inst
        if i:
            mp.fire(3)                        # previous item's lagging
            time.sleep(0.15)                  # 'stopped' must not kill
            assert eng._av.inst is inst, f"clip {i} attach released"
            assert eng.tracker.status == "active"
    assert serials == sorted(serials) and len(set(serials)) == 4
    # The last clip's full PCM reaches the mixer with clean accounting.
    src = eng._av.src
    assert _wait(lambda: src.state == "finished"), "source never ended"
    assert src.end_reason == "eof"
    assert src.discarded == 0
    assert abs(src.frames - 25) <= 2           # 0.5 s clip ≈ 25 frames
    assert src.nz > 0


def test_operator_stop_holds_through_terminal_flood(
        monkeypatch, tmp_path):
    """Operator stop mid-advance: status is written synchronously and a
    subsequent flood of superseded terminal events must not resurrect
    playback or the AV attach."""
    eng, aeng = _gate_b1_stack(monkeypatch, tmp_path)
    mp = eng.backend._inst.player.em
    pa = _gate_b1_wav(tmp_path / "a.wav", dur_s=1.0)
    pb = _gate_b1_wav(tmp_path / "b.wav", dur_s=1.0)
    eng.play(pa, media_type="video")
    eng.backend._exec.wait_idle()
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    eng.play(pb, media_type="video")
    eng.backend._exec.wait_idle()
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    eng.stop()                                # operator stop mid-play
    eng.backend._exec.wait_idle()
    assert eng.tracker.status == "stopped"
    mp.fire(3); mp.fire(4)                    # superseded terminal flood
    time.sleep(0.3)
    assert eng.tracker.status in ("stopped", "completed")
    assert eng._av.inst is None               # attach stays released


# ---------------------------------------------------------------------------
# Visual continuity — a lifecycle-owned clip's completion never implies
# dormancy: the held final frame persists until the owner's next media maps
# (the PoC C contract); only dormancy/stop/failure black the surface.
# ---------------------------------------------------------------------------

def test_probed_duration_hint_seeds_hold_without_length_event(
        monkeypatch, tmp_path):
    """libvlc may emit LengthChanged once (or never) — the container
    probe seeds duration at exec, so the end-hold arms on REAL positions
    regardless of event timing."""
    from runtime import audio_mixer as M
    eng, aeng = _gate_b1_stack(monkeypatch, tmp_path)
    eng.backend._display_cfg["seamless_transitions"] = True
    monkeypatch.setattr(M, "cached_media_duration_ms", lambda p: 8000)
    pa = _gate_b1_wav(tmp_path / "a.wav", dur_s=8.0)
    mp = eng.backend._inst.player.em
    eng.play(pa, media_type="video")
    eng.backend._exec.wait_idle()
    assert eng.tracker.duration_ms == 8000   # probe-seeded at exec —
                                             # no 'length' event needed
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    _played_for(eng.backend, 8.0)      # A has honestly played 8s
    mp.fire(7, 400)      # first TimeChanged — carryover, dropped
    mp.fire(7, 7700)     # real position inside the hold window
    assert _wait(lambda: eng.backend._holding), \
        "end-hold did not arm on the probe-seeded duration"
    assert eng.backend._mp.paused == 1


def test_stale_length_rejected_against_probe_hint(
        monkeypatch, tmp_path):
    """A LengthChanged deviating from the container's probed duration is
    superseded-item carryover — the file itself is the identity. A
    matching event confirms and refines."""
    from runtime import audio_mixer as M
    eng, aeng = _gate_b1_stack(monkeypatch, tmp_path)
    monkeypatch.setattr(M, "cached_media_duration_ms", lambda p: 8000)
    pa = _gate_b1_wav(tmp_path / "a.wav", dur_s=8.0)
    mp = eng.backend._inst.player.em
    eng.play(pa, media_type="video")
    eng.backend._exec.wait_idle()
    mp.fire(6, 500)      # stale carryover length — rejected by hint
    assert eng.tracker.duration_ms == 8000
    mp.fire(6, 8030)     # this item's real length — confirms
    assert _wait(lambda: eng.tracker.duration_ms == 8030)


def test_internal_play_end_never_blacks_surface(
        monkeypatch, tmp_path):
    """end_black=False (director/sequence-owned) — an ended clip keeps
    its held final frame: no black(), no deferred-black timer. The
    owner's next play advances over the frame in the same vout."""
    eng, aeng = _gate_b1_stack(monkeypatch, tmp_path)
    eng.backend._display_cfg["seamless_transitions"] = True
    calls = []
    monkeypatch.setattr(eng, "black", lambda *a, **k: calls.append(1))
    pa = _gate_b1_wav(tmp_path / "a.wav", dur_s=8.0)
    mp = eng.backend._inst.player.em
    eng.play(pa, media_type="video", end_black=False)
    eng.backend._exec.wait_idle()
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    _played_for(eng.backend, 8.0)      # A has honestly played 8s
    mp.fire(6, 8000); mp.fire(7, 400)
    mp.fire(6, 8000); mp.fire(7, 7700)
    assert _wait(lambda: eng.backend._holding)
    assert _wait(lambda: eng.tracker.status == "completed")
    mp.fire(8)           # real EndReached draining too
    time.sleep(0.3)
    assert not calls, "lifecycle-owned clip end spawned a black surface"
    assert eng._black_timer is None


def test_manual_play_end_still_blacks(runtime_ctx):
    """Contract preserved: an EXTERNAL/manual play still returns the
    surface to black when its clip ends (non-held path)."""
    ctx = runtime_ctx
    eng = ctx.media
    calls = []
    eng.black = lambda *a, **k: calls.append(1)
    eng.play("manual.mp4", end_black=True)
    eng._on_event("ended", eng.tracker.snapshot())
    time.sleep(0.15)
    assert calls, "manual clip end did not return to the black surface"


def test_play_media_internal_owns_visual_transition(
        runtime_ctx, monkeypatch, tmp_path):
    """Director-owned plays (internal=True) pass end_black=False — the
    experience holds the outgoing frame until the incoming media maps.
    Manual plays keep end_black=True."""
    ctx = runtime_ctx
    seen = []
    orig = ctx.media.play
    monkeypatch.setattr(
        ctx.media, "play",
        lambda *a, **k: (seen.append(k), orig(*a, **k))[1])
    f = tmp_path / "v.mp4"; f.write_bytes(b"\x00")
    ctx.play_media(str(f), internal=True)
    assert seen[-1]["end_black"] is False
    ctx.play_media(str(f))
    assert seen[-1]["end_black"] is True


def test_play_category_internal_owns_visual_transition(
        runtime_ctx, monkeypatch):
    """Category cues issued by the director get the same contract —
    internal=True propagates to the clip's end_black."""
    ctx = runtime_ctx
    import io
    ctx.assets.store(io.BytesIO(b"\x00fake"), "awake1", "awake.mp4",
                     meta={"category": "awakening",
                           "character_id": "santa",
                           "duration_ms": 60000})
    ctx.active_character = "santa"
    seen = []
    orig = ctx.media.play
    monkeypatch.setattr(
        ctx.media, "play",
        lambda *a, **k: (seen.append(k), orig(*a, **k))[1])
    ctx.play_category("awakening", character_id="santa", internal=True)
    assert seen[-1]["end_black"] is False
    ctx.play_category("awakening", character_id="santa")
    assert seen[-1]["end_black"] is True


def test_scene_transition_keeps_held_frame_until_next_maps(
        monkeypatch, tmp_path):
    """The full contract end-to-end: clip A ends holding its final
    frame; B's play (end_black=False, director-owned) early-arms via
    attach_next and advances INSIDE the vout — no black() anywhere in
    the seam, and B's source delivers fully."""
    eng, aeng = _gate_b1_stack(monkeypatch, tmp_path)
    eng.backend._display_cfg["seamless_transitions"] = True
    calls = []
    monkeypatch.setattr(eng, "black", lambda *a, **k: calls.append(1))
    pa = _gate_b1_wav(tmp_path / "a.wav", dur_s=8.0)
    pb = _gate_b1_wav(tmp_path / "b.wav", dur_s=1.5)
    mp = eng.backend._inst.player.em
    eng.play(pa, media_type="video", end_black=False)
    eng.backend._exec.wait_idle()
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    # A reaches its end-hold and completes — frame stays.
    _played_for(eng.backend, 8.0)      # A has honestly played 8s
    mp.fire(6, 8000); mp.fire(7, 400)
    mp.fire(6, 8000); mp.fire(7, 7700)
    assert _wait(lambda: eng.backend._holding)
    assert _wait(lambda: eng.tracker.status == "completed")
    mp.fire(8)
    time.sleep(0.3)
    assert not calls                       # no black at the seam
    # Director issues B — held-follow path: early-arm + in-vout advance.
    eng.play(pb, media_type="video", end_black=False)
    eng.backend._exec.wait_idle()
    assert eng.backend._mp.paused in (None, 0)   # hold released for B
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    assert eng.tracker.status == "active"
    b_src = eng._av.src
    # B's source delivers completely — the seam didn't truncate audio.
    # Real-mixer decode at a 20 ms frame cadence needs generous headroom
    # inside the full suite (loaded CI stalls starve the mixer thread).
    assert _wait(lambda: b_src.state == "finished", timeout=20)
    row = next((s for s in aeng.backend.mixer.history
                if s.id == b_src.id), b_src)
    assert row.end_reason == "eof"
    assert row.discarded == 0
    assert abs(row.frames - 75) <= 2
    assert row.nz > 0
    assert not calls                       # never black between scenes
    assert not eng.backend._mlp.stopped    # one vout — never torn down
    aeng.shutdown()


def test_outgoing_positions_cannot_hold_next_item(
        monkeypatch, tmp_path):
    """The Scene-2 kill on 176ea5b: A holds + completes; B plays
    (director-owned). libvlc then emits MULTIPLE stale TimeChanged
    events carrying A's held tail position (~7491ms of A's ~7920ms
    clip) AFTER B's 'playing'. B is ~250ms in — 7491 is physically
    impossible for it — so every stale position is dropped by the
    ownership bound and _maybe_hold never arms on B. The first-'time'
    carryover drop only ever consumed ONE event; the impossibility
    bound owns the rest — no event-count guessing."""
    from runtime import audio_mixer as M
    eng, aeng = _gate_b1_stack(monkeypatch, tmp_path)
    eng.backend._display_cfg["seamless_transitions"] = True
    calls = []
    monkeypatch.setattr(eng, "black", lambda *a, **k: calls.append(1))
    monkeypatch.setattr(M, "cached_media_duration_ms", lambda p: 7920)
    pa = _gate_b1_wav(tmp_path / "a.wav", dur_s=8.0)
    pb = _gate_b1_wav(tmp_path / "b.wav", dur_s=1.5)
    mp = eng.backend._inst.player.em
    eng.play(pa, media_type="video", end_black=False)
    eng.backend._exec.wait_idle()
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    # A honestly plays to its tail — hold + completion are legitimate.
    _played_for(eng.backend, 8.0)
    mp.fire(7, 100)       # first 'time' — the carryover drop
    mp.fire(7, 7491)      # A's real tail position → legit end-hold
    assert _wait(lambda: eng.backend._holding)
    assert _wait(lambda: eng.tracker.status == "completed")
    # Director issues B — held-follow early-arm + in-vout advance.
    eng.play(pb, media_type="video", end_black=False)
    eng.backend._exec.wait_idle()
    mp.fire(1)                            # B's 'playing' — clock resets
    assert _wait(lambda: eng._av.armed)
    b_src = eng._av.src
    # Outgoing-item clock residue: A's tail position keeps arriving
    # after B's 'playing' — the single first-'time' drop cannot cover
    # repeated residue; the impossibility bound drops every one.
    mp.fire(7, 7491); mp.fire(7, 7491); mp.fire(7, 7500)
    time.sleep(0.4)
    assert not eng.backend._holding, \
        "outgoing-item position residue armed an end-hold on B"
    # a legitimate comp-hold resumes via a queued executor op — under
    # load the resume lands after the sleep; a residue-driven end-hold
    # pause never clears. Wait past the comp window for cleared.
    assert _wait(lambda: eng.backend._mp.paused in (None, 0), 4.0), \
        "stale residue paused B's player"
    assert eng.tracker.status == "active"
    assert eng.tracker.position_ms is None    # residue never landed
    assert eng._av.src is b_src               # attach survived
    # B's real positions land and drive the lifecycle normally.
    mp.fire(7, 30); mp.fire(7, 250)
    assert _wait(lambda: eng.tracker.position_ms == 250)
    assert not calls
    aeng.shutdown()


def test_position_bound_respects_item_start_offset(
        monkeypatch, tmp_path):
    """start_ms plumbs into the ownership bound: an item seeked to
    5s legitimately reports positions near 5000+elapsed — the bound
    must not reject them as stale."""
    eng, aeng = _gate_b1_stack(monkeypatch, tmp_path)
    eng.backend._display_cfg["seamless_transitions"] = True
    pa = _gate_b1_wav(tmp_path / "a.wav", dur_s=8.0)
    mp = eng.backend._inst.player.em
    eng.backend.play(pa, media_type="video", start_ms=5000)
    eng.backend._exec.wait_idle()
    assert eng.backend._item_start_ms == 5000
    mp.fire(1)            # 'playing' — starts the elapsed clock
    assert _wait(lambda: eng.tracker.status == "active")
    mp.fire(7, 4990)      # first 'time' — carryover drop
    mp.fire(7, 5100)      # pos ≈ start + 100ms elapsed — legit
    assert _wait(lambda: eng.tracker.position_ms == 5100)
    # But a residue beyond start + elapsed + slack still drops.
    mp.fire(7, 9000)
    time.sleep(0.2)
    assert eng.tracker.position_ms == 5100
    aeng.shutdown()


def test_missing_playing_notification_recovered_by_reconcile(
        monkeypatch, tmp_path):
    """Missing notifications must not stall the lifecycle: libvlc can
    drop MediaPlayerPlaying; the drain's bounded reconcile poll (the
    PoC-C observable-state loop) posts the same verified verdict and
    the tracker reaches ACTIVE without the event."""
    backend, tracker = _libvlc_backend(monkeypatch)
    _play(backend, _clip(tmp_path, "a.mp4"), media_type="video")
    # No 'playing' event ever arrives.
    assert _wait(lambda: tracker.status == C.PB_ACTIVE, timeout=4)


def test_missing_ended_notification_recovered_by_reconcile(
        monkeypatch, tmp_path):
    """A dropped EndReached cannot stall completion either: ACTIVE with
    an observably-ended player AND sequence → the reconcile poll posts
    the verified terminal apply; the scene can still advance."""
    backend, tracker = _libvlc_backend(monkeypatch)
    _play(backend, _clip(tmp_path, "a.mp4"), media_type="video")
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    backend._mp.state = "ended"              # real end — event lost
    backend._inst.mlps[-1].state = "ended"
    assert _wait(lambda: tracker.status == C.PB_COMPLETED, timeout=4)


def test_reordered_terminal_notifications(monkeypatch, tmp_path):
    """A stale 'stopped' arriving BEFORE the real 'ended' cannot
    complete the play early — the sequence is observably Playing so
    the verdict is retired; the genuine 'ended' then completes it."""
    backend, tracker = _libvlc_backend(monkeypatch)
    _play(backend, _clip(tmp_path, "a.mp4"), media_type="video")
    _fire(backend, EVT.PLAYING)
    assert _wait(lambda: tracker.status == C.PB_ACTIVE)
    _fire(backend, EVT.STOPPED)     # supersession residue, reordered
    backend._exec.wait_idle()       # early — the sequence still plays
    time.sleep(0.2)
    assert tracker.status == C.PB_ACTIVE
    backend._mp.state = "ended"
    backend._inst.mlps[-1].state = "ended"
    _fire(backend, EVT.ENDED)
    assert _wait(lambda: tracker.status == C.PB_COMPLETED)


def test_request_to_playing_ms_reset_per_play(monkeypatch, tmp_path):
    """R0116/R0117 defect: played_at/vout_at were once-set gates never
    cleared per play — play #2's fresh requested_mono subtracted play
    #1's played_at, producing request_to_playing_ms ≈ -uptime. Each
    play() must reset the stamp so the span is this request → this
    Playing."""
    eng, aeng = _gate_b1_stack(monkeypatch, tmp_path)
    p = _gate_b1_wav(tmp_path / "a.wav", dur_s=1.0)
    mp = eng.backend._inst.player.em
    eng.play(p, media_type="video", end_black=False)
    eng.backend._exec.wait_idle()
    mp.fire(1)
    assert _wait(lambda: eng._av.armed)
    s1 = eng.playback_status()
    assert s1["request_to_playing_ms"] is not None
    assert 0 <= s1["request_to_playing_ms"] < 2000
    assert s1["playback_count"] == 1
    first_played = eng.tracker.played_at
    eng.backend.stop()
    time.sleep(0.05)
    # second play — the stale-stamp bug made this span NEGATIVE ≈ -uptime
    eng.play(p, media_type="video", end_black=False)
    eng.backend._exec.wait_idle()
    assert eng.tracker.played_at is None     # cleared at request
    mp.fire(1)
    assert _wait(lambda: eng.tracker.played_at is not None)
    s2 = eng.playback_status()
    assert s2["request_to_playing_ms"] is not None
    assert 0 <= s2["request_to_playing_ms"] < 2000
    assert s2["playback_count"] == 2
    assert s2["idle_since_last_play_ms"] is not None
    assert s2["idle_since_last_play_ms"] >= 0
    assert eng.tracker.played_at > first_played
    eng.backend.stop()
    aeng.shutdown()
