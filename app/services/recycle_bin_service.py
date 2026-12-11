"""Recycle Bin service — one registry for every soft-deletable entity.

Every business model uses ``AuditMixin`` (``is_deleted`` / ``deleted_at`` /
``deleted_by``), so "delete" anywhere in the app is really a soft delete.
This module is the single source of truth for the admin Recycle Bin:

* ``RECYCLE_BIN_REGISTRY`` — every user-facing entity type that can be
  soft-deleted, with its human-readable label, display name and detail.
* ``list_deleted`` / ``total_count`` — what the bin page shows.
* ``find_blockers`` — foreign-key references that would stop a permanent
  delete, named per table, *before* anything is attempted.
* ``find_cascade_targets`` — rows the ORM would delete alongside the item,
  shown on the confirm page so the admin knows the blast radius.
* ``restore_item`` / ``permanently_delete`` — the two actions, both writing
  an AuditLog entry. Permanent delete never raises to the caller: it
  returns ``(ok, blockers, error)`` and the route turns that into a flash
  message instead of a 500 page.

Excluded on purpose: ``AuditLog`` (append-only security trail — deleting
audit rows would destroy the trail) and ``AppSetting`` (system
configuration, never user-deleted). Everything else that carries
``AuditMixin`` is in the registry, so anything soft-deleted by any
existing or future path appears in the bin automatically.
"""

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.auth import LoginSession, Permission, Role, RolePermission, User, UserRole
from app.models.catalog import (
    Customer,
    CustomerAddress,
    CustomerContact,
    PackagingType,
    ParcelCategory,
    RateCard,
    RateCardRule,
    RecipientAddress,
    RecipientProfile,
    SeasonalSurcharge,
    ServiceType,
)
from app.models.dispatch import (
    DeliveryAttempt,
    DeliveryException,
    DeliveryProof,
    Driver,
    HubTransfer,
    Route,
    RouteStop,
    ShipmentScan,
    TrackingEvent,
    Vehicle,
    VehicleAssignment,
)
from app.models.finance import (
    CodCollection,
    CodHandover,
    CodHandoverItem,
    CodRemittance,
    Discount,
    Invoice,
    InvoiceItem,
    Payment,
    Refund,
    ShipmentDiscount,
)
from app.models.organization import Branch, BranchZone, Employee, EmployeeBranch, Hub, ServiceZone
from app.models.shipments import (
    PickupAssignment,
    PickupRequest,
    Shipment,
    ShipmentAddress,
    ShipmentDocument,
    ShipmentItem,
    ShipmentService,
    ShipmentStatusHistory,
)
from app.models.support import (
    CannedReply,
    CustomerFeedback,
    Notification,
    NotificationTemplate,
    SupportTicket,
    TicketMessage,
)
from app.services.audit_service import log_audit

# Columns that must never appear in a snapshot / audit payload.
SENSITIVE_COLUMNS = {"password_hash", "delivery_otp_hash", "document_blob", "session_hash"}

PER_PAGE = 20


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------
def _attr(obj, path, default=None):
    """Safely resolve a dotted attribute path (``user.full_name``)."""
    cur = obj
    for part in path.split("."):
        if cur is None:
            return default
        cur = getattr(cur, part, None)
    return cur if cur not in (None, "") else default


def _first(obj, *fields):
    for field in fields:
        value = _attr(obj, field)
        if value not in (None, ""):
            return value
    return None


def _pkr(paisa):
    try:
        return f"Rs. {int(paisa) / 100:,.2f}"
    except (TypeError, ValueError):
        return "—"


def _user_name(user_id):
    if not user_id:
        return None
    user = db.session.get(User, user_id)
    return user.full_name if user else None


def _shipment_tracking(shipment_id):
    if not shipment_id:
        return None
    shipment = db.session.get(Shipment, shipment_id)
    return shipment.tracking_number if shipment else None


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------
def _e(key, label, model, fields=(), display=None, detail=None, endpoint=None):
    return {
        "key": key,
        "label": label,
        "model": model,
        "fields": fields,
        "display": display,
        "detail": detail,
        "endpoint": endpoint,
    }


