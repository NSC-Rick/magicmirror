"""Shared domain constants for Magic Mirror Studio and Runtime.

Both applications import from this module so state names, categories and
action vocabularies never drift between Studio and Runtime.
"""

# ---------------------------------------------------------------------------
# Runtime state machine
# ---------------------------------------------------------------------------

STATE_INITIALIZING = "INITIALIZING"
STATE_DORMANT = "DORMANT"
STATE_AWAKENING = "AWAKENING"
STATE_GREETING = "GREETING"
STATE_IDLE = "IDLE"
STATE_LISTENING = "LISTENING"
STATE_ACKNOWLEDGING = "ACKNOWLEDGING"
STATE_THINKING = "THINKING"
STATE_SPEAKING = "SPEAKING"
STATE_REACTING = "REACTING"
STATE_DEPARTING = "DEPARTING"
STATE_MAINTENANCE = "MAINTENANCE"
STATE_ERROR = "ERROR"

RUNTIME_STATES = [
    STATE_INITIALIZING,
    STATE_DORMANT,
    STATE_AWAKENING,
    STATE_GREETING,
    STATE_IDLE,
    STATE_LISTENING,
    STATE_ACKNOWLEDGING,
    STATE_THINKING,
    STATE_SPEAKING,
    STATE_REACTING,
    STATE_DEPARTING,
    STATE_MAINTENANCE,
    STATE_ERROR,
]

# Valid transitions. A transition not listed here is rejected by the runtime
# state machine. ERROR is reachable from every state; DORMANT is always a
# legal recovery target.
TRANSITIONS = {
    STATE_INITIALIZING: [STATE_DORMANT, STATE_MAINTENANCE, STATE_ERROR],
    STATE_DORMANT: [STATE_AWAKENING, STATE_MAINTENANCE],
    STATE_AWAKENING: [STATE_GREETING, STATE_IDLE, STATE_DORMANT],
    STATE_GREETING: [STATE_IDLE, STATE_LISTENING, STATE_DORMANT],
    STATE_IDLE: [
        STATE_LISTENING,
        STATE_GREETING,
        STATE_DEPARTING,
        STATE_DORMANT,
        STATE_MAINTENANCE,
    ],
    STATE_LISTENING: [
        STATE_ACKNOWLEDGING,
        STATE_THINKING,
        STATE_SPEAKING,
        STATE_IDLE,
        STATE_DEPARTING,
        STATE_DORMANT,
    ],
    STATE_ACKNOWLEDGING: [STATE_THINKING, STATE_SPEAKING, STATE_LISTENING, STATE_DORMANT],
    STATE_THINKING: [STATE_SPEAKING, STATE_REACTING, STATE_LISTENING, STATE_DORMANT],
    STATE_SPEAKING: [STATE_LISTENING, STATE_IDLE, STATE_DEPARTING, STATE_DORMANT],
    STATE_REACTING: [STATE_LISTENING, STATE_IDLE, STATE_SPEAKING, STATE_DORMANT],
    STATE_DEPARTING: [STATE_DORMANT],
    STATE_MAINTENANCE: [STATE_DORMANT, STATE_AWAKENING],
    # ERROR may return to DORMANT for recovery.
    STATE_ERROR: [STATE_DORMANT, STATE_INITIALIZING],
}

# Every state may fall into ERROR.
for _state in RUNTIME_STATES:
    if _state != STATE_ERROR and STATE_ERROR not in TRANSITIONS[_state]:
        TRANSITIONS[_state].append(STATE_ERROR)

# States that represent "something is actively engaging the guest".
ACTIVE_STATES = [
    STATE_AWAKENING,
    STATE_GREETING,
    STATE_LISTENING,
    STATE_ACKNOWLEDGING,
    STATE_THINKING,
    STATE_SPEAKING,
    STATE_REACTING,
    STATE_DEPARTING,
]

# ---------------------------------------------------------------------------
# Media
# ---------------------------------------------------------------------------

ASSET_TYPE_VIDEO = "video"
ASSET_TYPE_AUDIO = "audio"
ASSET_TYPE_IMAGE = "image"
ASSET_TYPE_CHARACTER_REFERENCE = "character_reference"
ASSET_TYPE_SOUND_EFFECT = "sound_effect"

ASSET_TYPES = [
    ASSET_TYPE_VIDEO,
    ASSET_TYPE_AUDIO,
    ASSET_TYPE_IMAGE,
    ASSET_TYPE_CHARACTER_REFERENCE,
    ASSET_TYPE_SOUND_EFFECT,
]

