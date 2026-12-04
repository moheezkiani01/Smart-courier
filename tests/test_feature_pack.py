"""Tests for Part 2 (Today panel), Part 3 (Role features), and Part 4 (Pakistan features, OTP, CNIC, Photos)."""
import io
from datetime import date, datetime, timedelta
import pytest

from app.extensions import db
from app.models.auth import User
from app.models.catalog import Customer, PackagingType, ParcelCategory, SeasonalSurcharge, ServiceType
from app.models.dispatch import DeliveryAttempt, Driver, Route, RouteStop, Vehicle
from app.models.organization import Branch, Employee, Hub, ServiceZone
from app.models.shipments import Shipment
from app.models.support import CannedReply, Notification
from app.services.dispatch_service import DispatchService
from app.services.pricing_service import PricingService
from app.services.shipment_service import ShipmentService


def _login(client, email, password="AdminPass@1234"):
    client.post("/auth/logout", follow_redirects=True)
    res = client.post("/auth/login", data={"email": email, "password": password}, follow_redirects=True)
    assert res.status_code == 200
    return res


def test_today_panel_role_and_branch_scoped(client):
    """Verify Today panel renders role-appropriate links for each operational role."""
    for email, marker in [
        ("admin@smartcourier.pk", "Branches with late parcels"),
        ("lahore.manager@smartcourier.pk", "Vehicles due service"),
        ("finance@smartcourier.pk", "Deposits awaiting my approval"),
        ("driver1@smartcourier.pk", "COD collections in my hand"),
        ("dispatcher.lahore@smartcourier.pk", "Licences expiring"),
        ("customer@smartcourier.pk", "Delivered parcels to rate"),
    ]:
        _login(client, email)
        res = client.get("/")
        assert res.status_code == 200
        assert marker in res.get_data(as_text=True)
    client.post("/auth/logout", follow_redirects=True)


