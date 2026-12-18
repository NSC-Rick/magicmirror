"""HTTP client for the Magic Mirror Runtime REST API (v1).

This is the "live" communication adapter. A future cloud channel (outbound
tunnel initiated by the Pi) can implement the same method surface and be
swapped in via adapter.get_adapter() without touching routes.
"""

import hashlib
import io
import os
import time
import uuid

import requests


class DeviceError(Exception):
    def __init__(self, message, code="device_error", status=None):
        super().__init__(message)
        self.code = code
        self.status = status


class RuntimeClient:
    def __init__(self, base_url, api_token, timeout=5.0):
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token
        self.timeout = timeout

    # -- transport ---------------------------------------------------------

    def _headers(self, extra=None):
        h = {"Authorization": f"Bearer {self.api_token}"}
        if extra:
            h.update(extra)
        return h

    def _url(self, path):
        return f"{self.base_url}/api/v1{path}"

    def _request(self, method, path, **kwargs):
        kwargs.setdefault("timeout", self.timeout)
        corr = kwargs.pop("correlation_id", None) or uuid.uuid4().hex[:12]
        headers = kwargs.pop("headers", {})
        headers["X-Correlation-ID"] = corr
        try:
            resp = requests.request(
                method, self._url(path),
                headers=self._headers(headers), **kwargs,
            )
        except requests.RequestException as e:
            raise DeviceError(f"connection failed: {e}", code="connection_error")
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code >= 400 or not body.get("ok", False):
            error = body.get("error", {})
            raise DeviceError(
                error.get("message", f"runtime returned HTTP {resp.status_code}"),
                code=error.get("code", "runtime_error"),
                status=resp.status_code,
            )
        body.setdefault("correlation_id", corr)
        return body

    # -- endpoints ---------------------------------------------------------

    def health(self):
        return self._request("GET", "/health")

    def status(self):
        return self._request("GET", "/status")

    def diagnostics(self):
        return self._request("GET", "/diagnostics")

    def capabilities(self):
        return self._request("GET", "/capabilities")

    def events(self, limit=100):
        return self._request("GET", "/events", params={"limit": limit})

    def assets(self):
        return self._request("GET", "/assets")

    # Floor for the post-send response budget: even on pathological
    # storage the runtime's store+checksum+index work is bounded, but
    # larger payloads deserve headroom. 256 KiB/s is an extreme-
    # degradation floor — 58MB→~4min, 250MB→~17min worst-case read wait.
    _UPLOAD_READ_FLOOR_BPS = 256 * 1024

    class _MultipartStream(io.RawIOBase):
        """File-like multipart/form-data body.

        requests chunks ANY body it cannot len() — even when the caller
        supplies Content-Length — producing Transfer-Encoding: chunked,
        which the runtime's werkzeug server rejects (400). Exposing
        __len__ makes requests send a proper Content-Length while still
        streaming the file from disk in bounded chunks."""

        def __init__(self, fields, file_path):
            boundary = "mm" + uuid.uuid4().hex
            bnd = boundary.encode()
            crlf = b"\r\n"
            self._head = []
            for k, v in (fields or {}).items():
                k = (str(k).replace('"', "")
                          .replace("\r", "").replace("\n", ""))
                self._head.append(
                    b"--" + bnd + crlf
                    + f'Content-Disposition: form-data; name="{k}"'
                      .encode()
                    + crlf + crlf + str(v).encode("utf-8") + crlf)
            fname = os.path.basename(file_path).replace('"', "")
            self._head.append(
                b"--" + bnd + crlf
                + b'Content-Disposition: form-data; name="file"; '
                + f'filename="{fname}"'.encode()
                + crlf + b"Content-Type: application/octet-stream"
                + crlf + crlf)
            self._tail = crlf + b"--" + bnd + b"--" + crlf
            self._fpath = file_path
            self._fsize = os.path.getsize(file_path)
            self._total = (sum(len(p) for p in self._head)
                           + self._fsize + len(self._tail))
            self.content_type = \
                f"multipart/form-data; boundary={boundary}"
            self._pos = 0
            self._seg = 0
            self._seg_off = 0
            self._file_off = 0
            self._tail_off = 0
            self._fh = None

        def __len__(self):
            return self._total

        def readable(self):
            return True

        def tell(self):
            return self._pos

        def read(self, n=-1):
            if self._pos >= self._total:
                return b""
            want = self._total - self._pos if n is None or n < 0 \
                else min(n, self._total - self._pos)
            out = bytearray()
            while want > 0:
                if self._seg < len(self._head):
                    part = self._head[self._seg]
                    take = min(len(part) - self._seg_off, want)
                    out += part[self._seg_off:self._seg_off + take]
                    self._seg_off += take
                    if self._seg_off >= len(part):
                        self._seg += 1
                        self._seg_off = 0
                elif self._file_off < self._fsize:
                    if self._fh is None:
                        self._fh = open(self._fpath, "rb")
                    chunk = self._fh.read(min(want, 512 * 1024))
                    take = len(chunk)
                    if not take:
                        break
                    out += chunk
                    self._file_off += take
                else:
                    take = min(len(self._tail) - self._tail_off, want)
                    out += self._tail[
                        self._tail_off:self._tail_off + take]
                    self._tail_off += take
                    if not take:        # all segments exhausted
                        break
                want -= take
                self._pos += take
            if want > 0 and self._pos < self._total:
                # the source ran dry before the declared length — a
                # silent b"" here would truncate the multipart body
                # while Content-Length stays exact: the client would
                # wait on a response the server can never send until
                # it times out (the production 470s hang).
                if self._fh is not None:
                    self._fh.close()
                    self._fh = None
                raise OSError(
                    f"multipart source exhausted at "
                    f"{self._pos}/{self._total} bytes — "
                    "file changed mid-upload")
            if self._pos >= self._total and self._fh is not None:
                self._fh.close()
                self._fh = None
            return bytes(out)

    @staticmethod
    def _multipart_stream(fields, file_path):
        """Streaming multipart body — exact length known, no chunked
        encoding, no whole-file memory buffer."""
        stream = RuntimeClient._MultipartStream(fields, file_path)
        return stream, len(stream), stream.content_type

    def upload_asset(self, file_path, meta, correlation_id=None):
        fsize = os.path.getsize(file_path)
        body, length, ctype = self._multipart_stream(meta, file_path)
        read_t = max(120, int(fsize // self._UPLOAD_READ_FLOOR_BPS))
        t0 = time.monotonic()
        try:
            return self._request(
                "POST", "/assets/upload", data=body,
                headers={"Content-Type": ctype,
                         "Content-Length": str(length)},
                timeout=(10, read_t), correlation_id=correlation_id,
            )
        except DeviceError as e:
            raise DeviceError(
                f"{e} — emitted {body.tell()}/{length} bytes "
                f"in {round(time.monotonic() - t0, 1)}s",
                code=e.code, status=e.status) from e

    def play(self, asset_id=None, path=None, loop=False, media_type=None):
        payload = {"loop": bool(loop)}
        if asset_id:
            payload["asset_id"] = asset_id
        if path:
            payload["path"] = path
        if media_type:
            payload["media_type"] = media_type
        return self._request("POST", "/playback/play", json=payload)

    def stop(self):
        return self._request("POST", "/playback/stop")

    def black(self):
        return self._request("POST", "/playback/black")

    def volume(self, level):
        return self._request("POST", "/playback/volume", json={"volume": level})

    def update_asset_meta(self, asset_id, meta):
        return self._request("POST", f"/assets/{asset_id}/meta",
                             json={"meta": meta})

    def select_character(self, character_id):
        return self._request(
            "POST", "/character/select", json={"character_id": character_id}
        )

    def deploy_experience(self, experience):
        return self._request(
            "POST", "/experiences/deploy", json={"experience": experience}
        )

    def execute_experience(self, experience_id=None, experience=None):
        payload = {}
        if experience_id:
            payload["experience_id"] = experience_id
        if experience:
            payload["experience"] = experience
        return self._request("POST", "/experiences/execute", json=payload)

    def stop_experience(self):
        return self._request("POST", "/experiences/stop")

    def simulate_event(self, event_name, params=None):
        return self._request(
            "POST", "/events/simulate",
            json={"event": event_name, "params": params or {}},
        )

    def restart(self):
        return self._request("POST", "/system/restart")

    # -- Sprint 2: display, maintenance, animation, esp32 --------------------

    def display_status(self):
        return self._request("GET", "/display/status")

    def set_display_config(self, config):
        return self._request("POST", "/display/config", json=config)

    def display_refresh(self):
        return self._request("POST", "/display/refresh")

    def display_test(self, seconds=None):
        payload = {"seconds": seconds} if seconds else {}
        return self._request("POST", "/display/test", json=payload)

    def screenshot(self):
        """Returns (png_bytes, headers) — binary endpoint."""
        try:
            resp = requests.get(
                self._url("/display/screenshot"),
                headers=self._headers(), timeout=max(15, self.timeout))
        except requests.RequestException as e:
            raise DeviceError(f"connection failed: {e}", code="connection_error")
        if resp.status_code != 200:
            try:
                msg = resp.json()["error"]["message"]
            except (ValueError, KeyError):
                msg = f"HTTP {resp.status_code}"
            raise DeviceError(msg, code="capture_failed",
                              status=resp.status_code)
        return resp.content, dict(resp.headers)

    def maintenance(self):
        return self._request("POST", "/system/maintenance")

    def resume(self):
        return self._request("POST", "/system/resume")

    def deploy_character_profile(self, profile):
        return self._request("POST", "/characters/deploy",
                             json={"profile": profile})

    def character_profiles(self):
        return self._request("GET", "/characters")

    def animation_state(self, state, character_id=None):
        payload = {"state": state}
        if character_id:
            payload["character_id"] = character_id
        return self._request("POST", "/animation/state", json=payload)

    def play_category(self, category, character_id=None, asset_id=None,
                      loop=False, selection=None):
        payload = {"category": category, "loop": bool(loop)}
        if character_id:
            payload["character_id"] = character_id
        if asset_id:
            payload["asset_id"] = asset_id
        if selection:
            payload["selection"] = selection
        return self._request("POST", "/animation/category", json=payload)

    def esp32_status(self):
        return self._request("GET", "/esp32/status")

    def esp32_simulate(self, event, params=None):
        return self._request("POST", "/esp32/simulate",
                             json={"event": event, "params": params or {}})

    def esp32_command(self, command, zone=None, params=None):
        return self._request("POST", "/esp32/command",
                             json={"command": command, "zone": zone,
                                   "params": params or {}})

    # -- Experience Director --------------------------------------------------

    def deploy_definition(self, definition):
        return self._request("POST", "/experiences/definition",
                             json={"definition": definition})

    def director_status(self):
        return self._request("GET", "/experiences/director")

    def director_start(self, experience_id=None, scene_id=None,
                       auto=False):
        return self._request("POST", "/experiences/start",
                             json={"experience_id": experience_id,
                                   "scene_id": scene_id, "auto": auto})

    def director_abort(self):
        return self._request("POST", "/experiences/abort", json={})

    def director_depart(self):
        return self._request("POST", "/experiences/depart", json={})

    def director_estop(self, reason="studio e-stop"):
        return self._request("POST", "/experiences/estop",
                             json={"reason": reason})

    def director_event(self, evt):
        return self._request("POST", "/experiences/event", json=evt)

    def director_log(self, limit=100, exec_id=None):
        q = f"?limit={limit}" + (f"&exec_id={exec_id}" if exec_id else "")
        return self._request("GET", f"/experiences/log{q}")

    # -- audio ---------------------------------------------------------------

    def audio_status(self):
        return self._request("GET", "/audio/status")

    def audio_play(self, asset_id=None, path=None, bus=None, loop=False,
                   gain=100, duration_s=None, dialogue=False):
        return self._request("POST", "/audio/play",
                             json={"asset_id": asset_id, "path": path,
                                   "bus": bus, "loop": loop, "gain": gain,
                                   "duration_s": duration_s,
                                   "dialogue": dialogue})

    def audio_stop(self, instance=None, bus=None, fade_out_ms=0):
        return self._request("POST", "/audio/stop",
                             json={"instance": instance, "bus": bus,
                                   "fade_out_ms": fade_out_ms})

    def audio_stop_all(self):
        return self._request("POST", "/audio/stop_all", json={})

    def audio_volume(self, level, bus=None):
        return self._request("POST", "/audio/volume",
                             json={"level": level, "bus": bus})

    def audio_mute(self, bus=None, muted=True):
        return self._request("POST", "/audio/mute",
                             json={"bus": bus, "muted": muted})

    def audio_solo(self, bus=None, soloed=True):
        return self._request("POST", "/audio/solo",
                             json={"bus": bus, "soloed": soloed})

    def audio_ducking(self, policy):
        return self._request("POST", "/audio/ducking", json=policy)

    def audio_test(self, bus=None, asset_id=None, path=None,
                   duration_s=3):
        return self._request("POST", "/audio/test",
                             json={"bus": bus, "asset_id": asset_id,
                                   "path": path, "duration_s": duration_s})

    def audio_output(self):
        return self._request("GET", "/audio/output")

    def audio_output_reopen(self):
        return self._request("POST", "/audio/output/reopen", json={})

    def audio_queue_cap(self, ms=None):
        if ms is None:
            return self._request("GET", "/audio/queue_cap")
        return self._request("POST", "/audio/queue_cap",
                             json={"ms": ms})

    # -- interaction (Guest Interaction Engine) ------------------------------

    def interaction_status(self):
        return self._request("GET", "/interaction/status")

    def interaction_devices(self):
        return self._request("GET", "/interaction/devices")

    def interaction_config(self, cfg=None):
        if cfg is None:
            return self._request("GET", "/interaction/config")
        return self._request("POST", "/interaction/config", json=cfg)

    def interaction_arm(self, params=None):
        return self._request("POST", "/interaction/arm",
                             json=params or {})

    def interaction_cancel(self):
        return self._request("POST", "/interaction/cancel", json={})

    def interaction_calibrate(self, seconds=2.0):
        return self._request("POST", "/interaction/calibrate",
                             json={"seconds": seconds})

    def interaction_simulate(self, **kw):
        return self._request("POST", "/interaction/simulate", json=kw)

    # -- speech (Speech Recognition Engine / voice activation) ---------------

    def speech_status(self):
        return self._request("GET", "/speech/status")

    def speech_config(self, cfg=None):
        if cfg is None:
            return self._request("GET", "/speech/config")
        return self._request("POST", "/speech/config", json=cfg)

    def speech_models(self):
        return self._request("GET", "/speech/models")

    def speech_groups(self):
        return self._request("GET", "/speech/groups")

    def speech_groups_reset(self, group_id=None):
        return self._request("POST", "/speech/groups/reset",
                             json={"group_id": group_id})

    def speech_sequences(self):
        return self._request("GET", "/speech/sequences")

    def speech_set_sequences(self, sequences):
        return self._request("PUT", "/speech/sequences",
                             json={"sequences": sequences})

    def speech_upsert_sequence(self, sequence):
        return self._request("POST", "/speech/sequences",
                             json={"sequence": sequence})

    def speech_delete_sequence(self, sid):
        from urllib.parse import quote
        return self._request(
            "DELETE", f"/speech/sequences/{quote(sid)}")

    def speech_sequence_reset(self, sid):
        return self._request("POST", "/speech/sequences/reset",
                             json={"sequence_id": sid})

    def speech_mode(self, mode):
        return self._request("POST", "/speech/mode",
                             json={"mode": mode})

    def speech_rules(self):
        return self._request("GET", "/speech/rules")

    def speech_set_rules(self, rules):
        return self._request("PUT", "/speech/rules",
                             json={"rules": rules})

    def speech_upsert_rule(self, rule):
        return self._request("POST", "/speech/rules",
                             json={"rule": rule})

    def speech_delete_rule(self, rule_id):
        from urllib.parse import quote
        return self._request(
            "DELETE", f"/speech/rules/{quote(rule_id)}")

    def speech_test(self, text):
        return self._request("POST", "/speech/test",
                             json={"text": text})

    def speech_control(self, action):
        return self._request("POST", "/speech/control",
                             json={"action": action})

    def speech_simulate(self, **kw):
        return self._request("POST", "/speech/simulate", json=kw)

    def speech_journal(self, limit=100):
        return self._request("GET", f"/speech/journal?limit={limit}")

    # -- Operational resilience (v0.9) ---------------------------------------

    def system_readiness(self):
        return self._request("GET", "/system/readiness")

    def system_lifecycle(self):
        return self._request("GET", "/system/lifecycle")

    def network_status(self):
        return self._request("GET", "/network/status")

    # -- System Health & Diagnostics (SHDE) ---------------------------------

    def health_system(self):
        return self._request("GET", "/health/system")

    def health_subsystems(self):
        return self._request("GET", "/health/subsystems")

    def health_subsystem(self, sub_id):
        from urllib.parse import quote
        return self._request("GET", f"/health/subsystems/{quote(sub_id)}")

    def health_events(self, limit=100, **filters):
        q = f"?limit={limit}"
        for k in ("subsystem", "device", "severity", "type", "since"):
            if filters.get(k):
                q += f"&{k}={filters[k]}"
        return self._request("GET", f"/health/events{q}")

    def health_faults(self, lifecycle=None):
        q = f"?lifecycle={lifecycle}" if lifecycle else ""
        return self._request("GET", f"/health/faults{q}")

    def health_metrics(self, sub_id, metric, since=None, limit=200):
        from urllib.parse import quote
        q = f"?limit={limit}" + (f"&since={since}" if since else "")
        return self._request(
            "GET", f"/health/metrics/{quote(sub_id)}/{quote(metric)}{q}")

    def health_snapshot(self):
        return self._request("GET", "/health/snapshot")

    # -- execution Run Reports (v0.10) ---------------------------------------

    def reports(self, **filters):
        from urllib.parse import urlencode
        q = urlencode({k: v for k, v in filters.items() if v})
        return self._request("GET", f"/reports{'?' + q if q else ''}")

    def reports_active(self):
        return self._request("GET", "/reports/active")

    def report(self, exec_id):
        from urllib.parse import quote
        return self._request(
            "GET", f"/reports/{quote(str(exec_id), safe='')}")

    def report_annotate(self, exec_id, obs):
        from urllib.parse import quote
        return self._request(
            "POST",
            f"/reports/{quote(str(exec_id), safe='')}/observations",
            json=obs or {})

    def report_delete(self, exec_id):
        from urllib.parse import quote
        return self._request(
            "DELETE", f"/reports/{quote(str(exec_id), safe='')}")

    def report_file(self, exec_id, kind):
        """Binary export: kind='events.csv' | 'report.pdf'.
        Returns (bytes, headers) like screenshot()."""
        from urllib.parse import quote
        try:
            resp = requests.get(
                self._url(f"/reports/{quote(str(exec_id), safe='')}"
                          f"/{kind}"),
                headers=self._headers(), timeout=max(15, self.timeout))
        except requests.RequestException as e:
            raise DeviceError(f"connection failed: {e}",
                              code="connection_error")
        if resp.status_code != 200:
            try:
                msg = resp.json()["error"]["message"]
            except (ValueError, KeyError):
                msg = f"HTTP {resp.status_code}"
            raise DeviceError(msg, code="export_failed",
                              status=resp.status_code)
        return resp.content, dict(resp.headers)
