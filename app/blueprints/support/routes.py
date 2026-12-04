from datetime import datetime
from flask import render_template, redirect, url_for, flash, request, abort
from flask_login import login_required, current_user
from app.extensions import db
from app.blueprints.support import support_bp
from app.security.rbac import roles_required
from app.security.scope import is_super, my_branch_ids, scope_by_branch, scope_customers, require_any_branch
from app.models.support import SupportTicket, TicketMessage, Notification, AppSetting, CustomerFeedback
from app.models.shipments import Shipment
from app.models.catalog import Customer
from app.forms.support_forms import TicketForm, TicketReplyForm
from app.services.support_service import SupportService

@support_bp.route("/tickets", methods=["GET"])
@login_required
def tickets():
    q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    query = SupportTicket.query.filter_by(is_deleted=False)

    if current_user.has_role("CUSTOMER") and not current_user.has_role("SUPER_ADMIN"):
        if hasattr(current_user, "customer") and current_user.customer:
            query = query.filter_by(customer_id=current_user.customer.id)
        else:
            query = query.filter(SupportTicket.id == -1)
    elif current_user.has_role("DRIVER") and not current_user.has_role("SUPER_ADMIN"):
        driver = current_user.employee.driver_profile if (hasattr(current_user, "employee") and current_user.employee and current_user.employee.driver_profile) else None
        if driver:
            from app.models.dispatch import Route, RouteStop
            route_ship_ids = [s[0] for s in db.session.query(RouteStop.shipment_id).join(Route, RouteStop.route_id == Route.id).filter(Route.driver_id == driver.id, RouteStop.is_deleted == False).all()]
            query = query.filter(SupportTicket.shipment_id.in_(route_ship_ids) if route_ship_ids else SupportTicket.id == -1)
        else:
            query = query.filter(SupportTicket.id == -1)
    elif not is_super():
        ids = my_branch_ids()
        if not ids:
            query = query.filter(SupportTicket.shipment_id == None)
        else:
            query = query.outerjoin(Shipment, SupportTicket.shipment_id == Shipment.id).filter(
                (Shipment.origin_branch_id.in_(ids)) | (Shipment.destination_branch_id.in_(ids)) | (SupportTicket.shipment_id == None)
            )

    if q:
        query = query.filter(SupportTicket.ticket_number.contains(q) | SupportTicket.subject.contains(q))
    if status_filter:
        query = query.filter(SupportTicket.ticket_status == status_filter)

    ticket_list = query.order_by(SupportTicket.opened_at.desc()).all()
    return render_template("support/tickets.html", tickets=ticket_list, q=q, current_status=status_filter)

@support_bp.route("/tickets/new", methods=["GET", "POST"])
@login_required
def new_ticket():
    form = TicketForm()
    is_customer = current_user.has_role("CUSTOMER") and not is_super()
    if is_customer and hasattr(current_user, "customer") and current_user.customer:
        form.customer_id.choices = [(current_user.customer.id, current_user.customer.full_name)]
        form.customer_id.data = current_user.customer.id
        shipments = Shipment.query.filter_by(customer_id=current_user.customer.id, is_deleted=False).all()
        customers = [current_user.customer]
    else:
        customers = scope_customers(Customer.query.filter_by(is_deleted=False)).all()
        form.customer_id.choices = [(c.id, f"{c.full_name} ({c.customer_code})") for c in customers]
        shipments = scope_by_branch(
            Shipment.query.filter_by(is_deleted=False),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        ).order_by(Shipment.booked_at.desc()).limit(30).all()

    form.shipment_id.choices = [(0, "None / General Inconvenience")] + [(s.id, f"{s.tracking_number} — {s.shipment_status}") for s in shipments]

    if form.validate_on_submit():
        if is_customer and hasattr(current_user, "customer") and current_user.customer:
            cid = current_user.customer.id
        else:
            if form.shipment_id.data and form.shipment_id.data > 0:
                sh = db.session.get(Shipment, form.shipment_id.data)
                cid = sh.customer_id if sh else (form.customer_id.data or (customers[0].id if customers else None))
            else:
                cid = form.customer_id.data or (customers[0].id if customers else None)

        if not cid:
            flash("Valid customer account is required to open a support ticket.", "danger")
            return render_template("support/new_ticket.html", form=form, is_customer=is_customer)

        shipment_val = form.shipment_id.data if form.shipment_id.data and form.shipment_id.data > 0 else None
        try:
            ticket = SupportService.open_ticket(
                customer_id=cid,
                subject=form.subject.data.strip(),
                initial_body=form.body.data.strip(),
                actor_user_id=current_user.id,
                priority=form.priority.data,
                shipment_id=shipment_val,
            )
            flash(f"Support ticket #{ticket.ticket_number} created.", "success")
            return redirect(url_for("support.ticket_detail", ticket_id=ticket.id))
        except Exception as e:
            db.session.rollback()
            flash(f"Error opening ticket: {str(e)}", "danger")

    return render_template("support/new_ticket.html", form=form, is_customer=is_customer)

