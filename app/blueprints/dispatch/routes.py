import logging
from datetime import datetime, date, timedelta
from flask import render_template, redirect, url_for, flash, request
from app.utils.helpers import flash_route_error

log = logging.getLogger(__name__)
from flask_login import login_required, current_user
from app.extensions import db
from app.blueprints.dispatch import dispatch_bp
from app.security.rbac import roles_required
from app.security.scope import scope_by_branch, require_branch, branch_choices, require_any_branch
from app.models.dispatch import Route, RouteStop, Vehicle, Driver
from app.models.organization import Branch, Employee
from app.models.shipments import Shipment
from app.forms.dispatch_forms import RouteForm, RouteStopForm, VehicleForm, DriverForm
from app.services.dispatch_service import DispatchService
from app.services.audit_service import log_audit
from app.utils.pagination import paginate

@dispatch_bp.route("/routes", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "DISPATCHER")
def routes():
    routes_pg = paginate(scope_by_branch(Route.query.filter_by(is_deleted=False), Route.branch_id).order_by(Route.route_date.desc(), Route.id.desc()))
    # The reschedule action queue pages separately so it cannot push the
    # routes table off the page; id gives it the stable order it lacked.
    reschedules_pg = paginate(
        scope_by_branch(
            Shipment.query.filter_by(reschedule_status="PENDING", is_deleted=False),
            Shipment.destination_branch_id,
            Shipment.origin_branch_id,
        ).order_by(Shipment.id),
        param="reschedules_page",
    )
    # Licence/service warnings stay unpaginated on purpose: a 30-day
    # alert banner that hid warnings behind a page link would be worse
    # than a long banner, and it is bounded by the fleet.
    today = date.today()
    soon = today + timedelta(days=30)
    expiring_drivers = scope_by_branch(
        Driver.query.join(Employee, Driver.employee_id == Employee.id).filter(
            Driver.is_deleted == False, Driver.license_expires_on <= soon
        ),
        Employee.primary_branch_id,
    ).all()
    service_due_vehicles = scope_by_branch(
        Vehicle.query.filter(
            Vehicle.is_deleted == False, Vehicle.service_due_on.isnot(None), Vehicle.service_due_on <= soon
        ),
        Vehicle.branch_id,
    ).all()
    return render_template(
        "dispatch/routes.html",
        routes=routes_pg.items,
        pagination=routes_pg,
        pending_reschedules=reschedules_pg.items,
        reschedules_pagination=reschedules_pg,
        expiring_drivers=expiring_drivers,
        service_due_vehicles=service_due_vehicles,
    )


@dispatch_bp.route("/reschedule/<int:shipment_id>/confirm", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "DISPATCHER")
def confirm_reschedule(shipment_id):
    sh = Shipment.query.filter_by(id=shipment_id, is_deleted=False).first_or_404()
    require_any_branch(sh.destination_branch_id, sh.origin_branch_id)
    sh.reschedule_status = "CONFIRMED"
    log_audit("CONFIRM_RESCHEDULE", "Shipment", sh.id, after={"slot": sh.preferred_slot}, user_id=current_user.id)
    db.session.commit()
    flash(f"Confirmed redelivery slot ({sh.preferred_slot}) for {sh.tracking_number}.", "success")
    return redirect(url_for("dispatch.routes"))

@dispatch_bp.route("/routes/new", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "DISPATCHER")
def new_route():
    form = RouteForm()
    branches = branch_choices(Branch.query.filter_by(is_deleted=False).all())
    drivers = scope_by_branch(
        Driver.query.join(Employee, Driver.employee_id == Employee.id).filter(Driver.is_deleted == False),
        Employee.primary_branch_id,
    ).all()
    vehicles = scope_by_branch(Vehicle.query.filter_by(is_deleted=False), Vehicle.branch_id).all()

    form.branch_id.choices = [(b.id, b.name) for b in branches]
    form.driver_id.choices = [(d.id, f"{d.employee.user.full_name} ({d.license_number})") for d in drivers]
    form.vehicle_id.choices = [(v.id, f"{v.plate_number} ({v.vehicle_type})") for v in vehicles]

    if form.validate_on_submit():
        require_branch(form.branch_id.data)
        try:
            route = DispatchService.create_route(
                branch_id=form.branch_id.data,
                driver_id=form.driver_id.data,
                vehicle_id=form.vehicle_id.data,
                route_code=form.route_code.data.strip().upper(),
                route_date=form.route_date.data,
                actor_user_id=current_user.id,
            )
            flash(f"Delivery route '{route.route_code}' created successfully.", "success")
            return redirect(url_for("dispatch.route_detail", route_id=route.id))
        except Exception as e:
            flash_route_error(log, "create route", e)

    return render_template("dispatch/new_route.html", form=form)

