"""Seed the reference experience — Operation North Pole (Santa Claus).

Fully declarative: the Director executes this definition with no
character-specific code. Any other character could use the same
seven-stage lifecycle shape with different cues.
"""

import json

from .extensions import db
from .models import Character, Experience

SANTA = {
    "id": "santa",
    "name": "Santa Claus",
    "title": "Keeper of the North Pole",
    "character_type": "Holiday figure",
    "signature_color": "#dc2626",
    "personality": "Warm, jolly, generous, family-friendly storyteller",
    "appearance": ("Photorealistic Santa Claus, twinkling eyes, white "
                   "beard, crimson suit with fur trim"),
    "backstory": "Santa visits through the mirror between his North Pole "
                 "workshop duties.",
    "purpose": "Festive family experience",
    "voice_provider": "", "voice_id": "",
    "rendering_mode": "prerecorded",
}


def _cue(cid, ctype, params=None, **kw):
    return {"id": cid, "type": ctype, "params": params or {}, **kw}


NORTH_POLE = {
    "seed_rev": 3,   # bumped when the seeded structure changes —
                     # draft copies at an older rev are upgraded; owner-
                     # edited or published copies are left alone.
    "entry_scene": "dormant",
    "activation": {
        "auto": True, "trigger": "presence_confirmed",
        "confirm_ms": 800, "debounce_ms": 250,
        "departure_delay_ms": 4000, "cooldown_s": 60},
    "capabilities_required": ["media"],
    "capabilities_optional": ["lighting", "audio", "voice", "physical"],
    "max_duration_s": 300, "cooldown_s": 60,
    "vars": {},
    "scenes": [
        {   # Scene 1 — DORMANT: black, safe lighting, await presence
            "id": "dormant", "name": "Dormant", "stage": "dormant",
            "completion": "manual",
            "cues": [
                _cue("d_black", "media.black"),
                _cue("d_lights_off", "lighting.off"),
                _cue("d_audio_off", "audio.stop_all"),
            ],
            "transitions": [
                {"event": "presence_confirmed", "to_scene": "anticipation"},
            ],
            "timeout_s": 900, "timeout_behavior": "abort",
        },
        {   # Scene 2 — ANTICIPATION: festive twinkle + distant bells
            "id": "anticipation", "name": "Anticipation",
            "stage": "anticipation", "completion": "all_cues_done",
            "cues": [
                _cue("a_twinkle", "lighting.effect",
                     {"effect": "twinkle", "zone": "perimeter",
                      "color": "#ffd166"}),
                _cue("a_bells", "audio.play",
                     {"clip": "sleigh_bells", "bus": "sound_effects",
                      "gain": 30, "fade_in_ms": 2000,
                      "duration_s": 6, "sim_duration_ms": 6000}),
                _cue("a_amb", "audio.loop",
                     {"clip": "north_pole_ambient", "bus": "ambience",
                      "gain": 15, "fade_in_ms": 3000},
                     shared=True),
                _cue("a_advance", "control.transition",
                     {"to_scene": "manifestation"},
                     trigger={"type": "offset_ms", "offset_ms": 6000}),
            ],
            "timeout_s": 15, "timeout_behavior": "next",
        },
        {   # Scene 3 — MANIFESTATION: Santa materializes
            "id": "manifestation", "name": "Manifestation",
            "stage": "manifestation", "completion": "all_cues_done",
            "next": "greeting",
            "cues": [
                _cue("m_clip", "media.play_category",
                     {"category": "manifestation", "character_id": "santa",
                      "sim_duration_ms": 4000},
                     required=True,
                     completion={"type": "adapter"}),
                _cue("m_warm", "lighting.transition",
                     {"effect": "breathing", "color": "#e25822",
                      "zone": "perimeter"}),
                _cue("m_magic", "audio.play",
                     {"clip": "magical_chime", "bus": "sound_effects",
                      "gain": 45, "duration_s": 3,
                      "sim_duration_ms": 1500}),
                _cue("m_scape", "audio.loop",
                     {"clip": "christmas_soundscape", "bus": "ambience",
                      "gain": 20}),
            ],
            "transitions": [
                {"event": "playback_completed", "to_scene": "greeting"},
            ],
            "timeout_s": 30, "timeout_behavior": "next",
        },
        {   # Scene 4 — GREETING
            "id": "greeting", "name": "Greeting", "stage": "engagement",
            "completion": "all_cues_done", "next": "question",
            "cues": [
                _cue("g_clip", "media.play_category",
                     {"category": "greeting", "character_id": "santa",
                      "dialogue": True, "sim_duration_ms": 4000},
                     required=True,
                     completion={"type": "adapter"}),
                _cue("g_light", "lighting.effect",
                     {"effect": "solid", "zone": "perimeter",
                      "color": "#dc2626"}),
            ],
            "transitions": [
                {"event": "playback_completed", "to_scene": "question"},
            ],
            "timeout_s": 30, "timeout_behavior": "next",
        },
        {   # Scene 5 — QUESTION: Santa asks if the guest has been good
            "id": "question", "name": "The Question",
            "stage": "engagement", "completion": "all_cues_done",
            "next": "listen",
            "cues": [
                _cue("q_clip", "media.play_category",
                     {"category": "question", "character_id": "santa",
                      "dialogue": True, "sim_duration_ms": 4000},
                     required=True,
                     completion={"type": "adapter"}),
            ],
            "transitions": [
                {"event": "playback_completed", "to_scene": "listen"},
            ],
            "timeout_s": 30, "timeout_behavior": "next",
        },
        {   # Scene 6 — LISTEN: arm GIE + looping listening clip.
            # interaction.response_complete / .timeout drive the branch;
            # the loop swaps seamlessly into whichever scene follows.
            "id": "listen", "name": "Listening", "stage": "engagement",
            "completion": "manual",
            "cues": [
                _cue("l_arm", "interaction.arm", {}),
                _cue("l_await", "interaction.await", {}),
                _cue("l_loop", "media.play_category",
                     {"category": "listening", "character_id": "santa",
                      "loop": True}),
                _cue("l_attentive", "lighting.effect",
                     {"effect": "breathing", "zone": "perimeter",
                      "color": "#fbbf24"}),
            ],
            "transitions": [
                {"event": "interaction.response_complete",
                 "to_scene": "responded"},
                {"event": "interaction.timeout",
                 "to_scene": "no_response"},
                {"event": "interaction.error", "to_scene": "no_response"},
            ],
            "timeout_s": 45, "timeout_behavior": "departure",
        },
        {   # Scene 7 — RESPONDED: Santa calls Tinsel for the list check
            "id": "responded", "name": "Nice List Check",
            "stage": "engagement", "completion": "all_cues_done",
            "next": "reveal",
            "cues": [
                _cue("r_call", "media.play_category",
                     {"category": "tinsel_call", "character_id": "santa",
                      "dialogue": True, "sim_duration_ms": 4000},
                     required=True,
                     completion={"type": "adapter"}),
                _cue("r_offscreen", "audio.play",
                     {"clip": "tinsel_offscreen", "bus": "sound_effects",
                      "gain": 30, "duration_s": 4,
                      "sim_duration_ms": 2500},
                     trigger={"type": "offset_ms", "offset_ms": 1500}),
            ],
            "transitions": [
                {"event": "playback_completed", "to_scene": "reveal"},
            ],
            "timeout_s": 30, "timeout_behavior": "next",
        },
        {   # Scene 8 — REVEAL: the Nice List reveal
            "id": "reveal", "name": "Nice List Reveal",
            "stage": "engagement", "completion": "all_cues_done",
            "next": "engagement",
            "cues": [
                _cue("v_clip", "media.play_category",
                     {"category": "nice_list", "character_id": "santa",
                      "dialogue": True, "sim_duration_ms": 4000},
                     required=True,
                     completion={"type": "adapter"}),
                _cue("v_sparkle", "lighting.effect",
                     {"effect": "twinkle", "zone": "perimeter",
                      "color": "#ffd166"}),
            ],
            "transitions": [
                {"event": "playback_completed", "to_scene": "engagement"},
            ],
            "timeout_s": 30, "timeout_behavior": "next",
        },
        {   # Scene 9 — NO RESPONSE: graceful dead-air recovery
            "id": "no_response", "name": "No Response",
            "stage": "engagement", "completion": "all_cues_done",
            "next": "engagement",
            "cues": [
                _cue("n_clip", "media.play_category",
                     {"category": "clarification", "character_id": "santa",
                      "dialogue": True, "sim_duration_ms": 3000},
                     completion={"type": "adapter"}),
            ],
            "transitions": [
                {"event": "playback_completed", "to_scene": "engagement"},
            ],
            "timeout_s": 30, "timeout_behavior": "next",
        },
        {   # Scene 10 — ENGAGEMENT: idle, ambient, conversation
            "id": "engagement", "name": "Engagement", "stage": "engagement",
            "completion": "manual",
            "cues": [
                _cue("e_idle", "media.play_category",
                     {"category": "idle", "character_id": "santa",
                      "loop": True}),
                _cue("e_ambient", "audio.loop",
                     {"clip": "north_pole_ambient", "bus": "ambience",
                      "gain": 15}),
                _cue("e_react", "audio.play_group",
                     {"group": "santa_reactions", "bus": "sound_effects",
                      "gain": 25},
                     trigger={"type": "on_event",
                              "event": "interaction.response_complete"}),
                _cue("e_festive", "lighting.effect",
                     {"effect": "twinkle", "zone": "perimeter",
                      "color": "#16a34a"}),
            ],
            "transitions": [
                {"event": "presence_lost", "to_scene": "farewell"},
                {"event": "visitor_departing", "to_scene": "farewell"},
                {"event": "manual_farewell", "to_scene": "farewell"},
            ],
            "timeout_s": 120, "timeout_behavior": "departure",
        },
        {   # Scene 6 — FAREWELL (departure stage)
            "id": "farewell", "name": "Farewell", "stage": "departure",
            "completion": "all_cues_done", "next": "recovery",
            "cues": [
                _cue("f_clip", "media.play_category",
                     {"category": "farewell", "character_id": "santa",
                      "dialogue": True, "sim_duration_ms": 3000},
                     completion={"type": "adapter"}),
                _cue("f_fade", "lighting.fade",
                     {"color": "#000000", "zone": "perimeter",
                      "duration_ms": 3000}),
                _cue("f_sting", "audio.play",
                     {"clip": "departure_sting", "bus": "sound_effects",
                      "gain": 40, "duration_s": 3,
                      "sim_duration_ms": 2500}),
                _cue("f_bells", "audio.play",
                     {"clip": "sleigh_bells", "bus": "sound_effects",
                      "gain": 25, "duration_s": 4,
                      "sim_duration_ms": 2500}),
            ],
            "transitions": [
                {"event": "playback_completed", "to_scene": "recovery"},
            ],
            "timeout_s": 20, "timeout_behavior": "next",
        },
        {   # Scene 7 — RECOVERY: safe state, cooldown, dormant
            "id": "recovery", "name": "Recovery", "stage": "recovery",
            "completion": "all_cues_done",
            "cues": [
                _cue("r_black", "media.black", required=True),
                _cue("r_lights", "lighting.off"),
                _cue("r_audio", "audio.stop",
                     {"fade_out_ms": 1500}, required=True),
                _cue("r_fx", "physical.stop"),
            ],
            "timeout_s": 10, "timeout_behavior": "abort",
        },
    ],
}


