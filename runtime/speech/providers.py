"""Speech recognition providers — pluggable ASR behind one capture stream.

A provider consumes PCM frames tapped from the GIE's single capture
process (the arecord subprocess in runtime.interaction.providers) and
emits recognition results on its own worker thread via
`on_result(kind, result)` — kind is "partial" | "final", result is
{text, confidence, words, ts}. It never opens a microphone itself, so
there is exactly one capture process on the device.

Vosk is the initial provider (offline, ARM64 wheels, small English
model). The interface — feed_pcm/reset/set_grammar/status — is written
to accommodate Whisper or other engines later.

Raw audio is never persisted; only transcripts and counters leave
this module.
"""

import importlib.util
import json
import logging
import shutil
import struct
import threading
import time
from collections import deque
from pathlib import Path

log = logging.getLogger("runtime.speech")

# Frames arrive at ~50 ms cadence from the capture provider; this bounds
# the recognition queue at ~3 s of audio — recognition lag beyond that
# drops oldest audio rather than growing memory or latency.
_DEFAULT_QUEUE_FRAMES = 60


class SpeechRecognitionProvider:
    """Pluggable recognizer. Emits on_result / on_error callbacks."""
    name = "provider"
    simulated = False

    def __init__(self, cfg=None):
        cfg = cfg or {}
        self.on_result = None        # (kind, result_dict) ->
        self.on_error = None         # (info_dict) ->
        self.sample_rate = int(cfg.get("sample_rate", 16000))
        self.channels = int(cfg.get("channels", 1))
        self._open = False
        self._last_result_at = None
        self._last_error = None
        self._grammar = None
        self._frames_in = 0
        self._partials = 0
        self._finals = 0

    # -- callbacks -------------------------------------------------------------
    def _emit_result(self, kind, text, confidence=None, words=None,
                     latency_ms=None, **extra):
        if text:
            self._last_result_at = time.time()
        if kind == "partial":
            self._partials += 1
        else:
            self._finals += 1
        if self.on_result:
            try:
                self.on_result(kind, {
                    "text": text, "confidence": confidence,
                    "words": words, "latency_ms": latency_ms,
                    **extra})
            except Exception:
                pass

    def _emit_error(self, info):
        self._last_error = (info or {}).get("error") or str(info)
        if self.on_error:
            try:
                self.on_error(dict(info or {}))
            except Exception:
                pass

    # -- interface ---------------------------------------------------------------
    def available(self):
        return True

    def open(self):
        self._open = True
        return {"provider": self.name}

    def close(self):
        self._open = False

    def feed_pcm(self, chunk):
        """One raw PCM frame (s16 LE) from the capture provider."""
        self._frames_in += 1

    def reset(self):
        """Discard buffered audio + in-progress utterance state — used
        when recognition re-arms after inhibition so stale sound (e.g.
        the character's own dialogue tail) can't produce a result."""

    def set_grammar(self, phrases):
        """Constrain recognition to a phrase list (None = unrestricted).
        Providers without grammar support ignore it."""
        self._grammar = list(phrases) if phrases else None

    def status(self):
        return {"provider": self.name, "simulated": self.simulated,
                "open": self._open, "sample_rate": self.sample_rate,
                "channels": self.channels,
                "frames_in": self._frames_in,
                "partials": self._partials, "finals": self._finals,
                "grammar": self._grammar,
                "last_result_at": self._last_result_at,
                "last_error": self._last_error}


# ---------------------------------------------------------------------------
# Simulated provider — deterministic transcripts for tests + the Studio lab
# ---------------------------------------------------------------------------

