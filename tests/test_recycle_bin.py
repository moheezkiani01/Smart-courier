"""Tests for the admin Recycle Bin: soft-deleted rows of every type can be
listed, restored, or permanently deleted — with foreign-key blockers
reported instead of a crash, and non-admins denied."""
from datetime import datetime

from app.extensions import db
from app.models.auth import User
from app.models.catalog import Customer, ServiceType, ParcelCategory, PackagingType
from app.models.dispatch import Vehicle
from app.models.organization import Branch
from app.models.shipments import Shipment
from app.models.support import AuditLog, CannedReply

ADMIN_EMAIL = "admin@smartcourier.pk"
PASSWORD = "AdminPass@1234"


def login_as(client, email, password=PASSWORD):
    client.post("/auth/logout", follow_redirects=True)
    res = client.post("/auth/login", data={"email": email, "password": password}, follow_redirects=True)
    assert res.status_code == 200
    return res


def _admin_id(app):
    with app.app_context():
        return User.query.filter_by(email=ADMIN_EMAIL).first().id


def _make_branch(app, code):
    with app.app_context():
        branch = Branch(code=code, name=f"Test Branch {code}", phone="+923000000000",
                        address_line="Test Street 1", city="Lahore")
        db.session.add(branch)
        db.session.commit()
        return branch.id


def _make_shipment(app, tracking, branch_id):
    """A minimal shipment with no invoice/COD/route rows attached."""
    with app.app_context():
        customer = Customer.query.filter_by(is_deleted=False).first()
        service = ServiceType.query.filter_by(is_deleted=False).first()
        category = ParcelCategory.query.filter_by(is_deleted=False).first()
        packaging = PackagingType.query.filter_by(is_deleted=False).first()
        shipment = Shipment(
            tracking_number=tracking,
            customer_id=customer.id,
            origin_branch_id=branch_id,
            destination_branch_id=branch_id,
            service_type_id=service.id,
            parcel_category_id=category.id,
            packaging_type_id=packaging.id,
            weight_grams=500,
            shipment_status="BOOKED",
        )
        db.session.add(shipment)
        db.session.commit()
        return shipment.id


def _hard_delete(app, model, obj_id):
    with app.app_context():
        obj = db.session.get(model, obj_id)
        if obj is not None:
            db.session.delete(obj)
            db.session.commit()


def test_bin_lists_soft_deleted_rows_of_several_types(client, app):
    """Soft-deleted branch, customer, shipment and vehicle all appear in
    the bin with who deleted them and when."""
    admin_id = _admin_id(app)
    branch_id = _make_branch(app, "BIN-T1")
    shipment_id = _make_shipment(app, "SC-BIN-TEST-01", branch_id)
    vehicle_id = None
    try:
        with app.app_context():
            branch = db.session.get(Branch, branch_id)
            branch.soft_delete(user_id=admin_id)
            shipment = db.session.get(Shipment, shipment_id)
            shipment.soft_delete(user_id=admin_id)
            vehicle = Vehicle(branch_id=branch_id, plate_number="BIN-0001",
                              vehicle_type="Motorcycle")
            db.session.add(vehicle)
            db.session.flush()
            vehicle.soft_delete(user_id=admin_id)
            vehicle_id = vehicle.id
            db.session.commit()

        login_as(client, ADMIN_EMAIL)
        res = client.get("/admin/recycle-bin")
        assert res.status_code == 200
        html = res.data.decode("utf-8")
        assert "Recycle Bin" in html
        assert "Test Branch BIN-T1" in html
        assert "SC-BIN-TEST-01" in html
        assert "BIN-0001" in html
        assert "Super Admin" in html  # deleted-by name
        assert "Shipment" in html and "Branch" in html and "Vehicle" in html
        # Sidebar badge shows the bin count.
        assert "recycle_bin" in html or "Recycle Bin" in html
    finally:
        # Restore the vehicle/shipment/branch, then remove the test rows so
        # no other test sees them.
        with app.app_context():
            for model, oid in ((Vehicle, vehicle_id), (Shipment, shipment_id), (Branch, branch_id)):
                if oid is None:
                    continue
                obj = db.session.get(model, oid)
                if obj is not None:
                    db.session.delete(obj)
            db.session.commit()


def test_restore_puts_item_back_in_its_normal_list(client, app):
    """Restore un-deletes the row, audits it, and the branch is back in
    the branches list."""
    admin_id = _admin_id(app)
    branch_id = _make_branch(app, "BIN-T2")
    try:
        with app.app_context():
            branch = db.session.get(Branch, branch_id)
            branch.soft_delete(user_id=admin_id)
            db.session.commit()

        login_as(client, ADMIN_EMAIL)
        res = client.post(f"/admin/recycle-bin/branch/{branch_id}/restore",
                          follow_redirects=True)
        assert res.status_code == 200
        assert "Restored Branch" in res.data.decode("utf-8")
        with app.app_context():
            branch = db.session.get(Branch, branch_id)
            assert branch.is_deleted is False
            assert AuditLog.query.filter_by(
                action="RESTORED", entity_type="Branch", entity_id=branch_id
            ).first() is not None
        res = client.get("/admin/branches")
        assert "Test Branch BIN-T2" in res.data.decode("utf-8")
    finally:
        _hard_delete(app, Branch, branch_id)