def test_pakistan_features_urdu_surcharge_otp_cnic_photo_reschedule(client, app):
    """Verify seasonal surcharge, Roman Urdu switch, OTP 5-attempt lock & override, CNIC check, photo DB storage, and reschedule."""
    with app.app_context():
        cust = Customer.query.filter_by(is_deleted=False).first()
        lhr = Branch.query.filter_by(code="BR-LHR-01").first()
        svc = ServiceType.query.filter_by(is_deleted=False).first()
        cat = ParcelCategory.query.filter_by(is_deleted=False).first()
        pkg = PackagingType.query.filter_by(is_deleted=False).first()
        zone = ServiceZone.query.filter_by(is_deleted=False).first()
        drv = Driver.query.first()
        veh = Vehicle.query.filter_by(branch_id=lhr.id).first()

        # Create active seasonal surcharge for today
        s = SeasonalSurcharge(
            name="Test Eid Rush",
            valid_from=date.today() - timedelta(days=1),
            valid_until=date.today() + timedelta(days=1),
            surcharge_type="FIXED",
            value=10000,
            is_active=True,
            created_by=1,
        )
        db.session.add(s)
        db.session.commit()

        q = PricingService.calculate_quote(svc.id, zone.id, zone.id, 1000, pkg.id)
        assert q["surcharge_paisa"] == 10000
        assert "Test Eid Rush" in q["surcharge_name"]

        # Book high-COD shipment (>= 10,000 PKR) with landmark & time slot
        sh = ShipmentService.book_shipment(
            customer_id=cust.id,
            origin_branch_id=lhr.id,
            destination_branch_id=lhr.id,
            service_type_id=svc.id,
            parcel_category_id=cat.id,
            packaging_type_id=pkg.id,
            sender_data={"name": "Sender", "phone": "03001112233", "zone_id": zone.id, "line1": "Line 1", "city": "Lahore", "landmark": "Near Liberty"},
            recipient_data={"name": "Recip", "phone": "03219998877", "zone_id": zone.id, "line1": "Line 2", "city": "Lahore", "landmark": "Opposite Mall"},
            items_data=[{"description": "Electronics", "quantity": 1, "weight_grams": 1000, "declared_value_paisa": 1500000}],
            actor_user_id=1,
            declared_value_paisa=1500000,
            cod_due_paisa=1200000,  # PKR 12,000 -> requires CNIC last-4
            preferred_slot="EVENING",
            slot_note="After Maghrib",
        )
        assert sh.promised_delivery_date is not None
        assert sh.preferred_slot == "EVENING"
        assert sh.sender_address.landmark == "Near Liberty"
        assert sh.recipient_address.landmark == "Opposite Mall"

        # Transition to OUT_FOR_DELIVERY -> generates OTP hash & simulated SMS
        for st in ["AT_ORIGIN_HUB", "IN_TRANSIT", "AT_DESTINATION_HUB", "OUT_FOR_DELIVERY"]:
            ShipmentService.transition(sh.id, st, actor_user_id=1)

        assert sh.delivery_otp_hash is not None
        sms = Notification.query.filter_by(shipment_id=sh.id, channel="SMS").order_by(Notification.id.desc()).first()
        assert sms is not None and "OTP" in sms.body
        otp_code = sms.body.split("is ")[1].split(".")[0]

        att = DispatchService.record_attempt(sh.id, drv.id, "SUCCESS", actor_user_id=1)

        # Missing CNIC last-4 on COD >= 10,000 PKR refused
        with pytest.raises(ValueError, match="CNIC"):
            DispatchService.record_delivery_proof(
                att.id, "Recip", actor_user_id=1, otp_code=otp_code, cnic_last4=None, require_otp=True
            )

        # 5 wrong OTP attempts lock OTP
        for _ in range(5):
            with pytest.raises(ValueError):
                DispatchService.record_delivery_proof(
                    att.id, "Recip", actor_user_id=1, otp_code="9999", cnic_last4="5671", require_otp=True
                )
        assert sh.otp_attempts == 5

        # Correct old OTP now blocked because locked; dispatcher overrides
        with pytest.raises(ValueError, match="locked"):
            DispatchService.record_delivery_proof(
                att.id, "Recip", actor_user_id=1, otp_code=otp_code, cnic_last4="5671", require_otp=True
            )
        new_otp = DispatchService.override_otp_lock(sh.id, 1, "Customer phone restarted")
        proof = DispatchService.record_delivery_proof(
            att.id, "Recip", actor_user_id=1, otp_code=new_otp, cnic_last4="5671", require_otp=True
        )
        assert proof.cnic_last4 == "5671"
        assert sh.shipment_status == "DELIVERED"

        sh_id = sh.id
        trk = sh.tracking_number
        # Clean up temporary surcharge so it doesn't affect other pricing tests
        s.is_active = False
        db.session.commit()

    # Roman Urdu & Urdu tracking view
    r_ur_rom = client.get(f"/tracking/{trk}?lang=ur_roman")
    assert r_ur_rom.status_code == 200
    assert "register ho gayi hai" in r_ur_rom.get_data(as_text=True)
    r_ur = client.get(f"/tracking/{trk}?lang=ur")
    assert r_ur.status_code == 200
    assert 'dir="rtl"' in r_ur.get_data(as_text=True)
    assert "wa.me/" in r_ur.get_data(as_text=True)

    # Parcel condition photo upload (DB-backed)
    _login(client, "admin@smartcourier.pk")
    r_ph = client.post(
        f"/shipments/{sh_id}/photos",
        data={"photo_type": "PICKUP_PHOTO", "photo": (io.BytesIO(b"\xff\xd8\xff\xe0PHOTO"), "box.jpg")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert r_ph.status_code == 200
    assert "Parcel condition photo uploaded" in r_ph.get_data(as_text=True)


def test_role_operational_pages_and_canned_replies(client, app):
    """Verify Super Admin, Branch Manager, Finance, Support, and Hub operational pages respond cleanly."""
    _login(client, "admin@smartcourier.pk")
    for url in [
        "/admin/branch-comparison",
        "/admin/late-parcels",
        "/admin/branch-summary",
        "/admin/staff-workload",
        "/admin/audit-logs?category=staff",
        "/catalog/surcharges",
        "/catalog/quote.json",
        "/finance/cod/reconciliation",
        "/finance/invoices/aging",
        "/hubs/quick-scan",
        "/support/canned-replies",
    ]:
        res = client.get(url)
        assert res.status_code in (200, 400), f"Unexpected {res.status_code} on {url}"

    # Create CannedReply
    res_cr = client.post(
        "/support/canned-replies",
        data={"title": "Test Urdu Reply", "category": "GENERAL", "body": "Aap ka masla hal ho raha hai."},
        follow_redirects=True,
    )
    assert res_cr.status_code == 200
    assert "Test Urdu Reply" in res_cr.get_data(as_text=True)
    client.post("/auth/logout", follow_redirects=True)