class SimulatedSpeechProvider(SpeechRecognitionProvider):
    """Scripted recognition: feed_partial/feed_final inject results
    directly (tests) or on demand from Studio. feed_pcm only counts
    frames — simulated capture produces no audio."""
    name = "simulated"
    simulated = True

    def __init__(self, cfg=None):
        super().__init__(cfg)
        self._fail = None
        self.resets = 0

    def feed_partial(self, text, confidence=None):
        self._emit_result("partial", text, confidence)

    def feed_final(self, text, confidence=0.9, latency_ms=250.0,
                   words=None):
        self._emit_result("final", text, confidence,
                          words=words, latency_ms=latency_ms)

    def feed_text(self, text, confidence=0.9):
        """One-call convenience: partial then final."""
        self.feed_partial(text)
        self.feed_final(text, confidence)

    def inject_failure(self, error="simulated recognition failure"):
        self._emit_error({"error": error})
        return {"failure_injected": error}

    def reset(self):
        self.resets += 1

    def status(self):
        st = super().status()
        st["resets"] = self.resets
        return st


# ---------------------------------------------------------------------------
# Vosk provider — offline Kaldi-based ASR (ARM64 wheels on Pi 5)
# ---------------------------------------------------------------------------

def vosk_installed():
    return importlib.util.find_spec("vosk") is not None


def _valid_model_dir(path):
    """A Vosk model directory must contain a graph + model files."""
    p = Path(path)
    if not p.is_dir():
        return False
    markers = ("conf/model.conf", "am/final.mdl", "graph/phones.txt",
               "graph/HCLG.fst", "ivector/final.ie")
    return any((p / m).exists() for m in markers)


def discover_models(models_dir):
    """Scan a directory for Vosk model folders. Returns
    [{id, path, valid}] sorted with small English models first."""
    d = Path(models_dir).expanduser() if models_dir else None
    if not d or not d.is_dir():
        return []
    out = []
    for child in sorted(d.iterdir()):
        if child.is_dir() and _valid_model_dir(child):
            out.append({"id": child.name, "path": str(child),
                        "valid": True})
    out.sort(key=lambda m: ("small" not in m["id"], "en" not in m["id"],
                            m["id"]))
    return out


def resolve_model_path(cfg):
    """Explicit model_path wins; else first valid dir under models_dir."""
    mp = (cfg or {}).get("model_path")
    if mp:
        return str(Path(mp).expanduser()) if _valid_model_dir(mp) else mp
    found = discover_models((cfg or {}).get("models_dir")
                            or default_models_dir())
    return found[0]["path"] if found else None


def default_models_dir():
    return Path(__file__).resolve().parents[2] / "models"


