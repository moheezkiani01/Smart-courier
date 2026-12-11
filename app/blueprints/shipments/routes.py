import logging
from datetime import datetime
from flask import render_template, redirect, url_for, flash, request, abort
from app.utils.helpers import flash_route_error

log = logging.getLogger(__name__)
from flask_login import login_required, current_user
from sqlalchemy.orm import joinedload
from app.extensions import db
from app.blueprints.shipments import shipments_bp
from app.security.rbac import roles_required
from app.security.scope import is_super, my_branch_ids, scope_by_branch, require_branch, require_any_branch, branch_choices
from app.models.shipments import Shipment, ShipmentAddress, ShipmentItem, PickupRequest, PickupAssignment, ShipmentStatusHistory
from app.models.support import CustomerFeedback
from app.models.catalog import Customer, CustomerAddress, RecipientProfile, RecipientAddress, ServiceType, ParcelCategory, PackagingType
from app.models.organization import Branch, Employee, ServiceZone, BranchZone
from app.models.dispatch import Driver, Vehicle
from app.forms.shipment_forms import ShipmentBookingForm, TransitionForm, PickupAssignForm
from app.services.shipment_service import ShipmentService
from app.services.audit_service import log_audit
from app.utils.pagination import paginate


def _current_driver():
    emp = getattr(current_user, "employee", None)
    return emp.driver_profile if emp else None


def _driver_shipment_ids(driver, include_cod=False):
    """Shipment ids a driver is linked to.

    Always: shipments assigned to them (a stop on one of their routes, or
    a pickup assigned to them). With ``include_cod`` (read-only views
    only): also shipments whose COD they collected, and shipments in a
    COD handover they submitted -- /driver/cash links exactly those, and
    they used to 403 when the driver was no longer (or never) the route
    driver. Write actions (status transition) must NOT pass include_cod:
    having collected cash once is not authority to move a parcel.
    """
    from app.models.dispatch import Route, RouteStop

    ids = {
        row[0]
        for row in db.session.query(RouteStop.shipment_id)
        .join(Route, RouteStop.route_id == Route.id)
        .filter(
            Route.driver_id == driver.id,
            Route.is_deleted == False,
            RouteStop.is_deleted == False,
        )
        .all()
    }
    ids.update(
        row[0]
        for row in db.session.query(PickupRequest.shipment_id)
        .join(PickupAssignment, PickupAssignment.pickup_request_id == PickupRequest.id)
        .filter(
            PickupAssignment.driver_id == driver.id,
            PickupAssignment.is_deleted == False,
            PickupRequest.is_deleted == False,
        )
        .all()
    )
    if include_cod:
        from app.models.finance import CodCollection, CodHandover, CodHandoverItem

        ids.update(
            row[0]
            for row in db.session.query(CodCollection.shipment_id)
            .filter(
                CodCollection.collected_by_driver_id == driver.id,
                CodCollection.is_deleted == False,
            )
            .all()
        )
        ids.update(
            row[0]
            for row in db.session.query(CodCollection.shipment_id)
            .join(CodHandoverItem, CodHandoverItem.cod_collection_id == CodCollection.id)
            .join(CodHandover, CodHandoverItem.handover_id == CodHandover.id)
            .filter(
                CodHandover.driver_id == driver.id,
                CodHandover.is_deleted == False,
                CodHandoverItem.is_deleted == False,
                CodCollection.is_deleted == False,
            )
            .all()
        )
    return ids


def _require_driver_shipment(shipment, include_cod=False):
    driver = _current_driver()
    if not driver or shipment.id not in _driver_shipment_ids(driver, include_cod=include_cod):
        abort(403)


