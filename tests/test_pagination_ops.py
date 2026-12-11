"""Server-side pagination (20/page) on the operations list pages:
shipments, customers (+ customer-detail sub-lists), support tickets and
notifications, dispatch vehicles, plus a render smoke test for the rest.

Rows are seeded with PAGOPS/PAGDET markers and every list assertion goes
through the page's own search filter where one exists, so the shared
session seed data cannot change the counts. All seeded rows are removed
again when the module finishes.
"""
import re
from datetime import datetime, timedelta

import pytest

from app.extensions import db
from app.models.catalog import (
    Customer, CustomerAddress, PackagingType, ParcelCategory,
    RecipientProfile, ServiceType,
)
from app.models.dispatch import Vehicle
from app.models.organization import Branch, ServiceZone
from app.models.shipments import Shipment
from app.models.support import Notification, SupportTicket

BASE = datetime(2027, 1, 1, 9, 0, 0)  # newer than any seed row


def _html(client, path, **args):
    res = client.get(path, query_string=args)
    assert res.status_code == 200, (path, args, res.status_code)
    return res.data.decode("utf-8")


def _markers(html, pattern):
    return set(re.findall(pattern, html))


@pytest.fixture(scope="module")
def seeded(app):
    with app.app_context():
        branch = Branch.query.filter_by(is_deleted=False).first()
        zone = ServiceZone.query.filter_by(is_deleted=False).first()
        refs = dict(
            origin_branch_id=branch.id, destination_branch_id=branch.id,
            service_type_id=ServiceType.query.filter_by(is_deleted=False).first().id,
            parcel_category_id=ParcelCategory.query.filter_by(is_deleted=False).first().id,
            packaging_type_id=PackagingType.query.filter_by(is_deleted=False).first().id,
            weight_grams=500,
        )
        customers = [
            Customer(customer_code=f"PAGOPS-C{i:02d}", full_name=f"PagOps Cust {i:02d}",
                     phone=f"+92300000{i:04d}", created_at=BASE + timedelta(minutes=i))
            for i in range(1, 26)
        ]
        detail = Customer(customer_code="PAGDET-C", full_name="PagDetail Customer",
                          phone="+923000009999", created_at=BASE)
        db.session.add_all(customers + [detail])
        db.session.flush()

        # 25 BOOKED + 5 newer DELIVERED, all owned by a PagOps customer
        # (never the seeded login customer, so scoping can be asserted).
        shipments = [
            Shipment(tracking_number=f"PAGOPS-S{i:02d}", customer_id=customers[0].id,
                     shipment_status="BOOKED", booked_at=BASE + timedelta(minutes=i), **refs)
            for i in range(1, 26)
        ] + [
            Shipment(tracking_number=f"PAGOPS-D{i:02d}", customer_id=customers[0].id,
                     shipment_status="DELIVERED", booked_at=BASE + timedelta(hours=2, minutes=i), **refs)
            for i in range(1, 6)
        ]
        detail_shipments = [
            Shipment(tracking_number=f"PAGDET-S{i:02d}", customer_id=detail.id,
                     shipment_status="BOOKED", booked_at=BASE + timedelta(minutes=i), **refs)
            for i in range(1, 24)
        ]
        tickets = [
            SupportTicket(ticket_number=f"PAGOPS-T{i:02d}", customer_id=customers[0].id,
                          subject=f"PagOps ticket {i:02d}",
                          ticket_status="OPEN" if i <= 22 else "CLOSED",
                          opened_at=BASE + timedelta(minutes=i))
            for i in range(1, 26)
        ]
        notifications = [
            Notification(recipient="pagops@example.pk", subject=f"PAGOPS-N{i:02d}",
                         body="pagination", created_for_event_at=BASE + timedelta(minutes=i))
            for i in range(1, 26)
        ]
        addresses = [
            CustomerAddress(customer_id=detail.id, zone_id=zone.id, label=f"PAGDET-ADDR-{i:02d}",
                            line1=f"{i} Test Street", city="Lahore")
            for i in range(1, 22)
        ]
        recipients = [
            RecipientProfile(customer_id=detail.id, name=f"PAGDET-REC-{i:02d}",
                             phone=f"+92311111{i:04d}")
            for i in range(1, 22)
        ]
        vehicles = [
            Vehicle(branch_id=branch.id, plate_number=f"PAGOPS-V{i:02d}", vehicle_type="VAN")
            for i in range(1, 23)
        ]
        db.session.add_all(shipments + detail_shipments + tickets + notifications
                           + addresses + recipients + vehicles)
        db.session.commit()
        info = {"detail_id": detail.id, "branch_id": branch.id,
                "last_detail_shipment_id": detail_shipments[-1].id}

    yield info

    with app.app_context():
        for model, column, prefix in (
            (SupportTicket, SupportTicket.ticket_number, "PAGOPS-"),
            (Notification, Notification.subject, "PAGOPS-"),
            (Shipment, Shipment.tracking_number, "PAGOPS-"),
            (Shipment, Shipment.tracking_number, "PAGDET-"),
            (CustomerAddress, CustomerAddress.label, "PAGDET-"),
            (RecipientProfile, RecipientProfile.name, "PAGDET-"),
            (Vehicle, Vehicle.plate_number, "PAGOPS-"),
            (Customer, Customer.customer_code, "PAGOPS-"),
            (Customer, Customer.customer_code, "PAGDET-"),
        ):
            model.query.filter(column.like(prefix + "%")).delete(synchronize_session=False)
        db.session.commit()


