"""Local asset store for deployed media.

Uploads land in a temp file, are checksum-verified, then atomically moved
into the media dir — a partial transfer can never become playable.
"""

import hashlib
import json
import os
import re
import threading
from pathlib import Path


def sha256_file(path, chunk=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def safe_name(name):
    name = os.path.basename(name or "")
    return re.sub(r"[^A-Za-z0-9._\-]", "_", name).strip("._") or "file"


class AssetManager:
    def __init__(self, media_dir):
        self.media_dir = Path(media_dir)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.index_file = self.media_dir / ".index.json"
        self._index = self._load()
        self._uploads = set()
        self._upload_lock = threading.Lock()
        # abandoned .part scratch files from crashed/killed uploads —
        # never indexed, never playable, safe to drop at boot
        for stale in self.media_dir.glob("*.part"):
            try:
                stale.unlink()
            except OSError:
                pass

    def _load(self):
        try:
            return json.loads(self.index_file.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self):
        tmp = self.index_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._index, indent=2))
        os.replace(tmp, self.index_file)

    def begin_upload(self, asset_id):
        """In-flight guard — a second concurrent upload of the same
        asset would clobber the shared .part scratch file. Returns True
        when the caller owns the upload slot."""
        with self._upload_lock:
            if asset_id in self._uploads:
                return False
            self._uploads.add(asset_id)
            return True

    def end_upload(self, asset_id):
        with self._upload_lock:
            self._uploads.discard(asset_id)

    def store(self, file_obj, asset_id, filename, meta=None,
              checksum=None, expected_size=None):
        """Atomically save an uploaded file; returns (path, checksum, size).
        A failed/interrupted receive must never leave a partial .part or
        disturb the currently deployed file — the prior asset remains
        playable until the replacement validates."""
        asset_id = safe_name(asset_id)
        ext = os.path.splitext(safe_name(filename))[1]
        key = f"{asset_id}{ext}"
        dest = self.media_dir / key
        tmp = self.media_dir / (key + ".part")
        try:
            with open(tmp, "wb") as f:
                while True:
                    block = file_obj.read(1024 * 256)
                    if not block:
                        break
                    f.write(block)
            if expected_size is not None and \
                    tmp.stat().st_size != int(expected_size):
                raise ValueError(
                    f"truncated upload: received "
                    f"{tmp.stat().st_size} of {expected_size} bytes")
            digest = sha256_file(tmp)
            if checksum and checksum.lower() != digest:
                raise ValueError("checksum mismatch")
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        size = dest.stat().st_size
        self._index[asset_id] = {
            "asset_id": asset_id,
            "filename": safe_name(filename),
            "key": key,
            "size": size,
            "checksum_sha256": digest,
            "meta": meta or {},
        }
        self._save()
        return dest, digest, size

    def update_meta(self, asset_id, meta):
        """Merge metadata into an index entry without touching the file —
        used by Studio's metadata sync (category/character/enabled changes
        must not require re-transferring media)."""
        entry = self.get(asset_id)
        if not entry:
            return None
        entry["meta"] = {**(entry.get("meta") or {}),
                         **(meta or {})}
        self._save()
        return entry

    def get(self, asset_id):
        return self._index.get(safe_name(asset_id))

    def path_for(self, asset_id):
        entry = self.get(asset_id)
        if not entry:
            return None
        p = self.media_dir / entry["key"]
        return p if p.exists() else None

    def list(self):
        return list(self._index.values())

    def delete(self, asset_id):
        entry = self._index.pop(safe_name(asset_id), None)
        if entry:
            (self.media_dir / entry["key"]).unlink(missing_ok=True)
            self._save()
        return bool(entry)
