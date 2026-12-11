"""QA scope fixes: invoice button (3), driver COD access (4), dashboard scoping (5).

Builds a fresh three-branch world (Alpha/Beta/Gamma) on top of the seed so
the Alpha branch manager's dashboard numbers can be asserted exactly:
everything Beta<->Gamma ("other-branch-only") must be invisible to him,
while Alpha-touching work (origin OR destination, the shipment convention)
stays. The one deliberate exception is the on-time panel, which groups by
destination branch and must show only his own branch.
"""
import json
import re
from datetime import date, datetime, time, timedelta

import pytest

from app.extensions import db
from app.models.auth import Role, User, UserRole
from app.models.catalog import Customer, PackagingType, ParcelCategory, ServiceType
from app.models.dispatch import Driver, Route, RouteStop, Vehicle
from app.models.finance import CodCollection, CodHandover, CodHandoverItem, Invoice, Payment
from app.models.organization import Branch, Employee, Hub, ServiceZone
from app.models.shipments import (
    PickupAssignment,
    PickupRequest,
    Shipment,
    ShipmentAddress,
    ShipmentStatusHistory,
)
from app.models.support import SupportTicket

PASSWORD = "ScopePass@1234"
NOON = datetime.combine(date.today(), time(12, 0))


def _login(client, email, password=PASSWORD):
    client.post("/auth/logout", follow_redirects=True)
    res = client.post(
        "/auth/login", data={"email": email, "password": password}, follow_redirects=True
    )
    assert res.status_code == 200, email
    return res


@pytest.fixture(autouse=True)
def _logout_after(client):
    yield
    client.post("/auth/logout", follow_redirects=True)


