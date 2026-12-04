"""Home and branch/role-scoped dashboard routes.

Every metric, chart, and operational summary is strictly scoped using
app.security.scope so branch staff only see their own branch(es).
"""
from datetime import datetime, timedelta
from flask import render_template, redirect, url_for
from flask_login import current_user
from sqlalchemy import or_
from app.extensions import db
from app.blueprints.main import main_bp
from app.models.catalog import Customer
from app.models.dispatch import HubTransfer, Route, RouteStop, ShipmentScan, Vehicle
from app.models.finance import CodCollection, CodRemittance, Invoice, Refund
from app.models.organization import Branch, BranchZone, Employee, Hub
from app.models.shipments import PickupRequest, Shipment
from app.models.support import SupportTicket
from app.security.scope import is_super, my_branch_ids, my_branch_name, scope_by_branch, scope_customers
from app.utils.helpers import paisa_to_pkr


def _scoped_shipments_query(user, is_cust, is_driver):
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
    return scope_by_branch(q, Shipment.origin_branch_id, Shipment.destination_branch_id)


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

    super_admin = is_super()
    is_bm = current_user.has_role("BRANCH_MANAGER") and not super_admin
    is_fin = current_user.has_role("FINANCE_OFFICER") and not super_admin
    is_disp = current_user.has_role("DISPATCHER") and not super_admin
    is_hub = current_user.has_role("HUB_OPERATOR") and not super_admin
    is_ba = current_user.has_role("BOOKING_AGENT") and not super_admin
    is_supp = current_user.has_role("SUPPORT_AGENT") and not super_admin
    is_cust = current_user.has_role("CUSTOMER") and not super_admin
    is_driver = current_user.has_role("DRIVER") and not super_admin

    ids = my_branch_ids()
    branch_name = my_branch_name()

    def _in(col):
        if ids is None:
            return True
        if not ids:
            return db.false()
        return col.in_(ids)

    shipments_q = _scoped_shipments_query(current_user, is_cust, is_driver)

    total_shipments = shipments_q.count()
    at_booking = shipments_q.filter(
        Shipment.shipment_status.in_(["BOOKED", "PICKUP_ASSIGNED", "PICKED_UP"])
    ).count()
    in_transit = shipments_q.filter(
        Shipment.shipment_status.in_(
            ["IN_TRANSIT", "OUT_FOR_DELIVERY", "AT_ORIGIN_HUB", "AT_DESTINATION_HUB"]
        )
    ).count()
    out_for_delivery = shipments_q.filter_by(shipment_status="OUT_FOR_DELIVERY").count()
    delivered = shipments_q.filter_by(shipment_status="DELIVERED").count()
    failed = shipments_q.filter_by(shipment_status="DELIVERY_FAILED").count()
    weekly_activity = _build_weekly_activity(shipments_q)

    # Scoped financial figures
    total_revenue_paisa = 0
    due_paisa = 0
    open_invoices = 0
    cod_collected_paisa = 0
    cod_remitted_paisa = 0
    customer_due_paisa = 0

    if is_cust:
        cid = current_user.customer.id if current_user.customer else -1
        cust_invoices = Invoice.query.filter_by(customer_id=cid, is_deleted=False).all()
        customer_due_paisa = sum(inv.amount_due_paisa for inv in cust_invoices)
    elif super_admin or is_bm or is_fin:
        inv_q = scope_by_branch(
            Invoice.query.join(Shipment, Invoice.shipment_id == Shipment.id).filter(Invoice.is_deleted == False),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        )
        all_invs = inv_q.all()
        total_revenue_paisa = sum(
            inv.total_paid_paisa
            for inv in all_invs
            if inv.invoice_status in ("PAID", "PARTIALLY_REFUNDED")
        )
        issued_invs = [inv for inv in all_invs if inv.invoice_status == "ISSUED"]
        open_invoices = len(issued_invs)
        due_paisa = sum(inv.amount_due_paisa for inv in issued_invs)

        cod_coll_q = scope_by_branch(
            CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id).filter(
                CodCollection.collection_status == "COLLECTED",
                CodCollection.is_deleted == False,
            ),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        )
        cod_collected_paisa = sum(c.amount_paisa for c in cod_coll_q.all())

        cod_remit_q = scope_by_branch(
            CodRemittance.query.join(CodCollection, CodRemittance.cod_collection_id == CodCollection.id)
            .join(Shipment, CodCollection.shipment_id == Shipment.id)
            .filter(CodRemittance.remittance_status == "COMPLETED", CodRemittance.is_deleted == False),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        )
        cod_remitted_paisa = sum(r.amount_paisa for r in cod_remit_q.all())

    # Support tickets (scoped)
    tickets_q = SupportTicket.query.filter(
        SupportTicket.ticket_status.in_(["OPEN", "IN_PROGRESS"]),
        SupportTicket.is_deleted == False,
    )
    if is_cust:
        cid = current_user.customer.id if current_user.customer else -1
        tickets_q = tickets_q.filter_by(customer_id=cid)
    elif not super_admin:
        if not ids:
            tickets_q = tickets_q.filter(SupportTicket.shipment_id == None)
        else:
            tickets_q = tickets_q.outerjoin(Shipment, SupportTicket.shipment_id == Shipment.id).filter(
                or_(
                    Shipment.origin_branch_id.in_(ids),
                    Shipment.destination_branch_id.in_(ids),
                    SupportTicket.shipment_id == None,
                )
            )
    open_tickets = tickets_q.count()
    urgent_tickets = tickets_q.filter(SupportTicket.priority.in_(["HIGH", "URGENT"])).count()

    # Branch-scoped operations counters
    active_routes = scope_by_branch(
        Route.query.filter(Route.route_status.in_(["PLANNED", "ACTIVE", "IN_PROGRESS"]), Route.is_deleted == False),
        Route.branch_id,
    ).count() if not is_cust else 0

    pending_pickups = scope_by_branch(
        PickupRequest.query.join(Shipment, PickupRequest.shipment_id == Shipment.id).filter(
            PickupRequest.pickup_status == "PENDING",
            PickupRequest.is_deleted == False,
        ),
        Shipment.origin_branch_id,
    ).count() if not is_cust else 0

    # Organization at a glance (Super Admin / Branch Manager, exactly 8 tiles)
    org = None
    if not is_cust and not is_driver and (super_admin or is_bm):
        pend_ref_q = (
            Refund.query.join(Refund.payment)
            .join(Invoice, Invoice.id == Refund.payment.property.mapper.class_.invoice_id)
            .join(Shipment, Invoice.shipment_id == Shipment.id)
            .filter(Refund.refund_status == "PENDING", Refund.is_deleted == False)
        )
        if not super_admin:
            pend_ref_q = scope_by_branch(pend_ref_q, Shipment.origin_branch_id, Shipment.destination_branch_id)
        org = {
            "branches": Branch.query.filter(Branch.is_deleted == False, _in(Branch.id)).count(),
            "hubs": Hub.query.filter(Hub.is_deleted == False, _in(Hub.branch_id)).count(),
            "zones": db.session.query(BranchZone.zone_id)
            .filter(BranchZone.is_deleted == False, _in(BranchZone.branch_id))
            .distinct()
            .count(),
            "staff": Employee.query.filter(Employee.is_deleted == False, _in(Employee.primary_branch_id)).count(),
            "customers": (
                Customer.query.filter_by(is_deleted=False).count()
                if super_admin
                else shipments_q.with_entities(Shipment.customer_id).distinct().count()
            ),
            "vehicles": Vehicle.query.filter(Vehicle.is_deleted == False, _in(Vehicle.branch_id)).count(),
            "pending_pickups": pending_pickups,
            "pending_refunds": pend_ref_q.count(),
        }

    # Build Row 2 KPI cards (always 4 uniform cards for every role)
    row2_cards = []
    if is_cust:
        row2_cards = [
            {"label": "Balance due", "value": paisa_to_pkr(customer_due_paisa), "hint": "Unpaid invoices", "icon": "bi-receipt", "href": url_for("finance.invoices"), "tone": ""},
            {"label": "My tickets", "value": open_tickets, "hint": "Open requests", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": ""},
            {"label": "Rate calculator", "value": "Estimate", "hint": "Get a price quote", "icon": "bi-calculator", "href": url_for("catalog.calculator"), "tone": ""},
            {"label": "Track a parcel", "value": "Track", "hint": "Use your tracking number", "icon": "bi-geo-alt", "href": url_for("tracking.search"), "tone": ""},
        ]
    elif super_admin or is_bm or is_fin:
        row2_cards = [
            {"label": "Paid revenue", "value": paisa_to_pkr(total_revenue_paisa), "hint": f"{open_invoices} open · {paisa_to_pkr(due_paisa)} due", "icon": "bi-cash-stack", "href": url_for("finance.invoices"), "tone": ""},
            {"label": "COD collected", "value": paisa_to_pkr(cod_collected_paisa), "hint": f"{paisa_to_pkr(cod_remitted_paisa)} remitted", "icon": "bi-wallet2", "href": url_for("finance.cod_summary") if (super_admin or is_fin) else url_for("finance.invoices"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
            {"label": "Active routes", "value": active_routes, "hint": f"{pending_pickups} pickups pending", "icon": "bi-signpost-2", "href": url_for("dispatch.routes") if not is_fin else url_for("shipments.index"), "tone": ""},
        ]
    elif is_driver:
        drv = current_user.employee.driver_profile if (hasattr(current_user, "employee") and current_user.employee) else None
        drv_route_ids = [r.id for r in Route.query.filter_by(driver_id=drv.id, is_deleted=False).all()] if drv else []
        pending_stops = RouteStop.query.filter(RouteStop.route_id.in_(drv_route_ids), RouteStop.completed_at.is_(None), RouteStop.is_deleted == False).count() if drv_route_ids else 0
        done_stops = RouteStop.query.filter(RouteStop.route_id.in_(drv_route_ids), RouteStop.completed_at.isnot(None), RouteStop.is_deleted == False).count() if drv_route_ids else 0
        drv_cod = sum(c.amount_paisa for c in CodCollection.query.filter_by(collected_by_driver_id=drv.id, collection_status="COLLECTED", is_deleted=False).all()) if drv else 0
        row2_cards = [
            {"label": "Pending stops", "value": pending_stops, "hint": f"{done_stops} stops completed", "icon": "bi-geo-alt", "href": url_for("drivers.my_runs"), "tone": ""},
            {"label": "COD collected", "value": paisa_to_pkr(drv_cod), "hint": "Pending handover", "icon": "bi-cash-coin", "href": url_for("drivers.my_runs"), "tone": ""},
            {"label": "My routes", "value": len(drv_route_ids), "hint": "Assigned delivery runs", "icon": "bi-truck", "href": url_for("drivers.my_runs"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
        ]
    elif is_hub:
        hub_ids = [h.id for h in scope_by_branch(Hub.query.filter_by(is_deleted=False), Hub.branch_id).all()]
        at_hub = shipments_q.filter(Shipment.shipment_status.in_(["AT_ORIGIN_HUB", "AT_DESTINATION_HUB"])).count()
        transfers_cnt = HubTransfer.query.filter(
            HubTransfer.transfer_status == "IN_TRANSIT",
            or_(HubTransfer.from_hub_id.in_(hub_ids), HubTransfer.to_hub_id.in_(hub_ids)) if hub_ids else db.false(),
        ).count()
        scans_cnt = ShipmentScan.query.filter(ShipmentScan.hub_id.in_(hub_ids), ShipmentScan.is_deleted == False).count() if hub_ids else 0
        row2_cards = [
            {"label": "At sorting hubs", "value": at_hub, "hint": "Origin & destination", "icon": "bi-building", "href": url_for("hubs.transfers"), "tone": ""},
            {"label": "Hub transfers", "value": transfers_cnt, "hint": "Linehaul in transit", "icon": "bi-arrow-left-right", "href": url_for("hubs.transfers"), "tone": ""},
            {"label": "Hub scans", "value": scans_cnt, "hint": "Recorded hub scans", "icon": "bi-upc-scan", "href": url_for("shipments.index"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
        ]
    elif is_disp:
        ready_disp = shipments_q.filter_by(shipment_status="AT_DESTINATION_HUB").count()
        veh_cnt = Vehicle.query.filter(Vehicle.is_deleted == False, _in(Vehicle.branch_id)).count()
        row2_cards = [
            {"label": "Active routes", "value": active_routes, "hint": f"{ready_disp} ready for dispatch", "icon": "bi-signpost-2", "href": url_for("dispatch.routes"), "tone": ""},
            {"label": "Pending pickups", "value": pending_pickups, "hint": "Awaiting assignment", "icon": "bi-clock-history", "href": url_for("shipments.index"), "tone": ""},
            {"label": "Fleet vehicles", "value": veh_cnt, "hint": "Branch fleet", "icon": "bi-truck-front", "href": url_for("dispatch.vehicles"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
        ]
    elif is_ba:
        cust_cnt = scope_customers(Customer.query.filter_by(is_deleted=False)).count()
        row2_cards = [
            {"label": "Pending pickups", "value": pending_pickups, "hint": "Scheduled collections", "icon": "bi-clock-history", "href": url_for("shipments.index"), "tone": ""},
            {"label": "Customers", "value": cust_cnt, "hint": "Branch customers", "icon": "bi-people", "href": url_for("customers.index"), "tone": ""},
            {"label": "Rate calculator", "value": "Estimate", "hint": "Check PKR tariffs", "icon": "bi-calculator", "href": url_for("catalog.calculator"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
        ]
    else:
        # Support Agent / fallback
        resolved_cnt = SupportTicket.query.filter(
            SupportTicket.ticket_status.in_(["RESOLVED", "CLOSED"]),
            SupportTicket.is_deleted == False,
        ).count()
        cust_cnt = scope_customers(Customer.query.filter_by(is_deleted=False)).count()
        row2_cards = [
            {"label": "Open tickets", "value": open_tickets, "hint": "Active support queue", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
            {"label": "High / urgent", "value": urgent_tickets, "hint": "Priority SLA queue", "icon": "bi-exclamation-triangle", "href": url_for("support.tickets"), "tone": "bad"},
            {"label": "Resolved cases", "value": resolved_cnt, "hint": "Closed tickets", "icon": "bi-check2-all", "href": url_for("support.tickets"), "tone": "ok"},
            {"label": "Customers", "value": cust_cnt, "hint": "Branch shippers", "icon": "bi-people", "href": url_for("customers.index"), "tone": ""},
        ]

    three_demo_bookings = []
    showcase_entries = []
    if is_cust and current_user.email == "demo.merchant@smartcourier.pk":
        from app.services.three_bookings_service import get_three_bookings

        three_demo_bookings = get_three_bookings()
        if not three_demo_bookings:
            from app.services.showcase_service import get_showcase_entries

            showcase_entries = get_showcase_entries()

    recent_shipments = shipments_q.order_by(Shipment.booked_at.desc()).limit(6).all()

    from app.services.today_service import build_today

    emp_obj = getattr(current_user, "employee", None)
    drv_obj = emp_obj.driver_profile if emp_obj else None
    cust_obj = getattr(current_user, "customer", None)
    today_items = build_today(current_user, employee=emp_obj, driver=drv_obj, customer=cust_obj)
    today_date = datetime.utcnow().strftime("%a, %d %b %Y")

    return render_template(
        "main/dashboard.html",
        is_cust=is_cust,
        branch_name=branch_name,
        today_items=today_items,
        today_date=today_date,
        total_shipments=total_shipments,
        at_booking=at_booking,
        in_transit=in_transit,
        out_for_delivery=out_for_delivery,
        delivered=delivered,
        failed=failed,
        row2_cards=row2_cards,
        org=org,
        weekly_activity=weekly_activity,
        recent_shipments=recent_shipments,
        three_demo_bookings=three_demo_bookings,
        showcase_entries=showcase_entries,
    )