MEDIA_CATEGORY_AWAKENING = "awakening"
MEDIA_CATEGORY_EMERGENCE = "emergence"
MEDIA_CATEGORY_INTRODUCTION = "introduction"
MEDIA_CATEGORY_GREETING = "greeting"
MEDIA_CATEGORY_IDLE = "idle"
MEDIA_CATEGORY_LISTENING = "listening"
MEDIA_CATEGORY_ACKNOWLEDGMENT = "acknowledgment"
MEDIA_CATEGORY_THINKING = "thinking"
MEDIA_CATEGORY_EXTENDED_WAITING = "extended_waiting"
MEDIA_CATEGORY_SPEAKING = "speaking"
MEDIA_CATEGORY_REACTION = "reaction"
MEDIA_CATEGORY_SPECIAL_EFFECT = "special_effect"
MEDIA_CATEGORY_CLARIFICATION = "clarification"
MEDIA_CATEGORY_ERROR = "error_fallback"
MEDIA_CATEGORY_FAREWELL = "farewell"
MEDIA_CATEGORY_DEPARTURE = "departure"

MEDIA_CATEGORIES = [
    MEDIA_CATEGORY_AWAKENING,
    MEDIA_CATEGORY_EMERGENCE,
    MEDIA_CATEGORY_INTRODUCTION,
    MEDIA_CATEGORY_GREETING,
    MEDIA_CATEGORY_IDLE,
    MEDIA_CATEGORY_LISTENING,
    MEDIA_CATEGORY_ACKNOWLEDGMENT,
    MEDIA_CATEGORY_THINKING,
    MEDIA_CATEGORY_EXTENDED_WAITING,
    MEDIA_CATEGORY_SPEAKING,
    MEDIA_CATEGORY_REACTION,
    MEDIA_CATEGORY_SPECIAL_EFFECT,
    MEDIA_CATEGORY_CLARIFICATION,
    MEDIA_CATEGORY_ERROR,
    MEDIA_CATEGORY_FAREWELL,
    MEDIA_CATEGORY_DEPARTURE,
]

# -- Character Control Center presentation (MM-020+) ------------------------
#
# Presentation metadata for the canonical MEDIA_CATEGORIES list. The Control
# Center generates its grouped category controls from this table — never a
# separate hardcoded list. Categories added to MEDIA_CATEGORIES without an
# entry here still appear: category_presentation() falls back to the
# "other" group with a derived label.

CATEGORY_GROUP_ARRIVAL = "arrival"
CATEGORY_GROUP_INTERACTION = "interaction"
CATEGORY_GROUP_SPECIAL = "special"
CATEGORY_GROUP_FAREWELL = "farewell"
CATEGORY_GROUP_OTHER = "other"

MEDIA_CATEGORY_GROUPS = [
    {"id": CATEGORY_GROUP_ARRIVAL, "label": "Arrival & Introduction",
     "order": 10},
    {"id": CATEGORY_GROUP_INTERACTION, "label": "Character Interaction",
     "order": 20},
    {"id": CATEGORY_GROUP_SPECIAL, "label": "Special Animations",
     "order": 30},
    {"id": CATEGORY_GROUP_FAREWELL, "label": "Farewell & Departure",
     "order": 40},
    {"id": CATEGORY_GROUP_OTHER, "label": "Other", "order": 90},
]

MEDIA_CATEGORY_PRESENTATION = {
    MEDIA_CATEGORY_AWAKENING: {
        "label": "Awakening", "icon": "◐", "group": CATEGORY_GROUP_ARRIVAL,
        "order": 10},
    MEDIA_CATEGORY_EMERGENCE: {
        "label": "Emergence", "icon": "◍", "group": CATEGORY_GROUP_ARRIVAL,
        "order": 20},
    MEDIA_CATEGORY_INTRODUCTION: {
        "label": "Introduction", "icon": "▸", "group": CATEGORY_GROUP_ARRIVAL,
        "order": 30},
    MEDIA_CATEGORY_GREETING: {
        "label": "Greeting", "icon": "◉", "group": CATEGORY_GROUP_ARRIVAL,
        "order": 40},
    MEDIA_CATEGORY_IDLE: {
        "label": "Idle", "icon": "◌", "group": CATEGORY_GROUP_INTERACTION,
        "order": 10},
    MEDIA_CATEGORY_LISTENING: {
        "label": "Listening", "icon": "◔", "group": CATEGORY_GROUP_INTERACTION,
        "order": 20},
    MEDIA_CATEGORY_ACKNOWLEDGMENT: {
        "label": "Acknowledgment", "icon": "◆",
        "group": CATEGORY_GROUP_INTERACTION, "order": 30},
    MEDIA_CATEGORY_THINKING: {
        "label": "Thinking", "icon": "◇", "group": CATEGORY_GROUP_INTERACTION,
        "order": 40},
    MEDIA_CATEGORY_EXTENDED_WAITING: {
        "label": "Extended Waiting", "icon": "◷",
        "group": CATEGORY_GROUP_INTERACTION, "order": 50},
    MEDIA_CATEGORY_SPEAKING: {
        "label": "Speaking", "icon": "▶", "group": CATEGORY_GROUP_INTERACTION,
        "order": 60},
    MEDIA_CATEGORY_REACTION: {
        "label": "Reaction", "icon": "⚡", "group": CATEGORY_GROUP_INTERACTION,
        "order": 70},
    MEDIA_CATEGORY_CLARIFICATION: {
        "label": "Clarification", "icon": "◈",
        "group": CATEGORY_GROUP_INTERACTION, "order": 80},
    MEDIA_CATEGORY_SPECIAL_EFFECT: {
        "label": "Special Effect", "icon": "✦", "group": CATEGORY_GROUP_SPECIAL,
        "order": 10},
    MEDIA_CATEGORY_ERROR: {
        "label": "Error Fallback", "icon": "⚠", "group": CATEGORY_GROUP_SPECIAL,
        "order": 20},
    MEDIA_CATEGORY_FAREWELL: {
        "label": "Farewell", "icon": "◑", "group": CATEGORY_GROUP_FAREWELL,
        "order": 10},
    MEDIA_CATEGORY_DEPARTURE: {
        "label": "Departure", "icon": "◕", "group": CATEGORY_GROUP_FAREWELL,
        "order": 20},
}