@shipments_bp.route("/", methods=["GET"])
@login_required
def index():
    q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    query = Shipment.query.filter_by(is_deleted=False)

    # Customer, Driver & Branch scope restriction
    if current_user.has_role("CUSTOMER") and not current_user.has_role("SUPER_ADMIN"):
        if hasattr(current_user, "customer") and current_user.customer:
            query = query.filter_by(customer_id=current_user.customer.id)
        else:
            query = query.filter(Shipment.id == -1)
    elif current_user.has_role("DRIVER") and not is_super():
        driver = _current_driver()
        if driver:
            all_ids = _driver_shipment_ids(driver, include_cod=True)
            query = query.filter(Shipment.id.in_(all_ids) if all_ids else Shipment.id == -1)
        else:
            query = query.filter(Shipment.id == -1)
    else:
        query = scope_by_branch(query, Shipment.origin_branch_id, Shipment.destination_branch_id)

    if q:
        query = query.filter(Shipment.tracking_number.contains(q))
    if status_filter == "LATE":
        from datetime import date
        query = query.filter(
            Shipment.promised_delivery_date.isnot(None),
            Shipment.promised_delivery_date < date.today(),
            Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED", "RETURNED_TO_SENDER"]),
        )
    elif status_filter:
        query = query.filter(Shipment.shipment_status == status_filter)

    # The template reads s.customer.full_name, s.destination_branch.city and
    # s.service_type.name per row; all three are many-to-one, so joining them
    # here keeps the whole list to one statement (no row duplication, and a
    # missing destination branch stays None) instead of a lazy round trip
    # per distinct customer / branch / service.
    # id breaks booked_at ties so rows cannot repeat/skip across pages.
    # The joinedloads are many-to-one, so the count is one row per shipment.
    pg = paginate(
        query.options(
            joinedload(Shipment.customer),
            joinedload(Shipment.destination_branch),
            joinedload(Shipment.service_type),
        ).order_by(Shipment.booked_at.desc(), Shipment.id.desc())
    )
    return render_template("shipments/index.html", shipments=pg.items, pagination=pg, q=q, current_status=status_filter)

