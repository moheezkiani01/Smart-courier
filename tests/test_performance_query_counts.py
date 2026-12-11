"""Query-count regression tests for the 2026-12-11 performance fixes.

Live QA found every Super Admin page slow because the Recycle Bin sidebar
badge sent one COUNT per registered entity type (58 round trips to a remote
database), and the rates / invoices / export / print pages lazy-loaded
related rows one query at a time. These tests pin the shape of the fix:
counts stay correct and live, totals stay identical, and the number of SQL
statements no longer grows with the number of rows on the page.

Measured before/after on a seeded throwaway database (64 rate cards, 65
invoices, 70 deleted rows): badge 58 -> 1, recycle bin page 208 -> 10,
/catalog/rates 75 -> 8, invoice list 259 -> 9, CSV export 262 -> 9,
60-invoice bulk print 369 -> 12, with byte-identical responses.
"""
import contextlib
from datetime import datetime, timedelta

from sqlalchemy import event

from app.extensions import db
from app.models.auth import User
from app.models.catalog import Customer, PackagingType
from app.models.finance import Invoice
from app.models.support import CannedReply
from app.services import recycle_bin_service as bin_service


@contextlib.contextmanager
def count_statements(app):
    """Count SQL statements executed on the app engine inside the block."""
    with app.app_context():
        engine = db.engine
    counter = {"n": 0, "statements": []}

    def _before(conn, cursor, statement, params, context, executemany):
        counter["n"] += 1
        counter["statements"].append(statement)

    event.listen(engine, "before_cursor_execute", _before)
    try:
        yield counter
    finally:
        event.remove(engine, "before_cursor_execute", _before)


def _admin_id(app):
    with app.app_context():
        return User.query.filter_by(email="admin@smartcourier.pk").first().id


def _hard_delete(app, rows):
    with app.app_context():
        for model, oid in rows:
            obj = db.session.get(model, oid)
            if obj is not None:
                db.session.delete(obj)
        db.session.commit()


def test_recycle_counts_are_correct_and_one_statement(app):
    """type_counts/total_count: every registered type present, deleted rows
    of several types counted, live rows not counted, ONE SQL statement."""
    admin_id = _admin_id(app)
    created = []
    try:
        with app.app_context():
            before = bin_service.type_counts()
            before_total = bin_service.total_count()
            now = datetime.utcnow()
            for i in range(3):
                row = Customer(customer_code=f"PERF-CNT-C{i}", full_name=f"Perf Count {i}",
                               phone="03000000000", is_deleted=True,
                               deleted_at=now, deleted_by=admin_id)
                db.session.add(row)
                db.session.flush()
                created.append((Customer, row.id))
            live = Customer(customer_code="PERF-CNT-LIVE", full_name="Perf Live",
                            phone="03000000000")
            db.session.add(live)
            db.session.flush()
            created.append((Customer, live.id))
            for i in range(2):
                row = PackagingType(code=f"PERF-CNT-P{i}", name=f"Perf Pack {i}",
                                    fee_paisa=100, max_weight_grams=1000, is_deleted=True,
                                    deleted_at=now, deleted_by=admin_id)
                db.session.add(row)
                db.session.flush()
                created.append((PackagingType, row.id))
            reply = CannedReply(title="Perf count reply", category="GENERAL", body="Hi",
                                is_deleted=True, deleted_at=now, deleted_by=admin_id)
            db.session.add(reply)
            db.session.flush()
            created.append((CannedReply, reply.id))
            db.session.commit()

            with count_statements(app) as counter:
                counts = bin_service.type_counts()
            assert counter["n"] == 1, counter["statements"]
            assert "UNION ALL" in counter["statements"][0].upper()
            with count_statements(app) as counter:
                total = bin_service.total_count()
            assert counter["n"] == 1, counter["statements"]

            # Every registered type is present, empty ones as zero.
            assert set(counts) == {e["key"] for e in bin_service.RECYCLE_BIN_REGISTRY}
            assert counts["customer"] == before["customer"] + 3  # live row excluded
            assert counts["packaging_type"] == before["packaging_type"] + 2
            assert counts["canned_reply"] == before["canned_reply"] + 1
            for key, value in counts.items():
                if key not in ("customer", "packaging_type", "canned_reply"):
                    assert value == before[key], key
            assert total == before_total + 6
            assert total == sum(counts.values())
    finally:
        _hard_delete(app, created)


