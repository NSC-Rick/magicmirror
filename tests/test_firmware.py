"""Static consistency checks for the ESP32 firmware sources.

These do not compile C++; they guard the config contract so the example
header, defaults header, main.cpp and .gitignore can't silently drift.
"""
import re
from pathlib import Path

FW = Path(__file__).resolve().parent.parent / "firmware" / "effects_controller"
MAIN = (FW / "src" / "main.cpp").read_text()
SECRETS_EX = (FW / "src" / "config_secrets.example.h").read_text()
DEFAULTS = (FW / "src" / "config_defaults.h").read_text()
INI = (FW / "platformio.ini").read_text()
GITIGNORE = (Path(__file__).resolve().parent.parent / ".gitignore").read_text()


def test_secrets_example_defines_all_required_credentials():
    required = set(re.findall(r'#ifndef (\w+)\n#\s*error "config_secrets\.h',
                              MAIN))
    assert required == {"WIFI_SSID", "WIFI_PASS", "API_TOKEN"}
    for macro in required:
        assert f"#define {macro}" in SECRETS_EX


def test_hardware_defaults_live_in_committed_header():
    for macro in ("DEVICE_ID", "DEVICE_NAME", "OUTPUT_PINS_INIT"):
        assert f"#define {macro}" in DEFAULTS
        assert f"#ifndef {macro}" in DEFAULTS      # secrets may override


def test_no_rejected_fastled_or_builtin_apis():
    assert "releaseLeds" not in MAIN
    assert "LED_BUILTIN" not in MAIN
    assert 'String("out") + n' not in MAIN         # SumHelper regression
    assert 'String("out") + i' not in MAIN


def test_deps_pinned_and_secrets_ignored():
    assert "FastLED @ 3.10.10" in INI
    assert "ArduinoJson @ 7.4.3" in INI
    assert "config_secrets.h" in GITIGNORE


def test_diag_led_is_optin():
    assert "DIAG_LED_PIN" in DEFAULTS
    assert "#ifdef DIAG_LED_PIN" in MAIN
    assert 'd["diag_led"]' in MAIN


def test_empty_token_denies_auth():
    assert "strlen(API_TOKEN) == 0) return false" in MAIN
