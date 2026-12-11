import csv
import io
import json
import logging
from datetime import datetime
from decimal import Decimal, InvalidOperation
from flask import render_template, redirect, url_for, flash, request, abort, Response
from flask_login import login_required, current_user
from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload, selectinload
from app.extensions import db
from app.blueprints.finance import finance_bp
from app.security.rbac import roles_required
from app.security.scope import is_super, scope_by_branch, require_any_branch, require_branch, my_branch_ids
from app.models.catalog import Customer
from app.models.dispatch import Driver
from app.models.finance import Invoice, Payment, Refund, CodCollection, CodRemittance, Discount, CodHandover
from app.models.organization import Branch, Employee
from app.models.shipments import Shipment
from app.models.support import AppSetting
from app.forms.finance_forms import PaymentForm, CodRemittanceForm, RefundForm, CashReceiveForm
from app.services.audit_service import log_audit
from app.services.finance_service import FinanceService, REASON_LABELS, get_refund_auto_limit_paisa
from app.services.cod_handover_service import CodHandoverService
from app.utils.helpers import paisa_to_pkr, pkr_to_paisa, flash_route_error
from app.utils.pagination import paginate, paginate_list

log = logging.getLogger(__name__)
MAX_BULK = 200
REASON_LABEL_MAP = dict(REASON_LABELS)


def _acting_employee():
    emp = getattr(current_user, "employee", None)
    if not emp or emp.is_deleted:
        raise ValueError("Your account has no staff profile. Ask an administrator to run the profile fix.")
    return emp


def _visible_invoices_query():
    q = (
        Invoice.query.filter(Invoice.is_deleted == False)
        .join(Shipment, Invoice.shipment_id == Shipment.id)
        .join(Customer, Invoice.customer_id == Customer.id)
    )
    if current_user.has_role("CUSTOMER") and not is_super():
        cid = current_user.customer.id if current_user.customer else -1
        return q.filter(Invoice.customer_id == cid)
    return scope_by_branch(q, Shipment.origin_branch_id, Shipment.destination_branch_id)


def _invoice_load_options(items=False, shipment_details=False, payment_staff=False):
    """Eager loads for invoice pages, exports and printouts.

    The money properties on ``Invoice`` (``total_received_paisa``,
    ``total_refunded_paisa``, ``total_paid_paisa``, ``amount_due_paisa``)
    walk ``payments`` and then each payment's ``refunds`` in Python, and the
    templates/CSV also read ``customer`` and ``shipment`` per row. Lazy
    loading therefore costs roughly four extra queries per invoice (259
    statements for a 65-invoice list, 369 for a 60-invoice bulk print).
    ``joinedload`` folds the many-to-ones into the invoice query itself and
    ``selectinload`` fetches all payments, then all their refunds, in one
    ``IN`` query each, so the cost no longer grows with the row count. The
    properties themselves are untouched, so every total is computed exactly
    as before. Apply these to the query that loads the invoices, never to a
    ``count()``/aggregate query.
    """
    options = [
        joinedload(Invoice.customer),
        joinedload(Invoice.shipment),
        selectinload(Invoice.payments).selectinload(Payment.refunds),
    ]
    if items:
        options.append(selectinload(Invoice.items))
    if shipment_details:
        # Print/CSV: origin and destination branch city, service name.
        options += [
            joinedload(Invoice.shipment).joinedload(Shipment.origin_branch),
            joinedload(Invoice.shipment).joinedload(Shipment.destination_branch),
            joinedload(Invoice.shipment).joinedload(Shipment.service_type),
        ]
    if payment_staff:
        # Detail page names the cashier who took each payment.
        options.append(
            selectinload(Invoice.payments)
            .joinedload(Payment.received_by)
            .joinedload(Employee.user)
        )
    return options


def _commit_without_expiring():
    """Commit (the print audit entry) without expiring loaded invoices.

    SQLAlchemy expires every object in the session on commit by default, so
    the print views were eager-loading their invoices, committing the audit
    row, and then watching the template lazy-reload each invoice, customer,
    shipment, item list and payment list one query at a time (253 statements
    for a 60-invoice bulk print even with eager loading). Nothing is written
    after this commit in either print view, and the session is removed at
    the end of the request, so keeping the already-loaded state is safe.
    The flag is restored either way so no later code inherits it.
    """
    session = db.session()
    session.expire_on_commit = False
    try:
        session.commit()
    finally:
        session.expire_on_commit = True


