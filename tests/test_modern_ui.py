import pytest
from app.models.auth import User


def login_as(client, email, password="AdminPass@1234"):
    client.post("/auth/logout", follow_redirects=True)
    res = client.post("/auth/login", data={"email": email, "password": password}, follow_redirects=True)
    assert res.status_code == 200
    return res


def test_modern_login_page_renders_split_layout(client):
    """Verify clean static login page renders without animations, navbar/footer, or quick-login."""
    client.post("/auth/logout", follow_redirects=True)
    res = client.get("/auth/login")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert 'class="auth"' in html
    assert 'class="auth-brand"' in html
    assert 'class="auth-pane"' in html
    assert 'class="card-login"' in html
    assert "Every parcel. Every city." in html
    assert "Sign in" in html
    assert 'name="email"' in html or 'id="email"' in html
    assert 'name="password"' in html or 'id="password"' in html
    assert "auth.css" in html
    assert "<nav" not in html
    assert "56 Relational Tables" not in html
    assert "Relational Engine Active" not in html
    assert "quick-login" not in html
    assert "QUICK LOGIN — NO PASSWORD" not in html

    css_res = client.get("/static/css/auth.css")
    assert css_res.status_code == 200
    assert b"@keyframes" not in css_res.data

    ql_res = client.post("/auth/quick-login", data={"email": "admin@smartcourier.pk"})
    assert ql_res.status_code == 404


def test_customer_dashboard_renders_modern_charts(client):
    """Verify customer dashboard renders the SS2 greeting banner, parcel
    timeline cards, and right-rail balance / quick-action cards."""
    login_as(client, "customer@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert "sc-dashboard" in html
    assert "My Parcels" in html
    assert "Welcome back" in html
    assert "Assalam o Alaikum" not in html
    assert "Parcels in progress" in html
    assert "sc-cust-banner" in html
    assert "sc-timeline" in html
    assert "Balance due" in html
    assert "Quick actions" in html
    assert "Rate your delivery" in html
    assert "Track a parcel" in html
    assert "Book a Parcel" in html
    client.post("/auth/logout", follow_redirects=True)


def test_admin_dashboard_renders_operational_charts(client):
    """Verify admin dashboard renders uniform KPI rows, 8-tile glance grid, and charts."""
    login_as(client, "admin@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert "Operations Overview" in html
    assert "Total shipments" in html
    assert "In transit" in html
    assert "Delivered" in html
    assert "Failed" in html
    assert "sc-line-chart" in html
    assert "Bookings this week" in html
    assert "Branch on-time rate" in html
    assert "Late parcels" in html
    assert "sc-donut" in html
    assert "Paid revenue" in html
    assert "Network at a glance" in html
    client.post("/auth/logout", follow_redirects=True)


def test_all_nine_roles_render_role_tailored_dashboard(client):
    """Verify every role from Customer to Super Admin renders uniform 4-card rows cleanly."""
    role_expectations = [
        ("admin@smartcourier.pk", "Operations Overview", "Network at a glance"),
        ("lahore.manager@smartcourier.pk", "Operations Overview", "Branch at a glance"),
        ("booking.lahore@smartcourier.pk", "Operations Overview", "Rate calculator"),
        ("hub.lahore@smartcourier.pk", "Operations Overview", "At sorting hubs"),
        ("dispatcher.lahore@smartcourier.pk", "Operations Overview", "Fleet vehicles"),
        ("driver1@smartcourier.pk", "Operations Overview", "Pending stops"),
        ("finance@smartcourier.pk", "Operations Overview", "Paid revenue"),
        ("support@smartcourier.pk", "Operations Overview", "Resolved cases"),
        ("customer@smartcourier.pk", "My Parcels", "Balance due"),
    ]
    for email, heading, expected_card in role_expectations:
        login_as(client, email)
        res = client.get("/")
        assert res.status_code == 200, f"Dashboard failed for {email}"
        html = res.data.decode("utf-8")
        assert heading in html
        assert expected_card in html, f"Missing '{expected_card}' for {email}"
        client.post("/auth/logout", follow_redirects=True)
