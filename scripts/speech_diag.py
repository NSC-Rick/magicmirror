#!/usr/bin/env python3
"""Magic Mirror — standalone speech recognition diagnostic (v0.8).

Verifies the voice-activation chain on the Raspberry Pi WITHOUT the
Runtime or Studio running:

    arecord mic capture  ->  VoskProvider  ->  transcripts

Usage (from the repo root, runtime venv):

    runtime/venv/bin/python -m scripts.speech_diag --devices
    runtime/venv/bin/python -m scripts.speech_diag --seconds 15
    runtime/venv/bin/python -m scripts.speech_diag --device plughw:CARD=Mic,DEV=0
    runtime/venv/bin/python -m scripts.speech_diag --no-mic     # model check only
    runtime/venv/bin/python -m scripts.speech_diag --config runtime/config.yaml

Checks, in order:
  1. arecord availability + capture device enumeration
  2. vosk package + model presence/validity
  3. mic frames actually reaching the recognizer (frames_in > 0)
  4. partial/final transcripts, latency, and mic signal level

Exits non-zero if any stage fails, so it can gate commissioning scripts.
"""

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runtime.interaction.providers import (  # noqa: E402
    ArecordMicProvider, arecord_devices)
from runtime.speech import providers as sp  # noqa: E402
from shared import constants as C  # noqa: E402

PASS, FAIL, WARN = "PASS", "FAIL", "WARN"
_results = []


def report(name, status, detail=""):
    _results.append((name, status))
    print(f"[{status:4}] {name}" + (f" — {detail}" if detail else ""))


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="runtime config.yaml (speech.* keys used)")
    ap.add_argument("--devices", action="store_true",
                    help="list ALSA capture devices and exit")
    ap.add_argument("--device", help="ALSA device id, e.g. plughw:CARD=Mic,DEV=0")
    ap.add_argument("--seconds", type=float, default=15.0,
                    help="capture duration for the live test")
    ap.add_argument("--model", help="explicit Vosk model dir")
    ap.add_argument("--no-mic", action="store_true",
                    help="skip capture; check vosk + model only")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args()

    speech_cfg = {}
    if args.config:
        import yaml
        try:
            speech_cfg = (yaml.safe_load(Path(args.config).read_text())
                          or {}).get("speech") or {}
        except Exception as e:
            report("config", WARN, f"could not read {args.config}: {e}")
    if args.model:
        speech_cfg["model_path"] = args.model

    if args.devices:
        devs = arecord_devices()
        print(json.dumps(devs, indent=2) if args.json else
              "\n".join(f"{d['id']:32} {d['name']}" for d in devs)
              or "no ALSA capture devices found")
        return 0 if devs else 1

    # -- stage 1: environment ---------------------------------------------------
    if not args.no_mic:
        devs = arecord_devices()
        if devs:
            report("arecord", PASS, f"{len(devs)} capture device(s): " +
                   ", ".join(d["id"] for d in devs))
        else:
            report("arecord", FAIL, "arecord missing or no capture devices")

    if sp.vosk_installed():
        import vosk  # noqa: F401
        report("vosk package", PASS)
    else:
        report("vosk package", FAIL,
               "not installed — run deployment/raspberry-pi/install-vosk.sh")
        _finish(args.json)
        return 1

    model_path = sp.resolve_model_path(speech_cfg)
    if model_path and sp._valid_model_dir(model_path):
        report("model", PASS, model_path)
    elif model_path:
        report("model", FAIL, f"invalid model dir: {model_path}")
        _finish(args.json)
        return 1
    else:
        mdir = speech_cfg.get("models_dir") or str(sp.default_models_dir())
        report("model", FAIL, f"no valid model found under {mdir}")
        _finish(args.json)
        return 1

    # -- stage 2: recognizer ------------------------------------------------------
    rec = sp.VoskProvider(
        {**speech_cfg, "model_path": model_path})
    got = {"partials": 0, "finals": 0, "errors": []}
    t0 = time.time()

    def on_result(kind, res):
        got[kind + "s"] += 1
        lat = res.get("latency_ms")
        print(f"  {kind.upper():8} \"{res.get('text', '')}\""
              f"{f'  ({lat:.0f} ms)' if lat else ''}")

    def on_error(info):
        got["errors"].append(info)
        print(f"  ERROR    {info}")

    rec.on_result = on_result
    rec.on_error = on_error
    opened = rec.open()
    if not opened.get("model"):
        report("recognizer open", FAIL,
               rec.status().get("last_error") or "no model")
        _finish(args.json)
        return 1

    # wait briefly for async model load
    for _ in range(200):
        st = rec.status()
        if st.get("model_state") in ("ready", "error"):
            break
        time.sleep(0.1)
    if st.get("model_state") != "ready":
        report("model load", FAIL, st.get("last_error") or "timeout")
        rec.close()
        _finish(args.json)
        return 1
    report("model load", PASS, f"{(time.time() - t0) * 1000:.0f} ms")

    if args.no_mic:
        _finish(args.json)
        return 0

    # -- stage 3: live capture -----------------------------------------------------
    mic = ArecordMicProvider({
        "sample_rate": speech_cfg.get("sample_rate", 16000),
        "channels": speech_cfg.get("channels", 1),
        "device": args.device or speech_cfg.get("device"),
    })
    levels = []

    def on_level(dbfs, speaking):
        levels.append((dbfs, speaking))

    mic.on_level = on_level
    mic.on_pcm = rec.feed_pcm
    mic.open()
    print(f"Listening for {args.seconds:.0f}s — speak the activation phrase…")
    end = time.time() + args.seconds
    try:
        while time.time() < end:
            time.sleep(0.5)
            if not mic.capturing() and st:
                pass  # supervisor may still be opening; status checked below
    except KeyboardInterrupt:
        print("interrupted")
    mic.close()
    rec.close()

    st = rec.status()
    report("mic frames", PASS if st["frames_in"] else FAIL,
           f"{st['frames_in']} frames to recognizer")
    if levels:
        active = [l for l, _s in levels]
        speaking = sum(1 for _l, s in levels if s)
        report("mic signal", PASS if speaking else WARN,
               f"peak {max(active):.1f} dBFS, {speaking}/{len(levels)} "
               f"frames above threshold")
    report("recognition",
           PASS if got["finals"] else WARN,
           f"{got['finals']} finals, {got['partials']} partials")
    if got["errors"]:
        report("recognizer errors", FAIL, str(got["errors"][:3]))

    _finish(args.json, extra={"provider": st})
    return 0 if all(s != FAIL for _n, s in _results) else 1


def _finish(as_json, extra=None):
    if as_json:
        print(json.dumps({"checks": [{"name": n, "status": s}
                                     for n, s in _results],
                          **(extra or {})}, indent=2))
    else:
        failed = [n for n, s in _results if s == FAIL]
        print("\n" + ("All checks passed." if not failed
                      else f"FAILED: {', '.join(failed)}"))


if __name__ == "__main__":
    sys.exit(main())