def _apply_filters(q, args):
    term = (args.get("q") or "").strip()
    if term:
        like = f"%{term}%"
        q = q.filter(
            or_(
                Invoice.invoice_number.ilike(like),
                Customer.full_name.ilike(like),
                Shipment.tracking_number.ilike(like),
            )
        )
    status = (args.get("status") or "").strip().upper()
    if status == "OVERDUE":
        q = q.filter(Invoice.invoice_status == "ISSUED", Invoice.due_at < datetime.utcnow())
    elif status:
        q = q.filter(Invoice.invoice_status == status)
    for key, op in (("date_from", ">="), ("date_to", "<=")):
        raw = (args.get(key) or "").strip()
        if raw:
            try:
                d = datetime.strptime(raw, "%Y-%m-%d")
            except ValueError:
                continue
            if key == "date_to":
                d = d.replace(hour=23, minute=59, second=59)
            q = q.filter(Invoice.issued_at >= d if op == ">=" else Invoice.issued_at <= d)
    branch_id = args.get("branch_id", type=int)
    if branch_id and is_super():
        q = q.filter(or_(Shipment.origin_branch_id == branch_id, Shipment.destination_branch_id == branch_id))
    return q


def _invoice_money_totals(query):
    """Full-set invoice money for the list KPI strip, in ONE light query.

    The list itself is paginated, but the totals must always cover every
    filtered invoice. Summing the loaded page would shrink the strip on
    page 2, and a plain SQL SUM would lose the per-invoice
    ``max(0, ...)`` clamp in ``amount_due_paisa`` (an over-paid invoice
    must never offset another one's balance). So this reads only
    ``total_paisa`` plus three correlated scalar subqueries mirroring the
    ``Invoice`` money properties in app/models/finance.py exactly --
    SETTLED non-deleted payments; PROCESSED non-deleted refunds on those
    payments; the PAYMENT_REVERSAL subset of those refunds (same pattern
    as the dashboard's ``_invoice_money_rows``) -- and applies the clamp
    per invoice in Python. No ORM rows, payments or refunds are loaded.
    """
    received = (
        db.session.query(func.coalesce(func.sum(Payment.amount_paisa), 0))
        .filter(
            Payment.invoice_id == Invoice.id,
            Payment.payment_status == "SETTLED",
            Payment.is_deleted == False,
        )
        .correlate(Invoice)
        .scalar_subquery()
    )

    def _refunds(*extra):
        return (
            db.session.query(func.coalesce(func.sum(Refund.amount_paisa), 0))
            .join(Payment, Refund.payment_id == Payment.id)
            .filter(
                Payment.invoice_id == Invoice.id,
                Payment.payment_status == "SETTLED",
                Payment.is_deleted == False,
                Refund.refund_status == "PROCESSED",
                Refund.is_deleted == False,
                *extra,
            )
            .correlate(Invoice)
            .scalar_subquery()
        )

    rows = query.with_entities(
        Invoice.total_paisa,
        received,
        _refunds(),
        _refunds(Refund.reason_code == "PAYMENT_REVERSAL"),
    ).all()
    return {
        "count": len(rows),
        "total_paisa": sum(total for total, _r, _f, _v in rows),
        "received_paisa": sum(recv for _t, recv, _f, _v in rows),
        "refunded_paisa": sum(ref for _t, _r, ref, _v in rows),
        # Invoice.amount_due_paisa, clamped per invoice.
        "due_paisa": sum(
            max(0, total - (recv - reversed_)) for total, recv, _f, reversed_ in rows
        ),
    }


def _company():
    settings = {
        s.setting_key.lower(): s.value_json
        for s in AppSetting.query.filter_by(is_deleted=False).all()
    }

    def _val(key, default=""):
        raw = settings.get(key)
        if not raw:
            return default
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return str(parsed.get("name") or default)
            return str(parsed)
        except (ValueError, TypeError):
            return str(raw)

    return {
        "name": _val("company_name", "Smart Courier"),
        "address": _val("company_address", ""),
        "phone": _val("company_phone", "") or _val("support_phone", ""),
        "ntn": _val("company_ntn", ""),
        "footer": _val("invoice_footer", "Thank you for choosing Smart Courier."),
    }