RECYCLE_BIN_REGISTRY = [
    # --- Identity & access ---
    _e("user", "User", User, ("full_name", "email"),
       detail=lambda o: o.email, endpoint="admin.users"),
    _e("role", "Role", Role, ("name", "code")),
    _e("permission", "Permission", Permission, ("code",)),
    _e("user_role", "User Role", UserRole,
       display=lambda o: f"{_user_name(o.user_id) or 'User #' + str(o.user_id)} as "
                         f"{(_attr(o, 'role.name') or o.role_id)}"),
    _e("role_permission", "Role Permission", RolePermission,
       display=lambda o: f"{(_attr(o, 'role.name') or o.role_id)} → "
                         f"{(_attr(o, 'permission.code') or o.permission_id)}"),
    _e("login_session", "Login Session", LoginSession,
       display=lambda o: f"Login session for {_user_name(o.user_id) or 'user #' + str(o.user_id)}",
       detail=lambda o: (o.ip_hint or "—")),
    # --- Organisation ---
    _e("branch", "Branch", Branch, ("name", "code"),
       detail=lambda o: f"{o.code} · {o.city}", endpoint="admin.branches"),
    _e("hub", "Hub", Hub, ("name", "code"),
       detail=lambda o: f"{o.code} · {(_attr(o, 'branch.name') or '')}".strip(" ·"),
       endpoint="admin.hubs"),
    _e("employee", "Employee", Employee,
       display=lambda o: f"{_attr(o, 'user.full_name') or 'Employee'} "
                         f"({o.employee_no}) — {o.job_title}"),
    _e("employee_branch", "Employee Branch", EmployeeBranch,
       display=lambda o: f"{_attr(o, 'employee.user.full_name') or 'Employee'} @ "
                         f"{_attr(o, 'branch.name') or 'Branch'}"),
    _e("service_zone", "Service Zone", ServiceZone, ("name", "code"),
       detail=lambda o: f"{o.code} · {o.city}"),
    _e("branch_zone", "Branch Zone", BranchZone,
       display=lambda o: f"{_attr(o, 'branch.name') or 'Branch'} — "
                         f"{_attr(o, 'zone.name') or 'Zone'}"),
    # --- Customers ---
    _e("customer", "Customer", Customer, ("full_name", "customer_code"),
       detail=lambda o: f"{o.customer_code} · {o.phone}", endpoint="customers.index"),
    _e("customer_contact", "Customer Contact", CustomerContact, ("name",)),
    _e("customer_address", "Customer Address", CustomerAddress,
       display=lambda o: f"{o.label or 'Address'} — {o.line1}, {o.city}"),
    _e("recipient_profile", "Recipient Profile", RecipientProfile, ("name",)),
    _e("recipient_address", "Recipient Address", RecipientAddress,
       display=lambda o: f"{o.line1}, {o.city}"),
    # --- Catalog / pricing ---
    _e("service_type", "Service Type", ServiceType, ("name", "code")),
    _e("parcel_category", "Parcel Category", ParcelCategory, ("name", "code")),
    _e("packaging_type", "Packaging Type", PackagingType, ("name", "code")),
    _e("rate_card", "Rate Card", RateCard,
       display=lambda o: f"Rate card #{o.id} — "
                         f"{_attr(db.session.get(ServiceType, o.service_type_id), 'name') or ''} "
                         f"{_attr(db.session.get(ServiceZone, o.origin_zone_id), 'code') or ''}→"
                         f"{_attr(db.session.get(ServiceZone, o.destination_zone_id), 'code') or ''}".strip()),
    _e("rate_card_rule", "Rate Card Rule", RateCardRule,
       display=lambda o: f"Rule #{o.id} — {o.min_weight_grams}–{o.max_weight_grams}g"),
    _e("seasonal_surcharge", "Seasonal Surcharge", SeasonalSurcharge, ("name",)),
    # --- Shipments ---
    _e("shipment", "Shipment", Shipment, ("tracking_number",),
       detail=lambda o: f"{_attr(o, 'customer.full_name') or ''} · "
                        f"{o.shipment_status}".strip(" ·"),
       endpoint="shipments.index"),
    _e("shipment_item", "Shipment Item", ShipmentItem, ("description",),
       detail=lambda o: _shipment_tracking(o.shipment_id)),
    _e("shipment_address", "Shipment Address", ShipmentAddress,
       display=lambda o: f"{o.person_name} ({o.address_role}, {o.city})",
       detail=lambda o: _shipment_tracking(o.shipment_id)),
    _e("shipment_service", "Shipment Service", ShipmentService,
       display=lambda o: f"Service quote for {_shipment_tracking(o.shipment_id) or 'shipment'}",
       detail=lambda o: _pkr(o.total_paisa)),
    _e("shipment_document", "Shipment Document", ShipmentDocument, ("original_filename",),
       detail=lambda o: _shipment_tracking(o.shipment_id)),
    _e("pickup_request", "Pickup Request", PickupRequest,
       display=lambda o: f"Pickup for {_shipment_tracking(o.shipment_id) or 'shipment'}",
       detail=lambda o: o.pickup_status),
    _e("pickup_assignment", "Pickup Assignment", PickupAssignment,
       display=lambda o: f"Pickup #{o.pickup_request_id} → "
                         f"{_attr(o, 'employee.user.full_name') or 'staff'}"),
    _e("shipment_status_history", "Status History", ShipmentStatusHistory,
       display=lambda o: f"{_shipment_tracking(o.shipment_id) or 'Shipment'} → {o.new_status}"),
    # --- Finance ---
    _e("invoice", "Invoice", Invoice, ("invoice_number",),
       detail=lambda o: f"{_pkr(o.total_paisa)} · {o.invoice_status}",
       endpoint="finance.invoices"),
    _e("invoice_item", "Invoice Item", InvoiceItem, ("description",),
       detail=lambda o: _attr(db.session.get(Invoice, o.invoice_id), "invoice_number")),
    _e("payment", "Payment", Payment,
       display=lambda o: o.reference_code or f"Payment #{o.id}",
       detail=lambda o: f"{_pkr(o.amount_paisa)} · {o.payment_status}"),
    _e("cod_collection", "COD Collection", CodCollection,
       display=lambda o: f"COD {_pkr(o.amount_paisa)} — "
                         f"{_shipment_tracking(o.shipment_id) or 'shipment'}",
       detail=lambda o: o.collection_status),
    _e("cod_remittance", "COD Remittance", CodRemittance, ("reference_code",),
       detail=lambda o: f"{_pkr(o.amount_paisa)} · {o.remittance_status}"),
    _e("cod_handover", "COD Handover", CodHandover, ("handover_number",),
       detail=lambda o: f"{_pkr(o.total_paisa)} · {o.handover_status}"),
    _e("cod_handover_item", "COD Handover Item", CodHandoverItem,
       display=lambda o: f"Item of {_attr(db.session.get(CodHandover, o.handover_id), 'handover_number') or 'handover'}",
       detail=lambda o: _pkr(o.amount_paisa)),
    _e("refund", "Refund", Refund,
       display=lambda o: o.reference_code or f"Refund #{o.id}",
       detail=lambda o: f"{_pkr(o.amount_paisa)} · {o.refund_status}"),
    _e("discount", "Discount", Discount, ("code",)),
    _e("shipment_discount", "Shipment Discount", ShipmentDiscount,
       display=lambda o: f"Discount on {_shipment_tracking(o.shipment_id) or 'shipment'}",
       detail=lambda o: _pkr(o.applied_amount_paisa)),
    # --- Dispatch ---
    _e("route", "Route", Route, ("route_code",),
       detail=lambda o: f"{o.route_date} · {o.route_status}",
       endpoint="dispatch.routes"),
    _e("route_stop", "Route Stop", RouteStop,
       display=lambda o: f"Stop #{o.stop_sequence} on "
                         f"{_attr(db.session.get(Route, o.route_id), 'route_code') or 'route'}",
       detail=lambda o: _shipment_tracking(o.shipment_id)),
    _e("hub_transfer", "Hub Transfer", HubTransfer,
       display=lambda o: f"Transfer {_attr(db.session.get(Hub, o.from_hub_id), 'name') or '?'} → "
                         f"{_attr(db.session.get(Hub, o.to_hub_id), 'name') or '?'}",
       detail=lambda o: _shipment_tracking(o.shipment_id)),
    _e("shipment_scan", "Shipment Scan", ShipmentScan,
       display=lambda o: f"Scan {_shipment_tracking(o.shipment_id) or 'shipment'} — {o.scan_code}"),
    _e("tracking_event", "Tracking Event", TrackingEvent,
       display=lambda o: f"{_shipment_tracking(o.shipment_id) or 'Shipment'} — {o.event_code}"),
    _e("delivery_attempt", "Delivery Attempt", DeliveryAttempt,
       display=lambda o: f"Attempt on {_shipment_tracking(o.shipment_id) or 'shipment'}",
       detail=lambda o: o.outcome),
    _e("delivery_proof", "Delivery Proof", DeliveryProof,
       display=lambda o: f"Proof for {_shipment_tracking(o.shipment_id) or 'shipment'}",
       detail=lambda o: o.received_by_name),
    _e("delivery_exception", "Delivery Exception", DeliveryException,
       display=lambda o: f"Exception on {_shipment_tracking(o.shipment_id) or 'shipment'}",
       detail=lambda o: o.exception_code),
    _e("vehicle", "Vehicle", Vehicle, ("plate_number",),
       detail=lambda o: o.vehicle_type, endpoint="dispatch.vehicles"),
    _e("driver", "Driver", Driver,
       display=lambda o: f"{_attr(o, 'employee.user.full_name') or 'Driver'}",
       detail=lambda o: f"Licence {o.license_number}"),
    _e("vehicle_assignment", "Vehicle Assignment", VehicleAssignment,
       display=lambda o: f"{_attr(db.session.get(Vehicle, o.vehicle_id), 'plate_number') or 'Vehicle'} → "
                         f"{_attr(db.session.get(Driver, o.driver_id), 'employee.user.full_name') or 'driver'}"),
    # --- Support ---
    _e("support_ticket", "Support Ticket", SupportTicket, ("ticket_number",),
       detail=lambda o: o.subject, endpoint="support.tickets"),
    _e("ticket_message", "Ticket Message", TicketMessage,
       display=lambda o: f"Message on {_attr(db.session.get(SupportTicket, o.ticket_id), 'ticket_number') or 'ticket'}",
       detail=lambda o: (o.body or "")[:60]),
    _e("notification", "Notification", Notification, ("subject",)),
    _e("notification_template", "Notification Template", NotificationTemplate, ("code",)),
    _e("customer_feedback", "Customer Feedback", CustomerFeedback,
       display=lambda o: f"Feedback on {_shipment_tracking(o.shipment_id) or 'shipment'}",
       detail=lambda o: f"{o.rating}/5 stars"),
    _e("canned_reply", "Canned Reply", CannedReply, ("title",)),
]

