from datetime import datetime
from decimal import Decimal, InvalidOperation
from flask import render_template, redirect, url_for, flash, request, abort, Response
from flask_login import login_required, current_user
from app.extensions import db
from app.blueprints.finance import finance_bp
from app.security.rbac import roles_required
from app.security.scope import is_super, scope_by_branch, require_any_branch, require_branch, my_branch_ids
from app.models.dispatch import Driver
from app.models.finance import Invoice, Payment, Refund, CodCollection, CodRemittance, Discount, CodHandover
from app.models.organization import Employee
from app.models.shipments import Shipment
from app.forms.finance_forms import PaymentForm, CodRemittanceForm, RefundForm, CashReceiveForm
from app.services.finance_service import FinanceService
from app.services.cod_handover_service import CodHandoverService
from app.utils.helpers import paisa_to_pkr


@finance_bp.route("/invoices", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BRANCH_MANAGER", "CUSTOMER")
def invoices():
    q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    query = Invoice.query.filter_by(is_deleted=False)

    if current_user.has_role("CUSTOMER") and not is_super():
        if hasattr(current_user, "customer") and current_user.customer:
            query = query.filter_by(customer_id=current_user.customer.id)
        else:
            query = query.filter(Invoice.id == -1)
    elif not is_super():
        query = scope_by_branch(
            query.join(Shipment, Invoice.shipment_id == Shipment.id),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        )

    if q:
        query = query.filter(Invoice.invoice_number.contains(q))
    if status_filter:
        query = query.filter(Invoice.invoice_status == status_filter)

    invoice_list = query.order_by(Invoice.issued_at.desc()).all()
    return render_template("finance/invoices.html", invoices=invoice_list, q=q, current_status=status_filter)


@finance_bp.route("/invoices/<int:invoice_id>", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BRANCH_MANAGER", "CUSTOMER")
def invoice_detail(invoice_id):
    invoice = Invoice.query.filter_by(id=invoice_id, is_deleted=False).first_or_404()

    if current_user.has_role("CUSTOMER") and not is_super():
        if not (current_user.customer and current_user.customer.id == invoice.customer_id):
            abort(403)
    elif invoice.shipment:
        require_any_branch(invoice.shipment.origin_branch_id, invoice.shipment.destination_branch_id)

    payment_form = PaymentForm()
    payment_form.amount_paisa.data = invoice.amount_due_paisa
    refund_form = RefundForm()

    return render_template("finance/invoice_detail.html", invoice=invoice, payment_form=payment_form, refund_form=refund_form)


@finance_bp.route("/payments", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER", "BOOKING_AGENT")
def record_payment():
    try:
        invoice_id = int(request.form.get("invoice_id", 0))
        amount_paisa = int(request.form.get("amount_paisa", 0))
    except (ValueError, TypeError):
        flash("Invalid invoice or payment parameters.", "danger")
        return redirect(url_for("finance.invoices"))

    if not invoice_id or amount_paisa <= 0:
        flash("Valid invoice and positive payment amount are required.", "danger")
        return redirect(url_for("finance.invoice_detail", invoice_id=invoice_id) if invoice_id else url_for("finance.invoices"))

    inv = Invoice.query.filter_by(id=invoice_id, is_deleted=False).first()
    if inv and inv.shipment:
        require_any_branch(inv.shipment.origin_branch_id, inv.shipment.destination_branch_id)

    method = request.form.get("method")
    reference = request.form.get("reference_code", "").strip() or None

    emp_id = current_user.employee.id if hasattr(current_user, "employee") and current_user.employee else None
    try:
        payment = FinanceService.record_payment(
            invoice_id=invoice_id,
            amount_paisa=amount_paisa,
            method=method,
            reference_code=reference,
            employee_id=emp_id,
            actor_user_id=current_user.id,
        )
        flash(f"Payment of {payment.amount_paisa // 100} PKR recorded successfully.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Payment Error: {str(e)}", "danger")

    return redirect(url_for("finance.invoice_detail", invoice_id=invoice_id))


@finance_bp.route("/refunds", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER")
def process_refund():
    try:
        payment_id = int(request.form.get("payment_id", 0))
        invoice_id = int(request.form.get("invoice_id", 0))
        amount_paisa = int(request.form.get("amount_paisa", 0))
    except (ValueError, TypeError):
        flash("Invalid refund request parameters.", "danger")
        return redirect(url_for("finance.invoices"))

    reason = request.form.get("reason", "").strip()
    emp_id = current_user.employee.id if hasattr(current_user, "employee") and current_user.employee else None
    try:
        FinanceService.process_refund(
            payment_id=payment_id,
            amount_paisa=amount_paisa,
            reason=reason,
            authorized_by_employee_id=emp_id,
            actor_user_id=current_user.id,
        )
        flash("Refund processed and credited.", "info")
    except Exception as e:
        db.session.rollback()
        flash(f"Refund Error: {str(e)}", "danger")

    return redirect(url_for("finance.invoice_detail", invoice_id=invoice_id) if invoice_id else url_for("finance.invoices"))


@finance_bp.route("/cod", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "FINANCE_OFFICER")
def cod_summary():
    collections = scope_by_branch(
        CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id).filter(CodCollection.is_deleted == False),
        Shipment.origin_branch_id,
        Shipment.destination_branch_id,
    ).order_by(CodCollection.collected_at.desc()).all()
    remit_form = CodRemittanceForm()
    return render_template("finance/cod_summary.html", collections=collections, remit_form=remit_form)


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
        db.session.rollback()
        flash(f"COD Remittance Error: {str(e)}", "danger")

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

    handover_list = q.order_by(CodHandover.submitted_at.desc()).all()
    now = datetime.utcnow()
    return render_template(
        "finance/handovers.html",
        handovers=handover_list,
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
    except PermissionError as e:
        db.session.rollback()
        flash(str(e), "danger")
        abort(403)
    except ValueError as e:
        db.session.rollback()
        flash(str(e), "danger")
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
    except PermissionError as e:
        db.session.rollback()
        flash(str(e), "danger")
        abort(403)
    except ValueError as e:
        db.session.rollback()
        flash(str(e), "danger")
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
        except (ValueError, PermissionError, TypeError) as e:
            db.session.rollback()
            flash(str(e), "danger")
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
    ).all()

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
    return render_template("finance/cod_reconciliation.html", rows=rows, target_date=target_date)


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
    open_invs = q.order_by(Invoice.due_at.asc()).all()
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
    return render_template("finance/invoice_aging.html", buckets=buckets, totals=totals)
