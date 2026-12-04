import json


def run(db, rules):
    db.execute("UPDATE triggers SET active=0")
    for e in db.execute("SELECT * FROM events WHERE is_valid=1 AND status='validated'"):
        rule = rules[e["event_type"]]
        for c in json.loads(e["approved"]):
            sales = list(rule.get("sale", []))
            if c["okved"].split(".")[0] in ("47", "56"):
                sales.extend(rule.get("retail", []))
            for kind, products in [("sale", sales), ("risk", rule.get("risk", []))]:
                for product in products:
                    db.execute(
                        """INSERT INTO triggers(event_id,inn,company,okved,region,event_type,
                                  kind,product,rationale) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
                                  ON CONFLICT(event_id,inn,kind,product) DO UPDATE SET
                                  active=1,company=excluded.company,okved=excluded.okved,
                                  region=excluded.region,rationale=excluded.rationale""",
                        (
                            e["id"],
                            c["inn"],
                            c["name"],
                            c["okved"],
                            c["region"],
                            e["event_type"],
                            kind,
                            product,
                            rule["why"],
                        ),
                    )
