"""Role-aware 'Today' action strip service, scoped per user role and branch."""
from datetime import date, datetime, timedelta
from flask import url_for
from sqlalchemy import or_
from app.extensions import db
from app.models.catalog import Customer
from app.models.dispatch import Driver, HubTransfer, Route, RouteStop, Vehicle
from app.models.finance import CodCollection, CodHandover, Invoice, Refund
from app.models.shipments import PickupRequest, Shipment
from app.models.support import CustomerFeedback, SupportTicket
from app.security.scope import is_super, my_branch_ids, scope_by_branch, scope_customers


def _item(label, count, endpoint, tone="ok", **kw):
    return {"label": label, "count": count, "url": url_for(endpoint, **kw), "tone": tone}


def build_today(user, employee=None, driver=None, customer=None):
    """Return role-specific Today items (label, count, link, tone), branch-scoped."""
    items = []
    today = date.today()
    now = datetime.utcnow()

    super_admin = is_super()

    if super_admin:
        late_q = Shipment.query.filter(
            Shipment.is_deleted == False,
            Shipment.promised_delivery_date.isnot(None),
            Shipment.promised_delivery_date < today,
            Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED", "RETURNED_TO_SENDER"]),
        )
        late_branches = late_q.with_entities(Shipment.origin_branch_id).distinct().count()
        failed = Shipment.query.filter_by(shipment_status="DELIVERY_FAILED", is_deleted=False).count()
        stale = CodHandover.query.filter(
            CodHandover.is_deleted == False,
            CodHandover.handover_status == "PENDING_APPROVAL",
            CodHandover.submitted_at < now - timedelta(hours=24),
        ).count()
        urgent = SupportTicket.query.filter(
            SupportTicket.is_deleted == False,
            SupportTicket.ticket_status.in_(["OPEN", "IN_PROGRESS"]),
            SupportTicket.priority.in_(["HIGH", "URGENT"]),
        ).count()
        items += [
            _item("Branches with late parcels", late_branches, "shipments.index", "bad" if late_branches else "ok", status="LATE"),
            _item("Failed deliveries (all)", failed, "shipments.index", "warn" if failed else "ok", status="DELIVERY_FAILED"),
            _item("COD deposits waiting > 24 h", stale, "finance.handovers", "bad" if stale else "ok", tab="pending"),
            _item("Open urgent tickets", urgent, "support.tickets", "bad" if urgent else "ok", status="OPEN"),
        ]
        return items

    if user.has_role("BRANCH_MANAGER"):
        ship_q = scope_by_branch(
            Shipment.query.filter_by(is_deleted=False),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        )
        late = ship_q.filter(
            Shipment.promised_delivery_date.isnot(None),
            Shipment.promised_delivery_date < today,
            Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED", "RETURNED_TO_SENDER"]),
        ).count()
        unassigned_pickups = scope_by_branch(
            PickupRequest.query.join(Shipment, PickupRequest.shipment_id == Shipment.id).filter(
                PickupRequest.pickup_status == "PENDING", PickupRequest.is_deleted == False
            ),
            Shipment.origin_branch_id,
        ).count()
        failed = ship_q.filter_by(shipment_status="DELIVERY_FAILED").count()
        pending_ho = scope_by_branch(
            CodHandover.query.filter_by(handover_status="PENDING_APPROVAL", is_deleted=False),
            CodHandover.branch_id,
        ).count()
        due_vehicles = scope_by_branch(
            Vehicle.query.filter(
                Vehicle.is_deleted == False,
                Vehicle.service_due_on.isnot(None),
                Vehicle.service_due_on <= today + timedelta(days=7),
            ),
            Vehicle.branch_id,
        ).count()
        pend_ref = scope_by_branch(
            Refund.query.join(Refund.payment)
            .join(Invoice, Invoice.id == Refund.payment.property.mapper.class_.invoice_id)
            .join(Shipment, Invoice.shipment_id == Shipment.id)
            .filter(Refund.refund_status == "PENDING", Refund.is_deleted == False),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        ).count()
        items += [
            _item("Late parcels", late, "shipments.index", "bad" if late else "ok", status="LATE"),
            _item("Pickups unassigned", unassigned_pickups, "dispatch.routes", "warn" if unassigned_pickups else "ok"),
            _item("Failed deliveries", failed, "shipments.index", "warn" if failed else "ok", status="DELIVERY_FAILED"),
            _item("COD deposits pending", pending_ho, "finance.handovers", "warn" if pending_ho else "ok", tab="pending"),
            _item("Pending refunds", pend_ref, "finance.refunds", "warn" if pend_ref else "ok", tab="pending"),
            _item("Vehicles due service (7d)", due_vehicles, "dispatch.vehicles", "warn" if due_vehicles else "ok"),
        ]

    if user.has_role("FINANCE_OFFICER"):
        emp_id = employee.id if employee else -1
        mine = CodHandover.query.filter_by(
            pay_to_employee_id=emp_id, handover_status="PENDING_APPROVAL", is_deleted=False
        ).count()
        ready_remit = scope_by_branch(
            CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id).filter(
                CodCollection.collection_status == "HANDED_OVER", CodCollection.is_deleted == False
            ),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        ).count()
        overdue_inv = scope_by_branch(
            Invoice.query.join(Shipment, Invoice.shipment_id == Shipment.id).filter(
                Invoice.invoice_status == "ISSUED",
                Invoice.due_at < now,
                Invoice.is_deleted == False,
            ),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        ).count()
        pend_ref = scope_by_branch(
            Refund.query.join(Refund.payment).join(Invoice, Invoice.id == Refund.payment.property.mapper.class_.invoice_id)
            .join(Shipment, Invoice.shipment_id == Shipment.id)
            .filter(Refund.refund_status == "PENDING", Refund.is_deleted == False),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        ).count()
        items += [
            _item("Deposits awaiting my approval", mine, "finance.handovers", "warn" if mine else "ok", tab="pending"),
            _item("COD ready to remit", ready_remit, "finance.cod_summary", "warn" if ready_remit else "ok"),
            _item("Invoices overdue", overdue_inv, "finance.invoices", "bad" if overdue_inv else "ok", status="OVERDUE"),
            _item("Pending refunds", pend_ref, "finance.refunds", "warn" if pend_ref else "ok", tab="pending"),
        ]

    if user.has_role("DRIVER"):
        drv_id = driver.id if driver else -1
        today_route_ids = [
            r.id for r in Route.query.filter_by(driver_id=drv_id, route_date=today, is_deleted=False).all()
        ]
        stops_today = (
            RouteStop.query.filter(
                RouteStop.route_id.in_(today_route_ids),
                RouteStop.completed_at.is_(None),
                RouteStop.is_deleted == False,
            ).count()
            if today_route_ids
            else 0
        )
        held = CodCollection.query.filter_by(
            collected_by_driver_id=drv_id, collection_status="COLLECTED", is_deleted=False
        ).count()
        pend_dep = CodHandover.query.filter_by(
            driver_id=drv_id, handover_status="PENDING_APPROVAL", is_deleted=False
        ).count()
        all_drv_route_ids = [r.id for r in Route.query.filter_by(driver_id=drv_id, is_deleted=False).all()]
        ship_ids = (
            [s.shipment_id for s in RouteStop.query.filter(RouteStop.route_id.in_(all_drv_route_ids), RouteStop.is_deleted == False).all()]
            if all_drv_route_ids
            else []
        )
        failed_retry = (
            Shipment.query.filter(
                Shipment.id.in_(ship_ids),
                Shipment.shipment_status == "DELIVERY_FAILED",
                Shipment.is_deleted == False,
            ).count()
            if ship_ids
            else 0
        )
        items += [
            _item("Stops today", stops_today, "drivers.my_runs", "warn" if stops_today else "ok"),
            _item("COD collections in my hand", held, "drivers.cash", "warn" if held else "ok"),
            _item("Pending COD deposits", pend_dep, "drivers.cash", "warn" if pend_dep else "ok"),
            _item("Failed attempts to retry", failed_retry, "drivers.my_runs", "bad" if failed_retry else "ok"),
        ]

    if user.has_role("BOOKING_AGENT"):
        start_today = datetime.combine(today, datetime.min.time())
        pickups_today = scope_by_branch(
            PickupRequest.query.join(Shipment, PickupRequest.shipment_id == Shipment.id).filter(
                PickupRequest.created_at >= start_today, PickupRequest.is_deleted == False
            ),
            Shipment.origin_branch_id,
        ).count()
        unpaid_counter = scope_by_branch(
            Invoice.query.join(Shipment, Invoice.shipment_id == Shipment.id).filter(
                Invoice.invoice_status == "ISSUED", Invoice.is_deleted == False
            ),
            Shipment.origin_branch_id,
        ).count()
        custs = scope_customers(Customer.query.filter_by(is_deleted=False)).count()
        items += [
            _item("Pickup requests today", pickups_today, "shipments.index", "warn" if pickups_today else "ok", status="BOOKED"),
            _item("Unpaid branch bookings", unpaid_counter, "shipments.index", "warn" if unpaid_counter else "ok"),
            _item("Active branch customers", custs, "customers.index", "ok"),
        ]

    if user.has_role("HUB_OPERATOR"):
        ship_q = scope_by_branch(
            Shipment.query.filter_by(is_deleted=False),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        )
        awaiting_scan = ship_q.filter(Shipment.shipment_status.in_(["PICKED_UP", "IN_TRANSIT"])).count()
        ready_transfer = ship_q.filter(Shipment.shipment_status == "AT_ORIGIN_HUB").count()
        branch_ids = my_branch_ids() or []
        from app.models.organization import Hub

        hub_ids = [h.id for h in Hub.query.filter(Hub.branch_id.in_(branch_ids), Hub.is_deleted == False).all()] if branch_ids else []
        arriving = (
            HubTransfer.query.filter(
                HubTransfer.transfer_status == "IN_TRANSIT",
                HubTransfer.to_hub_id.in_(hub_ids),
                HubTransfer.is_deleted == False,
            ).count()
            if hub_ids
            else 0
        )
        items += [
            _item("Waiting inbound hub scan", awaiting_scan, "shipments.index", "warn" if awaiting_scan else "ok"),
            _item("Parcels ready for transfer", ready_transfer, "hubs.transfers", "warn" if ready_transfer else "ok"),
            _item("Transfers arriving today", arriving, "hubs.transfers", "warn" if arriving else "ok"),
        ]

    if user.has_role("DISPATCHER"):
        pickups_pending = scope_by_branch(
            PickupRequest.query.join(Shipment, PickupRequest.shipment_id == Shipment.id).filter(
                PickupRequest.pickup_status == "PENDING", PickupRequest.is_deleted == False
            ),
            Shipment.origin_branch_id,
        ).count()
        at_dest_no_route = scope_by_branch(
            Shipment.query.filter(
                Shipment.shipment_status == "AT_DESTINATION_HUB", Shipment.is_deleted == False
            ),
            Shipment.destination_branch_id,
        ).count()
        routes_today = scope_by_branch(
            Route.query.filter(Route.route_date == today, Route.route_status == "PLANNED", Route.is_deleted == False),
            Route.branch_id,
        ).count()
        from app.models.organization import Employee

        exp_lic = scope_by_branch(
            Driver.query.join(Employee, Driver.employee_id == Employee.id).filter(
                Driver.is_deleted == False,
                Driver.license_expires_on <= today + timedelta(days=30),
            ),
            Employee.primary_branch_id,
        ).count()
        items += [
            _item("Pickups to assign", pickups_pending, "shipments.index", "warn" if pickups_pending else "ok", status="BOOKED"),
            _item("At dest hub (need route)", at_dest_no_route, "dispatch.routes", "warn" if at_dest_no_route else "ok"),
            _item("Routes planned today", routes_today, "dispatch.routes", "ok"),
            _item("Licences expiring (30d)", exp_lic, "dispatch.routes", "bad" if exp_lic else "ok"),
        ]

    if user.has_role("SUPPORT_AGENT"):
        emp_id = employee.id if employee else -1
        ids = my_branch_ids()
        base_t = SupportTicket.query.filter(
            SupportTicket.ticket_status.in_(["OPEN", "IN_PROGRESS"]),
            SupportTicket.is_deleted == False,
        )
        if ids is not None:
            if not ids:
                base_t = base_t.filter(SupportTicket.shipment_id == None)
            else:
                base_t = base_t.outerjoin(Shipment, SupportTicket.shipment_id == Shipment.id).filter(
                    or_(
                        Shipment.origin_branch_id.in_(ids),
                        Shipment.destination_branch_id.in_(ids),
                        SupportTicket.shipment_id == None,
                    )
                )
        mine = base_t.filter(SupportTicket.assigned_employee_id == emp_id).count()
        high = base_t.filter(SupportTicket.priority.in_(["HIGH", "URGENT"])).count()
        overdue_4h = base_t.filter(SupportTicket.opened_at < now - timedelta(hours=4)).count()
        items += [
            _item("Tickets assigned to me", mine, "support.tickets", "warn" if mine else "ok", status="OPEN"),
            _item("High / urgent tickets", high, "support.tickets", "bad" if high else "ok", status="OPEN"),
            _item("Open > 4 hours", overdue_4h, "support.tickets", "warn" if overdue_4h else "ok", status="OPEN"),
        ]

    if user.has_role("CUSTOMER") and customer:
        my_ships = Shipment.query.filter_by(customer_id=customer.id, is_deleted=False)
        arriving_today = my_ships.filter(
            Shipment.promised_delivery_date == today,
            Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED"]),
        ).count()
        need_action = my_ships.filter_by(shipment_status="DELIVERY_FAILED").count()
        unpaid_inv = Invoice.query.filter_by(
            customer_id=customer.id, invoice_status="ISSUED", is_deleted=False
        ).count()
        delivered_ids = [s.id for s in my_ships.filter_by(shipment_status="DELIVERED").with_entities(Shipment.id).all()]
        rated_ids = (
            {f[0] for f in CustomerFeedback.query.filter(CustomerFeedback.shipment_id.in_(delivered_ids)).with_entities(CustomerFeedback.shipment_id).all()}
            if delivered_ids
            else set()
        )
        to_rate = len([sid for sid in delivered_ids if sid not in rated_ids])
        items += [
            _item("Parcels arriving today", arriving_today, "shipments.index", "ok"),
            _item("Parcels needing action", need_action, "shipments.index", "bad" if need_action else "ok", status="DELIVERY_FAILED"),
            _item("Invoices unpaid", unpaid_inv, "finance.invoices", "warn" if unpaid_inv else "ok", status="ISSUED"),
            _item("Delivered parcels to rate", to_rate, "shipments.index", "warn" if to_rate else "ok", status="DELIVERED"),
        ]

    return items
