"""Home and branch/role-scoped dashboard routes.

Every metric, chart, and operational summary is strictly scoped using
app.security.scope so branch staff only see their own branch(es).
"""
from datetime import date, datetime, timedelta
from flask import render_template, redirect, url_for
from flask_login import current_user
from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload, selectinload
from app.extensions import db
from app.blueprints.main import main_bp
from app.models.catalog import Customer
from app.models.dispatch import DeliveryAttempt, HubTransfer, Route, RouteStop, ShipmentScan, Vehicle
from app.models.finance import CodCollection, CodHandover, CodRemittance, Invoice, Payment, Refund
from app.models.organization import Branch, BranchZone, Employee, Hub
from app.models.shipments import PickupAssignment, PickupRequest, Shipment, ShipmentStatusHistory
from app.models.support import CustomerFeedback, SupportTicket
from app.security.scope import is_super, my_branch_ids, my_branch_name, scope_by_branch, scope_customers, scope_tickets
from app.utils.helpers import paisa_to_pkr
from app.utils.query_batch import batch_scalars, count_of, sum_of

# Speed note (2026-12-11): the production database is remote, so every
# SQL statement costs a ~200-300 ms round trip while the row counts are
# small. The staff dashboard therefore reads ONE lightweight snapshot of
# the scoped shipments plus ONE status-history query and computes the
# KPIs, charts, sparklines and branch panel in Python, folds every
# remaining count/sum into ONE batch_scalars statement, and reads invoice
# money in ONE query (below). Every number keeps the exact filters,
# clocks and boundaries of the per-query version it replaced.
_BOOKING_STATUSES = ("BOOKED", "PICKUP_ASSIGNED", "PICKED_UP")
_TRANSIT_STATUSES = ("IN_TRANSIT", "OUT_FOR_DELIVERY", "AT_ORIGIN_HUB", "AT_DESTINATION_HUB")


def _invoice_money_rows(query):
    """``[(invoice, received, refunded, reversed), ...]`` in ONE query.

    The three amounts are correlated scalar subqueries mirroring the
    Invoice money properties in app/models/finance.py exactly: SETTLED
    non-deleted payments; PROCESSED non-deleted refunds on those payments;
    and the PAYMENT_REVERSAL subset of those refunds. The per-invoice
    ``max(0, ...)`` clamps stay in Python (_paid_paisa / _due_paisa), so
    an over-refunded or over-paid invoice can never offset another one.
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

    return query.add_columns(
        received, _refunds(), _refunds(Refund.reason_code == "PAYMENT_REVERSAL")
    ).all()


def _paid_paisa(received, refunded):
    """Invoice.total_paid_paisa, from _invoice_money_rows amounts."""
    return max(0, received - refunded)


def _due_paisa(invoice, received, reversed_):
    """Invoice.amount_due_paisa, from _invoice_money_rows amounts."""
    return max(0, invoice.total_paisa - (received - reversed_))


def _scoped_shipments_query(user, is_cust, is_driver):
    """Build the SQLAlchemy Shipment query restricted to the user's scope."""
    q = Shipment.query.filter_by(is_deleted=False)
    if is_cust:
        cid = user.customer.id if user.customer else -1
        return q.filter_by(customer_id=cid)
    if is_driver:
        driver = (
            user.employee.driver_profile
            if hasattr(user, "employee") and user.employee and user.employee.driver_profile
            else None
        )
        if not driver:
            return q.filter(Shipment.id == -1)
        # Subquery, not two id-list round trips: shipments on the driver's
        # own non-deleted routes (non-deleted stops only).
        route_shipment_ids = (
            db.session.query(RouteStop.shipment_id)
            .join(Route, RouteStop.route_id == Route.id)
            .filter(
                Route.driver_id == driver.id,
                Route.is_deleted == False,
                RouteStop.is_deleted == False,
            )
        )
        return q.filter(Shipment.id.in_(route_shipment_ids))
    return scope_by_branch(q, Shipment.origin_branch_id, Shipment.destination_branch_id)


def _build_weekly_activity(rows):
    """Compute real 7-day booking bar chart buckets from Shipment.booked_at."""
    return _build_daily_activity(rows, 7)


def _build_daily_activity(rows, days):
    """Daily booking counts for the last ``days`` days, oldest first.

    ``rows`` is the scoped shipment snapshot (see index); the UTC clock
    and the ``booked_at >= first day`` boundary are unchanged.
    Each entry: {"label": weekday, "date": "04 Dec", "value": count}.
    """
    today = datetime.utcnow().date()
    dates = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    daily_counts = {day: 0 for day in dates}
    first_day = datetime.combine(dates[0], datetime.min.time())
    for row in rows:
        booked_at = row.booked_at
        if booked_at and booked_at >= first_day and booked_at.date() in daily_counts:
            daily_counts[booked_at.date()] += 1
    highest = max(1, max(daily_counts.values())) if daily_counts else 1
    return [
        {
            "label": day.strftime("%a"),
            "date": day.strftime("%d %b"),
            "value": daily_counts[day],
            "height": round(daily_counts[day] * 100 / highest),
        }
        for day in dates
    ]


def _build_weekly_buckets(rows, days=90):
    """Weekly booking totals for the last ``days`` days (13 week buckets)."""
    today = datetime.utcnow().date()
    start = today - timedelta(days=days - 1)
    first_day = datetime.combine(start, datetime.min.time())
    booked = [
        row.booked_at.date() for row in rows if row.booked_at and row.booked_at >= first_day
    ]
    buckets = []
    week_start = start
    while week_start <= today:
        week_end = min(week_start + timedelta(days=6), today)
        count = sum(1 for d in booked if week_start <= d <= week_end)
        buckets.append(
            {
                "label": week_start.strftime("%d %b"),
                "date": f"Week of {week_start.strftime('%d %b')}",
                "value": count,
            }
        )
        week_start = week_end + timedelta(days=1)
    return buckets


