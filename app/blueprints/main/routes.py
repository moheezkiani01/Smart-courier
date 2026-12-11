"""Home and branch/role-scoped dashboard routes.

Every metric, chart, and operational summary is strictly scoped using
app.security.scope so branch staff only see their own branch(es).
"""
from datetime import date, datetime, timedelta
from flask import render_template, redirect, url_for
from flask_login import current_user
from sqlalchemy import or_
from sqlalchemy.orm import selectinload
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

# Invoice money properties walk payments -> refunds; without this the
# dashboard paid one lazy query per invoice plus one per payment
# (128 of 188 statements in the 2026-12-11 QA benchmark).
_INVOICE_MONEY_LOADS = selectinload(Invoice.payments).selectinload(Payment.refunds)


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
        route_ids = [r.id for r in Route.query.filter_by(driver_id=driver.id, is_deleted=False).all()]
        shipment_ids = (
            [
                s.shipment_id
                for s in RouteStop.query.filter(
                    RouteStop.route_id.in_(route_ids), RouteStop.is_deleted == False
                ).all()
            ]
            if route_ids
            else []
        )
        return q.filter(Shipment.id.in_(shipment_ids) if shipment_ids else Shipment.id == -1)
    return scope_by_branch(q, Shipment.origin_branch_id, Shipment.destination_branch_id)


def _build_weekly_activity(shipments_q):
    """Compute real 7-day booking bar chart buckets from Shipment.booked_at."""
    return _build_daily_activity(shipments_q, 7)


def _build_daily_activity(shipments_q, days):
    """Daily booking counts for the last ``days`` days, oldest first.

    Each entry: {"label": weekday, "date": "04 Dec", "value": count}.
    """
    today = datetime.utcnow().date()
    dates = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    daily_counts = {day: 0 for day in dates}
    first_day = datetime.combine(dates[0], datetime.min.time())
    for (booked_at,) in shipments_q.filter(
        Shipment.booked_at >= first_day
    ).with_entities(Shipment.booked_at).all():
        if booked_at and booked_at.date() in daily_counts:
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