# ---------------------------------------------------------------- shipments

def test_shipments_page_one_and_two(authenticated_admin, seeded):
    p1 = _html(authenticated_admin, "/shipments/", q="PAGOPS")
    p2 = _html(authenticated_admin, "/shipments/", q="PAGOPS", page=2)
    rows1, rows2 = _markers(p1, r"PAGOPS-[SD]\d\d"), _markers(p2, r"PAGOPS-[SD]\d\d")
    assert len(rows1) == 20 and len(rows2) == 10
    assert rows1.isdisjoint(rows2)
    assert "PAGOPS-D05" in rows1  # newest first, ordering unchanged
    assert "of 30 shipments" in p1 and "of 30 shipments" in p2  # full set


def test_shipments_filter_and_page_together(authenticated_admin, seeded):
    p1 = _html(authenticated_admin, "/shipments/", q="PAGOPS", status="BOOKED")
    p2 = _html(authenticated_admin, "/shipments/", q="PAGOPS", status="BOOKED", page=2)
    assert len(_markers(p1, r"PAGOPS-S\d\d")) == 20
    assert _markers(p2, r"PAGOPS-[SD]\d\d") == {f"PAGOPS-S{i:02d}" for i in range(1, 6)}
    assert "PAGOPS-D" not in p1 + p2
    assert "of 25 shipments" in p2
    # The bar carries the search and the status filter into its links.
    href = re.search(r'href="([^"]*page=2[^"]*)"', p1).group(1)
    assert "q=PAGOPS" in href and "status=BOOKED" in href


def test_shipments_bad_and_out_of_range_page(authenticated_admin, seeded):
    last = _html(authenticated_admin, "/shipments/", q="PAGOPS", status="BOOKED", page=2)
    clamped = _html(authenticated_admin, "/shipments/", q="PAGOPS", status="BOOKED", page=999)
    assert _markers(clamped, r"PAGOPS-S\d\d") == _markers(last, r"PAGOPS-S\d\d")
    first = _markers(_html(authenticated_admin, "/shipments/", q="PAGOPS"), r"PAGOPS-[SD]\d\d")
    for bad in ("abc", "0", "-3", ""):
        html = _html(authenticated_admin, "/shipments/", q="PAGOPS", page=bad)
        assert _markers(html, r"PAGOPS-[SD]\d\d") == first


def test_shipments_customer_scoping_still_applied(authenticated_customer, seeded):
    html = _html(authenticated_customer, "/shipments/", q="PAGOPS")
    assert _markers(html, r"PAGOPS-[SD]\d\d") == set()
    assert "No shipments found." in html  # empty state still renders


# ---------------------------------------------------------------- customers

def test_customers_pagination(authenticated_admin, seeded):
    p1 = _html(authenticated_admin, "/customers/", q="PagOps Cust")
    p2 = _html(authenticated_admin, "/customers/", q="PagOps Cust", page=2)
    rows1 = _markers(p1, r"PAGOPS-C\d\d")
    rows2 = _markers(p2, r"PAGOPS-C\d\d")
    assert len(rows1) == 20 and len(rows2) == 5 and rows1.isdisjoint(rows2)
    assert "PAGOPS-C25" in rows1  # newest first
    assert "of 25 customers" in p1
    href = re.search(r'href="([^"]*page=2[^"]*)"', p1).group(1)
    assert "q=PagOps" in href  # search carried


