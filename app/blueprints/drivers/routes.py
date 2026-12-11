import logging
from datetime import datetime, date, timedelta
from flask import render_template, redirect, url_for, flash, request, abort
from flask_login import login_required, current_user
from app.extensions import db
from app.blueprints.drivers import drivers_bp
from app.security.rbac import roles_required
from app.models.dispatch import Driver, Route, RouteStop, DeliveryAttempt
from app.models.shipments import Shipment
from app.forms.dispatch_forms import DeliveryAttemptForm, DeliveryProofForm
from app.forms.finance_forms import OnlineHandoverForm
from app.services.dispatch_service import DispatchService
from app.models.finance import CodCollection, CodHandover
from app.services.finance_service import FinanceService
from app.services.cod_handover_service import CodHandoverService, branch_finance_officers
from app.utils.helpers import paisa_to_pkr, flash_route_error
from app.utils.pagination import paginate
from app.utils.query_batch import sum_of

log = logging.getLogger(__name__)

@drivers_bp.route("/my-runs", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "DRIVER")
def my_runs():
    driver = None
    if hasattr(current_user, "employee") and current_user.employee and current_user.employee.driver_profile:
        driver = current_user.employee.driver_profile

    # For super admin viewing
    if not driver and current_user.has_role("SUPER_ADMIN"):
        driver = Driver.query.filter_by(is_deleted=False).first()

    if not driver:
        flash("No active driver profile associated with your user.", "warning")
        return render_template("drivers/my_runs.html", routes=[], cash_with_driver=0)

    # Newest run first (unchanged), so today's run is on page 1 unless more
    # than a page of future-dated runs exist. Stops stay whole inside a run.
    runs_pg = paginate(
        Route.query.filter_by(driver_id=driver.id, is_deleted=False)
        .order_by(Route.route_date.desc(), Route.id.desc()),
        param="run_page",
    )
    attempt_form = DeliveryAttemptForm()
    proof_form = DeliveryProofForm()
    cod_base = CodCollection.query.filter_by(
        collected_by_driver_id=driver.id, is_deleted=False
    )
    cod_pg = paginate(
        cod_base.order_by(CodCollection.collected_at.desc(), CodCollection.id.desc()),
        param="cash_page",
    )
    # Money badge is the FULL set: the template used to sum the rendered
    # rows, which after pagination would have been one page of cash only.
    cash_with_driver = sum_of(
        cod_base.filter(CodCollection.collection_status == "COLLECTED"),
        CodCollection.amount_paisa,
    ).scalar() or 0
    return render_template(
        "drivers/my_runs.html",
        routes=runs_pg.items,
        runs_pagination=runs_pg,
        driver=driver,
        attempt_form=attempt_form,
        proof_form=proof_form,
        cod_collections=cod_pg.items,
        cash_pagination=cod_pg,
        cash_with_driver=cash_with_driver,
    )

