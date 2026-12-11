"""Server-side pagination for admin, catalog and driver list pages.

The session database is shared, so every test hard-deletes what it seeds.
Money tests use a brand-new driver so the expected totals are exact: the
point under test is that KPIs cover the full set, never the rendered page.
"""
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta

from app.extensions import db
from app.models.auth import LoginSession, Role, User, UserRole
from app.models.catalog import Customer, PackagingType, ParcelCategory, RateCard, SeasonalSurcharge, ServiceType
from app.models.dispatch import Driver, Route, Vehicle
from app.models.finance import CodCollection, CodHandover
from app.models.organization import Branch, Employee
from app.models.shipments import Shipment
from app.models.support import AuditLog

PER_PAGE = 20


def _page_of(index):
    return index // PER_PAGE + 1


def _delete(app, *groups):
    with app.app_context():
        for model, ids in groups:
            if ids:
                model.query.filter(model.id.in_(ids)).delete(synchronize_session=False)
        db.session.commit()


def _shipment(tracking, **kw):
    return Shipment(
        tracking_number=tracking,
        customer_id=Customer.query.filter_by(is_deleted=False).first().id,
        origin_branch_id=Branch.query.filter_by(is_deleted=False).first().id,
        destination_branch_id=Branch.query.filter_by(is_deleted=False).first().id,
        service_type_id=ServiceType.query.filter_by(is_deleted=False).first().id,
        parcel_category_id=ParcelCategory.query.filter_by(is_deleted=False).first().id,
        packaging_type_id=PackagingType.query.filter_by(is_deleted=False).first().id,
        weight_grams=500,
        **kw,
    )


def test_audit_logs_paginate_with_search_and_clamp(app, authenticated_admin):
    base = datetime(2026, 1, 1, 12, 0)
    with app.app_context():
        logs = [
            AuditLog(action="PAG_TEST", entity_type=f"PAGADMIN{i:02d}", entity_id=9000 + i,
                     occurred_at=base + timedelta(minutes=i))
            for i in range(25)
        ]
        db.session.add_all(logs)
        db.session.commit()
        ids = [l.id for l in logs]
    try:
        # Search filter + page together; newest first, 20 + 5.
        p1 = authenticated_admin.get("/admin/audit-logs?q=PAGADMIN").get_data(as_text=True)
        assert "PAGADMIN24" in p1 and "PAGADMIN05" in p1 and "PAGADMIN04" not in p1
        assert "Showing 1–20 of 25 audit entries" in p1
        assert "q=PAGADMIN" in p1 and "page=2" in p1  # filter carried into links

        p2 = authenticated_admin.get("/admin/audit-logs?q=PAGADMIN&page=2").get_data(as_text=True)
        assert "PAGADMIN04" in p2 and "PAGADMIN00" in p2 and "PAGADMIN24" not in p2
        assert "Showing 21–25 of 25" in p2

        # Out of range clamps to the last page, garbage to the first.
        assert "PAGADMIN00" in authenticated_admin.get(
            "/admin/audit-logs?q=PAGADMIN&page=99").get_data(as_text=True)
        assert "PAGADMIN24" in authenticated_admin.get(
            "/admin/audit-logs?q=PAGADMIN&page=abc").get_data(as_text=True)
        # Category tab still filters the paged query.
        staff = authenticated_admin.get(
            "/admin/audit-logs?q=PAGADMIN&category=staff").get_data(as_text=True)
        assert "PAGADMIN24" not in staff and "No audit entries found." in staff
    finally:
        _delete(app, (AuditLog, ids))