def _build_weekly_buckets(shipments_q, days=90):
    """Weekly booking totals for the last ``days`` days (13 week buckets)."""
    today = datetime.utcnow().date()
    start = today - timedelta(days=days - 1)
    first_day = datetime.combine(start, datetime.min.time())
    booked = [
        b.date()
        for (b,) in shipments_q.filter(Shipment.booked_at >= first_day)
        .with_entities(Shipment.booked_at)
        .all()
        if b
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


def _daily_status_history_counts(shipments_q, new_status, days=7):
    """Daily counts of a status change from ShipmentStatusHistory.

    Returns None when no history rows exist in the window, so the caller
    can fall back to counting shipments by booked_at instead.
    """
    today = datetime.utcnow().date()
    dates = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    counts = {day: 0 for day in dates}
    start = datetime.combine(dates[0], datetime.min.time())
    ids = [s[0] for s in shipments_q.with_entities(Shipment.id).all()]
    if not ids:
        return [0] * days
    rows = (
        ShipmentStatusHistory.query.filter(
            ShipmentStatusHistory.shipment_id.in_(ids),
            ShipmentStatusHistory.new_status == new_status,
            ShipmentStatusHistory.changed_at >= start,
            ShipmentStatusHistory.is_deleted == False,
        )
        .with_entities(ShipmentStatusHistory.changed_at)
        .all()
    )
    if not rows:
        return None
    for (changed_at,) in rows:
        if changed_at and changed_at.date() in counts:
            counts[changed_at.date()] += 1
    return [counts[day] for day in dates]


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


def _branch_on_time_rates(shipments_q, days=30, allowed_branch_ids=None):
    """Per destination-branch on-time rate over the last ``days`` days.

    A delivered shipment counts as on time when its delivery date
    (latest DELIVERED status-history entry, else updated_at) is on or
    before its promised date. Only branches with at least one delivered
    shipment with a promised date qualify; top 3 by rate.

    ``allowed_branch_ids`` (None = all, i.e. Super Admin) restricts which
    destination branches may be *shown*. shipments_q alone is not enough:
    it is origin-OR-destination scoped, so a Lahore manager's queue holds
    Lahore->Karachi parcels and the panel used to present a "Karachi"
    rate computed from that partial slice. Branch staff now see only
    their own branch(es) in this panel.
    """
    today = datetime.utcnow().date()
    window_start = today - timedelta(days=days)
    rows = (
        shipments_q.filter(
            Shipment.shipment_status == "DELIVERED",
            Shipment.promised_delivery_date.isnot(None),
        )
        .with_entities(
            Shipment.id,
            Shipment.destination_branch_id,
            Shipment.origin_branch_id,
            Shipment.promised_delivery_date,
            Shipment.updated_at,
        )
        .all()
    )
    if not rows:
        return []
    ids = [r[0] for r in rows]
    delivered_on = {}
    for sid, changed_at in (
        ShipmentStatusHistory.query.filter(
            ShipmentStatusHistory.shipment_id.in_(ids),
            ShipmentStatusHistory.new_status == "DELIVERED",
            ShipmentStatusHistory.is_deleted == False,
        )
        .with_entities(ShipmentStatusHistory.shipment_id, ShipmentStatusHistory.changed_at)
        .all()
    ):
        if changed_at and (sid not in delivered_on or changed_at > delivered_on[sid]):
            delivered_on[sid] = changed_at
    branches = {b.id: b for b in Branch.query.filter_by(is_deleted=False).all()}
    agg = {}
    for sid, dest_id, orig_id, promised, updated in rows:
        stamp = delivered_on.get(sid) or updated
        ddate = stamp.date() if stamp else None
        if ddate is None or ddate < window_start:
            continue
        bid = dest_id or orig_id
        if not bid or (allowed_branch_ids is not None and bid not in allowed_branch_ids):
            continue
        on_time, total = agg.get(bid, (0, 0))
        agg[bid] = (on_time + (1 if ddate <= promised else 0), total + 1)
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


def _branch_delivery_counts(shipments_q, days=30, allowed_branch_ids=None):
    """Delivered-parcel counts per destination branch over the last ``days``
    days (delivery date = latest DELIVERED status-history entry, else
    updated_at). Shown only as a plain count — never as a rate — when no
    branch qualifies for an on-time rate, so the branch panel is not left
    as an empty white box."""
    today = datetime.utcnow().date()
    window_start = today - timedelta(days=days)
    rows = (
        shipments_q.filter(Shipment.shipment_status == "DELIVERED")
        .with_entities(
            Shipment.id,
            Shipment.destination_branch_id,
            Shipment.origin_branch_id,
            Shipment.updated_at,
        )
        .all()
    )
    if not rows:
        return []
    ids = [r[0] for r in rows]
    delivered_on = {}
    for sid, changed_at in (
        ShipmentStatusHistory.query.filter(
            ShipmentStatusHistory.shipment_id.in_(ids),
            ShipmentStatusHistory.new_status == "DELIVERED",
            ShipmentStatusHistory.is_deleted == False,
        )
        .with_entities(ShipmentStatusHistory.shipment_id, ShipmentStatusHistory.changed_at)
        .all()
    ):
        if changed_at and (sid not in delivered_on or changed_at > delivered_on[sid]):
            delivered_on[sid] = changed_at
    branches = {b.id: b for b in Branch.query.filter_by(is_deleted=False).all()}
    agg = {}
    for sid, dest_id, orig_id, updated in rows:
        stamp = delivered_on.get(sid) or updated
        ddate = stamp.date() if stamp else None
        if ddate is None or ddate < window_start:
            continue
        bid = dest_id or orig_id
        if not bid or (allowed_branch_ids is not None and bid not in allowed_branch_ids):
            continue
        agg[bid] = agg.get(bid, 0) + 1
    out = []
    for bid, count in agg.items():
        branch = branches.get(bid)
        if branch:
            out.append({"name": branch.city or branch.name, "count": count})
    out.sort(key=lambda r: -r["count"])
    return out[:3]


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

    total_shipments = shipments_q.count()
    at_booking = shipments_q.filter(
        Shipment.shipment_status.in_(["BOOKED", "PICKUP_ASSIGNED", "PICKED_UP"])
    ).count()
    in_transit = shipments_q.filter(
        Shipment.shipment_status.in_(
            ["IN_TRANSIT", "OUT_FOR_DELIVERY", "AT_ORIGIN_HUB", "AT_DESTINATION_HUB"]
        )
    ).count()
    out_for_delivery = shipments_q.filter_by(shipment_status="OUT_FOR_DELIVERY").count()
    delivered = shipments_q.filter_by(shipment_status="DELIVERED").count()
    failed = shipments_q.filter_by(shipment_status="DELIVERY_FAILED").count()
    weekly_activity = _build_weekly_activity(shipments_q)
    today = date.today()
    now_utc = datetime.utcnow()
    today_start = datetime.combine(today, datetime.min.time())
    tomorrow_start = today_start + timedelta(days=1)

    # ---- Operations Overview metrics (real scoped data only) ----
    # Week-over-week change in bookings: last 7 days vs the prior 7 days.
    last7_booked = shipments_q.filter(Shipment.booked_at >= now_utc - timedelta(days=7)).count()
    prior7_booked = shipments_q.filter(
        Shipment.booked_at >= now_utc - timedelta(days=14),
        Shipment.booked_at < now_utc - timedelta(days=7),
    ).count()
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

    # Today strip (Super Admin only): exactly the four SS1 items, scoped.
    today_admin = None
    if super_admin:
        late_count = shipments_q.filter(
            Shipment.promised_delivery_date.isnot(None),
            Shipment.promised_delivery_date < today,
            Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED", "RETURNED_TO_SENDER"]),
        ).count()
        rescheduled_ids = {
            sid
            for (sid,) in DeliveryAttempt.query.filter_by(outcome="RESCHEDULED", is_deleted=False)
            .with_entities(DeliveryAttempt.shipment_id)
            .all()
        }
        failed_filters = [
            Shipment.shipment_status == "DELIVERY_FAILED",
            or_(
                Shipment.reschedule_status.is_(None),
                Shipment.reschedule_status != "PENDING",
            ),
        ]
        if rescheduled_ids:
            failed_filters.append(~Shipment.id.in_(rescheduled_ids))
        failed_to_reschedule = shipments_q.filter(*failed_filters).count()
        cod_pending = CodHandover.query.filter_by(
            handover_status="PENDING_APPROVAL", is_deleted=False
        ).count()
        pend_ref_q = (
            Refund.query.join(Refund.payment)
            .join(Invoice, Invoice.id == Refund.payment.property.mapper.class_.invoice_id)
            .join(Shipment, Invoice.shipment_id == Shipment.id)
            .filter(Refund.refund_status == "PENDING", Refund.is_deleted == False)
        )
        pending_refunds = pend_ref_q.count()
        today_admin = [
            {"label": "Late parcels", "count": late_count, "url": url_for("shipments.index", status="LATE"), "tone": "bad"},
            {"label": "Failed to reschedule", "count": failed_to_reschedule, "url": url_for("shipments.index", status="DELIVERY_FAILED"), "tone": "warn"},
            {"label": "COD deposits to approve", "count": cod_pending, "url": url_for("finance.handovers", tab="pending"), "tone": "warn"},
            {"label": "Pending refund", "count": pending_refunds, "url": url_for("finance.refunds", tab="pending"), "tone": "info"},
        ]
    else:
        # Other staff roles keep their existing scoped counts for the strip.
        failed_to_reschedule = shipments_q.filter_by(shipment_status="DELIVERY_FAILED").count()

    # Booking chart series: 7 days daily, 30 days daily, 90 days weekly.
    booking_charts = {
        "7": _svg_line_series(_build_daily_activity(shipments_q, 7)),
        "30": _svg_line_series(_build_daily_activity(shipments_q, 30)),
        "90": _svg_line_series(_build_weekly_buckets(shipments_q, 90)),
    }
    booking_charts["7"]["title"] = "Bookings this week"
    booking_charts["7"]["subtitle"] = "Parcels booked per day"
    booking_charts["30"]["title"] = "Bookings this month"
    booking_charts["30"]["subtitle"] = "Parcels booked per day · last 30 days"
    booking_charts["90"]["title"] = "Bookings last 90 days"
    booking_charts["90"]["subtitle"] = "Parcels booked per week · last 90 days"
    booked_count = max(0, total_shipments - delivered - in_transit - failed)

    # KPI sparklines: 7 daily counts per metric.
    spark_total = _sparkline_path([d["value"] for d in _build_daily_activity(shipments_q, 7)])
    spark_transit = _sparkline_path(
        [
            shipments_q.filter(
                Shipment.booked_at >= datetime.combine(d, datetime.min.time()),
                Shipment.booked_at < datetime.combine(d + timedelta(days=1), datetime.min.time()),
                Shipment.shipment_status.in_(
                    ["IN_TRANSIT", "OUT_FOR_DELIVERY", "AT_ORIGIN_HUB", "AT_DESTINATION_HUB"]
                ),
            ).count()
            for d in [today - timedelta(days=i) for i in range(6, -1, -1)]
        ]
    )
    delivered_daily = _daily_status_history_counts(shipments_q, "DELIVERED", 7)
    if delivered_daily is None:
        delivered_daily = [
            shipments_q.filter(
                Shipment.booked_at >= datetime.combine(d, datetime.min.time()),
                Shipment.booked_at < datetime.combine(d + timedelta(days=1), datetime.min.time()),
                Shipment.shipment_status == "DELIVERED",
            ).count()
            for d in [today - timedelta(days=i) for i in range(6, -1, -1)]
        ]
    failed_daily = _daily_status_history_counts(shipments_q, "DELIVERY_FAILED", 7)
    if failed_daily is None:
        failed_daily = [
            shipments_q.filter(
                Shipment.booked_at >= datetime.combine(d, datetime.min.time()),
                Shipment.booked_at < datetime.combine(d + timedelta(days=1), datetime.min.time()),
                Shipment.shipment_status == "DELIVERY_FAILED",
            ).count()
            for d in [today - timedelta(days=i) for i in range(6, -1, -1)]
        ]
    spark_delivered = _sparkline_path(delivered_daily)
    spark_failed = _sparkline_path(failed_daily)

    # Super Admin (ids None) sees every branch; a customer only ever sees
    # their own parcels; branch staff/drivers see only their branch(es).
    panel_branch_ids = None if is_cust else ids
    branch_on_time = _branch_on_time_rates(shipments_q, 30, panel_branch_ids)
    branch_deliveries = _branch_delivery_counts(shipments_q, 30, panel_branch_ids) if not branch_on_time else []

    # Revenue today + COD collected today (Super Admin / Branch Manager /
    # Finance only — other roles do not see money figures). Revenue uses
    # Payment.paid_at, the date the money was actually received.
    show_money = bool(super_admin or is_bm or is_fin)
    revenue_today_paisa = 0
    cod_today_paisa = 0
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
        revenue_today_paisa = sum(p.amount_paisa for p in rev_q.all())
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
        cod_today_paisa = sum(c.amount_paisa for c in cod_q.all())

    # Scoped financial figures
    total_revenue_paisa = 0
    due_paisa = 0
    open_invoices = 0
    cod_collected_paisa = 0
    cod_remitted_paisa = 0
    customer_due_paisa = 0

    if is_cust:
        cid = current_user.customer.id if current_user.customer else -1
        cust_invoices = (
            Invoice.query.filter_by(customer_id=cid, is_deleted=False)
            .options(_INVOICE_MONEY_LOADS)
            .all()
        )
        customer_due_paisa = sum(inv.amount_due_paisa for inv in cust_invoices)
    elif super_admin or is_bm or is_fin:
        inv_q = scope_by_branch(
            Invoice.query.join(Shipment, Invoice.shipment_id == Shipment.id).filter(Invoice.is_deleted == False),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        )
        all_invs = inv_q.options(_INVOICE_MONEY_LOADS).all()
        total_revenue_paisa = sum(
            inv.total_paid_paisa
            for inv in all_invs
            if inv.invoice_status in ("PAID", "PARTIALLY_REFUNDED")
        )
        issued_invs = [inv for inv in all_invs if inv.invoice_status == "ISSUED"]
        open_invoices = len(issued_invs)
        due_paisa = sum(inv.amount_due_paisa for inv in issued_invs)

        cod_coll_q = scope_by_branch(
            CodCollection.query.join(Shipment, CodCollection.shipment_id == Shipment.id).filter(
                CodCollection.collection_status == "COLLECTED",
                CodCollection.is_deleted == False,
            ),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        )
        cod_collected_paisa = sum(c.amount_paisa for c in cod_coll_q.all())

        cod_remit_q = scope_by_branch(
            CodRemittance.query.join(CodCollection, CodRemittance.cod_collection_id == CodCollection.id)
            .join(Shipment, CodCollection.shipment_id == Shipment.id)
            .filter(CodRemittance.remittance_status == "COMPLETED", CodRemittance.is_deleted == False),
            Shipment.origin_branch_id,
            Shipment.destination_branch_id,
        )
        cod_remitted_paisa = sum(r.amount_paisa for r in cod_remit_q.all())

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
    open_tickets = tickets_q.count()
    urgent_tickets = tickets_q.filter(SupportTicket.priority.in_(["HIGH", "URGENT"])).count()

    # Operations counters: branch-scoped for staff, own-work for a driver
    # (the "routes active" KPI hint used to show a driver the whole branch).
    if is_cust:
        active_routes = 0
        pending_pickups = 0
    elif is_driver:
        _emp = getattr(current_user, "employee", None)
        _drv = _emp.driver_profile if _emp else None
        if _drv:
            active_routes = Route.query.filter(
                Route.driver_id == _drv.id,
                Route.route_status.in_(["PLANNED", "ACTIVE", "IN_PROGRESS"]),
                Route.is_deleted == False,
            ).count()
            pending_pickups = (
                PickupRequest.query.join(
                    PickupAssignment, PickupAssignment.pickup_request_id == PickupRequest.id
                )
                .filter(
                    PickupAssignment.driver_id == _drv.id,
                    PickupAssignment.is_deleted == False,
                    PickupRequest.pickup_status == "PENDING",
                    PickupRequest.is_deleted == False,
                )
                .count()
            )
        else:
            active_routes = 0
            pending_pickups = 0
    else:
        active_routes = scope_by_branch(
            Route.query.filter(Route.route_status.in_(["PLANNED", "ACTIVE", "IN_PROGRESS"]), Route.is_deleted == False),
            Route.branch_id,
        ).count()
        pending_pickups = scope_by_branch(
            PickupRequest.query.join(Shipment, PickupRequest.shipment_id == Shipment.id).filter(
                PickupRequest.pickup_status == "PENDING",
                PickupRequest.is_deleted == False,
            ),
            Shipment.origin_branch_id,
        ).count()

    # Organization at a glance (Super Admin / Branch Manager, exactly 8 tiles)
    org = None
    if not is_cust and not is_driver and (super_admin or is_bm):
        pend_ref_q = (
            Refund.query.join(Refund.payment)
            .join(Invoice, Invoice.id == Refund.payment.property.mapper.class_.invoice_id)
            .join(Shipment, Invoice.shipment_id == Shipment.id)
            .filter(Refund.refund_status == "PENDING", Refund.is_deleted == False)
        )
        if not super_admin:
            pend_ref_q = scope_by_branch(pend_ref_q, Shipment.origin_branch_id, Shipment.destination_branch_id)
        org = {
            "branches": Branch.query.filter(Branch.is_deleted == False, _in(Branch.id)).count(),
            "hubs": Hub.query.filter(Hub.is_deleted == False, _in(Hub.branch_id)).count(),
            "zones": db.session.query(BranchZone.zone_id)
            .filter(BranchZone.is_deleted == False, _in(BranchZone.branch_id))
            .distinct()
            .count(),
            "staff": Employee.query.filter(Employee.is_deleted == False, _in(Employee.primary_branch_id)).count(),
            "customers": (
                Customer.query.filter_by(is_deleted=False).count()
                if super_admin
                else shipments_q.with_entities(Shipment.customer_id).distinct().count()
            ),
            "vehicles": Vehicle.query.filter(Vehicle.is_deleted == False, _in(Vehicle.branch_id)).count(),
            "pending_pickups": pending_pickups,
            "pending_refunds": pend_ref_q.count(),
        }

    # Build Row 2 KPI cards (always 4 uniform cards for every role)
    row2_cards = []
    if is_cust:
        row2_cards = [
            {"label": "Balance due", "value": paisa_to_pkr(customer_due_paisa), "hint": "Unpaid invoices", "icon": "bi-receipt", "href": url_for("finance.invoices"), "tone": ""},
            {"label": "My tickets", "value": open_tickets, "hint": "Open requests", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": ""},
            {"label": "Rate calculator", "value": "Estimate", "hint": "Get a price quote", "icon": "bi-calculator", "href": url_for("catalog.calculator"), "tone": ""},
            {"label": "Track a parcel", "value": "Track", "hint": "Use your tracking number", "icon": "bi-geo-alt", "href": url_for("tracking.search"), "tone": ""},
        ]
    elif super_admin or is_bm or is_fin:
        row2_cards = [
            {"label": "Paid revenue", "value": paisa_to_pkr(total_revenue_paisa), "hint": f"{open_invoices} open · {paisa_to_pkr(due_paisa)} due", "icon": "bi-cash-stack", "href": url_for("finance.invoices"), "tone": ""},
            {"label": "COD collected", "value": paisa_to_pkr(cod_collected_paisa), "hint": f"{paisa_to_pkr(cod_remitted_paisa)} remitted", "icon": "bi-wallet2", "href": url_for("finance.cod_summary") if (super_admin or is_fin) else url_for("finance.invoices"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
            {"label": "Active routes", "value": active_routes, "hint": f"{pending_pickups} pickups pending", "icon": "bi-signpost-2", "href": url_for("dispatch.routes") if not is_fin else url_for("shipments.index"), "tone": ""},
        ]
    elif is_driver:
        drv = current_user.employee.driver_profile if (hasattr(current_user, "employee") and current_user.employee) else None
        drv_route_ids = [r.id for r in Route.query.filter_by(driver_id=drv.id, is_deleted=False).all()] if drv else []
        pending_stops = RouteStop.query.filter(RouteStop.route_id.in_(drv_route_ids), RouteStop.completed_at.is_(None), RouteStop.is_deleted == False).count() if drv_route_ids else 0
        done_stops = RouteStop.query.filter(RouteStop.route_id.in_(drv_route_ids), RouteStop.completed_at.isnot(None), RouteStop.is_deleted == False).count() if drv_route_ids else 0
        drv_cod = sum(c.amount_paisa for c in CodCollection.query.filter_by(collected_by_driver_id=drv.id, collection_status="COLLECTED", is_deleted=False).all()) if drv else 0
        row2_cards = [
            {"label": "Pending stops", "value": pending_stops, "hint": f"{done_stops} stops completed", "icon": "bi-geo-alt", "href": url_for("drivers.my_runs"), "tone": ""},
            {"label": "COD collected", "value": paisa_to_pkr(drv_cod), "hint": "Pending handover", "icon": "bi-cash-coin", "href": url_for("drivers.my_runs"), "tone": ""},
            {"label": "My routes", "value": len(drv_route_ids), "hint": "Assigned delivery runs", "icon": "bi-truck", "href": url_for("drivers.my_runs"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
        ]
    elif is_hub:
        hub_ids = [h.id for h in scope_by_branch(Hub.query.filter_by(is_deleted=False), Hub.branch_id).all()]
        at_hub = shipments_q.filter(Shipment.shipment_status.in_(["AT_ORIGIN_HUB", "AT_DESTINATION_HUB"])).count()
        transfers_cnt = HubTransfer.query.filter(
            HubTransfer.transfer_status == "IN_TRANSIT",
            or_(HubTransfer.from_hub_id.in_(hub_ids), HubTransfer.to_hub_id.in_(hub_ids)) if hub_ids else db.false(),
        ).count()
        scans_cnt = ShipmentScan.query.filter(ShipmentScan.hub_id.in_(hub_ids), ShipmentScan.is_deleted == False).count() if hub_ids else 0
        row2_cards = [
            {"label": "At sorting hubs", "value": at_hub, "hint": "Origin & destination", "icon": "bi-building", "href": url_for("hubs.transfers"), "tone": ""},
            {"label": "Hub transfers", "value": transfers_cnt, "hint": "Linehaul in transit", "icon": "bi-arrow-left-right", "href": url_for("hubs.transfers"), "tone": ""},
            {"label": "Hub scans", "value": scans_cnt, "hint": "Recorded hub scans", "icon": "bi-upc-scan", "href": url_for("shipments.index"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
        ]
    elif is_disp:
        ready_disp = shipments_q.filter_by(shipment_status="AT_DESTINATION_HUB").count()
        veh_cnt = Vehicle.query.filter(Vehicle.is_deleted == False, _in(Vehicle.branch_id)).count()
        row2_cards = [
            {"label": "Active routes", "value": active_routes, "hint": f"{ready_disp} ready for dispatch", "icon": "bi-signpost-2", "href": url_for("dispatch.routes"), "tone": ""},
            {"label": "Pending pickups", "value": pending_pickups, "hint": "Awaiting assignment", "icon": "bi-clock-history", "href": url_for("shipments.index"), "tone": ""},
            {"label": "Fleet vehicles", "value": veh_cnt, "hint": "Branch fleet", "icon": "bi-truck-front", "href": url_for("dispatch.vehicles"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
        ]
    elif is_ba:
        cust_cnt = scope_customers(Customer.query.filter_by(is_deleted=False)).count()
        row2_cards = [
            {"label": "Pending pickups", "value": pending_pickups, "hint": "Scheduled collections", "icon": "bi-clock-history", "href": url_for("shipments.index"), "tone": ""},
            {"label": "Customers", "value": cust_cnt, "hint": "Branch customers", "icon": "bi-people", "href": url_for("customers.index"), "tone": ""},
            {"label": "Rate calculator", "value": "Estimate", "hint": "Check PKR tariffs", "icon": "bi-calculator", "href": url_for("catalog.calculator"), "tone": ""},
            {"label": "Open tickets", "value": open_tickets, "hint": f"{urgent_tickets} high / urgent", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
        ]
    else:
        # Support Agent / fallback
        resolved_cnt = scope_tickets(
            SupportTicket.query.filter(
                SupportTicket.ticket_status.in_(["RESOLVED", "CLOSED"]),
                SupportTicket.is_deleted == False,
            )
        ).count()
        cust_cnt = scope_customers(Customer.query.filter_by(is_deleted=False)).count()
        row2_cards = [
            {"label": "Open tickets", "value": open_tickets, "hint": "Active support queue", "icon": "bi-headset", "href": url_for("support.tickets"), "tone": "warn"},
            {"label": "High / urgent", "value": urgent_tickets, "hint": "Priority SLA queue", "icon": "bi-exclamation-triangle", "href": url_for("support.tickets"), "tone": "bad"},
            {"label": "Resolved cases", "value": resolved_cnt, "hint": "Closed tickets", "icon": "bi-check2-all", "href": url_for("support.tickets"), "tone": "ok"},
            {"label": "Customers", "value": cust_cnt, "hint": "Branch shippers", "icon": "bi-people", "href": url_for("customers.index"), "tone": ""},
        ]

    three_demo_bookings = []
    showcase_entries = []
    if is_cust and current_user.email == "demo.merchant@smartcourier.pk":
        from app.services.three_bookings_service import get_three_bookings

        three_demo_bookings = get_three_bookings()
        if not three_demo_bookings:
            from app.services.showcase_service import get_showcase_entries

            showcase_entries = get_showcase_entries()

    recent_shipments = shipments_q.order_by(Shipment.booked_at.desc()).limit(6).all()

    from app.services.today_service import build_today

    emp_obj = getattr(current_user, "employee", None)
    drv_obj = emp_obj.driver_profile if emp_obj else None
    cust_obj = getattr(current_user, "customer", None)
    today_items = build_today(current_user, employee=emp_obj, driver=drv_obj, customer=cust_obj)
    today_date = datetime.utcnow().strftime("%a, %d %b %Y")

    if is_cust:
        # ---- Customer dashboard ("My Parcels") ----
        cid = current_user.customer.id if current_user.customer else -1
        cust_obj = getattr(current_user, "customer", None)
        first_name = ((cust_obj.full_name if cust_obj else None) or current_user.full_name or "there").split()[0]
        active_q = shipments_q.filter(
            Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED", "RETURNED_TO_SENDER"])
        )
        active_count = active_q.count()
        arriving_today = shipments_q.filter(
            Shipment.promised_delivery_date == today,
            Shipment.shipment_status.notin_(["DELIVERED", "CANCELLED"]),
        ).count()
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
        unpaid_invoices = (
            Invoice.query.filter_by(customer_id=cid, invoice_status="ISSUED", is_deleted=False)
            .options(_INVOICE_MONEY_LOADS)
            .order_by(Invoice.due_at.asc())
            .all()
        )
        balance_due_paisa = sum(inv.amount_due_paisa for inv in unpaid_invoices)
        earliest_due = unpaid_invoices[0].due_at if unpaid_invoices else None
        customer_parcels = []
        for s in active_q.order_by(Shipment.booked_at.desc()).limit(5).all():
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
        three_demo_bookings=three_demo_bookings,
        showcase_entries=showcase_entries,
    )
