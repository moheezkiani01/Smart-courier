"""Server-side pagination for the finance list pages (20/page).

The key invariant everywhere: rows paginate, money does not. KPI strips,
tab badges, COD cash cards and aging buckets always cover the FULL
filtered set, CSV export and print (selected / all-filtered) are never
paginated, and the customer statement and receive-cash checklist stay
whole. Data is marker-isolated (``PAGFIN``) or timestamped to sort first,
because the session database is shared, and hard-deleted afterwards.
"""
import re
from datetime import date, datetime, timedelta

import pytest

from app.extensions import db
from app.models.auth import User
from app.models.catalog import Customer
from app.models.dispatch import Driver
from app.models.finance import CodCollection, CodHandover, Invoice, Payment, Refund
from app.models.organization import Branch, Employee
from app.models.shipments import Shipment
from app.utils.helpers import paisa_to_pkr

MARK = "PAGFIN"
FUTURE = datetime(2030, 1, 1)  # sorts first on desc lists, whatever else exists


def _markers(html, prefix=MARK):
    return set(re.findall(rf"{prefix}-\d{{3}}", html))


def _delete(app, rows):
    with app.app_context():
        for model, oid in reversed(rows):
            obj = db.session.get(model, oid)
            if obj is not None:
                db.session.delete(obj)
        db.session.commit()


@pytest.fixture
def pag(app):
    """25 invoices for the seeded customer + 1 for somebody else.

    Each of the 25 bills Rs. 1,000 (100,000 paisa) with Rs. 400 settled.
    #001 is over-paid by another Rs. 900 (balance clamps to 0, never
    -Rs. 300), #002 has a Rs. 100 PAYMENT_REVERSAL refund (balance back
    up to Rs. 700), #003 a Rs. 50 ordinary processed refund (balance
    unchanged). #001-#022 are ISSUED and long overdue, #023-#025 PAID.

    Full set: billed 2,500,000 / received 1,090,000 / refunded 15,000 /
    due 1,450,000 paisa (1,420,000 if the per-invoice clamp were lost).
    """
    created = []
    data = {"created": created}
    with app.app_context():
        template = Shipment.query.filter_by(is_deleted=False).first()
        customer = User.query.filter_by(email="customer@smartcourier.pk").first().customer
        other = Customer(customer_code="PAGOTH-CUST", full_name="Someone Else",
                         phone="03000000000")
        db.session.add(other)
        db.session.flush()
        created.append((Customer, other.id))
        data["customer_id"] = customer.id

        def make(number, cust, i, status="ISSUED"):
            sh = Shipment(
                tracking_number=f"{number}-TRK", customer_id=cust.id,
                origin_branch_id=template.origin_branch_id,
                destination_branch_id=template.destination_branch_id,
                service_type_id=template.service_type_id,
                parcel_category_id=template.parcel_category_id,
                packaging_type_id=template.packaging_type_id,
                weight_grams=500, total_charge_paisa=100_000,
            )
            db.session.add(sh)
            db.session.flush()
            created.append((Shipment, sh.id))
            inv = Invoice(
                shipment_id=sh.id, customer_id=cust.id, invoice_number=number,
                subtotal_paisa=100_000, total_paisa=100_000, invoice_status=status,
                issued_at=datetime(2026, 1, 1) + timedelta(days=i),
                due_at=datetime(2020, 1, 1) + timedelta(days=i),  # oldest: first in 30+
            )
            db.session.add(inv)
            db.session.flush()
            created.append((Invoice, inv.id))
            return inv

        invoices, payments = [], []
        for i in range(1, 26):
            inv = make(f"{MARK}-{i:03d}", customer, i,
                       status="ISSUED" if i <= 22 else "PAID")
            invoices.append(inv)
            pay = Payment(invoice_id=inv.id, amount_paisa=40_000, method="CASH",
                          payment_status="SETTLED")
            db.session.add(pay)
            db.session.flush()
            created.append((Payment, pay.id))
            payments.append(pay)
        extra = Payment(invoice_id=invoices[0].id, amount_paisa=90_000,
                        method="CASH", payment_status="SETTLED")
        db.session.add(extra)
        db.session.flush()
        created.append((Payment, extra.id))
        for pay, amount, code in ((payments[1], 10_000, "PAYMENT_REVERSAL"),
                                  (payments[2], 5_000, "OVERCHARGE")):
            ref = Refund(payment_id=pay.id, amount_paisa=amount, reason_code=code,
                         reason="pagination seed", refund_status="PROCESSED")
            db.session.add(ref)
            db.session.flush()
            created.append((Refund, ref.id))
        make("PAGOTH-001", other, 1, status="PAID")
        db.session.commit()
        data["invoice_ids"] = [i.id for i in invoices]
        data["shipment_ids"] = [i.shipment_id for i in invoices]
        data["payment_ids"] = [p.id for p in payments]
    yield data
    _delete(app, created)


