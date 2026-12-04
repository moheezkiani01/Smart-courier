"""Comprehensive automated tests for Tracking Search, Refunds Workflow, and Invoice Printing / CSV Export."""
import csv
import io
from datetime import datetime, timedelta
import pytest

from app.extensions import db
from app.models.auth import User
from app.models.catalog import Customer, ParcelCategory, PackagingType, ServiceType
from app.models.finance import Invoice, Payment, Refund
from app.models.organization import Branch, ServiceZone
from app.models.support import AuditLog
from app.services.branch_staff_seed_service import seed_branch_staff
from app.services.finance_service import FinanceService
from app.services.init_service import ensure_staff_profile
from app.services.shipment_service import ShipmentService


def _login(client, email, password="AdminPass@1234"):
    client.post("/auth/logout", follow_redirects=True)
    res = client.post("/auth/login", data={"email": email, "password": password}, follow_redirects=True)
    assert res.status_code == 200


def _make_paid_invoice(branch_code="BR-LHR-01", customer_email="customer@smartcourier.pk", amount_paisa=500000):
    branch = Branch.query.filter_by(code=branch_code).first()
    zone = ServiceZone.query.first()
    svc = ServiceType.query.first()
    cat = ParcelCategory.query.first()
    pkg = PackagingType.query.first()
    user = User.query.filter_by(email=customer_email).first()
    cust = user.customer if (user and user.customer) else Customer.query.first()
    sh = ShipmentService.book_shipment(
        customer_id=cust.id,
        origin_branch_id=branch.id,
        destination_branch_id=branch.id,
        service_type_id=svc.id,
        parcel_category_id=cat.id,
        packaging_type_id=pkg.id,
        sender_data={"name": cust.full_name, "phone": "0300-1112233", "zone_id": zone.id, "line1": "Line 1", "city": branch.city},
        recipient_data={"name": "Recip", "phone": "0322-9998877", "zone_id": zone.id, "line1": "Line 2", "city": branch.city},
        items_data=[{"description": "Test Goods", "quantity": 1, "weight_grams": 1000, "declared_value_paisa": amount_paisa}],
        actor_user_id=1,
        declared_value_paisa=amount_paisa,
        cod_due_paisa=0,
    )
    inv = sh.invoice
    fin = User.query.filter_by(email="finance@smartcourier.pk").first()
    pay = FinanceService.record_payment(
        invoice_id=inv.id,
        amount_paisa=inv.total_paisa,
        method="BANK_TRANSFER",
        reference_code=f"REF-{inv.id}",
        employee_id=fin.employee.id,
        actor_user_id=1,
    )
    return inv, pay


# ---------------------------------------------------------------------------
# PART 1: Tracking search box & validation (Tests 1-4)
# ---------------------------------------------------------------------------

def test_tracking_search_page_empty_and_validation(client, app):
    # 1. GET /tracking/search (no parameter) -> 200 with input box, no flash
    r = client.get("/tracking/search")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert 'name="tracking_number"' in html
    assert "Please enter a valid tracking number" not in html

    # 2. Spaces & lowercase -> redirects cleanly to /tracking/SC26123E074E
    r2 = client.get("/tracking/search?tracking_number=sc+26123e074e")
    assert r2.status_code == 302
    assert r2.headers["Location"].endswith("/tracking/SC26123E074E")

    # 3. Invalid characters -> 200 inline error, no redirect
    r3 = client.get("/tracking/search?tracking_number=!!")
    assert r3.status_code == 200
    assert "Enter the tracking number exactly as printed on your receipt" in r3.get_data(as_text=True)

    # 4. Unknown valid-looking number -> 404 not found page
    r4 = client.get("/tracking/SC9999NOTFOUND")
    assert r4.status_code == 404
    assert "Tracking Code Not Found" in r4.get_data(as_text=True)

    # Dashboard header has inline tracking box
    _login(client, "admin@smartcourier.pk")
    dash = client.get("/")
    assert dash.status_code == 200
    assert 'class="pg-search"' in dash.get_data(as_text=True)


# ---------------------------------------------------------------------------
# PART 2: Refunds workflow & staff profile safety (Tests 5-13)
# ---------------------------------------------------------------------------

