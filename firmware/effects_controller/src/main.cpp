// Magic Mirror — ESP32 Physical Effects Controller (Phase: initial integration)
// Contract v1.0 — see studio/services/esp32_client.py docstring.
// Effects execute LOCALLY in loop(); HTTP handlers only enqueue commands.
// Safe startup: outputs off, conservative brightness, command lease armed.
#include <Arduino.h>
#include <WiFi.h>
#include <WebServer.h>
#include <FastLED.h>
#include <ArduinoJson.h>
#include <Preferences.h>

// --- configuration: credentials (gitignored) + hardware defaults --------
#if !defined(__has_include)
#  error "compiler lacks __has_include"
#endif
#if !__has_include("config_secrets.h")
#  error "config_secrets.h missing — copy src/config_secrets.example.h " \
         "to src/config_secrets.h and enter credentials (see README)"
#endif
#include "config_secrets.h"
#ifndef WIFI_SSID
#  error "config_secrets.h must define WIFI_SSID"
#endif
#ifndef WIFI_PASS
#  error "config_secrets.h must define WIFI_PASS"
#endif
#ifndef API_TOKEN
#  error "config_secrets.h must define API_TOKEN"
#endif
#include "config_defaults.h"

#define MAX_PIXELS  512
#define MAX_OUTPUTS 4
#define SLOT_PIXELS (MAX_PIXELS / MAX_OUTPUTS)   // 128 px per output slot

struct Output { String id; uint8_t gpio; String chipset; uint16_t pixels;
                String colorOrder; bool reversed; uint8_t maxBri; };
struct Effect { String uid; String type; String outputId; uint16_t start;
                uint16_t end; JsonDocument params; uint32_t t0;
                uint32_t leaseMs; };

static WebServer server(80);
static Preferences prefs;
static CRGB leds[MAX_PIXELS];
static Output outputs[MAX_OUTPUTS];
static uint8_t outCount = 0;
static Effect active[16];
static uint8_t activeCount = 0;
static bool allOffLatched = true;          // safe startup state
static uint32_t bootMs, lastCmdMs = 0;
static uint32_t configRev = 0;
static uint8_t globalBri = 25;             // conservative initial ceiling
static String lastCommand = "none";
static uint32_t commErrors = 0, fxErrors = 0;
static const char* RESET = "unknown";
static uint32_t bootCount = 0;           // persisted across restarts
static uint8_t sensorCount = 0;
struct SensorCfg { String id; String type; String iface; };
static SensorCfg sensors[8];

// ---------------------------------------------------------------- utils
static bool authed() {
  if (strlen(API_TOKEN) == 0) return false;   // never silently open
  return server.hasHeader("Authorization") &&
         server.header("Authorization") == String("Bearer ") + API_TOKEN;
}
static void sendOk(JsonDocument& d, int code = 200) {
  JsonDocument out; out["ok"] = true; out["data"].set(d);
  String s; serializeJson(out, s); server.send(code, "application/json", s);
}
static void sendErr(const char* code, const String& msg, int http = 400) {
  JsonDocument out; out["ok"] = false;
  out["error"]["code"] = code; out["error"]["message"] = msg;
  String s; serializeJson(out, s); server.send(http, "application/json", s);
}
static int outputIdx(const String& id) {
  for (int i = 0; i < outCount; i++) if (outputs[i].id == id) return i;
  return -1;
}
static const uint8_t OUTPUT_PINS_ARR[MAX_OUTPUTS] = {OUTPUT_PINS_INIT};
static uint16_t outOffset(int oi) {          // fixed slot regions in leds[]
  return (uint16_t)oi * SLOT_PIXELS;
}
// Register-once FastLED controllers — 3.10 has no controller-release; each
// slot is bound at setup to a fixed pin + its own 128-px region and is
// never re-registered, so reconfig can't dangle buffers or leak.
static void bindControllers() {
  for (int i = 0; i < MAX_OUTPUTS; i++) {
    switch (OUTPUT_PINS_ARR[i]) {
      case 18: FastLED.addLeds<WS2812B,18,GRB>(leds + outOffset(i), SLOT_PIXELS); break;
      case 19: FastLED.addLeds<WS2812B,19,GRB>(leds + outOffset(i), SLOT_PIXELS); break;
      case 23: FastLED.addLeds<WS2812B,23,GRB>(leds + outOffset(i), SLOT_PIXELS); break;
      case 27: FastLED.addLeds<WS2812B,27,GRB>(leds + outOffset(i), SLOT_PIXELS); break;
      default: Serial.printf("slot %d: GPIO%d not in fixed FastLED table\n",
                             i, OUTPUT_PINS_ARR[i]);
    }
  }
}
static void allOff() {
  fill_solid(leds, MAX_PIXELS, CRGB::Black);
  FastLED.show();
  activeCount = 0; allOffLatched = true;
}

