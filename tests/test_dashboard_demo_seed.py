"""Tests for the dashboard demo pack seeder.

The pack must be idempotent (a second run creates zero rows), must fill
every dashboard panel with real rows, must surface failures loudly
(structured PASS/FAIL report + non-zero CLI exit), and must leave the
driver's My Runs and Cash in Hand pages non-empty.
"""
import json
import re
from datetime import date, datetime, timedelta

from app.extensions import db
from app.models.dispatch import DeliveryAttempt, Driver, Route, Vehicle
from app.models.finance import CodCollection, CodHandover, Invoice, Payment, Refund
from app.models.shipments import Shipment
from app.models.support import SupportTicket
from app.services.dashboard_demo_seed_service import (
    format_report_table,
    seed_dashboard_demo,
    verify_dashboard_demo,
)

PREFIX = "SC-DASH-"


def _login(client, email, password="AdminPass@1234"):
    client.post("/auth/logout", follow_redirects=True)
    res = client.post("/auth/login", data={"email": email, "password": password}, follow_redirects=True)
    assert res.status_code == 200
    return res


def _pack_counts():
    """Pack-scoped counts using the same predicates as routes.py index()."""
    ships = Shipment.query.filter(
        Shipment.tracking_number.like(PREFIX + "%"), Shipment.is_deleted == False
    ).all()
    today = date.today()
    today_start = datetime.combine(today, datetime.min.time())
    tomorrow_start = today_start + timedelta(days=1)
    rescheduled_ids = {
        sid for (sid,) in DeliveryAttempt.query.filter_by(outcome="RESCHEDULED", is_deleted=False)
        .with_entities(DeliveryAttempt.shipment_id).all()
    }
    by_status = {}
    for s in ships:
        by_status[s.shipment_status] = by_status.get(s.shipment_status, 0) + 1
    late = sum(
        1 for s in ships
        if s.promised_delivery_date is not None
        and s.promised_delivery_date < today
        and s.shipment_status not in ("DELIVERED", "CANCELLED", "RETURNED_TO_SENDER")
    )
    failed_resched = sum(
        1 for s in ships
        if s.shipment_status == "DELIVERY_FAILED"
        and (s.reschedule_status is None or s.reschedule_status != "PENDING")
        and s.id not in rescheduled_ids
    )
    return {
        "booked": sum(by_status.get(s, 0) for s in ("BOOKED", "PICKUP_ASSIGNED", "PICKED_UP")),
        "in_transit": sum(by_status.get(s, 0) for s in ("IN_TRANSIT", "OUT_FOR_DELIVERY", "AT_DESTINATION_HUB")),
        "delivered": by_status.get("DELIVERED", 0),
        "failed": by_status.get("DELIVERY_FAILED", 0),
        "late": late,
        "failed_to_reschedule": failed_resched,
        "handovers_pending": CodHandover.query.filter(
            CodHandover.handover_number.like("HO-DASH-%"),
            CodHandover.handover_status == "PENDING_APPROVAL",
            CodHandover.is_deleted == False,
        ).count(),
        "refunds_pending": (
            Refund.query.join(Refund.payment)
            .join(Invoice, Invoice.id == Refund.payment.property.mapper.class_.invoice_id)
            .join(Shipment, Invoice.shipment_id == Shipment.id)
            .filter(Shipment.tracking_number.like(PREFIX + "%"),
                    Refund.refund_status == "PENDING", Refund.is_deleted == False)
            .count()
        ),
        "cod_today": (
            CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id)
            .filter(Shipment.tracking_number.like(PREFIX + "%"),
                    CodCollection.collection_status == "COLLECTED",
                    CodCollection.collected_at >= today_start,
                    CodCollection.collected_at < tomorrow_start,
                    CodCollection.is_deleted == False)
            .count()
        ),
        "revenue_today": (
            Payment.query.join(Invoice, Payment.invoice_id == Invoice.id)
            .join(Shipment, Invoice.shipment_id == Shipment.id)
            .filter(Shipment.tracking_number.like(PREFIX + "%"),
                    Payment.payment_status == "SETTLED",
                    Payment.paid_at >= today_start,
                    Payment.paid_at < tomorrow_start,
                    Payment.is_deleted == False)
            .count()
        ),
        "tickets_open": SupportTicket.query.filter(
            SupportTicket.ticket_number.like("TKT-DASH-%"),
            SupportTicket.ticket_status.in_(["OPEN", "IN_PROGRESS"]),
            SupportTicket.is_deleted == False,
        ).count(),
        "tickets_resolved": SupportTicket.query.filter(
            SupportTicket.ticket_number.like("TKT-DASH-%"),
            SupportTicket.ticket_status.in_(["RESOLVED", "CLOSED"]),
            SupportTicket.is_deleted == False,
        ).count(),
        "routes": Route.query.filter(
            Route.route_code.like("ROUTE-DASH-%"),
            Route.route_status.in_(["PLANNED", "ACTIVE", "IN_PROGRESS"]),
            Route.is_deleted == False,
        ).count(),
        "vehicles": Vehicle.query.filter(
            Vehicle.plate_number.like("DASH-%"), Vehicle.is_deleted == False,
        ).count(),
        "invoices": (
            Invoice.query.join(Shipment, Invoice.shipment_id == Shipment.id)
            .filter(Shipment.tracking_number.like(PREFIX + "%"),
                    Invoice.is_deleted == False)
            .count()
        ),
    }


