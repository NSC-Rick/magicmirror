"""Audio output diagnostics — commissioned device readiness (v0.9).

Reports whether the commissioned output device actually resolved to
real hardware this boot (stable CARD= id), whether playback is live,
and whether the mixer is persisting. A missing USB speaker or an
unresolved commissioned spec surfaces here — silence is observable,
not assumed.
"""
from shared import diagnostics_contract as DC
from ..engine import DiagnosticProvider


class AudioHealthProvider(DiagnosticProvider):
    subsystem_type = "audio"
    data_source = DC.SOURCE_LIVE

    def __init__(self, runtime):
        self.runtime = runtime
        self.engine = runtime.audio
        self.subsystem_id = "audio"
        self.display_name = "Audio Engine"
        self.device_id = runtime.config.device_id
        self._last_resolved = "unset"

    def collect(self):
        try:
            snap = self.engine.snapshot()
        except Exception as e:
            return {"info": {"backend": "unknown"},
                    "health": DC.HEALTH_FAULTED,
                    "reason": f"audio engine snapshot failed: {e}",
                    "metrics": {},
                    "detail": {}}
        simulated = bool(snap.get("simulated"))
        available = bool(snap.get("available"))
        res = getattr(self.engine.backend, "output_resolution", None)

        events = []
        # Hot-plug recovery: re-resolve the commissioned spec every
        # cycle — a re-plugged USB speaker routes future players back
        # to commissioned hardware without a restart.
        if res and res.get("spec") and not simulated:
            try:
                from ...hw_ids import resolve_playback
                rid, _ = resolve_playback(res["spec"])
                if rid:
                    from ...audio_engine import (to_shared_endpoint,
                                                 DEFAULT_SHARED_RATE)
                    share = (self.engine.config or {}).get(
                        "output_share", True) if getattr(
                            self.engine, "config", None) else True
                    rate = int((res.get("info") or {}).get("rate")
                               or DEFAULT_SHARED_RATE)
                    rid = to_shared_endpoint(rid, rate=rate) \
                        if share else rid
            except Exception:
                rid = None
            if rid != self._last_resolved:
                prev = self._last_resolved
                self._last_resolved = rid
                backend = self.engine.backend
                if rid:
                    if getattr(backend, "_device", None) != rid:
                        backend._device = rid
                    # Media path follows the same card (defect #005):
                    # future players pin the new id; live players get
                    # an executor-side re-pin (bounded native call).
                    mb = getattr(getattr(self.runtime, "media", None),
                                 "backend", None)
                    if mb is not None and \
                            getattr(mb, "_audio_device", None) != rid:
                        mb._audio_device = rid
                        repin = getattr(mb, "_repin_audio_outputs",
                                        None)
                        if repin:
                            try:
                                repin()
                            except Exception:
                                pass
                    res["resolved"] = rid
                    # "unset" = first observation (fine from boot —
                    # no event); None = was absent → recovery
                    if prev != "unset":
                        events.append(DC.diag_event(
                            "device_recovered", self.subsystem_id,
                            severity="info",
                            fault_code="audio_output_missing",
                            message="commissioned audio output "
                                    "re-enumerated",
                            details={"resolved": rid}))
                else:
                    res["resolved"] = None
                    events.append(DC.diag_event(
                        "device_disconnected", self.subsystem_id,
                        severity="warning",
                        fault_code="audio_output_missing",
                        message="commissioned audio output lost",
                        details={"spec": res["spec"]}))

        warnings = []
        health = DC.HEALTH_HEALTHY
        reason = None
        if simulated:
            self.data_source = DC.SOURCE_SIMULATED
            health = DC.HEALTH_DEGRADED
            reason = "simulated audio backend"
        elif not available:
            health = DC.HEALTH_OFFLINE
            reason = "audio backend reports unavailable"
        else:
            self.data_source = DC.SOURCE_LIVE

        if res:
            spec, resolved = res.get("spec"), res.get("resolved")
            info = res.get("info") or {}
            if resolved is None and spec:
                health = DC.HEALTH_DEGRADED
                reason = (f"commissioned output {spec!r} not present "
                          f"({info.get('reason')}) — on 'default'")
                warnings.append(
                    f"audio output {spec!r} unresolved: "
                    f"{info.get('reason')} — playback routed to "
                    "system default; recheck USB speaker")
            elif resolved and resolved != spec:
                warnings.append(
                    f"audio output resolved {spec!r} → {resolved!r}")

        active = [i for i in snap.get("instances") or []
                  if i.get("state") == "playing"]
        # Requirement: cue failures must be observable — 'playing'
        # mixer instances with ZERO pcm fds means every aout failed
        # (contention/rate drift). Aggregate count; masked when the
        # media path also holds handles.
        if active and snap.get("pcm_fds") == 0:
            warnings.append(
                f"{len(active)} audio instance(s) 'playing' but no "
                "PCM playback handle — aout failed (contention?)")

        # Defect #005 — the media playback path is a SECOND libvlc
        # consumer that must pin the same device. Surface its selection
        # result + the live clip's real audio-track count so 'silent'
        # is distinguishable from 'no audio stream' or 'pin ignored'.
        media = getattr(self.runtime, "media", None)
        mb = getattr(media, "backend", None) if media else None
        media_apply = getattr(mb, "_audio_apply", None)
        tracker = getattr(media, "tracker", None) if media else None
        audio_tracks = getattr(tracker, "audio_tracks", None)
        if media_apply:
            if media_apply.get("requested") and \
                    media_apply.get("applied") is False:
                warnings.append(
                    "media output pinning failed: "
                    f"{media_apply.get('error')} — video audio on "
                    "system default")
            elif media_apply.get("requested") and \
                    not media_apply.get("resolved"):
                warnings.append(
                    "media audio uncommissioned — video follows "
                    "system default routing")
        if tracker is not None and \
                getattr(tracker, "status", None) in ("active",
                                                     "paused"):
            if audio_tracks == 0:
                warnings.append("playing clip reports 0 audio tracks "
                                "— file has no audio stream")
            probe = (media_apply or {}).get("probe") or {}
            if probe.get("tracks") and \
                    probe.get("playback_open") is False:
                warnings.append(
                    "clip playing with no PCM playback handle — "
                    "audio output failed to open (contention?)")

        return {
            "info": {"backend": snap.get("backend"),
                     "aout": snap.get("aout"),
                     "simulated": simulated,
                     "output_devices": snap.get("output_devices"),
                     "persisted": snap.get("persisted")},
            "health": health,
            "integration_status": (
                DC.INTEGRATION_PENDING if simulated else
                DC.INTEGRATION_COMMISSIONED),
            "reason": reason,
            "metrics": {
                "master_volume": DC.metric(
                    (snap.get("master") or {}).get("volume"), "%"),
                "muted": DC.metric(
                    (snap.get("master") or {}).get("muted"),
                    supported=(snap.get("master") or {}).get("muted")
                    is not None),
                "active_players": DC.metric(len(active)),
                "buses": DC.metric(len(snap.get("buses") or {})),
            },
            "warnings": warnings,
            "events": events,
            "managed_fault_codes": ["audio_output_missing"],
            "detail": {
                "output_resolution": res,
                "buses": snap.get("buses"),
                "duck_policy": snap.get("duck_policy"),
                "media_link": snap.get("media_link"),
                "instances": snap.get("instances"),
                "media_audio": media_apply,
                "media_audio_tracks": audio_tracks,
            },
            "capabilities": ["output_resolution", "bus_mixer",
                             "persisted_state", "single_volume_writer"],
        }
