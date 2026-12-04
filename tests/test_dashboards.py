"""Tests for the SS1 admin (Operations Overview) and SS2 customer
(My Parcels) dashboards: real scoped data, sidebar shell, no hardcoded
screenshot figures, and no customer data leaks."""
import json
import re
from datetime import date, datetime, timedelta

from app.extensions import db
from app.models.catalog import Customer
from app.models.finance import CodHandover, Invoice, Refund
from app.models.shipments import Shipment


def login_as(client, email, password="AdminPass@1234"):
    client.post("/auth/logout", follow_redirects=True)
    res = client.post("/auth/login", data={"email": email, "password": password}, follow_redirects=True)
    assert res.status_code == 200
    return res


def test_admin_dashboard_shows_ss1_sections(client):
    """Super Admin dashboard has the SS1 layout: 4-item Today strip, KPI
    sparklines, bookings line chart with 7/30/90 toggle, donut, recent
    shipments, branch on-time rate, and today's money figures."""
    login_as(client, "admin@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")

    assert "Operations Overview" in html
    assert "Late parcels" in html
    assert "Failed to reschedule" in html
    assert "COD deposits to approve" in html
    assert "Pending refund" in html
    assert "Total shipments" in html
    assert "Failed deliveries" in html
    assert "Bookings this week" in html
    assert "sc-line-chart" in html
    assert 'data-chart-days="30"' in html
    assert 'data-chart-days="90"' in html
    assert "Delivery status" in html
    assert "sc-donut" in html
    assert "Recent shipments" in html
    assert "Branch on-time rate" in html
    assert "Revenue today" in html
    assert "COD collected" in html
    assert "Out for delivery" in html or "Delivered" in html

    # No screenshot figures are hardcoded into the page.
    assert "1,284" not in html
    assert "486,250" not in html
    assert "212,400" not in html

    # Booking chart data is embedded JSON with all three ranges.
    match = re.search(r'<script type="application/json" id="booking-data">(.+?)</script>', html, re.S)
    assert match is not None
    charts = json.loads(match.group(1))
    assert set(charts.keys()) == {"7", "30", "90"}
    assert len(charts["7"]["dots"]) == 7
    assert len(charts["30"]["dots"]) == 30
    assert len(charts["90"]["dots"]) >= 12
    client.post("/auth/logout", follow_redirects=True)


def test_admin_today_strip_counts_match_database(client, app):
    """The four SS1 Today-strip counts equal the scoped database queries."""
    login_as(client, "admin@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    chips = dict(
        (label.strip(), int(count))
        for count, label in re.findall(
            r'class="today-chip[^"]*"[^>]*>\s*<b>(\d+)</b><span>([^<]+)</span>', html
        )
    )
    assert set(chips) == {
        "Late parcels",
        "Failed to reschedule",
        "COD deposits to approve",
        "Pending refund",
    }
    with app.app_context():
        today = date.today()
        late = Shipment.query.filter(
            Shipment.is_deleted == False,
            Shipment.promised_delivery_date.isnot(None),
            Shipment.promised_delivery_date < today,
            Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED", "RETURNED_TO_SENDER"]),
        ).count()
        failed = Shipment.query.filter_by(
            shipment_status="DELIVERY_FAILED", is_deleted=False
        ).count()
        cod = CodHandover.query.filter_by(
            handover_status="PENDING_APPROVAL", is_deleted=False
        ).count()
        refunds = Refund.query.filter_by(refund_status="PENDING", is_deleted=False).count()
    assert chips["Late parcels"] == late
    assert chips["Failed to reschedule"] <= failed
    assert chips["COD deposits to approve"] == cod
    assert chips["Pending refund"] == refunds
    client.post("/auth/logout", follow_redirects=True)


