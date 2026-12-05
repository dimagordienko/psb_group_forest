"""Durable client history. All writers target the live schema, including replays."""

import hashlib
import json
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .database import ROOT, database_url, schema_for, upgrade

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


def save(db, events=(), prospects=(), *, refresh=False, alerts=False, importing=False):
    # Serialize writers so a committed cursor cannot skip a slower transaction.
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtext(current_schema()), 527)")
        current = []
        for category, rows in (("event", events), ("prospect", prospects)):
            for row in rows:
                if category == "event":
                    source = row["source"].casefold()
                    if source.startswith(("demo", "chat:демо")) or source.endswith(
                        "-test"
                    ):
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
                db.execute(
                    """
                    INSERT INTO client_history AS h(category,event_key,item_key,origin,active,notify,payload)
                    VALUES (%s,%s,%s,%s,%s,
                      %s AND NOT EXISTS(SELECT 1 FROM client_history WHERE category='event' AND event_key=%s),%s)
                    ON CONFLICT(item_key) DO UPDATE SET active=excluded.active,payload=excluded.payload
                    WHERE %s AND (h.active IS DISTINCT FROM excluded.active OR h.payload IS DISTINCT FROM excluded.payload)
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
                )
        if refresh:
            db.execute(
                "UPDATE client_history SET active=false WHERE active AND NOT(item_key=ANY(%s))",
                (current,),
            )


def feed(db, dataset):
    result = {}
    for record in db.execute(
        """SELECT active,payload FROM client_history WHERE category='event'
        AND (%s='all' OR active=(%s='live')) ORDER BY active DESC,id DESC""",
        (dataset, dataset),
    ):
        row = record["payload"]
        if not record["active"] and row["origin"] == LIVE:
            row["origin"] = PAST
        result.setdefault((row["event_key"], row["kind"], row["product"]), row)
    return list(result.values())


def candidates(db):
    unique = {}
    archives = set()
    live = False
    for record in db.execute("""SELECT event_key,active,payload FROM client_history
            WHERE category='prospect' ORDER BY active DESC,origin DESC,id DESC"""):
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


def notices(db, after):
    if after is None:
        return {
            "cursor": db.execute(
                "SELECT coalesce(max(id),0) AS n FROM client_history WHERE notify"
            ).fetchone()["n"],
            "items": [],
        }
    rows = db.execute(
        """SELECT id,event_key,payload->>'company' AS company,payload->>'inn' AS inn,
        payload->>'quote' AS quote FROM client_history WHERE notify AND id>%s ORDER BY id LIMIT 50""",
        (after,),
    ).fetchall()
    return {"cursor": rows[-1]["id"] if rows else after, "items": rows}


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
    elif folder.parent == RUNTIME and folder.name.startswith("rbc-history-"):
        label = "Архив РБК"
    elif folder == RUNTIME / "tender-public-replay":
        label = "Архив тендеров"
    else:
        return
    events = [
        dict(client_row(r), origin=label)
        for r in db.execute("SELECT * FROM stream ORDER BY id")
    ]
    prospects = [
        dict(c, origin=label) for c in cards if c.get("status") == "hypothesis"
    ]
    if live:
        save(db, events, prospects, refresh=True, alerts=True)
    else:
        # A standalone replay may run before the first live cycle.
        name = schema_for(RUNTIME / "live") + ".client_history"
        if not db.execute("SELECT to_regclass(%s) AS table_name", (name,)).fetchone()[
            "table_name"
        ]:
            upgrade(RUNTIME / "live")
        with connection(write=True) as target:
            save(target, events, prospects)


def backfill(root=RUNTIME):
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
            len(feed(db, "all")),
            "offers,",
            len(candidates(db)["regional"]["opportunities"]),
            "prospects",
        )


if __name__ == "__main__":
    backfill()
