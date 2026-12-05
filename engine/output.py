import csv
import json
import os

from .scoring import rank_companies


def export(db, path, query):
    cursor = db.execute(query)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow([col[0] for col in cursor.description])
        for row in cursor:
            writer.writerow(
                [
                    "'" + v
                    if isinstance(v, str)
                    and v.lstrip().startswith(("=", "+", "-", "@"))
                    else v
                    for v in row.values()
                ]
            )
    os.replace(tmp, path)


def run(db, folder, now=None):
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
    export(
        db, folder / "stream.csv",
        """SELECT s.*, n.title, n.keywords, n.case_ref, e.reason AS validation_reason,
                  e.map_status
           FROM stream s JOIN events e ON e.id=s.event_id
           JOIN news n ON n.id=e.news_id ORDER BY s.id DESC""",
    )
    events = db.execute("""SELECT e.*, n.case_ref, n.url, n.published
                           FROM events e JOIN news n ON n.id=e.news_id
                           WHERE e.status='validated'""").fetchall()
    ranking = rank_companies(events, top_n=10, now=now)
    temp = folder / "ranking.tmp"
    temp.write_text(json.dumps(ranking, ensure_ascii=False, indent=2), encoding="utf8")
    temp.replace(folder / "ranking.json")
    return sent
