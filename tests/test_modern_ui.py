import pytest
from app.models.auth import User

def login_as(client, email, password="AdminPass@1234"):
    client.post("/auth/logout", follow_redirects=True)
    res = client.post("/auth/login", data={"email": email, "password": password}, follow_redirects=True)
    assert res.status_code == 200
    return res

def test_modern_login_page_renders_split_layout(client):
    """Verify modern login page renders with split hero, redesigned card, and no quick-login."""
    client.post("/auth/logout", follow_redirects=True)
    res = client.get("/auth/login")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert "lx-page" in html
    assert "lx-hero" in html
    assert "lx-panel" in html
    assert "lx-card" in html
    assert "Book. Track." in html
    assert "Welcome back" in html
    assert "name=\"email\"" in html or "id=\"email\"" in html
    assert "name=\"password\"" in html or "id=\"password\"" in html
    assert "modern-ui.css" in html
    assert "login-pro.css" in html
    assert "quick-login" not in html
    assert "QUICK LOGIN — NO PASSWORD" not in html

    css_res = client.get("/static/css/login-pro.css")
    assert css_res.status_code == 200
    assert b"@keyframes" not in css_res.data

    ql_res = client.post("/auth/quick-login", data={"email": "admin@smartcourier.pk"})
    assert ql_res.status_code == 404

def test_customer_dashboard_renders_modern_charts(client):
    """Verify customer dashboard renders weekly bar chart, donut status chart, and quick actions."""
    login_as(client, "customer@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert "sc-dashboard" in html
    assert "My Parcel Dashboard" in html
    assert "sc-week-chart" in html
    assert "sc-donut" in html
    assert "Outstanding Balance Due" in html
    assert "My Support Tickets" in html
    assert "Book a Parcel" in html
    client.post("/auth/logout", follow_redirects=True)

def test_admin_dashboard_renders_operational_charts(client):
    """Verify admin dashboard renders operational overview with all stat cards and activity."""
    login_as(client, "admin@smartcourier.pk")
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert "Operational Overview" in html
    assert "Total Bookings" in html
    assert "In Transit" in html
    assert "Delivered" in html
    assert "Delivery Failed" in html
    assert "sc-week-chart" in html
    assert "sc-donut" in html
    assert "Paid Invoice Revenue" in html
    assert "Recent System Audit Log" in html
    assert "Sorting Hubs" in html
    client.post("/auth/logout", follow_redirects=True)


def test_all_nine_roles_render_role_tailored_dashboard(client):
    """Verify every role from Customer to Super Admin renders its scoped dashboard cleanly."""
    role_expectations = [
        ("admin@smartcourier.pk", "Super Administrator", "Recent System Audit Log"),
        ("lahore.manager@smartcourier.pk", "Branch Manager", "Pending Pickup Queue"),
        ("booking.lahore@smartcourier.pk", "Booking Desk Agent", "Customer Accounts"),
        ("hub.lahore@smartcourier.pk", "Hub Operator", "Active Inter-Hub Transfers"),
        ("dispatcher.lahore@smartcourier.pk", "Fleet Dispatcher", "Active Dispatch Routes"),
        ("driver1@smartcourier.pk", "Delivery Driver", "My Delivery Routes"),
        ("finance@smartcourier.pk", "Finance Officer", "Receivables &amp; Invoices"),
        ("support@smartcourier.pk", "Support Agent", "Support Ticket Queue"),
        ("customer@smartcourier.pk", "Customer Portal", "My Invoices"),
    ]
    for email, expected_pill, expected_panel in role_expectations:
        login_as(client, email)
        res = client.get("/")
        assert res.status_code == 200, f"Dashboard failed for {email}"
        html = res.data.decode("utf-8")
        assert expected_pill in html, f"Missing role pill '{expected_pill}' for {email}"
        assert expected_panel in html, f"Missing role panel '{expected_panel}' for {email}"
        if email != "admin@smartcourier.pk":
            assert "Recent System Audit Log" not in html
        client.post("/auth/logout", follow_redirects=True)