def _nice_max(value):
    """Round a chart maximum up to a tidy 1/2/5/10 step (min 4)."""
    if value <= 0:
        return 4
    import math

    exp = 10 ** math.floor(math.log10(value))
    frac = value / exp
    step = 1 if frac <= 1 else 2 if frac <= 2 else 5 if frac <= 5 else 10
    return max(4, step * exp)


def _smooth_path(points):
    """Catmull-Rom spline through (x, y) points, returned as an SVG path.

    Control points are clamped to the segment's own x/y range. Without
    this, a plain Catmull-Rom curve overshoots: between a 0 week and a
    busy week it dips below the 0 baseline (and above the top), so the
    bookings line and the KPI sparklines drew below zero on the chart.
    """
    if not points:
        return ""
    if len(points) == 1:
        x, y = points[0]
        return f"M {x:.1f},{y:.1f}"
    d = f"M {points[0][0]:.1f},{points[0][1]:.1f}"
    for i in range(len(points) - 1):
        p0 = points[i - 1] if i > 0 else points[i]
        p1, p2 = points[i], points[i + 1]
        p3 = points[i + 2] if i + 2 < len(points) else p2
        c1 = (p1[0] + (p2[0] - p0[0]) / 6, p1[1] + (p2[1] - p0[1]) / 6)
        c2 = (p2[0] - (p3[0] - p1[0]) / 6, p2[1] - (p3[1] - p1[1]) / 6)
        lo_x, hi_x = min(p1[0], p2[0]), max(p1[0], p2[0])
        lo_y, hi_y = min(p1[1], p2[1]), max(p1[1], p2[1])
        c1 = (min(max(c1[0], lo_x), hi_x), min(max(c1[1], lo_y), hi_y))
        c2 = (min(max(c2[0], lo_x), hi_x), min(max(c2[1], lo_y), hi_y))
        d += f" C {c1[0]:.1f},{c1[1]:.1f} {c2[0]:.1f},{c2[1]:.1f} {p2[0]:.1f},{p2[1]:.1f}"
    return d


def _svg_line_series(points, width=640, height=240):
    """Turn [{label, date, value}] into SVG line/area paths plus dots and axis labels.

    All series share the same viewBox so the toggle script can swap the
    ``d`` attributes and labels without recomputing geometry.
    """
    pad_l, pad_r, pad_t, pad_b = 36, 12, 14, 28
    values = [p["value"] for p in points]
    ymax = _nice_max(max(values) if values else 0)
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    n = max(1, len(points) - 1)
    xy = [
        (
            pad_l + plot_w * i / n,
            pad_t + plot_h * (1 - p["value"] / ymax),
        )
        for i, p in enumerate(points)
    ]
    path = _smooth_path(xy)
    area = (
        f"{path} L {xy[-1][0]:.1f},{pad_t + plot_h:.1f} L {xy[0][0]:.1f},{pad_t + plot_h:.1f} Z"
        if xy
        else ""
    )
    ylabels = [
        {"y": pad_t + plot_h * (1 - f), "value": int(round(ymax * f))}
        for f in (0, 0.25, 0.5, 0.75, 1.0)
    ]
    labels = [p["label"] for p in points]
    if len(labels) > 14:
        labels = [lab if (i % 5 == 0 or i == len(labels) - 1) else "" for i, lab in enumerate(labels)]
    return {
        "path": path,
        "area": area,
        "dots": [
            {"x": round(x, 1), "y": round(y, 1), "value": p["value"], "label": p["label"]}
            for (x, y), p in zip(xy, points)
        ],
        "xlabels": labels,
        "ylabels": ylabels,
        "ymax": ymax,
        "width": width,
        "height": height,
        "baseline_y": pad_t + plot_h,
    }


def _sparkline_path(values, width=120, height=36):
    """Small smooth SVG sparkline path for a list of daily counts."""
    if not values:
        return ""
    vmax = max(values) or 1
    n = max(1, len(values) - 1)
    pts = [
        (4 + (width - 8) * i / n, height - 4 - (height - 8) * v / vmax)
        for i, v in enumerate(values)
    ]
    return _smooth_path(pts)


def _daily_status_history_counts(rows, history, new_status, days=7):
    """Daily counts of a status change from ShipmentStatusHistory.

    ``rows`` is the scoped shipment snapshot and ``history`` the single
    DELIVERED/DELIVERY_FAILED history query over those shipments
    (non-deleted only). Returns [0] * days when there are no scoped
    shipments, and None when no history rows exist in the window, so the
    caller can fall back to counting shipments by booked_at instead --
    both exactly as the per-query version did. UTC clock, as before.
    """
    today = datetime.utcnow().date()
    dates = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    counts = {day: 0 for day in dates}
    start = datetime.combine(dates[0], datetime.min.time())
    if not rows:
        return [0] * days
    in_window = [
        h
        for h in history
        if h.new_status == new_status and h.changed_at and h.changed_at >= start
    ]
    if not in_window:
        return None
    for h in in_window:
        if h.changed_at.date() in counts:
            counts[h.changed_at.date()] += 1
    return [counts[day] for day in dates]


def _daily_booked_counts(rows, today, statuses):
    """7 daily counts (oldest first) of snapshot rows whose booked_at falls
    on each day and whose current status is in ``statuses``.

    This is the old seven ``booked_at >= day AND booked_at < day + 1``
    count queries in Python; ``today`` is the caller's local date, which
    is the clock those queries used (the chart helpers above use UTC).
    """
    counts = []
    for day in [today - timedelta(days=i) for i in range(6, -1, -1)]:
        start = datetime.combine(day, datetime.min.time())
        end = datetime.combine(day + timedelta(days=1), datetime.min.time())
        counts.append(
            sum(
                1
                for row in rows
                if row.booked_at
                and start <= row.booked_at < end
                and row.shipment_status in statuses
            )
        )
    return counts


