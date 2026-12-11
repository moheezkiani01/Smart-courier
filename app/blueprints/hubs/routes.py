import logging
from flask import render_template, redirect, url_for, flash, request
from app.utils.helpers import flash_route_error

log = logging.getLogger(__name__)
from flask_login import login_required, current_user
from app.extensions import db
from app.blueprints.hubs import hubs_bp
from app.security.rbac import roles_required
from app.security.scope import my_branch_ids, scope_by_branch, require_branch, require_any_branch
from app.models.dispatch import ShipmentScan, HubTransfer
from app.models.organization import Hub, Employee
from app.models.shipments import Shipment
from app.forms.dispatch_forms import HubScanForm, HubTransferForm
from app.services.hub_service import HubService
from app.utils.pagination import paginate


@hubs_bp.route("/scans", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "HUB_OPERATOR", "DISPATCHER")
def scans():
    """Retired optional endpoint preserved for backward-compatible graceful redirects."""
    if request.method == "POST":
        flash("Direct barcode scan submission is retired. Use shipment workflows or transfers.", "warning")
        return redirect(url_for("shipments.index")), 303

    flash("Hub Scans has been consolidated into parcel tracking & dispatch.", "info")
    return redirect(url_for("shipments.index"))


@hubs_bp.route("/transfers", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "HUB_OPERATOR", "DISPATCHER")
def transfers():
    form = HubTransferForm()
    eligible_shipments = scope_by_branch(
        Shipment.query.filter(
            Shipment.shipment_status.in_(["AT_ORIGIN_HUB", "AT_DESTINATION_HUB"]),
            Shipment.is_deleted == False,
        ),
        Shipment.origin_branch_id,
        Shipment.destination_branch_id,
    ).order_by(Shipment.booked_at.desc()).all()
    from_hubs = scope_by_branch(Hub.query.filter_by(is_deleted=False), Hub.branch_id).all()
    all_hubs = Hub.query.filter_by(is_deleted=False).all()
    if eligible_shipments:
        form.shipment_id.choices = [(s.id, f"{s.tracking_number} ({s.shipment_status})") for s in eligible_shipments]
    else:
        form.shipment_id.choices = [(0, "No parcels currently awaiting freight transfer")]
    form.from_hub_id.choices = [(h.id, f"{h.name} ({h.branch.name})") for h in from_hubs]
    form.to_hub_id.choices = [(h.id, f"{h.name} ({h.branch.name})") for h in all_hubs]

    if form.validate_on_submit():
        if form.shipment_id.data == 0:
            flash("No eligible parcel selected for transfer.", "warning")
            return redirect(url_for("hubs.transfers"))
        from_hub_obj = db.session.get(Hub, form.from_hub_id.data)
        if from_hub_obj:
            require_branch(from_hub_obj.branch_id)
        emp_id = current_user.employee.id if hasattr(current_user, "employee") and current_user.employee else None
        try:
            HubService.initiate_transfer(
                shipment_id=form.shipment_id.data,
                from_hub_id=form.from_hub_id.data,
                to_hub_id=form.to_hub_id.data,
                employee_id=emp_id,
                actor_user_id=current_user.id,
            )
            flash("Hub transfer initiated and freight dispatched.", "success")
            return redirect(url_for("hubs.transfers"))
        except Exception as e:
            flash_route_error(log, "initiate hub transfer", e)

    ids = my_branch_ids()
    transfer_q = HubTransfer.query
    if ids is not None:
        branch_hub_ids = [h.id for h in Hub.query.filter(Hub.branch_id.in_(ids), Hub.is_deleted == False).all()] if ids else []
        if branch_hub_ids:
            transfer_q = transfer_q.filter(
                (HubTransfer.from_hub_id.in_(branch_hub_ids)) | (HubTransfer.to_hub_id.in_(branch_hub_ids))
            )
        else:
            transfer_q = transfer_q.filter(db.false())
    # Was a silent newest-30 cap (older manifests, incl. unreceived ones,
    # simply vanished); paging keeps the whole scoped set reachable.
    pg = paginate(transfer_q.order_by(HubTransfer.departed_at.desc(), HubTransfer.id.desc()))
    return render_template("hubs/transfers.html", form=form, transfers=pg.items, pagination=pg)