def test_seed_twice_is_idempotent_and_fills_every_panel(app):
    """First run creates the pack and passes every item; a second run
    creates zero rows and still passes every item."""
    with app.app_context():
        res1, count1 = seed_dashboard_demo()
        assert res1["status"] in ("success", "already_seeded"), format_report_table(res1)
        assert res1["failures"] == [], format_report_table(res1)
        assert all(it["status"] == "PASS" for it in res1["items"]), format_report_table(res1)

        counts = _pack_counts()
        assert counts["booked"] >= 3
        assert counts["in_transit"] >= 3
        assert counts["delivered"] >= 3
        assert counts["failed"] >= 2
        assert counts["late"] >= 3
        assert counts["failed_to_reschedule"] >= 2
        assert counts["handovers_pending"] >= 3
        assert counts["refunds_pending"] >= 3
        assert counts["cod_today"] >= 3
        assert counts["revenue_today"] >= 2
        assert counts["tickets_open"] >= 2
        assert counts["tickets_resolved"] >= 1
        assert counts["routes"] >= 3
        assert counts["vehicles"] >= 3
        assert counts["invoices"] >= 15

        res2, count2 = seed_dashboard_demo()
        assert res2["status"] == "already_seeded", format_report_table(res2)
        assert count2 == 0
        assert res2["failures"] == [], format_report_table(res2)
        assert _pack_counts() == counts, "second run must not add or remove rows"


def test_verify_helper_passes_after_seed(app):
    """verify_dashboard_demo() re-checks the live DB with the dashboard
    queries and passes once the pack is seeded."""
    with app.app_context():
        seed_dashboard_demo()
        res = verify_dashboard_demo()
        assert res["status"] == "success", format_report_table(res)
        assert res["failures"] == [], format_report_table(res)


def test_admin_dashboard_today_strip_shows_demo_counts(client, app):
    """The admin Today strip shows at least the demo pack's counts."""
    with app.app_context():
        seed_dashboard_demo()
        counts = _pack_counts()
    _login(client, "admin@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    chips = dict(
        (label.strip(), int(count))
        for count, label in re.findall(
            r'class="today-chip[^"]*"[^>]*>\s*<b>(\d+)</b><span>([^<]+)</span>', html
        )
    )
    assert chips["Late parcels"] >= counts["late"] >= 3
    assert chips["Failed to reschedule"] >= counts["failed_to_reschedule"] >= 2
    assert chips["COD deposits to approve"] >= counts["handovers_pending"] >= 3
    assert chips["Pending refund"] >= counts["refunds_pending"] >= 3
    assert "Total shipments" in html
    assert "Bookings this week" in html
    match = re.search(r'<script type="application/json" id="booking-data">(.+?)</script>', html, re.S)
    assert match is not None
    charts = json.loads(match.group(1))
    assert any(d["value"] > 0 for d in charts["7"]["dots"])
    assert any(d["value"] > 0 for d in charts["90"]["dots"])
    client.post("/auth/logout", follow_redirects=True)