def _parcel_stage(shipment):
    """0-4 stage index for the customer timeline, from shipment_status.

    DELIVERY_FAILED keeps the last stage actually reached (from status
    history); a failed attempt implies it was out for delivery, so the
    fallback stage is 3 when no history exists.
    """
    stages = {
        "BOOKED": 0,
        "PICKUP_ASSIGNED": 0,
        "PICKED_UP": 1,
        "AT_ORIGIN_HUB": 2,
        "AT_DESTINATION_HUB": 2,
        "IN_TRANSIT": 2,
        "OUT_FOR_DELIVERY": 3,
        "DELIVERED": 4,
    }
    if shipment.shipment_status in stages:
        return stages[shipment.shipment_status]
    reached = [
        stages[h.new_status]
        for h in shipment.status_history
        if h.new_status in stages and not h.is_deleted
    ]
    if reached:
        return max(reached)
    return 3 if shipment.shipment_status == "DELIVERY_FAILED" else 0


_SLOT_WORDS = {"MORNING": "morning", "AFTERNOON": "afternoon", "EVENING": "evening"}


def _expected_text(shipment, today):
    """Honest expected-delivery line from promised_delivery_date only."""
    promised = shipment.promised_delivery_date
    stage = _parcel_stage(shipment)
    if promised is None:
        return "Awaiting pickup" if stage == 0 else "No promised date"
    slot = _SLOT_WORDS.get(shipment.preferred_slot or "")
    when = promised.strftime("%a, %d %b")
    if promised == today:
        return f"Expected today{', ' + slot if slot else ''}"
    if promised == today + timedelta(days=1):
        return "Pickup tomorrow morning" if stage == 0 else "Expected tomorrow"
    if promised > today:
        return f"Expected {when}"
    return f"Expected {when} · running late"


def _branch_on_time_rates(rows, delivered_on, branches_by_id, days=30, allowed_branch_ids=None):
    """Per destination-branch on-time rate over the last ``days`` days.

    A delivered shipment counts as on time when its delivery date
    (latest DELIVERED status-history entry, else updated_at) is on or
    before its promised date. Only branches with at least one delivered
    shipment with a promised date qualify; top 3 by rate.

    ``allowed_branch_ids`` (None = all, i.e. Super Admin) restricts which
    destination branches may be *shown*. The scoped snapshot alone is not
    enough: it is origin-OR-destination scoped, so a Lahore manager's
    queue holds Lahore->Karachi parcels and the panel used to present a
    "Karachi" rate computed from that partial slice. Branch staff now see
    only their own branch(es) in this panel.

    ``rows`` is the scoped shipment snapshot, ``delivered_on`` the latest
    DELIVERED history stamp per shipment id, and ``branches_by_id`` a
    memoised loader so the branches query only runs when a panel actually
    has something to show. UTC window, as before.
    """
    today = datetime.utcnow().date()
    window_start = today - timedelta(days=days)
    delivered_rows = [
        row
        for row in rows
        if row.shipment_status == "DELIVERED" and row.promised_delivery_date is not None
    ]
    if not delivered_rows:
        return []
    agg = {}
    for row in delivered_rows:
        stamp = delivered_on.get(row.id) or row.updated_at
        ddate = stamp.date() if stamp else None
        if ddate is None or ddate < window_start:
            continue
        bid = row.destination_branch_id or row.origin_branch_id
        if not bid or (allowed_branch_ids is not None and bid not in allowed_branch_ids):
            continue
        on_time, total = agg.get(bid, (0, 0))
        agg[bid] = (on_time + (1 if ddate <= row.promised_delivery_date else 0), total + 1)
    if not agg:
        return []
    branches = branches_by_id()
    out = []
    for bid, (on_time, total) in agg.items():
        branch = branches.get(bid)
        if not branch or total == 0:
            continue
        out.append(
            {
                "name": branch.city or branch.name,
                "rate": round(on_time * 100 / total, 1),
                "on_time": on_time,
                "total": total,
            }
        )
    out.sort(key=lambda r: (-r["rate"], -r["total"]))
    return out[:3]


def _branch_delivery_counts(rows, delivered_on, branches_by_id, days=30, allowed_branch_ids=None):
    """Delivered-parcel counts per destination branch over the last ``days``
    days (delivery date = latest DELIVERED status-history entry, else
    updated_at). Shown only as a plain count — never as a rate — when no
    branch qualifies for an on-time rate, so the branch panel is not left
    as an empty white box."""
    today = datetime.utcnow().date()
    window_start = today - timedelta(days=days)
    delivered_rows = [row for row in rows if row.shipment_status == "DELIVERED"]
    if not delivered_rows:
        return []
    agg = {}
    for row in delivered_rows:
        stamp = delivered_on.get(row.id) or row.updated_at
        ddate = stamp.date() if stamp else None
        if ddate is None or ddate < window_start:
            continue
        bid = row.destination_branch_id or row.origin_branch_id
        if not bid or (allowed_branch_ids is not None and bid not in allowed_branch_ids):
            continue
        agg[bid] = agg.get(bid, 0) + 1
    if not agg:
        return []
    branches = branches_by_id()
    out = []
    for bid, count in agg.items():
        branch = branches.get(bid)
        if branch:
            out.append({"name": branch.city or branch.name, "count": count})
    out.sort(key=lambda r: -r["count"])
    return out[:3]


