"""Dashboard demo pack seeder.

Seeds a fuller demo dataset so every area of the admin dashboard shows a
few real entries: bookings in every status family, late parcels, failed
to-reschedule, pending COD handovers and refunds, COD collected today,
revenue paid today, open tickets, routes, vehicles, driver runs and cash
in hand, plus the supporting rows (invoices, payments, scans, transfers,
pickup requests, notifications) the related list pages read.

Design rules (no silent failures):
- Every seeded area is reported as a structured item: expected minimum,
  rows created by this run, rows found afterwards, and PASS/FAIL status.
  A section that raises, a missing prerequisite, or a count below its
  minimum is recorded on its item with the reason -- never swallowed.
- Seeding continues past a failed section so one bad area does not hide
  the rest; the run's overall status becomes ``partial_failure``.
- Idempotent: every row is created only if its unique key (tracking
  number, invoice number, ticket number, route code, plate number,
  handover number) is not already present, and a marker AppSetting
  (``DASHBOARD_DEMO_PACK_V1``) records the pack. A second run creates
  zero rows and re-verifies the counts.
- All dates are relative to TODAY -- nothing is hardcoded to a calendar
  date. Booked dates spread over the last 14 days so the 7/30/90-day
  charts and week-over-week change are non-empty.
- No OTP value is ever stored or displayed (the model keeps only a hash).
- No new login users are created: the pack belongs to the exact demo
  logins (customer@smartcourier.pk / driver1@smartcourier.pk) when they
  exist, else the previous fallbacks, plus existing branch staff.
- Seeding alone goes stale (create-only rows keep their first dates), so
  every seed run ends with the once-per-day refresh at the bottom of this
  module: the same demo-keyed rows are re-dated and repaired relative to
  today. Real rows are never touched; see _refresh_pack.
"""
import json
from datetime import date, datetime, time, timedelta

from sqlalchemy import or_

