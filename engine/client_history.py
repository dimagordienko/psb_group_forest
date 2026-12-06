"""Durable client history. All writers target the live schema, including replays."""

import hashlib
import json
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .database import ROOT, database_url, schema_for, upgrade
from .rules import current_policy, historical_product

RUNTIME = ROOT / "runtime"
LIVE = "Рабочий поток"
PAST = "История уведомлений · актуальность требует проверки"


def digest(parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def prospect_key(c):
    p = c["proof"]
    return digest(
        [
            c["inn"],
            c["region"],
            p["sector"],
            sorted(p.get("channels", [])),
            sorted(q["url"] for q in p.get("evidence", [])),
        ]
    )


@contextmanager
def connection(root=RUNTIME, *, write=False):
    schema = schema_for(root / "live")
    with psycopg.connect(database_url(), row_factory=dict_row) as db:
        if not write:
            db.execute("SET TRANSACTION READ ONLY")
        db.execute(f"SET LOCAL search_path TO {schema}")
        yield db


def visible_source(source):
    source = source.casefold()
    return not (source.startswith(("demo", "chat:демо")) or source.endswith("-test"))


def save(db, events=(), prospects=(), *, refresh=False, alerts=False, importing=False):
    # Serialize writers so a committed cursor cannot skip a slower transaction.
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtext(current_schema()), 527)")
        current = []
        inserted_events = set()
        for category, rows in (("event", events), ("prospect", prospects)):
            for row in rows:
                if category == "event":
                    if not visible_source(row["source"]):
                        continue
                    key = row["event_key"]
                    extra = [row["kind"], row["product"]]
                else:
                    if row.get("status") != "hypothesis":
                        continue
                    key = prospect_key(row)
                    extra = []
                origin = row["origin"]
                live = origin == LIVE
                item = digest([category, key, origin, *extra])
                if live:
                    current.append(item)
                saved = db.execute(
                    """
                    INSERT INTO client_history AS h(category,event_key,item_key,origin,active,notify,payload)
                    VALUES (%s,%s,%s,%s,%s,
                      %s AND NOT EXISTS(SELECT 1 FROM client_history WHERE category='event' AND event_key=%s),%s)
                    ON CONFLICT(item_key) DO UPDATE SET active=excluded.active,payload=excluded.payload
                    WHERE %s AND (h.active IS DISTINCT FROM excluded.active OR h.payload IS DISTINCT FROM excluded.payload)
                    RETURNING recorded_at = CURRENT_TIMESTAMP AS first_write
                """,
                    (
                        category,
                        key,
                        item,
                        origin,
                        live,
                        alerts and live and category == "event",
                        key,
                        Jsonb(row),
                        not importing,
                    ),
                ).fetchone()
                if category == "event" and saved and saved["first_write"]:
                    inserted_events.add(key)
        if refresh:
            db.execute(
                "UPDATE client_history SET active=false WHERE active AND NOT(item_key=ANY(%s))",
                (current,),
            )
        return inserted_events


def feed(db, dataset, *, policy_view="current"):
    if policy_view not in {"current", "recorded"}:
        raise ValueError("Неизвестный режим продуктовых правил")
    policy = current_policy() if policy_view == "current" else {}
    result = {}
    for record in db.execute(
        """SELECT active,payload FROM client_history WHERE category='event'
        AND (%s='all' OR active=(%s='live')) ORDER BY active DESC,id DESC""",
        (dataset, dataset),
    ):
        row = record["payload"]
        if not record["active"] and row["origin"] == LIVE:
            row["origin"] = PAST
        row = historical_product(row, policy, recorded=policy_view == "recorded")
        if row is None:
            continue
        result.setdefault((row["event_key"], row["kind"], row["product"]), row)
    return list(result.values())


def candidates(db, dataset="all"):
    unique = {}
    archives = set()
    live = False
    for record in db.execute("""SELECT event_key,active,payload FROM client_history
            WHERE category='prospect' AND (%s='all' OR active)
            ORDER BY active DESC,origin DESC,id DESC""", (dataset,)):
        row = record["payload"]
        if record["active"]:
            live = True
        elif row["origin"] == LIVE:
            row["origin"] = "Прошлый рабочий срез"
        else:
            archives.add(row["origin"])
        unique.setdefault(record["event_key"], row)
    return {
        "regional": {"opportunities": list(unique.values())},
        "has_live": live,
        "archives": sorted(archives),
    }


