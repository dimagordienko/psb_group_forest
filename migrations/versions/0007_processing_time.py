"""Record processing milestones using the database clock."""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"

STAMPS = {
    "news": ("received_at", "finished_at"),
    "events": (
        "first_decision_at",
        "review_started_at",
        "validated_at",
        "available_at",
    ),
}


def upgrade():
    for table, names in STAMPS.items():
        for name in names:
            op.add_column(table, sa.Column(name, sa.DateTime(timezone=True)))
    op.add_column("events", sa.Column("review_wait", sa.Interval()))
    # CURRENT_TIMESTAMP is the transaction start and can precede a long registry scan.
    op.execute("""
        CREATE FUNCTION stamp_news() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        BEGIN
          IF TG_OP='INSERT' OR NEW.title IS DISTINCT FROM OLD.title
             OR NEW.body IS DISTINCT FROM OLD.body
             OR (OLD.status='retracted' AND NEW.status<>'retracted') THEN
            NEW.received_at := clock_timestamp();
            NEW.finished_at := NULL;
          END IF;
          IF NEW.received_at IS NOT NULL AND NEW.finished_at IS NULL
             AND NEW.status IN ('parsed','parse_failed')
             AND NOT EXISTS (SELECT FROM events WHERE news_id=NEW.id) THEN
            NEW.finished_at := clock_timestamp();
          END IF;
          RETURN NEW;
        END $$""")
    op.execute("""
        CREATE TRIGGER news_clock BEFORE INSERT OR UPDATE OF title,body,status ON news
        FOR EACH ROW EXECUTE FUNCTION stamp_news()""")
    op.execute("""
        CREATE FUNCTION stamp_event() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
        DECLARE at_time timestamptz := clock_timestamp();
        BEGIN
          IF NEW.status NOT IN ('validated','rejected','needs_manual_review','hypothesis')
             OR NEW.status IS NULL THEN RETURN NEW; END IF;
          IF NEW.first_decision_at IS NULL THEN
            IF NOT EXISTS (SELECT FROM news WHERE id=NEW.news_id AND received_at IS NOT NULL)
              THEN RETURN NEW; END IF;
            NEW.first_decision_at := at_time;
          END IF;
          IF NEW.status='needs_manual_review' THEN
            NEW.review_started_at := coalesce(NEW.review_started_at, at_time);
          ELSIF NEW.review_started_at IS NOT NULL THEN
            NEW.review_wait := coalesce(NEW.review_wait, interval '0') +
                               (at_time - NEW.review_started_at);
            NEW.review_started_at := NULL;
          END IF;
          IF NEW.available_at IS NULL THEN
            NEW.validated_at := CASE WHEN NEW.status='validated'
                THEN coalesce(NEW.validated_at, at_time) END;
          END IF;
          RETURN NEW;
        END $$""")
    op.execute("""
        CREATE TRIGGER event_clock BEFORE INSERT OR UPDATE OF status ON events
        FOR EACH ROW EXECUTE FUNCTION stamp_event()""")


def downgrade():
    op.execute("DROP TRIGGER event_clock ON events")
    op.execute("DROP FUNCTION stamp_event()")
    op.execute("DROP TRIGGER news_clock ON news")
    op.execute("DROP FUNCTION stamp_news()")
    op.drop_column("events", "review_wait")
    for table, names in STAMPS.items():
        for name in names:
            op.drop_column(table, name)