from app.extensions import db
from app.models.auth import User
from app.models.catalog import (
    Customer,
    CustomerAddress,
    ParcelCategory,
    PackagingType,
    RateCard,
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
from app.models.finance import (
    CodCollection,
    CodHandover,
    CodHandoverItem,
    CodRemittance,
    Invoice,
    InvoiceItem,
    Payment,
    Refund,
)
from app.models.organization import Branch, Employee, Hub, ServiceZone
from app.models.shipments import (
    PickupRequest,
    Shipment,
    ShipmentAddress,
    ShipmentItem,
    ShipmentService as ShipmentQuote,
    ShipmentStatusHistory,
)
from app.models.support import (
    AppSetting,
    Notification,
    NotificationTemplate,
    SupportTicket,
    TicketMessage,
)

MARKER_KEY = "DASHBOARD_DEMO_PACK_V1"
REFRESH_MARKER_KEY = "DASHBOARD_DEMO_REFRESH_V1"
# The exact viva logins the pack must belong to (see
# viva_demo_accounts_service). The pack was originally seeded under the
# viva *merchant* customer, so the customer@ login saw almost nothing.
DEMO_CUSTOMER_EMAIL = "customer@smartcourier.pk"
DEMO_DRIVER_EMAIL = "driver1@smartcourier.pk"
TRACKING_PREFIX = "SC-DASH-"
INVOICE_PREFIX = "INV-DASH-"
TICKET_PREFIX = "TKT-DASH-"
ROUTE_PREFIX = "ROUTE-DASH-"
VEHICLE_PREFIX = "DASH-"
HANDOVER_PREFIX = "HO-DASH-"

# (item key, dashboard label, minimum rows the dashboard must show)
ITEM_DEFS = [
    ("shipments_booked", "Shipments at booking (BOOKED / PICKUP_ASSIGNED / PICKED_UP)", 3),
    ("shipments_in_transit", "Shipments in transit (IN_TRANSIT / OUT_FOR_DELIVERY / AT_DESTINATION_HUB)", 3),
    ("shipments_delivered", "Shipments delivered", 3),
    ("shipments_failed", "Shipments failed delivery", 2),
    ("late_parcels", "Late parcels (Today strip)", 3),
    ("failed_to_reschedule", "Failed to reschedule (Today strip)", 2),
    ("cod_handovers_pending", "COD deposits to approve (Today strip)", 3),
    ("refunds_pending", "Pending refunds (Today strip)", 3),
    ("cod_collected_today", "COD collected today", 3),
    ("revenue_payments_today", "Revenue payments settled today", 2),
    ("tickets_open", "Open tickets", 2),
    ("tickets_resolved", "Resolved tickets", 1),
    ("routes", "Active routes", 3),
    ("vehicles", "Fleet vehicles", 3),
    ("driver_runs", "Driver runs (My Runs)", 3),
    ("cash_in_hand", "Cash in hand (driver COD outstanding)", 3),
    ("invoices", "Invoices for demo shipments", 15),
    ("ops_supporting", "Supporting rows (scans / transfers / pickups / notifications)", 1),
    # Freshness / richness guarantees (daily refresh). Money items are
    # measured in paisa, so a minimum of 1 means "strictly above Rs. 0".
    ("bookings_today", "Demo bookings today", 1),
    ("bookings_last_7d", "Demo bookings in the last 7 days", 5),
    ("revenue_today_paisa", "Revenue today (paisa, must be > 0)", 1),
    ("cod_today_paisa", "COD collected today (paisa, must be > 0)", 1),
    ("demo_customer_parcels", "Demo customer parcels (customer@ login)", 10),
    ("demo_customer_in_progress", "Demo customer parcels in progress", 3),
    ("demo_customer_delivered", "Demo customer parcels delivered", 3),
    ("demo_customer_unpaid", "Demo customer unpaid invoices (balance > 0)", 1),
    ("demo_customer_tickets", "Demo customer support tickets", 2),
    ("demo_customer_address", "Demo customer saved addresses", 1),
    ("driver_stops_today", "Demo driver open stops today (driver1@ login)", 2),
    ("driver_delivered", "Demo driver delivered parcels (on his routes)", 2),
    ("driver_handovers_pending", "Demo driver COD handovers pending approval", 1),
    ("demo_routes_with_stops", "Demo routes that have stops", 4),
]

# Items measured against the pack itself (not the global dashboard), used
# by verify_dashboard_demo: global counts could hide a broken demo login.
PACK_SCOPED_KEYS = {
    "invoices", "ops_supporting", "bookings_today", "bookings_last_7d",
    "revenue_today_paisa", "cod_today_paisa", "demo_customer_parcels",
    "demo_customer_in_progress", "demo_customer_delivered",
    "demo_customer_unpaid", "demo_customer_tickets", "demo_customer_address",
    "driver_stops_today", "driver_delivered", "driver_handovers_pending",
    "demo_routes_with_stops",
}

# One spec per demo shipment. booked_days_ago spreads bookings over the
# last 14 days; promised_offset is days from today (negative = overdue).
SHIPMENT_SPECS = [
    dict(ref="01", status="BOOKED", booked_days_ago=13, promised_offset=-2,
         origin="Lahore", dest="Islamabad", recipient="Advocate Zeeshan",
         phone="+923331112233", addr="High Court Chambers, Mall Road",
         item="Legal documents — High Court file", weight=400,
         service="EXPRESS", category="DOC", packaging="FLYER_S", cod_due=0),
    dict(ref="02", status="PICKUP_ASSIGNED", booked_days_ago=9, promised_offset=-1,
         origin="Lahore", dest="Karachi", recipient="Zainab Market Boutique",
         phone="+923215556677", addr="Shop 45, Saddar Town",
         item="Clothing parcel — lawn suits", weight=900,
         service="STANDARD", category="APPAREL", packaging="BOX_M", cod_due=150000,
         pickup=True),
    dict(ref="03", status="PICKED_UP", booked_days_ago=2, promised_offset=1,
         origin="Karachi", dest="Lahore", recipient="Gulberg Tech Lab",
         phone="+923456667788", addr="Block B2, MM Alam Road",
         item="Mobile accessories", weight=600,
         service="STANDARD", category="ELECTRONICS", packaging="BOX_M", cod_due=200000,
         pickup=True),
    dict(ref="04", status="IN_TRANSIT", booked_days_ago=11, promised_offset=-3,
         origin="Lahore", dest="Karachi", recipient="Babar Azam (Retail Store)",
         phone="+923214455667", addr="Shop 4, Clifton Center, Block 5",
         item="Textile samples", weight=1200,
         service="STANDARD", category="GENERAL", packaging="BOX_M", cod_due=300000,
         scan="HUB_DEPARTURE", transfer=("Lahore", "Karachi", "IN_TRANSIT")),
    dict(ref="05", status="OUT_FOR_DELIVERY", booked_days_ago=6, promised_offset=0,
         origin="Lahore", dest="Lahore", recipient="Fatima Noor",
         phone="+923224449900", addr="House 22, Model Town",
         item="Cosmetics parcel", weight=500,
         service="SAME_DAY", category="GENERAL", packaging="FLYER_S", cod_due=150000,
         scan="HUB_ARRIVAL", route="ROUTE-DASH-LHR-01", stop_type="DELIVERY"),
    dict(ref="06", status="AT_DESTINATION_HUB", booked_days_ago=1, promised_offset=2,
         origin="Islamabad", dest="Lahore", recipient="Dr. Salman Qureshi",
         phone="+923335557788", addr="Sector F-7/2, Islamabad",
         item="Books — CSS preparation set", weight=2000,
         service="STANDARD", category="GENERAL", packaging="BOX_L", cod_due=0,
         scan="HUB_ARRIVAL", transfer=("Islamabad", "Lahore", "RECEIVED"),
         route="ROUTE-DASH-LHR-02", stop_type="DELIVERY"),
    dict(ref="07", status="DELIVERED", booked_days_ago=12, promised_offset=-9,
         origin="Lahore", dest="Karachi", recipient="Babar Azam (Retail Store)",
         phone="+923214455667", addr="Shop 4, Clifton Center, Block 5",
         item="Cotton fabric rolls", weight=3000,
         service="STANDARD", category="GENERAL", packaging="BOX_L", cod_due=250000,
         paid_days_ago=2, collection="REMITTED", refund=("OVERCHARGE", 5000)),
    dict(ref="08", status="DELIVERED", booked_days_ago=7, promised_offset=-4,
         origin="Karachi", dest="Islamabad", recipient="Ayesha Siddiqui",
         phone="+923214445566", addr="House 7, F-8 Markaz, Islamabad",
         item="Dry fruits gift box", weight=1500,
         service="EXPRESS", category="GENERAL", packaging="BOX_M", cod_due=350000,
         paid_days_ago=0, collection="COLLECTED_TODAY"),
    dict(ref="09", status="DELIVERED", booked_days_ago=0, promised_offset=1,
         origin="Lahore", dest="Lahore", recipient="Hassan Raza",
         phone="+923007778899", addr="Flat 3, Gulberg III, Lahore",
         item="Pharmacy medicines", weight=800,
         service="SAME_DAY", category="FRAGILE", packaging="BOX_M", cod_due=180000,
         paid_days_ago=0, collection="COLLECTED_TODAY"),
    dict(ref="10", status="DELIVERY_FAILED", booked_days_ago=10, promised_offset=-5,
         origin="Lahore", dest="Lahore", recipient="Raza Gillani",
         phone="+923001239999", addr="Plaza 9, Johar Town, Lahore",
         item="Leather wallet", weight=600,
         service="STANDARD", category="GENERAL", packaging="FLYER_S", cod_due=0,
         attempt=("FAILED", "UNAVAILABLE", "House was locked, phone unreachable")),
    dict(ref="11", status="DELIVERY_FAILED", booked_days_ago=3, promised_offset=-1,
         origin="Islamabad", dest="Lahore", recipient="Mahnoor Fatima",
         phone="+923345556677", addr="Street 4, DHA Phase 5, Lahore",
         item="Glass decoration piece", weight=1100,
         service="STANDARD", category="FRAGILE", packaging="BOX_M", cod_due=120000,
         attempt=("FAILED", "RECIPIENT_REFUSED", "Recipient refused the parcel at the door")),
    dict(ref="12", status="DELIVERED", booked_days_ago=5, promised_offset=-2,
         origin="Lahore", dest="Islamabad", recipient="Bilal Hussain",
         phone="+923214556677", addr="House 11, G-9/2, Islamabad",
         item="Spices gift hamper", weight=1000,
         service="STANDARD", category="GENERAL", packaging="BOX_M", cod_due=220000,
         paid_days_ago=0, collection="COLLECTED_TODAY"),
    dict(ref="13", status="DELIVERED", booked_days_ago=8, promised_offset=-6,
         origin="Karachi", dest="Lahore", recipient="Sana Tariq",
         phone="+923334445566", addr="House 5, Model Town, Lahore",
         item="Handmade shawls", weight=1800,
         service="STANDARD", category="APPAREL", packaging="BOX_L", cod_due=280000,
         paid_days_ago=2, collection="SUBMITTED", handover=1,
         refund=("DAMAGED_LOST", 12000)),
    dict(ref="14", status="DELIVERED", booked_days_ago=4, promised_offset=-3,
         origin="Islamabad", dest="Karachi", recipient="Omar Farooq",
         phone="+923215667788", addr="Flat 8, PECHS Block 2, Karachi",
         item="Office stationery bulk", weight=2500,
         service="STANDARD", category="GENERAL", packaging="BOX_L", cod_due=400000,
         paid_days_ago=1, collection="SUBMITTED", handover=2,
         refund=("OTHER", 7500)),
    dict(ref="15", status="DELIVERED", booked_days_ago=2, promised_offset=-1,
         origin="Lahore", dest="Islamabad", recipient="Hira Malik",
         phone="+923326667788", addr="House 9, F-10/3, Islamabad",
         item="Kids toys set", weight=1300,
         service="EXPRESS", category="GENERAL", packaging="BOX_M", cod_due=320000,
         paid_days_ago=1, collection="SUBMITTED", handover=3),
]

VEHICLE_SPECS = [
    dict(plate="DASH-LHR-01", branch_city="Lahore", vtype="VAN", capacity=850000),
    dict(plate="DASH-KHI-01", branch_city="Karachi", vtype="VAN", capacity=500000),
    dict(plate="DASH-ISB-01", branch_city="Islamabad", vtype="MOTORCYCLE", capacity=30000),
]

ROUTE_SPECS = [
    dict(code="ROUTE-DASH-LHR-01", branch_city="Lahore", vehicle_plate="DASH-LHR-01",
         date_offset=0, status="IN_PROGRESS",
         stops=[("05", "DELIVERY", 1), ("03", "PICKUP", 2)]),
    dict(code="ROUTE-DASH-LHR-02", branch_city="Lahore", vehicle_plate="DASH-LHR-01",
         date_offset=1, status="PLANNED",
         stops=[("02", "DELIVERY", 1), ("06", "DELIVERY", 2)]),
    dict(code="ROUTE-DASH-KHI-01", branch_city="Karachi", vehicle_plate="DASH-KHI-01",
         date_offset=0, status="ACTIVE",
         stops=[("04", "DELIVERY", 1)]),
    # Yesterday's completed run. Without a delivered parcel on one of his
    # own route stops the demo driver's dashboard showed Delivered = 0,
    # because the driver scope is "shipments on my routes" (main routes
    # _scoped_shipments_query), not "attempts I made". 14/15 are the two
    # parcels delivered yesterday with COD submitted for approval.
    dict(code="ROUTE-DASH-LHR-HIST", branch_city="Lahore", vehicle_plate="DASH-LHR-01",
         date_offset=-1, status="COMPLETED",
         stops=[("14", "DELIVERY", 1), ("15", "DELIVERY", 2)]),
]

HANDOVER_SPECS = [
    dict(number="HO-DASH-0001", shipment_ref="13", channel="JAZZCASH",
         reference="JC-DASH-0001", hours_ago=2),
    dict(number="HO-DASH-0002", shipment_ref="14", channel="EASYPAISA",
         reference="EP-DASH-0002", hours_ago=1),
    dict(number="HO-DASH-0003", shipment_ref="15", channel="MEEZAN",
         reference="MZ-DASH-0003", hours_ago=3),
]

TICKET_SPECS = [
    dict(number="TKT-DASH-0001", shipment_ref="10", priority="HIGH",
         status="OPEN",
         subject="Failed delivery — please re-attempt tomorrow after 3 PM",
         opened_days_ago=1,
         thread=[("customer", "Hello, my customer was at work when the rider visited. Please try again tomorrow after 3 PM."),
                 ("support", "Noted. The re-attempt is scheduled for tomorrow afternoon after 3 PM.")]),
    dict(number="TKT-DASH-0002", shipment_ref="04", priority="MEDIUM",
         status="OPEN",
         subject="Where is my parcel? Still in transit to Karachi",
         opened_days_ago=0,
         thread=[("customer", "My parcel left Lahore 6 days ago. Can you confirm when it reaches Karachi?")]),
    dict(number="TKT-DASH-0003", shipment_ref="07", priority="LOW",
         status="RESOLVED",
         subject="Invoice copy needed for delivered parcel",
         opened_days_ago=3,
         thread=[("customer", "Please send me the invoice copy for this delivery."),
                 ("support", "Invoice copy attached to your account. Thank you.")]),
]


def _item(key, label, minimum, created=0, found=0, status="FAIL", detail="", error=None):
    return {
        "key": key,
        "label": label,
        "expected_min": minimum,
        "created": created,
        "found": found,
        "status": status,
        "detail": detail,
        "error": error,
    }


def format_report_table(result):
    """Render a seed/verify result dict as a plain-text PASS/FAIL table."""
    lines = []
    title = "SMART COURIER — DASHBOARD DEMO PACK REPORT"
    lines.append("=" * 100)
    lines.append(title)
    lines.append("=" * 100)
    lines.append(f"Status: {result.get('status')} | {result.get('message', '')}")
    if result.get("driver_email"):
        lines.append(f"Driver (My Runs / Cash in Hand): {result['driver_email']}")
    lines.append("-" * 100)
    lines.append(f"{'Area':<52} {'Min':>4} {'Created':>8} {'Found':>6}  {'Status':<8} Detail")
    lines.append("-" * 100)
    for it in result.get("items", []):
        lines.append(
            f"{it['label'][:52]:<52} {it['expected_min']:>4} {it['created']:>8} "
            f"{it['found']:>6}  {it['status']:<8} {it.get('detail', '')}"
        )
        if it.get("error"):
            lines.append(f"{'':<52} {'':>4} {'':>8} {'':>6}  {'':<8} ERROR: {it['error']}")
    lines.append("=" * 100)
    failures = result.get("failures") or []
    if failures:
        lines.append(f"FAILURES: {len(failures)} item(s) below minimum or errored: " + ", ".join(failures))
    else:
        lines.append("All items PASS.")
    lines.append("=" * 100)
    return "\n".join(lines)


def _today_window(on_date=None):
    today = on_date or date.today()
    start = datetime.combine(today, datetime.min.time())
    return today, start, start + timedelta(days=1)


def _today_noon():
    today = date.today()
    return datetime.combine(today, time(12, 0))


class _Ctx:
    """Resolved actors/catalog plus per-run created counters and errors."""

    def __init__(self):
        self.created = {key: 0 for key, _label, _min in ITEM_DEFS}
        self.errors = {}
        self.missing = []
        self.notes = []
        self.customer = None
        self.customer_user = None
        self.admin_user = None
        self.driver = None
        self.driver_user = None
        self.demo_customer = None  # exact customer@ login's Customer, or None
        self.demo_driver = None    # exact driver1@ login's Driver, or None
        self.booking_employee = None
        self.finance_employee = None
        self.support_employee = None
        self.support_user = None
        self.hub_employee = None
        self.branches = {}
        self.zones = {}
        self.hubs = {}
        self.services = {}
        self.categories = {}
        self.packagings = {}

    def bump(self, key, n=1):
        self.created[key] = self.created.get(key, 0) + n

    def fail(self, key, reason):
        self.errors.setdefault(key, reason)


def _resolve_prereqs():
    """Resolve every actor/catalog row the pack needs.

    Nothing is created here: a missing prerequisite is recorded in
    ctx.missing and the dependent sections FAIL loudly instead of
    inventing users or catalog rows.
    """
    ctx = _Ctx()
    ctx.admin_user = User.query.filter_by(email="admin@smartcourier.pk", is_deleted=False).first()
    # The EXACT demo customer login first. This pack used to prefer the
    # viva *merchant* customer, so on the live DB (where both exist) all
    # 15 parcels belonged to a customer nobody logs in as and the
    # customer@ dashboard showed 1 booked / 0 delivered / Rs. 0. Resolve
    # through the login user (Customer.email can drift), then by email.
    demo_cust_user = User.query.filter_by(email=DEMO_CUSTOMER_EMAIL, is_deleted=False).first()
    ctx.demo_customer = (
        (Customer.query.filter_by(user_id=demo_cust_user.id, is_deleted=False).first()
         if demo_cust_user else None)
        or Customer.query.filter_by(email=DEMO_CUSTOMER_EMAIL, is_deleted=False).first()
    )
    ctx.customer = (
        ctx.demo_customer
        or Customer.query.filter_by(email="viva.merchant@smartcourier.pk", is_deleted=False).first()
        or Customer.query.filter_by(customer_code="CUST-PK-1001", is_deleted=False).first()
        or Customer.query.filter_by(is_deleted=False).first()
    )
    if not ctx.customer:
        ctx.missing.append("customer (no Customer row: run seed_all / seed-viva-full first)")
    else:
        ctx.customer_user = User.query.filter_by(id=ctx.customer.user_id, is_deleted=False).first() if ctx.customer.user_id else None

    # The EXACT demo driver login first (driver1@), else the first driver
    # in the database (the one the Super Admin "My Runs" / "Cash in Hand"
    # pages fall back to).
    demo_drv_user = User.query.filter_by(email=DEMO_DRIVER_EMAIL, is_deleted=False).first()
    if demo_drv_user:
        demo_emp = Employee.query.filter_by(user_id=demo_drv_user.id, is_deleted=False).first()
        if demo_emp:
            ctx.demo_driver = Driver.query.filter_by(
                employee_id=demo_emp.id, is_deleted=False).first()
    ctx.driver = ctx.demo_driver or Driver.query.filter_by(
        is_deleted=False).order_by(Driver.id).first()
    if not ctx.driver:
        ctx.missing.append("driver (no Driver row: run seed_all first)")
    else:
        ctx.driver_user = ctx.driver.employee.user if ctx.driver.employee else None

    def _employee_by_email(email):
        user = User.query.filter_by(email=email, is_deleted=False).first()
        if not user:
            return None
        return Employee.query.filter_by(user_id=user.id, is_deleted=False).first()

    ctx.booking_employee = _employee_by_email("booking.lahore@smartcourier.pk") or Employee.query.filter_by(is_deleted=False).first()
    ctx.finance_employee = _employee_by_email("finance@smartcourier.pk")
    ctx.support_employee = _employee_by_email("support@smartcourier.pk")
    ctx.support_user = User.query.filter_by(email="support@smartcourier.pk", is_deleted=False).first()
    ctx.hub_employee = _employee_by_email("hub.lahore@smartcourier.pk") or ctx.booking_employee
    if not ctx.finance_employee:
        ctx.missing.append("finance officer employee (finance@smartcourier.pk)")
    if not ctx.support_employee:
        ctx.missing.append("support employee (support@smartcourier.pk)")
    if not ctx.booking_employee:
        ctx.missing.append("booking employee (no Employee row)")

    ctx.branches = {b.city: b for b in Branch.query.filter_by(is_deleted=False).all()}
    ctx.zones = {z.city: z for z in ServiceZone.query.filter_by(is_deleted=False).all()}
    ctx.hubs = {h.branch_id: h for h in Hub.query.filter_by(is_deleted=False).all()}
    ctx.services = {s.code: s for s in ServiceType.query.filter_by(is_deleted=False).all()}
    ctx.categories = {c.code: c for c in ParcelCategory.query.filter_by(is_deleted=False).all()}
    ctx.packagings = {p.code: p for p in PackagingType.query.filter_by(is_deleted=False).all()}
    for city in ("Lahore", "Karachi", "Islamabad"):
        if city not in ctx.branches:
            ctx.missing.append(f"branch for {city}")
        if city not in ctx.zones:
            ctx.missing.append(f"service zone for {city}")
    if not ctx.services:
        ctx.missing.append("service types")
    if not ctx.categories:
        ctx.missing.append("parcel categories")
    if not ctx.packagings:
        ctx.missing.append("packaging types")
    return ctx


def _rate_card(ctx, service_code, origin_city, dest_city):
    """Rate card + first rule for a lane, or None (caller FAILs loudly)."""
    service = ctx.services.get(service_code)
    origin = ctx.zones.get(origin_city)
    dest = ctx.zones.get(dest_city)
    if not service or not origin or not dest:
        return None, None
    card = RateCard.query.filter_by(
        service_type_id=service.id,
        origin_zone_id=origin.id,
        destination_zone_id=dest.id,
        is_deleted=False,
    ).first()
    if not card:
        return None, None
    rules = sorted(card.rules, key=lambda r: r.min_weight_grams)
    return card, (rules[0] if rules else None)


def _pack_shipments():
    return Shipment.query.filter(
        Shipment.tracking_number.like(TRACKING_PREFIX + "%"),
        Shipment.is_deleted == False,
    ).all()


def _pack_shipment_ids():
    return [s.id for s in _pack_shipments()]


# ---------------------------------------------------------------------------
# Seeding sections. Each section commits its own rows, records how many it
# created per item in ctx.created, and records failures in ctx.errors --
# never raising past the runner, never swallowing an exception silently.
# ---------------------------------------------------------------------------

def _tracking(ref):
    return TRACKING_PREFIX + ref


def _shipment_by_ref(ref):
    return Shipment.query.filter_by(tracking_number=_tracking(ref), is_deleted=False).first()


def _sender_name():
    return "Usman Malik (Alpha Enterprises)"


def _seed_shipments(ctx):
    """Create the 15 demo shipments with items, addresses, quote, history,
    tracking event and delivery attempt/proof where the spec calls for it."""
    if not ctx.customer:
        for key in ("shipments_booked", "shipments_in_transit", "shipments_delivered",
                    "shipments_failed", "late_parcels", "failed_to_reschedule"):
            ctx.fail(key, "no customer to book shipments for")
        return
    if ctx.missing and any(m.startswith(("branch", "service zone", "service types",
                                         "parcel categories", "packaging types")) for m in ctx.missing):
        for key in ("shipments_booked", "shipments_in_transit", "shipments_delivered",
                    "shipments_failed", "late_parcels", "failed_to_reschedule"):
            ctx.fail(key, "catalog/branch prerequisite missing: " + "; ".join(ctx.missing))
        return

    status_item = {
        "BOOKED": "shipments_booked", "PICKUP_ASSIGNED": "shipments_booked",
        "PICKED_UP": "shipments_booked",
        "IN_TRANSIT": "shipments_in_transit", "OUT_FOR_DELIVERY": "shipments_in_transit",
        "AT_DESTINATION_HUB": "shipments_in_transit",
        "DELIVERED": "shipments_delivered", "DELIVERY_FAILED": "shipments_failed",
    }
    now = datetime.utcnow()
    failed_refs = []
    for spec in SHIPMENT_SPECS:
        ref = spec["ref"]
        if _shipment_by_ref(ref):
            continue
        try:
            origin_b = ctx.branches[spec["origin"]]
            dest_b = ctx.branches[spec["dest"]]
            origin_z = ctx.zones[spec["origin"]]
            dest_z = ctx.zones[spec["dest"]]
            service = ctx.services[spec["service"]]
            category = ctx.categories[spec["category"]]
            packaging = ctx.packagings[spec["packaging"]]
            card, rule = _rate_card(ctx, spec["service"], spec["origin"], spec["dest"])
            if not card or not rule:
                raise ValueError(
                    f"no rate card/rule for {spec['service']} {spec['origin']}->{spec['dest']}"
                )
            booked_at = now - timedelta(days=spec["booked_days_ago"], hours=2)
            promised = None
            if spec.get("promised_offset") is not None:
                promised = date.today() + timedelta(days=spec["promised_offset"])
            charge = rule.base_fee_paisa + packaging.fee_paisa
            shipment = Shipment(
                tracking_number=_tracking(ref),
                customer_id=ctx.customer.id,
                origin_branch_id=origin_b.id,
                destination_branch_id=dest_b.id,
                service_type_id=service.id,
                parcel_category_id=category.id,
                packaging_type_id=packaging.id,
                booking_employee_id=ctx.booking_employee.id if ctx.booking_employee else None,
                current_hub_id=ctx.hubs.get(origin_b.id).id if ctx.hubs.get(origin_b.id) else None,
                weight_grams=spec["weight"],
                declared_value_paisa=250000,
                cod_due_paisa=spec["cod_due"],
                booked_at=booked_at,
                shipment_status=spec["status"],
                total_charge_paisa=charge,
                promised_delivery_date=promised,
                created_by=ctx.admin_user.id if ctx.admin_user else None,
            )
            db.session.add(shipment)
            db.session.flush()

            db.session.add(ShipmentItem(
                shipment_id=shipment.id, description=spec["item"], quantity=1,
                weight_grams=spec["weight"], declared_value_paisa=250000,
                created_by=ctx.admin_user.id if ctx.admin_user else None,
            ))
            sender_addr = ShipmentAddress(
                shipment_id=shipment.id, address_role="SENDER",
                person_name=_sender_name(), phone="+923009990011",
                line1="Suite 14, Commercial Plaza, DHA Phase 5",
                city=spec["origin"], zone_id=origin_z.id,
                created_by=ctx.admin_user.id if ctx.admin_user else None,
            )
            db.session.add(sender_addr)
            db.session.add(ShipmentAddress(
                shipment_id=shipment.id, address_role="RECIPIENT",
                person_name=spec["recipient"], phone=spec["phone"],
                line1=spec["addr"], city=spec["dest"], zone_id=dest_z.id,
                created_by=ctx.admin_user.id if ctx.admin_user else None,
            ))
            db.session.add(ShipmentQuote(
                shipment_id=shipment.id, service_type_id=service.id,
                quoted_rate_card_id=card.id, quoted_rule_id=rule.id,
                base_fee_paisa=rule.base_fee_paisa,
                packaging_fee_paisa=packaging.fee_paisa,
                total_paisa=charge, currency="PKR",
                created_by=ctx.admin_user.id if ctx.admin_user else None,
            ))

            h_booked = ShipmentStatusHistory(
                shipment_id=shipment.id, previous_status=None, new_status="BOOKED",
                changed_at=booked_at, reason="Booked at counter",
                created_by=ctx.admin_user.id if ctx.admin_user else None,
            )
            db.session.add(h_booked)
            db.session.flush()
            last_history = h_booked
            if spec["status"] != "BOOKED":
                h_cur = ShipmentStatusHistory(
                    shipment_id=shipment.id, previous_status="BOOKED",
                    new_status=spec["status"], changed_at=booked_at + timedelta(hours=2),
                    reason=f"Demo pack: moved to {spec['status']}",
                    created_by=ctx.admin_user.id if ctx.admin_user else None,
                )
                db.session.add(h_cur)
                db.session.flush()
                last_history = h_cur
            db.session.add(TrackingEvent(
                shipment_id=shipment.id, status_history_id=last_history.id,
                event_code=spec["status"],
                public_message=f"Demo parcel {shipment.tracking_number} is {spec['status'].replace('_', ' ').title()}.",
                occurred_at=booked_at + timedelta(hours=2),
                hub_id=ctx.hubs.get(origin_b.id).id if ctx.hubs.get(origin_b.id) else None,
                created_by=ctx.admin_user.id if ctx.admin_user else None,
            ))

            # Delivery attempt + proof/exception (needs a driver).
            if spec["status"] == "DELIVERED" and ctx.driver:
                attempt = DeliveryAttempt(
                    shipment_id=shipment.id, driver_id=ctx.driver.id,
                    attempted_at=booked_at + timedelta(days=1),
                    outcome="SUCCESS",
                    created_by=ctx.driver_user.id if ctx.driver_user else None,
                )
                db.session.add(attempt)
                db.session.flush()
                db.session.add(DeliveryProof(
                    shipment_id=shipment.id, delivery_attempt_id=attempt.id,
                    received_by_name=spec["recipient"],
                    delivered_at=attempt.attempted_at,
                    created_by=ctx.driver_user.id if ctx.driver_user else None,
                ))
            elif spec["status"] == "DELIVERY_FAILED" and ctx.driver:
                outcome, code, why = spec["attempt"]
                attempt = DeliveryAttempt(
                    shipment_id=shipment.id, driver_id=ctx.driver.id,
                    attempted_at=booked_at + timedelta(days=1),
                    outcome=outcome, failure_reason=why,
                    created_by=ctx.driver_user.id if ctx.driver_user else None,
                )
                db.session.add(attempt)
                db.session.flush()
                db.session.add(DeliveryException(
                    shipment_id=shipment.id, delivery_attempt_id=attempt.id,
                    exception_code=code, explanation=why,
                    created_by=ctx.driver_user.id if ctx.driver_user else None,
                ))
            elif spec["status"] in ("DELIVERED", "DELIVERY_FAILED") and not ctx.driver:
                ctx.notes.append(f"{ref}: no driver, delivery attempt skipped")
            db.session.commit()
            ctx.bump(status_item[spec["status"]])
        except Exception as exc:  # noqa: BLE001 - recorded, never swallowed
            db.session.rollback()
            failed_refs.append(f"{ref} ({exc})")
    if failed_refs:
        for key in ("shipments_booked", "shipments_in_transit", "shipments_delivered",
                    "shipments_failed"):
            ctx.fail(key, "failed shipments: " + "; ".join(failed_refs))


def _seed_invoices_payments(ctx):
    """One invoice per demo shipment; settled payment for delivered ones."""
    if not ctx.customer or not ctx.finance_employee:
        ctx.fail("invoices", "no customer or finance officer to bill/pay")
        ctx.fail("revenue_payments_today", "no customer or finance officer to bill/pay")
        return
    failed = []
    for idx, spec in enumerate(SHIPMENT_SPECS, start=1):
        shipment = _shipment_by_ref(spec["ref"])
        if not shipment:
            failed.append(f"{spec['ref']} (shipment missing)")
            continue
        inv_number = INVOICE_PREFIX + f"{idx:04d}"
        try:
            invoice = Invoice.query.filter_by(invoice_number=inv_number, is_deleted=False).first()
            if not invoice:
                paid = spec.get("paid_days_ago") is not None
                invoice = Invoice(
                    shipment_id=shipment.id, customer_id=ctx.customer.id,
                    invoice_number=inv_number,
                    subtotal_paisa=shipment.total_charge_paisa,
                    total_paisa=shipment.total_charge_paisa,
                    invoice_status="PAID" if paid else "ISSUED",
                    issued_at=shipment.booked_at,
                    due_at=shipment.booked_at + timedelta(days=7),
                    created_by=ctx.admin_user.id if ctx.admin_user else None,
                )
                db.session.add(invoice)
                db.session.flush()
                db.session.add(InvoiceItem(
                    invoice_id=invoice.id,
                    description=f"Freight — {spec['service']} ({spec['origin']} to {spec['dest']})",
                    quantity=1, unit_price_paisa=shipment.total_charge_paisa,
                    line_total_paisa=shipment.total_charge_paisa,
                    created_by=ctx.admin_user.id if ctx.admin_user else None,
                ))
                ctx.bump("invoices")
            if spec.get("paid_days_ago") is not None:
                existing = Payment.query.filter_by(invoice_id=invoice.id, is_deleted=False).first()
                if not existing:
                    if spec["paid_days_ago"] == 0:
                        paid_at = _today_noon() - timedelta(hours=2)
                    else:
                        paid_at = datetime.utcnow() - timedelta(days=spec["paid_days_ago"], hours=3)
                    db.session.add(Payment(
                        invoice_id=invoice.id,
                        received_by_employee_id=ctx.finance_employee.id,
                        amount_paisa=invoice.total_paisa,
                        method="JAZZCASH" if idx % 2 else "BANK_TRANSFER",
                        reference_code=f"PAY-DASH-{idx:04d}",
                        paid_at=paid_at, payment_status="SETTLED",
                        created_by=ctx.admin_user.id if ctx.admin_user else None,
                    ))
                    if spec["paid_days_ago"] == 0:
                        ctx.bump("revenue_payments_today")
            db.session.commit()
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            failed.append(f"{spec['ref']} ({exc})")
    if failed:
        ctx.fail("invoices", "failed invoices/payments: " + "; ".join(failed))


def _seed_cod(ctx):
    """COD collections (today / remitted / submitted) + 3 pending handovers."""
    if not ctx.driver or not ctx.finance_employee:
        ctx.fail("cod_collected_today", "no driver or finance officer for COD")
        ctx.fail("cash_in_hand", "no driver or finance officer for COD")
        ctx.fail("cod_handovers_pending", "no driver or finance officer for COD")
        return
    now = datetime.utcnow()
    failed = []
    collections = {}
    for spec in SHIPMENT_SPECS:
        mode = spec.get("collection")
        if not mode:
            continue
        shipment = _shipment_by_ref(spec["ref"])
        if not shipment:
            failed.append(f"{spec['ref']} (shipment missing)")
            continue
        try:
            coll = CodCollection.query.filter_by(shipment_id=shipment.id, is_deleted=False).first()
            if not coll:
                if mode == "COLLECTED_TODAY":
                    collected_at = _today_noon() - timedelta(hours=1)
                    status = "COLLECTED"
                elif mode == "REMITTED":
                    collected_at = now - timedelta(days=2)
                    status = "REMITTED"
                else:  # SUBMITTED via a pending handover
                    collected_at = now - timedelta(days=2 if spec["ref"] == "13" else 1)
                    status = "SUBMITTED"
                coll = CodCollection(
                    shipment_id=shipment.id, collected_by_driver_id=ctx.driver.id,
                    amount_paisa=spec["cod_due"], collected_at=collected_at,
                    collection_status=status,
                    created_by=ctx.driver_user.id if ctx.driver_user else None,
                )
                db.session.add(coll)
                db.session.flush()
                if mode == "COLLECTED_TODAY":
                    ctx.bump("cod_collected_today")
                    ctx.bump("cash_in_hand")
                if mode == "REMITTED":
                    remit = CodRemittance.query.filter_by(cod_collection_id=coll.id, is_deleted=False).first()
                    if not remit:
                        db.session.add(CodRemittance(
                            cod_collection_id=coll.id,
                            received_by_employee_id=ctx.finance_employee.id,
                            amount_paisa=spec["cod_due"],
                            remitted_at=collected_at + timedelta(hours=2),
                            reference_code="REMIT-DASH-0001",
                            remittance_status="COMPLETED",
                            created_by=ctx.admin_user.id if ctx.admin_user else None,
                        ))
            collections[spec["ref"]] = coll
            db.session.commit()
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            failed.append(f"{spec['ref']} ({exc})")

    for hspec in HANDOVER_SPECS:
        try:
            handover = CodHandover.query.filter_by(handover_number=hspec["number"], is_deleted=False).first()
            if handover:
                continue
            coll = collections.get(hspec["shipment_ref"])
            if not coll:
                coll = (
                    CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id)
                    .filter(Shipment.tracking_number == _tracking(hspec["shipment_ref"]),
                            CodCollection.is_deleted == False)
                    .first()
                )
            if not coll:
                raise ValueError(f"no COD collection for {hspec['shipment_ref']}")
            if coll.amount_paisa <= 0:
                raise ValueError(f"COD collection for {hspec['shipment_ref']} has no amount")
            handover = CodHandover(
                handover_number=hspec["number"], driver_id=ctx.driver.id,
                branch_id=ctx.driver.employee.primary_branch_id,
                method="ONLINE", channel=hspec["channel"],
                total_paisa=coll.amount_paisa,
                pay_to_employee_id=ctx.finance_employee.id,
                reference_code=hspec["reference"],
                transferred_at=now - timedelta(hours=hspec["hours_ago"]),
                sender_note=f"{ctx.driver.employee.user.full_name} {ctx.driver.employee.user.phone or ''}".strip(),
                handover_status="PENDING_APPROVAL",
                created_by=ctx.driver_user.id if ctx.driver_user else None,
            )
            db.session.add(handover)
            db.session.flush()
            db.session.add(CodHandoverItem(
                handover_id=handover.id, cod_collection_id=coll.id,
                amount_paisa=coll.amount_paisa,
                created_by=ctx.driver_user.id if ctx.driver_user else None,
            ))
            if coll.collection_status != "SUBMITTED":
                coll.collection_status = "SUBMITTED"
            db.session.commit()
            ctx.bump("cod_handovers_pending")
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            failed.append(f"handover {hspec['number']} ({exc})")
    if failed:
        ctx.fail("cod_handovers_pending", "failed COD rows: " + "; ".join(failed))