@hubs_bp.route("/transfers/<int:transfer_id>/receive", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "HUB_OPERATOR")
def receive_transfer(transfer_id):
    transfer_obj = db.session.get(HubTransfer, transfer_id)
    if transfer_obj:
        require_any_branch(
            transfer_obj.to_hub.branch_id if transfer_obj.to_hub else None,
            transfer_obj.from_hub.branch_id if transfer_obj.from_hub else None,
        )
    emp_id = current_user.employee.id if hasattr(current_user, "employee") and current_user.employee else None
    try:
        HubService.receive_transfer(
            transfer_id=transfer_id,
            employee_id=emp_id,
            actor_user_id=current_user.id,
        )
        flash("Hub transfer received and logged.", "success")
    except Exception as e:
        flash_route_error(log, "receive hub transfer", e)
    return redirect(url_for("hubs.transfers"))


@hubs_bp.route("/quick-scan", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "HUB_OPERATOR", "DISPATCHER")
def quick_scan():
    """Fast autofocus hub barcode scan box with wrong-hub destination warning."""
    branch_hubs = scope_by_branch(Hub.query.filter_by(is_deleted=False), Hub.branch_id).all()
    warning_msg = None
    last_tracking = request.args.get("last", "").strip().upper()
    selected_hub_id = request.form.get("hub_id", type=int) or (branch_hubs[0].id if branch_hubs else None)
    selected_scan = request.form.get("scan_code", "INBOUND").strip().upper()

    if request.method == "POST":
        tracking_no = (request.form.get("tracking_number") or "").strip().upper()
        hub_id = request.form.get("hub_id", type=int)
        force_scan = request.form.get("confirm_wrong_hub") == "1"
        hub = db.session.get(Hub, hub_id) if hub_id else None

        if not tracking_no or not hub:
            flash("Enter a tracking number and select a valid hub.", "danger")
            return redirect(url_for("hubs.quick_scan"))

        require_branch(hub.branch_id)
        sh = Shipment.query.filter_by(tracking_number=tracking_no, is_deleted=False).first()
        if not sh:
            flash(f"Parcel '{tracking_no}' not found.", "danger")
            return redirect(url_for("hubs.quick_scan"))

        if not force_scan and sh.destination_branch_id and sh.destination_branch_id != hub.branch_id and selected_scan == "DESTINATION_ARRIVAL":
            warning_msg = (
                f"Wrong-hub warning: parcel {sh.tracking_number} is bound for {sh.destination_branch.city if sh.destination_branch else 'another branch'}, "
                f"not {hub.branch.city if hub.branch else hub.name}. Tick override below if intentional."
            )
            recent_scans = ShipmentScan.query.filter_by(hub_id=hub.id, is_deleted=False).order_by(ShipmentScan.scanned_at.desc()).limit(15).all()
            return render_template(
                "hubs/quick_scan.html",
                hubs=branch_hubs,
                selected_hub_id=hub.id,
                selected_scan=selected_scan,
                pending_tracking=tracking_no,
                warning_msg=warning_msg,
                recent_scans=recent_scans,
            )

        emp_id = current_user.employee.id if hasattr(current_user, "employee") and current_user.employee else None
        if not emp_id:
            emp = Employee.query.filter_by(is_deleted=False).first()
            emp_id = emp.id if emp else 1
        try:
            HubService.record_scan(
                shipment_id=sh.id,
                hub_id=hub.id,
                employee_id=emp_id,
                scan_code=selected_scan,
                actor_user_id=current_user.id,
                notes="Fast hub scan",
            )
            flash(f"Scanned {sh.tracking_number} ({selected_scan}) at {hub.name}.", "success")
            return redirect(url_for("hubs.quick_scan", last=sh.tracking_number))
        except Exception as e:
            flash_route_error(log, "record quick scan", e)

    hub_ids = [h.id for h in branch_hubs]
    recent_scans = (
        ShipmentScan.query.filter(ShipmentScan.hub_id.in_(hub_ids), ShipmentScan.is_deleted == False)
        .order_by(ShipmentScan.scanned_at.desc())
        .limit(15)
        .all()
        if hub_ids
        else []
    )
    return render_template(
        "hubs/quick_scan.html",
        hubs=branch_hubs,
        selected_hub_id=selected_hub_id,
        selected_scan=selected_scan,
        last_tracking=last_tracking,
        warning_msg=warning_msg,
        recent_scans=recent_scans,
    )
