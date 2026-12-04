def run(db, rules):
    words = {w.casefold() for rule in rules.values() for w in rule["keywords"]}
    for row in db.execute("SELECT * FROM news WHERE status='new'").fetchall():
        text = (row["title"] + " " + row["body"]).casefold()
        hits = sorted(w for w in words if w in text)
        db.execute(
            "UPDATE news SET status=?,keywords=? WHERE id=?",
            ("accepted" if hits else "filtered", ", ".join(hits), row["id"]),
        )