def test_customer_detail_sublists_totals_and_repeat(authenticated_admin, seeded):
    path = f"/customers/{seeded['detail_id']}"
    p1 = _html(authenticated_admin, path)
    assert len(_markers(p1, r"PAGDET-ADDR-\d\d")) == 20
    assert len(_markers(p1, r"PAGDET-REC-\d\d")) == 20
    assert len(_markers(p1, r"PAGDET-S\d\d")) == 20
    # Badges are the FULL sets (21/21), not the 20 rows on this page.
    assert p1.count(">21</span>") == 2
    assert "of 23 shipments" in p1
    # "Repeat Last Shipment" targets the newest shipment overall, even
    # though it is not on shipments page 1.
    assert "PAGDET-S23" not in p1
    assert f"repeat={seeded['last_detail_shipment_id']}" in p1

    p2 = _html(authenticated_admin, path, shipments_page=2, addresses_page=2,
               recipients_page=2)
    assert _markers(p2, r"PAGDET-S\d\d") == {"PAGDET-S21", "PAGDET-S22", "PAGDET-S23"}
    assert _markers(p2, r"PAGDET-ADDR-\d\d") == {"PAGDET-ADDR-21"}
    assert _markers(p2, r"PAGDET-REC-\d\d") == {"PAGDET-REC-21"}
    assert p2.count(">21</span>") == 2
    # Each list pages independently: moving only shipments leaves the
    # addresses on page 1, and its links carry the shipments page.
    mixed = _html(authenticated_admin, path, shipments_page=2)
    assert len(_markers(mixed, r"PAGDET-ADDR-\d\d")) == 20
    assert "shipments_page=2" in mixed


# ------------------------------------------------------------------ support

def test_tickets_pagination_filter_and_clamp(authenticated_admin, seeded):
    p1 = _html(authenticated_admin, "/support/tickets", q="PagOps")
    p2 = _html(authenticated_admin, "/support/tickets", q="PagOps", page=2)
    rows1, rows2 = _markers(p1, r"PAGOPS-T\d\d"), _markers(p2, r"PAGOPS-T\d\d")
    assert len(rows1) == 20 and len(rows2) == 5 and rows1.isdisjoint(rows2)
    assert "of 25 tickets" in p1

    open2 = _html(authenticated_admin, "/support/tickets", q="PagOps", status="OPEN", page=2)
    assert _markers(open2, r"PAGOPS-T\d\d") == {"PAGOPS-T01", "PAGOPS-T02"}
    assert "of 22 tickets" in open2
    href = re.search(r'href="([^"]*page=1[^"]*)"', open2).group(1)
    assert "status=OPEN" in href and "q=PagOps" in href

    clamped = _html(authenticated_admin, "/support/tickets", q="PagOps", page=999)
    assert _markers(clamped, r"PAGOPS-T\d\d") == rows2
    bad = _html(authenticated_admin, "/support/tickets", q="PagOps", page="xyz")
    assert _markers(bad, r"PAGOPS-T\d\d") == rows1


def test_notifications_no_longer_capped_at_50(authenticated_admin, seeded):
    # Seeded rows are the newest: 20 on page 1, the other 5 lead page 2.
    p1 = _html(authenticated_admin, "/support/notifications")
    p2 = _html(authenticated_admin, "/support/notifications", page=2)
    assert len(_markers(p1, r"PAGOPS-N\d\d")) == 20
    assert _markers(p2, r"PAGOPS-N\d\d") == {f"PAGOPS-N{i:02d}" for i in range(1, 6)}


# ------------------------------------------------------------- dispatch/hubs

def test_vehicles_paginate_and_form_still_works(authenticated_admin, seeded):
    last = _html(authenticated_admin, "/dispatch/vehicles", page=999)
    assert "PAGOPS-V22" in last
    assert "Register Vehicle" in last  # POST form untouched by paging
    first = _html(authenticated_admin, "/dispatch/vehicles")
    assert "PAGOPS-V22" not in first

    res = authenticated_admin.post(
        "/dispatch/vehicles?page=2",
        data={"branch_id": seeded["branch_id"], "plate_number": "PAGOPS-V99",
              "vehicle_type": "VAN", "capacity_grams": 50000},
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert "PAGOPS-V99" in _html(authenticated_admin, "/dispatch/vehicles", page=999)


@pytest.mark.parametrize("path", [
    "/dispatch/routes", "/dispatch/vehicles", "/dispatch/drivers",
    "/hubs/transfers", "/hubs/quick-scan",
    "/support/notifications", "/support/feedback", "/support/canned-replies",
])
def test_other_ops_pages_render_with_page_params(authenticated_admin, seeded, path):
    _html(authenticated_admin, path)
    _html(authenticated_admin, path, page=2, reschedules_page=2)
    _html(authenticated_admin, path, page="bogus")