def test_invoice_pages_and_full_set_totals(authenticated_admin, pag):
    p1 = authenticated_admin.get(f"/finance/invoices?q={MARK}").get_data(as_text=True)
    assert _markers(p1) == {f"{MARK}-{i:03d}" for i in range(6, 26)}  # newest 20
    assert "Showing 1–20 of 25 invoices" in p1
    assert "Print all 25 results" in p1  # full filtered set, not the page

    p2 = authenticated_admin.get(f"/finance/invoices?q={MARK}&page=2").get_data(as_text=True)
    assert _markers(p2) == {f"{MARK}-{i:03d}" for i in range(1, 6)}
    assert "Showing 21–25 of 25 invoices" in p2

    # THE key test: identical KPI money on both pages, over all 25, with
    # the per-invoice over-payment clamp and reversal handling intact.
    for html in (p1, p2):
        assert paisa_to_pkr(2_500_000) in html   # billed
        assert paisa_to_pkr(1_090_000) in html   # received
        assert f"Refunded: {paisa_to_pkr(15_000)}" in html
        assert paisa_to_pkr(1_450_000) in html   # due (clamped)
        assert paisa_to_pkr(1_420_000) not in html
        assert "Print all 25 results" in html


def test_invoice_filter_paginates_within_filter(authenticated_admin, pag):
    html = authenticated_admin.get(
        f"/finance/invoices?q={MARK}&status=ISSUED&page=2").get_data(as_text=True)
    assert _markers(html) == {f"{MARK}-001", f"{MARK}-002"}  # 22 issued
    assert "Showing 21–22 of 22 invoices" in html
    assert paisa_to_pkr(2_200_000) in html  # filtered billed, full filter
    assert paisa_to_pkr(1_270_000) in html  # 0 + 70,000 + 20 x 60,000 due
    # Filters are carried into the page links.
    assert re.search(r"q=PAGFIN[^\"']*status=ISSUED|status=ISSUED[^\"']*q=PAGFIN", html)


def test_invoice_page_clamping_and_empty_state(authenticated_admin, pag):
    far = authenticated_admin.get(f"/finance/invoices?q={MARK}&page=99").get_data(as_text=True)
    assert "Showing 21–25 of 25 invoices" in far  # clamped to last page
    bad = authenticated_admin.get(f"/finance/invoices?q={MARK}&page=abc").get_data(as_text=True)
    assert "Showing 1–20 of 25 invoices" in bad
    empty = authenticated_admin.get("/finance/invoices?q=PAGFIN-NONE").get_data(as_text=True)
    assert "No invoices found." in empty
    assert "Showing" not in empty


def test_csv_export_and_bulk_print_are_never_paginated(authenticated_admin, pag):
    csv_text = authenticated_admin.get(
        f"/finance/invoices/export.csv?q={MARK}&page=2").get_data(as_text=True)
    assert _markers(csv_text) == {f"{MARK}-{i:03d}" for i in range(1, 26)}

    printed = authenticated_admin.post(
        "/finance/invoices/print",
        data={"all_filtered": "1", "q": MARK}).get_data(as_text=True)
    assert _markers(printed) == {f"{MARK}-{i:03d}" for i in range(1, 26)}

    # Checkbox selection is per page by nature; the ids posted still print.
    selected = authenticated_admin.post(
        "/finance/invoices/print",
        data={"invoice_ids": [str(pag["invoice_ids"][0]), str(pag["invoice_ids"][24])]},
    ).get_data(as_text=True)
    assert _markers(selected) == {f"{MARK}-001", f"{MARK}-025"}


