// Non-sensitive hardware defaults — committed to the repository.
// Credentials live ONLY in config_secrets.h (gitignored).
// To override a default, define it before this file is included (or edit).
#pragma once

#ifndef DEVICE_ID
#define DEVICE_ID   "esp32-fx-01"
#endif
#ifndef DEVICE_NAME
#define DEVICE_NAME "magicmirror-fx-01"
#endif

// Fixed FastLED output slots — compile-time pins (see README). Slot i on
// the controller MUST use PINS[i]; advertised via /capabilities.pins.
#ifndef OUTPUT_PINS_INIT
#define OUTPUT_PINS_INIT 18, 19, 23, 27
#endif

// Optional onboard diagnostic LED — define DIAG_LED_PIN to enable.
// NOT assumed present: esp32dev has no LED_BUILTIN guarantee and GPIO2 is
// not safe on every board. Example: #define DIAG_LED_PIN 2
// #define DIAG_LED_PIN 2
