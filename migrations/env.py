import os
from pathlib import Path

import sqlalchemy as sa
from alembic import context

from engine.database import ROOT, schema_for
from engine.models import metadata

args = context.get_x_argument(as_dictionary=True)
folder = context.config.attributes.get("folder") or Path(
    args.get("out", ROOT / "runtime/live")
)
schema = schema_for(folder)
url = sa.engine.make_url(os.environ["DATABASE_URL"]).set(
    drivername="postgresql+psycopg"
)
engine = sa.create_engine(url, poolclass=sa.pool.NullPool)
if context.is_offline_mode():
    raise RuntimeError("Online connection required for baseline verification")
with engine.begin() as conn:
    conn.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtext(:name))"), {"name": schema}
    )
    conn.exec_driver_sql(f"CREATE SCHEMA IF NOT EXISTS {schema}")
    conn.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
    conn.dialect.default_schema_name = schema
    context.configure(
        connection=conn,
        target_metadata=metadata,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()