@dispatch_bp.route("/routes/<int:route_id>", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "DISPATCHER")
def route_detail(route_id):
    route = Route.query.filter_by(id=route_id, is_deleted=False).first_or_404()
    require_branch(route.branch_id)
    form = RouteStopForm()
    # Available undelivered shipments sorted by delivery time slot
    available_shipments = scope_by_branch(
        Shipment.query.filter(
            Shipment.shipment_status.in_(["BOOKED", "PICKED_UP", "AT_ORIGIN_HUB", "AT_DESTINATION_HUB", "DELIVERY_FAILED"]),
            Shipment.is_deleted == False,
        ),
        Shipment.origin_branch_id,
        Shipment.destination_branch_id,
    ).all()
    slot_order = {"MORNING": 0, "AFTERNOON": 1, "EVENING": 2, "ANYTIME": 3}
    available_shipments.sort(key=lambda s: (slot_order.get(s.preferred_slot or "ANYTIME", 3), s.id))
    form.shipment_id.choices = [(s.id, f"{s.tracking_number} — {s.shipment_status} [{s.preferred_slot}] ({s.weight_grams}g)") for s in available_shipments]

    used_grams = sum(st.shipment.weight_grams for st in route.stops if not st.is_deleted and st.shipment)
    cap_grams = route.vehicle.capacity_grams if route.vehicle else 50000

    if form.validate_on_submit():
        selected_sh = db.session.get(Shipment, form.shipment_id.data)
        add_grams = selected_sh.weight_grams if selected_sh else 0
        if cap_grams and (used_grams + add_grams) > cap_grams and request.form.get("allow_overload") != "1":
            flash(
                f"Route capacity exceeded: adding {add_grams}g brings total to {used_grams + add_grams}g "
                f"above vehicle limit ({cap_grams}g). Tick overload override if intentional.",
                "danger",
            )
            return render_template(
                "dispatch/route_detail.html",
                route=route,
                form=form,
                used_grams=used_grams,
                cap_grams=cap_grams,
                show_overload=True,
            )
        try:
            DispatchService.add_route_stop(
                route_id=route.id,
                shipment_id=form.shipment_id.data,
                stop_sequence=form.stop_sequence.data,
                stop_type=form.stop_type.data,
                actor_user_id=current_user.id,
            )
            flash(f"Stop #{form.stop_sequence.data} added to route.", "success")
            return redirect(url_for("dispatch.route_detail", route_id=route.id))
        except Exception as e:
            flash_route_error(log, "add route stop", e)

    today = date.today()
    soon = today + timedelta(days=30)
    warnings = []
    if route.driver and route.driver.license_expires_on <= soon:
        warnings.append(f"Driver licence expires on {route.driver.license_expires_on}.")
    if route.vehicle and route.vehicle.service_due_on and route.vehicle.service_due_on <= soon:
        warnings.append(f"Vehicle maintenance due on {route.vehicle.service_due_on}.")
    if cap_grams and used_grams > cap_grams:
        warnings.append(f"Route load ({used_grams}g) exceeds vehicle capacity ({cap_grams}g).")

    return render_template(
        "dispatch/route_detail.html",
        route=route,
        form=form,
        used_grams=used_grams,
        cap_grams=cap_grams,
        warnings=warnings,
    )

@dispatch_bp.route("/vehicles", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "DISPATCHER")
def vehicles():
    form = VehicleForm()
    branches = branch_choices(Branch.query.filter_by(is_deleted=False).all())
    form.branch_id.choices = [(b.id, b.name) for b in branches]

    if form.validate_on_submit():
        require_branch(form.branch_id.data)
        v = Vehicle(
            branch_id=form.branch_id.data,
            plate_number=form.plate_number.data.strip().upper(),
            vehicle_type=form.vehicle_type.data,
            capacity_grams=form.capacity_grams.data,
            service_due_on=form.service_due_on.data,
            created_by=current_user.id,
        )
        db.session.add(v)
        db.session.commit()
        flash(f"Vehicle '{v.plate_number}' added.", "success")
        return redirect(url_for("dispatch.vehicles"))

    pg = paginate(scope_by_branch(Vehicle.query.filter_by(is_deleted=False), Vehicle.branch_id).order_by(Vehicle.id))
    return render_template("dispatch/vehicles.html", form=form, vehicles=pg.items, pagination=pg)

@dispatch_bp.route("/drivers", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "DISPATCHER")
def drivers():
    form = DriverForm()
    # Unlinked employees or staff in user's branch
    employees = scope_by_branch(Employee.query.filter_by(is_deleted=False), Employee.primary_branch_id).all()
    form.employee_id.choices = [(e.id, f"{e.user.full_name} ({e.employee_no})") for e in employees]

    if form.validate_on_submit():
        emp = Employee.query.filter_by(id=form.employee_id.data, is_deleted=False).first()
        if emp:
            require_branch(emp.primary_branch_id)
        d = Driver(
            employee_id=form.employee_id.data,
            license_number=form.license_number.data.strip().upper(),
            license_expires_on=form.license_expires_on.data,
            created_by=current_user.id,
        )
        db.session.add(d)
        db.session.commit()
        flash(f"Driver profile for '{d.employee.user.full_name}' created.", "success")
        return redirect(url_for("dispatch.drivers"))

    # The employee join is many-to-one: one counted row per driver.
    pg = paginate(scope_by_branch(
        Driver.query.join(Employee, Driver.employee_id == Employee.id).filter(Driver.is_deleted == False),
        Employee.primary_branch_id,
    ).order_by(Driver.id))
    return render_template("dispatch/drivers.html", form=form, drivers=pg.items, pagination=pg)
