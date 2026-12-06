"""Public business contacts. Match the legal entity before exposing a value."""
import json
import re
from datetime import datetime, timedelta, timezone

from .mapper import valid_inn

FILE = "company-contacts.json"
FNS = "https://egrul.nalog.ru/"
EMAIL = re.compile(r"[A-Za-z0-9_+.-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}")
TTL = timedelta(days=30)
PHONE = re.compile(r"(?:\+7|8)(?:[ ()-]*\d){10}(?!\d)")
LABEL = re.compile(
    r"\b(?:контакты (?:компании|поставщика|организации)|телефон (?:компании|поставщика|организации)|"
    r"(?:почта|email|e-mail) (?:компании|поставщика|организации))\b", re.I
)


def published_contacts(text, inn):
    """Accept only explicitly labelled business contacts in a single-identity line."""
    if len(inn) != 10 or not valid_inn(inn):
        return []
    result = []
    for line in text.splitlines():
        if len(line) > 350 or re.search(
            r"редакц|журналист|заказчик|покупател|контактное лицо|личн(?:ый|ая)|автор статьи", line, re.I
        ):
            continue
        ids = re.findall(r"\bИНН\s*[:№]?\s*(\d+)\b", line, re.I)
        label = LABEL.search(line)
        if ids != [inn] or not label or len(re.findall(r"\b(?:ООО|ПАО|АО|ИП|ЗАО|ОАО)\b", line, re.I)) > 1:
            continue
        tail = re.split(r"\s*ИНН\s*[:№]?\s*\d+", line[label.end():], flags=re.I)
        contact = " ".join(tail)
        for kind, pattern in (("email", EMAIL), ("phone", PHONE)):
            for match in pattern.finditer(contact):
                value = match[0].lower()
                if kind == "phone":
                    value = "+7" + re.sub(r"\D", "", value)[1:]
                item = dict(kind=kind, value=value)
                if item not in result:
                    result.append(item)
    return result


def load(root):
    try:
        data = json.loads((root / FILE).read_text(encoding="utf8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def fresh(item, now):
    try:
        age = now - datetime.fromisoformat(item["checked"])
        return timedelta(0) <= age < (timedelta(hours=2) if item["status"] == "error" else TTL)
    except (KeyError, TypeError, ValueError):
        return False


def registry_email(text, inn):
    """Only the current legal entity's dedicated field, never addresses in history."""
    text = " ".join(text.split())
    header = text[:1200].split("включенные в Единый")[0]
    match = re.search(r"\bИНН\s*((?:\d\s*){10})(?!\d)", header, re.I)
    tax = re.search(r"\bИНН юридического лица\s+(\d{10})\b", text, re.I)
    identities = {"".join(m[1].split()) for m in (match, tax) if m}
    if identities != {inn} or not valid_inn(inn):
        raise ValueError("Extract identity mismatch")
    text = re.split(
        r"Сведения о (?:лице, имеющем право|участниках|филиалах|записях, внесенных)", text,
        maxsplit=1, flags=re.I,
    )[0]
    heading = r"Адрес электронной почты(?: юридического лица)?"
    field = re.search(
        heading + r"(?:\s+\d{1,4})?(?:\s+(?:" + heading + r"|E-?mail))?\s+(\S+)",
        text, re.I,
    )
    if not field:
        return None
    value = field[1].strip(".,;")
    if EMAIL.fullmatch(value):
        return value.lower()
    return None


def attach(rows, root, now=None):
    cache = load(root)
    now = now or datetime.now(timezone.utc)
    for row in rows:
        inn = row.get("inn") or ""
        item = cache.get(inn, {})
        row["contacts"] = []
        row["contact_status"] = "pending"
        if len(inn) != 10 or not valid_inn(inn):
            row["contact_status"] = "unsupported"
        elif fresh(item, now):
            row["contact_status"] = item["status"]
            value = item.get("email")
            if item["status"] == "found" and isinstance(value, str) and EMAIL.fullmatch(value):
                row["contacts"].append(dict(kind="email", value=value, source="ЕГРЮЛ ФНС",
                                            url=FNS, checked=item["checked"]))
        if len(inn) == 10 and valid_inn(inn) and not row.get("source", "").startswith("chat:"):
            contacts = row.get("publication_contacts")
            if contacts is None:
                contacts = published_contacts(row.get("quote", ""), inn)
            for contact in contacts:
                value = contact.get("value", "")
                pattern = {"email": EMAIL, "phone": PHONE}.get(contact.get("kind"))
                if pattern and pattern.fullmatch(value) and not any(c["value"] == value for c in row["contacts"]):
                    row["contacts"].append(dict(kind=contact["kind"], value=value,
                                                source="Публикация", url=row.get("url", ""),
                                                checked=row.get("published")))