@shipments_bp.route("/new", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "BOOKING_AGENT", "CUSTOMER")
def new():
    form = ShipmentBookingForm()
    customers = Customer.query.filter_by(is_deleted=False).all()
    branches = Branch.query.filter_by(is_deleted=False).all()
    services = ServiceType.query.filter_by(is_deleted=False).all()
    categories = ParcelCategory.query.filter_by(is_deleted=False).all()
    packages = PackagingType.query.filter_by(is_deleted=False).all()
    zones = ServiceZone.query.filter_by(is_deleted=False).all()

    is_customer = current_user.has_role("CUSTOMER") and not (
        current_user.has_role("SUPER_ADMIN") or current_user.has_role("BRANCH_MANAGER") or current_user.has_role("BOOKING_AGENT")
    )

    # 1. Ensure customer profile exists if logged in as customer
    if is_customer:
        if not (hasattr(current_user, "customer") and current_user.customer):
            cust = Customer(
                user_id=current_user.id,
                customer_code=f"CUST-{current_user.id:04d}",
                full_name=current_user.full_name,
                phone=current_user.phone or "+923000000000",
                email=current_user.email,
                created_by=current_user.id,
            )
            db.session.add(cust)
            db.session.commit()

        # Choices for saved addresses and recipients
        saved_addrs = [(0, "-- Enter New Sender Address --")]
        for a in current_user.customer.addresses:
            if not a.is_deleted:
                saved_addrs.append((a.id, f"{a.label}: {a.line1}, {a.city}"))
        form.use_saved_sender_address.choices = saved_addrs

        saved_recips = [(0, "-- Enter New Recipient Details --")]
        for r in current_user.customer.recipient_profiles:
            if not r.is_deleted:
                saved_recips.append((r.id, f"{r.name} ({r.phone})"))
        form.use_saved_recipient.choices = saved_recips

        form.customer_id.choices = [(current_user.customer.id, current_user.customer.full_name)]
        if request.method == "GET":
            form.customer_id.data = current_user.customer.id
            if not form.sender_name.data:
                form.sender_name.data = current_user.full_name
            if not form.sender_phone.data:
                form.sender_phone.data = current_user.phone or ""
            if current_user.customer.addresses and not form.sender_line1.data:
                first_addr = [a for a in current_user.customer.addresses if not a.is_deleted]
                if first_addr:
                    form.sender_line1.data = first_addr[0].line1
                    form.sender_city.data = first_addr[0].city
                    form.sender_zone_id.data = first_addr[0].zone_id
                    form.sender_postal.data = first_addr[0].postal_code or ""
    else:
        form.customer_id.choices = [(c.id, f"{c.full_name} ({c.customer_code})") for c in customers]
        form.use_saved_sender_address.choices = [(0, "None")]
        form.use_saved_recipient.choices = [(0, "None")]

    if is_customer or is_super():
        allowed_origins = branches if is_customer else branch_choices(branches)
        form.origin_branch_id.choices = [(0, "-- Auto-assign from zone --")] + [(b.id, f"{b.name} ({b.city})") for b in allowed_origins]
    else:
        allowed_origins = branch_choices(branches)
        form.origin_branch_id.choices = [(b.id, f"{b.name} ({b.city})") for b in allowed_origins]
        if request.method == "GET" and allowed_origins and not form.origin_branch_id.data:
            form.origin_branch_id.data = allowed_origins[0].id

    form.destination_branch_id.choices = [(0, "-- Auto-assign from zone --")] + [(b.id, f"{b.name} ({b.city})") for b in branches]
    form.service_type_id.choices = [(s.id, s.name) for s in services]
    form.parcel_category_id.choices = [(c.id, c.name) for c in categories]
    form.packaging_type_id.choices = [(p.id, f"{p.name} (+{p.fee_paisa // 100} PKR)") for p in packages]
    form.sender_zone_id.choices = [(z.id, f"{z.name} ({z.city})") for z in zones]
    form.recipient_zone_id.choices = [(z.id, f"{z.name} ({z.city})") for z in zones]

    if form.validate_on_submit():
        # Enforce Customer Identity Server-Side
        if is_customer:
            target_customer_id = current_user.customer.id
        else:
            target_customer_id = form.customer_id.data
            if not target_customer_id:
                flash("Please select a customer account.", "danger")
                return render_template("shipments/new.html", form=form, is_customer=is_customer)

        # Determine origin & destination branches without silent branch-1 fallback
        origin_branch_id = form.origin_branch_id.data if form.origin_branch_id.data and form.origin_branch_id.data > 0 else None
        if not origin_branch_id:
            bz = BranchZone.query.filter_by(zone_id=form.sender_zone_id.data, is_deleted=False).first()
            origin_branch_id = bz.branch_id if bz else None
        if not origin_branch_id:
            flash("Please select a valid origin branch for this shipment.", "danger")
            return render_template("shipments/new.html", form=form, is_customer=is_customer)
        if not is_customer:
            require_branch(origin_branch_id)

        dest_branch_id = form.destination_branch_id.data if form.destination_branch_id.data and form.destination_branch_id.data > 0 else None
        if not dest_branch_id:
            bz = BranchZone.query.filter_by(zone_id=form.recipient_zone_id.data, is_deleted=False).first()
            dest_branch_id = bz.branch_id if bz else None
        if not dest_branch_id:
            flash("Could not determine destination branch for selected recipient zone.", "danger")
            return render_template("shipments/new.html", form=form, is_customer=is_customer)

        # Financial values (support both PKR and paisa fields)
        if form.declared_value_pkr.data:
            declared_value_paisa = int(form.declared_value_pkr.data) * 100
        else:
            declared_value_paisa = int(form.declared_value_paisa.data or 0)

        if form.cod_due_pkr.data:
            cod_due_paisa = int(form.cod_due_pkr.data) * 100
        else:
            cod_due_paisa = int(form.cod_due_paisa.data or 0)

        # Pickup options
        schedule_pickup = (form.pickup_type.data == "PICKUP") if hasattr(form, "pickup_type") and form.pickup_type.data else form.schedule_pickup.data
        time_slot = form.pickup_time_slot.data if hasattr(form, "pickup_time_slot") else ""
        raw_notes = form.pickup_notes.data.strip() if form.pickup_notes.data else ""
        pickup_notes = f"[{time_slot}] {raw_notes}".strip() if time_slot and raw_notes else (raw_notes or time_slot or None)

        sender_data = {
            "name": form.sender_name.data.strip(),
            "phone": form.sender_phone.data.strip(),
            "zone_id": form.sender_zone_id.data,
            "line1": form.sender_line1.data.strip(),
            "city": form.sender_city.data.strip(),
            "postal_code": form.sender_postal.data.strip() if form.sender_postal.data else None,
            "landmark": form.sender_landmark.data.strip() if form.sender_landmark.data else None,
            "call_before_arrival": bool(form.sender_call_before.data),
        }
        recipient_data = {
            "name": form.recipient_name.data.strip(),
            "phone": form.recipient_phone.data.strip(),
            "zone_id": form.recipient_zone_id.data,
            "line1": form.recipient_line1.data.strip(),
            "city": form.recipient_city.data.strip(),
            "postal_code": form.recipient_postal.data.strip() if form.recipient_postal.data else None,
            "landmark": form.recipient_landmark.data.strip() if form.recipient_landmark.data else None,
            "call_before_arrival": bool(form.recipient_call_before.data),
        }
        items_data = [{
            "description": form.item_description.data.strip(),
            "quantity": form.item_quantity.data,
            "weight_grams": form.weight_grams.data,
            "declared_value_paisa": declared_value_paisa,
        }]

        # Optional: Save sender address to Address Book
        if form.save_sender_address.data and is_customer and current_user.customer:
            try:
                new_addr = CustomerAddress(
                    customer_id=current_user.customer.id,
                    zone_id=form.sender_zone_id.data,
                    label="Saved Address",
                    line1=sender_data["line1"],
                    city=sender_data["city"],
                    postal_code=sender_data["postal_code"],
                    created_by=current_user.id,
                )
                db.session.add(new_addr)
            except Exception:
                pass

        # Optional: Save recipient to Address Book
        if form.save_recipient.data and is_customer and current_user.customer:
            try:
                recip_p = RecipientProfile(
                    customer_id=current_user.customer.id,
                    name=recipient_data["name"],
                    phone=recipient_data["phone"],
                    created_by=current_user.id,
                )
                db.session.add(recip_p)
                db.session.flush()
                recip_a = RecipientAddress(
                    recipient_id=recip_p.id,
                    zone_id=form.recipient_zone_id.data,
                    line1=recipient_data["line1"],
                    city=recipient_data["city"],
                    postal_code=recipient_data["postal_code"],
                    created_by=current_user.id,
                )
                db.session.add(recip_a)
            except Exception:
                pass

        try:
            shipment = ShipmentService.book_shipment(
                customer_id=target_customer_id,
                origin_branch_id=origin_branch_id,
                destination_branch_id=dest_branch_id,
                service_type_id=form.service_type_id.data,
                parcel_category_id=form.parcel_category_id.data,
                packaging_type_id=form.packaging_type_id.data,
                sender_data=sender_data,
                recipient_data=recipient_data,
                items_data=items_data,
                actor_user_id=current_user.id,
                declared_value_paisa=declared_value_paisa,
                cod_due_paisa=cod_due_paisa,
                discount_code=form.discount_code.data.strip() if form.discount_code.data else None,
                schedule_pickup=schedule_pickup,
                pickup_notes=pickup_notes,
                preferred_slot=form.preferred_slot.data if hasattr(form, "preferred_slot") else "ANYTIME",
                slot_note=form.slot_note.data if hasattr(form, "slot_note") else None,
            )
            flash(f"Shipment booked successfully! Tracking Number: {shipment.tracking_number}", "success")
            return redirect(url_for("shipments.show", shipment_id=shipment.id))
        except Exception as e:
            flash_route_error(log, "book shipment", e)

    if request.method == "GET":
        repeat_id = request.args.get("repeat", type=int)
        if repeat_id:
            src = Shipment.query.filter_by(id=repeat_id, is_deleted=False).first()
            if src:
                if is_customer and current_user.customer and src.customer_id != current_user.customer.id:
                    abort(403)
                if not is_customer:
                    require_any_branch(src.origin_branch_id, src.destination_branch_id)
                if src.sender_address:
                    form.sender_name.data = src.sender_address.person_name
                    form.sender_phone.data = src.sender_address.phone
                    form.sender_line1.data = src.sender_address.line1
                    form.sender_city.data = src.sender_address.city
                    form.sender_postal.data = src.sender_address.postal_code
                    form.sender_landmark.data = src.sender_address.landmark
                    form.sender_zone_id.data = src.sender_address.zone_id
                if src.recipient_address:
                    form.recipient_name.data = src.recipient_address.person_name
                    form.recipient_phone.data = src.recipient_address.phone
                    form.recipient_line1.data = src.recipient_address.line1
                    form.recipient_city.data = src.recipient_address.city
                    form.recipient_postal.data = src.recipient_address.postal_code
                    form.recipient_landmark.data = src.recipient_address.landmark
                    form.recipient_zone_id.data = src.recipient_address.zone_id
                form.service_type_id.data = src.service_type_id
                form.parcel_category_id.data = src.parcel_category_id
                form.packaging_type_id.data = src.packaging_type_id
                form.weight_grams.data = src.weight_grams
                form.preferred_slot.data = src.preferred_slot
                form.slot_note.data = src.slot_note
                if src.items:
                    form.item_description.data = src.items[0].description

    return render_template("shipments/new.html", form=form, is_customer=is_customer)