@pytest.fixture(scope="module")
def world(app):
    with app.app_context():
        if Branch.query.filter_by(code="BR-SCQ-A").first():
            raise AssertionError("scope test world already built")
        branches = {}
        for key, city in (("a", "Alphacity"), ("b", "Betacity"), ("g", "Gammacity")):
            b = Branch(
                code=f"BR-SCQ-{key.upper()}",
                name=f"Scope {city} Branch",
                address_line="1 Test Road",
                city=city,
            )
            db.session.add(b)
            branches[key] = b
        db.session.flush()
        db.session.add_all(
            [
                Hub(branch_id=branches["a"].id, code="HUB-SCQ-A", name="Alpha Hub"),
                Hub(branch_id=branches["b"].id, code="HUB-SCQ-B", name="Beta Hub"),
                Vehicle(branch_id=branches["a"].id, plate_number="SCQ-A-1", vehicle_type="VAN"),
                Vehicle(branch_id=branches["b"].id, plate_number="SCQ-B-1", vehicle_type="VAN"),
            ]
        )
        db.session.flush()
        vehicles = {v.plate_number: v for v in Vehicle.query.filter(Vehicle.plate_number.like("SCQ-%"))}

        people = {}

        def make_user(key, role_code, branch_key=None):
            u = User(
                full_name=f"Scope {key}",
                email=f"scq.{key}@smartcourier.pk",
                is_email_verified=True,
            )
            u.set_password(PASSWORD)
            db.session.add(u)
            db.session.flush()
            role = Role.query.filter_by(code=role_code).first()
            db.session.add(UserRole(user_id=u.id, role_id=role.id))
            emp = None
            if branch_key:
                emp = Employee(
                    user_id=u.id,
                    primary_branch_id=branches[branch_key].id,
                    employee_no=f"EMP-SCQ-{key}",
                    job_title=role_code,
                    hired_on=date.today(),
                )
                db.session.add(emp)
                db.session.flush()
            people[key] = (u, emp)
            return u, emp

        make_user("bm", "BRANCH_MANAGER", "a")
        make_user("fin", "FINANCE_OFFICER", "a")
        make_user("hub", "HUB_OPERATOR", "a")
        make_user("disp", "DISPATCHER", "a")
        make_user("supp", "SUPPORT_AGENT", "a")
        _, drv_emp = make_user("drv", "DRIVER", "a")
        _, drv2_emp = make_user("drv2", "DRIVER", "b")
        driver = Driver(
            employee_id=drv_emp.id,
            license_number="SCQ-DRV-1",
            license_expires_on=date.today() + timedelta(days=365),
        )
        driver2 = Driver(
            employee_id=drv2_emp.id,
            license_number="SCQ-DRV-2",
            license_expires_on=date.today() + timedelta(days=365),
        )
        db.session.add_all([driver, driver2])
        cust_user, _ = make_user("cust", "CUSTOMER")
        customers = {}
        for key, user in (("a", cust_user), ("b", None), ("none", None)):
            c = Customer(
                user_id=user.id if user else None,
                customer_code=f"CUST-SCQ-{key}",
                full_name=f"Scope Customer {key}",
                phone="+923000000000",
            )
            db.session.add(c)
            customers[key] = c
        db.session.flush()

        service_id = ServiceType.query.first().id
        category_id = ParcelCategory.query.first().id
        packaging_id = PackagingType.query.first().id
        zone_id = ServiceZone.query.first().id
        ships = {}

        def make_shipment(key, origin, dest, customer="a", status="BOOKED", promised=None):
            s = Shipment(
                tracking_number=f"SCQ-{key.upper()}",
                customer_id=customers[customer].id,
                origin_branch_id=branches[origin].id,
                destination_branch_id=branches[dest].id,
                service_type_id=service_id,
                parcel_category_id=category_id,
                packaging_type_id=packaging_id,
                weight_grams=500,
                booked_at=NOON,
                shipment_status=status,
                total_charge_paisa=10000,
                promised_delivery_date=promised,
            )
            db.session.add(s)
            db.session.flush()
            if status == "DELIVERED":
                db.session.add(
                    ShipmentStatusHistory(
                        shipment_id=s.id,
                        previous_status="OUT_FOR_DELIVERY",
                        new_status="DELIVERED",
                        changed_at=NOON,
                    )
                )
            ships[key] = s
            return s

        today = date.today()
        # Alpha-touching: main (late, booked), inbound delivered on time,
        # outbound delivered late (destination Beta -- not Alpha's rate).
        make_shipment("main", "a", "b", promised=today - timedelta(days=1))
        make_shipment("in", "b", "a", status="DELIVERED", promised=today)
        make_shipment("out", "a", "b", status="DELIVERED", promised=today - timedelta(days=2))
        # Other-branch-only (Beta<->Gamma).
        make_shipment("other", "b", "g", customer="b", status="DELIVERED", promised=today)
        make_shipment("other2", "g", "b", customer="b", promised=today - timedelta(days=1))
        make_shipment("cod", "b", "g", customer="b", status="DELIVERED", promised=today)
        make_shipment("handover", "g", "b", customer="b", status="DELIVERED", promised=today)

        invoices = {}

        def make_invoice(key, total_paisa, status="ISSUED", paid_paisa=0):
            s = ships[key]
            inv = Invoice(
                shipment_id=s.id,
                customer_id=s.customer_id,
                invoice_number=f"INV-SCQ-{key.upper()}",
                subtotal_paisa=total_paisa,
                total_paisa=total_paisa,
                invoice_status=status,
                issued_at=NOON,
                due_at=NOON + timedelta(days=7),
            )
            db.session.add(inv)
            db.session.flush()
            if paid_paisa:
                db.session.add(
                    Payment(
                        invoice_id=inv.id,
                        amount_paisa=paid_paisa,
                        method="CASH",
                        paid_at=NOON,
                        payment_status="SETTLED",
                    )
                )
            invoices[key] = inv
            return inv

        make_invoice("main", 11100)
        make_invoice("in", 22200)
        make_invoice("out", 40000, status="PAID", paid_paisa=40000)
        make_invoice("other", 999900)
        make_invoice("other2", 888800, status="PAID", paid_paisa=888800)

        def collect(key, drv, amount):
            c = CodCollection(
                shipment_id=ships[key].id,
                collected_by_driver_id=drv.id,
                amount_paisa=amount,
                collected_at=NOON,
                collection_status="COLLECTED",
            )
            db.session.add(c)
            db.session.flush()
            return c

        collect("main", driver, 50000)
        collect("other", driver2, 777700)
        collect("cod", driver, 123400)  # Alpha driver, other-branch shipment
        ho_collection = collect("handover", driver2, 234500)
        handover = CodHandover(
            handover_number="SCQ-HO-1",
            driver_id=driver.id,
            branch_id=branches["a"].id,
            method="CASH",
            total_paisa=234500,
            pay_to_employee_id=people["fin"][1].id,
            handover_status="PENDING_APPROVAL",
            submitted_at=NOON,
        )
        db.session.add(handover)
        db.session.flush()
        db.session.add(
            CodHandoverItem(
                handover_id=handover.id, cod_collection_id=ho_collection.id, amount_paisa=234500
            )
        )

        # Routes: Alpha driver on an Alpha route carrying "main", a second
        # Alpha route for the Beta driver, and a Beta route.
        route = Route(
            branch_id=branches["a"].id, driver_id=driver.id, vehicle_id=vehicles["SCQ-A-1"].id,
            route_code="SCQ-RT-A1", route_date=today, route_status="ACTIVE",
        )
        db.session.add_all(
            [
                route,
                Route(branch_id=branches["a"].id, driver_id=driver2.id,
                      vehicle_id=vehicles["SCQ-A-1"].id, route_code="SCQ-RT-A2",
                      route_date=today, route_status="ACTIVE"),
                Route(branch_id=branches["b"].id, driver_id=driver2.id,
                      vehicle_id=vehicles["SCQ-B-1"].id, route_code="SCQ-RT-B1",
                      route_date=today, route_status="ACTIVE"),
            ]
        )
        db.session.flush()
        db.session.add(RouteStop(route_id=route.id, shipment_id=ships["main"].id, stop_sequence=1))

        def make_pickup(key, assign_driver=None):
            s = ships[key]
            addr = ShipmentAddress(
                shipment_id=s.id, address_role="SENDER", person_name="Sender",
                phone="+923000000000", line1="1 Road", city="City", zone_id=zone_id,
            )
            db.session.add(addr)
            db.session.flush()
            req = PickupRequest(
                shipment_id=s.id, pickup_address_id=addr.id,
                requested_start=NOON, requested_end=NOON + timedelta(hours=2),
                pickup_status="PENDING",
            )
            db.session.add(req)
            db.session.flush()
            if assign_driver:
                db.session.add(
                    PickupAssignment(
                        pickup_request_id=req.id,
                        employee_id=assign_driver.employee_id,
                        driver_id=assign_driver.id,
                        assigned_at=NOON,
                    )
                )
            return req

        make_pickup("main", assign_driver=driver)
        make_pickup("out")
        make_pickup("other2")

        tickets = {}
        for key, customer, ship, priority in (
            ("alpha", "a", "main", "HIGH"),
            ("general_alpha", "a", None, "LOW"),
            ("other", "b", "other", "URGENT"),
            ("general_other", "b", None, "URGENT"),
            ("unlinked", "none", None, "URGENT"),
        ):
            t = SupportTicket(
                ticket_number=f"SCQ-T-{key}",
                customer_id=customers[customer].id,
                shipment_id=ships[ship].id if ship else None,
                subject=f"Scope ticket {key}",
                priority=priority,
                ticket_status="OPEN",
                opened_at=NOON,
            )
            db.session.add(t)
            tickets[key] = t
        db.session.commit()
        return {
            "ships": {k: s.id for k, s in ships.items()},
            "invoices": {k: i.id for k, i in invoices.items()},
            "tickets": {k: t.id for k, t in tickets.items()},
        }