REGISTRY_BY_KEY = {entry["key"]: entry for entry in RECYCLE_BIN_REGISTRY}
_TABLE_TO_ENTRY = {entry["model"].__tablename__: entry for entry in RECYCLE_BIN_REGISTRY}


# ---------------------------------------------------------------------------
# Display / lookup
# ---------------------------------------------------------------------------
def display_name(entry, obj):
    """Human-readable name for one deleted row (never raises)."""
    try:
        if entry.get("display"):
            name = entry["display"](obj)
            if name:
                return name
        name = _first(obj, *entry.get("fields", ()))
        if name:
            return str(name)
    except Exception:
        pass
    return f"{entry['label']} #{obj.id}"


def display_detail(entry, obj):
    """Short subtitle for one deleted row (may be empty)."""
    try:
        if entry.get("detail"):
            return entry["detail"](obj) or ""
    except Exception:
        pass
    return ""


def get_entry(type_key):
    return REGISTRY_BY_KEY.get(type_key)


def find_deleted(type_key, obj_id):
    """Return ``(entry, obj)`` for a soft-deleted row, or ``(None, None)``."""
    entry = get_entry(type_key)
    if entry is None:
        return None, None
    obj = entry["model"].query.filter_by(id=obj_id, is_deleted=True).first()
    return entry, obj