def test_customer_sees_only_own_invoices(authenticated_customer, pag):
    p2 = authenticated_customer.get(f"/finance/invoices?q={MARK}&page=2").get_data(as_text=True)
    assert _markers(p2) == {f"{MARK}-{i:03d}" for i in range(1, 6)}
    assert paisa_to_pkr(1_450_000) in p2
    other = authenticated_customer.get("/finance/invoices?q=PAGOTH").get_data(as_text=True)
    assert "PAGOTH-001" not in other
    assert "No invoices found." in other


def test_customer_statement_stays_full(authenticated_admin, pag):
    html = authenticated_admin.get(
        f"/finance/customers/{pag['customer_id']}/statement?q={MARK}").get_data(as_text=True)
    assert _markers(html) == {f"{MARK}-{i:03d}" for i in range(1, 26)}
    assert paisa_to_pkr(1_450_000) in html  # closing due under every row


def test_refunds_tab_pagination_and_badges(app, authenticated_admin, pag):
    created = []
    try:
        with app.app_context():
            for i, pid in enumerate(pag["payment_ids"], 1):
                ref = Refund(payment_id=pid, amount_paisa=1_000, reason_code="OTHER",
                             reason=f"PAGREF-{i:03d}", refund_status="PENDING",
                             requested_at=FUTURE + timedelta(days=i))
                db.session.add(ref)
                db.session.flush()
                created.append((Refund, ref.id))
            db.session.commit()
            pending_total = Refund.query.filter_by(
                is_deleted=False, refund_status="PENDING").count()
        p1 = authenticated_admin.get("/finance/refunds?tab=pending").get_data(as_text=True)
        assert _markers(p1, "PAGREF") == {f"PAGREF-{i:03d}" for i in range(6, 26)}
        p2 = authenticated_admin.get("/finance/refunds?tab=pending&page=2").get_data(as_text=True)
        assert _markers(p2, "PAGREF") == {f"PAGREF-{i:03d}" for i in range(1, 6)}
        for html in (p1, p2):  # badge = full pending set on both pages
            assert re.search(rf"Pending <span[^>]*>{pending_total}</span>", html)
        assert "tab=pending" in p2  # tab carried into page links
    finally:
        _delete(app, created)


def test_handovers_tab_pagination_and_badges(app, authenticated_admin, pag):
    created = []
    try:
        with app.app_context():
            driver = Driver.query.filter_by(is_deleted=False).first()
            branch = Branch.query.filter_by(is_deleted=False).first()
            officer = Employee.query.filter_by(is_deleted=False).first()
            for i in range(1, 24):
                h = CodHandover(
                    handover_number=f"PAGHOV-{i:03d}", driver_id=driver.id,
                    branch_id=branch.id, method="CASH", total_paisa=10_000,
                    pay_to_employee_id=officer.id, handover_status="PENDING_APPROVAL",
                    submitted_at=FUTURE + timedelta(days=i))
                db.session.add(h)
                db.session.flush()
                created.append((CodHandover, h.id))
            db.session.commit()
            pending_total = CodHandover.query.filter_by(
                is_deleted=False, handover_status="PENDING_APPROVAL").count()
        p1 = authenticated_admin.get("/finance/handovers?tab=pending").get_data(as_text=True)
        assert _markers(p1, "PAGHOV") == {f"PAGHOV-{i:03d}" for i in range(4, 24)}
        p2 = authenticated_admin.get("/finance/handovers?tab=pending&page=2").get_data(as_text=True)
        assert _markers(p2, "PAGHOV") == {f"PAGHOV-{i:03d}" for i in range(1, 4)}
        for html in (p1, p2):
            assert re.search(rf"Pending <span[^>]*>{pending_total}</span>", html)
    finally:
        _delete(app, created)