def test_users_and_staff_workload_paginate(app, authenticated_admin):
    with app.app_context():
        users_before = User.query.count()  # super admin list is unfiltered
        staff_before = (
            Employee.query.join(User, Employee.user_id == User.id)
            .filter(Employee.is_deleted == False, User.is_deleted == False).count()
        )
        branch_id = Branch.query.filter_by(is_deleted=False).first().id
        users, emps = [], []
        for i in range(25):
            u = User(full_name=f"Paguser {i:02d}", email=f"paguser{i:02d}@example.pk",
                     password_hash="x", status="ACTIVE")
            db.session.add(u)
            db.session.flush()
            e = Employee(user_id=u.id, employee_no=f"PAG-EMP-{i:02d}",
                         job_title="Pager", primary_branch_id=branch_id)
            db.session.add(e)
            users.append(u); emps.append(e)
        db.session.commit()
        user_ids, emp_ids = [u.id for u in users], [e.id for e in emps]
    try:
        # Id order puts the new rows at the end, spanning at least two pages.
        first = authenticated_admin.get(
            f"/admin/users?page={_page_of(users_before)}").get_data(as_text=True)
        last = authenticated_admin.get(
            f"/admin/users?page={_page_of(users_before + 24)}").get_data(as_text=True)
        assert "Paguser 00" in first and "Paguser 24" not in first
        assert "Paguser 24" in last
        assert f"of {users_before + 25} users" in last

        s_first = authenticated_admin.get(
            f"/admin/staff-workload?page={_page_of(staff_before)}").get_data(as_text=True)
        s_last = authenticated_admin.get(
            f"/admin/staff-workload?page={_page_of(staff_before + 24)}").get_data(as_text=True)
        assert "PAG-EMP-00" in s_first and "PAG-EMP-24" not in s_first
        assert "PAG-EMP-24" in s_last
        assert f"of {staff_before + 25} staff members" in s_last
    finally:
        _delete(app, (Employee, emp_ids), (User, user_ids))


def test_late_parcels_paginate_oldest_first(app, authenticated_admin):
    with app.app_context():
        ships = [
            _shipment(f"PAG-LATE-{i:02d}", shipment_status="BOOKED",
                      promised_delivery_date=date(2020, 1, 1) + timedelta(days=i))
            for i in range(25)
        ]
        db.session.add_all(ships)
        db.session.commit()
        ids = [s.id for s in ships]
    try:
        p1 = authenticated_admin.get("/admin/late-parcels").get_data(as_text=True)
        assert "PAG-LATE-00" in p1 and "PAG-LATE-19" in p1 and "PAG-LATE-20" not in p1
        p2 = authenticated_admin.get("/admin/late-parcels?page=2").get_data(as_text=True)
        assert "PAG-LATE-20" in p2 and "PAG-LATE-24" in p2 and "PAG-LATE-00" not in p2
    finally:
        _delete(app, (Shipment, ids))


def test_rates_paginate_and_keep_reference_lists(app, authenticated_admin):
    with app.app_context():
        total = RateCard.query.filter_by(is_deleted=False).count()
    assert total > PER_PAGE  # seeded zone-to-zone cards
    p1 = authenticated_admin.get("/catalog/rates").get_data(as_text=True)
    p2 = authenticated_admin.get("/catalog/rates?page=2").get_data(as_text=True)
    cards1 = re.findall(r"/catalog/rate-cards/(\d+)", p1)
    cards2 = re.findall(r"/catalog/rate-cards/(\d+)", p2)
    assert len(cards1) == PER_PAGE and cards2
    assert not set(cards1) & set(cards2)
    assert f"Showing 1–20 of {total} rate cards" in p1
    # Small fixed reference lists are not paged away.
    assert "Packaging Types" in p2 and "Service Levels" in p2


def test_surcharges_paginate(app, authenticated_admin):
    with app.app_context():
        items = [
            SeasonalSurcharge(name=f"Pagsurcharge {i:02d}", surcharge_type="PERCENTAGE",
                              value=1000, is_active=True,
                              valid_from=date(2035, 1, 1) - timedelta(days=i),
                              valid_until=date(2035, 2, 1))
            for i in range(22)
        ]
        db.session.add_all(items)
        db.session.commit()
        ids = [s.id for s in items]
    try:
        p1 = authenticated_admin.get("/catalog/surcharges").get_data(as_text=True)
        assert "Pagsurcharge 00" in p1 and "Pagsurcharge 20" not in p1
        p2 = authenticated_admin.get("/catalog/surcharges?page=2").get_data(as_text=True)
        assert "Pagsurcharge 20" in p2 and "Pagsurcharge 21" in p2
    finally:
        _delete(app, (SeasonalSurcharge, ids))