@drivers_bp.route("/attempts", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "DRIVER")
def record_attempt():
    try:
        driver_id = int(request.form.get("driver_id", 0))
        shipment_id = int(request.form.get("shipment_id", 0))
        stop_id_str = request.form.get("route_stop_id")
        route_stop_id = int(stop_id_str) if stop_id_str and stop_id_str.isdigit() else None
    except (ValueError, TypeError):
        flash("Invalid request parameters for delivery attempt.", "danger")
        return redirect(url_for("drivers.my_runs"))

    if not driver_id or not shipment_id:
        flash("Driver ID and Shipment ID are required.", "danger")
        return redirect(url_for("drivers.my_runs"))

    # Verify driver ownership and shipment assignment
    if current_user.has_role("DRIVER") and not current_user.has_role("SUPER_ADMIN"):
        actual_driver = current_user.employee.driver_profile if (hasattr(current_user, "employee") and current_user.employee) else None
        if not actual_driver or actual_driver.id != driver_id:
            flash("Unauthorized: You may only record delivery attempts for your own runsheet.", "danger")
            abort(403)

        from app.models.shipments import PickupRequest, PickupAssignment
        is_assigned = (
            db.session.query(RouteStop).join(Route, RouteStop.route_id == Route.id).filter(
                RouteStop.shipment_id == shipment_id,
                Route.driver_id == actual_driver.id,
                RouteStop.is_deleted == False,
                Route.is_deleted == False,
            ).first() is not None or
            db.session.query(PickupAssignment).join(PickupRequest, PickupAssignment.pickup_request_id == PickupRequest.id).filter(
                PickupRequest.shipment_id == shipment_id,
                PickupAssignment.driver_id == actual_driver.id,
                PickupAssignment.is_deleted == False,
            ).first() is not None
        )
        if not is_assigned:
            flash("Unauthorized: This shipment is not assigned to your active runsheet.", "danger")
            abort(403)

    outcome = request.form.get("outcome")
    failure_reason = request.form.get("failure_reason", "").strip() or None

    # COD parcel: the driver must confirm the cash was received before a successful delivery is logged.
    cod_to_collect = 0
    if outcome == "SUCCESS":
        shipment = db.session.get(Shipment, shipment_id)
        already_collected = CodCollection.query.filter_by(shipment_id=shipment_id, is_deleted=False).first()
        if shipment and shipment.cod_due_paisa > 0 and not already_collected:
            if request.form.get("cod_collected") != "on":
                flash(
                    f"Collect {paisa_to_pkr(shipment.cod_due_paisa)} cash from the recipient and tick the "
                    "confirmation box before marking this delivery successful.",
                    "danger",
                )
                return redirect(url_for("drivers.my_runs"))
            cod_to_collect = shipment.cod_due_paisa

    try:
        attempt = DispatchService.record_attempt(
            shipment_id=shipment_id,
            driver_id=driver_id,
            outcome=outcome,
            actor_user_id=current_user.id,
            route_stop_id=route_stop_id,
            failure_reason=failure_reason,
        )
        flash(f"Delivery attempt '{outcome}' recorded.", "success")
        if cod_to_collect:
            FinanceService.collect_cod(
                shipment_id=shipment_id,
                driver_id=driver_id,
                amount_paisa=cod_to_collect,
                actor_user_id=current_user.id,
            )
            flash(f"COD cash {paisa_to_pkr(cod_to_collect)} recorded. Submit it to Finance from 'Cash in Hand'.", "info")
    except Exception as e:
        flash_route_error(log, "record delivery attempt", e)

    return redirect(url_for("drivers.my_runs"))

@drivers_bp.route("/proofs", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "DRIVER")
def record_proof():
    try:
        attempt_id = int(request.form.get("attempt_id", 0))
    except (ValueError, TypeError):
        flash("Invalid attempt identifier.", "danger")
        return redirect(url_for("drivers.my_runs"))

    if not attempt_id:
        flash("Attempt ID is required.", "danger")
        return redirect(url_for("drivers.my_runs"))

    attempt = db.session.get(DeliveryAttempt, attempt_id)
    if not attempt or attempt.is_deleted:
        flash("Delivery attempt record not found.", "danger")
        return redirect(url_for("drivers.my_runs"))

    # Verify driver ownership
    if current_user.has_role("DRIVER") and not current_user.has_role("SUPER_ADMIN"):
        actual_driver = current_user.employee.driver_profile if (hasattr(current_user, "employee") and current_user.employee) else None
        if not actual_driver or actual_driver.id != attempt.driver_id:
            flash("Unauthorized: You may only confirm proof for your own delivery attempts.", "danger")
            abort(403)

    received_by = request.form.get("received_by_name", "").strip()
    if not received_by:
        flash("Receiver name is required for proof of delivery.", "danger")
        return redirect(url_for("drivers.my_runs"))

    otp_code = request.form.get("otp_code", "").strip() or None
    no_phone = request.form.get("no_phone") == "on"
    cnic_last4 = request.form.get("cnic_last4", "").strip() or None

    photo_file = request.files.get("photo")
    photo_doc = None
    photo_name = None
    if photo_file and getattr(photo_file, "filename", ""):
        from app.services.cod_handover_service import read_receipt
        from app.models.shipments import ShipmentDocument
        try:
            blob, mime, ext = read_receipt(photo_file)
            if mime not in ("image/jpeg", "image/png"):
                raise ValueError("Delivery condition photo must be JPG or PNG.")
            photo_name = f"delivery_{attempt.shipment_id}{ext}"
            photo_doc = ShipmentDocument(
                shipment_id=attempt.shipment_id,
                uploaded_by_user_id=current_user.id,
                document_type="DELIVERY_PHOTO",
                stored_filename=photo_name,
                original_filename=photo_name,
                mime_type=mime,
                file_size=len(blob),
                document_blob=blob,
                created_by=current_user.id,
            )
        except ValueError as e:
            flash(str(e), "danger")
            return redirect(url_for("drivers.my_runs"))

    try:
        DispatchService.record_delivery_proof(
            attempt_id=attempt_id,
            received_by_name=received_by,
            actor_user_id=current_user.id,
            photo_filename=photo_name,
            cnic_last4=cnic_last4,
            otp_code=otp_code,
            no_phone=no_phone,
            require_otp=True,
        )
        if photo_doc:
            db.session.add(photo_doc)
            db.session.commit()
        flash("Delivery proof confirmed and shipment marked DELIVERED!", "success")
    except Exception as e:
        flash_route_error(log, "record delivery proof", e)

    return redirect(url_for("drivers.my_runs"))

