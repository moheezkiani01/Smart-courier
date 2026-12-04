from app.models.auth import User

def test_password_hashing(app):
    """Verify passwords are secure hashed and not stored in plaintext."""
    with app.app_context():
        user = User.query.filter_by(email="admin@smartcourier.pk").first()
        assert user is not None
        assert user.password_hash != "AdminPass@1234"
        assert user.check_password("AdminPass@1234") is True
        assert user.check_password("WrongPassword") is False

def test_unauthenticated_access_redirects(client):
    """Ensure protected routes redirect anonymous visitors to login."""
    client.post("/auth/logout", follow_redirects=True)
    res = client.get("/admin/branches")
    assert res.status_code == 302
    assert "/auth/login" in res.headers["Location"]

def test_admin_has_full_access(authenticated_admin):
    """Verify Super Admin can access admin modules."""
    res = authenticated_admin.get("/admin/branches")
    assert res.status_code == 200
    assert b"Branch Management" in res.data

def test_customer_denied_admin_access(authenticated_customer):
    """Verify customer role cannot access staff administrative routes."""
    res = authenticated_customer.get("/admin/branches")
    assert res.status_code == 403

def test_driver_workspace_access(authenticated_driver):
    """Verify driver can access driver runsheet workspace."""
    res = authenticated_driver.get("/driver/my-runs")
    assert res.status_code == 200
    assert b"Driver Runsheet Workspace" in res.data


def test_admin_new_user_validations_and_driver_creation(authenticated_admin, app):
    """Verify duplicate email/employee_no checks and DRIVER license handling on /admin/users/new."""
    from app.models.organization import Branch, Employee
    from app.models.dispatch import Driver

    with app.app_context():
        branch = Branch.query.filter_by(is_deleted=False).first()
        branch_id = branch.id

    # GET renders driver license fields and toggle script
    get_res = authenticated_admin.get("/admin/users/new")
    assert get_res.status_code == 200
    get_html = get_res.get_data(as_text=True)
    assert "driver-license-fields" in get_html
    assert "toggleDriverFields" in get_html

    # 1. Duplicate email rejected cleanly
    dup_email_res = authenticated_admin.post("/admin/users/new", data={
        "full_name": "Duplicate Email User",
        "email": "admin@smartcourier.pk",
        "phone": "03001112233",
        "password": "StrongPass@123",
        "role_code": "HUB_OPERATOR",
        "primary_branch_id": branch_id,
        "employee_no": "T-UNIQ-901",
        "job_title": "Hub Operator",
    })
    assert dup_email_res.status_code == 200
    assert "This email is already registered." in dup_email_res.get_data(as_text=True)

    # 2. Non-driver succeeds without license fields
    ok_staff_res = authenticated_admin.post("/admin/users/new", data={
        "full_name": "Test Hub Staff",
        "email": "testhub.staff@smartcourier.pk",
        "phone": "03214567890",
        "password": "StrongPass@123",
        "role_code": "HUB_OPERATOR",
        "primary_branch_id": branch_id,
        "employee_no": "T-STAFF-902",
        "job_title": "Hub Operator",
    }, follow_redirects=True)
    assert ok_staff_res.status_code == 200
    assert "Test Hub Staff" in ok_staff_res.get_data(as_text=True)

    # 3. Duplicate employee_no rejected cleanly
    dup_emp_res = authenticated_admin.post("/admin/users/new", data={
        "full_name": "Another Staff",
        "email": "another.staff@smartcourier.pk",
        "phone": "03214567891",
        "password": "StrongPass@123",
        "role_code": "HUB_OPERATOR",
        "primary_branch_id": branch_id,
        "employee_no": "T-STAFF-902",
        "job_title": "Hub Operator",
    })
    assert dup_emp_res.status_code == 200
    assert "This employee number already exists." in dup_emp_res.get_data(as_text=True)

    # 4. DRIVER without license fields fails validation
    missing_lic_res = authenticated_admin.post("/admin/users/new", data={
        "full_name": "Driver No License",
        "email": "driver.nolic@smartcourier.pk",
        "phone": "03008765432",
        "password": "StrongPass@123",
        "role_code": "DRIVER",
        "primary_branch_id": branch_id,
        "employee_no": "T-DRV-903",
        "job_title": "Delivery Driver",
    })
    assert missing_lic_res.status_code == 200
    assert "Driver license number is required" in missing_lic_res.get_data(as_text=True)

    # 5. DRIVER with license fields creates User + Employee + Driver
    ok_drv_res = authenticated_admin.post("/admin/users/new", data={
        "full_name": "Rana Shahid Test",
        "email": "rana.testdrv@smartcourier.pk",
        "phone": "03008765432",
        "password": "StrongPass@123",
        "role_code": "DRIVER",
        "primary_branch_id": branch_id,
        "employee_no": "T-DRV-904",
        "job_title": "Delivery Driver",
        "license_number": "LHR-DL-2026-9904",
        "license_expires_on": "2028-06-30",
    }, follow_redirects=True)
    assert ok_drv_res.status_code == 200

    with app.app_context():
        emp = Employee.query.filter_by(employee_no="T-DRV-904").first()
        assert emp is not None
        drv = Driver.query.filter_by(employee_id=emp.id).first()
        assert drv is not None
        assert drv.license_number == "LHR-DL-2026-9904"
