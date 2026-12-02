// Copy to config_secrets.h (gitignored) and fill in — credentials ONLY.
// Hardware defaults live in config_defaults.h (committed); override there.
// REQUIRED: the build fails with #error if any of these is missing.
#pragma once

#define WIFI_SSID      "YourWiFiSSID"      // 2.4 GHz network only
#define WIFI_PASS      "YourWiFiPassword"
#define API_TOKEN      "choose-a-long-random-token"

// Optional overrides (otherwise config_defaults.h values are used):
// #define DEVICE_ID      "esp32-fx-01"
// #define DEVICE_NAME    "magicmirror-fx-01"
// #define DIAG_LED_PIN   2                  // onboard diag LED, if present