def _seed_refunds(ctx):
    """3 pending refunds against settled payments of delivered shipments."""
    if not ctx.finance_employee:
        ctx.fail("refunds_pending", "no finance officer to request refunds")
        return
    failed = []
    for spec in SHIPMENT_SPECS:
        if "refund" not in spec:
            continue
        shipment = _shipment_by_ref(spec["ref"])
        if not shipment:
            failed.append(f"{spec['ref']} (shipment missing)")
            continue
        try:
            invoice = Invoice.query.filter_by(shipment_id=shipment.id, is_deleted=False).first()
            payment = (
                Payment.query.filter_by(invoice_id=invoice.id, is_deleted=False).first()
                if invoice else None
            )
            if not payment:
                raise ValueError(f"no settled payment for {spec['ref']}")
            existing = Refund.query.filter_by(payment_id=payment.id, is_deleted=False).first()
            if existing:
                continue
            code, amount = spec["refund"]
            db.session.add(Refund(
                payment_id=payment.id,
                requested_by_employee_id=ctx.finance_employee.id,
                amount_paisa=amount, reason_code=code,
                reason=f"Demo pack refund ({code.replace('_', ' ').title()}) for {shipment.tracking_number}.",
                method="JAZZCASH", reference_code=f"RF-DASH-{spec['ref']}",
                refund_status="PENDING", requested_at=datetime.utcnow(),
                created_by=ctx.admin_user.id if ctx.admin_user else None,
            ))
            db.session.commit()
            ctx.bump("refunds_pending")
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            failed.append(f"{spec['ref']} ({exc})")
    if failed:
        ctx.fail("refunds_pending", "failed refunds: " + "; ".join(failed))