def test_cod_cards_are_full_set_on_every_page(app, authenticated_admin, pag):
    created = []
    try:
        with app.app_context():
            driver = Driver.query.filter_by(is_deleted=False).first()
            for i, sid in enumerate(pag["shipment_ids"], 1):
                status, amount = (("COLLECTED", 100_000) if i <= 15 else
                                  ("HANDED_OVER", 200_000) if i <= 20 else
                                  ("REMITTED", 300_000))
                c = CodCollection(shipment_id=sid, collected_by_driver_id=driver.id,
                                  amount_paisa=amount, collection_status=status,
                                  collected_at=FUTURE + timedelta(days=i))
                db.session.add(c)
                db.session.flush()
                created.append((CodCollection, c.id))
            db.session.commit()
            expected = {
                s: sum(c.amount_paisa for c in CodCollection.query.filter_by(
                    is_deleted=False, collection_status=s).all())
                for s in ("COLLECTED", "HANDED_OVER", "REMITTED")
            }
        p1 = authenticated_admin.get("/finance/cod").get_data(as_text=True)
        p2 = authenticated_admin.get("/finance/cod?page=2").get_data(as_text=True)
        assert len(_markers(p1)) == 20  # ours sort first (2030), 20 of 25
        assert len(_markers(p2)) == 5
        for html in (p1, p2):  # cash cards never shrink to the page
            for amount in expected.values():
                assert paisa_to_pkr(amount) in html
    finally:
        _delete(app, created)


def test_aging_bucket_paginates_but_totals_stay_whole(app, authenticated_admin, pag):
    with app.app_context():
        now = datetime.utcnow()
        bucket = [i for i in Invoice.query.filter_by(
            is_deleted=False, invoice_status="ISSUED").all()
            if i.amount_due_paisa > 0 and i.due_at and (now - i.due_at).days > 30]
        count, total = len(bucket), sum(i.amount_due_paisa for i in bucket)
    # Ours are the 21 oldest due>0 ISSUED rows (#001 is paid off, excluded).
    p1 = authenticated_admin.get("/finance/invoices/aging").get_data(as_text=True)
    assert _markers(p1) == {f"{MARK}-{i:03d}" for i in range(2, 22)}
    p2 = authenticated_admin.get(
        "/finance/invoices/aging?aging_30_plus_page=2").get_data(as_text=True)
    assert _markers(p2) == {f"{MARK}-022"}
    for html in (p1, p2):
        assert f"30+ Days Overdue ({count})" in html
        assert paisa_to_pkr(total) in html


def test_reconciliation_paginates_drivers(app, authenticated_admin):
    created = []
    try:
        with app.app_context():
            branch = Branch.query.filter_by(is_deleted=False).first()
            baseline = Driver.query.filter_by(is_deleted=False).count()
            for i in range(1, 26):
                user = User(full_name=f"PAGDRV-{i:03d}",
                            email=f"pagdrv{i}@example.pk", password_hash="x")
                db.session.add(user)
                db.session.flush()
                created.append((User, user.id))
                emp = Employee(user_id=user.id, primary_branch_id=branch.id,
                               employee_no=f"PAGDRV-{i:03d}", job_title="Driver")
                db.session.add(emp)
                db.session.flush()
                created.append((Employee, emp.id))
                drv = Driver(employee_id=emp.id, license_number=f"PAGDRV-LIC-{i:03d}",
                             license_expires_on=date(2030, 1, 1))
                db.session.add(drv)
                db.session.flush()
                created.append((Driver, drv.id))
            db.session.commit()
        total = baseline + 25
        p1 = authenticated_admin.get("/finance/cod/reconciliation?date=2026-01-15").get_data(as_text=True)
        assert f"of {total} drivers" in p1
        assert "PAGDRV-025" not in p1  # highest driver id: last page
        last = authenticated_admin.get(
            "/finance/cod/reconciliation?date=2026-01-15&page=99").get_data(as_text=True)
        assert "PAGDRV-025" in last
        assert "date=2026-01-15" in last  # date carried into page links
    finally:
        _delete(app, created)


def test_receive_cash_checklist_stays_full(app, authenticated_admin, pag):
    """Transactional checklist: all held collections, pre-ticked, one page."""
    created = []
    try:
        with app.app_context():
            driver = Driver.query.filter_by(is_deleted=False).first()
            driver_id = driver.id
            for i, sid in enumerate(pag["shipment_ids"], 1):
                c = CodCollection(shipment_id=sid, collected_by_driver_id=driver.id,
                                  amount_paisa=10_000, collection_status="COLLECTED",
                                  collected_at=FUTURE + timedelta(days=i))
                db.session.add(c)
                db.session.flush()
                created.append((CodCollection, c.id))
            db.session.commit()
        html = authenticated_admin.get(
            f"/finance/cash/receive?driver_id={driver_id}").get_data(as_text=True)
        assert _markers(html) == {f"{MARK}-{i:03d}" for i in range(1, 26)}
        assert "Showing" not in html
    finally:
        _delete(app, created)
