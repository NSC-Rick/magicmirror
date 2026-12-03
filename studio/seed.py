"""Seed initial characters and a simulated mirror device.

Character definitions are data, not code — new characters are added through
Character Studio, never by editing this file.
"""

from .extensions import db
from .models import Character, CharacterResponse, Device

CHARACTERS = [
    {
        "id": "persophany",
        "name": "Persophany",
        "title": "Keeper of the Glass",
        "character_type": "Mystical sorceress",
        "signature_color": "#8b5cf6",
        "personality": "Elegant, intelligent, mysterious, welcoming and quietly mischievous",
        "appearance": (
            "Photorealistic female sorceress, dark flowing hair, luminous "
            "violet eyes, dark embroidered robes and silver jewelry with "
            "violet gemstones"
        ),
        "backstory": (
            "An ancient sorceress inhabiting a realm beyond the surface of a "
            "magical mirror"
        ),
        "purpose": "Entertainment, storytelling and interactive conversation",
        "voice_provider": "ElevenLabs",
        "voice_id": "",
        "rendering_mode": "prerecorded",
        "capabilities": ["prerecorded_playback", "future_dynamic_lipsync"],
    },
    {
        "id": "orion",
        "name": "ORION",
        "title": "The Digital Consciousness",
        "character_type": "Artificial intelligence entity",
        "signature_color": "#22d3ee",
        "personality": "Calm, intelligent, articulate, analytical and subtly witty",
        "appearance": (
            "Human-like facial structure formed entirely from luminous "
            "particles, wireframe geometry and digital energy against a "
            "black background"
        ),
        "backstory": "",
        "purpose": "Personal assistance, information delivery and automation",
        "voice_provider": "ElevenLabs",
        "voice_id": "",
        "rendering_mode": "prerecorded",
        "capabilities": ["prerecorded_playback", "future_audio_reactive",
                         "future_dynamic_lipsync"],
    },
]

RESPONSES = {
    "persophany": [
        ("acknowledgment", "Ahhh... an interesting question."),
        ("acknowledgment", "Allow me a moment to ponder that."),
        ("acknowledgment", "Let me consult the mysteries beyond the glass."),
        ("thinking", "The threads of fate weave slowly... patience."),
        ("greeting", "Welcome, traveller. The glass has been expecting you."),
        ("farewell", "Until the glass calls you back... farewell."),
        ("error", "The mists obscure my sight... forgive me, try again."),
    ],
    "orion": [
        ("acknowledgment", "An interesting inquiry."),
        ("acknowledgment", "Allow me to consider that."),
        ("acknowledgment", "Processing your request."),
        ("thinking", "Analyzing available information streams."),
        ("greeting", "ORION online. How may I assist?"),
        ("farewell", "Returning to standby. I remain at your service."),
        ("error", "A subsystem fault has occurred. Reverting to fallback."),
    ],
}


def seed(db_session=None):
    sess = db_session or db.session
    created = []
    for data in CHARACTERS:
        if sess.get(Character, data["id"]):
            continue
        data = dict(data)
        caps = data.pop("capabilities", [])
        c = Character(**data)
        c.capabilities_list = caps
        sess.add(c)
        created.append(c.id)

    for char_id, responses in RESPONSES.items():
        for category, text in responses:
            exists = CharacterResponse.query.filter_by(
                character_id=char_id, text=text
            ).first()
            if not exists:
                sess.add(CharacterResponse(
                    character_id=char_id, category=category, text=text,
                ))

    if not Device.query.filter_by(mode="simulated").first():
        sess.add(Device(
            name="Simulated Mirror",
            mode="simulated",
            host="",
            port=0,
            hardware_description="In-memory simulated runtime (no hardware)",
            runtime_version="0.1.0",
            active_character_id="persophany",
            status="online",
        ))

    sess.commit()
    from .seed_lighting import seed_lighting
    seed_lighting()
    from .seed_experience import seed_experience
    seed_experience()
    return created
