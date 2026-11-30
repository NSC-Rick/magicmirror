from flask import Blueprint, render_template

from ..models import Device
from shared import constants as C

bp = Blueprint("diagnostics", __name__)


@bp.route("/")
def page():
    devices = Device.query.order_by(Device.name).all()
    return render_template(
        "diagnostics.html", devices=devices,
        severities=C.SEVERITIES, event_types=C.EVENT_TYPES,
    )