@shipments_bp.route("/<int:shipment_id>", methods=["GET"], endpoint="show")
@shipments_bp.route("/<int:shipment_id>", methods=["GET"], endpoint="details")
@login_required
def show(shipment_id):
    shipment = Shipment.query.filter_by(id=shipment_id, is_deleted=False).first_or_404()

    # Customer, Driver & Branch scope isolation
    if current_user.has_role("CUSTOMER") and not is_super():
        if not (current_user.customer and current_user.customer.id == shipment.customer_id):
            abort(403)
    elif current_user.has_role("DRIVER") and not current_user.has_role("SUPER_ADMIN"):
        _require_driver_shipment(shipment, include_cod=True)
    else:
        require_any_branch(shipment.origin_branch_id, shipment.destination_branch_id)

    transition_form = TransitionForm()
    allowed_next = ShipmentService.ALLOWED_TRANSITIONS.get(shipment.shipment_status, [])
    transition_form.target_status.choices = [(s, s) for s in allowed_next]

    pickup_form = PickupAssignForm()
    drivers = scope_by_branch(
        Driver.query.join(Employee, Driver.employee_id == Employee.id).filter(Driver.is_deleted == False),
        Employee.primary_branch_id,
    ).all()
    vehicles = scope_by_branch(Vehicle.query.filter_by(is_deleted=False), Vehicle.branch_id).all()
    pickup_form.driver_id.choices = [(d.id, f"{d.employee.user.full_name} ({d.license_number})") for d in drivers]
    pickup_form.vehicle_id.choices = [(0, "None")] + [(v.id, f"{v.plate_number} ({v.vehicle_type})") for v in vehicles]

    return render_template(
        "shipments/show.html",
        shipment=shipment,
        transition_form=transition_form,
        pickup_form=pickup_form,
        allowed_next=allowed_next,
    )

