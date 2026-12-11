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
        # cycle — a re-plugged USB speaker routes the mixer's next
        # output reopen back to commissioned hardware without a
        # restart. Single-owner architecture: the resolved id goes
        # straight to the aplay child — no shared endpoint.
        if res and res.get("spec") and not simulated:
            try:
                from ...hw_ids import resolve_playback
                rid, _ = resolve_playback(res["spec"])
            except Exception:
                rid = None
            if rid != self._last_resolved:
                prev = self._last_resolved
                self._last_resolved = rid
                backend = self.engine.backend
                if rid:
                    if getattr(backend, "_device", None) != rid:
                        backend._device = rid
                    if getattr(backend, "mixer", None) is not None:
                        backend.mixer.device = rid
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
        # mixer instances with ZERO pcm holders means the aplay child
        # (the single PCM owner) died. Exact count now — video is
        # video-only (--no-audio) so holders=={aplay}.
        if active and snap.get("pcm_fds") == 0:
            warnings.append(
                f"{len(active)} audio instance(s) 'playing' but no "
                "PCM playback holder — the aplay output child died")

        # Unified-mixer truth (PoC B2): the clip's dialogue lives in a
        # predecoded MixSource, not a libVLC aout. 'Silent' is now
        # distinguishable: clip with audio tracks but no linked source
        # (attach failed), linked source never armed (gate stuck), or
        # the single output stream dead (pcm_fds==0 above).
        media = getattr(self.runtime, "media", None)
        mb = getattr(media, "backend", None) if media else None
        media_apply = getattr(mb, "_audio_apply", None)
        tracker = getattr(media, "tracker", None) if media else None
        audio_tracks = getattr(tracker, "audio_tracks", None)
        av = getattr(media, "_av", None) if media else None
        av_snap = None
        if av is not None:
            try:
                av_snap = av.snapshot()
            except Exception:
                av_snap = {"error": "av_link snapshot failed"}
        if tracker is not None and \
                getattr(tracker, "status", None) in ("active",
                                                     "paused"):
            if audio_tracks == 0:
                warnings.append("playing clip reports 0 audio tracks "
                                "— file has no audio stream")
            elif audio_tracks and av_snap is not None and \
                    not av_snap.get("attached"):
                warnings.append(
                    "clip has audio but no source is linked to the "
                    "mixer — embedded-audio attach failed"
                    + (f": {av_snap.get('attach_error')}"
                       if av_snap.get("attach_error") else ""))
            elif audio_tracks and av_snap is not None and \
                    av_snap.get("attached") and \
                    not av_snap.get("armed"):
                warnings.append(
                    "embedded-audio source linked but never armed — "
                    "clip may be playing silent (gate stuck)")

        # Mixer output truth — single aplay child for the process
        # lifetime. reopens/underruns/limiter are the acceptance
        # counters the PoC was commissioned on.
        mix = snap.get("mixer") or {}
        mstats = mix.get("stats") or {}
        if mix and not simulated:
            if mix.get("running") and not mix.get("output_open"):
                warnings.append(
                    "mixer running but output stream is DOWN — "
                    f"last error: {mix.get('last_output_error')}")
            if (mix.get("reopens") or 0) > 0:
                warnings.append(
                    f"audio output reopened {mix['reopens']} time(s) — "
                    "aplay child was lost and rebuilt")
            if mstats.get("errors"):
                warnings.append(
                    f"mixer errors: {mstats['errors'][-1]}")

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
                "pcm_holders": DC.metric(snap.get("pcm_fds")),
                "output_reopens": DC.metric(mix.get("reopens")),
                "sink_underruns": DC.metric(
                    mstats.get("sink_underruns")),
                "src_underruns": DC.metric(
                    mstats.get("src_underruns")),
                "late_writes": DC.metric(mstats.get("late_writes")),
                "limiter_events": DC.metric(
                    mstats.get("limiter_events")),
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
                "av_link": av_snap,
                "mixer": {"output_open": mix.get("output_open"),
                          "reopens": mix.get("reopens"),
                          "last_output_error":
                              mix.get("last_output_error"),
                          "stats": mstats} if mix else None,
            },
            "capabilities": ["output_resolution", "bus_mixer",
                             "persisted_state", "single_volume_writer"],
        }
