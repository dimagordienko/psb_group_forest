import json
import os
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from urllib.parse import urlencode
from uuid import UUID

from .contracts import Publication
from .source_adapters import Collected, Page


MOSCOW = timezone(timedelta(hours=3))


def text(value):
    return value.strip() if isinstance(value, str) else ""


def timestamp(value):
    return datetime.combine(date.fromisoformat(value), time.min, MOSCOW).isoformat()


class RegistryApiAdapter:
    endpoint: str
    inn_pattern = re.compile(r"[0-9]{10}(?:[0-9]{2})?")

    def __init__(self, cfg: dict, download):
        if cfg.get("url") != self.endpoint:
            raise ValueError(f"Укажите адрес API КЛИК {self.endpoint}")
        self.token_env = cfg.get("token_env")
        if not self.token_env:
            raise ValueError("Укажите имя переменной окружения с ключом API КЛИК")
        inns = cfg.get("inns")
        if not isinstance(inns, list) or not inns or any(
            not self.inn_pattern.fullmatch(text(inn)) for inn in inns
        ):
            raise ValueError("Список ИНН содержит значение, которое не поддерживает этот метод API КЛИК")
        self.source = cfg["name"]
        self.inns = tuple(dict.fromkeys(inn.strip() for inn in inns))
        inn_key = sha256(",".join(self.inns).encode("ascii")).hexdigest()
        self.entrypoint = f"{self.endpoint}#{inn_key}"
        self.download = download

    def start_cursor(self, saved: str | None = None) -> str:
        return saved if saved is not None else f"{self.inns[0]}:1"

    def page(self, cursor: str) -> Page:
        inn, separator, value = cursor.partition(":")
        if not separator or inn not in self.inns or not re.fullmatch(r"[1-9][0-9]{0,8}", value):
            raise ValueError("Некорректная позиция чтения API КЛИК")
        number = int(value)
        token = os.getenv(self.token_env, "").strip()
        if not token or any(char.isspace() for char in token):
            raise ValueError(f"Укажите ключ API КЛИК в переменной {self.token_env}")
        raw, _ = self.download(
            self.endpoint,
            data=json.dumps({"inn": inn, "page": number}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        response = json.loads(raw, parse_float=Decimal)
        if not isinstance(response, dict) or response.get("success") is not True:
            raise ValueError("API КЛИК вернул ошибку запроса")
        records = response.get("data")
        meta = response.get("meta")
        if not isinstance(records, list) or not isinstance(meta, dict):
            raise ValueError("Некорректный формат ответа API КЛИК")
        pages = meta.get("pages", 0 if not records and response.get("found") is False else None)
        if (
            type(pages) is not int or pages < 0 or (records and pages < number)
            or ("page" in meta and meta["page"] != number)
        ):
            raise ValueError("Некорректная пагинация в ответе API КЛИК")

        items = []
        skipped = 0
        for record in records:
            if not isinstance(record, dict):
                skipped += 1
                continue
            try:
                publication = self.publication(record, inn)
            except (KeyError, TypeError, ValueError):
                skipped += 1
                continue
            if publication is None:
                skipped += 1
            else:
                items.append(Collected(publication))

        if number < pages:
            next_cursor = f"{inn}:{number + 1}"
        else:
            following = self.inns[self.inns.index(inn) + 1:]
            next_cursor = f"{following[0]}:1" if following else None
        return Page(items, next_cursor=next_cursor, skipped=skipped)


class ArbitrationAdapter(RegistryApiAdapter):
    endpoint = "https://apiclick.ru/api/v1/arbitration/inn"

    def publication(self, record, inn):
        number = text(record["case_number"]).upper()
        if not number:
            raise ValueError("Отсутствует номер арбитражного дела")
        case_id = UUID(text(record["case_id"]))
        title = f"Арбитражное дело № {number}"
        published = timestamp(record["reg_date"])
        details = [f"{title} от {published[:10]}"]
        if court := text(record.get("court")):
            details.append(f"суд — {court}")
        if kind := text(record.get("type_name")):
            details.append(f"категория — {kind}")
        sides = []
        for key, label in (("plaintiffs", "Истцы"), ("respondents", "Ответчики")):
            parties = []
            for party in record.get(key) or []:
                if not isinstance(party, dict) or not (name := text(party.get("name"))):
                    continue
                party_inn = text(party.get("inn"))
                parties.append(f"{name} (ИНН {party_inn})" if party_inn else name)
            if parties:
                sides.append(f"{label} — {', '.join(sorted(set(parties)))}")
        details.extend(sides)
        return Publication(
            source=self.source,
            url=f"https://kad.arbitr.ru/Card/{case_id}",
            title=title,
            body=". ".join(details) + ".",
            published=published,
            case_ref=f"arbitration-{number}",
        )


class FsspAdapter(RegistryApiAdapter):
    endpoint = "https://apiclick.ru/api/v1/fssp/legal"
    inn_pattern = re.compile(r"[0-9]{10}")

    def publication(self, record, inn):
        debtor = record["debtor"]
        proceeding = record["proceeding"]
        if not isinstance(debtor, dict) or not isinstance(proceeding, dict):
            raise ValueError("Отсутствуют сведения о должнике или исполнительном производстве")
        # The API can return similar organizations. Store only a confirmed INN match.
        if text(debtor.get("inn")) != inn:
            return None
        number = text(proceeding["number"]).upper()
        name = text(debtor["name"])
        if not number or not name:
            raise ValueError("Отсутствуют номер производства или наименование должника")
        published = timestamp(proceeding["date"])
        title = f"Исполнительное производство № {number}"
        details = [f"{title} от {published[:10]} в отношении {name} (ИНН {inn})"]
        if subject := text(record.get("subject")):
            details.append(f"Предмет исполнения — {subject}")
        amount = record.get("amount")
        if type(amount) is int or isinstance(amount, Decimal) and amount.is_finite():
            details.append(f"Сумма по данным источника — {amount:.2f} руб.")
        ended = record.get("ended")
        if isinstance(ended, dict) and ended.get("date"):
            published = timestamp(ended["date"])
            details.append(f"Дата окончания или прекращения — {published[:10]}")
            if grounds := text(ended.get("grounds")):
                details.append(f"Основание — {grounds}")
        query = urlencode({"is[variant]": 3, "is[ip_number]": number})
        return Publication(
            source=self.source,
            url=f"https://fssp.gov.ru/iss/ip/?{query}",
            title=title,
            body=". ".join(details).rstrip(".") + ".",
            published=published,
            case_ref=f"fssp-{number}",
        )
