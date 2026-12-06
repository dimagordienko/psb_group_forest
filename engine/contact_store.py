"""Shared PostgreSQL contact records for signals and regional hypotheses."""
from datetime import datetime, timedelta, timezone

from .company_contacts import EMAIL, FNS, load, valid_inn

DELAYS = {"found": timedelta(days=30), "missing": timedelta(days=1), "error": timedelta(hours=2)}


def eligible(inn):
    return isinstance(inn, str) and len(inn) == 10 and valid_inn(inn)


def record(db, inn, status, email, checked):
    if not eligible(inn) or status not in DELAYS or checked.tzinfo is None:
        raise ValueError("Invalid registry result")
    if status == "found":
        if not isinstance(email, str) or not EMAIL.fullmatch(email):
            raise ValueError("Invalid email")
        email = email.lower()
    else:
        email = None
    db.execute("""
        INSERT INTO company_contacts AS c(inn,status,email,source,checked_at,retry_at)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (inn) DO UPDATE SET
          status=excluded.status,email=excluded.email,source=excluded.source,
          checked_at=excluded.checked_at,retry_at=excluded.retry_at
        WHERE c.checked_at < excluded.checked_at
    """, (inn, status, email, FNS, checked, checked + DELAYS[status]))


def import_verified(db, root, now):
    # Earlier formats did not cross-check the tax registration section.
    for inn, item in load(root).items():
        if not isinstance(item, dict) or item.get("format") != 3 or item.get("status") != "found":
            continue
        try:
            checked = datetime.fromisoformat(item["checked"])
            if checked <= now:
                record(db, inn, "found", item["email"], checked)
        except (KeyError, TypeError, ValueError):
            continue


def due(db, now, limit=20):
    rows = db.execute("""
        WITH companies AS (
          SELECT payload->>'inn' AS inn, bool_or(active) AS live,
                 bool_or(category='event') AS has_event
          FROM client_history WHERE category IN ('event','prospect')
          GROUP BY 1
        )
        SELECT q.inn FROM companies q LEFT JOIN company_contacts c USING (inn)
        WHERE c.retry_at IS NULL OR c.retry_at<=%s
        ORDER BY q.live DESC,q.has_event DESC,c.retry_at NULLS FIRST,q.inn
    """, (now,))
    return [r["inn"] for r in rows if eligible(r["inn"])][:limit]


def attach(db, rows, now=None):
    now = now or datetime.now(timezone.utc)
    inns = list({r.get("inn") for r in rows if eligible(r.get("inn"))})
    records = {r["inn"]: r for r in db.execute(
        "SELECT * FROM company_contacts WHERE inn=ANY(%s)", (inns,)
    )} if inns else {}
    for row in rows:
        inn = row.get("inn")
        row.pop("publication_contacts", None)
        row.update(contacts=[], contact_status="pending" if eligible(inn) else "unsupported",
                   contact_checked=None)
        item = records.get(inn)
        if not item or item["source"] != FNS or item["checked_at"] > now:
            continue
        checked = item["checked_at"].isoformat()
        row.update(contact_status=item["status"], contact_checked=checked)
        if item["status"] == "found":
            email = item["email"] or ""
            if item["retry_at"] <= now or not EMAIL.fullmatch(email):
                row["contact_status"] = "pending"
                continue
            row["contacts"].append(dict(kind="email", value=email, source="ЕГРЮЛ ФНС",
                                        url=FNS, checked=checked))
