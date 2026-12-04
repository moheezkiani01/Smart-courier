"""Idempotent seeder for branch managers and per-branch operational staff (Karachi & Islamabad)."""
import os
from datetime import date, timedelta
from app.extensions import db
from app.models.auth import Role, User, UserRole
from app.models.dispatch import Driver, Vehicle
from app.models.organization import Branch, Employee, EmployeeBranch


BRANCH_STAFF = [
    # Lahore second Finance Officer (for Pay-To dropdown)
    ("finance2.lahore@smartcourier.pk", "Adnan Rauf", "0321-7788990", "FINANCE_OFFICER", "BR-LHR-01", "EMP-1009", "Finance Officer", None),
    # Karachi (BR-KHI-01)
    ("karachi.manager@smartcourier.pk", "Imran Siddiqui", "0321-2345678", "BRANCH_MANAGER", "BR-KHI-01", "EMP-2001", "Branch Manager", None),
    ("booking.karachi@smartcourier.pk", "Sana Malik", "0333-4567812", "BOOKING_AGENT", "BR-KHI-01", "EMP-2002", "Booking Officer", None),
    ("hub.karachi@smartcourier.pk", "Waqar Hussain", "0300-2345671", "HUB_OPERATOR", "BR-KHI-01", "EMP-2003", "Hub Operator", None),
    ("dispatcher.karachi@smartcourier.pk", "Adeel Raza", "0345-2345672", "DISPATCHER", "BR-KHI-01", "EMP-2004", "Dispatcher", None),
    ("driver.karachi@smartcourier.pk", "Shoaib Akhtar", "0312-2345673", "DRIVER", "BR-KHI-01", "EMP-2005", "Delivery Driver", "KHI-DL-2020-11234"),
    ("finance.karachi@smartcourier.pk", "Mehwish Iqbal", "0322-2345674", "FINANCE_OFFICER", "BR-KHI-01", "EMP-2006", "Finance Officer", None),
    ("support.karachi@smartcourier.pk", "Rubina Shah", "0334-2345675", "SUPPORT_AGENT", "BR-KHI-01", "EMP-2007", "Support Agent", None),
    # Islamabad (BR-ISB-01)
    ("islamabad.manager@smartcourier.pk", "Farhan Qureshi", "0321-3456789", "BRANCH_MANAGER", "BR-ISB-01", "EMP-3001", "Branch Manager", None),
    ("booking.islamabad@smartcourier.pk", "Nadia Anwar", "0333-3456781", "BOOKING_AGENT", "BR-ISB-01", "EMP-3002", "Booking Officer", None),
    ("hub.islamabad@smartcourier.pk", "Kashif Mehmood", "0300-3456782", "HUB_OPERATOR", "BR-ISB-01", "EMP-3003", "Hub Operator", None),
    ("dispatcher.islamabad@smartcourier.pk", "Faisal Cheema", "0345-3456783", "DISPATCHER", "BR-ISB-01", "EMP-3004", "Dispatcher", None),
    ("driver.islamabad@smartcourier.pk", "Tahir Mahmood", "0312-3456784", "DRIVER", "BR-ISB-01", "EMP-3005", "Delivery Driver", "ISB-DL-2021-22345"),
    ("finance.islamabad@smartcourier.pk", "Amna Javed", "0322-3456785", "FINANCE_OFFICER", "BR-ISB-01", "EMP-3006", "Finance Officer", None),
    ("support.islamabad@smartcourier.pk", "Hira Aslam", "0334-3456786", "SUPPORT_AGENT", "BR-ISB-01", "EMP-3007", "Support Agent", None),
]

BRANCH_VEHICLES = [
    ("BR-KHI-01", "KHI-2231", "VAN", 500000),
    ("BR-ISB-01", "ISB-4410", "VAN", 500000),
]


def seed_branch_staff(password: str | None = None) -> dict:
    """Idempotently provision managers, staff, drivers, and vehicles for Karachi and Islamabad."""
    pwd = password or os.environ.get("SEED_ADMIN_PASSWORD", "AdminPass@1234")
    stats = {"users_created": 0, "employees_created": 0, "drivers_created": 0, "vehicles_created": 0}

    branches = {b.code: b for b in Branch.query.filter_by(is_deleted=False).all()}
    roles = {r.code: r for r in Role.query.filter_by(is_deleted=False).all()}

    for email, full_name, phone, role_code, branch_code, emp_no, job_title, license_no in BRANCH_STAFF:
        branch = branches.get(branch_code)
        role = roles.get(role_code)
        if not branch or not role:
            continue

        user = User.query.filter_by(email=email.lower()).first()
        if not user:
            user = User(email=email.lower(), full_name=full_name, phone=phone, is_email_verified=True)
            user.set_password(pwd)
            db.session.add(user)
            db.session.flush()
            stats["users_created"] += 1

        if not UserRole.query.filter_by(user_id=user.id, role_id=role.id, is_deleted=False).first():
            db.session.add(UserRole(user_id=user.id, role_id=role.id))

        emp = Employee.query.filter_by(user_id=user.id).first() or Employee.query.filter_by(employee_no=emp_no).first()
        if not emp:
            emp = Employee(
                user_id=user.id,
                primary_branch_id=branch.id,
                employee_no=emp_no,
                job_title=job_title,
                hired_on=date.today(),
            )
            db.session.add(emp)
            db.session.flush()
            stats["employees_created"] += 1

        if not EmployeeBranch.query.filter_by(employee_id=emp.id, branch_id=branch.id, is_deleted=False).first():
            db.session.add(EmployeeBranch(employee_id=emp.id, branch_id=branch.id, is_primary=True, assigned_on=date.today()))

        if role_code == "DRIVER" and license_no:
            if not Driver.query.filter_by(employee_id=emp.id).first() and not Driver.query.filter_by(license_number=license_no).first():
                db.session.add(
                    Driver(
                        employee_id=emp.id,
                        license_number=license_no,
                        license_expires_on=date.today() + timedelta(days=365 * 3),
                    )
                )
                stats["drivers_created"] += 1

    for branch_code, plate, vtype, cap in BRANCH_VEHICLES:
        branch = branches.get(branch_code)
        if not branch:
            continue
        if not Vehicle.query.filter_by(plate_number=plate).first():
            db.session.add(
                Vehicle(
                    branch_id=branch.id,
                    plate_number=plate,
                    vehicle_type=vtype,
                    capacity_grams=cap,
                    service_due_on=date.today() + timedelta(days=120),
                )
            )
            stats["vehicles_created"] += 1

    db.session.commit()
    from app.services.pakistani_pack_service import seed_pakistani_pack
    pack_stats = seed_pakistani_pack()
    stats.update(pack_stats)
    return stats
