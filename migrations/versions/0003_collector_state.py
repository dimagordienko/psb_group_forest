"""Track collector checkpoints and publication revisions."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"

NOW = sa.text("CURRENT_TIMESTAMP")
FINGERPRINT = """
md5(
    btrim(regexp_replace(lower(title), '[[:space:]]+', ' ', 'g'))
    || chr(31) ||
    btrim(regexp_replace(lower(body), '[[:space:]]+', ' ', 'g'))
)
"""


def upgrade():
    op.add_column(
        "news",
        sa.Column(
            "content_fingerprint", sa.Text, sa.Computed(FINGERPRINT, persisted=True)
        ),
    )
    op.create_index("ix_news_content_fingerprint", "news", ["content_fingerprint"])
    op.create_table(
        "publication_revisions",
        sa.Column("id", sa.Integer, sa.Identity(), primary_key=True),
        sa.Column("news_id", sa.Integer, sa.ForeignKey("news.id"), nullable=False),
        sa.Column("source", sa.Text, nullable=False),
        sa.Column("url", sa.Text, nullable=False),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("published", sa.Text),
        sa.Column("case_ref", sa.Text, nullable=False),
        sa.Column("retracted", sa.Boolean, nullable=False),
        sa.Column(
            "observed_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW
        ),
    )
    op.create_index("ix_publication_revisions_url", "publication_revisions", ["url", "id"])
    op.create_table(
        "publication_origins",
        sa.Column("url", sa.Text, primary_key=True),
        sa.Column(
            "revision_id",
            sa.Integer,
            sa.ForeignKey("publication_revisions.id"),
            nullable=False,
        ),
    )
    op.create_table(
        "collection_state",
        sa.Column("source", sa.Text, primary_key=True),
        sa.Column("entrypoint", sa.Text, primary_key=True),
        sa.Column("next_cursor", sa.Text),
        sa.Column("last_status", sa.Text, nullable=False),
        sa.Column("last_error", sa.Text),
        sa.Column(
            "last_started_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW
        ),
        sa.Column("last_success_at", sa.DateTime(timezone=True)),
        *(
            sa.Column(name, sa.BigInteger, nullable=False, server_default="0")
            for name in (
                "runs", "successes", "failures", "interruptions", "pages",
                "inserted", "updated", "retracted", "duplicate", "unchanged", "skipped",
                "warnings",
            )
        ),
    )
    op.execute(
        """
        WITH initial_revisions AS (
            INSERT INTO publication_revisions
                (news_id, source, url, title, body, published, case_ref, retracted)
            SELECT id, source, url, title, body, published, COALESCE(case_ref, ''),
                   COALESCE(status = 'retracted', FALSE)
            FROM news
            RETURNING url, id
        )
        INSERT INTO publication_origins (url, revision_id)
        SELECT url, id FROM initial_revisions
        """
    )


def downgrade():
    op.drop_table("collection_state")
    op.drop_table("publication_origins")
    op.drop_table("publication_revisions")
    op.drop_index("ix_news_content_fingerprint", table_name="news")
    op.drop_column("news", "content_fingerprint")
