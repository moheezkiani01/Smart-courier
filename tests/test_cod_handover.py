"""Tests for Part 1: COD settlement (driver online & cash deposits with Finance approval)."""
import io
from datetime import datetime, timedelta
import pytest

from app.extensions import db
from app.models.auth import Role, User, UserRole
from app.models.catalog import Customer, PackagingType, ParcelCategory, ServiceType
from app.models.dispatch import Driver
from app.models.finance import CodCollection, CodHandover
from app.models.organization import Branch, Employee, EmployeeBranch, ServiceZone
from app.services.branch_staff_seed_service import seed_branch_staff
from app.services.cod_handover_service import CodHandoverService
from app.services.finance_service import FinanceService
from app.services.shipment_service import ShipmentService


def _login(client, email, password="AdminPass@1234"):
    client.post("/auth/logout", follow_redirects=True)
    res = client.post("/auth/login", data={"email": email, "password": password}, follow_redirects=True)
    assert res.status_code == 200
    return res


def _fake_jpg(content_prefix=b"\xff\xd8\xff\xe0TESTJPG"):
    return (io.BytesIO(content_prefix), "receipt.jpg")


def _make_cod_collection(driver_id, branch_id, amount_paisa, suffix):
    cust = Customer.query.filter_by(is_deleted=False).first()
    svc = ServiceType.query.filter_by(is_deleted=False).first()
    cat = ParcelCategory.query.filter_by(is_deleted=False).first()
    pkg = PackagingType.query.filter_by(is_deleted=False).first()
    zone = ServiceZone.query.filter_by(is_deleted=False).first()
    sh = ShipmentService.book_shipment(
        customer_id=cust.id,
        origin_branch_id=branch_id,
        destination_branch_id=branch_id,
        service_type_id=svc.id,
        parcel_category_id=cat.id,
        packaging_type_id=pkg.id,
        sender_data={"name": "Sender", "phone": "03001112233", "zone_id": zone.id, "line1": "Line 1", "city": "Lahore"},
        recipient_data={"name": "Recip", "phone": "03211112233", "zone_id": zone.id, "line1": "Line 2", "city": "Lahore"},
        items_data=[{"description": f"COD Parcel {suffix}", "quantity": 1, "weight_grams": 500, "declared_value_paisa": amount_paisa}],
        actor_user_id=1,
        declared_value_paisa=amount_paisa,
        cod_due_paisa=amount_paisa,
    )
    sh.shipment_status = "DELIVERED"
    c = CodCollection(
        shipment_id=sh.id,
        collected_by_driver_id=driver_id,
        amount_paisa=amount_paisa,
        collected_at=datetime.utcnow(),
        collection_status="COLLECTED",
        created_by=1,
    )
    db.session.add(c)
    db.session.commit()
    return c


def _ensure_second_lahore_officer():
    u = User.query.filter_by(email="finance2.lahore@smartcourier.pk").first()
    if not u:
        lhr = Branch.query.filter_by(code="BR-LHR-01").first()
        u = User(full_name="Adnan Rauf", email="finance2.lahore@smartcourier.pk", phone="0321-7788990", status="ACTIVE")
        u.set_password("AdminPass@1234")
        db.session.add(u)
        db.session.flush()
        role = Role.query.filter_by(code="FINANCE_OFFICER").first()
        db.session.add(UserRole(user_id=u.id, role_id=role.id))
        emp = Employee(user_id=u.id, employee_no="EMP-1009", job_title="Finance Officer", primary_branch_id=lhr.id)
        db.session.add(emp)
        db.session.flush()
        db.session.add(EmployeeBranch(employee_id=emp.id, branch_id=lhr.id))
        db.session.commit()
    return u.employee


