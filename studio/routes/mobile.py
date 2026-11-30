from flask import Blueprint, render_template

from ..models import Character, Device, Experience

bp = Blueprint("mobile", __name__)


@bp.route("/")
def remote():
    devices = Device.query.order_by(Device.name).all()
    characters = Character.query.filter_by(status="active").all()
    experiences = Experience.query.order_by(Experience.name).all()
    return render_template(
        "mobile.html", devices=devices, characters=characters,
        experiences=experiences,
    )
