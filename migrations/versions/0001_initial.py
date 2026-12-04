import sqlalchemy as sa

metadata = sa.MetaData()


def pk():
    return sa.Column("id", sa.Integer, sa.Identity(), primary_key=True)


def txt(name, required=False, default=None):
    return sa.Column(name, sa.Text, nullable=not required, server_default=default)


def ref(name, target):
    return sa.Column(name, sa.Integer, sa.ForeignKey(target + ".id"), nullable=False)


now = sa.text("CURRENT_TIMESTAMP")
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
    txt("status", default="new"),
    txt("keywords"),
    txt("case_ref", default=""),
    sa.UniqueConstraint("url"),
    sa.Index("queue", "status"),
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
revision = "0001"
down_revision = None


def upgrade():
    from alembic import op
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    conn = op.get_bind()
    existing = set(sa.inspect(conn).get_table_names()) - {"alembic_version"}
    if existing:
        diff = compare_metadata(
            MigrationContext.configure(conn, opts={"compare_server_default": True}),
            metadata,
        )
        if diff:
            raise RuntimeError(f"Existing schema differs from baseline: {diff}")
    else:
        metadata.create_all(conn)
    for statement in VIEWS.split(";"):
        if statement.strip():
            op.execute(statement)


def downgrade():
    raise RuntimeError(
        "Baseline rollback would delete application data. Restore a backup instead."
    )


VIEWS = """

CREATE OR REPLACE VIEW stream AS
 SELECT t.*,e.quote,e.weight,e.basis,n.url,n.source,n.published
 ,CASE WHEN t.kind='risk' THEN NULL
       WHEN e.event_type IN ('tender','contract') THEN 2 ELSE 1 END AS priority
 FROM triggers t JOIN events e ON e.id=t.event_id JOIN news n ON n.id=e.news_id
 WHERE t.active=1 AND e.is_valid=1;
CREATE OR REPLACE VIEW companies AS
 SELECT inn,company,region,okved,
 max(priority) AS priority,
 max(CASE WHEN kind='sale' THEN weight END) AS potential_rub,
 count(DISTINCT CASE WHEN kind='sale' THEN event_id END) AS opportunities,
 string_agg(DISTINCT CASE WHEN kind='sale' THEN product END, ', ') AS offers,
 string_agg(DISTINCT CASE WHEN kind='risk' THEN product END, ', ') AS risks
 FROM stream GROUP BY inn,company,region,okved;


"""