@contextmanager
def _fresh_driver(app, client, tag):
    """Isolated driver, logged in; yields ids and cleans up everything."""
    created = {"collections": [], "handovers": [], "shipments": [], "routes": []}
    with app.app_context():
        branch_id = Branch.query.filter_by(is_deleted=False).first().id
        u = User(full_name=f"Pag Driver {tag}", email=f"pagdriver.{tag}@example.pk", status="ACTIVE")
        u.set_password("PagDriver@1234")
        db.session.add(u)
        db.session.flush()
        db.session.add(UserRole(user_id=u.id, role_id=Role.query.filter_by(code="DRIVER").first().id))
        emp = Employee(user_id=u.id, employee_no=f"PAG-DRV-{tag}", job_title="Driver",
                       primary_branch_id=branch_id)
        db.session.add(emp)
        db.session.flush()
        drv = Driver(employee_id=emp.id, license_number=f"PAG-LIC-{tag}",
                     license_expires_on=date(2030, 1, 1))
        db.session.add(drv)
        db.session.commit()
        info = {"user": u.id, "employee": emp.id, "driver": drv.id, "branch": branch_id,
                "email": u.email, "created": created}
    client.post("/auth/logout", follow_redirects=True)
    res = client.post("/auth/login", data={"email": info["email"], "password": "PagDriver@1234"},
                      follow_redirects=True)
    assert res.status_code == 200
    try:
        yield info
    finally:
        client.post("/auth/logout", follow_redirects=True)
        with app.app_context():
            UserRole.query.filter_by(user_id=info["user"]).delete(synchronize_session=False)
            # Logging in writes session/audit rows whose created_by RESTRICTs the user.
            LoginSession.query.filter_by(user_id=info["user"]).delete(synchronize_session=False)
            AuditLog.query.filter(db.or_(AuditLog.actor_user_id == info["user"],
                                         AuditLog.created_by == info["user"])
                                  ).delete(synchronize_session=False)
            db.session.commit()
        _delete(app, (CodHandover, created["handovers"]),
                (CodCollection, created["collections"]), (Route, created["routes"]),
                (Shipment, created["shipments"]), (Driver, [info["driver"]]),
                (Employee, [info["employee"]]), (User, [info["user"]]))


def _seed_collections(app, info, tag, count=25, status="COLLECTED", amounts=None, start=None):
    start = start or (datetime.utcnow() - timedelta(hours=30))
    with app.app_context():
        for i in range(count):
            sh = _shipment(f"PAG-{tag}-{i:02d}", shipment_status="DELIVERED")
            db.session.add(sh)
            db.session.flush()
            c = CodCollection(shipment_id=sh.id, collected_by_driver_id=info["driver"],
                              amount_paisa=(amounts[i] if amounts else (i + 1) * 1000),
                              collected_at=start + timedelta(minutes=i),
                              collection_status=status)
            db.session.add(c)
            db.session.flush()
            info["created"]["shipments"].append(sh.id)
            info["created"]["collections"].append(c.id)
        db.session.commit()


