"""Tests for multi-branch isolation, Super Admin user CRUD, 56-table coverage, and customer feedback."""
import pytest
from app.extensions import db
from app.models.auth import User
from app.models.catalog import Customer
from app.models.dispatch import Driver, Route
from app.models.finance import Invoice
from app.models.organization import Branch, Employee
from app.models.shipments import Shipment
from app.models.support import CustomerFeedback
from app.services.branch_staff_seed_service import seed_branch_staff
from app.services.shipment_service import ShipmentService


@pytest.fixture(scope="module", autouse=True)
def ensure_multi_branch_data(app):
    """Ensure all 3 branch managers, staff, and Pakistani sample data exist."""
    with app.app_context():
        seed_branch_staff()


def _login(client, email, password="AdminPass@1234"):
    client.post("/auth/logout", follow_redirects=True)
    res = client.post("/auth/login", data={"email": email, "password": password}, follow_redirects=True)
    assert res.status_code == 200
    return res


def test_karachi_manager_shipments_exclude_lahore_only(client, app):
    """1. Karachi manager's /shipments/ contains no Lahore-only (LHR->ISB) shipment."""
    with app.app_context():
        lhr = Branch.query.filter_by(code="BR-LHR-01").first()
        isb = Branch.query.filter_by(code="BR-ISB-01").first()
        cust = Customer.query.filter_by(is_deleted=False).first()
        admin = User.query.filter_by(email="admin@smartcourier.pk").first()
        sh = ShipmentService.book_shipment(
            customer_id=cust.id,
            origin_branch_id=lhr.id,
            destination_branch_id=isb.id,
            service_type_id=1,
            parcel_category_id=1,
            packaging_type_id=1,
            sender_data={"name": "Lahore Only", "phone": "03001111111", "zone_id": 1, "line1": "Gulberg", "city": "Lahore"},
            recipient_data={"name": "Isb Only", "phone": "03002222222", "zone_id": 3, "line1": "F-7", "city": "Islamabad"},
            items_data=[{"description": "LHR-ISB Box", "quantity": 1, "weight_grams": 500, "declared_value_paisa": 10000}],
            actor_user_id=admin.id,
        )
        lhr_isb_tn = sh.tracking_number

    _login(client, "karachi.manager@smartcourier.pk")
    res = client.get("/shipments/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert lhr_isb_tn not in html
    assert "PK-TRK-KHI-9001" in html
    client.post("/auth/logout", follow_redirects=True)


def test_karachi_manager_cannot_edit_lahore_branch(client, app):
    """2. Karachi manager POST /admin/branches/<lahore>/edit returns 403."""
    with app.app_context():
        lhr = Branch.query.filter_by(code="BR-LHR-01").first()
        lhr_id = lhr.id

    _login(client, "karachi.manager@smartcourier.pk")
    res = client.post(f"/admin/branches/{lhr_id}/edit", data={
        "code": "BR-LHR-01",
        "name": "Tampered",
        "city": "Lahore",
        "address_line": "Tampered Address",
    })
    assert res.status_code == 403
    client.post("/auth/logout", follow_redirects=True)


def test_lahore_booking_agent_cannot_book_karachi_origin(client, app):
    """3. Lahore booking agent cannot book with a Karachi origin (rejected, not silently changed)."""
    with app.app_context():
        khi = Branch.query.filter_by(code="BR-KHI-01").first()
        lhr = Branch.query.filter_by(code="BR-LHR-01").first()
        cust = Customer.query.filter_by(is_deleted=False).first()
        khi_id, lhr_id, cust_id = khi.id, lhr.id, cust.id

    _login(client, "booking.lahore@smartcourier.pk")
    get_res = client.get("/shipments/new")
    assert get_res.status_code == 200
    html = get_res.get_data(as_text=True)
    assert lhr.name in html

    before_count = Shipment.query.count() if False else None
    with app.app_context():
        before_count = Shipment.query.count()

    post_res = client.post("/shipments/new", data={
        "customer_id": cust_id,
        "origin_branch_id": khi_id,
        "destination_branch_id": lhr_id,
        "service_type_id": 1,
        "parcel_category_id": 1,
        "packaging_type_id": 1,
        "sender_name": "Sender",
        "sender_phone": "03001112233",
        "sender_zone_id": 2,
        "sender_line1": "Clifton",
        "sender_city": "Karachi",
        "recipient_name": "Recipient",
        "recipient_phone": "03004445566",
        "recipient_zone_id": 1,
        "recipient_line1": "Gulberg",
        "recipient_city": "Lahore",
        "item_description": "Test",
        "item_quantity": 1,
        "weight_grams": 500,
    })
    assert post_res.status_code in (200, 403)
    with app.app_context():
        assert Shipment.query.count() == before_count
    client.post("/auth/logout", follow_redirects=True)


def test_lahore_dispatcher_routes_exclude_karachi(client):
    """4. Lahore dispatcher's /dispatch/routes shows no Karachi route."""
    _login(client, "dispatcher.lahore@smartcourier.pk")
    res = client.get("/dispatch/routes")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "PK-RT-KHI-9001" not in html
    assert "PK-RT-LHR-9003" in html
    client.post("/auth/logout", follow_redirects=True)


def test_karachi_finance_cannot_open_lahore_only_invoice(client, app):
    """5. Karachi finance officer cannot open a Lahore-only (LHR->ISB) invoice -> 403."""
    with app.app_context():
        lhr = Branch.query.filter_by(code="BR-LHR-01").first()
        isb = Branch.query.filter_by(code="BR-ISB-01").first()
        sh = Shipment.query.filter_by(origin_branch_id=lhr.id, destination_branch_id=isb.id, is_deleted=False).first()
        assert sh is not None and sh.invoice is not None
        inv_id = sh.invoice.id

    _login(client, "finance.karachi@smartcourier.pk")
    res = client.get(f"/finance/invoices/{inv_id}")
    assert res.status_code == 403
    client.post("/auth/logout", follow_redirects=True)


def test_super_admin_sees_all_three_branches(client):
    """6. Super Admin sees all three branches in /admin/branches, routes, and shipments."""
    _login(client, "admin@smartcourier.pk")
    res_b = client.get("/admin/branches")
    assert res_b.status_code == 200
    html_b = res_b.get_data(as_text=True)
    assert "BR-LHR-01" in html_b
    assert "BR-KHI-01" in html_b
    assert "BR-ISB-01" in html_b

    res_r = client.get("/dispatch/routes")
    assert res_r.status_code == 200
    html_r = res_r.get_data(as_text=True)
    assert "PK-RT-KHI-9001" in html_r
    assert "PK-RT-LHR-9003" in html_r
    client.post("/auth/logout", follow_redirects=True)


def test_super_admin_creates_driver_and_customer_and_handles_duplicate(client, app):
    """7 & 8. Super Admin creates DRIVER (Driver row), CUSTOMER (Customer row, no Employee), and rejects duplicate email."""
    with app.app_context():
        lhr = Branch.query.filter_by(code="BR-LHR-01").first()
        lhr_id = lhr.id

    _login(client, "admin@smartcourier.pk")

    # Role CUSTOMER -> Customer row exists, no Employee row
    res_c = client.post("/admin/users/new", data={
        "full_name": "Created By Admin Customer",
        "email": "admin.created.cust@smartcourier.pk",
        "phone": "03009998877",
        "password": "StrongPass@123",
        "role_code": "CUSTOMER",
    }, follow_redirects=True)
    assert res_c.status_code == 200
    with app.app_context():
        u = User.query.filter_by(email="admin.created.cust@smartcourier.pk").first()
        assert u is not None
        assert u.has_role("CUSTOMER")
        assert u.customer is not None
        assert u.employee is None

    # Role DRIVER -> Driver profile exists
    res_d = client.post("/admin/users/new", data={
        "full_name": "Created By Admin Driver",
        "email": "admin.created.drv@smartcourier.pk",
        "phone": "03008887766",
        "password": "StrongPass@123",
        "role_code": "DRIVER",
        "primary_branch_id": lhr_id,
        "employee_no": "EMP-9801",
        "job_title": "Delivery Driver",
        "license_number": "LHR-DL-9801",
        "license_expires_on": "2029-01-01",
    }, follow_redirects=True)
    assert res_d.status_code == 200
    with app.app_context():
        ud = User.query.filter_by(email="admin.created.drv@smartcourier.pk").first()
        assert ud is not None and ud.employee is not None
        assert Driver.query.filter_by(employee_id=ud.employee.id).first() is not None

    # Duplicate email -> form error, no 500
    res_dup = client.post("/admin/users/new", data={
        "full_name": "Dup User",
        "email": "admin.created.cust@smartcourier.pk",
        "password": "StrongPass@123",
        "role_code": "CUSTOMER",
    })
    assert res_dup.status_code == 200
    assert "This email is already registered." in res_dup.get_data(as_text=True)
    client.post("/auth/logout", follow_redirects=True)


def test_super_admin_edits_user_role_resets_password_and_reactivates(client, app):
    """9. Super Admin changes a user's role, resets password, and reactivates user."""
    with app.app_context():
        lhr = Branch.query.filter_by(code="BR-LHR-01").first()
        lhr_id = lhr.id

    _login(client, "admin@smartcourier.pk")
    client.post("/admin/users/new", data={
        "full_name": "Role Switch Staff",
        "email": "roleswitch@smartcourier.pk",
        "phone": "03217776655",
        "password": "OldPassword@123",
        "role_code": "BOOKING_AGENT",
        "primary_branch_id": lhr_id,
        "employee_no": "EMP-9802",
        "job_title": "Booking Agent",
    }, follow_redirects=True)

    with app.app_context():
        u = User.query.filter_by(email="roleswitch@smartcourier.pk").first()
        uid = u.id

    # Change role to FINANCE_OFFICER
    edit_res = client.post(f"/admin/users/{uid}/edit", data={
        "full_name": "Role Switch Staff",
        "phone": "03217776655",
        "role_code": "FINANCE_OFFICER",
        "primary_branch_id": lhr_id,
        "job_title": "Finance Officer",
    }, follow_redirects=True)
    assert edit_res.status_code == 200

    # Reset password
    rp_res = client.post(f"/admin/users/{uid}/reset-password", data={
        "new_password": "NewPassword@456",
    }, follow_redirects=True)
    assert rp_res.status_code == 200

    # Deactivate & reactivate
    client.post(f"/admin/users/{uid}/deactivate", follow_redirects=True)
    with app.app_context():
        assert User.query.get(uid).is_deleted is True
    client.post(f"/admin/users/{uid}/reactivate", follow_redirects=True)
    with app.app_context():
        assert User.query.get(uid).is_deleted is False

    # Log in with new password and see Finance menu
    _login(client, "roleswitch@smartcourier.pk", "NewPassword@456")
    dash = client.get("/")
    assert dash.status_code == 200
    assert "COD" in dash.get_data(as_text=True)
    client.post("/auth/logout", follow_redirects=True)


def test_all_60_tables_have_at_least_three_rows(app):
    """10. Every one of the 60 business tables has >= 3 rows after seeding."""
    from sqlalchemy import text
    with app.app_context():
        low = []
        for name in sorted(db.metadata.tables):
            cnt = db.session.execute(text(f'SELECT COUNT(*) FROM "{name}"')).scalar()
            if cnt < 3:
                low.append((name, cnt))
        assert len(db.metadata.tables) == 60
        assert low == [], f"Tables below 3 rows: {low}"


def test_customer_feedback_submit_edit_and_branch_scoped_read(client, app):
    """Verify 56th table CustomerFeedback create, edit, and Support/BM branch-scoped read."""
    with app.app_context():
        cust_user = User.query.filter_by(email="customer@smartcourier.pk").first()
        sh = Shipment.query.filter_by(
            customer_id=cust_user.customer.id,
            shipment_status="DELIVERED",
            is_deleted=False,
        ).first()
        if not sh:
            sh = Shipment.query.filter_by(customer_id=cust_user.customer.id, is_deleted=False).first()
            sh.shipment_status = "DELIVERED"
            db.session.commit()
        CustomerFeedback.query.filter_by(shipment_id=sh.id).delete()
        db.session.commit()
        sh_id = sh.id

    # Non-owner / staff gets 403
    _login(client, "lahore.manager@smartcourier.pk")
    assert client.post(f"/shipments/{sh_id}/feedback", data={"rating": 5, "comment": "Staff"}).status_code == 403

    # Owning customer submits and edits rating
    _login(client, "customer@smartcourier.pk")
    r1 = client.post(f"/shipments/{sh_id}/feedback", data={"rating": 4, "comment": "Good service"}, follow_redirects=True)
    assert r1.status_code == 200
    assert "Thank you for rating your delivery" in r1.get_data(as_text=True)

    r2 = client.post(f"/shipments/{sh_id}/feedback", data={"rating": 5, "comment": "Updated: excellent!"}, follow_redirects=True)
    assert r2.status_code == 200
    assert "updated" in r2.get_data(as_text=True).lower()

    # Support agent / Branch Manager reads feedback
    _login(client, "support@smartcourier.pk")
    fb_res = client.get("/support/feedback")
    assert fb_res.status_code == 200
    assert "Updated: excellent!" in fb_res.get_data(as_text=True)
    client.post("/auth/logout", follow_redirects=True)
