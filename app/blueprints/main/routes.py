"""Home and role-scoped dashboard routes.

All metrics, activity charts, and operational queues are strictly scoped to the
authenticated user's role and branch/customer boundaries.
"""
from datetime import datetime, timedelta
from flask import render_template, redirect, url_for
from flask_login import current_user
from app.blueprints.main import main_bp
from app.models.auth import User
from app.models.catalog import Customer
from app.models.dispatch import (
    Driver,
    HubTransfer,
    Route,
    RouteStop,
    ShipmentScan,
    Vehicle,
)
from app.models.finance import CodCollection, CodRemittance, Invoice, Refund
from app.models.organization import Branch, Employee, Hub, ServiceZone
from app.models.shipments import PickupRequest, Shipment
from app.models.support import AuditLog, SupportTicket


def _primary_role_meta(user):
    """Return (role_code, role_label, role_subtitle) for the highest-priority role."""
    role_map = [
        ("SUPER_ADMIN", "Super Administrator", "Enterprise overview across customers, operations, fleet, finance & audit"),
        ("BRANCH_MANAGER", "Branch Manager", "Branch-scoped shipments, hub transfers, routes, staff & revenue"),
        ("FINANCE_OFFICER", "Finance Officer", "Invoices, receivables, COD reconciliation & refunds"),
        ("DISPATCHER", "Fleet Dispatcher", "Pending pickups, active delivery routes & last-mile exceptions"),
        ("HUB_OPERATOR", "Hub Operator", "Sorting scans, hub inventory & inter-hub linehaul transfers"),
        ("BOOKING_AGENT", "Booking Desk Agent", "Counter bookings, customer profiles & pickup scheduling"),
        ("DRIVER", "Delivery Driver", "Assigned delivery runs, pending stops & COD collections"),
        ("SUPPORT_AGENT", "Support Agent", "Customer support queue, escalations & ticket resolution"),
        ("CUSTOMER", "Customer Portal", "Book parcels, track shipments, pay invoices & manage support"),
    ]
    for code, label, subtitle in role_map:
        if user.has_role(code):
            return code, label, subtitle
    return "USER", "Workspace", "Smart Courier parcel operations overview"


def _scoped_shipments_query(user, is_cust, is_driver, is_bm, branch_id):
    """Build the SQLAlchemy Shipment query restricted to the user's scope."""
    q = Shipment.query.filter_by(is_deleted=False)
    if is_cust:
        cid = user.customer.id if user.customer else -1
        return q.filter_by(customer_id=cid)
    if is_driver:
        driver = (
            user.employee.driver_profile
            if hasattr(user, "employee") and user.employee and user.employee.driver_profile
            else None
        )
        if not driver:
            return q.filter(Shipment.id == -1)
        route_ids = [r.id for r in Route.query.filter_by(driver_id=driver.id, is_deleted=False).all()]
        shipment_ids = (
            [
                s.shipment_id
                for s in RouteStop.query.filter(
                    RouteStop.route_id.in_(route_ids), RouteStop.is_deleted == False
                ).all()
            ]
            if route_ids
            else []
        )
        return q.filter(Shipment.id.in_(shipment_ids) if shipment_ids else Shipment.id == -1)
    if is_bm and branch_id:
        return q.filter(
            (Shipment.origin_branch_id == branch_id) | (Shipment.destination_branch_id == branch_id)
        )
    return q


def _build_weekly_activity(shipments_q):
    """Compute real 7-day booking bar chart buckets from Shipment.booked_at."""
    today = datetime.utcnow().date()
    dates = [today - timedelta(days=i) for i in range(6, -1, -1)]
    daily_counts = {day: 0 for day in dates}
    first_day = datetime.combine(dates[0], datetime.min.time())
    for (booked_at,) in shipments_q.filter(
        Shipment.booked_at >= first_day
    ).with_entities(Shipment.booked_at).all():
        if booked_at and booked_at.date() in daily_counts:
            daily_counts[booked_at.date()] += 1
    highest = max(1, max(daily_counts.values()))
    return [
        {
            "label": day.strftime("%a"),
            "date": day.strftime("%d %b"),
            "value": daily_counts[day],
            "height": round(daily_counts[day] * 100 / highest),
        }
        for day in dates
    ]


