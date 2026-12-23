"""BlackProbe — passive compositor darkness diagnostic (Tier B).

Synthetic PPM frames drive `_sample_once` synchronously — no threads,
no grim, deterministic. Covers: dark-episode detection/classification
(expected/unexpected/ambiguous), burst arming on generation change,
metrics honesty (unavailable ≠ zero), capture failure degradation,
bounded buffers, and the grim runner's timeout/unavailable paths.
"""

import time
from types import SimpleNamespace

import pytest

from runtime.black_probe import (BlackProbe, ProbeUnavailable,
                                 ProbeCaptureError, _parse_ppm,
                                 _frame_dark, PROBE_DEFAULTS)


def _ppm(w, h, luma):
    return (f"P6\n{w} {h}\n255\n".encode()
            + bytes([luma] * (w * h * 3)))


def _mk(captures=(), ctx=None, cfg=None, evs=None):
    """captures: iterable of PPM buffers (or exceptions) replayed per
    sample; ctx: callable returning the correlation snapshot."""
    evs = evs if evs is not None else []
    it = iter(captures)

    def _grab():
        v = next(it, _ppm(64, 36, 200))    # default: bright frame
        if isinstance(v, Exception):
            raise v
        return v, {"method": "fake"}

    p = BlackProbe({"min_episode_ms": 0, **(cfg or {})},
                   events_log=SimpleNamespace(
        log=lambda *a, **kw: evs.append(
            {"type": a[0], "data": kw.get("data")})),
        context_cb=ctx or (lambda: {}),
        capture_cb=_grab)
    return p, evs


DARK, BRIGHT = _ppm(64, 36, 2), _ppm(64, 36, 200)


# ---------------------------------------------------------------------------
# ppm parsing + darkness verdict
# ---------------------------------------------------------------------------

def test_parse_ppm_and_dark():
    w, h, payload = _parse_ppm(DARK)
    assert (w, h) == (64, 36) and len(payload) == 64 * 36 * 3
    dark, frac = _frame_dark(payload, 8, 16, 0.95)
    assert dark and frac == 1.0
    _w, _h, payload = _parse_ppm(BRIGHT)
    dark, frac = _frame_dark(payload, 8, 16, 0.95)
    assert not dark and frac == 0.0


def test_parse_ppm_rejects_malformed():
    assert _parse_ppm(b"not a ppm") is None
    assert _parse_ppm(b"P6\n64 36\n255\nshort") is None


def test_partially_dark_frame_not_flagged():
    """95% threshold — a mostly-dark frame with a lit region is not a
    blackout."""
    w, h = 64, 36
    px = bytearray([2] * (w * h * 3))
    px[: w * 20 * 3] = b"\xc8" * (w * 20 * 3)   # top 55% lit
    dark, frac = _frame_dark(bytes(px), 4, 16, 0.95)
    assert not dark


# ---------------------------------------------------------------------------
# episode detection + classification
# ---------------------------------------------------------------------------

def _active_ctx(**over):
    d = {"status": "active", "vout_mapped": True, "state": "LISTENING",
         "exec_id": "x-1", "scene_id": "listen", "asset_id": "a-9",
         "asset_name": "santa.mp4", "internal": False, "loop": False,
         "generation": 3, "item_index": 0}
    d.update(over)
    return d


def test_mid_play_darkness_is_unexpected():
    p, evs = _mk([DARK, DARK, DARK, BRIGHT], ctx=_active_ctx)
    for _ in range(4):
        p._sample_once()
    ep = evs[-1]["data"]
    assert evs[-1]["type"] == "black_episode"
    assert ep["classification"] == "unexpected"
    assert ep["exec_id"] == "x-1" and ep["scene_id"] == "listen"
    assert ep["asset_id"] == "a-9"
    assert p._m["episodes"]["unexpected"] == 1


def test_dormant_darkness_is_expected():
    p, evs = _mk([DARK, DARK, BRIGHT],
                 ctx=lambda: {"status": None, "state": "DORMANT"})
    for _ in range(3):
        p._sample_once()
    assert evs[-1]["data"]["classification"] == "expected"


def test_transition_gap_within_grace_is_expected():
    p, evs = _mk([DARK, BRIGHT],
                 ctx=lambda: _active_ctx(status="starting",
                                         vout_mapped=False))
    for _ in range(2):
        p._sample_once()
    # ~0 duration between same-instant samples — inside grace
    assert evs[-1]["data"]["classification"] == "expected"


def test_transition_gap_past_grace_is_unexpected():
    t = [1000.0]
    p, evs = _mk([DARK, BRIGHT], cfg={"min_episode_ms": 0},
                 ctx=lambda: _active_ctx(status="starting",
                                         vout_mapped=False))
    p._now = lambda: t[0]
    p._sample_once()
    t[0] += 0.5                          # 500 ms seam darkness
    p._sample_once()
    ep = evs[-1]["data"]
    assert ep["classification"] == "unexpected"
    assert ep["duration_ms"] >= 400