def _deleted_by_names(objs):
    """Map deleted_by user ids to display names with a single query."""
    ids = {o.deleted_by for o in objs if o.deleted_by}
    names = {}
    if ids:
        for user in User.query.filter(User.id.in_(ids)).all():
            names[user.id] = user.full_name or user.email
    return names


def type_counts():
    """``{type_key: count}`` of soft-deleted rows, for the filter pills.

    ONE SQL statement for the whole registry: a ``UNION ALL`` of per-table
    ``COUNT`` aggregates. The badge in the sidebar runs this on every Super
    Admin page render, and the previous loop sent one ``COUNT`` per
    registered type (58 round trips), which dominated page time against a
    remote database. Each branch is an aggregate without ``GROUP BY``, so
    every type returns a row even when its count is zero, and the shape is
    portable across SQLite and PostgreSQL (no dialect-specific functions;
    the type key is an explicitly-typed string literal so PostgreSQL does
    not have to infer the union column type). No caching: the count is
    always live.
    """
    branches = [
        sa.select(
            sa.literal(entry["key"], sa.String()).label("type_key"),
            sa.func.count().label("deleted_count"),
        )
        .select_from(entry["model"].__table__)
        .where(entry["model"].__table__.c.is_deleted == sa.true())
        for entry in RECYCLE_BIN_REGISTRY
    ]
    rows = db.session.execute(sa.union_all(*branches)).all()
    counts = {entry["key"]: 0 for entry in RECYCLE_BIN_REGISTRY}
    counts.update({row.type_key: row.deleted_count for row in rows})
    return counts


