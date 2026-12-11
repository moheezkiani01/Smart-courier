"""Branch and role scoping helpers for multi-branch isolation."""
from flask import abort
from flask_login import current_user
from sqlalchemy import and_, or_
from app.extensions import db


def is_super() -> bool:
    """Return True if the current user is an authenticated Super Administrator."""
    return bool(current_user.is_authenticated and current_user.has_role("SUPER_ADMIN"))


def my_branch_ids():
    """Return None for Super Admin (all branches), or a list of authorized branch IDs."""
    if not current_user.is_authenticated:
        return []
    if is_super():
        return None
    emp = getattr(current_user, "employee", None)
    if not emp or emp.is_deleted:
        return []
    ids = set()
    if emp.primary_branch_id:
        ids.add(emp.primary_branch_id)
    for eb in emp.employee_branches:
        if not eb.is_deleted and eb.branch_id:
            ids.add(eb.branch_id)
    return sorted(ids)


def my_branch_name():
    """Return a readable branch scope label for the dashboard header."""
    if not current_user.is_authenticated:
        return None
    if is_super():
        return "All branches"
    emp = getattr(current_user, "employee", None)
    if emp and emp.primary_branch:
        return emp.primary_branch.name
    return None


def scope_by_branch(query, *columns):
    """Restrict a SQLAlchemy query so at least one column matches my_branch_ids()."""
    ids = my_branch_ids()
    if ids is None:
        return query
    if not ids:
        return query.filter(db.false())
    return query.filter(or_(*[col.in_(ids) for col in columns]))


def require_branch(branch_id):
    """Abort 403 if the current user may not operate on branch_id."""
    ids = my_branch_ids()
    if ids is not None and branch_id not in ids:
        abort(403)


def require_any_branch(*branch_ids):
    """Abort 403 unless Super Admin or at least one provided branch_id belongs to user."""
    ids = my_branch_ids()
    if ids is None:
        return
    if not any(bid in ids for bid in branch_ids if bid is not None):
        abort(403)


def branch_choices(branches):
    """Limit a list of Branch objects (for form dropdowns) to the user's branches."""
    ids = my_branch_ids()
    return branches if ids is None else [b for b in branches if b.id in ids]


def scope_customers(query):
    """Scope Customer query to customers with shipments at user's branch(es) or created by branch staff."""
    ids = my_branch_ids()
    if ids is None:
        return query
    if not ids:
        return query.filter(db.false())

    from app.models.catalog import Customer
    from app.models.organization import Employee, EmployeeBranch
    from app.models.shipments import Shipment

    ship_cust_ids = db.session.query(Shipment.customer_id).filter(
        Shipment.is_deleted == False,
        or_(Shipment.origin_branch_id.in_(ids), Shipment.destination_branch_id.in_(ids)),
    )
    staff_user_ids = (
        db.session.query(Employee.user_id)
        .outerjoin(
            EmployeeBranch,
            (EmployeeBranch.employee_id == Employee.id) & (EmployeeBranch.is_deleted == False),
        )
        .filter(
            Employee.is_deleted == False,
            or_(Employee.primary_branch_id.in_(ids), EmployeeBranch.branch_id.in_(ids)),
        )
    )
    return query.filter(
        or_(
            Customer.id.in_(ship_cust_ids),
            Customer.created_by.in_(staff_user_ids),
        )
    )


def scope_tickets(query):
    """Scope a SupportTicket query to what the current user may see.

    - Super Admin: everything.
    - Customer: only their own tickets.
    - Driver: only tickets on shipments on their own (non-deleted) routes,
      matching the support list/detail convention.
    - Branch staff (incl. Branch Manager): tickets whose shipment touches
      one of their branches (origin OR destination, the shipment
      convention). A ticket has no branch column of its own, so a
      shipment-less ("general") ticket is in scope only when it is linked
      to the branch another way: its customer is a branch customer
      (scope_customers: a shipment touching the branch, or created by
      branch staff) or it is assigned to a branch employee. Unlinked
      general tickets stay Super-Admin-only instead of leaking into every
      branch dashboard. Staff with no branch see nothing.
    """
    from app.models.support import SupportTicket

    if not current_user.is_authenticated:
        return query.filter(db.false())
    if is_super():
        return query
    if current_user.has_role("CUSTOMER"):
        cid = current_user.customer.id if getattr(current_user, "customer", None) else -1
        return query.filter(SupportTicket.customer_id == cid)
    if current_user.has_role("DRIVER"):
        from app.models.dispatch import Route, RouteStop

        emp = getattr(current_user, "employee", None)
        driver = emp.driver_profile if emp else None
        if not driver:
            return query.filter(db.false())
        route_ship_ids = (
            db.session.query(RouteStop.shipment_id)
            .join(Route, RouteStop.route_id == Route.id)
            .filter(
                Route.driver_id == driver.id,
                Route.is_deleted == False,
                RouteStop.is_deleted == False,
            )
        )
        return query.filter(SupportTicket.shipment_id.in_(route_ship_ids))

    ids = my_branch_ids()
    if not ids:
        return query.filter(db.false())

    from app.models.catalog import Customer
    from app.models.organization import Employee, EmployeeBranch
    from app.models.shipments import Shipment

    branch_customer_ids = scope_customers(
        Customer.query.filter(Customer.is_deleted == False)
    ).with_entities(Customer.id)
    branch_employee_ids = (
        db.session.query(Employee.id)
        .outerjoin(
            EmployeeBranch,
            (EmployeeBranch.employee_id == Employee.id) & (EmployeeBranch.is_deleted == False),
        )
        .filter(
            Employee.is_deleted == False,
            or_(Employee.primary_branch_id.in_(ids), EmployeeBranch.branch_id.in_(ids)),
        )
    )
    return query.outerjoin(Shipment, SupportTicket.shipment_id == Shipment.id).filter(
        or_(
            Shipment.origin_branch_id.in_(ids),
            Shipment.destination_branch_id.in_(ids),
            and_(
                SupportTicket.shipment_id.is_(None),
                or_(
                    SupportTicket.customer_id.in_(branch_customer_ids),
                    SupportTicket.assigned_employee_id.in_(branch_employee_ids),
                ),
            ),
        )
    )