def test_internal_surface_darkness_is_expected():
    p, evs = _mk([DARK, DARK, BRIGHT],
                 ctx=lambda: _active_ctx(internal=True))
    for _ in range(3):
        p._sample_once()
    assert evs[-1]["data"]["classification"] == "expected"


def test_missing_context_is_ambiguous():
    """Darkness with a live-ish but indeterminate context must not be
    silently bucketed."""
    p, evs = _mk([DARK, DARK, BRIGHT],
                 ctx=lambda: {"status": "paused", "vout_mapped": False,
                              "state": "IDLE"})
    for _ in range(3):
        p._sample_once()
    assert evs[-1]["data"]["classification"] == "ambiguous"


# ---------------------------------------------------------------------------
# metrics honesty + degradation
# ---------------------------------------------------------------------------

def test_unavailable_never_reports_zero():
    p, evs = _mk([ProbeUnavailable("grim not installed")])
    p._sample_once()
    snap = p.snapshot()
    assert snap["available"] is False
    assert snap["unavailable_reason"] == "grim not installed"
    assert snap["samples"] == 0
    assert any(e["type"] == "black_probe_unavailable" for e in evs)


def test_consecutive_failures_degrade():
    caps = [ProbeCaptureError("grim rc=1")] * 6
    p, evs = _mk(caps)
    for _ in range(6):
        p._sample_once()
    assert p._degraded
    assert p._m["captures_failed"] == 6
    assert any(e["type"] == "black_probe_degraded" for e in evs)


def test_metrics_latency_and_coverage():
    p, evs = _mk([BRIGHT] * 5)
    for _ in range(5):
        p._sample_once()
    s = p.snapshot()
    assert s["samples"] == 5
    assert s["latency_last_ms"] is not None
    assert s["coverage"] is None       # slots only tick in _run


def test_episode_min_duration_filter():
    """Sub-min-episode dark runs are sampled but not emitted."""
    t = [1000.0]
    p, evs = _mk([DARK, BRIGHT], cfg={"min_episode_ms": 40})
    p._now = lambda: t[0]
    p._sample_once()
    t[0] += 0.01                        # 10 ms < min_episode_ms 40
    p._sample_once()
    assert not any(e["type"] == "black_episode" for e in evs)


def test_burst_arming_on_generation_change():
    """A new generation/item arms the elevated rate."""
    ctx = _active_ctx()
    p, _ = _mk([BRIGHT] * 3, ctx=lambda: ctx)
    p._sample_once()
    assert p._burst_until == 0.0
    ctx["generation"] = 4
    p._sample_once()
    assert p._burst_until > 0


def test_stop_closes_open_episode():
    p, evs = _mk([DARK, DARK])
    p._sample_once(); p._sample_once()
    p._open_ep["start"] -= 0.5          # pretend it ran 500 ms
    p.stop(timeout=0.1)
    assert any(e["type"] == "black_episode" for e in evs)


def test_bounded_buffers():
    p, _ = _mk([DARK, BRIGHT] * 400, cfg={"ring_samples": 10,
                                         "min_episode_ms": 0})
    for _ in range(800):
        p._sample_once()
    assert len(p._samples) <= 10
    assert len(p._episodes) <= 200


# ---------------------------------------------------------------------------
# grim runner paths (no real grim needed)
# ---------------------------------------------------------------------------

def test_grab_timeout_is_capture_error(monkeypatch):
    import subprocess
    def _hang(*a, **kw):
        raise subprocess.TimeoutExpired("grim", 1.0)
    monkeypatch.setattr(subprocess, "run", _hang)
    monkeypatch.setattr("runtime.black_probe.shutil.which",
                        lambda c: "/usr/bin/grim")
    p = BlackProbe({}, capture_cb=None,
                   display_env={"WAYLAND_DISPLAY": "wayland-0",
                                "XDG_RUNTIME_DIR": "/tmp"})
    p._capture_cb = None
    # session_env would detect wayland via env — force the check
    monkeypatch.setattr(
        "runtime.diagnostics.session_env",
        lambda e=None: ("wayland", dict(e or {})))
    with pytest.raises(ProbeCaptureError):
        p._grab()


def test_grab_unavailable_without_session(monkeypatch):
    monkeypatch.setattr(
        "runtime.diagnostics.session_env",
        lambda e=None: ("none", {}))
    p = BlackProbe({})
    with pytest.raises(ProbeUnavailable):
        p._grab()


# ---------------------------------------------------------------------------
# threaded smoke test — real loop, injected captures
# ---------------------------------------------------------------------------

def test_threaded_run_and_stop():
    frames = [BRIGHT] * 20 + [DARK] * 10 + [BRIGHT] * 20
    it = iter(frames)
    p, evs = _mk(ctx=_active_ctx)
    p._capture_cb = lambda: (next(it, BRIGHT), {})
    p._cfg["hz"] = 100.0
    p.start()
    deadline = time.monotonic() + 3.0
    while p._m["samples"] < 40 and time.monotonic() < deadline:
        time.sleep(0.02)
    p.stop()
    assert p._m["samples"] >= 40
    assert p._m["interval_avg_ms"] is not None
    assert any(e["type"] == "black_episode" for e in evs)
