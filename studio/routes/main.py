from flask import Blueprint, render_template, request

from ..models import Character, Device
from ..services.adapter import get_adapter, selected_device
from ..services.device_client import DeviceError
from shared import constants as C

bp = Blueprint("main", __name__)


@bp.route("/")
def dashboard():
    devices = Device.query.order_by(Device.name).all()
    device = selected_device(request.args.get("device_id"))
    status, diagnostics, error = {}, {}, None
    if device:
        try:
            status = get_adapter(device).status().get("data", {})
            diagnostics = get_adapter(device).diagnostics().get("data", {})
        except DeviceError as e:
            error = str(e)
    characters = Character.query.filter_by(status="active").all()
    portraits = {c.id: f"/media/raw/{c.portrait_path}"
                 for c in characters if c.portrait_path}
    return render_template(
        "dashboard.html",
        devices=devices,
        device=device,
        status=status,
        diagnostics=diagnostics,
        device_error=error,
        characters=characters,
        portraits=portraits,
        states=C.RUNTIME_STATES,
    )


def _placeholder(title, description, planned):
    return render_template(
        "placeholder.html", title=title,
        description=description, planned=planned,
    )


@bp.route("/behavior")
def behavior():
    return _placeholder(
        "Behavior Engine",
        "Autonomous character behavior rules and stimulus-response mappings.",
        [
            "Map sensor events (PIR, presence radar, distance, ambient light) "
            "to character reactions",
            "Define idle behaviors, attention rules and engagement timeouts",
            "Compose responses from the character response libraries",
            "Schedule time-of-day and context-aware behaviors",
        ],
    )


@bp.route("/conversation")
def conversation():
    return _placeholder(
        "Conversation Lab",
        "Design, test and rehearse conversational experiences.",
        [
            "Rehearse guest interactions against simulated speech input",
            "Measure acknowledgment latency and fallback coverage",
            "Configure STT / LLM / TTS provider chains per character",
            "Tune thinking and extended-waiting media behavior",
        ],
    )


@bp.route("/ai-services")
def ai_services():
    return _placeholder(
        "AI Services",
        "Configure external intelligence and rendering providers.",
        [
            "ElevenLabs voice synthesis",
            "LLM conversational intelligence",
            "Cloud speech recognition",
            "Lip synchronization (Sync Labs, D-ID, HeyGen LiveAvatar, local)",
            "External capabilities (Home Assistant, MQTT)",
            "Local GPU rendering",
        ],
    )
