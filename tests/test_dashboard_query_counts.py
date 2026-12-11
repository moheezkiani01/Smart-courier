"""Dashboard round-trip regression tests (2026-12-11 speed fix).

Live, every dashboard took 15-33 seconds: 48-69 SQL statements each to a
remote PostgreSQL, where the network round trip -- not the SQL -- is the
cost. The fix folds per-panel counts into one UNION ALL batch, derives all
shipment KPIs/charts from one scoped snapshot, computes invoice money in
one query, stops customers building the staff dashboard, and eager-loads
auth + template relations. Measured on a production-like seeded database:
Admin 66 -> 8 statements, Branch Manager 64 -> 8, Booking Agent 48 -> 7,
Hub 52 -> 7, Dispatcher 50 -> 7, Driver 69 -> 6, Finance 55 -> 8,
Support 49 -> 7, Customer 58 -> 7, admin shipments list 16 -> 3, with
byte-identical HTML (CSRF token aside). Exact scoped numbers are pinned by
tests/test_qa_scope_fixes.py; these tests pin the round trips and the
money/batch helpers' correctness.
"""
import pytest

from app.blueprints.main.routes import _due_paisa, _invoice_money_rows, _paid_paisa
from app.extensions import db
from app.models.finance import Invoice
from app.models.shipments import Shipment
from app.utils.query_batch import batch_scalars, count_of, sum_of
from tests.test_performance_query_counts import count_statements

ROLE_EMAILS = [
    "admin@smartcourier.pk",
    "lahore.manager@smartcourier.pk",
    "booking.lahore@smartcourier.pk",
    "hub.lahore@smartcourier.pk",
    "dispatcher.lahore@smartcourier.pk",
    "driver1@smartcourier.pk",
    "finance@smartcourier.pk",
    "support@smartcourier.pk",
    "customer@smartcourier.pk",
]

# Measured 6-8 per role on the seeded database (auth + today + badge
# included); the ceiling leaves headroom for seed variation while still
# catching a return to per-panel queries.
DASHBOARD_CEILING = 12


def _login(client, email):
    client.post("/auth/logout", follow_redirects=True)
    res = client.post(
        "/auth/login",
        data={"email": email, "password": "AdminPass@1234"},
        follow_redirects=True,
    )
    assert res.status_code == 200, email


@pytest.mark.parametrize("email", ROLE_EMAILS)
def test_dashboard_statement_ceiling(app, client, email):
    _login(client, email)
    with count_statements(app) as counter:
        res = client.get("/")
    assert res.status_code == 200, email
    assert counter["n"] <= DASHBOARD_CEILING, (
        f"{email}: {counter['n']} statements\n" + "\n".join(counter["statements"])
    )


def test_admin_shipments_list_statement_ceiling(app, client):
    _login(client, "admin@smartcourier.pk")
    with count_statements(app) as counter:
        res = client.get("/shipments/")
    assert res.status_code == 200
    # Auth loader + joined list + recycle badge; no per-row lazy loads.
    assert counter["n"] <= 5, counter["statements"]


def test_batch_scalars_matches_individual_queries(app):
    with app.app_context():
        items = {
            # Unfiltered entity query: a bare func.count() would drop FROM
            # and return 1 -- count_of must keep it.
            "all_shipments": count_of(Shipment.query),
            "live_shipments": count_of(Shipment.query.filter_by(is_deleted=False)),
            "impossible": count_of(Shipment.query.filter(db.false())),
            "joined": count_of(
                Invoice.query.join(Shipment, Invoice.shipment_id == Shipment.id)
            ),
            "invoice_total": sum_of(Invoice.query, Invoice.total_paisa),
            "empty_sum": sum_of(
                Invoice.query.filter(db.false()), Invoice.total_paisa
            ),
        }
        with count_statements(app) as counter:
            values = batch_scalars(items)
        assert counter["n"] == 1
        assert values["all_shipments"] == Shipment.query.count()
        assert values["live_shipments"] == Shipment.query.filter_by(
            is_deleted=False
        ).count()
        assert values["impossible"] == 0
        assert values["joined"] == Invoice.query.join(
            Shipment, Invoice.shipment_id == Shipment.id
        ).count()
        assert values["invoice_total"] == sum(
            i.total_paisa for i in Invoice.query.all()
        )
        assert values["empty_sum"] == 0
        assert batch_scalars({}) == {}


def test_invoice_money_rows_match_model_properties(app):
    """One-query invoice money must equal the Invoice properties exactly,
    including per-invoice max(0) clamps, for every seeded invoice."""
    with app.app_context():
        with count_statements(app) as counter:
            rows = _invoice_money_rows(Invoice.query.filter_by(is_deleted=False))
        assert counter["n"] == 1
        assert rows, "seeded invoices expected"
        for invoice, received, refunded, reversed_ in rows:
            assert received == invoice.total_received_paisa, invoice.invoice_number
            assert refunded == invoice.total_refunded_paisa, invoice.invoice_number
            assert _paid_paisa(received, refunded) == invoice.total_paid_paisa
            assert _due_paisa(invoice, received, reversed_) == invoice.amount_due_paisa