def seed_experience(db_session=None):
    """Idempotent: creates Santa + a draft Operation North Pole experience
    (auto-published when structurally valid)."""
    sess = db_session or db.session
    created = []
    if not sess.get(Character, "santa"):
        sess.add(Character(**SANTA))
        created.append("santa")
    exp = Experience.query.filter_by(name="Operation North Pole").first()
    if not exp:
        exp = Experience(
            name="Operation North Pole",
            description=("Festive Santa encounter — reference directed "
                         "experience (dormant→anticipation→manifestation→"
                         "greeting→engagement→farewell→recovery)."),
            character_id="santa",
            kind="directed", status="draft",
            tags=json.dumps(["holiday", "family", "reference"]),
            intensity="family")
        exp.definition_dict = NORTH_POLE
        sess.add(exp)
        sess.flush()
        created.append(exp.id)
    else:
        # Upgrade seeded structure on DRAFT copies only — published or
        # owner-edited definitions are never touched.
        cur = exp.definition_dict or {}
        if (exp.status or "draft") == "draft" and \
                cur.get("seed_rev") != NORTH_POLE["seed_rev"]:
            exp.definition_dict = NORTH_POLE
            created.append(f"{exp.id}:rev{NORTH_POLE['seed_rev']}")
    sess.commit()
    return created
