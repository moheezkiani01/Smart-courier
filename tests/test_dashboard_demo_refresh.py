"""Tests for the daily dashboard demo refresh (freshness / richness).

The pack seeded on 4 Dec read, by 11 Dec: revenue today Rs. 0, COD today
Rs. 0, bookings -100% vs last week, demo customer 1 booked / 0 delivered
(the pack belonged to another customer), driver stops today 0 and
delivered 0. The refresh must re-date/repair ONLY the demo-keyed rows,
once per day, on an already-seeded database as well as a fresh one, and
the PASS/FAIL check must say so loudly when it has not run.
"""
from datetime import date, datetime, time, timedelta

from app.extensions import db
from app.models.auth import User
from app.models.catalog import Customer, CustomerAddress
from app.models.dispatch import Driver, Route, RouteStop
from app.models.finance import CodCollection, CodHandover, Invoice, Payment
from app.models.organization import Employee
from app.models.shipments import Shipment
from app.models.support import AppSetting, SupportTicket
from app.services.dashboard_demo_seed_service import (
    REFRESH_MARKER_KEY,
    format_report_table,
    refresh_dashboard_demo,
    seed_dashboard_demo,
    verify_dashboard_demo,
)

PREFIX = "SC-DASH-"


def _demo_customer():
    user = User.query.filter_by(email="customer@smartcourier.pk").first()
    return Customer.query.filter_by(user_id=user.id).first()


def _demo_driver():
    user = User.query.filter_by(email="driver1@smartcourier.pk").first()
    emp = Employee.query.filter_by(user_id=user.id).first()
    return Driver.query.filter_by(employee_id=emp.id).first()


def _window(day):
    start = datetime.combine(day, time.min)
    return start, start + timedelta(days=1)


def _pack_money_today(day):
    start, end = _window(day)
    revenue = sum(
        p.amount_paisa for p in Payment.query.join(Invoice, Payment.invoice_id == Invoice.id)
        .join(Shipment, Invoice.shipment_id == Shipment.id)
        .filter(Shipment.tracking_number.like(PREFIX + "%"),
                Payment.payment_status == "SETTLED",
                Payment.paid_at >= start, Payment.paid_at < end,
                Payment.is_deleted == False).all())
    cod = sum(
        c.amount_paisa for c in CodCollection.query.join(
            Shipment, CodCollection.shipment_id == Shipment.id)
        .filter(Shipment.tracking_number.like(PREFIX + "%"),
                CodCollection.collection_status == "COLLECTED",
                CodCollection.collected_at >= start, CodCollection.collected_at < end,
                CodCollection.is_deleted == False).all())
    return revenue, cod


def _snapshot(rows):
    return [
        (type(r).__name__, r.id,
         tuple((c.name, repr(getattr(r, c.name))) for c in r.__table__.columns))
        for r in rows
    ]


def _demo_rows():
    ships = Shipment.query.filter(Shipment.tracking_number.like(PREFIX + "%")).all()
    routes = Route.query.filter(Route.route_code.like("ROUTE-DASH-%")).all()
    return (
        ships + routes
        + Invoice.query.filter(Invoice.invoice_number.like("INV-DASH-%")).all()
        + Payment.query.filter(Payment.reference_code.like("PAY-DASH-%")).all()
        + CodHandover.query.filter(CodHandover.handover_number.like("HO-DASH-%")).all()
        + SupportTicket.query.filter(SupportTicket.ticket_number.like("TKT-DASH-%")).all()
        + RouteStop.query.filter(RouteStop.route_id.in_([r.id for r in routes])).all()
        + CodCollection.query.filter(
            CodCollection.shipment_id.in_([s.id for s in ships])).all()
    )


def _assert_current_and_rich(today):
    cust, drv = _demo_customer(), _demo_driver()
    ships = Shipment.query.filter(
        Shipment.tracking_number.like(PREFIX + "%"), Shipment.is_deleted == False).all()
    assert len(ships) == 15
    start, end = _window(today)
    assert sum(1 for s in ships if start <= s.booked_at < end) >= 1, "a booking today"
    assert sum(1 for s in ships if end - timedelta(days=7) <= s.booked_at < end) >= 5
    # Prior week is non-empty too, so week-over-week is a real percentage.
    assert sum(1 for s in ships if end - timedelta(days=14) <= s.booked_at < end - timedelta(days=7)) >= 3
    revenue, cod = _pack_money_today(today)
    assert revenue > 0 and cod > 0, (revenue, cod)
    assert sum(1 for s in ships if s.promised_delivery_date < today
               and s.shipment_status not in ("DELIVERED", "CANCELLED")) >= 3, "late panel"
    assert sum(1 for s in ships if s.shipment_status == "DELIVERY_FAILED") >= 2

    # Demo customer login owns the rich set.
    assert all(s.customer_id == cust.id for s in ships)
    assert sum(1 for s in ships if s.shipment_status == "DELIVERED") >= 3
    assert sum(1 for s in ships if s.shipment_status in
               ("IN_TRANSIT", "OUT_FOR_DELIVERY", "AT_DESTINATION_HUB")) >= 3
    unpaid = [i for i in Invoice.query.filter_by(customer_id=cust.id, invoice_status="ISSUED").all()
              if i.invoice_number.startswith("INV-DASH-")]
    assert unpaid and all(i.amount_due_paisa > 0 for i in unpaid)
    assert SupportTicket.query.filter(
        SupportTicket.ticket_number.like("TKT-DASH-%"),
        SupportTicket.customer_id == cust.id).count() == 3
    assert CustomerAddress.query.filter_by(customer_id=cust.id, is_deleted=False).count() >= 1

    # Demo driver login: stops today, delivered history, cash + handover.
    routes = Route.query.filter(Route.route_code.like("ROUTE-DASH-%")).all()
    assert len(routes) == 4 and all(r.driver_id == drv.id for r in routes)
    assert all(RouteStop.query.filter_by(route_id=r.id, is_deleted=False).count() >= 1
               for r in routes), "every demo route has stops"
    today_ids = [r.id for r in routes if r.route_date == today]
    assert RouteStop.query.filter(
        RouteStop.route_id.in_(today_ids), RouteStop.completed_at.is_(None),
        RouteStop.is_deleted == False).count() >= 2, "open stops today"
    stop_ship_ids = {st.shipment_id for st in RouteStop.query.filter(
        RouteStop.route_id.in_([r.id for r in routes]), RouteStop.is_deleted == False).all()}
    assert sum(1 for s in ships if s.id in stop_ship_ids
               and s.shipment_status == "DELIVERED") >= 2, "driver delivered history"
    assert CodCollection.query.filter_by(
        collected_by_driver_id=drv.id, collection_status="COLLECTED").count() >= 3
    assert CodHandover.query.filter(
        CodHandover.handover_number.like("HO-DASH-%"), CodHandover.driver_id == drv.id,
        CodHandover.handover_status == "PENDING_APPROVAL").count() == 3