def category_presentation(category):
    """Presentation metadata for a canonical media category. Unknown/new
    categories get sensible defaults so they automatically appear in the
    Character Control Center under the 'other' group."""
    meta = MEDIA_CATEGORY_PRESENTATION.get(category)
    if meta:
        return {"id": category, **meta}
    return {
        "id": category,
        "label": category.replace("_", " ").title(),
        "icon": "◌",
        "group": CATEGORY_GROUP_OTHER,
        "order": 50,
    }


def control_center_sections():
    """Ordered groups → ordered categories, generated from the canonical
    MEDIA_CATEGORIES list. Groups with no categories are omitted."""
    groups = []
    for g in MEDIA_CATEGORY_GROUPS:
        cats = [category_presentation(c) for c in MEDIA_CATEGORIES
                if category_presentation(c)["group"] == g["id"]]
        if cats:
            cats.sort(key=lambda c: c["order"])
            groups.append({**g, "categories": cats})
    return groups

ALLOWED_UPLOAD_EXTENSIONS = {
    "video": {".mp4", ".m4v", ".webm", ".mov"},
    "audio": {".mp3", ".wav", ".ogg", ".m4a", ".flac"},
    "image": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"},
}
ALLOWED_EXTENSIONS = set().union(*ALLOWED_UPLOAD_EXTENSIONS.values())

ORIENTATIONS = ["landscape", "portrait"]

# ---------------------------------------------------------------------------
# Character response library categories
# ---------------------------------------------------------------------------

RESPONSE_CATEGORIES = [
    "greeting",
    "acknowledgment",
    "thinking",
    "extended_processing",
    "clarification",
    "error",
    "service_unavailable",
    "farewell",
]

# ---------------------------------------------------------------------------
# Experience Designer actions
# ---------------------------------------------------------------------------

ACTION_PLAY_VIDEO = "play_video"
ACTION_PLAY_AUDIO = "play_audio"
ACTION_WAIT = "wait"
ACTION_SET_VOLUME = "set_volume"
ACTION_SET_STATE = "set_state"
ACTION_BLACK = "black"
ACTION_LOOP_MEDIA = "loop_media"
ACTION_STOP = "stop_sequence"

EXPERIENCE_ACTIONS = [
    ACTION_PLAY_VIDEO,
    ACTION_PLAY_AUDIO,
    ACTION_WAIT,
    ACTION_SET_VOLUME,
    ACTION_SET_STATE,
    ACTION_BLACK,
    ACTION_LOOP_MEDIA,
    ACTION_STOP,
]

# Actions that reference a media asset via params.asset_id
MEDIA_ACTIONS = {ACTION_PLAY_VIDEO, ACTION_PLAY_AUDIO, ACTION_LOOP_MEDIA}

# ---------------------------------------------------------------------------
# Event log
# ---------------------------------------------------------------------------

EVENT_TYPES = [
    "studio_startup",
    "runtime_startup",
    "device_connected",
    "device_disconnected",
    "asset_upload",
    "asset_transfer",
    "checksum_verified",
    "playback_started",
    "playback_completed",
    "playback_stopped",
    "state_transition",
    "character_selected",
    "experience_executed",
    "simulated_event",
    "api_error",
    "runtime_error",
]

SEVERITIES = ["debug", "info", "warning", "error"]

EVENT_TYPES += [
    "playback_failed",
    "playback_progress",
    "maintenance_mode",
    "screenshot_captured",
    "esp32_event",
    "esp32_command",
    "animation_step",
    "display_config_changed",
]

# ---------------------------------------------------------------------------
# Character animation engine
# ---------------------------------------------------------------------------

ANIMATION_CATEGORIES = [
    "dormant",
    "awakening",
    "idle",
    "listening",
    "thinking",
    "speaking",
    "reaction",
    "farewell",
    "sleeping",
    "ambient",
]