def total_count():
    """Total soft-deleted rows across every registered type.

    Sums :func:`type_counts`, so the sidebar badge costs the same single
    ``UNION ALL`` statement and can never disagree with the filter pills.
    """
    return sum(type_counts().values())


def list_deleted(type_key=None, search=None, page=1, per_page=PER_PAGE):
    """All soft-deleted rows, newest first, with type/search filters.

    Returns ``(items, total, total_pages)`` where each item is a dict with
    keys: entry, obj, name, detail, deleted_by, deleted_at.
    """
    if type_key:
        entry = get_entry(type_key)
        entries = [entry] if entry else []
    else:
        # One UNION ALL count first, then query only the types that actually
        # hold deleted rows. Most of the 58 tables are empty in the bin, so
        # this replaces 58 per-table SELECTs with 1 + (non-empty types).
        counts = type_counts()
        entries = [e for e in RECYCLE_BIN_REGISTRY if counts[e["key"]]]
    rows = []
    for entry in entries:
        rows.extend(
            (entry, obj)
            for obj in entry["model"]
            .query.filter_by(is_deleted=True)
            .order_by(
                entry["model"].deleted_at.desc(),
                entry["model"].id.desc(),
            )
            .all()
        )
    # Newest deleted first; rows without a deleted_at stamp go last. Sorting
    # the rows before building display strings keeps the exact order the
    # items had before (same key, same stable sort over the same sequence).
    rows.sort(key=lambda r: r[1].deleted_at or datetime.min, reverse=True)

    if search:
        # Search matches on the rendered name/detail, so every row has to
        # be rendered before it can be filtered.
        items = _display_items(rows)
        needle = search.strip().lower()
        items = [
            item
            for item in items
            if needle in item["name"].lower()
            or needle in item["entry"]["label"].lower()
            or needle in (item["detail"] or "").lower()
            or needle == str(item["obj"].id)
        ]
        total = len(items)
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = max(1, min(page, total_pages))
        start = (page - 1) * per_page
        return items[start : start + per_page], total, total_pages

    # No search: paginate first and render display strings only for the
    # page being shown. Display helpers lazy-load related rows (customer,
    # branch, tracking number, ...), so rendering the whole bin to show 20
    # rows was the other half of the bin page's cost.
    total = len(rows)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    start = (page - 1) * per_page
    return _display_items(rows[start : start + per_page]), total, total_pages


def _prime_display_lookups(objs):
    """Batch-load the two lookups display helpers repeat most.

    ``_shipment_tracking`` and ``_user_name`` do a ``session.get`` per row,
    which is a query per distinct shipment/user. Loading those ids with one
    ``IN`` query each puts them in the session identity map, so the later
    ``session.get`` calls (and many-to-one lazy loads to the same rows)
    cost nothing. Other display relations (branch, customer, role, ...)
    stay lazy: without a search they are bounded by the page size.
    """
    for model, attr in ((Shipment, "shipment_id"), (User, "user_id")):
        ids = {getattr(o, attr, None) for o in objs} - {None}
        if ids:
            model.query.filter(model.id.in_(ids)).all()


def _display_items(rows):
    """Render ``(entry, obj)`` rows into bin-page item dicts."""
    objs = [obj for _entry, obj in rows]
    _prime_display_lookups(objs)
    by_names = _deleted_by_names(objs)
    return [
        {
            "entry": entry,
            "obj": obj,
            "name": display_name(entry, obj),
            "detail": display_detail(entry, obj),
            "deleted_by": by_names.get(obj.deleted_by, "System"),
            "deleted_at": obj.deleted_at,
        }
        for entry, obj in rows
    ]


# ---------------------------------------------------------------------------
# Foreign-key blockers & cascade preview
# ---------------------------------------------------------------------------
def _orm_delete_cascade_tables(model):
    """Tables the ORM deletes automatically when ``model`` is hard-deleted."""
    covered = set()
    for rel in sa.inspect(model).relationships:
        cascade = rel.cascade or set()
        if "delete" in cascade or "delete-orphan" in cascade:
            covered.add(rel.mapper.class_.__tablename__)
    return covered