def test_seed_and_refresh_present_current_rich_demo(app, runner):
    with app.app_context():
        res, _ = seed_dashboard_demo()
        assert res["failures"] == [], format_report_table(res)
        _assert_current_and_rich(date.today())
        check = verify_dashboard_demo()
        assert check["failures"] == [], format_report_table(check)
        marker = AppSetting.query.filter_by(setting_key=REFRESH_MARKER_KEY).first()
        assert marker and date.today().isoformat() in marker.value_json
    out = runner.invoke(app.cli, ["refresh-dashboard-demo", "--confirm"])
    assert out.exit_code == 0, out.output
    assert "PASS" in out.output


def test_second_run_same_day_changes_nothing(app):
    with app.app_context():
        seed_dashboard_demo()
        before = _snapshot(sorted(_demo_rows(), key=lambda r: (type(r).__name__, r.id)))
        res = refresh_dashboard_demo()
        assert res["refresh"]["status"] == "skipped", res["refresh"]
        _res, created = seed_dashboard_demo()
        assert created == 0
        after = _snapshot(sorted(_demo_rows(), key=lambda r: (type(r).__name__, r.id)))
        assert after == before, "same-day restart must not duplicate or re-date rows"


def test_old_database_becomes_current_and_real_rows_untouched(app):
    """Simulate the live DB: pack anchored a week ago, owned by another
    customer, a handover approved and a stop deleted during a demo."""
    today = date.today()
    with app.app_context():
        seed_dashboard_demo()
        real_ship = Shipment.query.filter(
            ~Shipment.tracking_number.like(PREFIX + "%")).order_by(Shipment.id).first()
        real_route = Route.query.filter(
            ~Route.route_code.like("ROUTE-DASH-%")).order_by(Route.id).first()
        assert real_ship is not None and real_route is not None
        real_before = _snapshot([real_ship, real_route])

        refresh_dashboard_demo(on_date=today - timedelta(days=7), force=True)
        other = Customer(customer_code="CUST-TEST-OTHER", full_name="Other Merchant",
                         phone="+923000000000", email="viva.merchant@smartcourier.pk")
        db.session.add(other)
        db.session.flush()
        try:
            for s in Shipment.query.filter(Shipment.tracking_number.like(PREFIX + "%")).all():
                s.customer_id = other.id
            for i in Invoice.query.filter(Invoice.invoice_number.like("INV-DASH-%")).all():
                i.customer_id = other.id
            for t in SupportTicket.query.filter(SupportTicket.ticket_number.like("TKT-DASH-%")).all():
                t.customer_id = other.id
            ho = CodHandover.query.filter_by(handover_number="HO-DASH-0001").first()
            ho.handover_status = "APPROVED"
            hist = Route.query.filter_by(route_code="ROUTE-DASH-LHR-HIST").first()
            RouteStop.query.filter_by(route_id=hist.id).first().soft_delete()
            for a in CustomerAddress.query.filter_by(
                    customer_id=_demo_customer().id, is_deleted=False).all():
                a.soft_delete()
            db.session.commit()

            assert _pack_money_today(today) == (0, 0), "stale pack reads Rs. 0 today"
            stale = verify_dashboard_demo()
            assert stale["failures"], "check must FAIL loudly on a stale pack"
            assert {"revenue_today_paisa", "cod_today_paisa", "demo_customer_parcels",
                    "driver_stops_today"} <= set(stale["failures"]), format_report_table(stale)
            assert all(it["error"] for it in stale["items"] if it["status"] == "FAIL")

            # The deploy-init path: seed (create-only) + once-per-day refresh.
            res, _created = seed_dashboard_demo()
            assert res["refresh"]["status"] == "refreshed", res["refresh"]
            assert res["failures"] == [], format_report_table(res)
            _assert_current_and_rich(today)
            assert _snapshot([real_ship, real_route]) == real_before, \
                "non-demo shipment/route (dates, status, ownership) must be untouched"
        finally:
            # Leave the shared test DB current and without the temp customer.
            refresh_dashboard_demo(force=True)
            if not Shipment.query.filter_by(customer_id=other.id).count():
                db.session.delete(other)
                db.session.commit()