# Selection strategies for picking a media asset within a category
SELECTION_MODES = ["sequential", "random", "weighted_random"]

# Transition types between animation clips
TRANSITION_DIRECT = "direct_cut"
TRANSITION_MATCHED = "matched_frame"
TRANSITION_FADE_BLACK = "fade_black"
TRANSITION_CROSSFADE = "crossfade"
TRANSITION_TYPES = [
    TRANSITION_DIRECT,
    TRANSITION_MATCHED,
    TRANSITION_FADE_BLACK,
    TRANSITION_CROSSFADE,
]

# Default character lifecycle — maps animation categories onto the existing
# runtime state machine. "next" fires on clip completion; a category absent
# from a character's library falls back to `fallback` (or is skipped).
ANIMATION_LIFECYCLE = {
    STATE_AWAKENING: {"category": "awakening", "next": STATE_IDLE,
                      "interruptible": False},
    STATE_GREETING: {"category": "speaking", "next": STATE_IDLE,
                     "interruptible": True},
    STATE_IDLE: {"category": "idle", "next": None,
                 "loop": True, "interruptible": True},
    STATE_LISTENING: {"category": "listening", "next": None,
                      "loop": True, "interruptible": True},
    STATE_ACKNOWLEDGING: {"category": "reaction", "next": STATE_THINKING,
                          "interruptible": True},
    STATE_THINKING: {"category": "thinking", "next": None,
                     "loop": True, "interruptible": True},
    STATE_SPEAKING: {"category": "speaking", "next": STATE_LISTENING,
                     "interruptible": True},
    STATE_REACTING: {"category": "reaction", "next": STATE_IDLE,
                     "interruptible": True},
    STATE_DEPARTING: {"category": "farewell", "next": STATE_DORMANT,
                      "interruptible": False},
}

# Fallback chain when a category has no media: try these, else black.
ANIMATION_FALLBACKS = {
    "listening": ["idle"],
    "thinking": ["idle"],
    "reaction": ["idle"],
    "speaking": ["idle"],
    "farewell": ["sleeping", "idle"],
    "sleeping": ["dormant"],
    "ambient": ["idle"],
    "awakening": ["idle"],
    "idle": ["dormant"],
    "dormant": [],
}

# ---------------------------------------------------------------------------
# Display management
# ---------------------------------------------------------------------------

SCALING_MODES = ["fit", "fill", "stretch"]
ORIENTATION_DEGREES = [0, 90, 180, 270]
POSITIONING_MODES = ["filter", "bake"]

DISPLAY_DEFAULTS = {
    "scaling_mode": "fit",
    "scale_percent": 100,      # 50-150
    "offset_x": 0,             # -500..500 px
    "offset_y": 0,             # -500..500 px
    "orientation_degrees": 0,
    "fullscreen": True,
    "hide_cursor": True,
    "background_color": "#000000",
    "transition": TRANSITION_DIRECT,
    "persistent_underlay": True,  # black underlay window covers vout gaps
    # "filter": VLC video-filter canvas (instant, depends on the VLC filter
    # chain executing — v0.6.3 proved unreliable on the physical Pi).
    # "bake": pre-render each clip onto a display-res canvas via ffmpeg
    # (deterministic pixels, immune to VLC filter-chain issues; first play
    # per asset+geometry transcodes — cached afterwards).
    # baked canvas is the default for NEW configs (deterministic pixels,
    # immune to VLC filter-chain issues). Configs that explicitly stored
    # "filter" keep it — stored values always win over this default.
    "positioning_mode": "bake",
    # v0.6.8 dual-player handoff + frame hold. Default OFF: legacy
    # single-player stop->play (v0.6.7) is the physically validated
    # baseline — seamless stays opt-in until it passes commissioning.
    "seamless_transitions": False,
}

DISPLAY_LIMITS = {
    "scale_percent": (50, 150),
    # Offsets are dynamically limited to ±display dimension per axis when
    # the logical resolution is known (see display.offset_limits). These
    # are the absolute sanity bounds for unknown-dimension cases only —
    # wide enough for any real display (8K).
    "offset_x": (-8192, 8192),
    "offset_y": (-8192, 8192),
}

# ---------------------------------------------------------------------------
# Playback lifecycle
# ---------------------------------------------------------------------------

PB_RECEIVED = "received"
PB_VALIDATED = "validated"
PB_STARTING = "starting"
PB_ACTIVE = "active"
PB_PAUSED = "paused"
PB_COMPLETED = "completed"
PB_STOPPED = "stopped"
PB_FAILED = "failed"
PB_STALLED = "stalled"   # media executor deadlocked in a native call —
                          # unrecoverable in-process (v0.9.0-rc.2)

PLAYBACK_STATUSES = [
    PB_RECEIVED, PB_VALIDATED, PB_STARTING, PB_ACTIVE, PB_PAUSED,
    PB_COMPLETED, PB_STOPPED, PB_FAILED, PB_STALLED,
]

