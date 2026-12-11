"""Role-aware 'Today' action strip service, scoped per user role and branch.

Each role block reads all of its counts in ONE SQL statement (see
``app.utils.query_batch``): against remote PostgreSQL the per-count round
trips, not the SQL, were what made the dashboard slow.  The queries,
scoping, labels, order and tones are unchanged from the one-query-per-count
version -- where that version fetched an id list first and then counted
against it (driver routes/stops, hub ids, customer parcels to rate), the
id list is now an ``IN`` subquery or an aggregate inside the same
statement, which returns the same number.
"""
from datetime import date, datetime, timedelta
from flask import url_for
from sqlalchemy import distinct, func
from app.extensions import db
from app.models.catalog import Customer
from app.models.dispatch import Driver, HubTransfer, Route, RouteStop, Vehicle
from app.models.finance import CodCollection, CodHandover, Invoice, Refund
from app.models.shipments import PickupRequest, Shipment
from app.models.support import CustomerFeedback, SupportTicket
from app.security.scope import is_super, my_branch_ids, scope_by_branch, scope_customers, scope_tickets
from app.utils.query_batch import batch_scalars, count_of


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
        counts = batch_scalars({
            # origin_branch_id is NOT NULL, so COUNT(DISTINCT ...) is the
            # same number as the old distinct().count().
            "late_branches": late_q.with_entities(func.count(distinct(Shipment.origin_branch_id))),
            "failed": count_of(Shipment.query.filter_by(shipment_status="DELIVERY_FAILED", is_deleted=False)),
            "stale": count_of(CodHandover.query.filter(
                CodHandover.is_deleted == False,
                CodHandover.handover_status == "PENDING_APPROVAL",
                CodHandover.submitted_at < now - timedelta(hours=24),
            )),
            "urgent": count_of(SupportTicket.query.filter(
                SupportTicket.is_deleted == False,
                SupportTicket.ticket_status.in_(["OPEN", "IN_PROGRESS"]),
                SupportTicket.priority.in_(["HIGH", "URGENT"]),
            )),
        })
        late_branches, failed = counts["late_branches"], counts["failed"]
        stale, urgent = counts["stale"], counts["urgent"]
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
        counts = batch_scalars({
            "late": count_of(ship_q.filter(
                Shipment.promised_delivery_date.isnot(None),
                Shipment.promised_delivery_date < today,
                Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED", "RETURNED_TO_SENDER"]),
            )),
            "unassigned_pickups": count_of(scope_by_branch(
                PickupRequest.query.join(Shipment, PickupRequest.shipment_id == Shipment.id).filter(
                    PickupRequest.pickup_status == "PENDING", PickupRequest.is_deleted == False
                ),
                Shipment.origin_branch_id,
            )),
            "failed": count_of(ship_q.filter_by(shipment_status="DELIVERY_FAILED")),
            "pending_ho": count_of(scope_by_branch(
                CodHandover.query.filter_by(handover_status="PENDING_APPROVAL", is_deleted=False),
                CodHandover.branch_id,
            )),
            "due_vehicles": count_of(scope_by_branch(
                Vehicle.query.filter(
                    Vehicle.is_deleted == False,
                    Vehicle.service_due_on.isnot(None),
                    Vehicle.service_due_on <= today + timedelta(days=7),
                ),
                Vehicle.branch_id,
            )),
            "pend_ref": count_of(scope_by_branch(
                Refund.query.join(Refund.payment)
                .join(Invoice, Invoice.id == Refund.payment.property.mapper.class_.invoice_id)
                .join(Shipment, Invoice.shipment_id == Shipment.id)
                .filter(Refund.refund_status == "PENDING", Refund.is_deleted == False),
                Shipment.origin_branch_id,
                Shipment.destination_branch_id,
            )),
        })
        late, unassigned_pickups, failed = counts["late"], counts["unassigned_pickups"], counts["failed"]
        pending_ho, due_vehicles, pend_ref = counts["pending_ho"], counts["due_vehicles"], counts["pend_ref"]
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
        counts = batch_scalars({
            "mine": count_of(CodHandover.query.filter_by(
                pay_to_employee_id=emp_id, handover_status="PENDING_APPROVAL", is_deleted=False
            )),
            "ready_remit": count_of(scope_by_branch(
                CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id).filter(
                    CodCollection.collection_status == "HANDED_OVER", CodCollection.is_deleted == False
                ),
                Shipment.origin_branch_id,
                Shipment.destination_branch_id,
            )),
            "overdue_inv": count_of(scope_by_branch(
                Invoice.query.join(Shipment, Invoice.shipment_id == Shipment.id).filter(
                    Invoice.invoice_status == "ISSUED",
                    Invoice.due_at < now,
                    Invoice.is_deleted == False,
                ),
                Shipment.origin_branch_id,
                Shipment.destination_branch_id,
            )),
            "pend_ref": count_of(scope_by_branch(
                Refund.query.join(Refund.payment).join(Invoice, Invoice.id == Refund.payment.property.mapper.class_.invoice_id)
                .join(Shipment, Invoice.shipment_id == Shipment.id)
                .filter(Refund.refund_status == "PENDING", Refund.is_deleted == False),
                Shipment.origin_branch_id,
                Shipment.destination_branch_id,
            )),
        })
        mine, ready_remit = counts["mine"], counts["ready_remit"]
        overdue_inv, pend_ref = counts["overdue_inv"], counts["pend_ref"]
        items += [
            _item("Deposits awaiting my approval", mine, "finance.handovers", "warn" if mine else "ok", tab="pending"),
            _item("COD ready to remit", ready_remit, "finance.cod_summary", "warn" if ready_remit else "ok"),
            _item("Invoices overdue", overdue_inv, "finance.invoices", "bad" if overdue_inv else "ok", status="OVERDUE"),
            _item("Pending refunds", pend_ref, "finance.refunds", "warn" if pend_ref else "ok", tab="pending"),
        ]

    if user.has_role("DRIVER"):
        drv_id = driver.id if driver else -1
        # Shipments on any of my (non-deleted) routes -- the old code fetched
        # every route id, then every stop's shipment id, then counted; an IN
        # subquery is the same set (IN ignores duplicate stops, as it did
        # with the fetched list).
        my_shipment_ids = (
            db.session.query(RouteStop.shipment_id)
            .join(Route, RouteStop.route_id == Route.id)
            .filter(Route.driver_id == drv_id, Route.is_deleted == False, RouteStop.is_deleted == False)
        )
        counts = batch_scalars({
            "stops_today": count_of(
                RouteStop.query.join(Route, RouteStop.route_id == Route.id).filter(
                    Route.driver_id == drv_id,
                    Route.route_date == today,
                    Route.is_deleted == False,
                    RouteStop.completed_at.is_(None),
                    RouteStop.is_deleted == False,
                )
            ),
            "held": count_of(CodCollection.query.filter_by(
                collected_by_driver_id=drv_id, collection_status="COLLECTED", is_deleted=False
            )),
            "pend_dep": count_of(CodHandover.query.filter_by(
                driver_id=drv_id, handover_status="PENDING_APPROVAL", is_deleted=False
            )),
            "failed_retry": count_of(Shipment.query.filter(
                Shipment.id.in_(my_shipment_ids),
                Shipment.shipment_status == "DELIVERY_FAILED",
                Shipment.is_deleted == False,
            )),
        })
        stops_today, held = counts["stops_today"], counts["held"]
        pend_dep, failed_retry = counts["pend_dep"], counts["failed_retry"]
        items += [
            _item("Stops today", stops_today, "drivers.my_runs", "warn" if stops_today else "ok"),
            _item("COD collections in my hand", held, "drivers.cash", "warn" if held else "ok"),
            _item("Pending COD deposits", pend_dep, "drivers.cash", "warn" if pend_dep else "ok"),
            _item("Failed attempts to retry", failed_retry, "drivers.my_runs", "bad" if failed_retry else "ok"),
        ]

    if user.has_role("BOOKING_AGENT"):
        start_today = datetime.combine(today, datetime.min.time())
        counts = batch_scalars({
            "pickups_today": count_of(scope_by_branch(
                PickupRequest.query.join(Shipment, PickupRequest.shipment_id == Shipment.id).filter(
                    PickupRequest.created_at >= start_today, PickupRequest.is_deleted == False
                ),
                Shipment.origin_branch_id,
            )),
            "unpaid_counter": count_of(scope_by_branch(
                Invoice.query.join(Shipment, Invoice.shipment_id == Shipment.id).filter(
                    Invoice.invoice_status == "ISSUED", Invoice.is_deleted == False
                ),
                Shipment.origin_branch_id,
            )),
            "custs": count_of(scope_customers(Customer.query.filter_by(is_deleted=False))),
        })
        pickups_today, unpaid_counter, custs = counts["pickups_today"], counts["unpaid_counter"], counts["custs"]
        items += [
            _item("Pickup requests today", pickups_today, "shipments.index", "warn" if pickups_today else "ok", status="BOOKED"),
            _item("Unpaid branch bookings", unpaid_counter, "shipments.index", "warn" if unpaid_counter else "ok"),
            _item("Active branch customers", custs, "customers.index", "ok"),
        ]

    if user.has_role("HUB_OPERATOR"):
        from app.models.organization import Hub

        ship_q = scope_by_branch(
            Shipment.query.filter_by(is_deleted=False),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        )
        branch_ids = my_branch_ids() or []
        # My branches' hubs as a subquery instead of a fetched id list; no
        # branches means an empty IN, i.e. 0 arriving, as before.
        my_hub_ids = db.session.query(Hub.id).filter(
            Hub.branch_id.in_(branch_ids), Hub.is_deleted == False
        )
        counts = batch_scalars({
            "awaiting_scan": count_of(ship_q.filter(Shipment.shipment_status.in_(["PICKED_UP", "IN_TRANSIT"]))),
            "ready_transfer": count_of(ship_q.filter(Shipment.shipment_status == "AT_ORIGIN_HUB")),
            "arriving": count_of(HubTransfer.query.filter(
                HubTransfer.transfer_status == "IN_TRANSIT",
                HubTransfer.to_hub_id.in_(my_hub_ids),
                HubTransfer.is_deleted == False,
            )),
        })
        awaiting_scan, ready_transfer, arriving = counts["awaiting_scan"], counts["ready_transfer"], counts["arriving"]
        items += [
            _item("Waiting inbound hub scan", awaiting_scan, "shipments.index", "warn" if awaiting_scan else "ok"),
            _item("Parcels ready for transfer", ready_transfer, "hubs.transfers", "warn" if ready_transfer else "ok"),
            _item("Transfers arriving today", arriving, "hubs.transfers", "warn" if arriving else "ok"),
        ]

    if user.has_role("DISPATCHER"):
        from app.models.organization import Employee

        counts = batch_scalars({
            "pickups_pending": count_of(scope_by_branch(
                PickupRequest.query.join(Shipment, PickupRequest.shipment_id == Shipment.id).filter(
                    PickupRequest.pickup_status == "PENDING", PickupRequest.is_deleted == False
                ),
                Shipment.origin_branch_id,
            )),
            "at_dest_no_route": count_of(scope_by_branch(
                Shipment.query.filter(
                    Shipment.shipment_status == "AT_DESTINATION_HUB", Shipment.is_deleted == False
                ),
                Shipment.destination_branch_id,
            )),
            "routes_today": count_of(scope_by_branch(
                Route.query.filter(Route.route_date == today, Route.route_status == "PLANNED", Route.is_deleted == False),
                Route.branch_id,
            )),
            "exp_lic": count_of(scope_by_branch(
                Driver.query.join(Employee, Driver.employee_id == Employee.id).filter(
                    Driver.is_deleted == False,
                    Driver.license_expires_on <= today + timedelta(days=30),
                ),
                Employee.primary_branch_id,
            )),
        })
        pickups_pending, at_dest_no_route = counts["pickups_pending"], counts["at_dest_no_route"]
        routes_today, exp_lic = counts["routes_today"], counts["exp_lic"]
        items += [
            _item("Pickups to assign", pickups_pending, "shipments.index", "warn" if pickups_pending else "ok", status="BOOKED"),
            _item("At dest hub (need route)", at_dest_no_route, "dispatch.routes", "warn" if at_dest_no_route else "ok"),
            _item("Routes planned today", routes_today, "dispatch.routes", "ok"),
            _item("Licences expiring (30d)", exp_lic, "dispatch.routes", "bad" if exp_lic else "ok"),
        ]

    if user.has_role("SUPPORT_AGENT"):
        emp_id = employee.id if employee else -1
        base_t = scope_tickets(
            SupportTicket.query.filter(
                SupportTicket.ticket_status.in_(["OPEN", "IN_PROGRESS"]),
                SupportTicket.is_deleted == False,
            )
        )
        counts = batch_scalars({
            "mine": count_of(base_t.filter(SupportTicket.assigned_employee_id == emp_id)),
            "high": count_of(base_t.filter(SupportTicket.priority.in_(["HIGH", "URGENT"]))),
            "overdue_4h": count_of(base_t.filter(SupportTicket.opened_at < now - timedelta(hours=4))),
        })
        mine, high, overdue_4h = counts["mine"], counts["high"], counts["overdue_4h"]
        items += [
            _item("Tickets assigned to me", mine, "support.tickets", "warn" if mine else "ok", status="OPEN"),
            _item("High / urgent tickets", high, "support.tickets", "bad" if high else "ok", status="OPEN"),
            _item("Open > 4 hours", overdue_4h, "support.tickets", "warn" if overdue_4h else "ok", status="OPEN"),
        ]

    if user.has_role("CUSTOMER") and customer:
        my_ships = Shipment.query.filter_by(customer_id=customer.id, is_deleted=False)
        delivered_q = my_ships.filter_by(shipment_status="DELIVERED")
        counts = batch_scalars({
            "arriving_today": count_of(my_ships.filter(
                Shipment.promised_delivery_date == today,
                Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED"]),
            )),
            "need_action": count_of(my_ships.filter_by(shipment_status="DELIVERY_FAILED")),
            "unpaid_inv": count_of(Invoice.query.filter_by(
                customer_id=customer.id, invoice_status="ISSUED", is_deleted=False
            )),
            "delivered": count_of(delivered_q),
            # Delivered parcels with any feedback row (no is_deleted filter,
            # as before); DISTINCT so duplicate feedback rows could never
            # count a parcel twice.  To rate = delivered - rated.
            "rated": CustomerFeedback.query.filter(
                CustomerFeedback.shipment_id.in_(delivered_q.with_entities(Shipment.id))
            ).with_entities(func.count(distinct(CustomerFeedback.shipment_id))),
        })
        arriving_today, need_action = counts["arriving_today"], counts["need_action"]
        unpaid_inv = counts["unpaid_inv"]
        to_rate = counts["delivered"] - counts["rated"]
        items += [
            _item("Parcels arriving today", arriving_today, "shipments.index", "ok"),
            _item("Parcels needing action", need_action, "shipments.index", "bad" if need_action else "ok", status="DELIVERY_FAILED"),
            _item("Invoices unpaid", unpaid_inv, "finance.invoices", "warn" if unpaid_inv else "ok", status="ISSUED"),
            _item("Delivered parcels to rate", to_rate, "shipments.index", "warn" if to_rate else "ok", status="DELIVERED"),
        ]

    return items
