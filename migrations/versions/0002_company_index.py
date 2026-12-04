"""Index company signals by INN."""

from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.create_index("ix_triggers_inn", "triggers", ["inn"])


def downgrade():
    op.drop_index("ix_triggers_inn", table_name="triggers")