# Seamless media transitions (v0.6.8) — dual-player handoff + frame hold.
MEDIA_END_HOLD_EARLY_MS = 450    # pause this far before EOF to hold last frame
MEDIA_END_HOLD_S = 1.5           # max wait for a follow-up play before black
POSITION_EVENT_SLACK_MS = 800    # decode+event latency allowance on the
                                 # position-ownership bound: a live item's
                                 # reported position can never exceed its
                                 # start offset + real elapsed playback —
                                 # anything larger is the outgoing item's
                                 # clock residue, not this item's truth
MEDIA_SWAP_VOUT_GRACE_S = 0.8    # wait for incoming vout after 'playing'
                                 # before releasing the outgoing frame —
                                 # 'playing' precedes the mapped frame by
                                 # decode-init latency (worst cold-boot),
                                 # committing on it exposes black mid-swap
MEDIA_SWAP_TIMEOUT_S = 2.5       # failsafe: release outgoing player if the
                                 # incoming vout never maps

# ---------------------------------------------------------------------------
# ESP32 coprocessor (simulated in v0.2)
# ---------------------------------------------------------------------------

ESP32_ZONE_GLASS = "glass_leds"   # addressable micro-LEDs on the mirror glass
ESP32_ZONE_HALO = "halo"          # rear ambient halo lighting
ESP32_ZONES = [ESP32_ZONE_GLASS, ESP32_ZONE_HALO]

ESP32_EVENTS = [
    "presence_detected",
    "presence_cleared",
    "motion_detected",
    "ambient_light_changed",
    "button_pressed",
]

ESP32_COMMANDS = [
    "set_scene",
    "set_brightness",
    "set_color",
    "start_effect",
    "stop_effect",
    "lighting_dormant",
]

# ---------------------------------------------------------------------------
# Audio subsystem (v0.5)
# ---------------------------------------------------------------------------

# Logical buses — independent of physical speaker/output configuration.
AUDIO_BUS_MASTER = "master"
AUDIO_BUS_VOICE = "character_voice"
AUDIO_BUS_MEDIA = "character_media"
AUDIO_BUS_AMBIENCE = "ambience"
AUDIO_BUS_SFX = "sound_effects"
AUDIO_BUS_MUSIC = "music"

AUDIO_BUSES = [
    AUDIO_BUS_MASTER, AUDIO_BUS_VOICE, AUDIO_BUS_MEDIA,
    AUDIO_BUS_AMBIENCE, AUDIO_BUS_SFX, AUDIO_BUS_MUSIC,
]

# Buses that are ducked when character dialogue speaks (default policy).
AUDIO_DUCKABLE_BUSES = [AUDIO_BUS_AMBIENCE, AUDIO_BUS_MUSIC,
                        AUDIO_BUS_SFX, AUDIO_BUS_MEDIA]

AUDIO_BUS_LABELS = {
    AUDIO_BUS_MASTER: "Master",
    AUDIO_BUS_VOICE: "Character Voice",
    AUDIO_BUS_MEDIA: "Character Media",
    AUDIO_BUS_AMBIENCE: "Ambience",
    AUDIO_BUS_SFX: "Sound Effects",
    AUDIO_BUS_MUSIC: "Music",
}

# First runtime release exposing the /audio/* surface — older live
# runtimes are marked audio-incompatible in Studio pickers.
AUDIO_MIN_RUNTIME_VERSION = "0.5.0"

# ---------------------------------------------------------------------------
# Guest Interaction Engine (Sprint 7 / v0.7)
# ---------------------------------------------------------------------------

# Versioned shared interaction contract — bump on cue/event changes.
# 1.1.0: response classification — interaction.arm/await accept a
# params.responses spec; classified/unrecognized terminal events.
# 1.2.0: interaction.calibrate cue — experience-driven ambient
# calibration (async, quiet-room qualified, bounded timeout, prior
# calibration preserved on failure/cancel).
INTERACTION_CONTRACT_VERSION = "1.2.0"

# First runtime release exposing the /interaction/* surface.
INTERACTION_MIN_RUNTIME_VERSION = "0.7.0"

INTERACTION_STATES = [
    "idle", "armed", "listening", "speech_active",
    "end_of_speech_candidate", "response_complete",
    "unrecognized", "timeout", "cancelled", "error",
]

INTERACTION_EVENTS = [
    "interaction.armed", "interaction.listening",
    "interaction.speech_started", "interaction.speech_ended",
    "interaction.response_complete", "interaction.classified",
    "interaction.unrecognized", "interaction.timeout",
    "interaction.cancelled", "interaction.error",
    "interaction.device",
    # ambient calibration (contract 1.2.0)
    "interaction.calibration_started",
    "interaction.calibration_progress",
    "interaction.calibration_retry",
    "interaction.calibration_retry_wait_over",
    "interaction.calibration_completed",
    "interaction.calibration_failed",
    "interaction.calibration_cancelled",
]

