"""Run Reports — execution observability UI + JSON/export proxy.

Every view renders the same canonical execution record the runtime
produced; exports derive from the fetched JSON so live and simulated
devices behave identically.
"""

from urllib.parse import quote

from flask import (Blueprint, Response, jsonify, render_template,
                   request)

from ..models import Device
from ..services.adapter import get_adapter, selected_device
from ..services.device_client import DeviceError
from shared.execution_report import (EXECUTION_TYPES, EXECUTION_OUTCOMES,
                                     ACCEPTANCE_STATUSES, events_csv,
                                     milestones)

bp = Blueprint("reports", __name__)


def _pick_device():
    did = request.args.get("device_id")
    if did:
        dev = Device.query.get(did)
        if dev:
            return dev
    return selected_device()


def _adapter():
    device = _pick_device()
    return device, (get_adapter(device) if device else None)


@bp.route("/")
def list_page():
    devices = (Device.query
               .filter_by(device_type="runtime")
               .order_by(Device.name).all()) or \
        Device.query.order_by(Device.name).all()
    device, ad = _adapter()
    filters = {k: request.args.get(k) for k in
               ("type", "outcome", "experience_id", "since", "limit")
               if request.args.get(k)}
    rows, error, simulated = [], None, False
    if ad is not None:
        try:
            data = ad.reports(**filters).get("data", {})
            rows = data.get("reports", [])
            simulated = bool(data.get("simulated"))
        except (DeviceError, AttributeError) as e:
            error = f"reports unavailable: {e}"
    return render_template(
        "reports.html", devices=devices, device=device,
        reports=rows, filters=filters, error=error,
        simulated=simulated,
        exec_types=EXECUTION_TYPES, outcomes=EXECUTION_OUTCOMES,
        devices_all=Device.query.order_by(Device.name).all())


@bp.route("/<path:exec_id>")
def detail_page(exec_id):
    device, ad = _adapter()
    rep, error = None, None
    if ad is not None:
        try:
            rep = ad.report(exec_id).get("data", {}).get("report")
        except (DeviceError, AttributeError) as e:
            error = f"report unavailable: {e}"
    if rep is None and not error:
        error = f"report '{exec_id}' not found on this device"
    return render_template(
        "report_run.html", device=device, rep=rep, error=error,
        exec_id=exec_id, milestones=milestones(rep) if rep else [],
        acceptance_statuses=ACCEPTANCE_STATUSES)


# ------------------------------------------------------------------ JSON API
@bp.route("/api")
def api_list():
    device, ad = _adapter()
    if ad is None:
        return jsonify({"reports": [], "error": "no device"})
    filters = {k: request.args.get(k) for k in
               ("type", "outcome", "experience_id", "device_id",
                "since", "limit") if request.args.get(k)}
    try:
        return jsonify(ad.reports(**filters).get("data", {}))
    except DeviceError as e:
        return jsonify({"error": str(e)}), 502


@bp.route("/api/<path:exec_id>")
def api_get(exec_id):
    device, ad = _adapter()
    if ad is None:
        return jsonify({"error": "no device"}), 404
    try:
        data = ad.report(exec_id).get("data", {})
        if not data.get("report"):
            return jsonify({"error": "not found"}), 404
        return jsonify(data)
    except DeviceError as e:
        return jsonify({"error": str(e)}), 502


@bp.route("/api/<path:exec_id>/observations", methods=["POST"])
def api_annotate(exec_id):
    device, ad = _adapter()
    if ad is None:
        return jsonify({"error": "no device"}), 404
    obs = request.get_json(force=True, silent=True) or {}
    if obs.get("acceptance") and \
            obs["acceptance"] not in ACCEPTANCE_STATUSES:
        return jsonify({"error": "invalid acceptance status"}), 400
    try:
        data = ad.report_annotate(exec_id, obs).get("data", {})
        return jsonify(data)
    except DeviceError as e:
        return jsonify({"error": str(e)}), 502


@bp.route("/api/<path:exec_id>", methods=["DELETE"])
def api_delete(exec_id):
    device, ad = _adapter()
    if ad is None:
        return jsonify({"error": "no device"}), 404
    try:
        return jsonify(ad.report_delete(exec_id).get("data", {}))
    except DeviceError as e:
        return jsonify({"error": str(e)}), 502


# --------------------------------------------------------------- exports
def _fetch_report(exec_id):
    device, ad = _adapter()
    if ad is None:
        return None, ("no device", 404)
    try:
        rep = ad.report(exec_id).get("data", {}).get("report")
        if rep is None:
            return None, ("not found", 404)
        return rep, None
    except DeviceError as e:
        return None, (str(e), 502)


@bp.route("/api/<path:exec_id>/export.json")
def export_json(exec_id):
    rep, err_ = _fetch_report(exec_id)
    if err_:
        return jsonify({"error": err_[0]}), err_[1]
    import json
    ex = rep.get("execution") or {}
    return Response(
        json.dumps(rep, indent=2, default=str),
        mimetype="application/json",
        headers={"Content-Disposition":
                 f"attachment; filename="
                 f"{ex.get('run_id') or exec_id}-report.json"})


@bp.route("/api/<path:exec_id>/events.csv")
def export_csv(exec_id):
    rep, err_ = _fetch_report(exec_id)
    if err_:
        return jsonify({"error": err_[0]}), err_[1]
    ex = rep.get("execution") or {}
    return Response(events_csv(rep), mimetype="text/csv",
                    headers={"Content-Disposition":
                             f"attachment; filename="
                             f"{ex.get('run_id') or exec_id}-events.csv"})


@bp.route("/api/<path:exec_id>/report.pdf")
def export_pdf(exec_id):
    rep, err_ = _fetch_report(exec_id)
    if err_:
        return jsonify({"error": err_[0]}), err_[1]
    from shared.report_pdf import report_pdf_bytes, pdf_filename
    return Response(report_pdf_bytes(rep), mimetype="application/pdf",
                    headers={"Content-Disposition":
                             f"attachment; filename={pdf_filename(rep)}"})
