import json
from datetime import datetime
from app.extensions import db
from app.models.finance import Invoice, Payment, Refund, CodCollection, CodRemittance
from app.models.shipments import Shipment
from app.models.support import AppSetting
from app.security.scope import require_branch
from app.services.audit_service import log_audit

REASON_LABELS = [
    ("CANCELLED_SHIPMENT", "Cancelled shipment"),
    ("DAMAGED_LOST", "Damaged or lost parcel"),
    ("OVERCHARGE", "Overcharge"),
    ("DUPLICATE_PAYMENT", "Duplicate payment"),
    ("PAYMENT_REVERSAL", "Payment reversal (bounced)"),
    ("OTHER", "Other"),
]
REASON_CODES = {code for code, _ in REASON_LABELS}


def get_refund_auto_limit_paisa() -> int:
    """Return auto-approve refund limit in paisa from app_settings (default Rs 2,000)."""
    row = AppSetting.query.filter_by(setting_key="refund_auto_limit_pkr", is_deleted=False).first()
    if row and row.value_json:
        try:
            val = json.loads(row.value_json)
            if isinstance(val, dict):
                val = val.get("limit_pkr", 2000)
            pkr = int(float(val))
            if pkr >= 0:
                return pkr * 100
        except (ValueError, TypeError):
            pass
    return 200000


def sync_invoice_status(inv, actor_user_id=None):
    """Synchronize invoice status after payment or processed refund without reopening paid refunds."""
    if inv.invoice_status == "CANCELLED":
        return
    if inv.amount_due_paisa > 0:
        new = "ISSUED"
    elif inv.total_received_paisa and inv.total_refunded_paisa >= inv.total_received_paisa:
        new = "REFUNDED"
    elif inv.total_refunded_paisa > 0:
        new = "PARTIALLY_REFUNDED"
    else:
        new = "PAID"
    if new != inv.invoice_status:
        inv.invoice_status = new
        inv.updated_at = datetime.utcnow()
        inv.updated_by = actor_user_id