# Declarative response-classification spec carried on
# interaction.arm / interaction.await cue params. Categories map a
# name to a phrase list; matching reuses the speech rule strategies.
INTERACTION_RESPONSE_MATCHES = ["exact", "contains", "fuzzy"]

INTERACTION_RESPONSE_DEFAULTS = {
    "match": "contains",
    "fuzzy_threshold": 0.8,
    "confidence_min": None,
    "timeout_s": None,          # falls back to response_timeout_s
}

AUDIO_CATEGORIES = [
    "character_dialogue", "character_vocalization", "ambient_soundscape",
    "awakening_effect", "departure_effect", "reaction_effect",
    "environmental_effect", "mechanical_effect", "magical_effect",
    "horror_effect", "music", "system_tone",
]

# ---------------------------------------------------------------------------
# Speech Recognition Engine (Sprint 8 / v0.8) — offline ASR + voice activation
# ---------------------------------------------------------------------------

# Versioned shared speech contract — bump on mode/event/rule changes.
# 1.1.0: interaction mode implemented — session-scoped response
# recognition (begin_interaction/end_interaction).
# 1.2.0: experience groups on activation rules — ordered/random
# summoning sequences with encounter history, cooldowns and the
# theatrical-unavailable experience; sequence lifecycle events.
SPEECH_CONTRACT_VERSION = "1.2.0"

# First runtime release exposing the /speech/* surface.
SPEECH_MIN_RUNTIME_VERSION = "0.8.0"

# Recognition operating modes — Runtime-owned transitions only.
SPEECH_MODE_DISABLED = "disabled"        # recognition off
SPEECH_MODE_MONITOR = "monitor"          # transcribe, never activate
SPEECH_MODE_ARMED = "armed"              # evaluate activation rules
SPEECH_MODE_INTERACTION = "interaction"  # reserved: per-experience ASR
SPEECH_MODE_SUSPENDED = "suspended"      # operator-inhibited

SPEECH_MODES = [
    SPEECH_MODE_DISABLED,
    SPEECH_MODE_MONITOR,
    SPEECH_MODE_ARMED,
    SPEECH_MODE_INTERACTION,
    SPEECH_MODE_SUSPENDED,
]

# Modes in which frames flow to the recognizer.
SPEECH_RECOGNIZING_MODES = (
    SPEECH_MODE_MONITOR, SPEECH_MODE_ARMED, SPEECH_MODE_INTERACTION)

SPEECH_MATCH_STRATEGIES = ["exact", "contains", "fuzzy"]

SPEECH_EVENTS = [
    "speech.started", "speech.ended",
    "speech.recognition.partial", "speech.recognition.final",
    "speech.activation.matched", "speech.activation.rejected",
    "speech.recognition.error",
    "speech.mode_changed", "speech.inhibited", "speech.resumed",
    "speech.interaction.session_started",
    "speech.interaction.session_ended",
    "speech.interaction.matched", "speech.interaction.unmatched",
    # experience sequencing (contract 1.2.0)
    "speech.sequence_updated", "speech.sequence_reset",
]

# Conservative startup ceilings (percent).
AUDIO_DEFAULT_MASTER = 60
AUDIO_MAX_OUTPUT = 90

# Example lighting scene names used by character lighting cues
LIGHTING_SCENES = [
    "off", "ambient_glow", "awaken_ramp", "idle_pulse", "attentive",
    "thinking_pulse", "speak_effect", "farewell_fade", "service",
]

# ---------------------------------------------------------------------------
# API error codes (shared contract between Studio and Runtime)
# ---------------------------------------------------------------------------

ERR_UNAUTHORIZED = "unauthorized"
ERR_VALIDATION = "validation_error"
ERR_NOT_FOUND = "not_found"
ERR_CONFLICT = "conflict"
ERR_DUPLICATE_COMMAND = "duplicate_command"
ERR_INVALID_STATE = "invalid_state_transition"
ERR_ASSET_MISSING = "asset_missing"
ERR_CHECKSUM_MISMATCH = "checksum_mismatch"
ERR_PAYLOAD_TOO_LARGE = "payload_too_large"
ERR_INTERNAL = "internal_error"
ERR_BUSY = "runtime_busy"
ERR_UNSUPPORTED = "unsupported"
ERR_CAPTURE_FAILED = "capture_failed"
ERR_MAINTENANCE = "in_maintenance_mode"

API_VERSION = "v1"

RENDERING_MODES = [
    "prerecorded",
    "audio_reactive",
    "cloud_lipsync",
    "local_lipsync",
    "procedural",
]

APP_NAME = "Magic Mirror Studio"
APP_SUBTITLE = "Interactive Character Platform"
RUNTIME_NAME = "Magic Mirror Runtime"
VERSION = "0.9.0"

