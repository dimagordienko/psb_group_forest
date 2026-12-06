import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

metadata = sa.MetaData()

company_contacts = sa.Table(
    "company_contacts", metadata,
    sa.Column("inn", sa.Text, primary_key=True),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("email", sa.Text),
    sa.Column("source", sa.Text, nullable=False),
    sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("retry_at", sa.DateTime(timezone=True), nullable=False),
)


def pk():
    return sa.Column("id", sa.Integer, sa.Identity(), primary_key=True)


def txt(name, required=False, default=None):
    return sa.Column(name, sa.Text, nullable=not required, server_default=default)


def ref(name, target):
    return sa.Column(name, sa.Integer, sa.ForeignKey(target + ".id"), nullable=False)


now = sa.text("CURRENT_TIMESTAMP")
content_fingerprint = """
md5(
    btrim(regexp_replace(lower(title), '[[:space:]]+', ' ', 'g'))
    || chr(31) ||
    btrim(regexp_replace(lower(body), '[[:space:]]+', ' ', 'g'))
)
"""
news = sa.Table(
    "news",
    metadata,
    pk(),
    txt("source", True),
    txt("url", True),
    txt("title", True),
    txt("body", True),
    txt("published"),
    txt("collected", default=now),
    sa.Column("received_at", sa.DateTime(timezone=True)),
    sa.Column("finished_at", sa.DateTime(timezone=True)),
    txt("status", default="new"),
    txt("keywords"),
    txt("case_ref", default=""),
    sa.Column("parse_attempts", sa.Integer, nullable=False, server_default="0"),
    sa.Column("parse_after", sa.DateTime(timezone=True)),
    txt("parse_error"),
    sa.Column(
        "content_fingerprint", sa.Text, sa.Computed(content_fingerprint, persisted=True)
    ),
    sa.UniqueConstraint("url"),
    sa.Index("queue", "status"),
    sa.Index("ix_news_content_fingerprint", "content_fingerprint"),
)
events = sa.Table(
    "events",
    metadata,
    pk(),
    ref("news_id", "news"),
    txt("event_type", True),
    txt("subject"),
    txt("object"),
    txt("quote", True),
    sa.Column("quote_hash", sa.Text, sa.Computed("md5(quote)", persisted=True)),
    txt("claimed_inn"),
    txt("sector"),
    sa.Column("amount_rub", sa.BigInteger),
    sa.Column("weight", sa.BigInteger),
    txt("basis"),
    txt("warning"),
    txt("map_status", default="pending"),
    txt("inn"),
    txt("matches", default="[]"),
    txt("status", default="pending"),
    sa.Column("is_valid", sa.Integer),
    txt("reason"),
    txt("approved", default="[]"),
    sa.Column("first_decision_at", sa.DateTime(timezone=True)),
    sa.Column("review_started_at", sa.DateTime(timezone=True)),
    sa.Column("review_wait", sa.Interval()),
    sa.Column("validated_at", sa.DateTime(timezone=True)),
    sa.Column("available_at", sa.DateTime(timezone=True)),
    sa.UniqueConstraint("news_id", "event_type", "quote_hash"),
    sa.Index("facts", "news_id"),
)
triggers = sa.Table(
    "triggers",
    metadata,
    pk(),
    ref("event_id", "events"),
    txt("inn", True),
    txt("company", True),
    txt("okved"),
    txt("region"),
    txt("event_type", True),
    txt("kind", True),
    txt("product", True),
    txt("rationale"),
    sa.Column("active", sa.Integer, server_default="1"),
    txt("notified_at"),
    txt("created", default=now),
    sa.UniqueConstraint("event_id", "inn", "kind", "product"),
)
sa.Index("ix_triggers_inn", triggers.c.inn)

publication_revisions = sa.Table(
    "publication_revisions",
    metadata,
    pk(),
    ref("news_id", "news"),
    txt("source", True),
    txt("url", True),
    txt("title", True),
    txt("body", True),
    txt("published"),
    txt("case_ref", True),
    sa.Column("retracted", sa.Boolean, nullable=False),
    sa.Column(
        "observed_at", sa.DateTime(timezone=True), nullable=False, server_default=now
    ),
    sa.Index("ix_publication_revisions_url", "url", "id"),
)
publication_origins = sa.Table(
    "publication_origins",
    metadata,
    sa.Column("url", sa.Text, primary_key=True),
    ref("revision_id", "publication_revisions"),
)

collection_state = sa.Table(
    "collection_state",
    metadata,
    sa.Column("source", sa.Text, primary_key=True),
    sa.Column("entrypoint", sa.Text, primary_key=True),
    txt("next_cursor"),
    txt("last_status", True),
    txt("last_error"),
    sa.Column(
        "last_started_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=now,
    ),
    sa.Column("last_success_at", sa.DateTime(timezone=True)),
    *(
        sa.Column(name, sa.BigInteger, nullable=False, server_default="0")
        for name in (
            "runs",
            "successes",
            "failures",
            "interruptions",
            "pages",
            "inserted",
            "updated",
            "retracted",
            "duplicate",
            "unchanged",
            "skipped",
            "warnings",
        )
    ),
)

client_history = sa.Table(
    "client_history",
    metadata,
    sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
    sa.Column("category", sa.Text, nullable=False),
    sa.Column("event_key", sa.Text, nullable=False, index=True),
    sa.Column("item_key", sa.Text, nullable=False, unique=True),
    sa.Column("origin", sa.Text, nullable=False),
    sa.Column("active", sa.Boolean, nullable=False),
    sa.Column("notify", sa.Boolean, nullable=False),
    sa.Column("payload", JSONB, nullable=False),
    sa.Column(
        "recorded_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.text("CURRENT_TIMESTAMP"),
    ),
)


pipeline_runs = sa.Table(
    "pipeline_runs",
    metadata,
    pk(),
    txt("status", True, default="running"),
    sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
    sa.Column("ended_at", sa.DateTime(timezone=True)),
    sa.Column("duration_ms", sa.Integer),
    sa.Column("stage", sa.Text, nullable=False, server_default="all"),
    sa.Column("rules_version", sa.Text),
    sa.Column("model", sa.Text),
    sa.Column("processed", sa.Integer, nullable=False, server_default="0"),
    sa.Column("errors", sa.Integer, nullable=False, server_default="0"),
    sa.Column("collected", sa.Integer, nullable=False, server_default="0"),
    sa.Column("filtered", sa.Integer, nullable=False, server_default="0"),
    sa.Column("events", sa.Integer, nullable=False, server_default="0"),
    sa.Column("mapped", sa.Integer, nullable=False, server_default="0"),
    sa.Column("validated", sa.Integer, nullable=False, server_default="0"),
    sa.Column("triggers", sa.Integer, nullable=False, server_default="0"),
    sa.Column("risk_signals", sa.Integer, nullable=False, server_default="0"),
    sa.Column("notified", sa.Integer, nullable=False, server_default="0"),
    txt("stage_stats", default="{}"),
)

pipeline_errors = sa.Table(
    "pipeline_errors",
    metadata,
    pk(),
    sa.Column("run_id", sa.Integer, sa.ForeignKey("pipeline_runs.id", ondelete="set null")),
    sa.Column("occurred_at", sa.DateTime(timezone=True), server_default=now),
    txt("stage", True),
    txt("source"),
    txt("error", True),
)
sa.Index("ix_pipeline_runs_started_at", pipeline_runs.c.started_at)
sa.Index("ix_pipeline_errors_occurred_at", pipeline_errors.c.occurred_at)
