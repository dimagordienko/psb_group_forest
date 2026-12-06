import csv
import json
import os
from datetime import datetime, timezone

from . import client_history
from .regional import opportunities
from .scoring import rank_companies


def export(db, path, query):
    cursor = db.execute(query)
    write_csv(path, [col[0] for col in cursor.description], cursor)


def write_csv(path, columns, rows):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(columns)
        for row in rows:
            writer.writerow([safe_cell(row.get(key)) for key in columns])
    os.replace(tmp, path)


def safe_cell(value):
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def run(db, folder, now=None):
    """Обновляем выгрузки и историю. Запись в журнале ещё не гарантирует показ в браузере."""
    sent = 0
    export(
        db,
        folder / "companies.csv",
        "SELECT * FROM companies ORDER BY priority DESC NULLS LAST,potential_rub DESC NULLS LAST,opportunities DESC NULLS LAST,inn",
    )
    for row in db.execute(
        "SELECT * FROM stream WHERE notified_at IS NULL ORDER BY id"
    ).fetchall():
        message = json.dumps(dict(row), ensure_ascii=False)
        with (folder / "notifications.jsonl").open("a", encoding="utf-8") as f:
            f.write(message + "\n")
        sent += 1
        print(message, flush=True)
        with db.transaction():
            db.execute(
                "UPDATE triggers SET notified_at=CURRENT_TIMESTAMP WHERE id=%s",
                (row["id"],),
            )
    export(db, folder / "stream.csv", "SELECT * FROM stream ORDER BY id DESC")
    cards = opportunities(db, now or datetime.now(timezone.utc), ())
    client_history.publish(db,folder,cards)
    write_csv(
        folder / "opportunities.csv",
        [
            "status",
            "kind",
            "action",
            "signal_count",
            "reinforced",
            "inn",
            "company",
            "region",
            "okved",
            "event_type",
            "product",
            "rationale",
            "published",
            "quote",
            "url",
            "proof",
        ],
        cards,
    )
    temp = folder / "opportunities.tmp"
    temp.write_text(json.dumps(cards, ensure_ascii=False, indent=2), encoding="utf8")
    temp.replace(folder / "opportunities.json")
    events = db.execute("""SELECT e.*, n.case_ref, n.url, n.published
                           FROM events e JOIN news n ON n.id=e.news_id
                           WHERE e.status='validated'""").fetchall()
    ranking = rank_companies(events, top_n=10, now=now)
    temp = folder / "ranking.tmp"
    temp.write_text(json.dumps(ranking, ensure_ascii=False, indent=2), encoding="utf8")
    temp.replace(folder / "ranking.json")
    return sent
