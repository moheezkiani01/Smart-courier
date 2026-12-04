"""Tests for unified app-shell sidebar and single page scrollbar."""
import os
import re
from app.models.auth import User


def test_base_html_sidebar_uses_app_shell():
    """Verify base.html uses app-shell / app-side and does not put position-sticky on sidebarMenu."""
    base_html_path = os.path.join("app", "templates", "base.html")
    with open(base_html_path, "r", encoding="utf-8") as f:
        content = f.read()

    assert "app-shell.css" in content
    assert 'class="app-shell"' in content
    assert 'class="app-side"' in content
    assert 'class="app-main"' in content
    sidebar_nav_match = re.search(r'<nav[^>]*id="sidebarMenu"[^>]*>([\s\S]*?)</nav>', content)
    assert sidebar_nav_match is not None, "sidebarMenu not found in base.html"
    assert "position-sticky" not in sidebar_nav_match.group(1)


def test_app_shell_css_single_unified_scrollbar():
    """Verify app-shell.css provides independent desktop scroll panes for sidebar and main content."""
    with open(os.path.join("app", "static", "css", "app-shell.css"), "r", encoding="utf-8") as f:
        shell_css = f.read()
    assert ".app-shell{" in shell_css
    assert ".app-side{" in shell_css
    assert ".kpi-grid{" in shell_css
    assert "height:100vh;overflow:hidden" in shell_css
    assert ".app-side{height:100%;overflow:hidden}" in shell_css
    assert ".app-main{height:100%;overflow-y:auto;overscroll-behavior:contain}" in shell_css

    with open(os.path.join("app", "static", "css", "modern-ui.css"), "r", encoding="utf-8") as f:
        css = f.read()
    assert "html {" in css
    assert "overflow-y: auto" in css
    assert "overflow-y: visible" in css
    assert "main:not(.app-main)" in css


def test_dashboard_renders_single_document_flow(client, app):
    """Verify rendered dashboards render cleanly in app-shell layout."""
    client.post("/auth/logout", follow_redirects=True)
    login_res = client.post("/auth/login", data={"email": "admin@smartcourier.pk", "password": "AdminPass@1234"}, follow_redirects=True)
    assert login_res.status_code == 200

    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")

    assert 'id="sidebarMenu"' in html
    assert 'class="app-main"' in html
    assert "position-sticky pt-2" not in html
    assert html.index("Bookings this week") < html.index("Recent shipments")
    assert html.index("Delivery status") < html.index("Recent shipments")
    client.post("/auth/logout", follow_redirects=True)

    # Customer dashboard: same shell, SS2 content, no admin chart.
    login_res = client.post("/auth/login", data={"email": "customer@smartcourier.pk", "password": "AdminPass@1234"}, follow_redirects=True)
    assert login_res.status_code == 200
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert 'id="sidebarMenu"' in html
    assert 'class="app-main"' in html
    assert "Parcels in progress" in html
    assert "Bookings this week" not in html
    client.post("/auth/logout", follow_redirects=True)
