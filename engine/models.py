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
sa.Index("ix_triggers_inn", triggers.c.inn)