# ---------------------------------------------------------------------------
# Appliance Mode & Operational Resilience (v0.9)
# ---------------------------------------------------------------------------

APPLIANCE_CONTRACT_VERSION = "1.0.0"
APPLIANCE_MIN_RUNTIME_VERSION = "0.9.0"

APPLIANCE_MODES = ["development", "appliance"]

# Readiness component statuses.
READINESS_STATUSES = ["ok", "degraded", "failed", "skipped"]

# Network monitor states (mirrors nmcli STATE vocabulary).
NETWORK_STATES = ["connected", "connected_site", "connecting",
                  "disconnected", "asleep", "unknown"]

# Lifecycle/network/readiness diagnostic event types appended to the
# runtime journal + SHDE event stream.
RESILIENCE_EVENTS = [
    "runtime_boot", "runtime_exit", "runtime_heartbeat_stale",
    "network_offline", "network_online",
    "display_geometry_changed", "display_unavailable",
    "readiness_changed",
]


# ---------------------------------------------------------------------------
# Lighting Lab — shared contract (Studio <-> future controller/firmware)
#
# Effect definitions are declarative so an ESP32 build can execute the same
# parameter schema without browser-specific code. Units/ranges are fixed:
#   brightness  0-100 (percent; global/per-zone caps still apply)
#   speed       0.1-10 (multiplier; 1.0 = nominal effect rate)
#   density     0-100 (percent of pixels active for scatter effects)
#   duration_ms, transition_ms  milliseconds (0 = use effect default)
#   trail_length  integer pixels
#   color       #RRGGBB hex; palette = list of hex strings
#   direction   cw | ccw | in | out | up | down | forward | reverse
#   seed        int; same seed reproduces the same scatter pattern
# ---------------------------------------------------------------------------

LIGHTING_API_VERSION = "1.0"

LIGHTING_ZONE_LAYOUTS = ["perimeter", "scatter", "linear", "grid"]
LIGHTING_COLOR_MODES = ["rgb", "rgbw", "mono"]
LIGHTING_DIRECTIONS = ["cw", "ccw", "in", "out", "up", "down",
                       "forward", "reverse"]
LIGHTING_COMPLETION = ["hold", "blackout", "stop"]

_LIGHT_PARAM_DEFS = {
    "color":        {"type": "color", "default": "#FFFFFF", "label": "Color"},
    "color2":       {"type": "color", "default": "#000000", "label": "Color 2"},
    "brightness":   {"type": "number", "min": 0, "max": 100, "default": 80,
                     "unit": "%", "label": "Brightness"},
    "speed":        {"type": "number", "min": 0.1, "max": 10, "default": 1.0,
                     "unit": "x", "step": 0.1, "label": "Speed"},
    "density":      {"type": "number", "min": 0, "max": 100, "default": 40,
                     "unit": "%", "label": "Density"},
    "duration_ms":  {"type": "number", "min": 0, "max": 600000, "default": 0,
                     "unit": "ms", "step": 100, "label": "Duration"},
    "transition_ms": {"type": "number", "min": 0, "max": 30000, "default": 0,
                      "unit": "ms", "step": 50, "label": "Transition"},
    "trail_length": {"type": "number", "min": 1, "max": 512, "default": 6,
                     "unit": "px", "label": "Trail length"},
    "direction":    {"type": "select", "options": LIGHTING_DIRECTIONS,
                     "default": "cw", "label": "Direction"},
    "palette":      {"type": "palette", "default": ["#FFFFFF"],
                     "label": "Palette"},
    "seed":         {"type": "number", "min": 0, "max": 999999, "default": 0,
                     "unit": "", "label": "Random seed"},
    "period_ms":    {"type": "number", "min": 50, "max": 60000, "default": 2000,
                     "unit": "ms", "step": 50, "label": "Period"},
}


def _ep(*keys):
    return [{"key": k, **_LIGHT_PARAM_DEFS[k]} for k in keys]


