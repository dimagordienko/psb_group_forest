import csv
import json
import os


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


def run(db, folder):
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
    return sent
