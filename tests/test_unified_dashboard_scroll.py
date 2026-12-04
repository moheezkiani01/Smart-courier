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
    assert "height:calc(100vh - 56px);overflow:hidden" in shell_css
    assert ".app-side{height:100%;overflow-y:auto}" in shell_css
    assert ".app-main{height:100%;overflow-y:auto;overscroll-behavior:contain}" in shell_css

    with open(os.path.join("app", "static", "css", "modern-ui.css"), "r", encoding="utf-8") as f:
        css = f.read()
    assert "html {" in css
    assert "overflow-y: auto" in css
    assert "overflow-y: visible" in css
    assert "main:not(.app-main)" in css


def test_dashboard_renders_single_document_flow(client, app):
    """Verify rendered dashboard page renders cleanly in app-shell layout."""
    with app.app_context():
        user = User.query.filter_by(email="customer@smartcourier.pk").first()
        assert user is not None
        user.set_password("CustomerPass@1234")
        from app.extensions import db
        db.session.commit()

    login_res = client.post("/auth/login", data={"email": "customer@smartcourier.pk", "password": "CustomerPass@1234"}, follow_redirects=True)
    assert login_res.status_code == 200

    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")

    assert 'id="sidebarMenu"' in html
    assert 'class="app-main"' in html
    assert "position-sticky pt-2" not in html
    assert html.index("Shipment activity (7 days)") < html.index("Recent shipments")
    assert html.index("Delivery status breakdown") < html.index("Recent shipments")
    client.post("/auth/logout", follow_redirects=True)