@shipments_bp.route("/<int:shipment_id>/transition", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "HUB_OPERATOR", "DISPATCHER", "DRIVER")
def transition(shipment_id):
    shipment = Shipment.query.filter_by(id=shipment_id, is_deleted=False).first_or_404()

    # Ownership and assignment checks
    if current_user.has_role("DRIVER") and not current_user.has_role("SUPER_ADMIN"):
        _require_driver_shipment(shipment)
    else:
        require_any_branch(shipment.origin_branch_id, shipment.destination_branch_id)

    target_status = request.form.get("target_status")
    reason = request.form.get("reason", "").strip() or None

    try:
        ShipmentService.transition(
            shipment_id=shipment.id,
            target_status=target_status,
            actor_user_id=current_user.id,
            reason=reason,
        )
        flash(f"Shipment status transitioned to {target_status}.", "success")
    except Exception as e:
        flash_route_error(log, "transition shipment status", e)

    return redirect(url_for("shipments.show", shipment_id=shipment.id))

@shipments_bp.route("/<int:shipment_id>/pickup/assign", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "DISPATCHER")
def assign_pickup(shipment_id):
    shipment = Shipment.query.filter_by(id=shipment_id, is_deleted=False).first_or_404()
    if not shipment.pickup_requests:
        flash("No pickup request found on this shipment.", "warning")
        return redirect(url_for("shipments.show", shipment_id=shipment.id))

    require_any_branch(shipment.origin_branch_id, shipment.destination_branch_id)

    pickup_req = shipment.pickup_requests[0]
    try:
        driver_id = int(request.form.get("driver_id", 0))
        veh_val = int(request.form.get("vehicle_id", 0))
        vehicle_id = veh_val if veh_val > 0 else None
    except (ValueError, TypeError):
        flash("Invalid assignment inputs.", "danger")
        return redirect(url_for("shipments.show", shipment_id=shipment.id))

    driver = db.session.get(Driver, driver_id)
    if not driver:
        flash("Selected driver not found.", "danger")
        return redirect(url_for("shipments.show", shipment_id=shipment.id))

    try:
        assignment = PickupAssignment(
            pickup_request_id=pickup_req.id,
            employee_id=driver.employee_id,
            driver_id=driver.id,
            vehicle_id=vehicle_id,
            assigned_at=datetime.utcnow(),
            created_by=current_user.id,
        )
        db.session.add(assignment)

        ShipmentService.transition(
            shipment_id=shipment.id,
            target_status="PICKUP_ASSIGNED",
            actor_user_id=current_user.id,
            reason=f"Pickup assigned to driver {driver.employee.user.full_name}",
        )
        flash("Pickup assigned successfully.", "success")
    except Exception as e:
        flash_route_error(log, "assign pickup", e)

    return redirect(url_for("shipments.show", shipment_id=shipment.id))

