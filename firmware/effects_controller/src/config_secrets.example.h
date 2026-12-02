// Copy this file to config_secrets.h (gitignored) and fill in values.
// NEVER commit config_secrets.h — credentials must not enter the repo.
#pragma once

#define WIFI_SSID      "YourWiFiSSID"
#define WIFI_PASS      "YourWiFiPassword"
#define DEVICE_NAME    "magicmirror-fx-01"
#define DEVICE_ID      "esp32-fx-01"
#define API_TOKEN      "choose-a-long-random-token"

// Up to 4 outputs; fixed pin table used by apply_config (see README).
// Default bench wiring: data on GPIO18, GPIO19, GPIO23, GPIO27.
#define OUTPUT_PINS_INIT 18, 19, 23, 27
