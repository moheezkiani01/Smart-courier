"""Idempotent Pakistani sample data pack guaranteeing >= 3 rows across all 56 tables."""
import hashlib
from datetime import date, datetime, timedelta
from app.extensions import db
from app.models.auth import LoginSession, User
from app.models.catalog import (
    Customer,
    CustomerAddress,
    CustomerContact,
    PackagingType,
    ParcelCategory,
    RecipientAddress,
    RecipientProfile,
    ServiceType,
)
from app.models.dispatch import (
    DeliveryAttempt,
    DeliveryException,
    DeliveryProof,
    Driver,
    HubTransfer,
    Route,
    RouteStop,
    ShipmentScan,
    TrackingEvent,
    Vehicle,
    VehicleAssignment,
)
from app.models.finance import CodCollection, CodRemittance, Discount, Invoice, Payment, Refund, ShipmentDiscount
from app.models.organization import Branch, Employee, Hub, ServiceZone
from app.models.shipments import PickupAssignment, PickupRequest, Shipment, ShipmentDocument, ShipmentStatusHistory
from app.models.support import (
    AppSetting,
    CustomerFeedback,
    Notification,
    NotificationTemplate,
    SupportTicket,
    TicketMessage,
)


def _ensure_discount(code, dtype, value, max_redemptions=100):
    d = Discount.query.filter_by(code=code).first()
    if not d:
        d = Discount(
            code=code,
            discount_type=dtype,
            value=value,
            valid_from=date(2026, 1, 1),
            valid_until=date(2028, 12, 31),
            max_redemptions=max_redemptions,
        )
        db.session.add(d)
        db.session.flush()
    return d


def _ensure_login_session(email, tag):
    u = User.query.filter_by(email=email, is_deleted=False).first()
    if not u:
        return
    h = hashlib.sha256(f"pk-audit-session:{email}:{tag}".encode()).hexdigest()
    if not LoginSession.query.filter_by(session_hash=h).first():
        now = datetime.utcnow()
        db.session.add(
            LoginSession(
                user_id=u.id,
                session_hash=h,
                started_at=now - timedelta(days=2),
                expires_at=now - timedelta(days=1),
                revoked_at=now - timedelta(days=1),
                ip_hint=f"127.0.0.1 ({tag})",
                created_by=u.id,
            )
        )