def test_driver_my_runs_and_cash_are_nonempty(client, app):
    """The demo driver sees his routes in My Runs and his outstanding
    COD collections in Cash in Hand."""
    with app.app_context():
        seed_dashboard_demo()
        driver = Driver.query.filter_by(is_deleted=False).order_by(Driver.id).first()
        assert driver is not None
        driver_email = driver.employee.user.email
        my_routes = Route.query.filter_by(driver_id=driver.id, is_deleted=False).count()
        assert my_routes >= 3
        cash_rows = CodCollection.query.filter_by(
            collected_by_driver_id=driver.id, collection_status="COLLECTED",
            is_deleted=False,
        ).count()
        assert cash_rows >= 3
    _login(client, driver_email)
    res = client.get("/driver/my-runs")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert "ROUTE-DASH-LHR-01" in html
    assert "ROUTE-DASH-LHR-02" in html
    assert "ROUTE-DASH-KHI-01" in html
    res = client.get("/driver/cash")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert "Cash in Hand (COD)" in html
    assert "Rs." in html
    client.post("/auth/logout", follow_redirects=True)


def test_seed_reports_failure_on_empty_database(tmp_path):
    """Failure path: on a database with schema but no seed data, the
    seeder records FAIL for every item instead of failing silently, and
    both CLI commands exit non-zero."""
    from app import create_app

    empty_app = create_app("testing")
    # A file DB: the in-memory testing DB is shared between app instances
    # in one process, so an empty schema needs its own file to stay empty.
    empty_app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tmp_path}/empty-demo.db"
    try:
        with empty_app.app_context():
            db.create_all()
            res, _count = seed_dashboard_demo()
            assert res["status"] == "partial_failure", format_report_table(res)
            assert res["failures"], "empty DB must produce failures, not silence"
            failed_items = [it for it in res["items"] if it["status"] == "FAIL"]
            assert failed_items, format_report_table(res)
            assert all(it["error"] for it in failed_items), "every FAIL must carry a reason"
            assert any("customer" in (it["error"] or "") for it in failed_items)

            check = verify_dashboard_demo()
            assert check["status"] == "partial_failure", format_report_table(check)
            assert check["failures"], format_report_table(check)

        # NOTE: the session-scoped `app` fixture holds its own app context
        # open for the whole run, so `with_appcontext` inside CLI commands
        # would otherwise keep running under the session app. Invoke the
        # runner inside this app's context so the commands really hit the
        # empty database.
        runner = empty_app.test_cli_runner()
        with empty_app.app_context():
            seeded = runner.invoke(empty_app.cli, ["seed-dashboard-demo", "--confirm"])
            assert seeded.exit_code != 0, seeded.output
            assert "FAIL" in seeded.output
            checked = runner.invoke(empty_app.cli, ["check-dashboard-demo"])
            assert checked.exit_code != 0, checked.output
            assert "FAIL" in checked.output
            dry = runner.invoke(empty_app.cli, ["seed-dashboard-demo", "--dry-run"])
            assert dry.exit_code == 0, dry.output
            assert "DRY_RUN" in dry.output
    finally:
        with empty_app.app_context():
            db.session.remove()
            db.drop_all()


def test_cli_seed_and_check_exit_zero_after_seed(app, runner):
    """On the seeded test DB both CLI commands exit zero and print PASS."""
    with app.app_context():
        seed_dashboard_demo()
    seeded = runner.invoke(app.cli, ["seed-dashboard-demo", "--confirm"])
    assert seeded.exit_code == 0, seeded.output
    assert "PASS" in seeded.output
    checked = runner.invoke(app.cli, ["check-dashboard-demo"])
    assert checked.exit_code == 0, checked.output
    assert "PASS" in checked.output