class FinanceService:
    @staticmethod
    def record_payment(
        invoice_id: int,
        amount_paisa: int,
        method: str,
        reference_code: str,
        employee_id: int,
        actor_user_id: int,
    ) -> Payment:
        if amount_paisa <= 0:
            raise ValueError("Payment amount must be greater than zero paisa.")

        invoice = Invoice.query.filter_by(id=invoice_id, is_deleted=False).with_for_update().first()
        if not invoice:
            raise ValueError("Invoice not found.")

        payment = Payment(
            invoice_id=invoice.id,
            received_by_employee_id=employee_id,
            amount_paisa=amount_paisa,
            method=method,
            reference_code=reference_code,
            paid_at=datetime.utcnow(),
            payment_status="SETTLED",
            created_by=actor_user_id,
        )
        invoice.payments.append(payment)
        db.session.add(payment)
        db.session.flush()

        sync_invoice_status(invoice, actor_user_id)

        log_audit(
            action="PAYMENT_RECEIVED",
            entity_type="Invoice",
            entity_id=invoice.id,
            after={"amount_paisa": amount_paisa, "method": method, "ref": reference_code},
            user_id=actor_user_id,
        )

        db.session.commit()
        return payment

    @staticmethod
    def request_refund(
        payment_id: int,
        amount_paisa: int,
        reason_code: str,
        reason: str,
        method: str,
        reference_code: str | None,
        requester,
        actor_user_id: int,
        is_super: bool = False,
        auto_limit_paisa: int | None = None,
    ) -> Refund:
        reason = (reason or "").strip()
        if reason_code not in REASON_CODES:
            raise ValueError("Select a refund reason.")
        if len(reason) < 5:
            raise ValueError("Please describe the reason (at least 5 characters).")
        if amount_paisa <= 0:
            raise ValueError("Refund amount must be greater than zero.")
        if method not in ("CASH", "BANK_TRANSFER"):
            raise ValueError("Select how the money is returned.")
        ref_clean = (reference_code or "").strip() or None
        if method == "BANK_TRANSFER" and not ref_clean:
            raise ValueError("Enter the bank transfer reference.")
        if not requester:
            raise ValueError("Your account has no staff profile. Ask an administrator to run the profile fix.")

        payment = Payment.query.filter_by(id=payment_id, is_deleted=False).with_for_update().first()
        if not payment or payment.payment_status != "SETTLED":
            raise ValueError("Payment not found.")

        already = sum(
            r.amount_paisa
            for r in payment.refunds
            if r.refund_status in ("PENDING", "PROCESSED") and not r.is_deleted
        )
        available = payment.amount_paisa - already
        if amount_paisa > available:
            raise ValueError(f"You can refund at most {available / 100:,.2f} PKR on this payment.")

        if auto_limit_paisa is None:
            auto_limit_paisa = get_refund_auto_limit_paisa()

        now = datetime.utcnow()
        immediate = is_super or amount_paisa <= auto_limit_paisa
        r = Refund(
            payment_id=payment.id,
            requested_by_employee_id=requester.id,
            authorized_by_employee_id=requester.id if immediate else None,
            amount_paisa=amount_paisa,
            reason_code=reason_code,
            reason=reason,
            method=method,
            reference_code=ref_clean,
            refund_status="PROCESSED" if immediate else "PENDING",
            requested_at=now,
            processed_at=now if immediate else None,
            created_by=actor_user_id,
        )
        db.session.add(r)
        payment.refunds.append(r)
        db.session.flush()

        if immediate:
            sync_invoice_status(payment.invoice, actor_user_id)

        log_audit(
            action="REFUND_PROCESSED" if immediate else "REFUND_REQUESTED",
            entity_type="Refund",
            entity_id=r.id,
            after={"amount_paisa": amount_paisa, "reason_code": reason_code, "status": r.refund_status},
            user_id=actor_user_id,
        )
        db.session.commit()
        return r

    @staticmethod
    def decide_refund(
        refund_id: int,
        approver,
        approve: bool,
        note: str | None,
        actor_user_id: int,
        is_super: bool = False,
    ) -> Refund:
        if not approver:
            raise ValueError("Your account has no staff profile. Ask an administrator to run the profile fix.")
        r = Refund.query.filter_by(id=refund_id, is_deleted=False).with_for_update().first()
        if not r or r.refund_status != "PENDING":
            raise ValueError("This refund has already been decided.")
        if r.requested_by_employee_id == approver.id:
            raise ValueError("You cannot approve a refund that you requested.")
        if not is_super:
            require_branch(r.payment.invoice.shipment.origin_branch_id)
        note_clean = (note or "").strip() or None
        if not approve and len(note_clean or "") < 5:
            raise ValueError("Please give a reason for rejecting.")

        r.refund_status = "PROCESSED" if approve else "REJECTED"
        r.authorized_by_employee_id = approver.id
        r.decision_note = note_clean
        r.processed_at = datetime.utcnow()
        r.updated_at = datetime.utcnow()
        r.updated_by = actor_user_id
        if approve:
            sync_invoice_status(r.payment.invoice, actor_user_id)

        log_audit(
            action="REFUND_APPROVED" if approve else "REFUND_REJECTED",
            entity_type="Refund",
            entity_id=r.id,
            after={"status": r.refund_status, "note": note_clean},
            user_id=actor_user_id,
        )
        db.session.commit()
        return r

    @staticmethod
    def collect_cod(shipment_id: int, driver_id: int, amount_paisa: int, actor_user_id: int) -> CodCollection:
        if amount_paisa <= 0:
            raise ValueError("COD amount collected must be positive.")

        shipment = Shipment.query.filter_by(id=shipment_id, is_deleted=False).first()
        if not shipment:
            raise ValueError("Shipment not found.")

        existing = CodCollection.query.filter_by(shipment_id=shipment_id, is_deleted=False).first()
        if existing:
            raise ValueError("COD collection already recorded for this shipment.")

        collection = CodCollection(
            shipment_id=shipment_id,
            collected_by_driver_id=driver_id,
            amount_paisa=amount_paisa,
            collected_at=datetime.utcnow(),
            collection_status="COLLECTED",
            created_by=actor_user_id,
        )
        db.session.add(collection)

        log_audit(
            action="COD_COLLECTED",
            entity_type="Shipment",
            entity_id=shipment.id,
            after={"amount_paisa": amount_paisa, "driver_id": driver_id},
            user_id=actor_user_id,
        )

        db.session.commit()
        return collection

    @staticmethod
    def handover_cod(collection_id: int, actor_user_id: int) -> CodCollection:
        """Legacy one-click handover disabled; use CodHandoverService with Finance approval."""
        raise ValueError("Direct one-click COD handover is disabled. Submit online or hand cash to Finance.")

    @staticmethod
    def remit_cod(cod_collection_id: int = None, amount_paisa: int = 0, reference_code: str = None, employee_id: int = None, actor_user_id: int = None, collection_id: int = None) -> CodRemittance:
        target_id = cod_collection_id or collection_id
        if not target_id:
            raise ValueError("Collection ID is required.")
        if amount_paisa <= 0:
            raise ValueError("Remittance amount must be positive.")

        collection = CodCollection.query.filter_by(id=target_id, is_deleted=False).with_for_update().first()
        if not collection:
            raise ValueError("COD collection not found.")
        if collection.collection_status != "HANDED_OVER":
            raise ValueError("COD must be handed over and approved by Finance before remitting to the merchant.")

        existing_remitted = sum(r.amount_paisa for r in collection.remittances if r.remittance_status == "COMPLETED" and not r.is_deleted)
        if existing_remitted + amount_paisa > collection.amount_paisa:
            raise ValueError(f"Remittance amount exceeds collected COD. Available: {collection.amount_paisa - existing_remitted} paisa.")

        remittance = CodRemittance(
            cod_collection_id=collection.id,
            received_by_employee_id=employee_id,
            amount_paisa=amount_paisa,
            remitted_at=datetime.utcnow(),
            reference_code=reference_code,
            remittance_status="COMPLETED",
            created_by=actor_user_id,
        )
        db.session.add(remittance)

        if existing_remitted + amount_paisa >= collection.amount_paisa:
            collection.collection_status = "REMITTED"
            collection.updated_at = datetime.utcnow()
            collection.updated_by = actor_user_id

        log_audit(
            action="COD_REMITTED",
            entity_type="CodCollection",
            entity_id=collection.id,
            after={"amount_paisa": amount_paisa, "ref": reference_code},
            user_id=actor_user_id,
        )

        db.session.commit()
        return remittance
