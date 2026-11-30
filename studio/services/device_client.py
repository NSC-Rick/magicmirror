"""HTTP client for the Magic Mirror Runtime REST API (v1).

This is the "live" communication adapter. A future cloud channel (outbound
tunnel initiated by the Pi) can implement the same method surface and be
swapped in via adapter.get_adapter() without touching routes.
"""

import hashlib
import os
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

    def upload_asset(self, file_path, meta):
        with open(file_path, "rb") as f:
            files = {"file": (os.path.basename(file_path), f)}
            return self._request(
                "POST", "/assets/upload", files=files, data=meta, timeout=120
            )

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
