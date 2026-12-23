from flask import Blueprint, render_template

from ..models import Character, Device, Experience
from ..services.adapter import selected_device

bp = Blueprint("mobile", __name__)


@bp.route("/")
def remote():
    devices = Device.query.order_by(Device.name).all()
    characters = Character.query.filter_by(status="active").all()
    experiences = Experience.query.order_by(Experience.name).all()
    sel = selected_device()
    return render_template(
        "mobile.html", devices=devices, characters=characters,
        experiences=experiences,
        selected_id=sel.id if sel else "",
    )
