"""COD handover workflow service: driver online/cash deposits and Finance approval."""
import re
from datetime import datetime, timedelta
from app.extensions import db
from app.models.finance import CodCollection, CodHandover, CodHandoverItem
from app.models.organization import Employee, EmployeeBranch
from app.models.support import Notification
from app.services.audit_service import log_audit
from app.utils.helpers import paisa_to_pkr

ALLOWED_CHANNELS = {
    "JAZZCASH",
    "EASYPAISA",
    "HBL",
    "MEEZAN",
    "UBL",
    "ALLIED",
    "RAAST",
    "OTHER",
}
CHANNEL_LABELS = [
    ("JAZZCASH", "JazzCash"),
    ("EASYPAISA", "Easypaisa"),
    ("HBL", "HBL Bank"),
    ("MEEZAN", "Meezan Bank"),
    ("UBL", "UBL Bank"),
    ("ALLIED", "Allied Bank"),
    ("RAAST", "Raast ID / IBAN"),
    ("OTHER", "Other Bank / Wallet"),
]
MAX_RECEIPT = 2 * 1024 * 1024
_SIGNATURES = {
    b"\xff\xd8\xff": ("image/jpeg", ".jpg"),
    b"\x89PNG": ("image/png", ".png"),
    b"%PDF": ("application/pdf", ".pdf"),
}
_REF_RE = re.compile(r"^[A-Za-z0-9\-_/]{6,40}$")


def read_receipt(file_storage):
    """Validate receipt by magic bytes (not filename extension) and size <= 2 MB."""
    if not file_storage:
        raise ValueError("Please attach the payment receipt.")
    data = file_storage.read(MAX_RECEIPT + 1)
    if not data:
        raise ValueError("Please attach the payment receipt.")
    if len(data) > MAX_RECEIPT:
        raise ValueError("Receipt is too large (maximum 2 MB).")
    for sig, (mime, ext) in _SIGNATURES.items():
        if data.startswith(sig):
            return data, mime, ext
    raise ValueError("Receipt must be a JPG, PNG or PDF file.")


def branch_finance_officers(branch_id):
    """Return active FINANCE_OFFICER employees belonging to branch_id."""
    if not branch_id:
        return []
    employees = Employee.query.filter_by(is_deleted=False, status="ACTIVE").all()
    officers = []
    for emp in employees:
        if not emp.user or emp.user.is_deleted or emp.user.status == "DEACTIVE":
            continue
        if not emp.user.has_role("FINANCE_OFFICER"):
            continue
        in_branch = emp.primary_branch_id == branch_id or any(
            eb.branch_id == branch_id and not eb.is_deleted for eb in emp.employee_branches
        )
        if in_branch:
            officers.append(emp)
    officers.sort(key=lambda e: e.user.full_name)
    return officers


def _lock_collections(driver_id, ids):
    ids = sorted({int(i) for i in ids})
    if not ids:
        raise ValueError("Select at least one COD collection.")
    rows = (
        CodCollection.query.filter(CodCollection.id.in_(ids), CodCollection.is_deleted == False)
        .with_for_update()
        .all()
    )
    if len(rows) != len(ids):
        raise ValueError("One or more selected collections are invalid.")
    for c in rows:
        if c.collected_by_driver_id != driver_id:
            raise PermissionError("You can only deposit COD that you collected.")
        if c.collection_status != "COLLECTED":
            raise ValueError(f"COD for shipment #{c.shipment_id} is not available for deposit.")
    return rows


def _check_officer(employee_id, branch_id):
    emp = db.session.get(Employee, employee_id)
    if not emp or emp.is_deleted or not emp.user or emp.user.is_deleted:
        raise ValueError("Please choose an active Finance Officer of your branch.")
    in_branch = emp.primary_branch_id == branch_id or any(
        eb.branch_id == branch_id and not eb.is_deleted for eb in emp.employee_branches
    )
    if not in_branch or not emp.user.has_role("FINANCE_OFFICER") or emp.user.status == "DEACTIVE":
        raise ValueError("Please choose an active Finance Officer of your branch.")
    return emp


def _number(handover):
    handover.handover_number = f"HO-{datetime.utcnow().year}-{handover.id:06d}"


def _notify(user, subject, body, actor_user_id):
    if not user:
        return
    db.session.add(
        Notification(
            user_id=user.id,
            channel="IN_APP",
            recipient=user.email,
            subject=subject[:200],
            body=body,
            delivery_status="SENT",
            created_for_event_at=datetime.utcnow(),
            sent_at=datetime.utcnow(),
            created_by=actor_user_id,
        )
    )


