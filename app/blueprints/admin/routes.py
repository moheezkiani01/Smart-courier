from datetime import datetime
from flask import render_template, redirect, url_for, flash, request, abort
from flask_login import login_required, current_user
from app.extensions import db
from app.blueprints.admin import admin_bp
from app.security.rbac import roles_required
from app.security.scope import my_branch_ids, scope_by_branch, require_branch, branch_choices
from app.models.auth import User, Role, UserRole
from app.models.catalog import Customer
from app.models.dispatch import Driver
from app.models.organization import Branch, Hub, Employee, EmployeeBranch, ServiceZone, BranchZone
from app.models.support import AuditLog
from app.forms.admin_forms import BranchForm, HubForm, EmployeeForm, EditUserForm, ServiceZoneForm
from app.services.audit_service import log_audit
from app.utils.helpers import generate_customer_code
from app.utils.pagination import paginate, paginate_list

@admin_bp.route("/branches", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def branches():
    branch_list = scope_by_branch(Branch.query.filter_by(is_deleted=False), Branch.id).all()
    return render_template("admin/branches.html", branches=branch_list)

@admin_bp.route("/branches/new", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN")
def new_branch():
    form = BranchForm()
    if form.validate_on_submit():
        branch = Branch(
            code=form.code.data.strip().upper(),
            name=form.name.data.strip(),
            phone=form.phone.data.strip() if form.phone.data else None,
            city=form.city.data.strip(),
            address_line=form.address_line.data.strip(),
            created_by=current_user.id
        )
        db.session.add(branch)
        db.session.flush()
        log_audit("CREATE_BRANCH", "Branch", branch.id, after={"code": branch.code, "name": branch.name}, user_id=current_user.id)
        db.session.commit()
        flash(f"Branch '{branch.name}' created successfully.", "success")
        return redirect(url_for("admin.branches"))
    return render_template("admin/branch_form.html", form=form, title="Create Branch")

@admin_bp.route("/branches/<int:branch_id>/edit", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def edit_branch(branch_id):
    require_branch(branch_id)
    branch = Branch.query.filter_by(id=branch_id, is_deleted=False).first_or_404()
    form = BranchForm(obj=branch)
    if form.validate_on_submit():
        before_state = {"name": branch.name, "city": branch.city, "phone": branch.phone}
        branch.name = form.name.data.strip()
        branch.phone = form.phone.data.strip() if form.phone.data else None
        branch.city = form.city.data.strip()
        branch.address_line = form.address_line.data.strip()
        branch.updated_at = datetime.utcnow()
        branch.updated_by = current_user.id
        log_audit("UPDATE_BRANCH", "Branch", branch.id, before=before_state, after={"name": branch.name, "city": branch.city}, user_id=current_user.id)
        db.session.commit()
        flash(f"Branch '{branch.name}' updated successfully.", "success")
        return redirect(url_for("admin.branches"))
    return render_template("admin/branch_form.html", form=form, title="Edit Branch", branch=branch)

@admin_bp.route("/branches/<int:branch_id>/deactivate", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN")
def deactivate_branch(branch_id):
    branch = Branch.query.filter_by(id=branch_id, is_deleted=False).first_or_404()
    branch.soft_delete(user_id=current_user.id)
    log_audit("DEACTIVATE_BRANCH", "Branch", branch.id, user_id=current_user.id)
    db.session.commit()
    flash(f"Branch '{branch.name}' deactivated.", "info")
    return redirect(url_for("admin.branches"))

# HUBS
@admin_bp.route("/hubs", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def hubs():
    hub_list = scope_by_branch(Hub.query.filter_by(is_deleted=False), Hub.branch_id).all()
    return render_template("admin/hubs.html", hubs=hub_list)

@admin_bp.route("/hubs/new", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def new_hub():
    form = HubForm()
    branches = branch_choices(Branch.query.filter_by(is_deleted=False).all())
    form.branch_id.choices = [(b.id, f"{b.name} ({b.city})") for b in branches]
    if form.validate_on_submit():
        require_branch(form.branch_id.data)
        hub = Hub(
            branch_id=form.branch_id.data,
            code=form.code.data.strip().upper(),
            name=form.name.data.strip(),
            location_note=form.location_note.data.strip() if form.location_note.data else None,
            created_by=current_user.id
        )
        db.session.add(hub)
        db.session.flush()
        log_audit("CREATE_HUB", "Hub", hub.id, after={"code": hub.code, "name": hub.name}, user_id=current_user.id)
        db.session.commit()
        flash(f"Hub '{hub.name}' created successfully.", "success")
        return redirect(url_for("admin.hubs"))
    return render_template("admin/hub_form.html", form=form, title="Create Hub")

@admin_bp.route("/hubs/<int:hub_id>/deactivate", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN")
def deactivate_hub(hub_id):
    hub = Hub.query.filter_by(id=hub_id, is_deleted=False).first_or_404()
    hub.soft_delete(user_id=current_user.id)
    log_audit("DEACTIVATE_HUB", "Hub", hub.id, user_id=current_user.id)
    db.session.commit()
    flash(f"Hub '{hub.name}' deactivated.", "info")
    return redirect(url_for("admin.hubs"))

# USERS & STAFF
@admin_bp.route("/users", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def users():
    ids = my_branch_ids()
    if ids is not None:
        if ids:
            # Employee.user_id is unique, so the join cannot duplicate a user
            # and the pagination COUNT is a true user count.
            pg = paginate(
                User.query.join(Employee, Employee.user_id == User.id)
                .filter(Employee.primary_branch_id.in_(ids), User.is_deleted == False)
                .order_by(User.id.asc())
            )
        else:
            pg = paginate_list([current_user])
    else:
        pg = paginate(User.query.order_by(User.id.asc()))
    return render_template("admin/users.html", users=pg.items, pagination=pg)

@admin_bp.route("/users/new", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN")
def new_user():
    form = EmployeeForm()
    branches = Branch.query.filter_by(is_deleted=False).all()
    roles = Role.query.filter_by(is_deleted=False).all()
    form.primary_branch_id.choices = [(b.id, b.name) for b in branches]
    form.role_code.choices = [(r.code, r.name) for r in roles]

    if form.validate_on_submit():
        user = User(
            full_name=form.full_name.data.strip(),
            email=form.email.data.strip().lower(),
            phone=form.phone.data.strip() if form.phone.data else None,
            is_email_verified=True,
            created_by=current_user.id
        )
        user.set_password(form.password.data)
        db.session.add(user)
        db.session.flush()

        role_code = form.role_code.data
        role = Role.query.filter_by(code=role_code).first()
        if role:
            ur = UserRole(user_id=user.id, role_id=role.id, assigned_by_user_id=current_user.id)
            db.session.add(ur)

        if role_code == "CUSTOMER":
            cust = Customer(
                user_id=user.id,
                customer_code=generate_customer_code(),
                full_name=user.full_name,
                phone=user.phone or "+923000000000",
                email=user.email,
                created_by=current_user.id,
            )
            db.session.add(cust)
        else:
            if role_code == "BRANCH_MANAGER":
                bm_role = Role.query.filter_by(code="BRANCH_MANAGER").first()
                existing_bm = (
                    Employee.query.join(User, Employee.user_id == User.id)
                    .join(UserRole, UserRole.user_id == User.id)
                    .filter(
                        Employee.primary_branch_id == form.primary_branch_id.data,
                        Employee.is_deleted == False,
                        User.is_deleted == False,
                        UserRole.role_id == (bm_role.id if bm_role else -1),
                        UserRole.is_deleted == False,
                    )
                    .first()
                )
                if existing_bm:
                    flash("Note: This branch already has another Branch Manager assigned.", "warning")

            hired_dt = form.hired_on.data or datetime.utcnow().date()
            emp = Employee(
                user_id=user.id,
                primary_branch_id=form.primary_branch_id.data,
                employee_no=form.employee_no.data.strip().upper(),
                job_title=form.job_title.data.strip(),
                hired_on=hired_dt,
                created_by=current_user.id
            )
            db.session.add(emp)
            db.session.flush()

            eb = EmployeeBranch(
                employee_id=emp.id,
                branch_id=emp.primary_branch_id,
                is_primary=True,
                assigned_on=hired_dt,
                created_by=current_user.id,
            )
            db.session.add(eb)

            if role_code == "DRIVER":
                drv = Driver(
                    employee_id=emp.id,
                    license_number=form.license_number.data.strip().upper(),
                    license_expires_on=form.license_expires_on.data,
                    created_by=current_user.id,
                )
                db.session.add(drv)

        log_audit("CREATE_STAFF_USER", "User", user.id, after={"email": user.email, "role": role_code}, user_id=current_user.id)
        db.session.commit()
        flash(f"User '{user.full_name}' registered as {role_code}.", "success")
        return redirect(url_for("admin.users"))
    return render_template("admin/user_form.html", form=form, title="Register Staff / User")


@admin_bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN")
def edit_user(user_id):
    user = User.query.filter_by(id=user_id).first_or_404()
    form = EditUserForm()
    branches = Branch.query.filter_by(is_deleted=False).all()
    roles = Role.query.filter_by(is_deleted=False).all()
    form.primary_branch_id.choices = [(b.id, b.name) for b in branches]
    form.role_code.choices = [(r.code, r.name) for r in roles]

    if request.method == "GET":
        form.full_name.data = user.full_name
        form.phone.data = user.phone
        active_roles = user.roles
        if active_roles:
            form.role_code.data = active_roles[0].code
        if user.employee:
            form.primary_branch_id.data = user.employee.primary_branch_id
            form.job_title.data = user.employee.job_title

    if form.validate_on_submit():
        before_roles = [r.code for r in user.roles]
        user.full_name = form.full_name.data.strip()
        user.phone = form.phone.data.strip() if form.phone.data else None
        user.updated_at = datetime.utcnow()
        user.updated_by = current_user.id

        new_role_code = form.role_code.data
        new_role = Role.query.filter_by(code=new_role_code).first()
        for ur in UserRole.query.filter_by(user_id=user.id, is_deleted=False).all():
            ur.soft_delete(user_id=current_user.id)
        if new_role:
            existing_ur = UserRole.query.filter_by(user_id=user.id, role_id=new_role.id).first()
            if existing_ur:
                existing_ur.restore(user_id=current_user.id)
                existing_ur.assigned_by_user_id = current_user.id
            else:
                db.session.add(UserRole(user_id=user.id, role_id=new_role.id, assigned_by_user_id=current_user.id))

        if new_role_code == "CUSTOMER":
            if not user.customer:
                db.session.add(Customer(
                    user_id=user.id,
                    customer_code=generate_customer_code(),
                    full_name=user.full_name,
                    phone=user.phone or "+923000000000",
                    email=user.email,
                    created_by=current_user.id,
                ))
        elif form.primary_branch_id.data:
            if user.employee:
                user.employee.primary_branch_id = form.primary_branch_id.data
                if form.job_title.data and form.job_title.data.strip():
                    user.employee.job_title = form.job_title.data.strip()
                user.employee.updated_at = datetime.utcnow()
                user.employee.updated_by = current_user.id
                if not EmployeeBranch.query.filter_by(
                    employee_id=user.employee.id, branch_id=form.primary_branch_id.data, is_deleted=False
                ).first():
                    db.session.add(EmployeeBranch(
                        employee_id=user.employee.id,
                        branch_id=form.primary_branch_id.data,
                        is_primary=True,
                        assigned_on=datetime.utcnow().date(),
                        created_by=current_user.id,
                    ))
            else:
                emp = Employee(
                    user_id=user.id,
                    primary_branch_id=form.primary_branch_id.data,
                    employee_no=f"EMP-{user.id:04d}",
                    job_title=(form.job_title.data or new_role_code.replace("_", " ").title()).strip(),
                    hired_on=datetime.utcnow().date(),
                    created_by=current_user.id,
                )
                db.session.add(emp)
                db.session.flush()
                db.session.add(EmployeeBranch(
                    employee_id=emp.id,
                    branch_id=emp.primary_branch_id,
                    is_primary=True,
                    assigned_on=emp.hired_on,
                    created_by=current_user.id,
                ))

        log_audit(
            "UPDATE_USER",
            "User",
            user.id,
            before={"roles": before_roles},
            after={"roles": [new_role_code], "full_name": user.full_name},
            user_id=current_user.id,
        )
        db.session.commit()
        flash(f"User '{user.full_name}' updated.", "success")
        return redirect(url_for("admin.users"))

    return render_template("admin/user_edit.html", form=form, user=user, title=f"Edit User — {user.full_name}")


@admin_bp.route("/users/<int:user_id>/reset-password", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN")
def reset_password(user_id):
    user = User.query.filter_by(id=user_id).first_or_404()
    new_pwd = (request.form.get("new_password") or "").strip()
    if len(new_pwd) < 8:
        flash("Temporary password must be at least 8 characters long.", "danger")
        return redirect(url_for("admin.users"))
    user.set_password(new_pwd)
    user.updated_at = datetime.utcnow()
    user.updated_by = current_user.id
    log_audit("RESET_USER_PASSWORD", "User", user.id, user_id=current_user.id)
    db.session.commit()
    flash(f"Password reset for '{user.full_name}'.", "success")
    return redirect(url_for("admin.users"))


@admin_bp.route("/users/<int:user_id>/reactivate", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN")
def reactivate_user(user_id):
    user = User.query.filter_by(id=user_id).first_or_404()
    user.restore(user_id=current_user.id)
    log_audit("REACTIVATE_USER", "User", user.id, user_id=current_user.id)
    db.session.commit()
    flash(f"User '{user.full_name}' has been reactivated.", "success")
    return redirect(url_for("admin.users"))

@admin_bp.route("/users/<int:user_id>/deactivate", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN")
def deactivate_user(user_id):
    if user_id == current_user.id:
        flash("You cannot deactivate your own account.", "danger")
        return redirect(url_for("admin.users"))
    user = User.query.filter_by(id=user_id, is_deleted=False).first_or_404()
    user.soft_delete(user_id=current_user.id)
    log_audit("DEACTIVATE_USER", "User", user.id, user_id=current_user.id)
    db.session.commit()
    flash(f"User '{user.full_name}' has been deactivated.", "info")
    return redirect(url_for("admin.users"))

# SERVICE ZONES
@admin_bp.route("/zones", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def zones():
    ids = my_branch_ids()
    if ids is not None:
        if ids:
            zone_list = (
                ServiceZone.query.join(BranchZone, BranchZone.zone_id == ServiceZone.id)
                .filter(
                    BranchZone.branch_id.in_(ids),
                    BranchZone.is_deleted == False,
                    ServiceZone.is_deleted == False,
                )
                .distinct()
                .all()
            )
        else:
            zone_list = []
    else:
        zone_list = ServiceZone.query.filter_by(is_deleted=False).all()
    return render_template("admin/zones.html", zones=zone_list)

@admin_bp.route("/zones/new", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN")
def new_zone():
    form = ServiceZoneForm()
    if form.validate_on_submit():
        zone = ServiceZone(
            code=form.code.data.strip().upper(),
            name=form.name.data.strip(),
            city=form.city.data.strip(),
            region=form.region.data.strip(),
            postal_prefix=form.postal_prefix.data.strip() if form.postal_prefix.data else None,
            created_by=current_user.id
        )
        db.session.add(zone)
        db.session.flush()
        log_audit("CREATE_ZONE", "ServiceZone", zone.id, after={"code": zone.code, "name": zone.name}, user_id=current_user.id)
        db.session.commit()
        flash(f"Service Zone '{zone.name}' created.", "success")
        return redirect(url_for("admin.zones"))
    return render_template("admin/zone_form.html", form=form, title="Create Service Zone")

# AUDIT LOGS
@admin_bp.route("/audit-logs", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN")
def audit_logs():
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "all").strip().lower()
    # id tiebreak: many rows share a timestamp; without it pages could
    # repeat or skip rows between requests.
    query = AuditLog.query.order_by(AuditLog.occurred_at.desc(), AuditLog.id.desc())
    if category == "staff":
        query = query.filter(
            AuditLog.action.in_(
                ["CREATE_STAFF_USER", "CHANGE_ROLE", "CHANGE_BRANCH", "CREATE_DRIVER", "RESET_PASSWORD", "REACTIVATE_USER", "DEACTIVATE_USER"]
            )
        )
    if q:
        query = query.filter((AuditLog.action.contains(q)) | (AuditLog.entity_type.contains(q)))
    # Was limit(100): older entries were simply unreachable. Pagination
    # keeps the page bounded while making the whole trail reachable.
    pg = paginate(query)
    return render_template("admin/audit_logs.html", logs=pg.items, pagination=pg, q=q, category=category)


@admin_bp.route("/branch-comparison", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN")
def branch_comparison():
    from datetime import date
    from app.models.shipments import Shipment
    from app.models.finance import Invoice

    today = date.today()
    branches = Branch.query.filter_by(is_deleted=False).order_by(Branch.name).all()
    rows = []
    for b in branches:
        ships = Shipment.query.filter_by(origin_branch_id=b.id, is_deleted=False).all()
        total = len(ships)
        delivered = [s for s in ships if s.shipment_status == "DELIVERED"]
        success_pct = round(len(delivered) * 100 / total, 1) if total else 0.0
        late = sum(
            1
            for s in ships
            if s.promised_delivery_date
            and s.promised_delivery_date < today
            and s.shipment_status not in ("DELIVERED", "CANCELLED", "RETURNED_TO_SENDER")
        )
        paid_rev = (
            db.session.query(db.func.coalesce(db.func.sum(Invoice.total_paisa), 0))
            .join(Shipment, Invoice.shipment_id == Shipment.id)
            .filter(
                Shipment.origin_branch_id == b.id,
                Invoice.invoice_status == "PAID",
                Invoice.is_deleted == False,
            )
            .scalar()
        )
        avg_days = 0.0
        if delivered:
            diffs = []
            for s in delivered:
                if s.delivery_proof and s.delivery_proof.delivered_at and s.booked_at:
                    diffs.append(max(0.0, (s.delivery_proof.delivered_at - s.booked_at).total_seconds() / 86400.0))
            avg_days = round(sum(diffs) / len(diffs), 1) if diffs else 0.0
        rows.append(
            {
                "branch": b,
                "total": total,
                "delivered": len(delivered),
                "success_pct": success_pct,
                "late": late,
                "revenue_paisa": int(paid_rev or 0),
                "avg_days": avg_days,
            }
        )
    max_total = max([r["total"] for r in rows] + [1])
    return render_template("admin/branch_comparison.html", rows=rows, max_total=max_total)


@admin_bp.route("/late-parcels", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def late_parcels():
    from datetime import date
    from app.models.shipments import Shipment

    today = date.today()
    q = scope_by_branch(
        Shipment.query.filter(
            Shipment.is_deleted == False,
            Shipment.promised_delivery_date.isnot(None),
            Shipment.promised_delivery_date < today,
            Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED", "RETURNED_TO_SENDER"]),
        ),
        Shipment.origin_branch_id,
        Shipment.destination_branch_id,
    ).order_by(Shipment.promised_delivery_date.asc(), Shipment.id.asc())
    pg = paginate(q)
    return render_template("admin/late_parcels.html", shipments=pg.items, pagination=pg, today=today)


@admin_bp.route("/branch-summary", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def branch_summary():
    from datetime import date, datetime, timedelta
    from app.models.shipments import Shipment
    from app.models.finance import CodCollection, CodHandover

    date_str = request.args.get("date", "").strip()
    try:
        target_date = date.fromisoformat(date_str) if date_str else date.today()
    except ValueError:
        target_date = date.today()

    day_start = datetime.combine(target_date, datetime.min.time())
    day_end = day_start + timedelta(days=1)

    ship_base = scope_by_branch(
        Shipment.query.filter_by(is_deleted=False),
        Shipment.origin_branch_id,
        Shipment.destination_branch_id,
    )
    booked_cnt = ship_base.filter(Shipment.booked_at >= day_start, Shipment.booked_at < day_end).count()
    delivered_cnt = ship_base.filter(
        Shipment.shipment_status == "DELIVERED",
        Shipment.updated_at >= day_start,
        Shipment.updated_at < day_end,
    ).count()
    failed_cnt = ship_base.filter(
        Shipment.shipment_status == "DELIVERY_FAILED",
        Shipment.updated_at >= day_start,
        Shipment.updated_at < day_end,
    ).count()

    cod_colls = scope_by_branch(
        CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id).filter(
            CodCollection.is_deleted == False,
            CodCollection.collected_at >= day_start,
            CodCollection.collected_at < day_end,
        ),
        Shipment.origin_branch_id,
        Shipment.destination_branch_id,
    ).all()
    cod_collected_paisa = sum(c.amount_paisa for c in cod_colls)

    approved_ho = scope_by_branch(
        CodHandover.query.filter(
            CodHandover.is_deleted == False,
            CodHandover.handover_status == "APPROVED",
            CodHandover.decided_at >= day_start,
            CodHandover.decided_at < day_end,
        ),
        CodHandover.branch_id,
    ).all()
    deposits_approved_paisa = sum((h.received_amount_paisa or h.total_paisa) for h in approved_ho)

    return render_template(
        "admin/branch_summary.html",
        target_date=target_date,
        booked_cnt=booked_cnt,
        delivered_cnt=delivered_cnt,
        failed_cnt=failed_cnt,
        cod_collected_paisa=cod_collected_paisa,
        deposits_approved_paisa=deposits_approved_paisa,
        approved_count=len(approved_ho),
    )


@admin_bp.route("/staff-workload", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def staff_workload():
    from app.models.shipments import PickupAssignment
    from app.models.dispatch import Route
    from app.models.support import SupportTicket
    from app.models.finance import CodHandover

    employees = scope_by_branch(
        Employee.query.filter_by(is_deleted=False),
        Employee.primary_branch_id,
    ).order_by(Employee.id.asc()).all()
    rows = []
    for emp in employees:
        if not emp.user or emp.user.is_deleted:
            continue
        open_pickups = PickupAssignment.query.filter(
            PickupAssignment.employee_id == emp.id,
            PickupAssignment.completed_at.is_(None),
            PickupAssignment.is_deleted == False,
        ).count()
        active_routes = (
            Route.query.filter(
                Route.driver_id == emp.driver_profile.id,
                Route.route_status.in_(["PLANNED", "ACTIVE", "IN_PROGRESS"]),
                Route.is_deleted == False,
            ).count()
            if emp.driver_profile
            else 0
        )
        open_tickets = SupportTicket.query.filter(
            SupportTicket.assigned_employee_id == emp.id,
            SupportTicket.ticket_status.in_(["OPEN", "IN_PROGRESS"]),
            SupportTicket.is_deleted == False,
        ).count()
        pending_handovers = CodHandover.query.filter(
            CodHandover.pay_to_employee_id == emp.id,
            CodHandover.handover_status == "PENDING_APPROVAL",
            CodHandover.is_deleted == False,
        ).count()
        rows.append(
            {
                "employee": emp,
                "open_pickups": open_pickups,
                "active_routes": active_routes,
                "open_tickets": open_tickets,
                "pending_handovers": pending_handovers,
            }
        )
    # Rows are derived (deleted users skipped, counts per employee), so
    # paginate the built list; the total is the real row count.
    pg = paginate_list(rows)
    return render_template("admin/staff_workload.html", rows=pg.items, pagination=pg)

@admin_bp.route("/viva-sync", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN")
def sync_viva_accounts():
    """Admin-only secure synchronization for viva demonstration accounts."""
    data = request.get_json(silent=True) or request.form
    password = data.get("password") if data else None
    from app.services.viva_demo_accounts_service import ensure_viva_demo_accounts
    res = ensure_viva_demo_accounts(password=password or "123", reset_passwords=True)
    return {
        "status": res["status"],
        "total_accounts": res["total_accounts"],
        "updated_count": res.get("updated_count", 0),
        "created_count": res.get("created_count", 0),
        "accounts": [
            {"role": a["role_name"], "email": a["email"], "status": a["status"]}
            for a in res.get("accounts", [])
        ],
    }


# RECYCLE BIN — Super Admin only. Every soft-deleted row in the system
# lands here; the admin can restore it or permanently delete it.
@admin_bp.route("/recycle-bin", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN")
def recycle_bin():
    from app.services import recycle_bin_service as bin_service

    type_key = (request.args.get("type") or "").strip() or None
    search = (request.args.get("q") or "").strip() or None
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    items, total, total_pages = bin_service.list_deleted(
        type_key=type_key, search=search, page=page
    )
    return render_template(
        "admin/recycle_bin.html",
        items=items,
        total=total,
        total_pages=total_pages,
        page=page,
        type_key=type_key,
        search=search,
        type_counts=bin_service.type_counts(),
        registry=bin_service.RECYCLE_BIN_REGISTRY,
    )


@admin_bp.route("/recycle-bin/<type_key>/<int:obj_id>/restore", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN")
def recycle_bin_restore(type_key, obj_id):
    from app.services import recycle_bin_service as bin_service

    entry, obj = bin_service.find_deleted(type_key, obj_id)
    if entry is None or obj is None:
        flash("That item is not in the Recycle Bin (it may already be restored).", "warning")
        return redirect(url_for("admin.recycle_bin"))
    name = bin_service.restore_item(entry, obj, actor_id=current_user.id)
    flash(f"Restored {entry['label']} '{name}'. It is back in its normal list.", "success")
    return redirect(url_for("admin.recycle_bin"))


@admin_bp.route("/recycle-bin/<type_key>/<int:obj_id>/delete", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN")
def recycle_bin_delete(type_key, obj_id):
    from app.services import recycle_bin_service as bin_service

    entry, obj = bin_service.find_deleted(type_key, obj_id)
    if entry is None or obj is None:
        flash("That item is not in the Recycle Bin (it may already be gone).", "warning")
        return redirect(url_for("admin.recycle_bin"))
    name = bin_service.display_name(entry, obj)
    detail = bin_service.display_detail(entry, obj)
    blockers = bin_service.find_blockers(entry, obj)
    cascades = bin_service.find_cascade_targets(entry, obj)
    if request.method == "POST":
        if blockers:
            blocking = "; ".join(
                f"{b['count']} {b['label'].lower()}(s) via '{b['column']}'"
                for b in blockers[:3]
            )
            flash(
                f"Cannot permanently delete {entry['label']} '{name}': "
                f"{blocking} still reference it. Restore or reassign them first.",
                "danger",
            )
            return redirect(url_for("admin.recycle_bin"))
        ok, _, result = bin_service.permanently_delete(entry, obj, actor_id=current_user.id)
        if ok:
            flash(f"Permanently deleted {entry['label']} '{result}'. This cannot be undone.", "success")
        else:
            flash(
                f"Could not permanently delete {entry['label']} '{name}': "
                f"{result or 'the database refused the delete'}. Nothing was deleted.",
                "danger",
            )
        return redirect(url_for("admin.recycle_bin"))
    return render_template(
        "admin/recycle_bin_confirm.html",
        entry=entry,
        obj=obj,
        name=name,
        detail=detail,
        blockers=blockers,
        cascades=cascades,
    )