# ---- 3. Invoice button ----------------------------------------------------

@pytest.mark.parametrize("key", ["bm", "fin", "cust"])
def test_invoice_button_shown_to_roles_that_can_open_it(client, world, key):
    _login(client, f"scq.{key}@smartcourier.pk")
    res = client.get(f"/shipments/{world['ships']['main']}")
    assert res.status_code == 200
    assert f"/finance/invoices/{world['invoices']['main']}" in res.get_data(as_text=True)
    # And the link really opens (BM branch scope / customer ownership).
    assert client.get(f"/finance/invoices/{world['invoices']['main']}").status_code == 200


def test_invoice_button_shown_to_super_admin(client, world):
    _login(client, "admin@smartcourier.pk", "AdminPass@1234")
    res = client.get(f"/shipments/{world['ships']['main']}")
    assert res.status_code == 200
    assert f"/finance/invoices/{world['invoices']['main']}" in res.get_data(as_text=True)


@pytest.mark.parametrize("key", ["hub", "disp", "drv", "supp"])
def test_invoice_button_hidden_from_roles_that_would_403(client, world, key):
    _login(client, f"scq.{key}@smartcourier.pk")
    res = client.get(f"/shipments/{world['ships']['main']}")
    assert res.status_code == 200  # they may view the shipment itself
    assert f"/finance/invoices/{world['invoices']['main']}" not in res.get_data(as_text=True)
    assert client.get(f"/finance/invoices/{world['invoices']['main']}").status_code == 403


# ---- 4. Driver COD access ---------------------------------------------------

def test_driver_opens_assigned_cod_and_handover_shipments(client, world):
    _login(client, "scq.drv@smartcourier.pk")
    for key in ("main", "cod", "handover"):  # route / COD collected / handover item
        assert client.get(f"/shipments/{world['ships'][key]}").status_code == 200, key
        assert client.get(f"/shipments/{world['ships'][key]}/label").status_code == 200, key
    listing = client.get("/shipments/").get_data(as_text=True)
    assert "SCQ-COD" in listing and "SCQ-OTHER" not in listing


def test_driver_still_403_on_unrelated_and_on_writes(client, world):
    _login(client, "scq.drv@smartcourier.pk")
    assert client.get(f"/shipments/{world['ships']['other']}").status_code == 403
    assert client.get(f"/shipments/{world['ships']['in']}").status_code == 403
    # Collecting cash once is read access, not authority to move the parcel.
    res = client.post(
        f"/shipments/{world['ships']['cod']}/transition",
        data={"target_status": "IN_TRANSIT", "reason": "x"},
    )
    assert res.status_code == 403
    res = client.post(f"/shipments/{world['ships']['other']}/photos", data={})
    assert res.status_code == 403


