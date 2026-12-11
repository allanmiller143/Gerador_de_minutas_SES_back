"""add legal priority criteria to processos_sei

Revision ID: c2f4a8d1b963
Revises: 5ac65334044a
Create Date: 2026-12-11 15:37:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "c2f4a8d1b963"
down_revision = "5ac65334044a"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("processos_sei", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "prioridade_oncologica",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
        batch_op.add_column(
            sa.Column(
                "prioridade_crianca",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
        batch_op.add_column(
            sa.Column(
                "prioridade_idoso",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
        batch_op.add_column(sa.Column("prioridade_manual_override", sa.String(length=20), nullable=True))
        batch_op.add_column(sa.Column("prioridade_manual_justificativa", sa.Text(), nullable=True))

    with op.batch_alter_table("processos_sei", schema=None) as batch_op:
        batch_op.alter_column("prioridade_oncologica", server_default=None)
        batch_op.alter_column("prioridade_crianca", server_default=None)
        batch_op.alter_column("prioridade_idoso", server_default=None)


def downgrade():
    with op.batch_alter_table("processos_sei", schema=None) as batch_op:
        batch_op.drop_column("prioridade_manual_justificativa")
        batch_op.drop_column("prioridade_manual_override")
        batch_op.drop_column("prioridade_idoso")
        batch_op.drop_column("prioridade_crianca")
        batch_op.drop_column("prioridade_oncologica")