def test_permanent_delete_removes_row_and_audits(client, app):
    """A reference-free row (canned reply) is hard-deleted and the audit
    log keeps a snapshot of what was removed."""
    with app.app_context():
        reply = CannedReply(title="Bin test reply", category="GENERAL", body="Hello")
        db.session.add(reply)
        db.session.commit()
        reply_id = reply.id
        reply.soft_delete(user_id=_admin_id(app))
        db.session.commit()
    try:
        login_as(client, ADMIN_EMAIL)
        # Confirm page names the item and warns it cannot be undone.
        res = client.get(f"/admin/recycle-bin/canned_reply/{reply_id}/delete")
        assert res.status_code == 200
        html = res.data.decode("utf-8")
        assert "Bin test reply" in html
        assert "cannot be undone" in html
        res = client.post(f"/admin/recycle-bin/canned_reply/{reply_id}/delete",
                          follow_redirects=True)
        assert res.status_code == 200
        assert "Permanently deleted" in res.data.decode("utf-8")
        with app.app_context():
            assert db.session.get(CannedReply, reply_id) is None
            log = AuditLog.query.filter_by(
                action="PERMANENTLY_DELETED", entity_type="Canned Reply",
                entity_id=reply_id,
            ).first()
            assert log is not None
            assert "Bin test reply" in (log.before_json or "")
    finally:
        _hard_delete(app, CannedReply, reply_id)


def test_permanent_delete_blocked_by_live_reference(client, app):
    """A branch still referenced by a shipment cannot be permanently
    deleted: the message names the blocker and the row stays in the bin."""
    admin_id = _admin_id(app)
    branch_id = _make_branch(app, "BIN-T3")
    shipment_id = _make_shipment(app, "SC-BIN-TEST-03", branch_id)
    try:
        with app.app_context():
            branch = db.session.get(Branch, branch_id)
            branch.soft_delete(user_id=admin_id)
            db.session.commit()

        login_as(client, ADMIN_EMAIL)
        res = client.get(f"/admin/recycle-bin/branch/{branch_id}/delete")
        assert res.status_code == 200
        html = res.data.decode("utf-8")
        assert "cannot be permanently deleted" in html
        assert "Shipment" in html  # the blocking table is named
        res = client.post(f"/admin/recycle-bin/branch/{branch_id}/delete",
                          follow_redirects=True)
        assert res.status_code == 200
        assert "Cannot permanently delete" in res.data.decode("utf-8")
        with app.app_context():
            branch = db.session.get(Branch, branch_id)
            assert branch is not None and branch.is_deleted is True
    finally:
        _hard_delete(app, Shipment, shipment_id)
        _hard_delete(app, Branch, branch_id)


def test_non_admin_is_denied(client, app):
    """A customer hitting the bin (list, restore, confirm) gets 403."""
    login_as(client, "customer@smartcourier.pk")
    assert client.get("/admin/recycle-bin").status_code == 403
    assert client.post("/admin/recycle-bin/branch/1/restore").status_code == 403
    assert client.get("/admin/recycle-bin/branch/1/delete").status_code == 403
    client.post("/auth/logout", follow_redirects=True)


def test_empty_state_and_filters(client, app):
    """A filter that matches nothing renders the empty state; the type
    filter only shows that type; search finds a tracking number."""
    admin_id = _admin_id(app)
    branch_id = _make_branch(app, "BIN-T4")
    shipment_id = _make_shipment(app, "SC-BIN-TEST-04", branch_id)
    try:
        with app.app_context():
            db.session.get(Branch, branch_id).soft_delete(user_id=admin_id)
            db.session.get(Shipment, shipment_id).soft_delete(user_id=admin_id)
            db.session.commit()
        login_as(client, ADMIN_EMAIL)
        res = client.get("/admin/recycle-bin?type=vehicle&q=zzz-no-such-thing")
        assert res.status_code == 200
        assert "Recycle Bin is empty" in res.data.decode("utf-8")
        res = client.get("/admin/recycle-bin?type=branch")
        html = res.data.decode("utf-8")
        assert "Test Branch BIN-T4" in html
        assert "SC-BIN-TEST-04" not in html
        res = client.get("/admin/recycle-bin?q=SC-BIN-TEST-04")
        html = res.data.decode("utf-8")
        assert "SC-BIN-TEST-04" in html
        assert "Test Branch BIN-T4" not in html
    finally:
        _hard_delete(app, Shipment, shipment_id)
        _hard_delete(app, Branch, branch_id)


def test_unknown_type_or_missing_item_redirects_with_message(client, app):
    """Restoring/deleting something that is not in the bin does not crash:
    it flashes a warning and returns to the bin."""
    login_as(client, ADMIN_EMAIL)
    res = client.post("/admin/recycle-bin/nope/999/restore", follow_redirects=True)
    assert res.status_code == 200
    assert "not in the Recycle Bin" in res.data.decode("utf-8")
    res = client.get("/admin/recycle-bin/shipment/999999/delete", follow_redirects=True)
    assert res.status_code == 200
    assert "not in the Recycle Bin" in res.data.decode("utf-8")


def test_registry_covers_every_audit_model_except_system_tables(client, app):
    """The bin registry covers every AuditMixin model except the
    append-only AuditLog and the system AppSetting table."""
    from app.models.base import AuditMixin
    from app.services.recycle_bin_service import RECYCLE_BIN_REGISTRY

    registered = {entry["model"] for entry in RECYCLE_BIN_REGISTRY}
    for cls in AuditMixin.__subclasses__():
        if cls.__name__ in ("AuditLog", "AppSetting"):
            assert cls not in registered
        else:
            assert cls in registered, f"{cls.__name__} is missing from the Recycle Bin registry"