def test_driver_cash_totals_are_full_set_and_lists_page_independently(app, client):
    with _fresh_driver(app, client, "cash") as info:
        _seed_collections(app, info, "COD")                      # 25 x (i+1)*1000 = 325,000 paisa
        _seed_collections(app, info, "SUB", count=3, status="SUBMITTED",
                          amounts=[50000] * 3)                   # 150,000 paisa pending
        now = datetime.utcnow()
        with app.app_context():
            handovers = []
            for i in range(22):
                handovers.append(CodHandover(
                    handover_number=f"PAG-DEP-{i:02d}", driver_id=info["driver"],
                    branch_id=info["branch"], method="CASH", total_paisa=1000,
                    pay_to_employee_id=info["employee"], handover_status="PENDING_APPROVAL",
                    submitted_at=now - timedelta(days=2) + timedelta(minutes=i)))
            # Approved today: no received amount, and zero received -- both
            # fall back to the deposit total (77,700 + 10,000 paisa).
            for n, total, received in (("A", 77700, None), ("B", 10000, 0)):
                handovers.append(CodHandover(
                    handover_number=f"PAG-DEP-OK{n}", driver_id=info["driver"],
                    branch_id=info["branch"], method="CASH", total_paisa=total,
                    received_amount_paisa=received, pay_to_employee_id=info["employee"],
                    handover_status="APPROVED", submitted_at=now, decided_at=now))
            handovers.append(CodHandover(  # approved yesterday: not "today"
                handover_number="PAG-DEP-OLD", driver_id=info["driver"],
                branch_id=info["branch"], method="CASH", total_paisa=99900,
                pay_to_employee_id=info["employee"], handover_status="APPROVED",
                submitted_at=now - timedelta(days=1), decided_at=now - timedelta(days=1)))
            db.session.add_all(handovers)
            db.session.commit()
            info["created"]["handovers"] = [h.id for h in handovers]

        p1 = client.get("/driver/cash").get_data(as_text=True)
        assert "Rs. 3,250.00" in p1          # in hand: all 25, not the 20 shown
        assert "25 collection(s) to deposit" in p1
        assert "Rs. 1,500.00" in p1          # pending approval
        assert "Rs. 877.00" in p1            # deposited today, yesterday excluded
        assert "30 h" in p1                  # oldest cash, from the full set
        assert "PAG-COD-24" in p1 and "PAG-COD-04" not in p1
        assert "Showing 1–20 of 25 outstanding collections" in p1
        assert "Showing 1–20 of 25 deposits" in p1

        p2 = client.get("/driver/cash?cash_page=2").get_data(as_text=True)
        assert "PAG-COD-04" in p2 and "PAG-COD-00" in p2 and "PAG-COD-24" not in p2
        assert "Rs. 3,250.00" in p2 and "Rs. 877.00" in p2  # KPIs unchanged by page

        # The two lists page independently.
        dep2 = client.get("/driver/cash?handover_page=2").get_data(as_text=True)
        assert "PAG-COD-24" in dep2                       # collections still page 1
        assert "Showing 21–25 of 25 deposits" in dep2

        # Pay Online is a checkbox deposit form: every outstanding row must
        # stay selectable, so it is deliberately unpaginated.
        pay = client.get("/driver/cash/pay-online").get_data(as_text=True)
        assert pay.count('name="collection_ids"') == 25


def test_my_runs_pages_runs_and_cash_without_hiding_today(app, client):
    with _fresh_driver(app, client, "runs") as info:
        _seed_collections(app, info, "RUN", amounts=[10000] * 25)  # Rs. 2,500.00
        with app.app_context():
            vehicle_id = Vehicle.query.filter_by(is_deleted=False).first().id
            routes = [
                Route(branch_id=info["branch"], driver_id=info["driver"],
                      vehicle_id=vehicle_id, route_code=f"PAG-RUN-{i:02d}",
                      route_date=date.today() - timedelta(days=i),
                      route_status="ACTIVE" if i == 0 else "COMPLETED")
                for i in range(22)
            ]
            db.session.add_all(routes)
            db.session.commit()
            info["created"]["routes"] = [r.id for r in routes]

        p1 = client.get("/driver/my-runs").get_data(as_text=True)
        assert "Route PAG-RUN-00" in p1      # today's run, newest first
        assert "Route PAG-RUN-19" in p1 and "Route PAG-RUN-20" not in p1
        assert "Not yet submitted: Rs. 2,500.00" in p1  # all 25 collections
        assert "Showing 1–20 of 25 COD collections" in p1

        p2 = client.get("/driver/my-runs?run_page=2").get_data(as_text=True)
        assert "Route PAG-RUN-20" in p2 and "Route PAG-RUN-21" in p2
        assert "Route PAG-RUN-00" not in p2
        assert "Not yet submitted: Rs. 2,500.00" in p2

        cash2 = client.get("/driver/my-runs?cash_page=2").get_data(as_text=True)
        assert "Route PAG-RUN-00" in cash2   # runs stay on page 1
        assert "Showing 21–25 of 25 COD collections" in cash2