def test_sidebar_shell_has_no_top_navbar(client):
    """Signed-in users get the full-height navy sidebar (logo + user card)
    and no top navbar."""
    login_as(client, "admin@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert "app-topbar" not in html
    assert "side-logo" in html
    assert "side-user" in html
    assert "Smart" in html and "Courier" in html
    assert "Overview" in html
    assert "Operations" in html
    assert "Finance" in html
    assert "Admin" in html
    client.post("/auth/logout", follow_redirects=True)


def test_customer_dashboard_shows_ss2_sections(client):
    """Customer dashboard has the SS2 greeting banner, parcel timeline
    cards, and the right-rail balance / quick-action / rate / track cards,
    inside the same sidebar shell as the admin dashboard."""
    login_as(client, "customer@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")

    assert "Welcome back" in html
    assert "Assalam o Alaikum" not in html
    assert "Parcels in progress" in html
    assert "sc-cust-banner" in html
    assert "sc-timeline" in html
    assert "Balance due" in html
    assert "Pay or view invoice" in html
    assert "Quick actions" in html
    assert "Reschedule" in html
    assert "Saved addresses" in html
    assert "My invoices" in html
    assert "Get support" in html
    assert "Rate your delivery" in html
    assert "Track a parcel" in html
    assert "My Parcels" in html

    # Customer never sees the admin dashboard or its money figures.
    assert "Operations Overview" not in html
    assert "Bookings this week" not in html
    assert "Revenue today" not in html

    # No OTP is ever displayed (the model only stores a hash).
    assert "OTP" not in html
    client.post("/auth/logout", follow_redirects=True)


def test_customer_dashboard_only_shows_own_parcels(client, app):
    """A customer dashboard lists only that customer's tracking numbers."""
    with app.app_context():
        me = Customer.query.filter_by(email="customer@smartcourier.pk").first()
        assert me is not None
        # Mirror the route: active parcels, newest first, limit 5.
        mine = [
            s.tracking_number
            for s in Shipment.query.filter_by(customer_id=me.id, is_deleted=False)
            .filter(
                Shipment.shipment_status.notin_(
                    ["DELIVERED", "CANCELLED", "RETURNED_TO_SENDER"]
                )
            )
            .order_by(Shipment.booked_at.desc())
            .limit(5)
            .all()
        ]
        other = (
            Shipment.query.filter(
                Shipment.customer_id != me.id, Shipment.is_deleted == False
            )
            .order_by(Shipment.id)
            .first()
        )
    login_as(client, "customer@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    if other is not None:
        assert other.tracking_number not in html
    for tracking in mine:
        assert tracking in html
    client.post("/auth/logout", follow_redirects=True)


def test_customer_balance_due_matches_issued_invoices(client, app):
    """The customer banner balance equals the sum due on ISSUED invoices."""
    with app.app_context():
        me = Customer.query.filter_by(email="customer@smartcourier.pk").first()
        due = sum(
            inv.amount_due_paisa
            for inv in Invoice.query.filter_by(
                customer_id=me.id, invoice_status="ISSUED", is_deleted=False
            ).all()
        )
    login_as(client, "customer@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert f"Rs. {due / 100:,.2f}" in html
    client.post("/auth/logout", follow_redirects=True)


def test_staff_roles_keep_admin_dashboard(client):
    """Other staff roles still render the admin-style dashboard with their
    role-scoped row-2 cards and Today strip."""
    for email, card in [
        ("lahore.manager@smartcourier.pk", "Paid revenue"),
        ("booking.lahore@smartcourier.pk", "Rate calculator"),
        ("hub.lahore@smartcourier.pk", "At sorting hubs"),
        ("dispatcher.lahore@smartcourier.pk", "Fleet vehicles"),
        ("driver1@smartcourier.pk", "Pending stops"),
        ("finance@smartcourier.pk", "Paid revenue"),
        ("support@smartcourier.pk", "Resolved cases"),
    ]:
        login_as(client, email)
        res = client.get("/")
        assert res.status_code == 200, f"Dashboard failed for {email}"
        html = res.data.decode("utf-8")
        assert "Operations Overview" in html
        assert card in html, f"Missing '{card}' for {email}"
        client.post("/auth/logout", follow_redirects=True)


def test_customer_greeting_is_welcome_back(client):
    """The customer banner greets with 'Welcome back', never the old
    'Assalam o Alaikum' greeting."""
    login_as(client, "customer@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert "Welcome back" in html
    assert "Assalam o Alaikum" not in html
    client.post("/auth/logout", follow_redirects=True)


def test_customer_parcel_card_class_is_not_the_login_card(client):
    """The dashboard parcel card uses the renamed .sc-cust-parcel class.
    The bare .sc-parcel-card class belongs to the login hero only and must
    never appear in dashboard HTML — it carried absolute positioning that
    floated the card out of the main column."""
    login_as(client, "customer@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert "sc-cust-parcel" in html
    assert "sc-parcel-card" not in html
    assert "sc-cust-parcel-track" in html
    client.post("/auth/logout", follow_redirects=True)


def test_login_parcel_card_css_is_scoped_to_login_hero():
    """modern-ui.css may only style .sc-parcel-card inside the login hero,
    so it can never leak absolute positioning onto a dashboard again."""
    import os

    css_path = os.path.join(
        os.path.dirname(__file__), "..", "app", "static", "css", "modern-ui.css"
    )
    with open(css_path, encoding="utf-8") as fh:
        css = fh.read()
    assert ".sc-login-hero .sc-parcel-card" in css
    for line in css.splitlines():
        if "sc-parcel-card" in line:
            assert ".sc-login-hero .sc-parcel-card" in line, line


def test_customer_parcel_renders_inside_main_column(client, app):
    """At least one active parcel renders inside the main column markup:
    its tracking number appears after 'Parcels in progress' and before the
    right rail — not only in a floating element elsewhere on the page."""
    with app.app_context():
        me = Customer.query.filter_by(email="customer@smartcourier.pk").first()
        mine = [
            s.tracking_number
            for s in Shipment.query.filter_by(customer_id=me.id, is_deleted=False)
            .filter(
                Shipment.shipment_status.notin_(
                    ["DELIVERED", "CANCELLED", "RETURNED_TO_SENDER"]
                )
            )
            .order_by(Shipment.booked_at.desc())
            .limit(5)
            .all()
        ]
    assert mine, "seed customer should have active parcels for this check"
    login_as(client, "customer@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    head = html.index("Parcels in progress")
    rail = html.index("sc-cust-rail")
    for tracking in mine:
        pos = html.index(tracking)
        assert head < pos < rail, f"{tracking} is not inside the main column"
    client.post("/auth/logout", follow_redirects=True)


def test_admin_branch_panel_fills_when_no_on_time_rate(client):
    """The branch panel always shows something real: either on-time rates
    or, when no branch qualifies for a rate, the honest per-branch
    delivered counts instead of an empty white box. Tracking numbers and
    charges never wrap mid-value in either case."""
    login_as(client, "admin@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert "Branch on-time rate" in html
    assert ("Deliveries by branch" in html) or ("%" in html and "sc-branch-fill" in html)
    assert 'class="sc-nowrap sc-track"' in html
    assert 'class="text-end fw-semibold sc-nowrap"' in html
    client.post("/auth/logout", follow_redirects=True)


def test_sidebar_user_card_carries_full_name_title(client):
    """The sidebar user name carries its full name as a title tooltip, so a
    long name is never silently cut off."""
    login_as(client, "admin@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert 'title="Super Admin"' in html
    client.post("/auth/logout", follow_redirects=True)


def _path_y_values(path):
    """All y coordinates in an SVG path (the numbers after each comma)."""
    return [float(v) for v in re.findall(r",(-?\d+(?:\.\d+)?)", path)]


def test_chart_line_never_dips_below_zero():
    """Regression: the bookings line must never go below the 0 baseline.

    The old plain Catmull-Rom spline overshot between a 0 week and a busy
    week, so the 90-day line dipped below 0 around 01 Nov and 15 Nov.
    Control points are now clamped to each segment, so every point of the
    line and area stays between the top of the plot and the baseline."""
    from app.blueprints.main.routes import _sparkline_path, _svg_line_series

    # Alternating empty / busy weeks, like the live 90-day series.
    points = [
        {"label": lab, "date": lab, "value": val}
        for lab, val in zip(
            ["25 Oct", "01 Nov", "08 Nov", "15 Nov", "22 Nov", "29 Nov",
             "06 Dec", "13 Dec", "20 Dec", "27 Dec", "03 Jan", "10 Jan", "17 Jan"],
            [0, 4, 0, 3, 0, 5, 0, 2, 0, 1, 0, 4, 0],
        )
    ]
    series = _svg_line_series(points)
    baseline = series["baseline_y"]
    assert _path_y_values(series["path"])
    assert max(_path_y_values(series["path"])) <= baseline + 0.05
    assert max(_path_y_values(series["area"])) <= baseline + 0.05
    assert min(_path_y_values(series["path"])) >= 14 - 0.05
    assert all(d["y"] <= baseline for d in series["dots"])

    # Sparklines use the same smoother: also never below their floor.
    spark = _sparkline_path([0, 4, 0, 3, 0, 5, 0])
    assert max(_path_y_values(spark)) <= 36 + 0.05


def test_live_booking_charts_never_dip_below_zero(client):
    """Every chart range embedded in the live admin page stays on or
    above its 0 baseline."""
    login_as(client, "admin@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    match = re.search(r'<script type="application/json" id="booking-data">(.+?)</script>', html, re.S)
    assert match is not None
    charts = json.loads(match.group(1))
    for days, series in charts.items():
        baseline = series["baseline_y"]
        assert max(_path_y_values(series["path"])) <= baseline + 0.05, days
        assert max(_path_y_values(series["area"])) <= baseline + 0.05, days
        assert all(d["y"] <= baseline for d in series["dots"]), days
    client.post("/auth/logout", follow_redirects=True)