class CodHandoverService:
    """Service managing online and cash COD handovers with Finance approval."""

    @staticmethod
    def submit_online(
        driver,
        ids,
        channel,
        reference_code,
        transferred_at,
        sender_note,
        pay_to_employee_id,
        receipt_file,
        actor_user_id,
    ):
        channel = (channel or "").strip().upper()
        if channel not in ALLOWED_CHANNELS:
            raise ValueError("Select a valid bank or wallet.")

        reference_code = (reference_code or "").strip()
        if not _REF_RE.match(reference_code):
            raise ValueError("Transaction ID must be 6-40 characters (letters, digits, -, _, / only).")

        now = datetime.utcnow()
        if not transferred_at or transferred_at > now + timedelta(minutes=5) or transferred_at < now - timedelta(days=7):
            raise ValueError("Transfer time must be within the last 7 days and not in the future.")

        branch_id = driver.employee.primary_branch_id
        officer = _check_officer(int(pay_to_employee_id), branch_id)
        blob, mime, ext = read_receipt(receipt_file)
        rows = _lock_collections(driver.id, ids)

        dup = CodHandover.query.filter_by(channel=channel, reference_code=reference_code, is_deleted=False).first()
        if dup:
            raise ValueError("This transaction ID has already been submitted.")

        total_paisa = sum(c.amount_paisa for c in rows)
        h = CodHandover(
            driver_id=driver.id,
            branch_id=branch_id,
            method="ONLINE",
            channel=channel,
            total_paisa=total_paisa,
            pay_to_employee_id=officer.id,
            reference_code=reference_code,
            transferred_at=transferred_at,
            sender_note=(sender_note or "").strip()[:120] or None,
            receipt_name=f"receipt{ext}",
            receipt_mime=mime,
            receipt_blob=blob,
            handover_status="PENDING_APPROVAL",
            created_by=actor_user_id,
        )
        db.session.add(h)
        db.session.flush()
        _number(h)

        for c in rows:
            db.session.add(
                CodHandoverItem(
                    handover_id=h.id,
                    cod_collection_id=c.id,
                    amount_paisa=c.amount_paisa,
                    created_by=actor_user_id,
                )
            )
            c.collection_status = "SUBMITTED"
            c.updated_at = datetime.utcnow()
            c.updated_by = actor_user_id

        log_audit(
            "COD_HANDOVER_SUBMITTED",
            "CodHandover",
            h.id,
            after={"total": total_paisa, "channel": channel, "ref": reference_code, "to": officer.id},
            user_id=actor_user_id,
            branch_id=branch_id,
        )
        _notify(
            officer.user,
            f"COD Deposit {h.handover_number} pending approval",
            f"{driver.employee.user.full_name} sent {paisa_to_pkr(total_paisa)} via {channel} (Ref: {reference_code}).",
            actor_user_id,
        )
        db.session.commit()
        return h

    @staticmethod
    def receive_cash(officer, driver_id, ids, counted_paisa, note, actor_user_id, is_super=False):
        """Finance officer enters cash received from a driver in person."""
        from app.models.dispatch import Driver

        driver = db.session.get(Driver, int(driver_id))
        if not driver or driver.is_deleted or not driver.employee:
            raise ValueError("Driver not found.")
        driver_branch_id = driver.employee.primary_branch_id
        if not is_super and driver_branch_id != officer.primary_branch_id:
            raise ValueError("Driver not found in your branch.")

        rows = _lock_collections(driver.id, ids)
        total = sum(c.amount_paisa for c in rows)
        if counted_paisa != total:
            diff = counted_paisa - total
            raise ValueError(
                f"Counted cash differs from the expected total by {abs(diff) / 100:,.2f} PKR "
                f"({'excess' if diff > 0 else 'shortage'}). Re-count, or select only what was handed over."
            )

        h = CodHandover(
            driver_id=driver.id,
            branch_id=driver_branch_id,
            method="CASH",
            total_paisa=total,
            received_amount_paisa=counted_paisa,
            pay_to_employee_id=officer.id,
            handover_status="APPROVED",
            decided_at=datetime.utcnow(),
            decided_by_employee_id=officer.id,
            decision_note=(note or "").strip()[:255] or None,
            created_by=actor_user_id,
        )
        db.session.add(h)
        db.session.flush()
        _number(h)

        for c in rows:
            db.session.add(
                CodHandoverItem(
                    handover_id=h.id,
                    cod_collection_id=c.id,
                    amount_paisa=c.amount_paisa,
                    created_by=actor_user_id,
                )
            )
            c.collection_status = "HANDED_OVER"
            c.updated_at = datetime.utcnow()
            c.updated_by = actor_user_id

        log_audit(
            "COD_CASH_RECEIVED",
            "CodHandover",
            h.id,
            after={"total": total, "driver": driver.id},
            user_id=actor_user_id,
            branch_id=driver_branch_id,
        )
        _notify(
            driver.employee.user,
            f"Cash deposit {h.handover_number} recorded",
            f"{paisa_to_pkr(total)} cash received by {officer.user.full_name}.",
            actor_user_id,
        )
        db.session.commit()
        return h

    @staticmethod
    def _decide_guard(handover_id, officer, is_super):
        h = CodHandover.query.filter_by(id=handover_id, is_deleted=False).with_for_update().first()
        if not h:
            raise ValueError("Handover not found.")
        if h.handover_status != "PENDING_APPROVAL":
            raise ValueError("This handover has already been processed.")
        if not is_super and (not officer or h.pay_to_employee_id != officer.id):
            raise PermissionError("This payment was addressed to another finance officer.")
        return h

    @staticmethod
    def approve(handover_id, officer, received_paisa, is_super, actor_user_id):
        h = CodHandoverService._decide_guard(handover_id, officer, is_super)
        if received_paisa != h.total_paisa:
            raise ValueError(
                "Received amount does not match. If the money is short or excess, reject it with a reason."
            )
        h.handover_status = "APPROVED"
        h.received_amount_paisa = received_paisa
        h.decided_at = datetime.utcnow()
        h.decided_by_employee_id = officer.id if officer else None
        for it in h.items:
            it.cod_collection.collection_status = "HANDED_OVER"
            it.cod_collection.updated_at = datetime.utcnow()
            it.cod_collection.updated_by = actor_user_id

        log_audit(
            "COD_HANDOVER_APPROVED",
            "CodHandover",
            h.id,
            after={"received": received_paisa},
            user_id=actor_user_id,
            branch_id=h.branch_id,
        )
        _notify(
            h.driver.employee.user if h.driver and h.driver.employee else None,
            f"Deposit {h.handover_number} approved",
            f"Your COD deposit {h.handover_number} ({paisa_to_pkr(received_paisa)}) was approved.",
            actor_user_id,
        )
        db.session.commit()
        return h

    @staticmethod
    def reject(handover_id, officer, reason, is_super, actor_user_id):
        reason = (reason or "").strip()
        if len(reason) < 5:
            raise ValueError("Please give a reason (at least 5 characters).")
        h = CodHandoverService._decide_guard(handover_id, officer, is_super)
        h.handover_status = "REJECTED"
        h.decision_note = reason[:255]
        h.decided_at = datetime.utcnow()
        h.decided_by_employee_id = officer.id if officer else None
        for it in h.items:
            it.cod_collection.collection_status = "COLLECTED"
            it.cod_collection.updated_at = datetime.utcnow()
            it.cod_collection.updated_by = actor_user_id

        log_audit(
            "COD_HANDOVER_REJECTED",
            "CodHandover",
            h.id,
            after={"reason": reason},
            user_id=actor_user_id,
            branch_id=h.branch_id,
        )
        _notify(
            h.driver.employee.user if h.driver and h.driver.employee else None,
            f"Deposit {h.handover_number} rejected",
            f"Deposit {h.handover_number} was rejected: {reason}",
            actor_user_id,
        )
        db.session.commit()
        return h

    @staticmethod
    def cancel(handover_id, driver, actor_user_id):
        h = (
            CodHandover.query.filter_by(id=handover_id, driver_id=driver.id, is_deleted=False)
            .with_for_update()
            .first()
        )
        if not h or h.handover_status != "PENDING_APPROVAL":
            raise ValueError("Only your pending payments can be cancelled.")
        h.handover_status = "CANCELLED"
        for it in h.items:
            it.cod_collection.collection_status = "COLLECTED"
            it.cod_collection.updated_at = datetime.utcnow()
            it.cod_collection.updated_by = actor_user_id

        log_audit(
            "COD_HANDOVER_CANCELLED",
            "CodHandover",
            h.id,
            user_id=actor_user_id,
            branch_id=h.branch_id,
        )
        db.session.commit()
        return h