def _seed_tickets(ctx):
    """2 open tickets (one with a message thread) + 1 resolved ticket."""
    if not ctx.customer or not ctx.support_employee:
        ctx.fail("tickets_open", "no customer or support employee for tickets")
        ctx.fail("tickets_resolved", "no customer or support employee for tickets")
        return
    failed = []
    for tspec in TICKET_SPECS:
        try:
            ticket = SupportTicket.query.filter_by(ticket_number=tspec["number"], is_deleted=False).first()
            if not ticket:
                shipment = _shipment_by_ref(tspec["shipment_ref"])
                opened = datetime.utcnow() - timedelta(days=tspec["opened_days_ago"], hours=3)
                ticket = SupportTicket(
                    ticket_number=tspec["number"], customer_id=ctx.customer.id,
                    shipment_id=shipment.id if shipment else None,
                    assigned_employee_id=ctx.support_employee.id,
                    subject=tspec["subject"], priority=tspec["priority"],
                    ticket_status=tspec["status"], opened_at=opened,
                    closed_at=(opened + timedelta(days=1) if tspec["status"] == "RESOLVED" else None),
                    created_by=ctx.admin_user.id if ctx.admin_user else None,
                )
                db.session.add(ticket)
                db.session.flush()
                for who, body in tspec["thread"]:
                    if who == "customer":
                        sender_user = ctx.customer_user.id if ctx.customer_user else None
                        msg = TicketMessage(
                            ticket_id=ticket.id, sender_user_id=sender_user,
                            sender_customer_id=ctx.customer.id, body=body,
                            is_internal=False, posted_at=opened,
                            created_by=sender_user,
                        )
                    else:
                        msg = TicketMessage(
                            ticket_id=ticket.id,
                            sender_user_id=ctx.support_user.id if ctx.support_user else None,
                            sender_employee_id=ctx.support_employee.id, body=body,
                            is_internal=False, posted_at=opened + timedelta(hours=1),
                            created_by=ctx.support_user.id if ctx.support_user else None,
                        )
                    db.session.add(msg)
                db.session.commit()
                if tspec["status"] == "OPEN":
                    ctx.bump("tickets_open")
                else:
                    ctx.bump("tickets_resolved")
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            failed.append(f"{tspec['number']} ({exc})")
    if failed:
        ctx.fail("tickets_open", "failed tickets: " + "; ".join(failed))


def _seed_routes_vehicles(ctx):
    """3 demo vehicles, 3 routes with stops, and vehicle assignments."""
    if not ctx.driver:
        ctx.fail("routes", "no driver to assign routes to")
        ctx.fail("driver_runs", "no driver to assign routes to")
        ctx.fail("vehicles", "no driver context for fleet")
        return
    failed = []
    vehicles = {}
    for vspec in VEHICLE_SPECS:
        try:
            vehicle = Vehicle.query.filter_by(plate_number=vspec["plate"], is_deleted=False).first()
            if not vehicle:
                branch = ctx.branches[vspec["branch_city"]]
                vehicle = Vehicle(
                    branch_id=branch.id, plate_number=vspec["plate"],
                    vehicle_type=vspec["vtype"], capacity_grams=vspec["capacity"],
                    service_due_on=date.today() + timedelta(days=120),
                    created_by=ctx.admin_user.id if ctx.admin_user else None,
                )
                db.session.add(vehicle)
                db.session.flush()
                ctx.bump("vehicles")
            vehicles[vspec["plate"]] = vehicle
            db.session.commit()
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            failed.append(f"vehicle {vspec['plate']} ({exc})")
    for rspec in ROUTE_SPECS:
        try:
            route = Route.query.filter_by(route_code=rspec["code"], is_deleted=False).first()
            if not route:
                branch = ctx.branches[rspec["branch_city"]]
                vehicle = vehicles.get(rspec["vehicle_plate"])
                if not vehicle:
                    raise ValueError(f"vehicle {rspec['vehicle_plate']} missing")
                route = Route(
                    branch_id=branch.id, driver_id=ctx.driver.id,
                    vehicle_id=vehicle.id, route_code=rspec["code"],
                    route_date=date.today() + timedelta(days=rspec["date_offset"]),
                    route_status=rspec["status"],
                    created_by=ctx.admin_user.id if ctx.admin_user else None,
                )
                db.session.add(route)
                db.session.flush()
                assignment = VehicleAssignment.query.filter_by(
                    vehicle_id=vehicle.id, route_id=route.id, is_deleted=False).first()
                if not assignment:
                    db.session.add(VehicleAssignment(
                        vehicle_id=vehicle.id, driver_id=ctx.driver.id,
                        route_id=route.id,
                        created_by=ctx.admin_user.id if ctx.admin_user else None,
                    ))
                for ref, stop_type, seq in rspec["stops"]:
                    shipment = _shipment_by_ref(ref)
                    if not shipment:
                        raise ValueError(f"stop shipment {ref} missing")
                    stop = RouteStop.query.filter_by(
                        route_id=route.id, shipment_id=shipment.id, is_deleted=False).first()
                    if not stop:
                        db.session.add(RouteStop(
                            route_id=route.id, shipment_id=shipment.id,
                            stop_sequence=seq, stop_type=stop_type,
                            created_by=ctx.admin_user.id if ctx.admin_user else None,
                        ))
                db.session.commit()
                ctx.bump("routes")
                ctx.bump("driver_runs")
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            failed.append(f"route {rspec['code']} ({exc})")
    if failed:
        ctx.fail("routes", "failed routes/vehicles: " + "; ".join(failed))