def _downmix_s16_stereo(chunk):
    """Interleaved stereo s16 -> mono s16 (average channels)."""
    n = len(chunk) // 4
    if not n:
        return b""
    frames = struct.unpack(f"<{n * 2}h", chunk[:n * 4])
    mono = [(frames[2 * i] + frames[2 * i + 1]) // 2 for i in range(n)]
    return struct.pack(f"<{n}h", *mono)


class VoskProvider(SpeechRecognitionProvider):
    """Offline recognition via the `vosk` package on a worker thread.

    Thread model mirrors the media architecture: capture threads only
    append bounded work; all recognizer calls happen on the provider's
    own `speech-vosk` thread, so recognition can never block capture,
    playback or the Experience Director. Grammar/reset requests are
    applied at the top of the worker loop (recognizer is thread-affine).
    """
    name = "vosk"

    def __init__(self, cfg=None):
        super().__init__(cfg)
        cfg = cfg or {}
        self.model_path = resolve_model_path(cfg)
        self._queue = deque(maxlen=int(cfg.get("queue_frames",
                                              _DEFAULT_QUEUE_FRAMES)))
        self._dropped = 0
        self._pending_grammar = "unset"   # sentinel — applied at start
        self._reset_req = False
        self._model_state = "pending"     # pending|loading|ready|error
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._worker = None
        self._utt_started_at = None
        self._last_latency_ms = None
        self._first_partial_ms = None   # audio-start -> first partial
        self._endpointer = cfg.get("endpointer")   # None = Vosk default

    # -- lifecycle ---------------------------------------------------------------
    def available(self):
        return vosk_installed()

    def open(self):
        if not self.available():
            self._last_error = "vosk package not installed"
            self._model_state = "unavailable"
            self._emit_error({"error": self._last_error,
                              "hint": "run deployment/raspberry-pi/"
                                      "install-vosk.sh"})
            return {"provider": self.name, "available": False,
                    "error": self._last_error}
        super().open()
        self._stop.clear()
        self._worker = threading.Thread(target=self._work, daemon=True,
                                        name="speech-vosk")
        self._worker.start()
        return {"provider": self.name, "model": self.model_path}

    def close(self):
        super().close()
        self._stop.set()
        self._wake.set()
        w = self._worker
        if w:
            w.join(timeout=3)
        self._worker = None

    # -- intake (capture thread — bounded work only) -------------------------------
    def feed_pcm(self, chunk):
        if not self._open or not chunk:
            return
        self._frames_in += 1
        if self.channels == 2:
            try:
                chunk = _downmix_s16_stereo(chunk)
            except Exception:
                return
        if len(self._queue) >= self._queue.maxlen:
            self._dropped += 1
        if self._utt_started_at is None:
            self._utt_started_at = time.time()
            self._first_partial_ms = None
        self._queue.append(chunk)
        self._wake.set()

    def reset(self):
        """Drop queued audio + in-progress utterance. Applied on the
        worker thread so it can't race AcceptWaveform."""
        self._queue.clear()
        self._reset_req = True
        self._utt_started_at = None
        self._wake.set()

    def set_grammar(self, phrases):
        self._pending_grammar = list(phrases) if phrases else None
        self._wake.set()

    # -- worker --------------------------------------------------------------------
    def _apply_pending(self, vosk, rec_holder):
        """Apply queued reset/grammar changes before the next chunk."""
        if self._pending_grammar != "unset":
            g = self._pending_grammar
            self._pending_grammar = "unset"
            self._grammar = g
            rec_holder["rec"] = self._new_recognizer(vosk)
        if self._reset_req:
            self._reset_req = False
            rec = rec_holder.get("rec")
            if rec is not None:
                try:
                    rec.Reset()
                except Exception:
                    pass

    def _new_recognizer(self, vosk):
        try:
            if self._grammar:
                grammar = json.dumps(
                    list(self._grammar) + ["[unk]"])
                rec = vosk.KaldiRecognizer(self._model,
                                           float(self.sample_rate),
                                           grammar)
            else:
                rec = vosk.KaldiRecognizer(self._model,
                                           float(self.sample_rate))
            rec.SetWords(True)          # per-word conf + timestamps
            ep = getattr(self, "_endpointer", None)
            if ep:
                mode = getattr(vosk, "VOSK_EP_ANSWER_" +
                               str(ep).upper(), None)
                if mode is not None and \
                        hasattr(vosk, "SetEndpointerMode"):
                    vosk.SetEndpointerMode(rec, mode)
            return rec
        except Exception as e:
            self._emit_error({"error": f"recognizer init failed: {e}"})
            return None

    def _work(self):
        try:
            import vosk
        except Exception as e:                       # pragma: no cover
            self._model_state = "error"
            self._emit_error({"error": f"vosk import failed: {e}"})
            return
        self._model_state = "loading"
        if not self.model_path or not _valid_model_dir(self.model_path):
            self._model_state = "error"
            self._emit_error({
                "error": "no valid Vosk model found",
                "model_path": self.model_path,
                "hint": "provision a model — see docs/raspberry-pi-setup.md"})
            return
        try:
            self._model = vosk.Model(self.model_path)
            self._model_state = "ready"
        except Exception as e:
            self._model_state = "error"
            self._emit_error({"error": f"model load failed: {e}",
                              "model_path": self.model_path})
            return
        rec_holder = {"rec": self._new_recognizer(vosk)}
        while not self._stop.is_set():
            self._apply_pending(vosk, rec_holder)
            try:
                chunk = self._queue.popleft()
            except IndexError:
                self._wake.wait(0.2)
                self._wake.clear()
                continue
            rec = rec_holder.get("rec")
            if rec is None:
                continue
            try:
                is_final = rec.AcceptWaveform(chunk)
            except Exception as e:
                self._emit_error({"error": f"recognition failed: {e}"})
                continue
            try:
                if is_final:
                    res = json.loads(rec.Result())
                    text = (res.get("text") or "").strip()
                    conf = _mean_conf(res.get("result"))
                    words = res.get("result")
                    # Latency decomposition (P3 diagnostics):
                    #  audio_to_final   latency_ms — first queued audio
                    #                   chunk -> this final result. It
                    #                   is NOT processing time: it
                    #                   contains the spoken duration,
                    #                   Vosk's endpointing silence wait
                    #                   and queue/worker lag.
                    #  first_partial_ms — audio start -> first partial
                    #                   (recognizer warm-up + intake).
                    #  speech_dur_ms    — last word's 'end' offset from
                    #                   the SetWords result — how long
                    #                   the utterance itself was.
                    #  endpointing_ms   — latency - speech_dur: the
                    #                   post-speech wait Vosk imposed
                    #                   plus residual processing. Long
                    #                   conversational pauses live here.
                    latency = None
                    if self._utt_started_at:
                        latency = round((time.time() -
                                         self._utt_started_at) * 1000, 1)
                        self._last_latency_ms = latency
                    self._utt_started_at = None
                    speech_dur = None
                    if words:
                        try:
                            speech_dur = round(
                                max(float(w.get("end") or 0)
                                    for w in words) * 1000, 1)
                        except (TypeError, ValueError):
                            speech_dur = None
                    ep_ms = (round(latency - speech_dur, 1)
                             if latency is not None and
                             speech_dur is not None else None)
                    first_partial = self._first_partial_ms
                    self._first_partial_ms = None
                    if text:
                        self._emit_result(
                            "final", text, conf, words=words,
                            latency_ms=latency,
                            first_partial_ms=first_partial,
                            speech_dur_ms=speech_dur,
                            endpointing_ms=ep_ms)
                else:
                    part = json.loads(rec.PartialResult())
                    text = (part.get("partial") or "").strip()
                    if text:
                        if self._first_partial_ms is None and \
                                self._utt_started_at:
                            self._first_partial_ms = round(
                                (time.time() -
                                 self._utt_started_at) * 1000, 1)
                        self._emit_result("partial", text)
            except Exception as e:
                self._emit_error({"error": f"result parse failed: {e}"})

    # -- status --------------------------------------------------------------------
    def status(self):
        st = super().status()
        st.update({
            "vosk_installed": self.available(),
            "model_path": self.model_path,
            "model_state": self._model_state,
            "queue_depth": len(self._queue),
            "dropped_frames": self._dropped,
            "last_latency_ms": self._last_latency_ms,
            "endpointer": self._endpointer,
        })
        return st


def _mean_conf(words):
    """Mean word confidence from a Vosk SetWords result list."""
    confs = [w.get("conf") for w in (words or [])
             if isinstance(w.get("conf"), (int, float))]
    if not confs:
        return None
    return round(sum(confs) / len(confs), 3)


def make_speech_provider(cfg, pcm_source=None):
    """Instantiate the configured provider.

    'auto' uses Vosk when the capture source is physical (a missing vosk
    package/model is reported as unavailable, never fatal) and the
    simulated provider when capture is simulated — a scripted mic can
    never feed real audio, so recognition is scripted there too."""
    cfg = cfg or {}
    prov = cfg.get("provider", "auto")
    if prov == "simulated" or \
            (prov == "auto" and getattr(pcm_source, "simulated", False)):
        return SimulatedSpeechProvider(cfg)
    return VoskProvider(cfg)