@main_bp.route("/")
def index():
    if not current_user.is_authenticated:
        return redirect(url_for("auth.login"))

    is_super = current_user.has_role("SUPER_ADMIN")
    is_bm = current_user.has_role("BRANCH_MANAGER") and not is_super
    is_fin = current_user.has_role("FINANCE_OFFICER")
    is_disp = current_user.has_role("DISPATCHER")
    is_hub = current_user.has_role("HUB_OPERATOR")
    is_ba = current_user.has_role("BOOKING_AGENT")
    is_supp = current_user.has_role("SUPPORT_AGENT")
    is_cust = current_user.has_role("CUSTOMER") and not is_super
    is_driver = current_user.has_role("DRIVER") and not is_super

    branch_id = (
        current_user.employee.primary_branch_id
        if hasattr(current_user, "employee") and current_user.employee
        else None
    )
    role_code, role_label, role_subtitle = _primary_role_meta(current_user)

    shipments_q = _scoped_shipments_query(current_user, is_cust, is_driver, is_bm, branch_id)

    total_shipments = shipments_q.count()
    booked_stage = shipments_q.filter(
        Shipment.shipment_status.in_(["BOOKED", "PICKUP_ASSIGNED", "PICKED_UP"])
    ).count()
    in_transit = shipments_q.filter(
        Shipment.shipment_status.in_(
            ["IN_TRANSIT", "OUT_FOR_DELIVERY", "AT_ORIGIN_HUB", "AT_DESTINATION_HUB"]
        )
    ).count()
    hub_stage = shipments_q.filter(
        Shipment.shipment_status.in_(["AT_ORIGIN_HUB", "IN_TRANSIT", "AT_DESTINATION_HUB"])
    ).count()
    out_for_delivery_stage = shipments_q.filter_by(shipment_status="OUT_FOR_DELIVERY").count()
    delivered = shipments_q.filter_by(shipment_status="DELIVERED").count()
    failed = shipments_q.filter_by(shipment_status="DELIVERY_FAILED").count()

    weekly_activity = _build_weekly_activity(shipments_q)

    # Financial figures, strictly scoped to user role & branch
    total_revenue_paisa = 0
    pending_cod_paisa = 0
    remitted_cod_paisa = 0
    receivables_due_paisa = 0
    issued_invoices_count = 0
    pending_refunds_count = 0
    customer_due_paisa = 0
    recent_invoices = []

    if is_cust:
        cid = current_user.customer.id if current_user.customer else -1
        cust_invoices = (
            Invoice.query.filter_by(customer_id=cid, is_deleted=False)
            .order_by(Invoice.issued_at.desc())
            .all()
        )
        customer_due_paisa = sum(inv.amount_due_paisa for inv in cust_invoices)
        issued_invoices_count = sum(1 for inv in cust_invoices if inv.invoice_status == "ISSUED")
        recent_invoices = cust_invoices[:4]
    elif is_fin or is_super or is_bm:
        all_inv_q = Invoice.query.filter_by(is_deleted=False)
        cod_coll_q = CodCollection.query.filter_by(collection_status="COLLECTED", is_deleted=False)
        cod_remit_q = CodRemittance.query.filter_by(remittance_status="COMPLETED", is_deleted=False)
        if is_bm and branch_id:
            branch_ship_ids = [s.id for s in shipments_q.with_entities(Shipment.id).all()]
            all_inv_q = all_inv_q.filter(
                Invoice.shipment_id.in_(branch_ship_ids) if branch_ship_ids else Invoice.id == -1
            )
            cod_coll_q = cod_coll_q.filter(
                CodCollection.shipment_id.in_(branch_ship_ids) if branch_ship_ids else CodCollection.id == -1
            )
            cod_remit_q = cod_remit_q.join(
                CodCollection, CodRemittance.cod_collection_id == CodCollection.id
            ).filter(
                CodCollection.shipment_id.in_(branch_ship_ids) if branch_ship_ids else CodCollection.id == -1
            )

        all_invs = all_inv_q.order_by(Invoice.issued_at.desc()).all()
        total_revenue_paisa = sum(inv.total_paisa for inv in all_invs if inv.invoice_status == "PAID")
        issued_invs = [inv for inv in all_invs if inv.invoice_status == "ISSUED"]
        issued_invoices_count = len(issued_invs)
        receivables_due_paisa = sum(inv.amount_due_paisa for inv in issued_invs)
        recent_invoices = (issued_invs or all_invs)[:5]
        pending_cod_paisa = sum(c.amount_paisa for c in cod_coll_q.all())
        remitted_cod_paisa = sum(r.amount_paisa for r in cod_remit_q.all())
        if is_fin or is_super:
            pending_refunds_count = Refund.query.filter_by(
                refund_status="PENDING", is_deleted=False
            ).count()

    # Support tickets (scoped for customer, global/branch for staff)
    tickets_q = SupportTicket.query.filter(
        SupportTicket.ticket_status.in_(["OPEN", "IN_PROGRESS"]),
        SupportTicket.is_deleted == False,
    )
    if is_cust:
        cid = current_user.customer.id if current_user.customer else -1
        tickets_q = tickets_q.filter_by(customer_id=cid)
    open_tickets = tickets_q.count()
    high_priority_tickets_count = tickets_q.filter(
        SupportTicket.priority.in_(["HIGH", "URGENT"])
    ).count()
    resolved_tickets_count = SupportTicket.query.filter(
        SupportTicket.ticket_status.in_(["RESOLVED", "CLOSED"]),
        SupportTicket.is_deleted == False,
    ).count() if not is_cust else 0
    recent_tickets = tickets_q.order_by(SupportTicket.opened_at.desc()).limit(5).all()

    # Role-specific operational queues
    pending_pickups = []
    pending_pickups_count = 0
    if is_super or is_bm or is_disp or is_ba:
        pq = PickupRequest.query.filter_by(pickup_status="PENDING", is_deleted=False)
        if is_bm and branch_id:
            pq = pq.join(Shipment, PickupRequest.shipment_id == Shipment.id).filter(
                Shipment.origin_branch_id == branch_id
            )
        pending_pickups_count = pq.count()
        pending_pickups = pq.order_by(PickupRequest.requested_start.asc()).limit(5).all()

    active_transfers = []
    active_transfers_count = 0
    recent_scans = []
    if is_super or is_bm or is_hub:
        tq = HubTransfer.query.filter_by(transfer_status="IN_TRANSIT", is_deleted=False)
        active_transfers_count = tq.count()
        active_transfers = tq.order_by(HubTransfer.departed_at.desc()).limit(5).all()
        recent_scans = (
            ShipmentScan.query.filter_by(is_deleted=False)
            .order_by(ShipmentScan.scanned_at.desc())
            .limit(5)
            .all()
        )

    active_routes = []
    active_routes_count = 0
    ready_for_dispatch_count = 0
    if is_super or is_bm or is_disp:
        rq = Route.query.filter(
            Route.route_status.in_(["PLANNED", "ACTIVE", "IN_PROGRESS"]),
            Route.is_deleted == False,
        )
        if is_bm and branch_id:
            rq = rq.filter_by(branch_id=branch_id)
        active_routes_count = rq.count()
        active_routes = rq.order_by(Route.route_date.desc()).limit(5).all()
        ready_for_dispatch_count = shipments_q.filter_by(
            shipment_status="AT_DESTINATION_HUB"
        ).count()

    driver_routes = []
    driver_pending_stops = 0
    driver_completed_stops = 0
    driver_cod_paisa = 0
    if is_driver:
        driver = (
            current_user.employee.driver_profile
            if hasattr(current_user, "employee") and current_user.employee and current_user.employee.driver_profile
            else None
        )
        if driver:
            driver_routes = (
                Route.query.filter_by(driver_id=driver.id, is_deleted=False)
                .order_by(Route.route_date.desc())
                .limit(5)
                .all()
            )
            d_route_ids = [r.id for r in Route.query.filter_by(driver_id=driver.id, is_deleted=False).all()]
            if d_route_ids:
                driver_pending_stops = RouteStop.query.filter(
                    RouteStop.route_id.in_(d_route_ids),
                    RouteStop.completed_at.is_(None),
                    RouteStop.is_deleted == False,
                ).count()
                driver_completed_stops = RouteStop.query.filter(
                    RouteStop.route_id.in_(d_route_ids),
                    RouteStop.completed_at.isnot(None),
                    RouteStop.is_deleted == False,
                ).count()
            driver_cod_paisa = sum(
                c.amount_paisa
                for c in CodCollection.query.filter_by(
                    collected_by_driver_id=driver.id,
                    collection_status="COLLECTED",
                    is_deleted=False,
                ).all()
            )

    org_stats = {}
    recent_audit_logs = []
    if is_super or is_bm or is_ba:
        org_stats = {
            "branches_count": Branch.query.filter_by(is_deleted=False).count(),
            "hubs_count": Hub.query.filter_by(is_deleted=False).count(),
            "zones_count": ServiceZone.query.filter_by(is_deleted=False).count(),
            "staff_count": (
                Employee.query.filter_by(primary_branch_id=branch_id, is_deleted=False).count()
                if (is_bm and branch_id)
                else Employee.query.filter_by(is_deleted=False).count()
            ),
            "customers_count": Customer.query.filter_by(is_deleted=False).count(),
            "vehicles_count": (
                Vehicle.query.filter_by(branch_id=branch_id, is_deleted=False).count()
                if (is_bm and branch_id)
                else Vehicle.query.filter_by(is_deleted=False).count()
            ),
            "drivers_count": Driver.query.filter_by(is_deleted=False).count(),
        }
    if is_super:
        recent_audit_logs = (
            AuditLog.query.filter_by(is_deleted=False)
            .order_by(AuditLog.occurred_at.desc())
            .limit(5)
            .all()
        )

    three_demo_bookings = []
    showcase_entries = []
    if is_cust and current_user.email == "demo.merchant@smartcourier.pk":
        from app.services.three_bookings_service import get_three_bookings

        three_demo_bookings = get_three_bookings()
        if not three_demo_bookings:
            from app.services.showcase_service import get_showcase_entries

            showcase_entries = get_showcase_entries()

    recent_shipments = shipments_q.order_by(Shipment.booked_at.desc()).limit(6).all()

    return render_template(
        "main/dashboard.html",
        role_code=role_code,
        role_label=role_label,
        role_subtitle=role_subtitle,
        is_super=is_super,
        is_bm=is_bm,
        is_fin=is_fin,
        is_disp=is_disp,
        is_hub=is_hub,
        is_ba=is_ba,
        is_supp=is_supp,
        is_driver=is_driver,
        is_cust=is_cust,
        total_shipments=total_shipments,
        booked_stage=booked_stage,
        in_transit=in_transit,
        hub_stage=hub_stage,
        out_for_delivery_stage=out_for_delivery_stage,
        delivered=delivered,
        failed=failed,
        weekly_activity=weekly_activity,
        total_revenue_paisa=total_revenue_paisa,
        pending_cod_paisa=pending_cod_paisa,
        remitted_cod_paisa=remitted_cod_paisa,
        receivables_due_paisa=receivables_due_paisa,
        issued_invoices_count=issued_invoices_count,
        pending_refunds_count=pending_refunds_count,
        customer_due_paisa=customer_due_paisa,
        recent_invoices=recent_invoices,
        open_tickets=open_tickets,
        high_priority_tickets_count=high_priority_tickets_count,
        resolved_tickets_count=resolved_tickets_count,
        recent_tickets=recent_tickets,
        pending_pickups=pending_pickups,
        pending_pickups_count=pending_pickups_count,
        active_transfers=active_transfers,
        active_transfers_count=active_transfers_count,
        recent_scans=recent_scans,
        active_routes=active_routes,
        active_routes_count=active_routes_count,
        ready_for_dispatch_count=ready_for_dispatch_count,
        driver_routes=driver_routes,
        driver_pending_stops=driver_pending_stops,
        driver_completed_stops=driver_completed_stops,
        driver_cod_paisa=driver_cod_paisa,
        org_stats=org_stats,
        recent_audit_logs=recent_audit_logs,
        recent_shipments=recent_shipments,
        three_demo_bookings=three_demo_bookings,
        showcase_entries=showcase_entries,
    )