def _seed_supporting(ctx):
    """Hub scans, hub transfers, pickup requests and notifications."""
    if not ctx.customer:
        ctx.fail("ops_supporting", "no customer for notifications")
        return
    failed = []
    created_any = False
    now = datetime.utcnow()
    try:
        template = NotificationTemplate.query.filter_by(code="SHIPMENT_DELIVERED", is_deleted=False).first()
        if not template:
            template = NotificationTemplate(
                code="SHIPMENT_DELIVERED", channel="IN_APP",
                subject_template="Parcel {tracking_number} has been delivered",
                body_template="Your consignment with tracking code {tracking_number} was successfully delivered.",
                created_by=ctx.admin_user.id if ctx.admin_user else None,
            )
            db.session.add(template)
            db.session.flush()
            created_any = True
        for spec in SHIPMENT_SPECS:
            shipment = _shipment_by_ref(spec["ref"])
            if not shipment:
                continue
            origin_b = ctx.branches[spec["origin"]]
            hub = ctx.hubs.get(origin_b.id)
            if spec.get("scan") and hub and ctx.hub_employee:
                scan = ShipmentScan.query.filter_by(
                    shipment_id=shipment.id, scan_code=spec["scan"], is_deleted=False).first()
                if not scan:
                    created_any = True
                    db.session.add(ShipmentScan(
                        shipment_id=shipment.id, hub_id=hub.id,
                        scanned_by_employee_id=ctx.hub_employee.id,
                        scan_code=spec["scan"],
                        scanned_at=shipment.booked_at + timedelta(hours=6),
                        notes=f"Demo pack scan at {hub.name}.",
                        created_by=ctx.admin_user.id if ctx.admin_user else None,
                    ))
            if spec.get("transfer"):
                from_city, to_city, tstatus = spec["transfer"]
                existing = HubTransfer.query.filter_by(shipment_id=shipment.id, is_deleted=False).first()
                if not existing:
                    from_hub = ctx.hubs.get(ctx.branches[from_city].id)
                    to_hub = ctx.hubs.get(ctx.branches[to_city].id)
                    if not from_hub or not to_hub:
                        raise ValueError(f"hub missing for transfer {spec['ref']}")
                    created_any = True
                    db.session.add(HubTransfer(
                        shipment_id=shipment.id, from_hub_id=from_hub.id,
                        to_hub_id=to_hub.id,
                        initiated_by_employee_id=ctx.hub_employee.id if ctx.hub_employee else ctx.booking_employee.id,
                        departed_at=shipment.booked_at + timedelta(hours=12),
                        received_at=(shipment.booked_at + timedelta(days=1) if tstatus == "RECEIVED" else None),
                        transfer_status=tstatus,
                        created_by=ctx.admin_user.id if ctx.admin_user else None,
                    ))
            if spec.get("pickup"):
                sender = ShipmentAddress.query.filter_by(
                    shipment_id=shipment.id, address_role="SENDER", is_deleted=False).first()
                existing = PickupRequest.query.filter_by(shipment_id=shipment.id, is_deleted=False).first()
                if sender and not existing:
                    today = date.today()
                    created_any = True
                    db.session.add(PickupRequest(
                        shipment_id=shipment.id, pickup_address_id=sender.id,
                        requested_start=datetime.combine(today, time(9, 0)),
                        requested_end=datetime.combine(today, time(12, 0)),
                        pickup_status="PENDING",
                        notes=f"Demo pack pickup for {shipment.tracking_number}.",
                        created_by=ctx.admin_user.id if ctx.admin_user else None,
                    ))
            if spec["status"] == "DELIVERED" and spec.get("paid_days_ago") == 0:
                subject = f"Parcel {shipment.tracking_number} has been delivered"
                existing = Notification.query.filter_by(
                    shipment_id=shipment.id, subject=subject, is_deleted=False).first()
                if not existing:
                    created_any = True
                    db.session.add(Notification(
                        customer_id=ctx.customer.id, shipment_id=shipment.id,
                        template_id=template.id, channel="IN_APP",
                        recipient=ctx.customer.email or "customer@smartcourier.pk",
                        subject=subject,
                        body=f"Your consignment with tracking code {shipment.tracking_number} was successfully delivered.",
                        delivery_status="SENT",
                        created_for_event_at=now - timedelta(hours=1),
                        sent_at=now - timedelta(hours=1),
                        created_by=ctx.admin_user.id if ctx.admin_user else None,
                    ))
        db.session.commit()
        if created_any:
            ctx.bump("ops_supporting")
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        ctx.fail("ops_supporting", f"failed supporting rows: {exc}")
        failed.append(str(exc))


# ---------------------------------------------------------------------------
# Measurement: pack-scoped counts (what this pack owns) and dashboard
# counts (the same predicates routes.py index() uses, super-admin scope).
# ---------------------------------------------------------------------------

def _measure_pack(ctx, on_date=None):
    """Count the rows this pack owns, per item key."""
    ships = _pack_shipments()
    today, today_start, tomorrow_start = _today_window(on_date)
    by_status = {}
    for s in ships:
        by_status[s.shipment_status] = by_status.get(s.shipment_status, 0) + 1
    late = sum(
        1
        for s in ships
        if s.promised_delivery_date is not None
        and s.promised_delivery_date < today
        and s.shipment_status not in ("DELIVERED", "CANCELLED", "RETURNED_TO_SENDER")
    )
    rescheduled_ids = {
        sid
        for (sid,) in DeliveryAttempt.query.filter_by(outcome="RESCHEDULED", is_deleted=False)
        .with_entities(DeliveryAttempt.shipment_id)
        .all()
    }
    failed_resched = sum(
        1
        for s in ships
        if s.shipment_status == "DELIVERY_FAILED"
        and (s.reschedule_status is None or s.reschedule_status != "PENDING")
        and s.id not in rescheduled_ids
    )
    handovers = CodHandover.query.filter(
        CodHandover.handover_number.like(HANDOVER_PREFIX + "%"),
        CodHandover.handover_status == "PENDING_APPROVAL",
        CodHandover.is_deleted == False,
    ).count()
    refunds = (
        Refund.query.join(Refund.payment)
        .join(Invoice, Invoice.id == Refund.payment.property.mapper.class_.invoice_id)
        .join(Shipment, Invoice.shipment_id == Shipment.id)
        .filter(
            Shipment.tracking_number.like(TRACKING_PREFIX + "%"),
            Refund.refund_status == "PENDING",
            Refund.is_deleted == False,
        )
        .count()
    )
    cod_today = (
        CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id)
        .filter(
            Shipment.tracking_number.like(TRACKING_PREFIX + "%"),
            CodCollection.collection_status == "COLLECTED",
            CodCollection.collected_at >= today_start,
            CodCollection.collected_at < tomorrow_start,
            CodCollection.is_deleted == False,
        )
        .count()
    )
    revenue_today = (
        Payment.query.join(Invoice, Payment.invoice_id == Invoice.id)
        .join(Shipment, Invoice.shipment_id == Shipment.id)
        .filter(
            Shipment.tracking_number.like(TRACKING_PREFIX + "%"),
            Payment.payment_status == "SETTLED",
            Payment.paid_at >= today_start,
            Payment.paid_at < tomorrow_start,
            Payment.is_deleted == False,
        )
        .count()
    )
    tickets_open = SupportTicket.query.filter(
        SupportTicket.ticket_number.like(TICKET_PREFIX + "%"),
        SupportTicket.ticket_status.in_(["OPEN", "IN_PROGRESS"]),
        SupportTicket.is_deleted == False,
    ).count()
    tickets_resolved = SupportTicket.query.filter(
        SupportTicket.ticket_number.like(TICKET_PREFIX + "%"),
        SupportTicket.ticket_status.in_(["RESOLVED", "CLOSED"]),
        SupportTicket.is_deleted == False,
    ).count()
    routes = Route.query.filter(
        Route.route_code.like(ROUTE_PREFIX + "%"),
        Route.route_status.in_(["PLANNED", "ACTIVE", "IN_PROGRESS"]),
        Route.is_deleted == False,
    ).count()
    vehicles = Vehicle.query.filter(
        Vehicle.plate_number.like(VEHICLE_PREFIX + "%"),
        Vehicle.is_deleted == False,
    ).count()
    driver_runs = 0
    cash = 0
    if ctx.driver:
        driver_runs = Route.query.filter(
            Route.route_code.like(ROUTE_PREFIX + "%"),
            Route.driver_id == ctx.driver.id,
            Route.is_deleted == False,
        ).count()
        cash = (
            CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id)
            .filter(
                Shipment.tracking_number.like(TRACKING_PREFIX + "%"),
                CodCollection.collected_by_driver_id == ctx.driver.id,
                CodCollection.collection_status == "COLLECTED",
                CodCollection.is_deleted == False,
            )
            .count()
        )
    invoices = (
        Invoice.query.join(Shipment, Invoice.shipment_id == Shipment.id)
        .filter(
            Shipment.tracking_number.like(TRACKING_PREFIX + "%"),
            Invoice.is_deleted == False,
        )
        .count()
    )
    scans = (
        ShipmentScan.query.join(Shipment, ShipmentScan.shipment_id == Shipment.id)
        .filter(Shipment.tracking_number.like(TRACKING_PREFIX + "%"),
                ShipmentScan.is_deleted == False)
        .count()
    )
    transfers = (
        HubTransfer.query.join(Shipment, HubTransfer.shipment_id == Shipment.id)
        .filter(Shipment.tracking_number.like(TRACKING_PREFIX + "%"),
                HubTransfer.is_deleted == False)
        .count()
    )
    pickups = (
        PickupRequest.query.join(Shipment, PickupRequest.shipment_id == Shipment.id)
        .filter(Shipment.tracking_number.like(TRACKING_PREFIX + "%"),
                PickupRequest.is_deleted == False)
        .count()
    )
    notifications = (
        Notification.query.join(Shipment, Notification.shipment_id == Shipment.id)
        .filter(Shipment.tracking_number.like(TRACKING_PREFIX + "%"),
                Notification.is_deleted == False)
        .count()
    )
    ops_ok = scans >= 2 and transfers >= 1 and pickups >= 2 and notifications >= 2

    # --- Freshness / richness (same predicates the dashboards use) ---
    bookings_today = sum(1 for s in ships if today_start <= s.booked_at < tomorrow_start)
    # main routes: last7 = booked_at >= now - 7 days. Measured from the
    # end of the anchor day so a simulated on_date is deterministic.
    bookings_last_7d = sum(
        1 for s in ships
        if tomorrow_start - timedelta(days=7) <= s.booked_at < tomorrow_start
    )
    revenue_today_paisa = sum(
        pmt.amount_paisa for pmt in
        Payment.query.join(Invoice, Payment.invoice_id == Invoice.id)
        .join(Shipment, Invoice.shipment_id == Shipment.id)
        .filter(Shipment.tracking_number.like(TRACKING_PREFIX + "%"),
                Payment.payment_status == "SETTLED",
                Payment.paid_at >= today_start, Payment.paid_at < tomorrow_start,
                Payment.is_deleted == False).all()
    )
    cod_today_paisa = sum(
        c.amount_paisa for c in
        CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id)
        .filter(Shipment.tracking_number.like(TRACKING_PREFIX + "%"),
                CodCollection.collection_status == "COLLECTED",
                CodCollection.collected_at >= today_start,
                CodCollection.collected_at < tomorrow_start,
                CodCollection.is_deleted == False).all()
    )
    cust = ctx.demo_customer
    cust_ships = [s for s in ships if cust and s.customer_id == cust.id]
    cust_unpaid = 0
    cust_tickets = 0
    cust_addresses = 0
    if cust:
        cust_unpaid = sum(
            1 for inv in Invoice.query.filter_by(
                customer_id=cust.id, invoice_status="ISSUED", is_deleted=False).all()
            if inv.invoice_number.startswith(INVOICE_PREFIX) and inv.amount_due_paisa > 0
        )
        cust_tickets = SupportTicket.query.filter(
            SupportTicket.ticket_number.like(TICKET_PREFIX + "%"),
            SupportTicket.customer_id == cust.id,
            SupportTicket.is_deleted == False).count()
        cust_addresses = CustomerAddress.query.filter_by(
            customer_id=cust.id, is_deleted=False).count()
    drv = ctx.demo_driver
    stops_today = driver_delivered = driver_handovers = 0
    if drv:
        drv_routes = Route.query.filter(
            Route.route_code.like(ROUTE_PREFIX + "%"),
            Route.driver_id == drv.id, Route.is_deleted == False).all()
        today_ids = [r.id for r in drv_routes if r.route_date == today]
        all_ids = [r.id for r in drv_routes]
        if today_ids:  # today_service: open stops on today's routes
            stops_today = RouteStop.query.filter(
                RouteStop.route_id.in_(today_ids),
                RouteStop.completed_at.is_(None),
                RouteStop.is_deleted == False).count()
        if all_ids:  # driver dashboard scope: shipments on my route stops
            stop_ship_ids = {st.shipment_id for st in RouteStop.query.filter(
                RouteStop.route_id.in_(all_ids), RouteStop.is_deleted == False).all()}
            driver_delivered = sum(
                1 for s in ships
                if s.id in stop_ship_ids and s.shipment_status == "DELIVERED")
        driver_handovers = CodHandover.query.filter(
            CodHandover.handover_number.like(HANDOVER_PREFIX + "%"),
            CodHandover.driver_id == drv.id,
            CodHandover.handover_status == "PENDING_APPROVAL",
            CodHandover.is_deleted == False).count()
    routes_with_stops = 0
    for r in Route.query.filter(Route.route_code.like(ROUTE_PREFIX + "%"),
                                Route.is_deleted == False).all():
        if RouteStop.query.filter_by(route_id=r.id, is_deleted=False).count():
            routes_with_stops += 1
    return {
        "shipments_booked": sum(by_status.get(s, 0) for s in ("BOOKED", "PICKUP_ASSIGNED", "PICKED_UP")),
        "shipments_in_transit": sum(by_status.get(s, 0) for s in ("IN_TRANSIT", "OUT_FOR_DELIVERY", "AT_DESTINATION_HUB")),
        "shipments_delivered": by_status.get("DELIVERED", 0),
        "shipments_failed": by_status.get("DELIVERY_FAILED", 0),
        "late_parcels": late,
        "failed_to_reschedule": failed_resched,
        "cod_handovers_pending": handovers,
        "refunds_pending": refunds,
        "cod_collected_today": cod_today,
        "revenue_payments_today": revenue_today,
        "tickets_open": tickets_open,
        "tickets_resolved": tickets_resolved,
        "routes": routes,
        "vehicles": vehicles,
        "driver_runs": driver_runs,
        "cash_in_hand": cash,
        "invoices": invoices,
        "ops_supporting": 1 if ops_ok else 0,
        "bookings_today": bookings_today,
        "bookings_last_7d": bookings_last_7d,
        "revenue_today_paisa": revenue_today_paisa,
        "cod_today_paisa": cod_today_paisa,
        "demo_customer_parcels": len(cust_ships),
        "demo_customer_in_progress": sum(
            1 for s in cust_ships if s.shipment_status in (
                "PICKED_UP", "IN_TRANSIT", "OUT_FOR_DELIVERY",
                "AT_ORIGIN_HUB", "AT_DESTINATION_HUB")),
        "demo_customer_delivered": sum(
            1 for s in cust_ships if s.shipment_status == "DELIVERED"),
        "demo_customer_unpaid": cust_unpaid,
        "demo_customer_tickets": cust_tickets,
        "demo_customer_address": cust_addresses,
        "driver_stops_today": stops_today,
        "driver_delivered": driver_delivered,
        "driver_handovers_pending": driver_handovers,
        "demo_routes_with_stops": routes_with_stops,
        "_ops_detail": f"scans={scans} transfers={transfers} pickups={pickups} notifications={notifications}",
        "_shipments_total": len(ships),
    }


