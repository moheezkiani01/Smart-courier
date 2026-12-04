import uuid
from datetime import datetime

def paisa_to_pkr(paisa: int) -> str:
    """Format integer paisa to Pakistani Rupee currency string."""
    if paisa is None:
        paisa = 0
    pkr = paisa / 100.0
    return f"Rs. {pkr:,.2f}"

def pkr_to_paisa(pkr_value) -> int:
    """Convert PKR amount (Decimal, float, or str) to integer paisa cleanly."""
    from decimal import Decimal, InvalidOperation

    if pkr_value is None or str(pkr_value).strip() == "":
        return 0
    try:
        dec = Decimal(str(pkr_value).strip())
        return int((dec * 100).to_integral_value())
    except (InvalidOperation, ValueError, TypeError):
        return 0

def format_datetime(dt: datetime, fmt: str = "%b %d, %Y %I:%M %p") -> str:
    """Format UTC datetime for template display."""
    if not dt:
        return "—"
    return dt.strftime(fmt)

def generate_tracking_number() -> str:
    """Generate unique courier tracking code e.g. SC-PK-202611-AB12."""
    now = datetime.utcnow()
    rand_suffix = uuid.uuid4().hex[:6].upper()
    return f"SC{now.strftime('%y%m')}{rand_suffix}"

def generate_invoice_number() -> str:
    """Generate unique invoice number e.g. INV-2026-ABC123."""
    now = datetime.utcnow()
    rand_suffix = uuid.uuid4().hex[:5].upper()
    return f"INV-{now.strftime('%Y%m')}-{rand_suffix}"

def generate_ticket_number() -> str:
    """Generate unique ticket reference e.g. TKT-2026-ABC123."""
    now = datetime.utcnow()
    rand_suffix = uuid.uuid4().hex[:5].upper()
    return f"TKT-{now.strftime('%Y%m')}-{rand_suffix}"

def generate_customer_code() -> str:
    """Generate unique customer code e.g. CUST-2026-AB12."""
    now = datetime.utcnow()
    rand_suffix = uuid.uuid4().hex[:4].upper()
    return f"CUST-{now.strftime('%y%m')}-{rand_suffix}"

def generate_employee_code() -> str:
    """Generate unique employee code e.g. EMP-2026-AB12."""
    now = datetime.utcnow()
    rand_suffix = uuid.uuid4().hex[:4].upper()
    return f"EMP-{now.strftime('%y%m')}-{rand_suffix}"


GENERIC_ROUTE_ERROR = "Something went wrong and nothing was saved. Please try again, or contact an administrator."


def flash_route_error(logger, action: str, exc: Exception) -> None:
    """Roll back, abort 403 on PermissionError, flash ValueError cleanly, and hide internal exceptions."""
    from flask import abort, flash
    from app.extensions import db

    db.session.rollback()
    if isinstance(exc, PermissionError):
        abort(403)
    if isinstance(exc, ValueError):
        flash(str(exc), "danger")
        return
    logger.exception("%s failed", action, exc_info=exc)
    flash(GENERIC_ROUTE_ERROR, "danger")
