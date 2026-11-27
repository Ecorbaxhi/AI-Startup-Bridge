from alembic import op
import sqlalchemy as sa

revision = "0003_student_details"
down_revision = "0002_invitations"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("student_profiles", sa.Column("first_name", sa.String(80), nullable=True))
    op.add_column("student_profiles", sa.Column("last_name", sa.String(80), nullable=True))
    op.add_column("student_profiles", sa.Column("date_of_birth", sa.Date(), nullable=True))


def downgrade():
    op.drop_column("student_profiles", "date_of_birth")
    op.drop_column("student_profiles", "last_name")
    op.drop_column("student_profiles", "first_name")
