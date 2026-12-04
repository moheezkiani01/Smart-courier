import pytest
from app.models.finance import Invoice, CodCollection
from app.models.organization import Employee
from app.services.finance_service import FinanceService

def test_invoice_payment_settlement(app):
    """Verify posting payment settles invoice balance."""
    with app.app_context():
        emp = Employee.query.first()
        invoice = next(
            (i for i in Invoice.query.filter_by(invoice_status="ISSUED", is_deleted=False).all() if i.total_refunded_paisa == 0 and i.amount_due_paisa > 0),
            None,
        )
        if not invoice:
            invoice = next(
                (i for i in Invoice.query.filter_by(is_deleted=False).all() if i.total_refunded_paisa == 0),
                Invoice.query.first(),
            )
            invoice.invoice_status = "ISSUED"

        due = invoice.amount_due_paisa
        assert due > 0

        payment = FinanceService.record_payment(
            invoice_id=invoice.id,
            amount_paisa=due,
            method="CASH",
            reference_code="RECEIPT-001",
            employee_id=emp.id,
            actor_user_id=1,
        )

        assert payment.id is not None
        assert payment.payment_status == "SETTLED"
        assert invoice.invoice_status == "PAID"
        assert invoice.amount_due_paisa == 0

def test_refund_cannot_exceed_payment_amount(app):
    """Ensure financial refund invariants prevent over-refunding."""
    with app.app_context():
        emp = Employee.query.first()
        invoice = Invoice.query.filter_by(invoice_status="PAID").first()
        payment = invoice.payments[0]

        # Attempt to refund double the payment
        with pytest.raises(ValueError):
            FinanceService.request_refund(
                payment_id=payment.id,
                amount_paisa=payment.amount_paisa * 2,
                reason_code="OVERCHARGE",
                reason="Unauthorized excess claim",
                method="CASH",
                reference_code=None,
                requester=emp,
                actor_user_id=1,
                is_super=True,
            )

def test_cod_collection_and_remittance(app):
    """Verify cash-on-delivery collection and merchant remittance reconciliation."""
    with app.app_context():
        emp = Employee.query.first()
        collection = CodCollection.query.first()
        assert collection is not None
        assert collection.amount_paisa > 0

        pending = collection.pending_remittance_paisa
        if pending > 0:
            from app.extensions import db
            collection.collection_status = "HANDED_OVER"
            db.session.flush()
            remittance = FinanceService.remit_cod(
                collection_id=collection.id,
                amount_paisa=pending,
                reference_code="IBFT-BANK-SETTLE",
                employee_id=emp.id,
                actor_user_id=1,
            )
            assert remittance.id is not None
            assert collection.collection_status == "REMITTED"
            assert collection.pending_remittance_paisa == 0


def test_handover_cod_lifecycle(app):
    """Verify legacy direct one-click handover_cod is disabled in favor of CodHandoverService."""
    from app.extensions import db

    with app.app_context():
        coll = CodCollection.query.filter_by(is_deleted=False).first()
        assert coll is not None
        coll.collection_status = "COLLECTED"
        db.session.commit()

        with pytest.raises(ValueError, match="disabled"):
            FinanceService.handover_cod(collection_id=coll.id, actor_user_id=1)


def test_ui_gates_hide_403_actions_for_restricted_roles(client, app):
    """Verify restricted roles do not see UI buttons that would return 403."""
    def login(email, pwd="AdminPass@1234"):
        client.post("/auth/logout", follow_redirects=True)
        r = client.post("/auth/login", data={"email": email, "password": pwd}, follow_redirects=True)
        assert r.status_code == 200

    # 1. Support Agent on /customers/
    login("support@smartcourier.pk")
    resp = client.get("/customers/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "New Customer" not in html
    assert "customers/edit" not in html
    assert "bi-pencil" not in html
    assert "customers.deactivate" not in html
    assert "Deactivate this customer" not in html

    # 2. Branch Manager on /admin/hubs and /admin/zones
    login("lahore.manager@smartcourier.pk")
    resp_hubs = client.get("/admin/hubs")
    assert resp_hubs.status_code == 200
    assert "deactivate_hub" not in resp_hubs.get_data(as_text=True)

    resp_zones = client.get("/admin/zones")
    assert resp_zones.status_code == 200
    assert "Add Service Zone" not in resp_zones.get_data(as_text=True)

    # 3. Dispatcher on /hubs/transfers
    login("dispatcher.lahore@smartcourier.pk")
    resp_trans = client.get("/hubs/transfers")
    assert resp_trans.status_code == 200
    html_trans = resp_trans.get_data(as_text=True)
    assert "receive_transfer" not in html_trans
    assert 'class="btn btn-sm btn-outline-success"><i class="bi bi-check-lg me-1"></i>Receive' not in html_trans

    # 4. Hub Operator on /shipments/ and /
    login("hub.lahore@smartcourier.pk")
    resp_ship = client.get("/shipments/")
    assert resp_ship.status_code == 200
    assert "Book New Shipment" not in resp_ship.get_data(as_text=True)

    resp_dash = client.get("/")
    assert resp_dash.status_code == 200
    assert "finance/invoices/" not in resp_dash.get_data(as_text=True)

    client.post("/auth/logout", follow_redirects=True)

