from alembic import op
import sqlalchemy as sa

revision = "0002_invitations"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "invitations",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_invitations_token_hash", "invitations", ["token_hash"], unique=True)


def downgrade():
    op.drop_index("ix_invitations_token_hash", table_name="invitations")
    op.drop_table("invitations")