def test_cod_handover_full_suite(client, app):
    """Verify all 14 COD settlement invariants: online submit, cash receive, approve/reject/cancel, scoping & remit guard."""
    with app.app_context():
        seed_branch_staff()
        fin2_emp = _ensure_second_lahore_officer()

        drv_user = User.query.filter_by(email="driver1@smartcourier.pk").first()
        drv = drv_user.employee.driver_profile
        lhr_branch = drv.employee.primary_branch_id

        khi_drv_user = User.query.filter_by(email="driver.karachi@smartcourier.pk").first()
        khi_drv = khi_drv_user.employee.driver_profile

        fin_lhr_user = User.query.filter_by(email="finance@smartcourier.pk").first()
        fin_lhr_emp = fin_lhr_user.employee

        fin_khi_user = User.query.filter_by(email="finance.karachi@smartcourier.pk").first()
        fin_khi_emp = fin_khi_user.employee

        c1 = _make_cod_collection(drv.id, lhr_branch, 350000, "T1")
        c2 = _make_cod_collection(drv.id, lhr_branch, 220000, "T2")
        c3 = _make_cod_collection(drv.id, lhr_branch, 150000, "T3")
        c_khi = _make_cod_collection(khi_drv.id, khi_drv.employee.primary_branch_id, 90000, "TKHI")

        c1_id, c2_id, c3_id, c_khi_id = c1.id, c2.id, c3.id, c_khi.id
        drv_id = drv.id
        fin_lhr_id, fin2_id, fin_khi_id = fin_lhr_emp.id, fin2_emp.id, fin_khi_emp.id

    # 1. Online submit with valid data -> PENDING_APPROVAL, SUBMITTED, total = sum(items)
    _login(client, "driver1@smartcourier.pk")
    res = client.post(
        "/driver/cash/pay-online",
        data={
            "collection_ids": [str(c1_id), str(c2_id)],
            "channel": "JAZZCASH",
            "reference_code": "JC-TEST-000101",
            "transferred_at": (datetime.utcnow() - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M"),
            "sender_note": "Kamran Akram 0300-6667788",
            "pay_to_employee_id": str(fin_lhr_id),
            "receipt": _fake_jpg(),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert b"sent to" in res.data

    with app.app_context():
        h1 = CodHandover.query.filter_by(reference_code="JC-TEST-000101").first()
        assert h1 is not None
        assert h1.handover_status == "PENDING_APPROVAL"
        assert h1.total_paisa == 570000
        assert db.session.get(CodCollection, c1_id).collection_status == "SUBMITTED"
        assert db.session.get(CodCollection, c2_id).collection_status == "SUBMITTED"
        h1_id = h1.id

    # 2 & 4. Same bank+ref again OR collection already SUBMITTED -> rejected
    with app.app_context():
        drv_obj = db.session.get(Driver, drv_id)
        with pytest.raises(ValueError, match="not available"):
            CodHandoverService.submit_online(
                driver=drv_obj,
                ids=[c1_id],
                channel="JAZZCASH",
                reference_code="JC-TEST-000101",
                transferred_at=datetime.utcnow() - timedelta(minutes=5),
                sender_note="dup",
                pay_to_employee_id=fin_lhr_id,
                receipt_file=io.BytesIO(b"\xff\xd8\xffTEST"),
                actor_user_id=drv_obj.employee.user_id,
            )
        # Same bank+ref on a fresh collection -> duplicate ref rejected
        with pytest.raises(ValueError, match="already been submitted"):
            CodHandoverService.submit_online(
                driver=drv_obj,
                ids=[c3_id],
                channel="JAZZCASH",
                reference_code="JC-TEST-000101",
                transferred_at=datetime.utcnow() - timedelta(minutes=5),
                sender_note="dup ref",
                pay_to_employee_id=fin_lhr_id,
                receipt_file=io.BytesIO(b"\xff\xd8\xffTEST"),
                actor_user_id=drv_obj.employee.user_id,
            )

        # 3. Another driver's collection -> PermissionError
        with pytest.raises(PermissionError):
            CodHandoverService.submit_online(
                driver=drv_obj,
                ids=[c_khi_id],
                channel="HBL",
                reference_code="HBL-STEAL-001",
                transferred_at=datetime.utcnow() - timedelta(minutes=5),
                sender_note="steal",
                pay_to_employee_id=fin_lhr_id,
                receipt_file=io.BytesIO(b"\xff\xd8\xffTEST"),
                actor_user_id=drv_obj.employee.user_id,
            )

        # 5. Pay-to officer from another branch -> ValueError
        with pytest.raises(ValueError, match="Finance Officer of your branch"):
            CodHandoverService.submit_online(
                driver=drv_obj,
                ids=[c3_id],
                channel="HBL",
                reference_code="HBL-WRONG-OFF",
                transferred_at=datetime.utcnow() - timedelta(minutes=5),
                sender_note="wrong off",
                pay_to_employee_id=fin_khi_id,
                receipt_file=io.BytesIO(b"\xff\xd8\xffTEST"),
                actor_user_id=drv_obj.employee.user_id,
            )

        # 6. Invalid receipt content (e.g. text disguised as .jpg, empty, >2MB)
        class FakeStorage:
            def __init__(self, data):
                self._b = io.BytesIO(data)
            def read(self, n=-1):
                return self._b.read(n)

        with pytest.raises(ValueError, match="JPG, PNG or PDF"):
            CodHandoverService.submit_online(
                driver=drv_obj, ids=[c3_id], channel="HBL", reference_code="HBL-BAD-MIME",
                transferred_at=datetime.utcnow() - timedelta(minutes=5), sender_note="",
                pay_to_employee_id=fin_lhr_id, receipt_file=FakeStorage(b"MZ_FAKE_EXE"),
                actor_user_id=drv_obj.employee.user_id,
            )
        with pytest.raises(ValueError, match="attach"):
            CodHandoverService.submit_online(
                driver=drv_obj, ids=[c3_id], channel="HBL", reference_code="HBL-EMPTY-FILE",
                transferred_at=datetime.utcnow() - timedelta(minutes=5), sender_note="",
                pay_to_employee_id=fin_lhr_id, receipt_file=FakeStorage(b""),
                actor_user_id=drv_obj.employee.user_id,
            )
        with pytest.raises(ValueError, match="too large"):
            CodHandoverService.submit_online(
                driver=drv_obj, ids=[c3_id], channel="HBL", reference_code="HBL-TOO-BIG",
                transferred_at=datetime.utcnow() - timedelta(minutes=5), sender_note="",
                pay_to_employee_id=fin_lhr_id, receipt_file=FakeStorage(b"\xff\xd8\xff" + b"0" * (2 * 1024 * 1024 + 5)),
                actor_user_id=drv_obj.employee.user_id,
            )
        # .jpg filename with valid PDF magic bytes is judged by content and accepted -> let's test cancel with it (#10)!
        h_pdf = CodHandoverService.submit_online(
            driver=drv_obj, ids=[c3_id], channel="RAAST", reference_code="RAAST-CANCEL-1",
            transferred_at=datetime.utcnow() - timedelta(minutes=5), sender_note="pdf content",
            pay_to_employee_id=fin_lhr_id, receipt_file=FakeStorage(b"%PDF-1.4\nTEST"),
            actor_user_id=drv_obj.employee.user_id,
        )
        assert h_pdf.receipt_mime == "application/pdf"
        CodHandoverService.cancel(h_pdf.id, drv_obj, drv_obj.employee.user_id)
        assert db.session.get(CodCollection, c3_id).collection_status == "COLLECTED"
        with pytest.raises(ValueError):
            CodHandoverService.cancel(h_pdf.id, drv_obj, drv_obj.employee.user_id)

    # 9 (driver -> 403), 14 (old submit route does not mark HANDED_OVER)
    _login(client, "driver1@smartcourier.pk")
    r_drv_app = client.post(f"/finance/handovers/{h1_id}/approve", data={"received_amount": "5700.00"})
    assert r_drv_app.status_code == 403
    r_drv_rej = client.post(f"/finance/handovers/{h1_id}/reject", data={"reason": "Nope nope"})
    assert r_drv_rej.status_code == 403
    r_old = client.post("/driver/cod/submit", data={"collection_id": str(c3_id)}, follow_redirects=True)
    assert r_old.status_code == 200
    with app.app_context():
        assert db.session.get(CodCollection, c3_id).collection_status == "COLLECTED"

    # 9b. Different officer in same branch -> 403
    _login(client, "finance2.lahore@smartcourier.pk")
    r_other_off = client.post(f"/finance/handovers/{h1_id}/approve", data={"received_amount": "5700.00"})
    assert r_other_off.status_code == 403

    # 12. Finance officer from Karachi -> 403 on handover, receipt, slip; also guest -> redirect/not 200 on receipt
    _login(client, "finance.karachi@smartcourier.pk")
    assert client.get(f"/finance/handovers/{h1_id}").status_code == 403
    assert client.get(f"/finance/handovers/{h1_id}/receipt").status_code == 403
    assert client.get(f"/finance/handovers/{h1_id}/slip").status_code == 403
    client.post("/auth/logout", follow_redirects=True)
    assert client.get(f"/finance/handovers/{h1_id}/receipt", follow_redirects=False).status_code == 302

    # 13. remit_cod refused on COLLECTED or SUBMITTED
    with app.app_context():
        with pytest.raises(ValueError, match="approved by Finance"):
            FinanceService.remit_cod(collection_id=c1_id, amount_paisa=1000, reference_code="R1", employee_id=fin_lhr_id, actor_user_id=1)
        with pytest.raises(ValueError, match="approved by Finance"):
            FinanceService.remit_cod(collection_id=c3_id, amount_paisa=1000, reference_code="R2", employee_id=fin_lhr_id, actor_user_id=1)

    # 7 & 8. Selected officer (Saima): wrong amount refused, right amount approves; reject requires reason
    _login(client, "finance@smartcourier.pk")
    res_rec = client.get(f"/finance/handovers/{h1_id}/receipt")
    assert res_rec.status_code == 200
    res_wrong = client.post(f"/finance/handovers/{h1_id}/approve", data={"received_amount": "5000.00"}, follow_redirects=True)
    assert b"does not match" in res_wrong.data
    with app.app_context():
        assert db.session.get(CodHandover, h1_id).handover_status == "PENDING_APPROVAL"

    res_ok = client.post(f"/finance/handovers/{h1_id}/approve", data={"received_amount": "5700.00"}, follow_redirects=True)
    assert res_ok.status_code == 200
    with app.app_context():
        assert db.session.get(CodHandover, h1_id).handover_status == "APPROVED"
        assert db.session.get(CodCollection, c1_id).collection_status == "HANDED_OVER"
        assert db.session.get(CodCollection, c2_id).collection_status == "HANDED_OVER"
        # 13b. remit_cod now allowed on HANDED_OVER
        rem = FinanceService.remit_cod(collection_id=c1_id, amount_paisa=350000, reference_code="IBFT-OK-1", employee_id=fin_lhr_id, actor_user_id=1)
        assert rem.id is not None

    # 8. Reject test (without reason refused; with reason returns collection to COLLECTED)
    _login(client, "driver1@smartcourier.pk")
    client.post(
        "/driver/cash/pay-online",
        data={
            "collection_ids": [str(c3_id)],
            "channel": "EASYPAISA",
            "reference_code": "EP-REJ-1001",
            "transferred_at": (datetime.utcnow() - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M"),
            "sender_note": "test reject",
            "pay_to_employee_id": str(fin_lhr_id),
            "receipt": _fake_jpg(),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    with app.app_context():
        h_rej_id = CodHandover.query.filter_by(reference_code="EP-REJ-1001").first().id
    _login(client, "finance@smartcourier.pk")
    res_no_reason = client.post(f"/finance/handovers/{h_rej_id}/reject", data={"reason": "no"}, follow_redirects=True)
    assert b"at least 5 characters" in res_no_reason.data
    res_rej = client.post(f"/finance/handovers/{h_rej_id}/reject", data={"reason": "Amount not received in account"}, follow_redirects=True)
    assert b"rejected" in res_rej.data
    with app.app_context():
        assert db.session.get(CodCollection, c3_id).collection_status == "COLLECTED"

    # 11. Receive cash: mismatch refused with difference; exact approves & prints slip
    res_short = client.post(
        "/finance/cash/receive",
        data={"driver_id": str(drv_id), "collection_ids": [str(c3_id)], "counted_pkr": "1200.00", "note": "short count"},
        follow_redirects=True,
    )
    assert b"shortage" in res_short.data
    res_cash_ok = client.post(
        "/finance/cash/receive",
        data={"driver_id": str(drv_id), "collection_ids": [str(c3_id)], "counted_pkr": "1500.00", "note": "Counted in front of driver"},
        follow_redirects=True,
    )
    assert res_cash_ok.status_code == 200
    assert b"COD Deposit Slip" in res_cash_ok.data
    with app.app_context():
        assert db.session.get(CodCollection, c3_id).collection_status == "HANDED_OVER"