def _customer_dashboard(shipments_q, branch_name):
    """Customer dashboard ("My Parcels") -- only what its template uses.

    This used to run after the whole staff dashboard (KPIs, charts,
    sparklines, org tiles, build_today, recent shipments) had already
    been computed and then thrown away.
    """
    today = date.today()
    today_date = datetime.utcnow().strftime("%a, %d %b %Y")
    cid = current_user.customer.id if current_user.customer else -1
    cust_obj = getattr(current_user, "customer", None)
    first_name = ((cust_obj.full_name if cust_obj else None) or current_user.full_name or "there").split()[0]
    active_q = shipments_q.filter(
        Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED", "RETURNED_TO_SENDER"])
    )
    counts = batch_scalars(
        {
            "delivered": count_of(shipments_q.filter_by(shipment_status="DELIVERED")),
            "active": count_of(active_q),
            "arriving_today": count_of(
                shipments_q.filter(
                    Shipment.promised_delivery_date == today,
                    Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED"]),
                )
            ),
        }
    )
    delivered = counts["delivered"]
    active_count = counts["active"]
    arriving_today = counts["arriving_today"]
    if active_count == 0:
        cust_subline = "You have no parcels on the way right now."
    elif arriving_today == 1:
        cust_subline = (
            f"You have {active_count} parcel{'s' if active_count != 1 else ''} on the way. "
            "One arrives today."
        )
    elif arriving_today > 1:
        cust_subline = (
            f"You have {active_count} parcels on the way. {arriving_today} arrive today."
        )
    else:
        cust_subline = (
            f"You have {active_count} parcel{'s' if active_count != 1 else ''} on the way. "
            "No parcel arrives today."
        )
    money_rows = _invoice_money_rows(
        Invoice.query.filter_by(customer_id=cid, invoice_status="ISSUED", is_deleted=False)
        .order_by(Invoice.due_at.asc())
    )
    unpaid_invoices = [inv for inv, _received, _refunded, _reversed in money_rows]
    balance_due_paisa = sum(
        _due_paisa(inv, received, reversed_)
        for inv, received, _refunded, reversed_ in money_rows
    )
    earliest_due = unpaid_invoices[0].due_at if unpaid_invoices else None
    customer_parcels = []
    parcels = (
        active_q.options(
            joinedload(Shipment.origin_branch),
            joinedload(Shipment.destination_branch),
            joinedload(Shipment.parcel_category),
            selectinload(Shipment.items),
            selectinload(Shipment.status_history),
        )
        .order_by(Shipment.booked_at.desc())
        .limit(5)
        .all()
    )
    for s in parcels:
        item_desc = (
            s.items[0].description
            if s.items
            else (s.parcel_category.name if s.parcel_category else "Parcel")
        )
        customer_parcels.append(
            {
                "shipment": s,
                "stage": _parcel_stage(s),
                "item": item_desc,
                "expected": _expected_text(s, today),
            }
        )
    to_rate_shipment = (
        Shipment.query.filter_by(customer_id=cid, shipment_status="DELIVERED", is_deleted=False)
        .outerjoin(CustomerFeedback, CustomerFeedback.shipment_id == Shipment.id)
        .filter(CustomerFeedback.id.is_(None))
        .order_by(Shipment.booked_at.desc())
        .first()
    )
    to_rate_label = None
    if to_rate_shipment:
        stamp = to_rate_shipment.updated_at or to_rate_shipment.booked_at
        if stamp and stamp.date() == today:
            to_rate_label = "delivered today"
        elif stamp and stamp.date() == today - timedelta(days=1):
            to_rate_label = "delivered yesterday"
        elif stamp:
            to_rate_label = f"delivered {stamp.strftime('%d %b')}"
        else:
            to_rate_label = "delivered"

    three_demo_bookings = []
    showcase_entries = []
    if current_user.email == "demo.merchant@smartcourier.pk":
        from app.services.three_bookings_service import get_three_bookings

        three_demo_bookings = get_three_bookings()
        if not three_demo_bookings:
            from app.services.showcase_service import get_showcase_entries

            showcase_entries = get_showcase_entries()

    return render_template(
        "main/customer_dashboard.html",
        branch_name=branch_name,
        today_date=today_date,
        first_name=first_name,
        cust_subline=cust_subline,
        active_count=active_count,
        delivered_count=delivered,
        balance_due_paisa=balance_due_paisa,
        balance_due_str=paisa_to_pkr(balance_due_paisa),
        unpaid_invoices=unpaid_invoices,
        unpaid_count=len(unpaid_invoices),
        earliest_due=earliest_due,
        customer_parcels=customer_parcels,
        to_rate_shipment=to_rate_shipment,
        to_rate_label=to_rate_label,
        three_demo_bookings=three_demo_bookings,
        showcase_entries=showcase_entries,
    )


