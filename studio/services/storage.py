"""Media storage abstraction.

Local filesystem backend today; the interface (save/read/delete/open_stream)
maps cleanly onto cloud object storage (S3/GCS) later so the rest of the
application never touches paths directly.
"""

import hashlib
import os
import re
import shutil
from abc import ABC, abstractmethod
from pathlib import Path


class StorageError(Exception):
    pass


def sha256_file(path, chunk=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def safe_filename(name):
    """Strip directories and unsafe characters — traversal prevention."""
    name = os.path.basename(name or "")
    name = re.sub(r"[^A-Za-z0-9._\-]", "_", name)
    return name.strip("._") or "file"


class StorageBackend(ABC):
    @abstractmethod
    def save_stream(self, stream, dest_name): ...
    @abstractmethod
    def path_for(self, key): ...
    @abstractmethod
    def delete(self, key): ...
    @abstractmethod
    def exists(self, key): ...


class LocalStorage(StorageBackend):
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _resolve(self, key):
        key = safe_filename(key)
        p = (self.root / key).resolve()
        if self.root.resolve() not in p.parents and p != self.root.resolve():
            raise StorageError("invalid storage key")
        return p

    def save_stream(self, stream, dest_name):
        """Atomically write a stream into storage via a temp file."""
        dest = self._resolve(dest_name)
        tmp = dest.with_suffix(dest.suffix + ".part")
        with open(tmp, "wb") as f:
            shutil.copyfileobj(stream, f, length=1024 * 256)
        os.replace(tmp, dest)
        return dest_name

    def path_for(self, key):
        return str(self._resolve(key))

    def delete(self, key):
        p = self._resolve(key)
        if p.exists():
            p.unlink()

    def exists(self, key):
        return self._resolve(key).exists()


def get_storage(app=None):
    """Factory: returns the configured storage backend."""
    from flask import current_app

    app = app or current_app
    backend = app.config.get("STORAGE_BACKEND", "local")
    if backend != "local":
        raise StorageError(f"storage backend '{backend}' is not implemented in v0.1")
    return LocalStorage(app.config["STORAGE_DIR"])
