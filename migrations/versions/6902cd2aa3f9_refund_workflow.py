"""refund workflow

Revision ID: 6902cd2aa3f9
Revises: bdd9a9f2ca50
Create Date: 2026-12-04 12:06:42.647714

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '6902cd2aa3f9'
down_revision = 'bdd9a9f2ca50'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('refunds', schema=None) as batch_op:
        batch_op.add_column(sa.Column('requested_by_employee_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('reason_code', sa.String(length=30), server_default='OTHER', nullable=False))
        batch_op.add_column(sa.Column('method', sa.String(length=20), nullable=True))
        batch_op.add_column(sa.Column('reference_code', sa.String(length=60), nullable=True))
        batch_op.add_column(sa.Column('decision_note', sa.String(length=255), nullable=True))
        batch_op.alter_column('authorized_by_employee_id',
               existing_type=sa.INTEGER(),
               nullable=True)
        batch_op.create_foreign_key(
            'fk_refunds_requested_by_employee',
            'employees',
            ['requested_by_employee_id'],
            ['id'],
            ondelete='RESTRICT',
        )
        batch_op.create_check_constraint(
            'chk_refund_status',
            "refund_status IN ('PENDING','PROCESSED','REJECTED')",
        )
        batch_op.create_check_constraint(
            'chk_refund_reason_code',
            "reason_code IN ('CANCELLED_SHIPMENT','DAMAGED_LOST','OVERCHARGE','DUPLICATE_PAYMENT','PAYMENT_REVERSAL','OTHER')",
        )

    op.execute(
        "UPDATE refunds SET requested_by_employee_id = authorized_by_employee_id "
        "WHERE requested_by_employee_id IS NULL"
    )


def downgrade():
    with op.batch_alter_table('refunds', schema=None) as batch_op:
        batch_op.drop_constraint('chk_refund_reason_code', type_='check')
        batch_op.drop_constraint('chk_refund_status', type_='check')
        batch_op.drop_constraint('fk_refunds_requested_by_employee', type_='foreignkey')
        batch_op.alter_column('authorized_by_employee_id',
               existing_type=sa.INTEGER(),
               nullable=False)
        batch_op.drop_column('decision_note')
        batch_op.drop_column('reference_code')
        batch_op.drop_column('method')
        batch_op.drop_column('reason_code')
        batch_op.drop_column('requested_by_employee_id')
