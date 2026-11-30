import os

from runtime.config import Config as RuntimeConfig


def test_runtime_config_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_CONFIG", str(tmp_path / "nonexistent.yaml"))
    monkeypatch.delenv("MM_API_TOKEN", raising=False)
    cfg = RuntimeConfig.load()
    assert cfg.port == 8080
    assert cfg.player == "auto"
    assert cfg.api_token  # ephemeral dev token generated with warning


def test_runtime_config_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_CONFIG", str(tmp_path / "nonexistent.yaml"))
    monkeypatch.setenv("MM_API_TOKEN", "env-token")
    monkeypatch.setenv("MM_PORT", "9090")
    cfg = RuntimeConfig.load()
    assert cfg.api_token == "env-token"
    assert cfg.port == 9090


def test_runtime_config_yaml(tmp_path, monkeypatch):
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(
        "device_id: pi-01\napi_token: yaml-token\norientation: portrait\n"
        "media_dir: " + str(tmp_path / "m").replace("\\", "\\\\") + "\n"
        "log_file: " + str(tmp_path / "l" / "r.log").replace("\\", "\\\\"))
    monkeypatch.setenv("MM_CONFIG", str(cfg_file))
    cfg = RuntimeConfig.load()
    assert cfg.device_id == "pi-01"
    assert cfg.api_token == "yaml-token"
    assert cfg.orientation == "portrait"


def test_runtime_config_no_secret_leak(tmp_path):
    cfg = RuntimeConfig({
        "api_token": "secret", "media_dir": str(tmp_path),
        "log_file": str(tmp_path / "x.log")})
    assert "api_token" not in cfg.to_safe_dict()