def _measure_dashboard(ctx):
    """Global counts with the exact predicates the dashboard uses."""
    today, today_start, tomorrow_start = _today_window()
    q = Shipment.query.filter_by(is_deleted=False)
    late = q.filter(
        Shipment.promised_delivery_date.isnot(None),
        Shipment.promised_delivery_date < today,
        Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED", "RETURNED_TO_SENDER"]),
    ).count()
    rescheduled_ids = {
        sid
        for (sid,) in DeliveryAttempt.query.filter_by(outcome="RESCHEDULED", is_deleted=False)
        .with_entities(DeliveryAttempt.shipment_id)
        .all()
    }
    failed_filters = [
        Shipment.shipment_status == "DELIVERY_FAILED",
        or_(Shipment.reschedule_status.is_(None), Shipment.reschedule_status != "PENDING"),
    ]
    if rescheduled_ids:
        failed_filters.append(~Shipment.id.in_(rescheduled_ids))
    failed_resched = q.filter(*failed_filters).count()
    handovers = CodHandover.query.filter_by(
        handover_status="PENDING_APPROVAL", is_deleted=False).count()
    refunds = (
        Refund.query.join(Refund.payment)
        .join(Invoice, Invoice.id == Refund.payment.property.mapper.class_.invoice_id)
        .join(Shipment, Invoice.shipment_id == Shipment.id)
        .filter(Refund.refund_status == "PENDING", Refund.is_deleted == False)
        .count()
    )
    cod_today = (
        CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id)
        .filter(
            CodCollection.collection_status == "COLLECTED",
            CodCollection.collected_at >= today_start,
            CodCollection.collected_at < tomorrow_start,
            CodCollection.is_deleted == False,
        )
        .count()
    )
    revenue_today = (
        Payment.query.join(Invoice, Payment.invoice_id == Invoice.id)
        .join(Shipment, Invoice.shipment_id == Shipment.id)
        .filter(
            Payment.payment_status == "SETTLED",
            Payment.paid_at >= today_start,
            Payment.paid_at < tomorrow_start,
            Payment.is_deleted == False,
        )
        .count()
    )
    tickets_open = SupportTicket.query.filter(
        SupportTicket.ticket_status.in_(["OPEN", "IN_PROGRESS"]),
        SupportTicket.is_deleted == False,
    ).count()
    tickets_resolved = SupportTicket.query.filter(
        SupportTicket.ticket_status.in_(["RESOLVED", "CLOSED"]),
        SupportTicket.is_deleted == False,
    ).count()
    routes = Route.query.filter(
        Route.route_status.in_(["PLANNED", "ACTIVE", "IN_PROGRESS"]),
        Route.is_deleted == False,
    ).count()
    vehicles = Vehicle.query.filter_by(is_deleted=False).count()
    driver_runs = 0
    cash = 0
    if ctx.driver:
        driver_runs = Route.query.filter_by(driver_id=ctx.driver.id, is_deleted=False).count()
        cash = CodCollection.query.filter_by(
            collected_by_driver_id=ctx.driver.id,
            collection_status="COLLECTED", is_deleted=False,
        ).count()
    return {
        "shipments_booked": q.filter(Shipment.shipment_status.in_(["BOOKED", "PICKUP_ASSIGNED", "PICKED_UP"])).count(),
        "shipments_in_transit": q.filter(Shipment.shipment_status.in_(["IN_TRANSIT", "OUT_FOR_DELIVERY", "AT_DESTINATION_HUB"])).count(),
        "shipments_delivered": q.filter_by(shipment_status="DELIVERED").count(),
        "shipments_failed": q.filter_by(shipment_status="DELIVERY_FAILED").count(),
        "late_parcels": late,
        "failed_to_reschedule": failed_resched,
        "cod_handovers_pending": handovers,
        "refunds_pending": refunds,
        "cod_collected_today": cod_today,
        "revenue_payments_today": revenue_today,
        "tickets_open": tickets_open,
        "tickets_resolved": tickets_resolved,
        "routes": routes,
        "vehicles": vehicles,
        "driver_runs": driver_runs,
        "cash_in_hand": cash,
    }


def _build_items(measured, created, errors, dry_run=False):
    items = []
    failures = []
    for key, label, minimum in ITEM_DEFS:
        found = measured.get(key, 0)
        if dry_run:
            status = "DRY_RUN"
            detail = f"planned min {minimum}; currently found {found}"
        elif found >= minimum:
            status = "PASS"
            detail = f"found {found} (min {minimum})"
        else:
            status = "FAIL"
            detail = f"found {found} (min {minimum})"
            failures.append(key)
        error = errors.get(key)
        if status == "FAIL" and not error:
            error = (f"only {found} found, minimum {minimum} — run the "
                     "daily demo refresh (deploy-init / refresh-dashboard-demo)")
        if error and errors.get(key):
            detail += f" — {error}" if status == "FAIL" else f" (note: {error})"
        if key == "ops_supporting" and measured.get("_ops_detail"):
            detail += f" [{measured['_ops_detail']}]"
        items.append(_item(key, label, minimum, created=created.get(key, 0),
                           found=found, status=status, detail=detail,
                           error=error if status == "FAIL" else None))
    return items, failures


def verify_dashboard_demo():
    """Re-check the live database against the dashboard minimums.

    Runs the same predicates the admin dashboard uses (super-admin scope)
    and returns a structured result dict with a per-item PASS/FAIL table.
    Pack-owned items (invoices, supporting rows) are measured pack-scoped.
    """
    ctx = _resolve_prereqs()
    measured = _measure_dashboard(ctx)
    pack = _measure_pack(ctx)
    errors = dict(ctx.errors)
    if not ctx.driver:
        errors.setdefault("driver_runs", "no driver in database")
        errors.setdefault("cash_in_hand", "no driver in database")
    items = []
    failures = []
    for key, label, minimum in ITEM_DEFS:
        if key in PACK_SCOPED_KEYS:
            found = pack.get(key, 0)
            detail = f"pack found {found} (min {minimum})"
            if key == "ops_supporting" and pack.get("_ops_detail"):
                detail += f" [{pack['_ops_detail']}]"
        else:
            found = measured.get(key, 0)
            detail = f"dashboard shows {found} (min {minimum}); pack contributes {pack.get(key, 0)}"
        if found >= minimum:
            status = "PASS"
        else:
            status = "FAIL"
            failures.append(key)
        error = errors.get(key)
        if status == "FAIL" and not error:
            error = (f"only {found} found, minimum {minimum} — the demo pack "
                     "is stale or unlinked; a deploy-init restart or "
                     "'refresh-dashboard-demo --confirm' re-dates it")
        items.append(_item(key, label, minimum, created=0, found=found,
                           status=status, detail=detail,
                           error=error if status == "FAIL" else None))
    result = {
        "status": "success" if not failures else "partial_failure",
        "message": ("Dashboard demo check: all areas populated."
                    if not failures else
                    f"Dashboard demo check: {len(failures)} area(s) below minimum: {', '.join(failures)}."),
        "items": items,
        "failures": failures,
        "driver_email": ctx.driver.employee.user.email if ctx.driver and ctx.driver.employee and ctx.driver.employee.user else None,
        "notes": list(ctx.missing),
    }
    return result