@shipments_bp.route("/<int:shipment_id>/label", methods=["GET"])
@login_required
def label(shipment_id):
    shipment = Shipment.query.filter_by(id=shipment_id, is_deleted=False).first_or_404()

    # Access scoping
    if current_user.has_role("CUSTOMER") and not is_super():
        if not (current_user.customer and current_user.customer.id == shipment.customer_id):
            abort(403)
    elif current_user.has_role("DRIVER") and not current_user.has_role("SUPER_ADMIN"):
        _require_driver_shipment(shipment, include_cod=True)
    else:
        require_any_branch(shipment.origin_branch_id, shipment.destination_branch_id)

    return render_template("shipments/label.html", shipment=shipment)

@shipments_bp.route("/<int:shipment_id>/documents/<int:document_id>", methods=["GET"])
@login_required
def download_document(shipment_id, document_id):
    import os
    from flask import send_from_directory, current_app
    from app.models.shipments import ShipmentDocument

    shipment = Shipment.query.filter_by(id=shipment_id, is_deleted=False).first_or_404()

    # Access scoping
    if current_user.has_role("CUSTOMER") and not is_super():
        if not (current_user.customer and current_user.customer.id == shipment.customer_id):
            abort(403)
    elif current_user.has_role("DRIVER") and not is_super():
        _require_driver_shipment(shipment, include_cod=True)
    elif not is_super():
        require_any_branch(shipment.origin_branch_id, shipment.destination_branch_id)

    doc = ShipmentDocument.query.filter_by(id=document_id, shipment_id=shipment.id, is_deleted=False).first_or_404()
    if doc.document_blob:
        from flask import Response
        return Response(
            doc.document_blob,
            mimetype=doc.mime_type or "application/octet-stream",
            headers={"Content-Disposition": f'inline; filename="{doc.original_filename or "document"}"'},
        )
    doc_dir = os.path.join(current_app.config.get("UPLOAD_FOLDER", os.path.join(os.getcwd(), "uploads")), "documents")
    file_path = os.path.join(doc_dir, doc.stored_filename)
    if not os.path.isfile(file_path):
        try:
            from app.services.viva_full_seed_service import ensure_demo_pdf_document
            ensure_demo_pdf_document(doc_dir, doc.stored_filename, f"Smart Courier - {doc.original_filename}")
        except Exception:
            flash("Consignment document file not found on server disk.", "warning")
            return redirect(url_for("shipments.show", shipment_id=shipment.id))

    return send_from_directory(
        doc_dir,
        doc.stored_filename,
        download_name=doc.original_filename,
        mimetype=doc.mime_type,
        as_attachment=False,
    )


