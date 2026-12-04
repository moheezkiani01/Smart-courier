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
            users_list = (
                User.query.join(Employee, Employee.user_id == User.id)
                .filter(Employee.primary_branch_id.in_(ids), User.is_deleted == False)
                .order_by(User.id.asc())
                .all()
            )
        else:
            users_list = [current_user]
    else:
        users_list = User.query.order_by(User.id.asc()).all()
    return render_template("admin/users.html", users=users_list)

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
    query = AuditLog.query.order_by(AuditLog.occurred_at.desc())
    if q:
        query = query.filter((AuditLog.action.contains(q)) | (AuditLog.entity_type.contains(q)))
    logs = query.limit(100).all()
    return render_template("admin/audit_logs.html", logs=logs, q=q)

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