def _incoming_fks(table_name):
    """All (referencing table, fk dict) pairs pointing at ``table_name``."""
    inspector = sa.inspect(db.engine)
    found = []
    for other_table in inspector.get_table_names():
        for fk in inspector.get_foreign_keys(other_table):
            if fk.get("referred_table") == table_name:
                found.append((other_table, fk))
    return found


def find_blockers(entry, obj):
    """Rows that still reference ``obj`` and would stop a hard delete.

    Returns a list of ``{"label", "table", "column", "count"}``. FKs the
    database resolves itself (``ondelete=CASCADE`` / ``SET NULL``) and rows
    the ORM deletes via a delete-cascade relationship are NOT blockers.
    """
    model = entry["model"]
    covered_tables = _orm_delete_cascade_tables(model)
    blockers = []
    for table_name, fk in _incoming_fks(model.__tablename__):
        if (fk.get("options") or {}).get("ondelete") in ("CASCADE", "SET NULL"):
            continue
        if table_name in covered_tables:
            continue
        ref_entry = _TABLE_TO_ENTRY.get(table_name)
        constrained = fk.get("constrained_columns") or []
        if not constrained:
            continue
        column = constrained[0]
        if ref_entry is not None:
            attr = getattr(ref_entry["model"], column, None)
            if attr is None:
                continue
            count = ref_entry["model"].query.filter(attr == obj.id).count()
            label = ref_entry["label"]
        else:
            # A referencing table outside the registry (should not happen
            # for business tables) — count it raw rather than ignoring it.
            table = db.metadata.tables.get(table_name)
            if table is None or column not in table.c:
                continue
            count = db.session.query(table).filter(table.c[column] == obj.id).count()
            label = table_name.replace("_", " ").title()
        if count:
            blockers.append(
                {
                    "label": label,
                    "table": table_name,
                    "column": column,
                    "count": count,
                }
            )
    return blockers


def find_cascade_targets(entry, obj):
    """Rows the ORM would hard-delete together with ``obj`` (confirm page)."""
    model = entry["model"]
    targets = []
    for rel in sa.inspect(model).relationships:
        cascade = rel.cascade or set()
        if "delete" not in cascade and "delete-orphan" not in cascade:
            continue
        try:
            related = getattr(obj, rel.key)
        except Exception:
            continue
        if related is None:
            continue
        count = len(related) if rel.uselist else 1
        if count:
            target_entry = _TABLE_TO_ENTRY.get(rel.mapper.class_.__tablename__)
            targets.append(
                {
                    "label": target_entry["label"] if target_entry else rel.mapper.class_.__name__,
                    "count": count,
                }
            )
    return targets


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
def _snapshot(obj):
    """Small JSON-safe snapshot of a row (sensitive columns excluded)."""
    snap = {}
    for column in obj.__table__.columns:
        if column.name in SENSITIVE_COLUMNS:
            continue
        value = getattr(obj, column.name, None)
        if hasattr(value, "isoformat"):
            value = value.isoformat()
        elif isinstance(value, (bytes, bytearray)):
            value = "<binary>"
        snap[column.name] = value
    return snap


def restore_item(entry, obj, actor_id):
    """Restore a soft-deleted row and audit it. Commits."""
    name = display_name(entry, obj)
    before = {"is_deleted": True, "deleted_at": obj.deleted_at.isoformat() if obj.deleted_at else None}
    obj.restore(user_id=actor_id)
    log_audit(
        "RESTORED",
        entry["label"],
        obj.id,
        before=before,
        after={"is_deleted": False},
        user_id=actor_id,
    )
    db.session.commit()
    return name


def permanently_delete(entry, obj, actor_id):
    """Hard-delete a soft-deleted row.

    Returns ``(ok, blockers, error)`` — never raises. ``blockers`` is a
    non-empty list when live references stop the delete; ``error`` is set
    when the database itself refuses (rolled back to a savepoint, so the
    session stays usable and nothing is half-deleted).
    """
    blockers = find_blockers(entry, obj)
    if blockers:
        return False, blockers, None
    name = display_name(entry, obj)
    snapshot = _snapshot(obj)
    try:
        with db.session.begin_nested():
            db.session.delete(obj)
            db.session.flush()
    except IntegrityError as exc:
        return False, None, f"Database refused the delete: {exc.orig}"
    except Exception as exc:  # pragma: no cover - defensive, should not happen
        return False, None, f"Unexpected error: {exc}"
    log_audit(
        "PERMANENTLY_DELETED",
        entry["label"],
        obj.id,
        before=snapshot,
        user_id=actor_id,
    )
    db.session.commit()
    return True, [], name