def test_super_admin_refund_and_idempotent_profile(client, app):
    with app.app_context():
        admin = User.query.filter_by(email="admin@smartcourier.pk").first()
        emp1 = ensure_staff_profile(admin)
        emp2 = ensure_staff_profile(admin)
        db.session.commit()
        assert emp1.id == emp2.id

        inv, pay = _make_paid_invoice()
        inv_id, pay_id = inv.id, pay.id
        pay_pkr = f"{pay.amount_paisa / 100:.2f}"

    # 5a. Super Admin with Employee profile can refund
    _login(client, "admin@smartcourier.pk")
    res = client.post(
        "/finance/refunds",
        data={
            "invoice_id": inv_id,
            "payment_id": pay_id,
            "amount_pkr": pay_pkr,
            "reason_code": "CANCELLED_SHIPMENT",
            "reason": "Customer requested cancellation before dispatch",
            "method": "BANK_TRANSFER",
            "reference_code": "HBL-SA-001",
        },
        follow_redirects=True,
    )
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "processed successfully" in html

    # 11a. Invoice is REFUNDED and balance due stays Rs 0
    with app.app_context():
        inv_chk = db.session.get(Invoice, inv_id)
        assert inv_chk.invoice_status == "REFUNDED"
        assert inv_chk.amount_due_paisa == 0

    # 5b. A user with no staff profile gets friendly message and NO database error text
    with app.app_context():
        seed_branch_staff()
        inv2, pay2 = _make_paid_invoice()
        inv2_id, pay2_id = inv2.id, pay2.id
        admin = User.query.filter_by(email="admin@smartcourier.pk").first()
        if admin.employee:
            admin.employee.soft_delete(user_id=admin.id)
            db.session.commit()

    res_no_prof = client.post(
        "/finance/refunds",
        data={
            "invoice_id": inv2_id,
            "payment_id": pay2_id,
            "amount_pkr": "50.00",
            "reason_code": "OTHER",
            "reason": "Adjustment test check",
            "method": "CASH",
        },
        follow_redirects=True,
    )
    body = res_no_prof.get_data(as_text=True)
    assert "no staff profile" in body
    assert "sqlalche.me" not in body.lower()
    assert "psycopg" not in body.lower()

    # Restore admin staff profile
    with app.app_context():
        admin = User.query.filter_by(email="admin@smartcourier.pk").first()
        ensure_staff_profile(admin)
        db.session.commit()


