from flask_wtf import FlaskForm
from wtforms import StringField, PasswordField, SelectField, DateField, SubmitField, TextAreaField
from wtforms.validators import DataRequired, Email, Length, Optional, ValidationError
from app.models.auth import User
from app.models.dispatch import Driver
from app.models.organization import Employee


class BranchForm(FlaskForm):
    code = StringField("Branch Code", validators=[DataRequired(), Length(max=20)])
    name = StringField("Branch Name", validators=[DataRequired(), Length(max=150)])
    phone = StringField("Phone", validators=[Optional(), Length(max=30)])
    city = StringField("City", validators=[DataRequired(), Length(max=100)])
    address_line = StringField("Address Line", validators=[DataRequired(), Length(max=255)])
    submit = SubmitField("Save Branch")


class HubForm(FlaskForm):
    branch_id = SelectField("Parent Branch", coerce=int, validators=[DataRequired()])
    code = StringField("Hub Code", validators=[DataRequired(), Length(max=20)])
    name = StringField("Hub Name", validators=[DataRequired(), Length(max=150)])
    location_note = TextAreaField("Location Note", validators=[Optional(), Length(max=255)])
    submit = SubmitField("Save Hub")


class EmployeeForm(FlaskForm):
    full_name = StringField("Full Name", validators=[DataRequired(), Length(max=150)])
    email = StringField("Email Address", validators=[DataRequired(), Email(), Length(max=180)])
    phone = StringField("Phone", validators=[Optional(), Length(max=30)])
    password = PasswordField("Initial Password", validators=[DataRequired(), Length(min=8)])
    role_code = SelectField("Role Assignment", validators=[DataRequired()])
    primary_branch_id = SelectField("Primary Branch", coerce=int, validators=[Optional()])
    employee_no = StringField("Employee Number", validators=[Optional(), Length(max=50)])
    job_title = StringField("Job Title", validators=[Optional(), Length(max=100)])
    hired_on = DateField("Hired On Date", validators=[Optional()])
    license_number = StringField("Driver License Number", validators=[Optional(), Length(max=50)])
    license_expires_on = DateField("License Expiry Date", validators=[Optional()])
    submit = SubmitField("Save User")

    def validate_email(self, field):
        if User.query.filter_by(email=field.data.strip().lower()).first():
            raise ValidationError("This email is already registered.")

    def validate_employee_no(self, field):
        val = (field.data or "").strip().upper()
        if val and Employee.query.filter_by(employee_no=val).first():
            raise ValidationError("This employee number already exists.")

    def validate_license_number(self, field):
        val = (field.data or "").strip().upper()
        if val and Driver.query.filter_by(license_number=val).first():
            raise ValidationError("This license number is already registered.")

    def validate(self, extra_validators=None):
        ok = super().validate(extra_validators=extra_validators)
        role = self.role_code.data
        if role != "CUSTOMER":
            if not self.primary_branch_id.data:
                self.primary_branch_id.errors.append("Primary branch is required for staff.")
                ok = False
            if not (self.employee_no.data or "").strip():
                self.employee_no.errors.append("Employee number is required for staff.")
                ok = False
            if not (self.job_title.data or "").strip():
                self.job_title.errors.append("Job title is required for staff.")
                ok = False
        if role == "DRIVER":
            if not (self.license_number.data or "").strip():
                self.license_number.errors.append("Driver license number is required for the Driver role.")
                ok = False
            if not self.license_expires_on.data:
                self.license_expires_on.errors.append("License expiry date is required for the Driver role.")
                ok = False
        return ok


class EditUserForm(FlaskForm):
    full_name = StringField("Full Name", validators=[DataRequired(), Length(max=150)])
    phone = StringField("Phone", validators=[Optional(), Length(max=30)])
    role_code = SelectField("Role Assignment", validators=[DataRequired()])
    primary_branch_id = SelectField("Primary Branch", coerce=int, validators=[Optional()])
    job_title = StringField("Job Title", validators=[Optional(), Length(max=100)])
    submit = SubmitField("Save Changes")


class ServiceZoneForm(FlaskForm):
    code = StringField("Zone Code", validators=[DataRequired(), Length(max=30)])
    name = StringField("Zone Name", validators=[DataRequired(), Length(max=100)])
    city = StringField("City", validators=[DataRequired(), Length(max=100)])
    region = StringField("Region/Province", validators=[DataRequired(), Length(max=100)])
    postal_prefix = StringField("Postal Prefix", validators=[Optional(), Length(max=10)])
    submit = SubmitField("Save Service Zone")
