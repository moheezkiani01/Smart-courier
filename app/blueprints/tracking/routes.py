import re
from flask import render_template, request, redirect, url_for, flash, session
from flask_login import current_user
from app.extensions import db
from app.blueprints.tracking import tracking_bp
from app.models.shipments import Shipment
from app.models.dispatch import TrackingEvent
from app.models.support import Notification
from app.services.shipment_service import ShipmentService
from app.services.audit_service import log_audit

_CODE_RE = re.compile(r"^[A-Z0-9_-]{6,30}$")


@tracking_bp.route("/search", methods=["GET"])
def search():
    raw = request.args.get("tracking_number")
    if raw is None:
        return render_template("tracking/search.html", error=None, value="")
    code = "".join(raw.split()).upper()
    if not _CODE_RE.match(code):
        return render_template(
            "tracking/search.html",
            error="Enter the tracking number exactly as printed on your receipt, for example SC26123E074E.",
            value=raw.strip()[:40],
        )
    return redirect(url_for("tracking.view", tracking_number=code))


@tracking_bp.route("/<tracking_number>", methods=["GET"])
def view(tracking_number):
    clean_code = tracking_number.strip().upper()
    shipment = Shipment.query.filter_by(tracking_number=clean_code, is_deleted=False).first()
    if not shipment:
        return render_template("tracking/not_found.html", tracking_number=clean_code), 404

    req_lang = request.args.get("lang", "").strip().lower()
    if req_lang in ("en", "ur_roman", "ur"):
        session["track_lang"] = req_lang
    lang = session.get("track_lang", "en")
    if lang not in ("en", "ur_roman", "ur"):
        lang = "en"

    events = (
        TrackingEvent.query.filter_by(
            shipment_id=shipment.id,
            visible_to_customer=True,
            is_deleted=False,
        )
        .order_by(TrackingEvent.occurred_at.asc())
        .all()
    )

    localized_events = []
    for ev in events:
        if lang == "ur":
            text = ShipmentService.STATUS_MESSAGES_UR_SCRIPT.get(ev.event_code, ev.public_message)
        elif lang == "ur_roman":
            text = ev.public_message_ur or ShipmentService.STATUS_MESSAGES_UR.get(ev.event_code, ev.public_message)
        else:
            text = ev.public_message
        localized_events.append({"event": ev, "text": text})

    otp_notice = None
    is_owner_or_staff = False
    if current_user.is_authenticated:
        is_owner_or_staff = bool(
            not current_user.has_role("CUSTOMER")
            or (current_user.customer and current_user.customer.id == shipment.customer_id)
        )
        if is_owner_or_staff and shipment.shipment_status == "OUT_FOR_DELIVERY":
            n = (
                Notification.query.filter_by(shipment_id=shipment.id, channel="SMS", is_deleted=False)
                .order_by(Notification.id.desc())
                .first()
            )
            if n:
                otp_notice = n.body

    return render_template(
        "tracking/view.html",
        shipment=shipment,
        events=events,
        localized_events=localized_events,
        lang=lang,
        otp_notice=otp_notice,
        is_owner_or_staff=is_owner_or_staff,
    )


@tracking_bp.route("/<tracking_number>/reschedule", methods=["POST"])
def reschedule(tracking_number):
    clean_code = tracking_number.strip().upper()
    shipment = Shipment.query.filter_by(tracking_number=clean_code, is_deleted=False).first_or_404()

    if shipment.shipment_status != "DELIVERY_FAILED":
        flash("Rescheduling is only available after a failed delivery attempt.", "warning")
        return redirect(url_for("tracking.view", tracking_number=clean_code))

    authorized = False
    if current_user.is_authenticated:
        if current_user.has_role("CUSTOMER"):
            authorized = bool(current_user.customer and current_user.customer.id == shipment.customer_id)
        else:
            authorized = True
    if not authorized:
        phone_check = (request.form.get("phone_check") or "").strip()
        recip_digits = "".join(ch for ch in (shipment.recipient_address.phone if shipment.recipient_address else "") if ch.isdigit())
        sender_digits = "".join(ch for ch in (shipment.sender_address.phone if shipment.sender_address else "") if ch.isdigit())
        input_digits = "".join(ch for ch in phone_check if ch.isdigit())
        if len(input_digits) >= 4 and (
            (recip_digits and recip_digits.endswith(input_digits[-4:]))
            or (sender_digits and sender_digits.endswith(input_digits[-4:]))
        ):
            authorized = True

    if not authorized:
        flash("Please sign in as the shipment owner or verify the last 4 digits of the recipient phone.", "danger")
        return redirect(url_for("tracking.view", tracking_number=clean_code))

    slot = (request.form.get("reschedule_slot") or "ANYTIME").strip().upper()
    if slot not in ("MORNING", "AFTERNOON", "EVENING", "ANYTIME"):
        slot = "ANYTIME"
    note = (request.form.get("reschedule_note") or "").strip()[:120] or None

    shipment.reschedule_slot = slot
    shipment.reschedule_note = note
    shipment.reschedule_status = "PENDING"
    shipment.preferred_slot = slot
    if note:
        shipment.slot_note = note
    log_audit(
        "CUSTOMER_RESCHEDULE_REQUEST",
        "Shipment",
        shipment.id,
        after={"slot": slot, "note": note},
        branch_id=shipment.destination_branch_id or shipment.origin_branch_id,
        user_id=current_user.id if current_user.is_authenticated else None,
    )
    db.session.commit()
    flash(f"Reschedule request submitted for {slot} delivery window. Dispatcher will confirm.", "success")
    return redirect(url_for("tracking.view", tracking_number=clean_code))