# ---- 5. Branch manager dashboard -------------------------------------------

def _card(html, label):
    m = re.search(
        r'kpi-label">' + re.escape(label) + r'</span>.*?<div class="kpi-val">(.*?)</div>\s*<div class="kpi-hint[^"]*">(.*?)</div>',
        html, re.S,
    )
    assert m, label
    return m.group(1).strip(), m.group(2).strip()


def _chip(html, label):
    m = re.search(r"<b>(\d+)</b><span>" + re.escape(label) + r"</span>", html)
    assert m, label
    return int(m.group(1))


def test_branch_manager_dashboard_excludes_other_branch_only_data(client, world):
    _login(client, "scq.bm@smartcourier.pk")
    html = client.get("/").get_data(as_text=True)

    # KPI strip / donut / chart / recent: 3 Alpha-touching shipments only.
    assert _card(html, "Total shipments")[0] == "3"
    assert _card(html, "Delivered")[0] == "2"
    assert _card(html, "In transit") == ("0", "2 routes active")  # Alpha routes, not Beta's
    chart = json.loads(re.search(r'id="booking-data">(.*?)</script>', html, re.S).group(1))
    assert chart["7"]["dots"][-1]["value"] == 3
    for tracking in ("SCQ-OTHER", "SCQ-COD", "SCQ-HANDOVER"):
        assert tracking not in html
    assert "SCQ-MAIN" in html

    # On-time panel: only his own branch, and only the inbound parcel --
    # no Beta rate sliced out of the Alpha->Beta delivery, no Gamma at all.
    panel = html.split("Branch on-time rate", 1)[1].split("sc-money-row", 1)[0]
    assert "Alphacity" in panel and "100.0%" in panel
    assert "Betacity" not in panel and "Gammacity" not in panel

    # Money: revenue/COD today and the finance cards exclude Beta/Gamma.
    assert "Rs. 400.00" in html  # revenue today (not + Rs. 8,888 other)
    assert _card(html, "Paid revenue") == ("Rs. 400.00", "2 open · Rs. 333.00 due")
    assert _card(html, "COD collected")[0] == "Rs. 500.00"
    assert "9,999" not in html and "7,777" not in html

    # Tickets: Alpha shipment ticket + Alpha customer's general ticket only.
    assert _card(html, "Open tickets") == ("2", "1 high / urgent")
    assert _card(html, "Active routes") == ("2", "2 pickups pending")

    # Today strip (today_service) is branch-scoped too.
    assert _chip(html, "Late parcels") == 1
    assert _chip(html, "Pickups unassigned") == 2
    assert _chip(html, "COD deposits pending") == 1  # his branch's handover

    # Branch at a glance.
    glance = dict(re.findall(r"<span>([^<]+)</span><b>(\d+)</b>", html.split("glance-grid", 1)[1]))
    assert glance == {
        "Branches": "1", "Sorting hubs": "1", "Service zones": "0",
        "Active staff": "6", "Customers": "1", "Fleet vehicles": "1",
        "Pending pickups": "2", "Pending refunds": "0",
    }


def test_branch_manager_ticket_list_matches_dashboard_scope(client, world):
    _login(client, "scq.bm@smartcourier.pk")
    html = client.get("/support/tickets").get_data(as_text=True)
    assert "SCQ-T-alpha" in html and "SCQ-T-general_alpha" in html
    for key in ("other", "general_other", "unlinked"):
        assert f"SCQ-T-{key}" not in html
        assert client.get(f"/support/tickets/{world['tickets'][key]}").status_code == 403


def test_super_admin_dashboard_stays_global(client, world):
    _login(client, "admin@smartcourier.pk", "AdminPass@1234")
    html = client.get("/").get_data(as_text=True)
    panel = html.split("Branch on-time rate", 1)[1].split("sc-money-row", 1)[0]
    # Global panel still ranks branches (top 3); other-branch tickets open.
    assert "sc-branch-row" in panel
    assert client.get(f"/support/tickets/{world['tickets']['unlinked']}").status_code == 200
    assert client.get(f"/finance/invoices/{world['invoices']['other']}").status_code == 200


def test_driver_dashboard_is_own_work_only(client, world):
    _login(client, "scq.drv@smartcourier.pk")
    html = client.get("/").get_data(as_text=True)
    assert _card(html, "In transit")[1] == "1 routes active"  # his route, not Alpha's 2
    # Only the ticket on his route shipment, not the branch queue.
    assert _card(html, "Open tickets") == ("1", "1 high / urgent")
