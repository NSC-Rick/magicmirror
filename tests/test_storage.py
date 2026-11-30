import io
import os

import pytest

from studio.services.storage import (LocalStorage, StorageError,
                                     safe_filename, sha256_file)
from runtime.asset_manager import AssetManager


def test_safe_filename_traversal():
    assert safe_filename("../../etc/passwd") == "passwd"
    assert safe_filename("..\\..\\win.ini") == "win.ini"
    assert safe_filename("normal file.mp4") == "normal_file.mp4"
    assert safe_filename("") == "file"


def test_local_storage_atomic_save(tmp_path):
    s = LocalStorage(tmp_path)
    s.save_stream(io.BytesIO(b"data-1"), "a.bin")
    assert (tmp_path / "a.bin").read_bytes() == b"data-1"
    assert not (tmp_path / "a.bin.part").exists()
    digest = sha256_file(tmp_path / "a.bin")
    assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)


def test_local_storage_traversal_blocked(tmp_path):
    s = LocalStorage(tmp_path)
    s.save_stream(io.BytesIO(b"x"), "../../evil.bin")
    assert not (tmp_path.parent / "evil.bin").exists()
    assert s.exists("evil.bin")


def test_asset_manager_store_and_index(tmp_path):
    am = AssetManager(tmp_path)
    dest, digest, size = am.store(io.BytesIO(b"hello"), "a1", "f.mp4",
                                  meta={"name": "f"})
    assert size == 5 and dest.exists()
    assert am.get("a1")["checksum_sha256"] == digest
    assert am.path_for("a1") == dest

    # checksum mismatch → file rejected, not indexed
    with pytest.raises(ValueError):
        am.store(io.BytesIO(b"bad"), "a2", "f.mp4", checksum="0" * 64)
    assert am.get("a2") is None
    assert not (tmp_path / "a2.mp4").exists()

    assert len(am.list()) == 1
    assert am.delete("a1") is True
    assert am.path_for("a1") is None