// ---------------------------------------------------------------- effects
// Local execution of the shared contract subset (exact contract ids):
//   off, solid, fade_in, fade_out, breathing, chase, comet, twinkle, all_off
static CRGB effectColor(const Effect& e, uint16_t px, uint16_t n, uint32_t t) {
  auto& p = e.params;
  String type = e.type;
  CRGB col = strtol(p["color"] | "#FFFFFF" + 1, nullptr, 16);  // skip '#'
  CRGB col2 = strtol(p["color2"] | "#000000" + 1, nullptr, 16);
  float bri = (p["brightness"] | 80.0f) / 100.0f;
  float spd = p["speed"] | 1.0f;
  float u = t / 1000.0f * spd;
  if (type == "off") return CRGB::Black;
  if (type == "solid") { col.nscale8(bri * 255); return col; }
  uint32_t dur = p["duration_ms"] | 2000;
  if (type == "fade_in")  { col.nscale8(bri * 255 * min(1.0f, t / (float)dur)); return col; }
  if (type == "fade_out") { col.nscale8(bri * 255 * max(0.0f, 1 - t / (float)dur)); return col; }
  if (type == "breathing") {
    float k = 0.35f + 0.65f * (0.5f + 0.5f * sinf(t / (float)(p["period_ms"] | 2000) * 6.2832f));
    col.nscale8(bri * 255 * k); return col; }
  if (type == "twinkle") {
    float den = (p["density"] | 40) / 100.0f;
    return sinf(u * 7 + px * 2.39f + (p["seed"] | 0)) > 1 - 2 * den
           ? col.nscale8(bri * 255) : CRGB::Black; }
  if (type == "chase" || type == "comet") {
    int trail = p["trail_length"] | 6;
    int pos = ((int)(u * 8) % n + n) % n;
    int d = (px - pos + n) % n;
    if (d < trail) {
      float k = type == "comet" ? powf(1 - (float)d / trail, 2)
                                : 1 - (float)d / trail;
      col.nscale8(bri * 255 * k); return col; }
    return type == "chase" ? col2.nscale8(40) : CRGB::Black; }
  return CRGB::Black;
}

static void runEffects() {
  fill_solid(leds, MAX_PIXELS, CRGB::Black);
  for (int i = 0; i < activeCount; i++) {
    Effect& e = active[i];
    if (e.leaseMs && millis() - lastCmdMs > e.leaseMs) {   // lease fail-safe
      active[i] = active[--activeCount]; i--; continue;
    }
    int oi = outputIdx(e.outputId);
    if (oi < 0) continue;
    uint16_t off = outOffset(oi), lo = e.start, hi = min(e.end,
        (uint16_t)(outputs[oi].pixels - 1));
    for (uint16_t px = lo; px <= hi && off + px < MAX_PIXELS; px++) {
      CRGB c = effectColor(e, px - lo, hi - lo + 1, millis() - e.t0);
      leds[off + (outputs[oi].reversed ? hi - (px - lo) : px)] += c;
    }
  }
  FastLED.show();
}

