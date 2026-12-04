def run(db, rules):
    words = {w.casefold() for rule in rules.values() for w in rule["keywords"]}
    for row in db.execute(
        "SELECT * FROM news WHERE status='new' FOR UPDATE SKIP LOCKED"
    ).fetchall():
        text = (row["title"] + " " + row["body"]).casefold()
        hits = sorted(w for w in words if w in text)
        db.execute(
            "UPDATE news SET status=%s,keywords=%s WHERE id=%s",
            ("accepted" if hits else "parsed", ", ".join(hits), row["id"]),
        )