# needs_pixels: True requires an individually addressable zone; effects
# marked False degrade gracefully to a group-controlled zone (e.g.
# brightness-only twinkle). Studio validation refuses needs_pixels
# effects on non-addressable zones rather than silently substituting.
LIGHTING_EFFECTS = {
    # -- basic -------------------------------------------------------------
    "off":              {"label": "Off", "group": "basic",
                         "needs_pixels": False, "params": []},
    "solid":            {"label": "Solid", "group": "basic",
                         "needs_pixels": False,
                         "params": _ep("color", "brightness")},
    "fade_in":          {"label": "Fade In", "group": "basic",
                         "needs_pixels": False,
                         "params": _ep("color", "brightness", "duration_ms")},
    "fade_out":         {"label": "Fade Out", "group": "basic",
                         "needs_pixels": False,
                         "params": _ep("brightness", "duration_ms")},
    "color_transition": {"label": "Color Transition", "group": "basic",
                         "needs_pixels": False,
                         "params": _ep("color", "color2", "brightness",
                                       "duration_ms")},
    "breathing":        {"label": "Breathing", "group": "basic",
                         "needs_pixels": False,
                         "params": _ep("color", "brightness", "period_ms")},
    "pulse":            {"label": "Pulse", "group": "basic",
                         "needs_pixels": False,
                         "params": _ep("color", "color2", "brightness",
                                       "period_ms")},
    # -- magical -----------------------------------------------------------
    "twinkle":          {"label": "Random Twinkle", "group": "magical",
                         "needs_pixels": False,
                         "params": _ep("color", "brightness", "density",
                                       "speed", "seed")},
    "sparkle":          {"label": "Gentle Sparkle", "group": "magical",
                         "needs_pixels": False,
                         "params": _ep("color", "brightness", "density",
                                       "speed", "seed")},
    "sparkle_burst":    {"label": "Sparkle Burst", "group": "magical",
                         "needs_pixels": False,
                         "params": _ep("color", "brightness", "density",
                                       "duration_ms", "seed")},
    "shimmer":          {"label": "Magical Shimmer", "group": "magical",
                         "needs_pixels": True,
                         "params": _ep("color", "brightness", "speed", "seed")},
    "energy_buildup":   {"label": "Energy Buildup", "group": "magical",
                         "needs_pixels": True,
                         "params": _ep("color", "brightness", "duration_ms")},
    "energy_release":   {"label": "Energy Release", "group": "magical",
                         "needs_pixels": True,
                         "params": _ep("color", "brightness", "duration_ms")},
    # -- directional ---------------------------------------------------------
    "chase":            {"label": "Traveling Chase", "group": "directional",
                         "needs_pixels": True,
                         "params": _ep("color", "color2", "brightness", "speed",
                                       "direction", "trail_length")},
    "comet":            {"label": "Comet Trail", "group": "directional",
                         "needs_pixels": True,
                         "params": _ep("color", "brightness", "speed",
                                       "direction", "trail_length")},
    "sequential":       {"label": "Sequential Illumination",
                         "group": "directional", "needs_pixels": True,
                         "params": _ep("color", "brightness", "speed",
                                       "direction")},
    "converge":         {"label": "Bidirectional Converge",
                         "group": "directional", "needs_pixels": True,
                         "params": _ep("color", "brightness", "speed")},
    "diverge":          {"label": "Bidirectional Diverge",
                         "group": "directional", "needs_pixels": True,
                         "params": _ep("color", "brightness", "speed")},
    "vertical_scan":    {"label": "Vertical Scan", "group": "directional",
                         "needs_pixels": True,
                         "params": _ep("color", "brightness", "speed",
                                       "direction")},
    "rotate":           {"label": "Rotating Perimeter", "group": "directional",
                         "needs_pixels": True,
                         "params": _ep("color", "color2", "brightness",
                                       "speed")},
    # -- color -----------------------------------------------------------------
    "gradient":         {"label": "Color Gradient", "group": "color",
                         "needs_pixels": True,
                         "params": _ep("color", "color2", "brightness",
                                       "direction")},
    "alternating":      {"label": "Alternating Colors", "group": "color",
                         "needs_pixels": True,
                         "params": _ep("color", "color2", "brightness",
                                       "speed")},
    "palette_cycle":    {"label": "Palette Cycling", "group": "color",
                         "needs_pixels": False,
                         "params": _ep("palette", "brightness", "speed",
                                       "transition_ms")},
    "multicolor_sparkle": {"label": "Multicolor Sparkle", "group": "color",
                           "needs_pixels": True,
                           "params": _ep("palette", "brightness", "density",
                                         "speed", "seed")},
}

LIGHTING_EFFECT_GROUPS = [
    {"id": "basic", "label": "Basic"},
    {"id": "magical", "label": "Magical"},
    {"id": "directional", "label": "Directional"},
    {"id": "color", "label": "Color"},
]

# High-level controller operations (typed contract v1.0 — the same ops a
# future ESP32 bridge executes; Lighting Lab never sends raw pixel frames
# over the wire in steady state).
LIGHTING_CONTROLLER_OPS = [
    "status", "capabilities", "configure_zones", "load_preset", "load_scene",
    "play_preset", "play_scene", "stop_effect", "stop_scene",
    "set_brightness", "set_color", "blackout_zone", "blackout_all",
    "active_state",
]

# Safety defaults — hard ceilings the controller enforces regardless of
# effect params.
LIGHTING_GLOBAL_MAX_BRIGHTNESS = 100
LIGHTING_MAX_FLASH_HZ = 10.0


def lighting_effect(effect_id):
    """Effect definition dict or None."""
    return LIGHTING_EFFECTS.get(effect_id)


def lighting_effect_param_defaults(effect_id):
    eff = LIGHTING_EFFECTS.get(effect_id)
    if not eff:
        return {}
    return {p["key"]: p["default"] for p in eff["params"]}