@drivers_bp.route("/cod/submit", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "DRIVER")
def submit_cod():
    """Legacy one-click COD submit disabled; redirects to online handover flow."""
    flash("Please deposit collected COD via 'Pay Online' or hand cash to your Finance Officer.", "info")
    return redirect(url_for("drivers.pay_online"))


def _current_driver_or_super():
    driver = None
    if hasattr(current_user, "employee") and current_user.employee and current_user.employee.driver_profile:
        driver = current_user.employee.driver_profile
    if not driver and current_user.has_role("SUPER_ADMIN"):
        driver = Driver.query.filter_by(is_deleted=False).first()
    return driver


@drivers_bp.route("/cash", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "DRIVER")
def cash():
    driver = _current_driver_or_super()
    if not driver:
        flash("No active driver profile associated with your user.", "warning")
        return redirect(url_for("drivers.my_runs"))

    # Every KPI below is an aggregate over the FULL set; only the two
    # rendered tables are paged (separate params, so paging deposits does
    # not move the collections list and vice versa).
    coll_base = CodCollection.query.filter_by(
        collected_by_driver_id=driver.id, is_deleted=False
    )
    outstanding_q = coll_base.filter(CodCollection.collection_status == "COLLECTED")
    cash_pg = paginate(
        outstanding_q.order_by(CodCollection.collected_at.desc(), CodCollection.id.desc()),
        param="cash_page",
    )
    handover_base = CodHandover.query.filter_by(driver_id=driver.id, is_deleted=False)
    handover_pg = paginate(
        handover_base.order_by(CodHandover.submitted_at.desc(), CodHandover.id.desc()),
        param="handover_page",
    )

    in_hand_paisa = sum_of(outstanding_q, CodCollection.amount_paisa).scalar() or 0
    pending_paisa = sum_of(
        coll_base.filter(CodCollection.collection_status == "SUBMITTED"),
        CodCollection.amount_paisa,
    ).scalar() or 0
    today = date.today()
    day_start = datetime.combine(today, datetime.min.time())
    day_end = day_start + timedelta(days=1)
    # NULLIF keeps the old Python "received or total" rule exactly: a
    # missing OR zero received amount falls back to the deposit total.
    deposited_today_paisa = (
        handover_base.filter(
            CodHandover.handover_status == "APPROVED",
            CodHandover.decided_at >= day_start,
            CodHandover.decided_at < day_end,
        )
        .with_entities(
            db.func.coalesce(
                db.func.sum(
                    db.func.coalesce(
                        db.func.nullif(CodHandover.received_amount_paisa, 0),
                        CodHandover.total_paisa,
                    )
                ),
                0,
            )
        )
        .scalar()
        or 0
    )

    oldest_hours = None
    oldest_dt = outstanding_q.with_entities(db.func.min(CodCollection.collected_at)).scalar()
    if oldest_dt:
        oldest_hours = int((datetime.utcnow() - oldest_dt).total_seconds() // 3600)

    return render_template(
        "drivers/cash.html",
        driver=driver,
        outstanding=cash_pg.items,
        outstanding_total=cash_pg.total,
        cash_pagination=cash_pg,
        handovers=handover_pg.items,
        handover_pagination=handover_pg,
        in_hand_paisa=in_hand_paisa,
        pending_paisa=pending_paisa,
        deposited_today_paisa=deposited_today_paisa,
        oldest_hours=oldest_hours,
    )


@drivers_bp.route("/cash/pay-online", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "DRIVER")
def pay_online():
    driver = _current_driver_or_super()
    if not driver:
        flash("No active driver profile associated with your user.", "warning")
        return redirect(url_for("drivers.my_runs"))

    # Deliberately NOT paginated: this is a checkbox form where every
    # outstanding collection starts selected and one deposit covers the
    # ticked rows. Paging it would silently drop off-page cash from the
    # deposit (unticked because unrendered) or need cross-page state.
    outstanding = (
        CodCollection.query.filter_by(
            collected_by_driver_id=driver.id, collection_status="COLLECTED", is_deleted=False
        )
        .order_by(CodCollection.collected_at.asc())
        .all()
    )
    branch_id = driver.employee.primary_branch_id if driver.employee else None
    officers = branch_finance_officers(branch_id)

    form = OnlineHandoverForm()
    form.pay_to_employee_id.choices = [(o.id, f"{o.user.full_name} ({o.employee_no})") for o in officers]
    if request.method == "GET" and not form.transferred_at.data:
        form.transferred_at.data = datetime.utcnow().replace(second=0, microsecond=0)

    selected_ids = {c.id for c in outstanding}
    if request.method == "POST":
        raw_ids = request.form.getlist("collection_ids")
        try:
            selected_ids = {int(x) for x in raw_ids}
        except (ValueError, TypeError):
            selected_ids = set()

        if form.validate_on_submit():
            try:
                handover = CodHandoverService.submit_online(
                    driver=driver,
                    ids=list(selected_ids),
                    channel=form.channel.data,
                    reference_code=form.reference_code.data,
                    transferred_at=form.transferred_at.data,
                    sender_note=form.sender_note.data,
                    pay_to_employee_id=form.pay_to_employee_id.data,
                    receipt_file=form.receipt.data,
                    actor_user_id=current_user.id,
                )
                officer_name = handover.pay_to.user.full_name if handover.pay_to and handover.pay_to.user else "Finance"
                flash(f"Deposit {handover.handover_number} sent to {officer_name} for approval.", "success")
                return redirect(url_for("drivers.handover_detail", handover_id=handover.id))
            except Exception as e:
                flash_route_error(log, "submit online COD handover", e)
        elif not officers:
            flash("No active Finance Officer is assigned to your branch.", "danger")

    return render_template(
        "drivers/pay_online.html",
        driver=driver,
        form=form,
        outstanding=outstanding,
        selected_ids=selected_ids,
        officers=officers,
    )


@drivers_bp.route("/cash/handovers/<int:handover_id>", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "DRIVER")
def handover_detail(handover_id):
    handover = CodHandover.query.filter_by(id=handover_id, is_deleted=False).first_or_404()
    if current_user.has_role("DRIVER") and not current_user.has_role("SUPER_ADMIN"):
        driver = _current_driver_or_super()
        if not driver or handover.driver_id != driver.id:
            abort(403)
    return render_template("drivers/handover_detail.html", handover=handover)


@drivers_bp.route("/cash/handovers/<int:handover_id>/cancel", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "DRIVER")
def cancel_handover(handover_id):
    handover = CodHandover.query.filter_by(id=handover_id, is_deleted=False).first_or_404()
    driver = _current_driver_or_super()
    if current_user.has_role("DRIVER") and not current_user.has_role("SUPER_ADMIN"):
        if not driver or handover.driver_id != driver.id:
            abort(403)
    target_driver = handover.driver if current_user.has_role("SUPER_ADMIN") else driver
    try:
        CodHandoverService.cancel(handover_id=handover.id, driver=target_driver, actor_user_id=current_user.id)
        flash("Pending deposit cancelled and collections returned to Cash in Hand.", "info")
    except Exception as e:
        flash_route_error(log, "cancel COD handover", e)
    return redirect(url_for("drivers.cash"))