def seed_dashboard_demo(dry_run=False):
    """Seed the dashboard demo pack. Returns (result_dict, created_count).

    result_dict carries a per-item PASS/FAIL report: for every panel the
    expected minimum, rows created by this run, rows found afterwards, and
    the reason when an item FAILs. A failed section never aborts the run
    and never fails silently -- the failure is recorded and the run ends
    with status ``partial_failure``.
    """
    ctx = _resolve_prereqs()
    marker = AppSetting.query.filter_by(setting_key=MARKER_KEY, is_deleted=False).first()
    marker_existed = marker is not None
    driver_email = (
        ctx.driver.employee.user.email
        if ctx.driver and ctx.driver.employee and ctx.driver.employee.user else None
    )

    if dry_run:
        measured = _measure_pack(ctx)
        items, _failures = _build_items(measured, {}, {}, dry_run=True)
        return {
            "status": "dry_run",
            "message": "Dry run — no changes written. Items show what would be seeded.",
            "items": items,
            "failures": [],
            "driver_email": driver_email,
            "notes": list(ctx.missing),
        }, 0

    if ctx.missing:
        ctx.notes.append("missing prerequisites: " + "; ".join(ctx.missing))

    sections = [
        (_seed_shipments, ("shipments_booked", "shipments_in_transit", "shipments_delivered",
                            "shipments_failed", "late_parcels", "failed_to_reschedule")),
        (_seed_invoices_payments, ("invoices", "revenue_payments_today")),
        (_seed_cod, ("cod_collected_today", "cash_in_hand", "cod_handovers_pending")),
        (_seed_refunds, ("refunds_pending",)),
        (_seed_tickets, ("tickets_open", "tickets_resolved")),
        (_seed_routes_vehicles, ("routes", "vehicles", "driver_runs")),
        (_seed_supporting, ("ops_supporting",)),
    ]
    for fn, keys in sections:
        try:
            fn(ctx)
        except Exception as exc:  # noqa: BLE001 - belt & braces; section already guards
            db.session.rollback()
            for key in keys:
                ctx.fail(key, f"section {fn.__name__} raised: {exc}")

    # Freshness: seeding is create-only, so on a database seeded days ago
    # the rows above still carry old dates (and, on the live DB, the wrong
    # customer). Re-date/repair the known demo rows once per day. This runs
    # wherever the pack is seeded -- deploy-init's viva branch and the
    # explicit CLI command -- and nowhere else.
    refresh = _refresh_pack(ctx, date.today())
    if refresh["errors"]:
        for key in PACK_SCOPED_KEYS:
            ctx.fail(key, "demo refresh: " + "; ".join(refresh["errors"]))
    ctx.notes.append(
        f"demo refresh {refresh['status']} for {refresh['refreshed_for']}"
        + (f" (touched {refresh['touched']})" if refresh["touched"] else ""))

    measured = _measure_pack(ctx)
    items, failures = _build_items(measured, ctx.created, ctx.errors)
    # Rows created, per-item sum (a COD collection feeds both the
    # COD-today and cash-in-hand panels, so this is a per-item total).
    created_total = sum(ctx.created.values())

    marker_error = None
    try:
        payload = {
            "tracking_numbers": [_tracking(s["ref"]) for s in SHIPMENT_SPECS],
            "driver_email": driver_email,
            "seeded_at": datetime.utcnow().isoformat(),
            "status": "partial_failure" if failures else "success",
            "failures": failures,
        }
        if marker:
            marker.value_json = json.dumps(payload)
        else:
            db.session.add(AppSetting(
                setting_key=MARKER_KEY, value_json=json.dumps(payload),
                description="Dashboard demo pack (a few entries in every dashboard area)",
            ))
        db.session.commit()
    except Exception as exc:  # noqa: BLE001 - marker failure must be loud, not silent
        db.session.rollback()
        marker_error = f"could not write marker {MARKER_KEY}: {exc}"

    if failures:
        status = "partial_failure"
        message = (f"Dashboard demo pack seeded with {len(failures)} FAILED item(s): "
                   f"{', '.join(failures)}. See the per-item table.")
    elif created_total == 0 and marker_existed:
        status = "already_seeded"
        message = "Dashboard demo pack already present — 0 new rows, counts re-verified."
    else:
        status = "success"
        message = f"Dashboard demo pack seeded ({created_total} per-item rows created)."
    if marker_error:
        message += f" WARNING: {marker_error}"
    result = {
        "status": status,
        "message": message,
        "items": items,
        "failures": failures,
        "driver_email": driver_email,
        "notes": list(ctx.notes) + (["marker_error: " + marker_error] if marker_error else []),
        "marker_error": marker_error,
        "refresh": refresh,
    }
    return result, created_total


# ---------------------------------------------------------------------------
# Daily demo refresh: keep the study/viva demo looking current.
#
# The pack is seeded relative to "today", but seeding is create-only, so a
# week later every today/this-week panel reads zero (live, 11 Dec: revenue
# today Rs. 0, COD today Rs. 0, bookings -100% vs last week, driver stops
# today 0). This refresh RE-DATES and REPAIRS the same known demo rows
# relative to the current day instead of creating new ones:
#
# - Scope is an allow-list of demo keys only: SC-DASH-01..15 shipments and
#   the rows the seeder made for them (INV-DASH-*, PAY-DASH-*, RF-DASH-*,
#   HO-DASH-*, TKT-DASH-*, ROUTE-DASH-*, DASH-* vehicles, plus the pack's
#   history/tracking/scan/transfer/pickup/notification/attempt rows,
#   matched by their demo markers where a marker exists). A row without a
#   demo key is never read for writing, so real bookings, customers and
#   routes (including an unidentifiable "route 1") are untouched.
# - Once per day: AppSetting DASHBOARD_DEMO_REFRESH_V1 records the date the
#   pack was last anchored to. A second restart the same day is a no-op,
#   and because rows move instead of multiplying there is no bloat.
# - Ownership is repaired to the exact demo logins (customer@ / driver1@)
#   when those logins exist; without them nothing is reassigned to some
#   other (possibly real) customer or driver, and the checks FAIL loudly.
# - Known demo rows are restored to their spec state, so a parcel
#   delivered or a handover approved during a viva demo is back in place
#   the next day. Rows a user *added* during the demo (an extra attempt,
#   a new payment) are not demo-keyed and are left alone.
# - Dates use date.today() with fixed morning times, exactly like the
#   dashboard windows (main routes index(): today_start from date.today();
#   the booking charts use utcnow().date() -- identical on the UTC deploy
#   host). A demo parcel can therefore be stamped a few hours "ahead" of
#   the clock on an early-morning restart; every panel still counts it.
# ---------------------------------------------------------------------------

def _at(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute))


def _collection_day(spec, today):
    """Day a spec's COD was collected (= its delivery day), or None."""
    mode = spec.get("collection")
    if not mode:
        return None
    if mode == "COLLECTED_TODAY":
        return today
    if mode == "REMITTED" or spec["ref"] == "13":
        return today - timedelta(days=2)
    return today - timedelta(days=1)  # SUBMITTED 14/15, delivered yesterday


def _refresh_marker_date():
    marker = AppSetting.query.filter_by(
        setting_key=REFRESH_MARKER_KEY, is_deleted=False).first()
    if not marker:
        return None, None
    try:
        return marker, date.fromisoformat(json.loads(marker.value_json)["refreshed_for"])
    except (ValueError, KeyError, TypeError):
        return marker, None  # unreadable marker: refresh again, never skip