@finance_bp.route("/invoices", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BRANCH_MANAGER", "CUSTOMER")
def invoices():
    filtered_q = _apply_filters(_visible_invoices_query(), request.args)
    # KPI strip over the FULL filtered set; only the rows paginate. The
    # shipment/customer joins are many-to-one, so the page count is one
    # row per invoice (no DISTINCT needed).
    summary = _invoice_money_totals(filtered_q)
    pg = paginate(
        filtered_q.options(*_invoice_load_options())
        .order_by(Invoice.issued_at.desc(), Invoice.id.desc())
    )
    invoice_list = pg.items
    branches = Branch.query.filter_by(is_deleted=False).order_by(Branch.name).all() if is_super() else []
    return render_template(
        "finance/invoices.html",
        invoices=invoice_list,
        pagination=pg,
        summary=summary,
        branches=branches,
        q=(request.args.get("q") or "").strip(),
        current_status=(request.args.get("status") or "").strip().upper(),
        date_from=(request.args.get("date_from") or "").strip(),
        date_to=(request.args.get("date_to") or "").strip(),
        branch_id=request.args.get("branch_id", type=int),
    )


@finance_bp.route("/invoices/<int:invoice_id>", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BRANCH_MANAGER", "CUSTOMER")
def invoice_detail(invoice_id):
    Invoice.query.filter_by(id=invoice_id, is_deleted=False).first_or_404()
    invoice = (
        _visible_invoices_query()
        .options(*_invoice_load_options(items=True, shipment_details=True, payment_staff=True))
        .filter(Invoice.id == invoice_id)
        .first()
    )
    if not invoice:
        abort(403)

    payment_form = PaymentForm()
    payment_form.amount_pkr.data = (Decimal(invoice.amount_due_paisa) / Decimal(100)).quantize(Decimal("0.01"))
    refund_form = RefundForm()
    preselect_reason = (request.args.get("refund_reason") or "").strip().upper()
    if preselect_reason in REASON_LABEL_MAP:
        refund_form.reason_code.data = preselect_reason

    auto_limit_paisa = get_refund_auto_limit_paisa()
    return render_template(
        "finance/invoice_detail.html",
        invoice=invoice,
        payment_form=payment_form,
        refund_form=refund_form,
        auto_limit_paisa=auto_limit_paisa,
        reason_labels=REASON_LABELS,
        preselect_reason=preselect_reason,
    )


@finance_bp.route("/invoices/<int:invoice_id>/print", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BRANCH_MANAGER", "CUSTOMER")
def invoice_print(invoice_id):
    Invoice.query.filter_by(id=invoice_id, is_deleted=False).first_or_404()
    inv = (
        _visible_invoices_query()
        .options(*_invoice_load_options(items=True, shipment_details=True))
        .filter(Invoice.id == invoice_id)
        .first()
    )
    if not inv:
        abort(403)
    log_audit("INVOICE_PRINTED", "Invoice", inv.id, user_id=current_user.id)
    _commit_without_expiring()
    return render_template(
        "finance/invoice_print.html",
        invoices=[inv],
        company=_company(),
        now_str=datetime.utcnow().strftime("%d %b %Y %H:%M"),
    )


@finance_bp.route("/invoices/print", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER")
def invoices_print_bulk():
    q = _visible_invoices_query()
    if request.form.get("all_filtered") == "1":
        q = _apply_filters(q, request.form)
    else:
        try:
            ids = [int(i) for i in request.form.getlist("invoice_ids")]
        except ValueError:
            abort(400)
        if not ids:
            flash("Tick at least one invoice to print.", "warning")
            return redirect(url_for("finance.invoices"))
        q = q.filter(Invoice.id.in_(ids))

    total = q.count()
    if total == 0:
        flash("No invoices match.", "warning")
        return redirect(url_for("finance.invoices"))
    if total > MAX_BULK:
        flash(f"{total} invoices match. Narrow the date range to {MAX_BULK} or fewer, then print again.", "warning")
        redirect_params = {
            k: v
            for k, v in request.form.to_dict(flat=True).items()
            if k in ("q", "status", "date_from", "date_to", "branch_id") and v
        }
        return redirect(url_for("finance.invoices", **redirect_params))

    invs = (
        q.options(*_invoice_load_options(items=True, shipment_details=True))
        .order_by(Invoice.issued_at, Invoice.id)
        .all()
    )
    log_audit("INVOICES_PRINTED_BULK", "Invoice", invs[0].id if invs else 0, after={"count": len(invs)}, user_id=current_user.id)
    _commit_without_expiring()
    return render_template(
        "finance/invoice_print.html",
        invoices=invs,
        company=_company(),
        now_str=datetime.utcnow().strftime("%d %b %Y %H:%M"),
    )


@finance_bp.route("/invoices/export.csv", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER")
def invoices_export():
    invs = (
        _apply_filters(_visible_invoices_query(), request.args)
        .options(*_invoice_load_options(shipment_details=True))
        .order_by(Invoice.issued_at)
        .all()
    )

    def safe(v):
        s = "" if v is None else str(v)
        return "'" + s if s[:1] in ("=", "+", "-", "@") else s

    def pkr(p):
        return f"{(p or 0) / 100:.2f}"

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "Invoice No", "Issued", "Due date", "Customer", "Tracking", "From", "To",
        "Subtotal", "Discount", "Tax", "Total", "Received", "Refunded",
        "Net received", "Balance due", "Status",
    ])
    for i in invs:
        s = i.shipment
        w.writerow([
            safe(i.invoice_number),
            i.issued_at.strftime("%Y-%m-%d"),
            i.due_at.strftime("%Y-%m-%d"),
            safe(i.customer.full_name),
            safe(s.tracking_number),
            safe(s.origin_branch.city if s.origin_branch else ""),
            safe(s.destination_branch.city if s.destination_branch else ""),
            pkr(i.subtotal_paisa),
            pkr(i.discount_paisa),
            pkr(i.tax_paisa),
            pkr(i.total_paisa),
            pkr(i.total_received_paisa),
            pkr(i.total_refunded_paisa),
            pkr(i.total_paid_paisa),
            pkr(i.amount_due_paisa),
            i.invoice_status,
        ])
    log_audit("INVOICES_EXPORTED", "Invoice", invs[0].id if invs else 0, after={"count": len(invs)}, user_id=current_user.id)
    db.session.commit()
    return Response(
        "\ufeff" + buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=invoices_{datetime.utcnow():%Y-%m-%d}.csv"},
    )


@finance_bp.route("/customers/<int:customer_id>/statement", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "CUSTOMER")
def customer_statement(customer_id):
    # Deliberately NOT paginated: an A4 print/PDF statement whose closing
    # summary must sit under every invoice in the period.
    customer = Customer.query.filter_by(id=customer_id, is_deleted=False).first_or_404()
    if current_user.has_role("CUSTOMER") and not is_super():
        if not (current_user.customer and current_user.customer.id == customer.id):
            abort(403)
    # request.args itself, not a plain dict: _apply_filters reads
    # args.get("branch_id", type=int), which a dict rejects (the statement
    # crashed with TypeError on every request before this).
    invs = (
        _apply_filters(_visible_invoices_query().filter(Invoice.customer_id == customer.id), request.args)
        .options(*_invoice_load_options())
        .order_by(Invoice.issued_at.asc())
        .all()
    )
    totals = {
        "billed": sum(i.total_paisa for i in invs),
        "received": sum(i.total_received_paisa for i in invs),
        "refunded": sum(i.total_refunded_paisa for i in invs),
        "closing_due": sum(i.amount_due_paisa for i in invs),
    }
    return render_template(
        "finance/customer_statement.html",
        customer=customer,
        invoices=invs,
        totals=totals,
        date_from=(request.args.get("date_from") or "").strip(),
        date_to=(request.args.get("date_to") or "").strip(),
        company=_company(),
        now_str=datetime.utcnow().strftime("%d %b %Y %H:%M"),
    )


@finance_bp.route("/payments", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BOOKING_AGENT")
def record_payment():
    try:
        invoice_id = int(request.form.get("invoice_id", 0))
    except (ValueError, TypeError):
        flash("Invalid invoice parameter.", "danger")
        return redirect(url_for("finance.invoices"))

    raw_pkr = request.form.get("amount_pkr")
    if raw_pkr is not None and str(raw_pkr).strip() != "":
        amount_paisa = pkr_to_paisa(raw_pkr)
    else:
        try:
            amount_paisa = int(request.form.get("amount_paisa", 0))
        except (ValueError, TypeError):
            amount_paisa = 0

    if not invoice_id or amount_paisa <= 0:
        flash("Valid invoice and positive payment amount are required.", "danger")
        return redirect(url_for("finance.invoice_detail", invoice_id=invoice_id) if invoice_id else url_for("finance.invoices"))

    inv = Invoice.query.filter_by(id=invoice_id, is_deleted=False).first()
    if inv and inv.shipment:
        require_any_branch(inv.shipment.origin_branch_id, inv.shipment.destination_branch_id)

    method = request.form.get("method")
    reference = request.form.get("reference_code", "").strip() or None

    try:
        emp = _acting_employee()
        payment = FinanceService.record_payment(
            invoice_id=invoice_id,
            amount_paisa=amount_paisa,
            method=method,
            reference_code=reference,
            employee_id=emp.id,
            actor_user_id=current_user.id,
        )
        flash(f"Payment of {paisa_to_pkr(payment.amount_paisa)} recorded successfully.", "success")
    except Exception as e:
        flash_route_error(log, "record payment", e)

    return redirect(url_for("finance.invoice_detail", invoice_id=invoice_id))


def _visible_refunds_query():
    q = (
        Refund.query.filter(Refund.is_deleted == False)
        .join(Payment, Refund.payment_id == Payment.id)
        .join(Invoice, Payment.invoice_id == Invoice.id)
        .join(Shipment, Invoice.shipment_id == Shipment.id)
    )
    return scope_by_branch(q, Shipment.origin_branch_id, Shipment.destination_branch_id)


@finance_bp.route("/refunds", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BRANCH_MANAGER")
def refunds():
    tab = (request.args.get("tab") or "pending").strip().lower()
    if tab not in ("pending", "processed", "rejected", "all"):
        tab = "pending"

    base_q = _visible_refunds_query()
    counts = {
        "pending": base_q.filter(Refund.refund_status == "PENDING").count(),
        "processed": base_q.filter(Refund.refund_status == "PROCESSED").count(),
        "rejected": base_q.filter(Refund.refund_status == "REJECTED").count(),
        "all": base_q.count(),
    }

    if tab == "pending":
        q = base_q.filter(Refund.refund_status == "PENDING")
    elif tab == "processed":
        q = base_q.filter(Refund.refund_status == "PROCESSED")
    elif tab == "rejected":
        q = base_q.filter(Refund.refund_status == "REJECTED")
    else:
        q = base_q

    # Tab badges above are full-set counts; only the active tab paginates.
    # Payment/invoice/shipment joins are many-to-one: one row per refund.
    pg = paginate(q.order_by(Refund.requested_at.desc(), Refund.id.desc()))
    return render_template(
        "finance/refunds.html",
        refunds=pg.items,
        pagination=pg,
        tab=tab,
        counts=counts,
        reason_labels=REASON_LABEL_MAP,
        auto_limit_paisa=get_refund_auto_limit_paisa(),
    )


@finance_bp.route("/refunds", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER")
def process_refund():
    try:
        payment_id = int(request.form.get("payment_id", 0))
        invoice_id = int(request.form.get("invoice_id", 0))
    except (ValueError, TypeError):
        flash("Invalid refund request parameters.", "danger")
        return redirect(url_for("finance.invoices"))

    payment_obj = Payment.query.filter_by(id=payment_id, is_deleted=False).first()
    if payment_obj and payment_obj.invoice and payment_obj.invoice.shipment:
        if not is_super():
            require_any_branch(
                payment_obj.invoice.shipment.origin_branch_id,
                payment_obj.invoice.shipment.destination_branch_id,
            )

    amount_paisa = pkr_to_paisa(request.form.get("amount_pkr"))
    reason_code = (request.form.get("reason_code") or "").strip().upper()
    reason = request.form.get("reason", "").strip()
    method = (request.form.get("method") or "").strip().upper()
    reference_code = (request.form.get("reference_code") or "").strip() or None

    try:
        requester = _acting_employee()
        refund = FinanceService.request_refund(
            payment_id=payment_id,
            amount_paisa=amount_paisa,
            reason_code=reason_code,
            reason=reason,
            method=method,
            reference_code=reference_code,
            requester=requester,
            actor_user_id=current_user.id,
            is_super=is_super(),
        )
        if refund.refund_status == "PROCESSED":
            flash(f"Refund of {paisa_to_pkr(refund.amount_paisa)} processed successfully.", "success")
        else:
            flash("Refund submitted for manager approval.", "info")
    except Exception as e:
        flash_route_error(log, "refund request", e)

    return redirect(url_for("finance.invoice_detail", invoice_id=invoice_id) if invoice_id else url_for("finance.refunds"))


@finance_bp.route("/refunds/<int:refund_id>/approve", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def approve_refund(refund_id):
    refund = _visible_refunds_query().filter(Refund.id == refund_id).first_or_404()
    if not is_super():
        require_any_branch(
            refund.payment.invoice.shipment.origin_branch_id,
            refund.payment.invoice.shipment.destination_branch_id,
        )
    note = request.form.get("decision_note", "")
    try:
        approver = _acting_employee()
        FinanceService.decide_refund(
            refund_id=refund.id,
            approver=approver,
            approve=True,
            note=note,
            actor_user_id=current_user.id,
            is_super=is_super(),
        )
        flash(f"Refund #{refund.id} approved and processed.", "success")
    except Exception as e:
        flash_route_error(log, "approve refund", e)
    return redirect(url_for("finance.refunds", tab="pending"))


@finance_bp.route("/refunds/<int:refund_id>/reject", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def reject_refund(refund_id):
    refund = _visible_refunds_query().filter(Refund.id == refund_id).first_or_404()
    if not is_super():
        require_any_branch(
            refund.payment.invoice.shipment.origin_branch_id,
            refund.payment.invoice.shipment.destination_branch_id,
        )
    note = request.form.get("decision_note", "")
    try:
        approver = _acting_employee()
        FinanceService.decide_refund(
            refund_id=refund.id,
            approver=approver,
            approve=False,
            note=note,
            actor_user_id=current_user.id,
            is_super=is_super(),
        )
        flash(f"Refund #{refund.id} rejected.", "warning")
    except Exception as e:
        flash_route_error(log, "reject refund", e)
    return redirect(url_for("finance.refunds", tab="pending"))


@finance_bp.route("/refunds/<int:refund_id>/voucher", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BRANCH_MANAGER")
def refund_voucher(refund_id):
    refund = _visible_refunds_query().filter(Refund.id == refund_id).first_or_404()
    return render_template(
        "finance/refund_voucher.html",
        refund=refund,
        reason_labels=REASON_LABEL_MAP,
        company=_company(),
        now_str=datetime.utcnow().strftime("%d %b %Y %H:%M"),
    )


@finance_bp.route("/cod", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER")
def cod_summary():
    base_q = scope_by_branch(
        CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id).filter(CodCollection.is_deleted == False),
        Shipment.origin_branch_id,
        Shipment.destination_branch_id,
    )
    # The three cash cards used to sum the loaded rows in the template;
    # with pagination they must come from the full scoped set instead --
    # one GROUP BY over the same query (shipment join is many-to-one, so
    # no collection is counted twice).
    cod_totals = {"COLLECTED": 0, "HANDED_OVER": 0, "REMITTED": 0}
    for status, amount in base_q.with_entities(
        CodCollection.collection_status,
        func.coalesce(func.sum(CodCollection.amount_paisa), 0),
    ).group_by(CodCollection.collection_status).all():
        if status in cod_totals:
            cod_totals[status] = amount or 0
    pg = paginate(
        base_q.order_by(CodCollection.collected_at.desc(), CodCollection.id.desc())
    )
    remit_form = CodRemittanceForm()
    return render_template(
        "finance/cod_summary.html",
        collections=pg.items,
        pagination=pg,
        cod_totals=cod_totals,
        remit_form=remit_form,
    )


@finance_bp.route("/cod/remit", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER")
def remit_cod():
    try:
        collection_id = int(request.form.get("collection_id", 0))
        amount_paisa = int(request.form.get("amount_paisa", 0))
    except (ValueError, TypeError):
        flash("Invalid COD remittance parameters.", "danger")
        return redirect(url_for("finance.cod_summary"))

    coll = CodCollection.query.filter_by(id=collection_id, is_deleted=False).first()
    if coll and coll.shipment:
        require_any_branch(coll.shipment.origin_branch_id, coll.shipment.destination_branch_id)

    reference = request.form.get("reference_code", "").strip() or None
    emp_id = current_user.employee.id if hasattr(current_user, "employee") and current_user.employee else None
    try:
        FinanceService.remit_cod(
            collection_id=collection_id,
            amount_paisa=amount_paisa,
            reference_code=reference,
            employee_id=emp_id,
            actor_user_id=current_user.id,
        )
        flash("COD funds remitted to merchant account.", "success")
    except Exception as e:
        flash_route_error(log, "remit COD", e)

    return redirect(url_for("finance.cod_summary"))


def _can_view_handover(h):
    if is_super():
        return True
    if current_user.has_role("FINANCE_OFFICER") or current_user.has_role("BRANCH_MANAGER"):
        ids = my_branch_ids()
        return ids is None or h.branch_id in ids
    if current_user.has_role("DRIVER") and hasattr(current_user, "employee") and current_user.employee:
        drv = current_user.employee.driver_profile
        return bool(drv and h.driver_id == drv.id)
    return False


def _parse_pkr_to_paisa(raw_val):
    if raw_val is None or str(raw_val).strip() == "":
        raise ValueError("Enter a valid PKR amount.")
    try:
        dec = Decimal(str(raw_val).strip())
    except InvalidOperation:
        raise ValueError("Enter a valid numeric PKR amount.")
    if dec <= 0:
        raise ValueError("Amount must be greater than zero.")
    return int((dec * 100).to_integral_value())


@finance_bp.route("/handovers", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BRANCH_MANAGER")
def handovers():
    tab = request.args.get("tab", "pending").strip().lower()
    if tab not in ("pending", "approved", "rejected", "all"):
        tab = "pending"
    show_scope = request.args.get("scope", "mine").strip().lower()

    base_q = scope_by_branch(CodHandover.query.filter_by(is_deleted=False), CodHandover.branch_id)
    emp = getattr(current_user, "employee", None)

    pending_q = base_q.filter(CodHandover.handover_status == "PENDING_APPROVAL")
    if current_user.has_role("FINANCE_OFFICER") and not is_super() and emp and show_scope != "branch":
        pending_q = pending_q.filter(CodHandover.pay_to_employee_id == emp.id)

    counts = {
        "pending": pending_q.count(),
        "approved": base_q.filter(CodHandover.handover_status == "APPROVED").count(),
        "rejected": base_q.filter(CodHandover.handover_status == "REJECTED").count(),
        "all": base_q.count(),
    }

    if tab == "pending":
        q = pending_q
    elif tab == "approved":
        q = base_q.filter(CodHandover.handover_status == "APPROVED")
    elif tab == "rejected":
        q = base_q.filter(CodHandover.handover_status == "REJECTED")
    else:
        q = base_q

    # Tab badges above are full-set counts; only the active tab paginates.
    pg = paginate(q.order_by(CodHandover.submitted_at.desc(), CodHandover.id.desc()))
    now = datetime.utcnow()
    return render_template(
        "finance/handovers.html",
        handovers=pg.items,
        pagination=pg,
        tab=tab,
        counts=counts,
        show_scope=show_scope,
        now=now,
    )


@finance_bp.route("/handovers/<int:handover_id>", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BRANCH_MANAGER")
def handover_detail(handover_id):
    h = CodHandover.query.filter_by(id=handover_id, is_deleted=False).first_or_404()
    require_branch(h.branch_id)
    return render_template("finance/handover_detail.html", handover=h)


@finance_bp.route("/handovers/<int:handover_id>/approve", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER")
def approve_handover(handover_id):
    h = CodHandover.query.filter_by(id=handover_id, is_deleted=False).first_or_404()
    require_branch(h.branch_id)
    officer = getattr(current_user, "employee", None)
    if not officer and is_super():
        officer = h.pay_to or Employee.query.filter_by(is_deleted=False).first()
    try:
        received_paisa = _parse_pkr_to_paisa(request.form.get("received_amount"))
        CodHandoverService.approve(
            handover_id=h.id,
            officer=officer,
            received_paisa=received_paisa,
            is_super=is_super(),
            actor_user_id=current_user.id,
        )
        flash(f"Deposit {h.handover_number} approved and collections marked HANDED OVER.", "success")
    except Exception as e:
        flash_route_error(log, "approve COD deposit", e)
    return redirect(url_for("finance.handover_detail", handover_id=h.id))


@finance_bp.route("/handovers/<int:handover_id>/reject", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER")
def reject_handover(handover_id):
    h = CodHandover.query.filter_by(id=handover_id, is_deleted=False).first_or_404()
    require_branch(h.branch_id)
    officer = getattr(current_user, "employee", None)
    if not officer and is_super():
        officer = h.pay_to or Employee.query.filter_by(is_deleted=False).first()
    reason = request.form.get("reason", "")
    try:
        CodHandoverService.reject(
            handover_id=h.id,
            officer=officer,
            reason=reason,
            is_super=is_super(),
            actor_user_id=current_user.id,
        )
        flash(f"Deposit {h.handover_number} rejected and collections returned to driver.", "warning")
    except Exception as e:
        flash_route_error(log, "reject COD deposit", e)
    return redirect(url_for("finance.handover_detail", handover_id=h.id))


@finance_bp.route("/handovers/<int:handover_id>/receipt", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BRANCH_MANAGER", "DRIVER")
def handover_receipt(handover_id):
    h = CodHandover.query.filter_by(id=handover_id, is_deleted=False).first_or_404()
    if not _can_view_handover(h):
        abort(403)
    if not h.receipt_blob:
        abort(404)
    return Response(
        h.receipt_blob,
        mimetype=h.receipt_mime or "application/octet-stream",
        headers={"Content-Disposition": f'inline; filename="{h.receipt_name or "receipt"}"'},
    )


@finance_bp.route("/handovers/<int:handover_id>/slip", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BRANCH_MANAGER", "DRIVER")
def handover_slip(handover_id):
    h = CodHandover.query.filter_by(id=handover_id, is_deleted=False).first_or_404()
    if not _can_view_handover(h):
        abort(403)
    return render_template("finance/handover_slip.html", handover=h)


@finance_bp.route("/cash/receive", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER")
def receive_cash():
    # Deliberately NOT paginated: a transactional checklist -- every held
    # collection is pre-ticked, the expected total is summed from the
    # ticked rows in the browser, and the counted cash must match the
    # selection. Hiding rows behind pages would silently drop them from
    # the handover.
    officer = getattr(current_user, "employee", None)
    if not officer and not is_super():
        abort(403)
    if not officer and is_super():
        officer = Employee.query.filter_by(is_deleted=False).first()

    drivers_q = scope_by_branch(
        Driver.query.join(Employee, Driver.employee_id == Employee.id).filter(Driver.is_deleted == False),
        Employee.primary_branch_id,
    )
    branch_drivers = drivers_q.all()

    driver_choices = []
    for d in branch_drivers:
        held_paisa = sum(
            c.amount_paisa
            for c in CodCollection.query.filter_by(
                collected_by_driver_id=d.id, collection_status="COLLECTED", is_deleted=False
            ).all()
        )
        name = d.employee.user.full_name if d.employee and d.employee.user else f"Driver #{d.id}"
        driver_choices.append((d.id, f"{name} · cash in hand: {paisa_to_pkr(held_paisa)}"))

    form = CashReceiveForm()
    form.driver_id.choices = driver_choices

    selected_driver_id = request.args.get("driver_id", type=int) or (form.driver_id.data if request.method == "POST" else None)
    if not selected_driver_id and driver_choices:
        selected_driver_id = driver_choices[0][0]
    if request.method == "GET" and selected_driver_id:
        form.driver_id.data = selected_driver_id

    collections = []
    if selected_driver_id:
        collections = (
            CodCollection.query.filter_by(
                collected_by_driver_id=selected_driver_id, collection_status="COLLECTED", is_deleted=False
            )
            .order_by(CodCollection.collected_at.asc())
            .all()
        )

    if request.method == "POST" and form.validate_on_submit():
        raw_ids = request.form.getlist("collection_ids")
        try:
            ids = [int(x) for x in raw_ids]
            counted_paisa = int((form.counted_pkr.data * 100).to_integral_value())
            handover = CodHandoverService.receive_cash(
                officer=officer,
                driver_id=form.driver_id.data,
                ids=ids,
                counted_paisa=counted_paisa,
                note=form.note.data,
                actor_user_id=current_user.id,
                is_super=is_super(),
            )
            flash(f"Cash receipt {handover.handover_number} recorded ({paisa_to_pkr(handover.total_paisa)}).", "success")
            return redirect(url_for("finance.handover_slip", handover_id=handover.id))
        except Exception as e:
            flash_route_error(log, "receive COD cash", e)
            collections = (
                CodCollection.query.filter_by(
                    collected_by_driver_id=form.driver_id.data, collection_status="COLLECTED", is_deleted=False
                )
                .order_by(CodCollection.collected_at.asc())
                .all()
            )

    return render_template(
        "finance/receive_cash.html",
        form=form,
        collections=collections,
        selected_driver_id=selected_driver_id,
    )


@finance_bp.route("/cod/reconciliation", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER")
def cod_reconciliation():
    from datetime import date, timedelta
    date_str = request.args.get("date", "").strip()
    try:
        target_date = date.fromisoformat(date_str) if date_str else date.today()
    except ValueError:
        target_date = date.today()

    day_start = datetime.combine(target_date, datetime.min.time())
    day_end = day_start + timedelta(days=1)

    branch_drivers = scope_by_branch(
        Driver.query.join(Employee, Driver.employee_id == Employee.id).filter(Driver.is_deleted == False),
        Employee.primary_branch_id,
    ).order_by(Driver.id).all()  # was unordered; pagination needs a stable order

    rows = []
    for drv in branch_drivers:
        collected = sum(
            c.amount_paisa
            for c in CodCollection.query.filter(
                CodCollection.collected_by_driver_id == drv.id,
                CodCollection.is_deleted == False,
                CodCollection.collected_at >= day_start,
                CodCollection.collected_at < day_end,
            ).all()
        )
        submitted = sum(
            h.total_paisa
            for h in CodHandover.query.filter(
                CodHandover.driver_id == drv.id,
                CodHandover.is_deleted == False,
                CodHandover.submitted_at >= day_start,
                CodHandover.submitted_at < day_end,
                CodHandover.handover_status != "CANCELLED",
            ).all()
        )
        approved = sum(
            (h.received_amount_paisa or h.total_paisa)
            for h in CodHandover.query.filter(
                CodHandover.driver_id == drv.id,
                CodHandover.is_deleted == False,
                CodHandover.handover_status == "APPROVED",
                CodHandover.decided_at >= day_start,
                CodHandover.decided_at < day_end,
            ).all()
        )
        outstanding = sum(
            c.amount_paisa
            for c in CodCollection.query.filter_by(
                collected_by_driver_id=drv.id, collection_status="COLLECTED", is_deleted=False
            ).all()
        )
        rows.append(
            {
                "driver": drv,
                "collected_paisa": collected,
                "deposited_paisa": submitted,
                "approved_paisa": approved,
                "outstanding_paisa": outstanding,
            }
        )
    # One derived row per driver, no page totals to keep whole: the rows
    # are built for the day as before and only the rendering paginates.
    pg = paginate_list(rows)
    return render_template(
        "finance/cod_reconciliation.html", rows=pg.items, pagination=pg, target_date=target_date
    )


@finance_bp.route("/invoices/aging", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BRANCH_MANAGER")
def invoice_aging():
    now = datetime.utcnow()
    q = scope_by_branch(
        Invoice.query.join(Shipment, Invoice.shipment_id == Shipment.id).filter(
            Invoice.is_deleted == False, Invoice.invoice_status == "ISSUED"
        ),
        Shipment.origin_branch_id,
        Shipment.destination_branch_id,
    )
    open_invs = q.options(*_invoice_load_options()).order_by(Invoice.due_at.asc(), Invoice.id.asc()).all()
    buckets = {"0_7": [], "8_30": [], "30_plus": [], "current": []}
    totals = {"0_7": 0, "8_30": 0, "30_plus": 0, "current": 0}
    for inv in open_invs:
        due = inv.amount_due_paisa
        if due <= 0:
            continue
        days_over = (now - inv.due_at).days if inv.due_at else 0
        if days_over <= 0:
            buckets["current"].append((inv, 0))
            totals["current"] += due
        elif days_over <= 7:
            buckets["0_7"].append((inv, days_over))
            totals["0_7"] += due
        elif days_over <= 30:
            buckets["8_30"].append((inv, days_over))
            totals["8_30"] += due
        else:
            buckets["30_plus"].append((inv, days_over))
            totals["30_plus"] += due
    # Buckets are derived (balance due > 0, days overdue), so the full
    # set is built as before: KPI totals and counts stay whole, and each
    # of the four simultaneous bucket tables paginates on its own param.
    counts = {key: len(items) for key, items in buckets.items()}
    paginations = {
        key: paginate_list(items, param=f"aging_{key}_page")
        for key, items in buckets.items()
    }
    return render_template(
        "finance/invoice_aging.html",
        buckets={key: pg.items for key, pg in paginations.items()},
        paginations=paginations,
        counts=counts,
        totals=totals,
    )
