"""Reconsider only previously filtered publications that match current risk rules."""

import argparse
import json
import re
from collections import Counter

from .scheduler import ROOT, connect, read


def recheck(db, rules, apply=False):
    patterns = [re.compile(r["pattern"], re.I) for r in rules.values() if r.get("risk")]
    counts = Counter()
    rows = db.execute("""
        SELECT id,source,title,body,content_fingerprint FROM news n
        WHERE status='parsed' AND starts_with(keywords,'Отсеяно · ')
          AND NOT starts_with(source,'chat:')
          AND NOT EXISTS (SELECT 1 FROM events WHERE news_id=n.id)
    """)
    for row in rows:
        text = (row["title"] + "\n" + row["body"]).casefold()
        if not any(pattern.search(text) for pattern in patterns):
            continue
        if apply and not db.execute("""
            UPDATE news n SET status='new'
            WHERE id=%s AND content_fingerprint=%s AND status='parsed'
              AND starts_with(keywords,'Отсеяно · ')
              AND NOT EXISTS (SELECT 1 FROM events WHERE news_id=n.id)
        """, (row["id"], row["content_fingerprint"])).rowcount:
            continue
        counts[row["source"]] += 1
    return dict(counts)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--apply", action="store_true", help="Queue matches for normal processing")
    args = cli.parse_args()
    with connect(ROOT / "runtime/live", migrate=False) as db, db.transaction():
        print(json.dumps(recheck(db, read(ROOT / "config/rules.yaml"), args.apply)))