def notices(db, after, *, active_only=False):
    if after is None:
        return {
            "cursor": db.execute(
                "SELECT coalesce(max(id),0) AS n FROM client_history WHERE notify"
            ).fetchone()["n"],
            "items": [],
        }
    # Read the page and the watermark in one database snapshot. When no more
    # visible items remain, skip retired alerts without making a slow reader
    # spend its next polling intervals advancing through empty pages.
    rows = db.execute(
        """SELECT w.high_water,p.* FROM (
            SELECT greatest(coalesce(max(id),0),%s) AS high_water FROM client_history WHERE notify
        ) w LEFT JOIN (
            SELECT h.id,h.event_key,h.payload->>'company' AS company,
                   h.payload->>'inn' AS inn,h.payload->>'quote' AS quote
            FROM client_history h WHERE h.notify AND h.id>%s AND (
                NOT %s OR EXISTS (
                    SELECT 1 FROM client_history c WHERE c.category='event'
                    AND c.event_key=h.event_key AND c.origin=h.origin AND c.active
                )
            ) ORDER BY h.id LIMIT 50
        ) p ON true ORDER BY p.id""",
        (after, after, active_only),
    ).fetchall()
    cursor = rows[-1]["id"] if len(rows) == 50 else rows[0]["high_water"]
    items = [
        {k: v for k, v in row.items() if k != "high_water"}
        for row in rows if row["id"] is not None
    ]
    return {"cursor": cursor, "items": items}


def publish(db, folder, cards):
    from .monitor import client_row

    folder = folder.resolve()
    live = folder == RUNTIME / "live"
    if live:
        label = LIVE
    elif folder.parent == RUNTIME / "demand-history":
        label = "Архив · " + folder.name
    elif folder.parent == RUNTIME and folder.name.startswith(
        ("eis-week-", "eis-month-")
    ):
        label = "Архив ЕИС"
    elif folder.parent == RUNTIME and folder.name.startswith("fns-debt-"):
        label = "Архив ФНС"
    elif folder.parent == RUNTIME and folder.name.startswith("rbc-history-"):
        label = "Архив РБК"
    elif folder == RUNTIME / "tender-public-replay":
        label = "Архив тендеров"
    else:
        return
    rows = db.execute("SELECT * FROM stream ORDER BY id").fetchall()
    events = [dict(client_row(r), origin=label) for r in rows]
    prospects = [
        dict(c, origin=label) for c in cards if c.get("status") == "hypothesis"
    ]
    if live:
        inserted = save(db, events, prospects, refresh=True, alerts=True)
    else:
        # A standalone replay may run before the first live cycle.
        name = schema_for(RUNTIME / "live") + ".client_history"
        if not db.execute("SELECT to_regclass(%s) AS table_name", (name,)).fetchone()[
            "table_name"
        ]:
            upgrade(RUNTIME / "live")
        with connection(write=True) as target:
            inserted = save(target, events, prospects)
    # Both history writers have committed by this point in the scheduler.
    ids = {r["event_id"] for r, card in zip(rows, events)
           if r.get("event_id") and card["event_key"] in inserted}
    if ids:
        db.execute(
            """UPDATE events SET available_at=clock_timestamp()
               WHERE id=ANY(%s) AND validated_at IS NOT NULL AND available_at IS NULL
                 AND status='validated'""",
            (list(ids),),
        )


def backfill(root=RUNTIME):
    """Догружаем сохранённые решения без повторной рассылки и перезаписи существующих карточек."""
    from .monitor import client_history, client_row, demand_snapshot

    with connection(root, write=True) as db:
        db.execute("SELECT pg_advisory_xact_lock(hashtext(current_schema()), 527)")
        save(db, client_history(root, "archive"), importing=True)
        # Keep all dated snapshots, even if a matching company is also live.
        paths = sorted((root / "demand-history").glob("*/report.json"))
        if (root / "demand-history.json").exists():
            paths.append(root / "demand-history.json")
        for path in paths:
            report = json.loads(path.read_bytes())["regional"]
            save(
                db,
                importing=True,
                prospects=[
                    dict(c, origin="Архив · " + report["as_of"])
                    for c in report["opportunities"]
                ],
            )
        snapshot = json.loads(demand_snapshot(root)).get("regional") or {}
        save(
            db,
            [
                dict(client_row(r), origin=LIVE)
                for r in db.execute("SELECT * FROM stream ORDER BY id")
            ],
            [dict(c, origin=LIVE) for c in snapshot.get("opportunities", [])],
            importing=True,
        )
        print(
            "Client history",
            len(feed(db, "all", policy_view="recorded")),
            "recorded offers,",
            len(candidates(db)["regional"]["opportunities"]),
            "prospects",
        )


if __name__ == "__main__":
    backfill()
