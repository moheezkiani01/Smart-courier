from flask_wtf import FlaskForm
from wtforms import StringField, IntegerField, SelectField, SubmitField, DecimalField, DateTimeLocalField, FileField
from wtforms.validators import DataRequired, NumberRange, Length, Optional, Regexp

from app.services.cod_handover_service import CHANNEL_LABELS
from app.services.finance_service import REASON_LABELS

class PaymentForm(FlaskForm):
    amount_pkr = DecimalField("Amount to Pay (PKR)", places=2, validators=[DataRequired(), NumberRange(min=0.01)])
    method = SelectField("Payment Method", choices=[("CASH", "Cash"), ("BANK_TRANSFER", "Bank Transfer"), ("SIMULATED_ONLINE", "Simulated Card / Online")])
    reference_code = StringField("Payment Reference / Slip No", validators=[Optional(), Length(max=80)])
    submit = SubmitField("Record Payment")

class CodRemittanceForm(FlaskForm):
    amount_paisa = IntegerField("Remittance Amount (in Paisa)", validators=[DataRequired(), NumberRange(min=1)])
    reference_code = StringField("Settlement Ref / Bank Receipt", validators=[Optional(), Length(max=80)])
    submit = SubmitField("Remit to Merchant")

class RefundForm(FlaskForm):
    amount_pkr = DecimalField("Amount (PKR)", places=2, validators=[DataRequired(), NumberRange(min=0.01)])
    reason_code = SelectField("Reason", choices=REASON_LABELS, validators=[DataRequired()])
    reason = StringField("Details", validators=[DataRequired(), Length(min=5, max=255)])
    method = SelectField("Returned by", choices=[("CASH", "Cash"), ("BANK_TRANSFER", "Bank transfer")], validators=[DataRequired()])
    reference_code = StringField("Reference", validators=[Optional(), Length(max=60)])
    submit = SubmitField("Submit Refund")


class CashReceiveForm(FlaskForm):
    driver_id = SelectField("Driver", coerce=int, validators=[DataRequired()])
    counted_pkr = DecimalField("Cash counted (PKR)", places=2, validators=[DataRequired(), NumberRange(min=1)])
    note = StringField("Note (optional)", validators=[Optional(), Length(max=255)])
    submit = SubmitField("Confirm receipt")


class OnlineHandoverForm(FlaskForm):
    channel = SelectField("Bank / Wallet", choices=CHANNEL_LABELS, validators=[DataRequired()])
    reference_code = StringField(
        "Transaction ID",
        validators=[
            DataRequired(),
            Length(min=6, max=40),
            Regexp(r"^[A-Za-z0-9\-_/]{6,40}$", message="Use 6-40 letters, digits, -, _, or /."),
        ],
    )
    transferred_at = DateTimeLocalField("Transfer date and time", format="%Y-%m-%dT%H:%M", validators=[DataRequired()])
    sender_note = StringField("Account title / last 4 digits (optional)", validators=[Optional(), Length(max=120)])
    pay_to_employee_id = SelectField("Pay to Finance Officer", coerce=int, validators=[DataRequired()])
    receipt = FileField("Payment receipt (JPG, PNG or PDF, max 2 MB)", validators=[DataRequired()])
    submit = SubmitField("Send for Finance Approval")