def test_recycle_list_queries_only_nonempty_types_and_one_page(app):
    """list_deleted without a search: one count statement, one SELECT per
    type that actually holds deleted rows, one deleted-by lookup — and the
    display strings are built only for the page shown, so 25 extra deleted
    rows do not add per-row queries."""
    admin_id = _admin_id(app)
    created = []
    try:
        with app.app_context():
            # Newest in the bin, so page 1 is entirely these customers.
            stamp = datetime.utcnow() + timedelta(days=1)
            for i in range(25):
                row = Customer(customer_code=f"PERF-LIST-{i}", full_name=f"Perf List {i}",
                               phone="03000000000", is_deleted=True,
                               deleted_at=stamp - timedelta(minutes=i),
                               deleted_by=admin_id)
                db.session.add(row)
                db.session.flush()
                created.append((Customer, row.id))
            db.session.commit()
            nonempty = sum(1 for v in bin_service.type_counts().values() if v)
            db.session.expire_all()

            with count_statements(app) as counter:
                items, total, total_pages = bin_service.list_deleted(page=1)
            assert counter["n"] <= nonempty + 2, counter["statements"]
            assert counter["n"] < len(bin_service.RECYCLE_BIN_REGISTRY)
            assert total >= 25 and total_pages >= 2
            assert len(items) == bin_service.PER_PAGE
            assert [i["name"] for i in items[:3]] == ["Perf List 0", "Perf List 1", "Perf List 2"]
            assert all(i["deleted_by"] == "Super Admin" for i in items)

            # Search still matches on the rendered name across the whole bin.
            items, total, _pages = bin_service.list_deleted(search="Perf List 24")
            assert total == 1 and items[0]["name"] == "Perf List 24"
    finally:
        _hard_delete(app, created)


def test_rates_page_query_count_does_not_grow_with_cards(app, authenticated_admin):
    """64+ seeded rate cards, each showing service, both zones and its tier
    count: eager loading keeps the whole page in a handful of statements
    (133 for a Super Admin before the fix, badge included)."""
    with count_statements(app) as counter:
        res = authenticated_admin.get("/catalog/rates")
    assert res.status_code == 200
    assert b"Tier(s)" in res.data
    assert counter["n"] <= 15, counter["statements"]


def test_invoice_list_export_and_bulk_print_query_counts(app, authenticated_admin):
    """Invoice money properties walk payments and refunds per row; with the
    eager loads the list, the CSV export and a bulk print of up to 60
    invoices each stay in a handful of statements."""
    with app.app_context():
        invoice_ids = [str(i.id) for i in Invoice.query.filter_by(is_deleted=False).limit(60).all()]
    assert invoice_ids

    with count_statements(app) as counter:
        res = authenticated_admin.get("/finance/invoices")
    assert res.status_code == 200
    assert counter["n"] <= 16, counter["statements"]

    with count_statements(app) as counter:
        res = authenticated_admin.get("/finance/invoices/export.csv")
    assert res.status_code == 200
    assert b"Invoice No" in res.data
    assert counter["n"] <= 16, counter["statements"]

    # The print view commits its audit entry after loading; that commit must
    # not expire the invoices back into per-row lazy loads.
    with count_statements(app) as counter:
        res = authenticated_admin.post("/finance/invoices/print",
                                       data={"invoice_ids": invoice_ids})
    assert res.status_code == 200
    assert counter["n"] <= 20, counter["statements"]


def test_eager_loaded_invoice_totals_match_lazy_totals(app):
    """Eager loading changes when rows are fetched, never the money: every
    invoice property and relation the pages read is identical either way."""
    from app.blueprints.finance.routes import _invoice_load_options

    def snapshot(invoices):
        return [
            (
                i.id, i.invoice_number, i.customer.full_name, i.shipment.tracking_number,
                i.shipment.origin_branch.city if i.shipment.origin_branch else None,
                i.shipment.destination_branch.city if i.shipment.destination_branch else None,
                i.shipment.service_type.name,
                tuple((it.description, it.line_total_paisa) for it in i.items),
                tuple((p.amount_paisa, p.payment_status) for p in i.payments),
                i.total_received_paisa, i.total_refunded_paisa,
                i.total_paid_paisa, i.amount_due_paisa,
            )
            for i in invoices
        ]

    with app.app_context():
        db.session.expire_all()
        with count_statements(app) as counter:
            eager = (
                Invoice.query.filter_by(is_deleted=False)
                .options(*_invoice_load_options(items=True, shipment_details=True))
                .order_by(Invoice.id)
                .all()
            )
            eager_snapshot = snapshot(eager)
        # Invoice query + payments + refunds + items, however many invoices.
        assert counter["n"] <= 5, counter["statements"]

        db.session.expire_all()
        lazy = Invoice.query.filter_by(is_deleted=False).order_by(Invoice.id).all()
        assert snapshot(lazy) == eager_snapshot
        assert eager_snapshot  # the seeded invoices were actually compared