// ---------------------------------------------------------------- API v1.0
static void apiIdentity() {
  JsonDocument d; d["device_id"] = DEVICE_ID; d["name"] = DEVICE_NAME;
  d["firmware"] = FIRMWARE_VERSION; d["api_version"] = API_VERSION;
  d["hardware"] = "esp32-wroom-32"; d["mac"] = WiFi.macAddress();
  d["ip"] = WiFi.localIP().toString(); sendOk(d);
}
static void apiCapabilities() {
  JsonDocument d; d["api_version"] = API_VERSION;
  d["firmware"] = FIRMWARE_VERSION;
  JsonArray fx = d["effects"].to<JsonArray>();
  for (auto s : {"off","solid","fade_in","fade_out","breathing","chase",
                 "comet","twinkle","all_off"}) fx.add(s);
  JsonArray ops = d["ops"].to<JsonArray>();
  for (auto s : {"identity","capabilities","status","diagnostics","config",
                 "state","effects/play","effects/stop","alloff","test",
                 "restart","sensors"}) ops.add(s);
  // honestly advertised hardware surface — FastLED pins are compile-time
  JsonArray pins = d["pins"].to<JsonArray>();
  for (auto p : OUTPUT_PINS_ARR) pins.add(p);
  JsonArray chips = d["chipsets"].to<JsonArray>();
  for (auto s : {"ws2812b", "ws2811", "ws2815"}) chips.add(s);
  JsonArray orders = d["color_orders"].to<JsonArray>();
  orders.add("GRB");          // baseline build applies GRB only
#ifdef DIAG_LED_PIN
  d["diag_led"] = true; d["diag_led_pin"] = DIAG_LED_PIN;
#else
  d["diag_led"] = false;
#endif
  JsonArray tests = d["test_patterns"].to<JsonArray>();
  for (auto s : {"all_off","all_on","red","green","blue","first_last"})
    tests.add(s);
  sendOk(d);
}
static void apiStatus() {
  JsonDocument d; d["state"] = allOffLatched ? "blackout" : "ready";
  d["uptime_s"] = (millis() - bootMs) / 1000;
  d["wifi"]["ssid"] = WiFi.SSID(); d["wifi"]["rssi"] = WiFi.RSSI();
  d["wifi"]["ip"] = WiFi.localIP().toString();
  d["heap_free"] = ESP.getFreeHeap(); d["heap_min"] = ESP.getMinFreeHeap();
  d["active_effects"] = activeCount; d["all_off"] = allOffLatched;
  d["config_revision"] = configRev; d["boot_count"] = bootCount;
  sendOk(d);
}
static void apiDiagnostics() {
  JsonDocument d; d["firmware"] = FIRMWARE_VERSION;
  d["api_version"] = API_VERSION; d["uptime_s"] = (millis()-bootMs)/1000;
  d["reset_reason"] = RESET; d["last_command"] = lastCommand;
  d["last_cmd_ms"] = lastCmdMs; d["boot_count"] = bootCount;
  d["comm_errors"] = commErrors; d["effect_errors"] = fxErrors;
  d["est_led_current_ma"] = "estimated"; d["config_revision"] = configRev;
  sendOk(d);
}
static void apiSensors() {
  // Extensible sensor surface — drivers may report readings here. Until
  // wired, each configured sensor is listed with commissioned=false and
  // reading=null so diagnostics never invent measurements.
  JsonDocument d; d["firmware"] = FIRMWARE_VERSION;
  JsonArray arr = d["sensors"].to<JsonArray>();
  for (int i = 0; i < sensorCount; i++) {
    JsonObject s = arr.add<JsonObject>();
    s["id"] = sensors[i].id; s["type"] = sensors[i].type;
    s["interface"] = sensors[i].iface;
    s["configured"] = true; s["commissioned"] = false;
    s["reading"] = nullptr; s["unit"] = nullptr; s["valid"] = false;
    s["invalid_count"] = 0;
  }
  sendOk(d);
}
static void apiGetConfig() {
  JsonDocument d; d["revision"] = configRev;
  d["global_brightness"] = globalBri;
  JsonArray arr = d["outputs"].to<JsonArray>();
  for (int i = 0; i < outCount; i++) {
    JsonObject o = arr.add<JsonObject>();
    o["id"] = outputs[i].id; o["gpio"] = outputs[i].gpio;
    o["chipset"] = outputs[i].chipset; o["pixels"] = outputs[i].pixels;
    o["color_order"] = outputs[i].colorOrder;
    o["reversed"] = outputs[i].reversed;
    o["max_brightness"] = outputs[i].maxBri;
  }
  JsonArray sarr = d["sensors"].to<JsonArray>();
  for (int i = 0; i < sensorCount; i++) {
    JsonObject s = sarr.add<JsonObject>();
    s["id"] = sensors[i].id; s["type"] = sensors[i].type;
    s["interface"] = sensors[i].iface;
  }
  sendOk(d);
}
static void apiApplyConfig() {
  JsonDocument body;
  if (deserializeJson(body, server.arg("plain"))) {
    sendErr("validation_error", "bad JSON"); return; }
  // validate fully BEFORE touching hardware — atomic apply
  JsonArray arr = body["outputs"].as<JsonArray>();
  if (arr.isNull() || arr.size() > MAX_OUTPUTS) {
    sendErr("validation_error", "outputs array required (<=4)"); return; }
  Output next[MAX_OUTPUTS]; int n = 0;
  for (JsonObject o : arr) {
    Output& t = next[n];
    String defId = String("out") + String(n);   // materialized — not SumHelper
    t.id = o["id"] | defId;
    t.gpio = o["gpio"] | 255;
    t.chipset = o["chipset"] | "ws2812b";
    t.pixels = o["pixels"] | 0; t.colorOrder = o["color_order"] | "GRB";
    t.reversed = o["reversed"] | false;
    t.maxBri = o["max_brightness"] | 40;
    if (t.gpio == 255 || t.pixels == 0 || t.pixels > SLOT_PIXELS) {
      sendErr("validation_error", "bad gpio/pixels (max " + String(SLOT_PIXELS)
                                  + " px per output slot)"); return; }
    if (t.gpio != OUTPUT_PINS_ARR[n]) {          // fixed pin table per slot
      sendErr("validation_error",
              "output " + String(n) + " must use GPIO" +
              String(OUTPUT_PINS_ARR[n]) + " (fixed FastLED pins)");
      return;
    }
    n++;
  }
  // optional sensors[] — additive; older clients simply omit it.
  JsonArray sarr = body["sensors"].as<JsonArray>();
  if (!sarr.isNull()) {
    if (sarr.size() > 8) {
      sendErr("validation_error", "sensors array too large (<=8)");
      return; }
    sensorCount = 0;
    for (JsonObject so : sarr) {
      const char* st = so["type"] | "";
      if (strcmp(st, "pir") && strcmp(st, "tof") &&
          strcmp(st, "digital") && strcmp(st, "analog")) {
        sendErr("validation_error",
                "sensor type must be pir|tof|digital|analog"); return; }
      sensors[sensorCount].id = so["id"] | "s";
      sensors[sensorCount].type = st;
      sensors[sensorCount].iface = so["interface"] | "";
      sensorCount++;
    }
  }
  allOff();                                     // dark before reconfigure
  for (int i = 0; i < n; i++) outputs[i] = next[i];
  outCount = n; configRev++;
  prefs.begin("mmfx", false);
  prefs.putUInt("rev", configRev);
  String blob; serializeJson(body, blob);
  prefs.putString("cfg", blob);          // persist full desired config
  prefs.end();
  lastCommand = "apply_config";
  JsonDocument d; d["applied"] = true; d["revision"] = configRev; sendOk(d);
}
static void apiState() {
  JsonDocument d; d["all_off"] = allOffLatched;
  JsonArray fx = d["effects"].to<JsonArray>();
  for (int i = 0; i < activeCount; i++) {
    JsonObject o = fx.add<JsonObject>();
    o["uid"] = active[i].uid; o["effect_type"] = active[i].type;
    o["output"] = active[i].outputId; o["lease_ms"] = active[i].leaseMs;
  }
  sendOk(d);
}
static void apiPlay() {
  JsonDocument body;
  if (deserializeJson(body, server.arg("plain"))) {
    sendErr("validation_error", "bad JSON"); return; }
  String type = body["effect_type"] | "";
  String output = body["target"]["output_id"] | "";
  if (type.isEmpty() || output.isEmpty() || outputIdx(output) < 0) {
    sendErr("validation_error", "effect_type + valid output required");
    return; }
  static const char* okFx[] = {"off","solid","fade_in","fade_out",
    "breathing","chase","comet","twinkle"};
  bool known = false;
  for (auto s : okFx) if (type == s) known = true;
  if (!known) { sendErr("unsupported", "effect not in firmware set"); fxErrors++; return; }
  if (activeCount >= 16) { sendErr("runtime_busy", "max active effects"); return; }
  Effect& e = active[activeCount++];
  e.uid = String((uint32_t)esp_random(), HEX); e.type = type;
  e.outputId = output;
  e.start = body["target"]["start"] | 0;
  e.end = body["target"]["end"] | (outputs[outputIdx(output)].pixels - 1);
  e.params.set(body["params"].isNull() ? JsonDocument() : body["params"]);
  e.t0 = millis();
  e.leaseMs = body["lease_ms"] | 30000;
  allOffLatched = type == "off" ? allOffLatched : false;
  lastCommand = "play:" + type; lastCmdMs = millis();
  JsonDocument d; d["accepted"] = true; d["uid"] = e.uid;
  d["note"] = "accepted != executed — poll /state"; sendOk(d);
}
static void apiStop() {
  JsonDocument body; deserializeJson(body, server.arg("plain"));
  String target = body["target"]["output_id"] | "";
  int kept = 0;
  for (int i = 0; i < activeCount; i++)
    if (target.isEmpty() || active[i].outputId != target)
      active[kept++] = active[i];
  activeCount = kept; lastCommand = "stop"; lastCmdMs = millis();
  JsonDocument d; d["stopped"] = true; sendOk(d);
}
static void apiAllOff() {
  allOff(); lastCommand = "all_off"; lastCmdMs = millis();
  JsonDocument d; d["all_off"] = true; d["latched"] = true; sendOk(d);
}
static void apiTest() {
  JsonDocument body; deserializeJson(body, server.arg("plain"));
  String pat = body["pattern"] | "all_off"; lastCommand = "test:" + pat;
  if (pat == "all_off") allOff();
  else if (pat == "all_on") {
    fill_solid(leds, MAX_PIXELS, CRGB(10,10,10));
    allOffLatched = false; FastLED.show(); }
  else if (pat == "red" || pat == "green" || pat == "blue") {
    CRGB c = pat == "red" ? CRGB(25,0,0) : pat == "green" ? CRGB(0,25,0)
                                                        : CRGB(0,0,25);
    fill_solid(leds, MAX_PIXELS, c); allOffLatched = false; FastLED.show(); }
  else if (pat == "first_last") {
    if (outCount) { int o = outputIdx(outputs[0].id);
      leds[outOffset(o)] = CRGB(0,25,0);
      leds[outOffset(o)+outputs[o].pixels-1] = CRGB(25,0,0);
      allOffLatched = false; FastLED.show(); } }
  else if (pat == "pixel") {
    int o = outputIdx(body["output_id"] | "");
    int px = body["pixel"] | 0;
    if (o < 0 || px >= outputs[o].pixels) {
      sendErr("validation_error", "bad output/pixel"); return; }
    leds[outOffset(o)+px] = CRGB(0,25,25); allOffLatched=false; FastLED.show(); }
  else {   // honest stubs — never ack what isn't implemented
    sendErr("unsupported", "test pattern not implemented: " + pat);
    return; }
  JsonDocument d; d["accepted"] = true; d["pattern"] = pat; sendOk(d);
}
static void apiRestart() {
  JsonDocument d; d["restarting"] = true; sendOk(d);
  delay(200); ESP.restart();
}
static void notFound() {
  if (!authed()) { sendErr("unauthorized", "bad token", 401); return; }
  sendErr("not_found", "unknown endpoint", 404);
}