@support_bp.route("/tickets/<int:ticket_id>", methods=["GET", "POST"])
@login_required
def ticket_detail(ticket_id):
    ticket = SupportTicket.query.filter_by(id=ticket_id, is_deleted=False).first_or_404()

    is_customer = current_user.has_role("CUSTOMER") and not current_user.has_role("SUPER_ADMIN")
    if is_customer:
        if not (current_user.customer and current_user.customer.id == ticket.customer_id):
            abort(403)
    elif current_user.has_role("DRIVER") and not current_user.has_role("SUPER_ADMIN"):
        driver = current_user.employee.driver_profile if (hasattr(current_user, "employee") and current_user.employee and current_user.employee.driver_profile) else None
        if not driver or not ticket.shipment_id:
            abort(403)
        from app.models.dispatch import Route, RouteStop
        is_assigned = db.session.query(RouteStop).join(Route, RouteStop.route_id == Route.id).filter(
            RouteStop.shipment_id == ticket.shipment_id,
            Route.driver_id == driver.id,
            RouteStop.is_deleted == False
        ).first() is not None
        if not is_assigned:
            abort(403)
    elif ticket.shipment:
        require_any_branch(ticket.shipment.origin_branch_id, ticket.shipment.destination_branch_id)

    reply_form = TicketReplyForm()
    if reply_form.validate_on_submit():
        is_internal = reply_form.is_internal.data if not is_customer else False
        emp_id = current_user.employee.id if hasattr(current_user, "employee") and current_user.employee else None
        cust_id = current_user.customer.id if hasattr(current_user, "customer") and current_user.customer else None

        try:
            SupportService.reply(
                ticket_id=ticket.id,
                body=reply_form.body.data.strip(),
                actor_user_id=current_user.id,
                is_internal=is_internal,
                employee_id=emp_id,
                customer_id=cust_id,
            )
            flash("Reply posted to ticket.", "success")
            return redirect(url_for("support.ticket_detail", ticket_id=ticket.id))
        except Exception as e:
            db.session.rollback()
            flash(f"Error posting reply: {str(e)}", "danger")

    # Filter internal messages for customer
    messages = [m for m in ticket.messages if not m.is_deleted]
    if is_customer:
        messages = [m for m in messages if not m.is_internal]

    return render_template("support/ticket_detail.html", ticket=ticket, messages=messages, reply_form=reply_form, is_customer=is_customer)

@support_bp.route("/tickets/<int:ticket_id>/close", methods=["POST"])
@login_required
def close_ticket(ticket_id):
    ticket = SupportTicket.query.filter_by(id=ticket_id, is_deleted=False).first_or_404()

    # Object-level authorization check
    is_cust = current_user.has_role("CUSTOMER") and not current_user.has_role("SUPER_ADMIN")
    if is_cust:
        if not (current_user.customer and current_user.customer.id == ticket.customer_id):
            abort(403)
    else:
        if not (current_user.has_role("SUPER_ADMIN") or current_user.has_role("SUPPORT_AGENT") or current_user.has_role("BRANCH_MANAGER")):
            abort(403)
        if ticket.shipment:
            require_any_branch(ticket.shipment.origin_branch_id, ticket.shipment.destination_branch_id)

    try:
        SupportService.close_ticket(ticket_id=ticket.id, actor_user_id=current_user.id)
        flash(f"Ticket #{ticket.ticket_number} resolved and closed.", "info")
    except Exception as e:
        db.session.rollback()
        flash(f"Error closing ticket: {str(e)}", "danger")
    return redirect(url_for("support.ticket_detail", ticket_id=ticket.id))

@support_bp.route("/notifications", methods=["GET"])
@login_required
def notifications():
    query = Notification.query.filter_by(is_deleted=False)
    if current_user.has_role("CUSTOMER") and hasattr(current_user, "customer") and current_user.customer:
        query = query.filter_by(customer_id=current_user.customer.id)
    notifs = query.order_by(Notification.created_for_event_at.desc()).limit(50).all()
    return render_template("support/notifications.html", notifications=notifs)


@support_bp.route("/feedback", methods=["GET"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER", "SUPPORT_AGENT")
def feedback_list():
    query = scope_by_branch(
        CustomerFeedback.query.join(Shipment, CustomerFeedback.shipment_id == Shipment.id)
        .filter(CustomerFeedback.is_deleted == False),
        Shipment.origin_branch_id,
        Shipment.destination_branch_id,
    )
    items = query.order_by(CustomerFeedback.submitted_at.desc()).all()
    return render_template("support/feedback.html", feedbacks=items)