@shipments_bp.route("/<int:shipment_id>/feedback", methods=["POST"])
@login_required
def submit_feedback(shipment_id):
    shipment = Shipment.query.filter_by(id=shipment_id, is_deleted=False).first_or_404()
    if not (
        current_user.has_role("CUSTOMER")
        and not is_super()
        and current_user.customer
        and current_user.customer.id == shipment.customer_id
    ):
        abort(403)

    if shipment.shipment_status != "DELIVERED":
        flash("Feedback can only be submitted for delivered parcels.", "warning")
        return redirect(url_for("shipments.show", shipment_id=shipment.id))

    try:
        rating = int(request.form.get("rating", 0))
    except (ValueError, TypeError):
        rating = 0
    if rating < 1 or rating > 5:
        flash("Please choose a rating between 1 and 5 stars.", "danger")
        return redirect(url_for("shipments.show", shipment_id=shipment.id))

    comment = (request.form.get("comment") or "").strip()[:500] or None
    existing = CustomerFeedback.query.filter_by(shipment_id=shipment.id, is_deleted=False).first()
    if existing:
        existing.rating = rating
        existing.comment = comment
        existing.updated_at = datetime.utcnow()
        existing.updated_by = current_user.id
        log_audit("UPDATE_FEEDBACK", "CustomerFeedback", existing.id, after={"rating": rating}, user_id=current_user.id)
        flash("Your delivery feedback has been updated.", "success")
    else:
        fb = CustomerFeedback(
            shipment_id=shipment.id,
            customer_id=current_user.customer.id,
            rating=rating,
            comment=comment,
            created_by=current_user.id,
        )
        db.session.add(fb)
        db.session.flush()
        log_audit("SUBMIT_FEEDBACK", "CustomerFeedback", fb.id, after={"rating": rating, "shipment_id": shipment.id}, user_id=current_user.id)
        flash("Thank you for rating your delivery!", "success")

    db.session.commit()
    return redirect(url_for("shipments.show", shipment_id=shipment.id))


@shipments_bp.route("/<int:shipment_id>/photos", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "HUB_OPERATOR", "DISPATCHER", "DRIVER")
def upload_photo(shipment_id):
    from app.models.shipments import ShipmentDocument
    from app.services.cod_handover_service import read_receipt

    shipment = Shipment.query.filter_by(id=shipment_id, is_deleted=False).first_or_404()
    if current_user.has_role("DRIVER") and not is_super():
        # Write action: assigned shipments only (no COD-only access).
        _require_driver_shipment(shipment)
    elif not is_super():
        require_any_branch(shipment.origin_branch_id, shipment.destination_branch_id)

    photo_type = (request.form.get("photo_type") or "PARCEL_PHOTO").strip().upper()
    if photo_type not in ("PICKUP_PHOTO", "HUB_PHOTO", "DELIVERY_PHOTO", "PARCEL_PHOTO"):
        photo_type = "PARCEL_PHOTO"

    f = request.files.get("photo")
    try:
        blob, mime, ext = read_receipt(f)
        if mime not in ("image/jpeg", "image/png"):
            raise ValueError("Parcel condition photos must be JPG or PNG images.")
        doc = ShipmentDocument(
            shipment_id=shipment.id,
            uploaded_by_user_id=current_user.id,
            document_type=photo_type,
            stored_filename=f"photo_{shipment.tracking_number}_{photo_type.lower()}{ext}",
            original_filename=f"{photo_type.lower()}_{shipment.tracking_number}{ext}",
            mime_type=mime,
            file_size=len(blob),
            document_blob=blob,
            created_by=current_user.id,
        )
        db.session.add(doc)
        log_audit("UPLOAD_PARCEL_PHOTO", "Shipment", shipment.id, after={"type": photo_type, "size": len(blob)}, user_id=current_user.id)
        db.session.commit()
        flash("Parcel condition photo uploaded.", "success")
    except Exception as e:
        flash_route_error(log, "upload parcel photo", e)
    return redirect(url_for("shipments.show", shipment_id=shipment.id))


@shipments_bp.route("/<int:shipment_id>/otp-override", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "DISPATCHER")
def otp_override(shipment_id):
    from app.services.dispatch_service import DispatchService

    shipment = Shipment.query.filter_by(id=shipment_id, is_deleted=False).first_or_404()
    if not is_super():
        require_any_branch(shipment.origin_branch_id, shipment.destination_branch_id)

    reason = request.form.get("reason", "")
    try:
        new_otp = DispatchService.override_otp_lock(shipment.id, current_user.id, reason)
        flash(f"Delivery OTP reset & unlocked. New simulated OTP: {new_otp}", "success")
    except Exception as e:
        flash_route_error(log, "override OTP lock", e)
    return redirect(url_for("shipments.show", shipment_id=shipment.id))