@main_bp.route("/")
def index():
    if not current_user.is_authenticated:
        return redirect(url_for("auth.login"))

    super_admin = is_super()
    is_bm = current_user.has_role("BRANCH_MANAGER") and not super_admin
    is_fin = current_user.has_role("FINANCE_OFFICER") and not super_admin
    is_disp = current_user.has_role("DISPATCHER") and not super_admin
    is_hub = current_user.has_role("HUB_OPERATOR") and not super_admin
    is_ba = current_user.has_role("BOOKING_AGENT") and not super_admin
    is_supp = current_user.has_role("SUPPORT_AGENT") and not super_admin
    is_cust = current_user.has_role("CUSTOMER") and not super_admin
    is_driver = current_user.has_role("DRIVER") and not super_admin

    ids = my_branch_ids()
    branch_name = my_branch_name()

    def _in(col):
        if ids is None:
            return True
        if not ids:
            return db.false()
        return col.in_(ids)

    shipments_q = _scoped_shipments_query(current_user, is_cust, is_driver)
    if is_cust:
        return _customer_dashboard(shipments_q, branch_name)

    emp_obj = getattr(current_user, "employee", None)
    # Only a driver needs the driver profile (here and in build_today);
    # loading it for every staff role was a wasted round trip.
    drv_obj = emp_obj.driver_profile if (is_driver and emp_obj) else None
    today = date.today()
    now_utc = datetime.utcnow()
    today_start = datetime.combine(today, datetime.min.time())
    tomorrow_start = today_start + timedelta(days=1)

    # ONE lightweight snapshot of every scoped shipment. All status KPIs,
    # week-over-week, the 7/30/90 booking charts, the sparklines and their
    # booked_at fallbacks, the late count and the branch panel are computed
    # from these rows instead of a count query each.
    rows = shipments_q.with_entities(
        Shipment.id,
        Shipment.shipment_status,
        Shipment.booked_at,
        Shipment.promised_delivery_date,
        Shipment.origin_branch_id,
        Shipment.destination_branch_id,
        Shipment.updated_at,
        Shipment.customer_id,
    ).all()
    # ONE history query serving both sparklines and the branch panel's
    # delivery dates (skipped entirely when nothing is in scope). The
    # scoped query itself is the IN subquery, so a large scope never
    # becomes a huge id parameter list.
    history = (
        ShipmentStatusHistory.query.filter(
            ShipmentStatusHistory.shipment_id.in_(shipments_q.with_entities(Shipment.id)),
            ShipmentStatusHistory.new_status.in_(["DELIVERED", "DELIVERY_FAILED"]),
            ShipmentStatusHistory.is_deleted == False,
        )
        .with_entities(
            ShipmentStatusHistory.shipment_id,
            ShipmentStatusHistory.new_status,
            ShipmentStatusHistory.changed_at,
        )
        .all()
        if rows
        else []
    )
    delivered_on = {}
    for h in history:
        if h.new_status == "DELIVERED" and h.changed_at and (
            h.shipment_id not in delivered_on or h.changed_at > delivered_on[h.shipment_id]
        ):
            delivered_on[h.shipment_id] = h.changed_at

    def _status_count(*statuses):
        return sum(1 for row in rows if row.shipment_status in statuses)

    total_shipments = len(rows)
    at_booking = _status_count(*_BOOKING_STATUSES)
    in_transit = _status_count(*_TRANSIT_STATUSES)
    out_for_delivery = _status_count("OUT_FOR_DELIVERY")
    delivered = _status_count("DELIVERED")
    failed = _status_count("DELIVERY_FAILED")

    # ---- Operations Overview metrics (real scoped data only) ----
    # Week-over-week change in bookings: last 7 days vs the prior 7 days
    # (UTC now and rolling timedeltas, exactly as the count queries had it).
    last7_booked = sum(
        1 for row in rows if row.booked_at and row.booked_at >= now_utc - timedelta(days=7)
    )
    prior7_booked = sum(
        1
        for row in rows
        if row.booked_at
        and now_utc - timedelta(days=14) <= row.booked_at < now_utc - timedelta(days=7)
    )
    if prior7_booked > 0:
        wow_pct = round((last7_booked - prior7_booked) * 100 / prior7_booked, 1)
        wow_hint = f"{wow_pct:+.1f}% vs last week"
    elif last7_booked > 0:
        wow_pct = None
        wow_hint = "New this week"
    else:
        wow_pct = None
        wow_hint = "No bookings in the last 2 weeks"
    denom = delivered + failed
    success_rate = round(delivered * 100 / denom, 1) if denom else None

    # Booking chart series: 7 days daily, 30 days daily, 90 days weekly.
    # The 7-day series also is the weekly activity and the total sparkline
    # (three identical queries before).
    daily_7 = _build_daily_activity(rows, 7)
    weekly_activity = daily_7
    booking_charts = {
        "7": _svg_line_series(daily_7),
        "30": _svg_line_series(_build_daily_activity(rows, 30)),
        "90": _svg_line_series(_build_weekly_buckets(rows, 90)),
    }
    booking_charts["7"]["title"] = "Bookings this week"
    booking_charts["7"]["subtitle"] = "Parcels booked per day"
    booking_charts["30"]["title"] = "Bookings this month"
    booking_charts["30"]["subtitle"] = "Parcels booked per day · last 30 days"
    booking_charts["90"]["title"] = "Bookings last 90 days"
    booking_charts["90"]["subtitle"] = "Parcels booked per week · last 90 days"
    booked_count = max(0, total_shipments - delivered - in_transit - failed)

    # KPI sparklines: 7 daily counts per metric.
    spark_total = _sparkline_path([d["value"] for d in daily_7])
    spark_transit = _sparkline_path(_daily_booked_counts(rows, today, _TRANSIT_STATUSES))
    delivered_daily = _daily_status_history_counts(rows, history, "DELIVERED", 7)
    if delivered_daily is None:
        delivered_daily = _daily_booked_counts(rows, today, ("DELIVERED",))
    failed_daily = _daily_status_history_counts(rows, history, "DELIVERY_FAILED", 7)
    if failed_daily is None:
        failed_daily = _daily_booked_counts(rows, today, ("DELIVERY_FAILED",))
    spark_delivered = _sparkline_path(delivered_daily)
    spark_failed = _sparkline_path(failed_daily)

    # Super Admin (ids None) sees every branch; branch staff/drivers see
    # only their branch(es). Branches are fetched at most once, and only
    # if a panel has rows to name.
    _branches = {}

    def branches_by_id():
        if "by_id" not in _branches:
            _branches["by_id"] = {
                b.id: b
                for b in Branch.query.filter_by(is_deleted=False)
                .with_entities(Branch.id, Branch.city, Branch.name)
                .all()
            }
        return _branches["by_id"]

    branch_on_time = _branch_on_time_rates(rows, delivered_on, branches_by_id, 30, ids)
    branch_deliveries = (
        _branch_delivery_counts(rows, delivered_on, branches_by_id, 30, ids)
        if not branch_on_time
        else []
    )

    # ------------------------------------------------------------------
    # Every remaining count/sum for this role, in ONE batch_scalars
    # statement. Each entry is the exact query that used to run on its own.
    # ------------------------------------------------------------------
    scalars = {}

    # Support tickets (scoped): see scope_tickets -- shipment tickets by
    # origin/destination branch, shipment-less tickets only via a branch
    # customer or assigned branch employee, drivers only their routes.
    # (Previously every shipment-less ticket counted on every branch
    # dashboard, and a driver got the whole branch queue.)
    tickets_q = scope_tickets(
        SupportTicket.query.filter(
            SupportTicket.ticket_status.in_(["OPEN", "IN_PROGRESS"]),
            SupportTicket.is_deleted == False,
        )
    )
    scalars["open_tickets"] = count_of(tickets_q)
    scalars["urgent_tickets"] = count_of(
        tickets_q.filter(SupportTicket.priority.in_(["HIGH", "URGENT"]))
    )

    # Operations counters: branch-scoped for staff, own-work for a driver
    # (the "routes active" KPI hint used to show a driver the whole branch).
    if is_driver:
        if drv_obj:
            scalars["active_routes"] = count_of(
                Route.query.filter(
                    Route.driver_id == drv_obj.id,
                    Route.route_status.in_(["PLANNED", "ACTIVE", "IN_PROGRESS"]),
                    Route.is_deleted == False,
                )
            )
            scalars["pending_pickups"] = count_of(
                PickupRequest.query.join(
                    PickupAssignment, PickupAssignment.pickup_request_id == PickupRequest.id
                ).filter(
                    PickupAssignment.driver_id == drv_obj.id,
                    PickupAssignment.is_deleted == False,
                    PickupRequest.pickup_status == "PENDING",
                    PickupRequest.is_deleted == False,
                )
            )
    else:
        scalars["active_routes"] = count_of(
            scope_by_branch(
                Route.query.filter(Route.route_status.in_(["PLANNED", "ACTIVE", "IN_PROGRESS"]), Route.is_deleted == False),
                Route.branch_id,
            )
        )
        scalars["pending_pickups"] = count_of(
            scope_by_branch(
                PickupRequest.query.join(Shipment, PickupRequest.shipment_id == Shipment.id).filter(
                    PickupRequest.pickup_status == "PENDING",
                    PickupRequest.is_deleted == False,
                ),
                Shipment.origin_branch_id,
            )
        )

    def pending_refunds_query():
        return (
            Refund.query.join(Refund.payment)
            .join(Invoice, Invoice.id == Refund.payment.property.mapper.class_.invoice_id)
            .join(Shipment, Invoice.shipment_id == Shipment.id)
            .filter(Refund.refund_status == "PENDING", Refund.is_deleted == False)
        )

    # Revenue today + COD (Super Admin / Branch Manager / Finance only --
    # other roles do not see money figures). Revenue uses Payment.paid_at,
    # the date the money was actually received.
    show_money = bool(super_admin or is_bm or is_fin)
    if show_money:
        rev_q = (
            Payment.query.join(Invoice, Payment.invoice_id == Invoice.id)
            .join(Shipment, Invoice.shipment_id == Shipment.id)
            .filter(
                Payment.payment_status == "SETTLED",
                Payment.paid_at >= today_start,
                Payment.paid_at < tomorrow_start,
                Payment.is_deleted == False,
            )
        )
        if not super_admin:
            rev_q = scope_by_branch(rev_q, Shipment.origin_branch_id, Shipment.destination_branch_id)
        scalars["revenue_today_paisa"] = sum_of(rev_q, Payment.amount_paisa)
        cod_q = (
            CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id)
            .filter(
                CodCollection.collection_status == "COLLECTED",
                CodCollection.collected_at >= today_start,
                CodCollection.collected_at < tomorrow_start,
                CodCollection.is_deleted == False,
            )
        )
        if not super_admin:
            cod_q = scope_by_branch(cod_q, Shipment.origin_branch_id, Shipment.destination_branch_id)
        scalars["cod_today_paisa"] = sum_of(cod_q, CodCollection.amount_paisa)
        scalars["cod_collected_paisa"] = sum_of(
            scope_by_branch(
                CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id).filter(
                    CodCollection.collection_status == "COLLECTED",
                    CodCollection.is_deleted == False,
                ),
                Shipment.origin_branch_id,
                Shipment.destination_branch_id,
            ),
            CodCollection.amount_paisa,
        )
        scalars["cod_remitted_paisa"] = sum_of(
            scope_by_branch(
                CodRemittance.query.join(CodCollection, CodRemittance.cod_collection_id == CodCollection.id)
                .join(Shipment, CodCollection.shipment_id == Shipment.id)
                .filter(CodRemittance.remittance_status == "COMPLETED", CodRemittance.is_deleted == False),
                Shipment.origin_branch_id,
                Shipment.destination_branch_id,
            ),
            CodRemittance.amount_paisa,
        )

    if super_admin:
        # Today strip extras. Failed-to-reschedule excludes parcels that
        # already have a RESCHEDULED attempt -- a NOT IN subquery now
        # (shipment_id is non-nullable) instead of an id-list round trip.
        rescheduled_ids = db.session.query(DeliveryAttempt.shipment_id).filter(
            DeliveryAttempt.outcome == "RESCHEDULED", DeliveryAttempt.is_deleted == False
        )
        scalars["failed_to_reschedule"] = count_of(
            shipments_q.filter(
                Shipment.shipment_status == "DELIVERY_FAILED",
                or_(
                    Shipment.reschedule_status.is_(None),
                    Shipment.reschedule_status != "PENDING",
                ),
                ~Shipment.id.in_(rescheduled_ids),
            )
        )
        scalars["cod_pending"] = count_of(
            CodHandover.query.filter_by(handover_status="PENDING_APPROVAL", is_deleted=False)
        )
        scalars["pending_refunds"] = count_of(pending_refunds_query())

    # Organization at a glance (Super Admin / Branch Manager, exactly 8 tiles)
    show_org = not is_driver and (super_admin or is_bm)
    if show_org:
        scalars["org_branches"] = count_of(Branch.query.filter(Branch.is_deleted == False, _in(Branch.id)))
        scalars["org_hubs"] = count_of(Hub.query.filter(Hub.is_deleted == False, _in(Hub.branch_id)))
        # Distinct zones: count_of would count branch-zone rows, so the
        # distinct stays explicit (zone_id is non-nullable).
        scalars["org_zones"] = db.session.query(
            func.count(func.distinct(BranchZone.zone_id))
        ).filter(BranchZone.is_deleted == False, _in(BranchZone.branch_id))
        scalars["org_staff"] = count_of(Employee.query.filter(Employee.is_deleted == False, _in(Employee.primary_branch_id)))
        scalars["org_vehicles"] = count_of(Vehicle.query.filter(Vehicle.is_deleted == False, _in(Vehicle.branch_id)))
        if super_admin:
            scalars["org_customers"] = count_of(Customer.query.filter_by(is_deleted=False))
            # pending_refunds already queued above for the Today strip --
            # the same unscoped query, counted once instead of twice.
        else:
            scalars["pending_refunds"] = count_of(
                scope_by_branch(
                    pending_refunds_query(),
                    Shipment.origin_branch_id,
                    Shipment.destination_branch_id,
                )
            )

    # Row 2 role extras, in the same precedence the cards below use.
    if show_money:
        pass  # money cards need nothing beyond the sums and tickets above
    elif is_driver:
        if drv_obj:
            scalars["drv_routes"] = count_of(
                Route.query.filter_by(driver_id=drv_obj.id, is_deleted=False)
            )
            stops_q = RouteStop.query.join(Route, RouteStop.route_id == Route.id).filter(
                Route.driver_id == drv_obj.id,
                Route.is_deleted == False,
                RouteStop.is_deleted == False,
            )
            scalars["pending_stops"] = count_of(stops_q.filter(RouteStop.completed_at.is_(None)))
            scalars["done_stops"] = count_of(stops_q.filter(RouteStop.completed_at.isnot(None)))
            scalars["drv_cod"] = sum_of(
                CodCollection.query.filter_by(
                    collected_by_driver_id=drv_obj.id,
                    collection_status="COLLECTED",
                    is_deleted=False,
                ),
                CodCollection.amount_paisa,
            )
    elif is_hub:
        def hub_ids():
            return scope_by_branch(
                Hub.query.filter_by(is_deleted=False), Hub.branch_id
            ).with_entities(Hub.id)

        scalars["transfers_cnt"] = count_of(
            HubTransfer.query.filter(
                HubTransfer.transfer_status == "IN_TRANSIT",
                or_(HubTransfer.from_hub_id.in_(hub_ids()), HubTransfer.to_hub_id.in_(hub_ids())),
            )
        )
        scalars["scans_cnt"] = count_of(
            ShipmentScan.query.filter(ShipmentScan.hub_id.in_(hub_ids()), ShipmentScan.is_deleted == False)
        )
    elif is_disp:
        scalars["fleet_vehicles"] = count_of(
            Vehicle.query.filter(Vehicle.is_deleted == False, _in(Vehicle.branch_id))
        )
    elif is_ba:
        scalars["cust_cnt"] = count_of(scope_customers(Customer.query.filter_by(is_deleted=False)))
    else:
        # Support Agent / fallback
        scalars["resolved_cnt"] = count_of(
            scope_tickets(
                SupportTicket.query.filter(
                    SupportTicket.ticket_status.in_(["RESOLVED", "CLOSED"]),
                    SupportTicket.is_deleted == False,
                )
            )
        )
        scalars["cust_cnt"] = count_of(scope_customers(Customer.query.filter_by(is_deleted=False)))

    values = batch_scalars(scalars)
    open_tickets = values.get("open_tickets", 0)
    urgent_tickets = values.get("urgent_tickets", 0)
    active_routes = values.get("active_routes", 0)
    pending_pickups = values.get("pending_pickups", 0)
    revenue_today_paisa = values.get("revenue_today_paisa", 0)
    cod_today_paisa = values.get("cod_today_paisa", 0)
    cod_collected_paisa = values.get("cod_collected_paisa", 0)
    cod_remitted_paisa = values.get("cod_remitted_paisa", 0)

    # Scoped invoice figures, one query (see _invoice_money_rows).
    total_revenue_paisa = 0
    due_paisa = 0
    open_invoices = 0
    if show_money:
        inv_q = scope_by_branch(
            Invoice.query.join(Shipment, Invoice.shipment_id == Shipment.id).filter(Invoice.is_deleted == False),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        )
        for inv, received, refunded, reversed_ in _invoice_money_rows(inv_q):
            if inv.invoice_status in ("PAID", "PARTIALLY_REFUNDED"):
                total_revenue_paisa += _paid_paisa(received, refunded)
            elif inv.invoice_status == "ISSUED":
                open_invoices += 1
                due_paisa += _due_paisa(inv, received, reversed_)

    # Today strip (Super Admin only): exactly the four SS1 items, scoped.
    today_admin = None
    if super_admin:
        late_count = sum(
            1
            for row in rows
            if row.promised_delivery_date is not None
            and row.promised_delivery_date < today
            and row.shipment_status not in ("DELIVERED", "CANCELLED", "RETURNED_TO_SENDER")
        )
        failed_to_reschedule = values.get("failed_to_reschedule", 0)
        today_admin = [
            {"label": "Late parcels", "count": late_count, "url": url_for("shipments.index", status="LATE"), "tone": "bad"},
            {"label": "Failed to reschedule", "count": failed_to_reschedule, "url": url_for("shipments.index", status="DELIVERY_FAILED"), "tone": "warn"},
            {"label": "COD deposits to approve", "count": values.get("cod_pending", 0), "url": url_for("finance.handovers", tab="pending"), "tone": "warn"},
            {"label": "Pending refund", "count": values.get("pending_refunds", 0), "url": url_for("finance.refunds", tab="pending"), "tone": "info"},
        ]
    else:
        # Other staff roles keep their existing scoped count for the strip
        # (every DELIVERY_FAILED parcel in scope -- the failed KPI itself).
        failed_to_reschedule = failed

    org = None
    if show_org:
        org = {
            "branches": values.get("org_branches", 0),
            "hubs": values.get("org_hubs", 0),
            "zones": values.get("org_zones", 0),
            "staff": values.get("org_staff", 0),
            "customers": (
                values.get("org_customers", 0)
                if super_admin
                else len({row.customer_id for row in rows})
            ),
            "vehicles": values.get("org_vehicles", 0),
            "pending_pickups": pending_pickups,
            "pending_refunds": values.get("pending_refunds", 0),
        }

    # Build Row 2 KPI cards (always 4 uniform cards for every role)
    row2_cards = []
    if super_admin or is_bm or is_fin:
        row2_cards = [
            {"label": "Paid revenue", "value": paisa_to_pkr(total_revenue_paisa), "hint": f"{open_invoices} open · {paisa_to_pkr(due_paisa)} due", "icon": "bi-cash-stack", "href": url_for("finance.invoices"), "tone": ""},
            {"label": "COD collected", "value": paisa_to_pkr(cod_collected_paisa), "hint": f"{paisa_to_pkr(cod_remitted_paisa)} remitted", "icon": "bi-wallet2", "href": url_for("finance.cod_summary") if (super_admin or is_fin) else url_for("finance.invoices"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
            {"label": "Active routes", "value": active_routes, "hint": f"{pending_pickups} pickups pending", "icon": "bi-signpost-2", "href": url_for("dispatch.routes") if not is_fin else url_for("shipments.index"), "tone": ""},
        ]
    elif is_driver:
        row2_cards = [
            {"label": "Pending stops", "value": values.get("pending_stops", 0), "hint": f"{values.get('done_stops', 0)} stops completed", "icon": "bi-geo-alt", "href": url_for("drivers.my_runs"), "tone": ""},
            {"label": "COD collected", "value": paisa_to_pkr(values.get("drv_cod", 0)), "hint": "Pending handover", "icon": "bi-cash-coin", "href": url_for("drivers.my_runs"), "tone": ""},
            {"label": "My routes", "value": values.get("drv_routes", 0), "hint": "Assigned delivery runs", "icon": "bi-truck", "href": url_for("drivers.my_runs"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
        ]
    elif is_hub:
        at_hub = _status_count("AT_ORIGIN_HUB", "AT_DESTINATION_HUB")
        row2_cards = [
            {"label": "At sorting hubs", "value": at_hub, "hint": "Origin & destination", "icon": "bi-building", "href": url_for("hubs.transfers"), "tone": ""},
            {"label": "Hub transfers", "value": values.get("transfers_cnt", 0), "hint": "Linehaul in transit", "icon": "bi-arrow-left-right", "href": url_for("hubs.transfers"), "tone": ""},
            {"label": "Hub scans", "value": values.get("scans_cnt", 0), "hint": "Recorded hub scans", "icon": "bi-upc-scan", "href": url_for("shipments.index"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
        ]
    elif is_disp:
        ready_disp = _status_count("AT_DESTINATION_HUB")
        row2_cards = [
            {"label": "Active routes", "value": active_routes, "hint": f"{ready_disp} ready for dispatch", "icon": "bi-signpost-2", "href": url_for("dispatch.routes"), "tone": ""},
            {"label": "Pending pickups", "value": pending_pickups, "hint": "Awaiting assignment", "icon": "bi-clock-history", "href": url_for("shipments.index"), "tone": ""},
            {"label": "Fleet vehicles", "value": values.get("fleet_vehicles", 0), "hint": "Branch fleet", "icon": "bi-truck-front", "href": url_for("dispatch.vehicles"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
        ]
    elif is_ba:
        row2_cards = [
            {"label": "Pending pickups", "value": pending_pickups, "hint": "Scheduled collections", "icon": "bi-clock-history", "href": url_for("shipments.index"), "tone": ""},
            {"label": "Customers", "value": values.get("cust_cnt", 0), "hint": "Branch customers", "icon": "bi-people", "href": url_for("customers.index"), "tone": ""},
            {"label": "Rate calculator", "value": "Estimate", "hint": "Check PKR tariffs", "icon": "bi-calculator", "href": url_for("catalog.calculator"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
        ]
    else:
        # Support Agent / fallback
        row2_cards = [
            {"label": "Open tickets", "value": open_tickets, "hint": "Active support queue", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
            {"label": "High / urgent", "value": urgent_tickets, "hint": "Priority SLA queue", "icon": "bi-exclamation-triangle", "href": url_for("support.tickets"), "tone": "bad"},
            {"label": "Resolved cases", "value": values.get("resolved_cnt", 0), "hint": "Closed tickets", "icon": "bi-check2-all", "href": url_for("support.tickets"), "tone": "ok"},
            {"label": "Customers", "value": values.get("cust_cnt", 0), "hint": "Branch shippers", "icon": "bi-people", "href": url_for("customers.index"), "tone": ""},
        ]

    recent_shipments = (
        shipments_q.options(
            joinedload(Shipment.customer),
            joinedload(Shipment.origin_branch),
            joinedload(Shipment.destination_branch),
        )
        .order_by(Shipment.booked_at.desc())
        .limit(6)
        .all()
    )

    # The Super Admin template shows today_admin and discards build_today's
    # result, so do not pay for it there.
    if super_admin:
        today_items = []
    else:
        from app.services.today_service import build_today

        # customer=None: this path is staff only (customers returned
        # above), and build_today reads it only for the CUSTOMER role --
        # touching current_user.customer here was a wasted lazy load.
        today_items = build_today(
            current_user, employee=emp_obj, driver=drv_obj, customer=None
        )
    today_date = datetime.utcnow().strftime("%a, %d %b %Y")

    return render_template(
        "main/dashboard.html",
        is_cust=is_cust,
        branch_name=branch_name,
        today_items=today_items,
        today_admin=today_admin,
        today_date=today_date,
        total_shipments=total_shipments,
        at_booking=at_booking,
        in_transit=in_transit,
        out_for_delivery=out_for_delivery,
        delivered=delivered,
        failed=failed,
        booked_count=booked_count,
        wow_pct=wow_pct,
        wow_hint=wow_hint,
        success_rate=success_rate,
        active_routes=active_routes,
        failed_to_reschedule=failed_to_reschedule,
        spark_total=spark_total,
        spark_transit=spark_transit,
        spark_delivered=spark_delivered,
        spark_failed=spark_failed,
        booking_charts=booking_charts,
        branch_on_time=branch_on_time,
        branch_deliveries=branch_deliveries,
        show_money=show_money,
        revenue_today_paisa=revenue_today_paisa,
        cod_today_paisa=cod_today_paisa,
        row2_cards=row2_cards,
        org=org,
        weekly_activity=weekly_activity,
        recent_shipments=recent_shipments,
        three_demo_bookings=[],
        showcase_entries=[],
    )
