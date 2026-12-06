import json
import re
from functools import lru_cache
from pathlib import Path

PRODUCT_POLICY = "P1.1"
POLICY_FILE = Path(__file__).resolve().parents[1] / "config" / "rules.yaml"
_GUARANTEE = r"(?:банковск|независим)\w*\s+гаранти\w*\s+(?:на\s+)?(?:обеспечение\s+)?исполнения\s+(?:контракта|договора)"
_REQUIRED = re.compile(
    rf"\b(?:(?:требуется|необходима|должен\s+предоставить|обязан\s+предоставить)\s+{_GUARANTEE}|"
    rf"{_GUARANTEE}\s+(?:обязательна|необходима))\b", re.I
)
_UNCERTAIN = re.compile(r"\b(?:не|нет|если|возможно|якобы|ранее|отмен\w*|добровольн\w*|вправе|может|друг\w*\s+(?:контракт|договор)\w*)\b|\?", re.I)


@lru_cache(maxsize=1)
def _read_policy(stamp):
    return json.loads(POLICY_FILE.read_text(encoding="utf-8-sig"))


def current_policy():
    return _read_policy(POLICY_FILE.stat().st_mtime_ns)


def eligible(rule, product, event):
    gate = rule.get("requires", {}).get(product)
    if gate is None:
        return True
    if gate == "execution_guarantee":
        quote = event.get("quote") or ""
        return bool(_REQUIRED.search(quote)) and not bool(_UNCERTAIN.search(quote))
    raise ValueError(f"Unknown product condition: {gate}")


def rationale(rule, product):
    return rule.get("product_why", {}).get(product, rule["why"])


def historical_product(row, policy, *, recorded=False):
    """Recheck only previously issued recommendations, without revalidating the fact."""
    initial = row.get("rationale", "")
    if recorded:
        return dict(row, policy_view="recorded", product_policy=row.get("product_policy"))

    def unassessed(reason):
        return dict(row, policy_view="unassessed", product_policy=None,
                    rationale=reason, qualification=reason, recorded_rationale=initial)

    kind, product = row.get("kind"), row.get("product")
    rule = policy.get(row.get("event_type"))
    if not rule or kind not in {"sale", "risk"} or not (row.get("quote") or "").strip():
        return unassessed("В сохранённой записи недостаточно сведений для проверки применимости.")
    retail = rule.get("retail", []) if kind == "sale" else []
    products = [*rule.get(kind, []), *retail]
    if product not in products:
        return None
    if product in retail:
        if not row.get("okved"):
            return unassessed("В сохранённой записи отсутствует ОКВЭД для проверки розничного профиля.")
        if row["okved"].split(".")[0] not in ("47", "56"):
            return None
    if not eligible(rule, product, row):
        return None
    return dict(row, rationale=rationale(rule, product), recorded_rationale=initial,
                product_policy=PRODUCT_POLICY, policy_view="current",
                qualification=("Уточнить потребность у компании до предложения продукта."
                               if kind == "sale" else "Проверить актуальность обстоятельств."))


def run(db, rules):
    """Пересчитываем активные предложения. Отозванное основание не должно оставить активный продукт."""
    db.execute("UPDATE triggers SET active=0")
    for e in db.execute("SELECT * FROM events WHERE is_valid=1 AND status='validated'"):
        rule = rules[e["event_type"]]
        for c in json.loads(e["approved"]):
            sales = list(rule.get("sale", []))
            if c["okved"].split(".")[0] in ("47", "56"):
                sales.extend(rule.get("retail", []))
            for kind, products in [("sale", sales), ("risk", rule.get("risk", []))]:
                for product in products:
                    if not eligible(rule, product, e):
                        continue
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
                            rationale(rule, product),
                        ),
                    )