def test_refund_validation_limits_approval_and_error_masking(client, app, monkeypatch):
    with app.app_context():
        seed_branch_staff()
        inv, pay = _make_paid_invoice(branch_code="BR-LHR-01")
        # Make payment large enough (Rs 5,000) to test above-2000Rs limit cleanly
        pay.amount_paisa = 500000
        db.session.commit()
        inv_id, pay_id = inv.id, pay.id

    _login(client, "finance@smartcourier.pk")

    # 7. Validation checks: short reason, invalid code, <=0 amount, exceeding available
    bad_cases = [
        {"reason_code": "OTHER", "reason": "m", "amount_pkr": "100", "method": "CASH"},
        {"reason_code": "BOGUS", "reason": "Valid details here", "amount_pkr": "100", "method": "CASH"},
        {"reason_code": "OTHER", "reason": "Valid details here", "amount_pkr": "0", "method": "CASH"},
        {"reason_code": "OTHER", "reason": "Valid details here", "amount_pkr": "99999", "method": "CASH"},
        # 8. Bank transfer without reference
        {"reason_code": "OTHER", "reason": "Valid details here", "amount_pkr": "100", "method": "BANK_TRANSFER", "reference_code": ""},
    ]
    for payload in bad_cases:
        data = {"invoice_id": inv_id, "payment_id": pay_id, **payload}
        r = client.post("/finance/refunds", data=data, follow_redirects=True)
        assert r.status_code == 200
        assert "alert-danger" in r.get_data(as_text=True)

    # 9a. Finance Officer refund <= limit (Rs 500) -> PROCESSED immediately, partial invoice status
    r_small = client.post(
        "/finance/refunds",
        data={
            "invoice_id": inv_id,
            "payment_id": pay_id,
            "amount_pkr": "500.00",
            "reason_code": "OVERCHARGE",
            "reason": "Weight re-measured lower",
            "method": "CASH",
        },
        follow_redirects=True,
    )
    assert "processed successfully" in r_small.get_data(as_text=True)
    with app.app_context():
        inv_db = db.session.get(Invoice, inv_id)
        # 12. Partial refund
        assert inv_db.invoice_status == "PARTIALLY_REFUNDED"
        assert inv_db.amount_due_paisa == 0

    # 9b. Finance Officer refund > Rs 2,000 -> PENDING, invoice status unchanged
    r_big = client.post(
        "/finance/refunds",
        data={
            "invoice_id": inv_id,
            "payment_id": pay_id,
            "amount_pkr": "2500.00",
            "reason_code": "OVERCHARGE",
            "reason": "Large freight overcharge claim",
            "method": "BANK_TRANSFER",
            "reference_code": "HBL-BIG-1",
        },
        follow_redirects=True,
    )
    assert "manager approval" in r_big.get_data(as_text=True)
    with app.app_context():
        pending_ref = Refund.query.filter_by(payment_id=pay_id, refund_status="PENDING").first()
        assert pending_ref is not None
        pend_id = pending_ref.id
        fin = User.query.filter_by(email="finance@smartcourier.pk").first()
        # 10a. Requester cannot self-approve
        with pytest.raises(ValueError, match="requested"):
            FinanceService.decide_refund(pend_id, fin.employee, True, "", fin.id, is_super=False)

    # 10b. Branch Manager of Karachi cannot approve Lahore refund (403)
    _login(client, "karachi.manager@smartcourier.pk")
    r_other_bm = client.post(f"/finance/refunds/{pend_id}/approve")
    assert r_other_bm.status_code in (403, 404)

    # 10c. Lahore Branch Manager approves -> PROCESSED
    _login(client, "lahore.manager@smartcourier.pk")
    r_lhr_bm = client.post(f"/finance/refunds/{pend_id}/approve", follow_redirects=True)
    assert r_lhr_bm.status_code == 200
    assert "approved and processed" in r_lhr_bm.get_data(as_text=True)

    # Check printable voucher works
    r_voucher = client.get(f"/finance/refunds/{pend_id}/voucher")
    assert r_voucher.status_code == 200
    assert f"RF-{pend_id}" in r_voucher.get_data(as_text=True)

    # 13. Force unexpected DB error inside FinanceService.request_refund -> generic message, no SQL leak
    def boom(*args, **kwargs):
        raise RuntimeError('psycopg.errors.NotNullViolation Failing row contains (null) sqlalche.me/e/20')

    monkeypatch.setattr(FinanceService, "request_refund", staticmethod(boom))
    _login(client, "admin@smartcourier.pk")
    r_err = client.post(
        "/finance/refunds",
        data={
            "invoice_id": inv_id,
            "payment_id": pay_id,
            "amount_pkr": "10.00",
            "reason_code": "OTHER",
            "reason": "Error leakage check",
            "method": "CASH",
        },
        follow_redirects=True,
    )
    txt = r_err.get_data(as_text=True)
    assert "Something went wrong and nothing was saved" in txt
    assert "psycopg" not in txt
    assert "Failing row" not in txt
    assert "sqlalche.me" not in txt


# ---------------------------------------------------------------------------
# PART 3: Scoped invoice printing & CSV export (Tests 14-20)
# ---------------------------------------------------------------------------