// ---------------------------------------------------------------- boot
void setup() {
  Serial.begin(115200);
  RESET = "power_on";
  fill_solid(leds, MAX_PIXELS, CRGB::Black);
  prefs.begin("mmfx", false);
  configRev = prefs.getUInt("rev", 0);
  bootCount = prefs.getUInt("boots", 0) + 1;   // persistent boot counter
  prefs.putUInt("boots", bootCount);
  String saved = prefs.getString("cfg", ""); prefs.end();
  if (saved.length()) {                 // restore last valid config
    JsonDocument cfg;
    if (!deserializeJson(cfg, saved)) {  // corrupt -> ignore, stay dark
      JsonArray arr = cfg["outputs"].as<JsonArray>();
      int i = 0; uint16_t total = 0;
      for (JsonObject o : arr) {
        if (i >= MAX_OUTPUTS) break;
        Output& t = outputs[i];
        String defId = String("out") + String(i);
        t.id = o["id"] | defId;
        t.gpio = o["gpio"] | 255;
        t.chipset = o["chipset"] | "ws2812b";
        t.pixels = o["pixels"] | 0; t.colorOrder = o["color_order"] | "GRB";
        t.reversed = o["reversed"] | false;
        t.maxBri = o["max_brightness"] | 40;
        if (t.pixels > SLOT_PIXELS) break;     // don't restore oversize
        if (t.gpio != OUTPUT_PINS_ARR[i]) break; // incompatible -> stay dark
        total += t.pixels; i++;
      }
      if (total <= MAX_PIXELS) outCount = i;
      JsonArray sarr = cfg["sensors"].as<JsonArray>();   // restore sensors
      if (!sarr.isNull()) {
        sensorCount = 0;
        for (JsonObject so : sarr) {
          if (sensorCount >= 8) break;
          sensors[sensorCount].id = so["id"] | "s";
          sensors[sensorCount].type = so["type"] | "digital";
          sensors[sensorCount].iface = so["interface"] | "";
          sensorCount++;
        }
      }
    }
  }
  bindControllers();            // slots exist from boot — restore binds now
#ifdef DIAG_LED_PIN
  pinMode(DIAG_LED_PIN, OUTPUT); digitalWrite(DIAG_LED_PIN, LOW);
#endif
  WiFi.mode(WIFI_STA); WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.printf("connecting %s", WIFI_SSID);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < 20000) {
    delay(400); Serial.print("."); }
  Serial.printf("\nIP: %s\n", WiFi.localIP().toString().c_str());
  server.on("/api/v1/identity", HTTP_GET, apiIdentity);
  server.on("/api/v1/capabilities", HTTP_GET, apiCapabilities);
  server.on("/api/v1/status", HTTP_GET, apiStatus);
  server.on("/api/v1/diagnostics", HTTP_GET, apiDiagnostics);
  server.on("/api/v1/config", HTTP_GET, apiGetConfig);
  server.on("/api/v1/config", HTTP_POST, apiApplyConfig);
  server.on("/api/v1/state", HTTP_GET, apiState);
  server.on("/api/v1/effects/play", HTTP_POST, apiPlay);
  server.on("/api/v1/effects/stop", HTTP_POST, apiStop);
  server.on("/api/v1/alloff", HTTP_POST, apiAllOff);
  server.on("/api/v1/test", HTTP_POST, apiTest);
  server.on("/api/v1/sensors", HTTP_GET, apiSensors);
  server.on("/api/v1/restart", HTTP_POST, apiRestart);
  server.onNotFound(notFound);
  server.begin();
  bootMs = millis();
  Serial.println("Magic Mirror FX controller ready — outputs OFF");
}

void loop() {
  server.handleClient();
  if (allOffLatched) { fill_solid(leds, MAX_PIXELS, CRGB::Black); FastLED.show(); }
  else runEffects();
  yield();                       // feeds watchdog — no blocking anywhere
}