def seed_pakistani_pack() -> dict:
    """Populate realistic Pakistani sample entries across branches so all 56 tables have >= 3 rows."""
    stats = {"created_shipments": 0, "created_feedback": 0}

    # 1. Discounts (>= 3)
    d_pk10 = _ensure_discount("PKSTART10", "PERCENTAGE", 1000)
    d_eid200 = _ensure_discount("EID200", "FIXED", 20000)
    _ensure_discount("KHI50", "FIXED", 5000)

    # 2. Inert login sessions (>= 3)
    _ensure_login_session("karachi.manager@smartcourier.pk", "PK_KHI_AUDIT")
    _ensure_login_session("islamabad.manager@smartcourier.pk", "PK_ISB_AUDIT")
    _ensure_login_session("lahore.manager@smartcourier.pk", "PK_LHR_AUDIT")

    # Lookup core references
    branches = {b.code: b for b in Branch.query.filter_by(is_deleted=False).all()}
    hubs = {h.code: h for h in Hub.query.filter_by(is_deleted=False).all()}
    zones = {z.code: z for z in ServiceZone.query.filter_by(is_deleted=False).all()}
    services = {s.code: s for s in ServiceType.query.filter_by(is_deleted=False).all()}
    categories = {c.code: c for c in ParcelCategory.query.filter_by(is_deleted=False).all()}
    packagings = {p.code: p for p in PackagingType.query.filter_by(is_deleted=False).all()}

    admin_user = User.query.filter_by(email="admin@smartcourier.pk").first()
    actor_id = admin_user.id if admin_user else 1

    # 2b. App settings (>= 3)
    for skey, sval, sdesc in [
        ("default_currency", '"PKR"', "Primary billing currency across Pakistan branches"),
        ("support_phone", '"042-111-222-333"', "Central customer support helpline"),
        ("company_name", '"Smart Courier Pakistan"', "Display organization name"),
    ]:
        if not AppSetting.query.filter_by(setting_key=skey).first():
            db.session.add(
                AppSetting(setting_key=skey, value_json=sval, description=sdesc, created_by=actor_id)
            )

    # 2c. Pakistani merchant customers, contacts, addresses & recipients (>= 3 each)
    default_zone = zones.get("ZONE-LHR") or (next(iter(zones.values())) if zones else None)
    pk_customer_specs = [
        ("PK-CUST-KHI-01", "Ahmed Raza Traders", "0300-2211445", "orders@ahmedraza.pk", "ZONE-KHI", "Karachi", "Plot 14, Shahrah-e-Faisal", "75400", "Ayesha Siddiqui", "0321-4455661", "House 18, Gulberg III"),
        ("PK-CUST-LHR-01", "Apex Merchant Ltd", "0321-8899001", "dispatch@apexmerchant.pk", "ZONE-LHR", "Lahore", "Suite 8, Gulberg Boulevard", "54660", "Hassan Raza", "0333-9988771", "Street 4, F-7/2"),
        ("PK-CUST-ISB-01", "Bilal Textiles", "0333-5544332", "logistics@bilaltextiles.pk", "ZONE-ISB", "Islamabad", "Plot 9, I-9 Industrial Area", "44000", "Maryam Noor", "0301-7766552", "House 42, DHA Phase 5"),
    ]
    for code, cname, cphone, cemail, zcode, city, cline1, cpostal, rname, rphone, rline1 in pk_customer_specs:
        cust = Customer.query.filter_by(customer_code=code).first()
        if not cust:
            cust = Customer(
                customer_code=code,
                full_name=cname,
                phone=cphone,
                email=cemail,
                created_by=actor_id,
            )
            db.session.add(cust)
            db.session.flush()
        if not CustomerContact.query.filter_by(customer_id=cust.id).first():
            db.session.add(
                CustomerContact(
                    customer_id=cust.id,
                    name=f"{cname} Billing Desk",
                    phone=cphone,
                    contact_type="BILLING",
                    is_primary=True,
                    created_by=actor_id,
                )
            )
        z_obj = zones.get(zcode) or default_zone
        if z_obj and not CustomerAddress.query.filter_by(customer_id=cust.id).first():
            db.session.add(
                CustomerAddress(
                    customer_id=cust.id,
                    zone_id=z_obj.id,
                    label="Warehouse",
                    line1=cline1,
                    city=city,
                    postal_code=cpostal,
                    created_by=actor_id,
                )
            )
        rec = RecipientProfile.query.filter_by(customer_id=cust.id, name=rname).first()
        if not rec:
            rec = RecipientProfile(
                customer_id=cust.id,
                name=rname,
                phone=rphone,
                email=None,
                created_by=actor_id,
            )
            db.session.add(rec)
            db.session.flush()
        if z_obj and not RecipientAddress.query.filter_by(recipient_id=rec.id).first():
            db.session.add(
                RecipientAddress(
                    recipient_id=rec.id,
                    zone_id=z_obj.id,
                    line1=rline1,
                    city=city,
                    postal_code=cpostal,
                    created_by=actor_id,
                )
            )

    # 2d. Notification templates (>= 3)
    tmpl_specs = [
        ("PARCEL_BOOKED", "IN_APP", "Parcel Booked", "Shipment {tracking} has been booked across Pakistan."),
        ("OUT_FOR_DELIVERY", "SMS", "Out for Delivery", "Rider is en route with shipment {tracking}."),
        ("PARCEL_DELIVERED", "EMAIL", "Parcel Delivered", "Shipment {tracking} was delivered safely."),
    ]
    tmpl_map = {}
    for tcode, tchan, tsubj, tbody in tmpl_specs:
        t = NotificationTemplate.query.filter_by(code=tcode).first()
        if not t:
            t = NotificationTemplate(
                code=tcode,
                channel=tchan,
                subject_template=tsubj,
                body_template=tbody,
                created_by=actor_id,
            )
            db.session.add(t)
            db.session.flush()
        tmpl_map[tcode] = t

    customers = [c for c in Customer.query.filter_by(is_deleted=False).all() if c.customer_code.startswith(("CUST-", "PK-CUST-"))]
    if not customers:
        customers = Customer.query.filter_by(is_deleted=False).all()
    if not customers or not branches or not zones or not services or not categories or not packagings:
        db.session.commit()
        return stats

    cust_default = customers[0]
    svc_default = services.get("OVERNIGHT") or next(iter(services.values()))
    cat_default = categories.get("FRAGILE") or next(iter(categories.values()))
    pkg_default = packagings.get("BOX_MEDIUM") or next(iter(packagings.values()))

    # 3. Three Pakistani branch-diverse completed shipments
    pack_specs = [
        {
            "tracking": "PK-TRK-KHI-9001",
            "origin_b": "BR-KHI-01",
            "dest_b": "BR-LHR-01",
            "origin_z": "ZONE-KHI",
            "dest_z": "ZONE-LHR",
            "from_hub": "HUB-KHI-01",
            "to_hub": "HUB-LHR-01",
            "driver_emp": "EMP-2005",
            "plate": "KHI-2231",
            "route_code": "PK-RT-KHI-9001",
            "discount": d_pk10,
            "cod": 350000,
            "pay_method": "BANK_TRANSFER",
            "pay_ref": "HBL-PK-9001",
            "remit_ref": "HBL-TRF-77821",
            "refund": 10000,
            "receiver": "Ayesha Siddiqui (CNIC 35202-1234567-1)",
            "fail_reason": "Customer ghar par mojood nahi tha",
            "rating": 5,
            "comment": "Bohat tez aur mehfooz delivery, shukriya!",
        },
        {
            "tracking": "PK-TRK-ISB-9002",
            "origin_b": "BR-ISB-01",
            "dest_b": "BR-KHI-01",
            "origin_z": "ZONE-ISB",
            "dest_z": "ZONE-KHI",
            "from_hub": "HUB-ISB-01",
            "to_hub": "HUB-KHI-01",
            "driver_emp": "EMP-3005",
            "plate": "ISB-4410",
            "route_code": "PK-RT-ISB-9002",
            "discount": d_eid200,
            "cod": 220000,
            "pay_method": "SIMULATED_ONLINE",
            "pay_ref": "ONL-PK-9002",
            "remit_ref": "UBL-TRF-88210",
            "refund": 5000,
            "receiver": "Hassan Raza (F-7 Markaz)",
            "fail_reason": None,
            "rating": 4,
            "comment": "Delivery time par mili aur parcel bilkul theek tha.",
        },
        {
            "tracking": "PK-TRK-LHR-9003",
            "origin_b": "BR-LHR-01",
            "dest_b": "BR-ISB-01",
            "origin_z": "ZONE-LHR",
            "dest_z": "ZONE-ISB",
            "from_hub": "HUB-LHR-01",
            "to_hub": "HUB-ISB-01",
            "driver_emp": "EMP-1005",
            "plate": "LE-24-9001",
            "route_code": "PK-RT-LHR-9003",
            "discount": _ensure_discount("KHI50", "FIXED", 5000),
            "cod": 180000,
            "pay_method": "CASH",
            "pay_ref": "RCPT-PK-9003",
            "remit_ref": "MCB-TRF-99104",
            "refund": 5000,
            "receiver": "Maryam Noor (DHA Phase 5)",
            "fail_reason": "Wrong landmark on street",
            "rating": 3,
            "comment": "Pehli koshish par call miss hui lekin agli subah deliver ho gaya.",
        },
        {
            "tracking": "PK-TRK-LHR-9004",
            "origin_b": "BR-LHR-01",
            "dest_b": "BR-KHI-01",
            "origin_z": "ZONE-LHR",
            "dest_z": "ZONE-KHI",
            "from_hub": "HUB-LHR-01",
            "to_hub": "HUB-KHI-01",
            "driver_emp": "EMP-1005",
            "plate": "LE-24-9001",
            "route_code": "PK-RT-LHR-9004",
            "discount": None,
            "cod": 0,
            "pay_method": "CASH",
            "pay_ref": "RCPT-PK-9004",
            "remit_ref": None,
            "refund": None,
            "receiver": "Bilal Raza",
            "fail_reason": "Shop closed at evening",
            "rating": 5,
            "comment": "Fast overnight delivery!",
        },
    ]

    from app.services.shipment_service import ShipmentService

    tmpl_list = list(tmpl_map.values())
    for idx, sp in enumerate(pack_specs):
        sh = Shipment.query.filter_by(tracking_number=sp["tracking"]).first()
        orig_b = branches.get(sp["origin_b"])
        dest_b = branches.get(sp["dest_b"])
        orig_z = zones.get(sp["origin_z"])
        dest_z = zones.get(sp["dest_z"])
        if not orig_b or not dest_b or not orig_z or not dest_z:
            continue

        if not sh:
            sh = ShipmentService.book_shipment(
                customer_id=customers[idx % len(customers)].id,
                origin_branch_id=orig_b.id,
                destination_branch_id=dest_b.id,
                service_type_id=svc_default.id,
                parcel_category_id=cat_default.id,
                packaging_type_id=pkg_default.id,
                sender_data={
                    "name": "Ahmed Raza Traders",
                    "phone": "0300-1112233",
                    "zone_id": orig_z.id,
                    "line1": f"Plot {12 + idx}, Commercial Area",
                    "city": orig_b.city,
                    "postal_code": orig_z.postal_prefix or "54000",
                },
                recipient_data={
                    "name": sp["receiver"].split(" (")[0],
                    "phone": "0322-7654321",
                    "zone_id": dest_z.id,
                    "line1": f"House {20 + idx}, Main Sector",
                    "city": dest_b.city,
                    "postal_code": dest_z.postal_prefix or "44000",
                },
                items_data=[{
                    "description": "Pakistani Crockery & Textile Parcel",
                    "quantity": 1,
                    "weight_grams": 1500,
                    "declared_value_paisa": 1200000,
                }],
                actor_user_id=actor_id,
                declared_value_paisa=1200000,
                cod_due_paisa=sp["cod"],
                discount_code=sp["discount"].code if sp["discount"] else None,
                schedule_pickup=True,
                pickup_notes="Pakistani pack pickup verification",
            )
            sh.tracking_number = sp["tracking"]
            sh.shipment_status = "DELIVERED"
            db.session.flush()
            stats["created_shipments"] += 1

        # Pickup assignment
        emp = Employee.query.filter_by(employee_no=sp["driver_emp"]).first() or Employee.query.first()
        drv = Driver.query.filter_by(employee_id=emp.id).first() if emp else Driver.query.first()
        veh = Vehicle.query.filter_by(plate_number=sp["plate"]).first() or Vehicle.query.first()
        pr = PickupRequest.query.filter_by(shipment_id=sh.id).first()
        if pr and emp and not PickupAssignment.query.filter_by(pickup_request_id=pr.id).first():
            pr.pickup_status = "COMPLETED"
            db.session.add(
                PickupAssignment(
                    pickup_request_id=pr.id,
                    employee_id=emp.id,
                    driver_id=drv.id if drv else None,
                    vehicle_id=veh.id if veh else None,
                    assigned_at=datetime.utcnow() - timedelta(days=2),
                    completed_at=datetime.utcnow() - timedelta(days=2),
                    created_by=actor_id,
                )
            )

        # Hub transfer & scan
        fh = hubs.get(sp["from_hub"])
        th = hubs.get(sp["to_hub"])
        if fh and th and emp and not HubTransfer.query.filter_by(shipment_id=sh.id).first():
            db.session.add(
                HubTransfer(
                    shipment_id=sh.id,
                    from_hub_id=fh.id,
                    to_hub_id=th.id,
                    initiated_by_employee_id=emp.id,
                    received_by_employee_id=emp.id,
                    departed_at=datetime.utcnow() - timedelta(days=1),
                    received_at=datetime.utcnow() - timedelta(hours=18),
                    transfer_status="RECEIVED",
                    created_by=actor_id,
                )
            )
            db.session.add(
                ShipmentScan(
                    shipment_id=sh.id,
                    hub_id=th.id,
                    scanned_by_employee_id=emp.id,
                    scan_code="INBOUND",
                    notes="Received in good condition",
                    created_by=actor_id,
                )
            )

        # Route, VehicleAssignment & RouteStop
        if drv and veh:
            rt = Route.query.filter_by(route_code=sp["route_code"]).first()
            if not rt:
                rt = Route(
                    branch_id=orig_b.id,
                    driver_id=drv.id,
                    vehicle_id=veh.id,
                    route_code=sp["route_code"],
                    route_date=date.today(),
                    route_status="COMPLETED",
                    created_by=actor_id,
                )
                db.session.add(rt)
                db.session.flush()
            if not VehicleAssignment.query.filter_by(route_id=rt.id).first():
                db.session.add(
                    VehicleAssignment(
                        vehicle_id=veh.id,
                        driver_id=drv.id,
                        route_id=rt.id,
                        assigned_at=datetime.utcnow() - timedelta(hours=12),
                        released_at=datetime.utcnow() - timedelta(hours=2),
                        created_by=actor_id,
                    )
                )
            stop = RouteStop.query.filter_by(route_id=rt.id, shipment_id=sh.id).first()
            if not stop:
                stop = RouteStop(
                    route_id=rt.id,
                    shipment_id=sh.id,
                    stop_sequence=1,
                    stop_type="DELIVERY",
                    scheduled_at=datetime.utcnow() - timedelta(hours=6),
                    completed_at=datetime.utcnow() - timedelta(hours=3),
                    created_by=actor_id,
                )
                db.session.add(stop)
                db.session.flush()

            # Delivery attempt + optional exception + proof
            if sp["fail_reason"] and not DeliveryException.query.filter_by(shipment_id=sh.id).first():
                fail_att = DeliveryAttempt(
                    shipment_id=sh.id,
                    route_stop_id=stop.id,
                    driver_id=drv.id,
                    attempted_at=datetime.utcnow() - timedelta(hours=10),
                    outcome="FAILED",
                    failure_reason=sp["fail_reason"],
                    created_by=actor_id,
                )
                db.session.add(fail_att)
                db.session.flush()
                db.session.add(
                    DeliveryException(
                        shipment_id=sh.id,
                        delivery_attempt_id=fail_att.id,
                        exception_code="DELIVERY_ISSUE",
                        explanation=sp["fail_reason"],
                        opened_at=datetime.utcnow() - timedelta(hours=10),
                        resolved_at=datetime.utcnow() - timedelta(hours=4),
                        created_by=actor_id,
                    )
                )

            if not DeliveryProof.query.filter_by(shipment_id=sh.id).first():
                ok_att = DeliveryAttempt(
                    shipment_id=sh.id,
                    route_stop_id=stop.id,
                    driver_id=drv.id,
                    attempted_at=datetime.utcnow() - timedelta(hours=3),
                    outcome="SUCCESS",
                    created_by=actor_id,
                )
                db.session.add(ok_att)
                db.session.flush()
                db.session.add(
                    DeliveryProof(
                        shipment_id=sh.id,
                        delivery_attempt_id=ok_att.id,
                        received_by_name=sp["receiver"],
                        delivered_at=datetime.utcnow() - timedelta(hours=3),
                        created_by=actor_id,
                    )
                )

            # COD collection & remittance
            if sp["cod"] > 0 and not CodCollection.query.filter_by(shipment_id=sh.id).first():
                coll = CodCollection(
                    shipment_id=sh.id,
                    collected_by_driver_id=drv.id,
                    amount_paisa=sp["cod"],
                    collected_at=datetime.utcnow() - timedelta(hours=3),
                    collection_status="REMITTED",
                    created_by=actor_id,
                )
                db.session.add(coll)
                db.session.flush()
                if emp:
                    db.session.add(
                        CodRemittance(
                            cod_collection_id=coll.id,
                            received_by_employee_id=emp.id,
                            amount_paisa=sp["cod"],
                            remitted_at=datetime.utcnow() - timedelta(hours=1),
                            reference_code=sp["remit_ref"],
                            remittance_status="COMPLETED",
                            created_by=actor_id,
                        )
                    )

        # Document
        if not ShipmentDocument.query.filter_by(shipment_id=sh.id).first():
            db.session.add(
                ShipmentDocument(
                    shipment_id=sh.id,
                    uploaded_by_user_id=actor_id,
                    document_type="WAYBILL",
                    stored_filename=f"waybill_{sh.tracking_number}.pdf",
                    original_filename=f"waybill_{sh.tracking_number}.pdf",
                    mime_type="application/pdf",
                    file_size=4096,
                    created_by=actor_id,
                )
            )

        # Invoice payment & refund
        inv = Invoice.query.filter_by(shipment_id=sh.id).first()
        if inv and not Payment.query.filter_by(invoice_id=inv.id).first():
            pay = Payment(
                invoice_id=inv.id,
                received_by_employee_id=emp.id if emp else None,
                amount_paisa=inv.total_paisa,
                method=sp["pay_method"],
                reference_code=sp["pay_ref"],
                paid_at=datetime.utcnow() - timedelta(hours=2),
                payment_status="SETTLED",
                created_by=actor_id,
            )
            db.session.add(pay)
            db.session.flush()
            inv.invoice_status = "PAID"
            if sp["refund"] and emp:
                db.session.add(
                    Refund(
                        payment_id=pay.id,
                        authorized_by_employee_id=emp.id,
                        amount_paisa=min(sp["refund"], pay.amount_paisa),
                        reason="Partial damage adjustment (PK sample)",
                        refund_status="PROCESSED",
                        requested_at=datetime.utcnow() - timedelta(hours=1),
                        processed_at=datetime.utcnow(),
                        created_by=actor_id,
                    )
                )

        # Ensure ShipmentDiscount row if discount applied
        if sp["discount"] and not ShipmentDiscount.query.filter_by(shipment_id=sh.id).first():
            db.session.add(
                ShipmentDiscount(
                    shipment_id=sh.id,
                    discount_id=sp["discount"].id,
                    applied_amount_paisa=5000,
                    created_by=actor_id,
                )
            )

        # CustomerFeedback (56th table)
        if not CustomerFeedback.query.filter_by(shipment_id=sh.id).first():
            db.session.add(
                CustomerFeedback(
                    shipment_id=sh.id,
                    customer_id=sh.customer_id,
                    rating=sp["rating"],
                    comment=sp["comment"],
                    submitted_at=datetime.utcnow(),
                    created_by=actor_id,
                )
            )
            stats["created_feedback"] += 1

        # Notifications (>= 3)
        if not Notification.query.filter_by(shipment_id=sh.id).first():
            tmpl = tmpl_list[idx % len(tmpl_list)] if tmpl_list else None
            db.session.add(
                Notification(
                    user_id=actor_id,
                    customer_id=sh.customer_id,
                    shipment_id=sh.id,
                    template_id=tmpl.id if tmpl else None,
                    channel=tmpl.channel if tmpl else "IN_APP",
                    recipient=sp["receiver"],
                    subject=f"Update for {sh.tracking_number}",
                    body=f"Shipment {sh.tracking_number} status is {sh.shipment_status}.",
                    delivery_status="SENT",
                    created_for_event_at=datetime.utcnow() - timedelta(hours=2),
                    sent_at=datetime.utcnow() - timedelta(hours=2),
                    created_by=actor_id,
                )
            )

        # Support tickets & messages (>= 3)
        tkt_no = f"PK-TKT-{9001 + idx}"
        tkt = SupportTicket.query.filter_by(ticket_number=tkt_no).first()
        if not tkt:
            tkt = SupportTicket(
                ticket_number=tkt_no,
                customer_id=sh.customer_id,
                shipment_id=sh.id,
                assigned_employee_id=emp.id if emp else None,
                subject=f"Delivery inquiry for {sh.tracking_number}",
                priority="MEDIUM",
                ticket_status="RESOLVED",
                opened_at=datetime.utcnow() - timedelta(hours=5),
                closed_at=datetime.utcnow() - timedelta(hours=1),
                created_by=actor_id,
            )
            db.session.add(tkt)
            db.session.flush()
        if not TicketMessage.query.filter_by(ticket_id=tkt.id).first():
            db.session.add(
                TicketMessage(
                    ticket_id=tkt.id,
                    sender_user_id=actor_id,
                    sender_customer_id=sh.customer_id,
                    body=f"Branch operations confirmed delivery for {sh.tracking_number}.",
                    is_internal=False,
                    posted_at=datetime.utcnow() - timedelta(hours=1),
                    created_by=actor_id,
                )
            )

    db.session.commit()
    return stats