def test_invoice_print_bulk_csv_and_audit(client, app):
    with app.app_context():
        seed_branch_staff()
        inv_lhr, _ = _make_paid_invoice(branch_code="BR-LHR-01", customer_email="customer@smartcourier.pk")
        inv_lhr_id = inv_lhr.id

        # Second invoice in Lahore for customer named with formula injection prefix
        cust_formula = Customer(
            customer_code="CUST-FORMULA-01",
            full_name="=HYPERLINK(\"http://evil\", \"Click\")",
            phone="0300-4445566",
            created_by=1,
        )
        db.session.add(cust_formula)
        db.session.flush()
        branch_lhr = Branch.query.filter_by(code="BR-LHR-01").first()
        zone = ServiceZone.query.first()
        sh_f = ShipmentService.book_shipment(
            customer_id=cust_formula.id,
            origin_branch_id=branch_lhr.id,
            destination_branch_id=branch_lhr.id,
            service_type_id=ServiceType.query.first().id,
            parcel_category_id=ParcelCategory.query.first().id,
            packaging_type_id=PackagingType.query.first().id,
            sender_data={"name": cust_formula.full_name, "phone": "0300-1", "zone_id": zone.id, "line1": "A", "city": "Lahore"},
            recipient_data={"name": "R", "phone": "0300-2", "zone_id": zone.id, "line1": "B", "city": "Lahore"},
            items_data=[{"description": "Box", "quantity": 1, "weight_grams": 500, "declared_value_paisa": 1000}],
            actor_user_id=1,
        )
        inv_formula_id = sh_f.invoice.id

        # Invoice belonging ONLY to Islamabad (origin & dest ISB) so Karachi Finance cannot view/print it
        branch_isb = Branch.query.filter_by(code="BR-ISB-01").first()
        sh_isb = ShipmentService.book_shipment(
            customer_id=cust_formula.id,
            origin_branch_id=branch_isb.id,
            destination_branch_id=branch_isb.id,
            service_type_id=ServiceType.query.first().id,
            parcel_category_id=ParcelCategory.query.first().id,
            packaging_type_id=PackagingType.query.first().id,
            sender_data={"name": "ISB Shipper", "phone": "0300-1", "zone_id": zone.id, "line1": "F-7", "city": "Islamabad"},
            recipient_data={"name": "ISB Recip", "phone": "0300-2", "zone_id": zone.id, "line1": "G-9", "city": "Islamabad"},
            items_data=[{"description": "Docs", "quantity": 1, "weight_grams": 500, "declared_value_paisa": 1000}],
            actor_user_id=1,
        )
        inv_isb_id = sh_isb.invoice.id
        db.session.commit()

    # 14. Customer prints own invoice (200), gets 404/403 for another customer's invoice
    _login(client, "customer@smartcourier.pk")
    assert client.get(f"/finance/invoices/{inv_lhr_id}/print").status_code == 200
    assert client.get(f"/finance/invoices/{inv_formula_id}/print").status_code in (403, 404)

    # 15. Karachi Finance Officer cannot print Lahore-only invoice, and bulk print omits non-visible ids
    _login(client, "finance.karachi@smartcourier.pk")
    assert client.get(f"/finance/invoices/{inv_lhr_id}/print").status_code in (403, 404)
    bulk_khi = client.post("/finance/invoices/print", data={"invoice_ids": [inv_lhr_id, inv_isb_id]}, follow_redirects=True)
    assert "No invoices match" in bulk_khi.get_data(as_text=True)

    # 18. Booking Agent and Support Agent get 403 on bulk print and CSV export
    for role_email in ("booking.lahore@smartcourier.pk", "support@smartcourier.pk"):
        _login(client, role_email)
        assert client.post("/finance/invoices/print", data={"invoice_ids": [inv_lhr_id]}).status_code == 403
        assert client.get("/finance/invoices/export.csv").status_code == 403

    # 16, 19, 20. Super Admin bulk print + CSV export (BOM + formula escaping + audit rows)
    _login(client, "admin@smartcourier.pk")
    bulk_ok = client.post("/finance/invoices/print", data={"invoice_ids": [inv_lhr_id, inv_isb_id, 999999]})
    assert bulk_ok.status_code == 200
    bulk_html = bulk_ok.get_data(as_text=True)
    assert "2 invoices ready to print" in bulk_html

    csv_resp = client.get("/finance/invoices/export.csv")
    assert csv_resp.status_code == 200
    raw_bytes = csv_resp.data
    assert raw_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for Excel
    decoded = raw_bytes.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(decoded)))
    assert rows[0][0] == "Invoice No"
    assert rows[0][-1] == "Status"
    assert any(cell.startswith("'=HYPERLINK") for r in rows for cell in r)

    with app.app_context():
        assert AuditLog.query.filter_by(action="INVOICE_PRINTED").first() is not None
        assert AuditLog.query.filter_by(action="INVOICES_PRINTED_BULK").first() is not None
        assert AuditLog.query.filter_by(action="INVOICES_EXPORTED").first() is not None

    # 17. MAX_BULK guard (> 200) -> refuses cleanly
    from app.blueprints.finance import routes as fin_routes
    orig_max = fin_routes.MAX_BULK
    fin_routes.MAX_BULK = 1
    try:
        r_over = client.post("/finance/invoices/print", data={"all_filtered": "1"}, follow_redirects=True)
        assert "Narrow the date range to 1 or fewer" in r_over.get_data(as_text=True)
    finally:
        fin_routes.MAX_BULK = orig_max