def _refresh_pack(ctx, today, force=False):
    """Re-date/repair the demo pack relative to ``today``. Returns a report
    dict; raises nothing -- problems land in report["errors"]."""
    report = {"status": "skipped", "refreshed_for": today.isoformat(),
              "touched": {}, "errors": [], "notes": []}
    marker, marker_date = _refresh_marker_date()
    if marker_date == today and not force:
        report["notes"].append(f"already refreshed for {today.isoformat()} (once per day)")
        return report
    ships = {s.tracking_number: s for s in _pack_shipments()}
    if not ships:
        report["status"] = "partial_failure"
        report["errors"].append("no SC-DASH-* shipments to refresh (seed first)")
        return report
    cust, drv = ctx.demo_customer, ctx.demo_driver
    if not cust:
        report["errors"].append(
            f"demo customer login {DEMO_CUSTOMER_EMAIL} has no Customer row; "
            "ownership left as-is (never reassigned to another customer)")
    if not drv:
        report["errors"].append(
            f"demo driver login {DEMO_DRIVER_EMAIL} has no Driver row; "
            "driver linkage left as-is")
    touched = report["touched"]

    def bump(kind, n=1):
        touched[kind] = touched.get(kind, 0) + n

    try:
        for idx, spec in enumerate(SHIPMENT_SPECS, start=1):
            s = ships.get(_tracking(spec["ref"]))
            if not s:
                report["errors"].append(f"{_tracking(spec['ref'])} missing; seed could not create it")
                continue
            booked_day = today - timedelta(days=spec["booked_days_ago"])
            booked_at = _at(booked_day, 9)
            coll_day = _collection_day(spec, today)
            delivered_at = _at(coll_day, 11) if coll_day else None
            failed_at = _at(today - timedelta(days=1), 15)
            current_at = (delivered_at if spec["status"] == "DELIVERED" and delivered_at
                          else failed_at if spec["status"] == "DELIVERY_FAILED"
                          else booked_at + timedelta(hours=2))
            s.booked_at = booked_at
            s.shipment_status = spec["status"]
            s.promised_delivery_date = today + timedelta(days=spec["promised_offset"])
            s.reschedule_status = None
            if cust:
                s.customer_id = cust.id
            bump("shipments")
            if cust:
                for addr in ShipmentAddress.query.filter_by(
                        shipment_id=s.id, address_role="SENDER", is_deleted=False).all():
                    addr.person_name = cust.full_name
            for h in ShipmentStatusHistory.query.filter_by(
                    shipment_id=s.id, is_deleted=False).all():
                if h.reason == "Booked at counter":
                    h.changed_at = booked_at
                    bump("status_history")
                elif (h.reason or "").startswith("Demo pack:"):
                    h.changed_at = current_at
                    h.new_status = spec["status"]
                    bump("status_history")
            for ev in TrackingEvent.query.filter_by(shipment_id=s.id, is_deleted=False).all():
                if (ev.public_message or "").startswith("Demo parcel "):
                    ev.occurred_at = current_at
                    ev.event_code = spec["status"]
                    bump("tracking_events")
            # Delivery attempt / proof / exception: the pack made exactly
            # one attempt for delivered/failed specs; repair the earliest.
            if spec["status"] in ("DELIVERED", "DELIVERY_FAILED"):
                attempt = (DeliveryAttempt.query.filter_by(shipment_id=s.id, is_deleted=False)
                           .order_by(DeliveryAttempt.id).first())
                if attempt:
                    attempt.attempted_at = delivered_at or failed_at
                    attempt.outcome = "SUCCESS" if spec["status"] == "DELIVERED" else "FAILED"
                    if drv:
                        attempt.driver_id = drv.id
                    bump("delivery_attempts")
                    for proof in DeliveryProof.query.filter_by(
                            delivery_attempt_id=attempt.id, is_deleted=False).all():
                        proof.delivered_at = attempt.attempted_at
                        bump("delivery_proofs")
                    for exc in DeliveryException.query.filter_by(
                            delivery_attempt_id=attempt.id, is_deleted=False).all():
                        exc.opened_at = attempt.attempted_at
                        exc.resolved_at = None
                        bump("delivery_exceptions")
            invoice = Invoice.query.filter_by(
                invoice_number=INVOICE_PREFIX + f"{idx:04d}", is_deleted=False).first()
            if invoice:
                invoice.shipment_id = s.id
                if cust:
                    invoice.customer_id = cust.id
                invoice.issued_at = booked_at
                invoice.due_at = booked_at + timedelta(days=7)
                invoice.invoice_status = "PAID" if spec.get("paid_days_ago") is not None else "ISSUED"
                bump("invoices")
                if spec.get("paid_days_ago") is not None:
                    pay = Payment.query.filter_by(
                        reference_code=f"PAY-DASH-{idx:04d}", is_deleted=False).first()
                    if pay:
                        pay.invoice_id = invoice.id
                        pay.paid_at = _at(today - timedelta(days=spec["paid_days_ago"]), 10)
                        pay.payment_status = "SETTLED"
                        bump("payments")
                        refund = Refund.query.filter_by(
                            reference_code=f"RF-DASH-{spec['ref']}", is_deleted=False).first()
                        if refund:
                            refund.payment_id = pay.id
                            refund.refund_status = "PENDING"
                            refund.processed_at = None
                            refund.requested_at = min(_at(today, 9), pay.paid_at + timedelta(days=1))
                            bump("refunds")
            if coll_day:
                coll = (CodCollection.query.filter_by(shipment_id=s.id, is_deleted=False)
                        .order_by(CodCollection.id).first())
                if coll:
                    coll.collected_at = delivered_at
                    coll.collection_status = {"COLLECTED_TODAY": "COLLECTED",
                                              "REMITTED": "REMITTED"}.get(
                                                  spec["collection"], "SUBMITTED")
                    if drv:
                        coll.collected_by_driver_id = drv.id
                    bump("cod_collections")
                    for remit in CodRemittance.query.filter_by(
                            cod_collection_id=coll.id, is_deleted=False).all():
                        if (remit.reference_code or "").startswith("REMIT-DASH-"):
                            remit.remitted_at = delivered_at + timedelta(hours=2)
                            remit.remittance_status = "COMPLETED"
                            bump("cod_remittances")
            for scan in ShipmentScan.query.filter_by(shipment_id=s.id, is_deleted=False).all():
                if (scan.notes or "").startswith("Demo pack scan"):
                    scan.scanned_at = booked_at + timedelta(hours=6)
                    bump("scans")
            if spec.get("transfer"):
                tr = (HubTransfer.query.filter_by(shipment_id=s.id, is_deleted=False)
                      .order_by(HubTransfer.id).first())
                if tr:
                    tr.departed_at = booked_at + timedelta(hours=12)
                    tr.transfer_status = spec["transfer"][2]
                    tr.received_at = (booked_at + timedelta(days=1)
                                      if spec["transfer"][2] == "RECEIVED" else None)
                    bump("hub_transfers")
            for pk in PickupRequest.query.filter_by(shipment_id=s.id, is_deleted=False).all():
                if (pk.notes or "").startswith("Demo pack pickup"):
                    pk.requested_start, pk.requested_end = _at(today, 9), _at(today, 12)
                    pk.created_at = _at(today, 8, 30)  # booking agent "pickups today" reads created_at
                    pk.pickup_status = "PENDING"
                    bump("pickup_requests")
            for n in Notification.query.filter_by(shipment_id=s.id, is_deleted=False).all():
                if n.subject == f"Parcel {s.tracking_number} has been delivered":
                    stamp = (delivered_at or _at(today, 11)) + timedelta(minutes=5)
                    n.created_for_event_at = n.sent_at = stamp
                    n.delivery_status = "SENT"
                    if cust:
                        n.customer_id = cust.id
                        n.recipient = cust.email or DEMO_CUSTOMER_EMAIL
                    bump("notifications")

        for hspec in HANDOVER_SPECS:
            ho = CodHandover.query.filter_by(
                handover_number=hspec["number"], is_deleted=False).first()
            spec = next(x for x in SHIPMENT_SPECS if x["ref"] == hspec["shipment_ref"])
            if not ho:
                continue
            day = _collection_day(spec, today)
            ho.transferred_at = ho.submitted_at = _at(day, 17)
            ho.handover_status = "PENDING_APPROVAL"
            ho.decided_at = ho.decided_by_employee_id = ho.decision_note = None
            ho.received_amount_paisa = None
            if drv:
                ho.driver_id = drv.id
                if drv.employee:
                    ho.branch_id = drv.employee.primary_branch_id
            bump("cod_handovers")

        for tspec in TICKET_SPECS:
            t = SupportTicket.query.filter_by(
                ticket_number=tspec["number"], is_deleted=False).first()
            if not t:
                continue
            opened = _at(today - timedelta(days=tspec["opened_days_ago"]), 10)
            t.opened_at = opened
            t.ticket_status = tspec["status"]
            t.closed_at = opened + timedelta(days=1) if tspec["status"] == "RESOLVED" else None
            ship = ships.get(_tracking(tspec["shipment_ref"]))
            if ship:
                t.shipment_id = ship.id
            if cust:
                t.customer_id = cust.id
            bump("tickets")
            for i, msg in enumerate(TicketMessage.query.filter_by(
                    ticket_id=t.id, is_deleted=False).order_by(TicketMessage.id).all()):
                msg.posted_at = opened + timedelta(hours=i)
                if cust and msg.sender_customer_id:
                    msg.sender_customer_id = cust.id
                    msg.sender_user_id = cust.user_id
                bump("ticket_messages")

        for vspec in VEHICLE_SPECS:
            v = Vehicle.query.filter_by(plate_number=vspec["plate"], is_deleted=False).first()
            if v:
                v.service_due_on = today + timedelta(days=120)
                bump("vehicles")

        for rspec in ROUTE_SPECS:
            r = Route.query.filter_by(route_code=rspec["code"], is_deleted=False).first()
            if not r:
                report["errors"].append(f"{rspec['code']} missing; seed could not create it")
                continue
            r.route_date = today + timedelta(days=rspec["date_offset"])
            r.route_status = rspec["status"]
            if drv:
                r.driver_id = drv.id
            bump("routes")
            for va in VehicleAssignment.query.filter_by(route_id=r.id, is_deleted=False).all():
                if drv:
                    va.driver_id = drv.id
                va.assigned_at = _at(r.route_date, 8)
                va.released_at = _at(r.route_date, 18) if rspec["status"] == "COMPLETED" else None
            # Repair stops: recreate a spec stop that was deleted in a demo,
            # never invent stops on a route that is not ROUTE-DASH-*.
            for ref, stop_type, seq in rspec["stops"]:
                ship = ships.get(_tracking(ref))
                if not ship:
                    continue
                # Unique(route, sequence) spans soft-deleted rows too, so a
                # demo-deleted stop must be restored, never re-inserted.
                stop = RouteStop.query.filter_by(
                    route_id=r.id, shipment_id=ship.id).first()
                if stop and stop.is_deleted:
                    stop.is_deleted = False
                    stop.status = "ACTIVE"
                    stop.deleted_at = stop.deleted_by = None
                    report["notes"].append(f"restored deleted stop {_tracking(ref)} on {rspec['code']}")
                if not stop:
                    clash = RouteStop.query.filter_by(
                        route_id=r.id, stop_sequence=seq).first()
                    if clash:
                        report["errors"].append(
                            f"{rspec['code']} stop {seq} is taken by another parcel; "
                            f"{_tracking(ref)} stop not recreated")
                        continue
                    stop = RouteStop(route_id=r.id, shipment_id=ship.id,
                                     stop_sequence=seq, stop_type=stop_type,
                                     created_by=ctx.admin_user.id if ctx.admin_user else None)
                    db.session.add(stop)
                    db.session.flush()
                    report["notes"].append(f"recreated missing stop {_tracking(ref)} on {rspec['code']}")
                stop.stop_type = stop_type
                stop.scheduled_at = _at(r.route_date, 9 + seq)
                spec = next(x for x in SHIPMENT_SPECS if x["ref"] == ref)
                coll_day = _collection_day(spec, today)
                stop.completed_at = (_at(coll_day, 11)
                                     if rspec["status"] == "COMPLETED" and coll_day else None)
                bump("route_stops")

        if cust and not CustomerAddress.query.filter_by(
                customer_id=cust.id, is_deleted=False).first():
            zone = ctx.zones.get("Lahore")
            if zone:
                db.session.add(CustomerAddress(
                    customer_id=cust.id, zone_id=zone.id, label="Main Office",
                    line1="88 Main Boulevard, Gulberg III", city="Lahore",
                    postal_code="54000",
                    created_by=ctx.admin_user.id if ctx.admin_user else None))
                bump("customer_addresses")
                report["notes"].append("created the demo customer's saved address")
            else:
                report["errors"].append("no Lahore service zone for the demo customer's address")

        if report["errors"]:
            # Do not advance the once-per-day marker on a partial refresh:
            # the next restart must retry (e.g. once a missing demo login
            # or route exists), not skip for the rest of the day.
            report["notes"].append("refresh marker not advanced; next run will retry")
        else:
            payload = json.dumps({
                "refreshed_for": today.isoformat(),
                "touched": touched,
                "customer": DEMO_CUSTOMER_EMAIL if cust else None,
                "driver": DEMO_DRIVER_EMAIL if drv else None,
                "errors": [],
            })
            if marker:
                marker.value_json = payload
            else:
                db.session.add(AppSetting(
                    setting_key=REFRESH_MARKER_KEY, value_json=payload,
                    description="Date the dashboard demo pack was last re-dated to (once per day)"))
        db.session.commit()
        report["status"] = "partial_failure" if report["errors"] else "refreshed"
    except Exception as exc:  # noqa: BLE001 - one transaction: all or nothing, loud
        db.session.rollback()
        report["status"] = "partial_failure"
        report["errors"].append(f"refresh rolled back: {exc}")
    return report


def refresh_dashboard_demo(on_date=None, force=False):
    """Re-date/repair the seeded demo pack for ``on_date`` (default today).

    Returns the same structured PASS/FAIL result shape as the seeder, with
    the refresh report under ``result["refresh"]``. Same-day calls without
    ``force`` are no-ops (once-per-day marker) but still re-verify counts.
    """
    today = on_date or date.today()
    ctx = _resolve_prereqs()
    report = _refresh_pack(ctx, today, force=force)
    errors = {}
    if report["errors"]:
        for key in PACK_SCOPED_KEYS:
            errors[key] = "; ".join(report["errors"])
    measured = _measure_pack(ctx, on_date=today)
    items, failures = _build_items(measured, {}, errors)
    return {
        "status": "partial_failure" if failures or report["errors"] else report["status"],
        "message": (f"Demo refresh {report['status']} for {today.isoformat()}"
                    + (f"; FAILED: {', '.join(failures)}" if failures else "")
                    + (f"; errors: {'; '.join(report['errors'])}" if report["errors"] else "")),
        "items": items,
        "failures": failures,
        "refresh": report,
        "driver_email": (ctx.driver.employee.user.email
                         if ctx.driver and ctx.driver.employee and ctx.driver.employee.user
                         else None),
        "notes": list(ctx.missing) + report["notes"],
    }
