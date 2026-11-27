from alembic import op
import sqlalchemy as sa

revision = "0004_student_resumes"
down_revision = "0003_student_details"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "student_resumes",
        sa.Column("student_id", sa.Integer(), sa.ForeignKey("student_profiles.id"), primary_key=True),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("media_type", sa.String(100), nullable=False),
    )


def downgrade():
    op.drop_table("student_resumes")
