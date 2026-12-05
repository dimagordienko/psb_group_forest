"""Адаптеры официальных выгрузок ЕИС и ЕГРЮЛ."""

import json
import re
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from pydantic import HttpUrl

from .contracts import Publication
from .source_adapters import Collected, Page

MAX_MEMBER_BYTES = 32 * 1024 * 1024
MOSCOW = timezone(timedelta(hours=3))
DAY = re.compile(r"(\d{4}-\d{2}-\d{2})(Z|[+-]\d{2}:\d{2})?")


def iso_date(value):
    if not isinstance(value, str) or not value:
        raise ValueError("Требуется дата документа")
    match = DAY.fullmatch(value)
    if match:
        value = match[1] + "T00:00:00" + (match[2] or "")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=MOSCOW)).isoformat()


def required(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Отсутствует обязательное поле")
    return " ".join(value.split())


def identifier(value, digits=None):
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        raise ValueError("Некорректный идентификатор")
    if digits and len(value) not in digits:
        raise ValueError("Некорректная длина идентификатора")
    return value


def rubles(value, currency):
    if currency not in {"RUB", "643"}:
        raise ValueError("Поддерживается цена в рублях")
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError("Некорректная цена")
    return f"{amount:f} руб."


def document(raw):
    root = ET.fromstring(raw)
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    return root


class ExportDirectory:
    suffixes = {".xml", ".zip"}

    def __init__(self, cfg, download):
        self.source = cfg["name"]
        self.folder = Path(cfg["directory"]).resolve()
        self.entrypoint = str(self.folder)

    def start_cursor(self, saved=None):
        self.names = sorted(
            path.name for path in self.folder.iterdir()
            if path.suffix.lower() in self.suffixes and path.is_file()
        )
        return saved if saved is not None else json.dumps(["", -1])

    def page(self, cursor):
        name, member = json.loads(cursor)
        if member == -1:
            index = bisect_right(self.names, name)
            if index == len(self.names):
                return Page([], success_cursor=cursor)
            name, member = self.names[index], 0
        else:
            index = self.names.index(name)

        file = self.folder / name
        if file.suffix.lower() == ".zip":
            with ZipFile(file) as archive:
                members = [
                    item for item in archive.infolist()
                    if not item.is_dir() and Path(item.filename).suffix.lower() in self.suffixes - {".zip"}
                ]
                if not members:
                    raise ValueError("В архиве отсутствуют документы")
                item = members[member]
                if item.file_size > MAX_MEMBER_BYTES:
                    raise ValueError("Документ выгрузки больше 32 МиБ")
                items, skipped = self.convert(Path(item.filename).suffix.lower(), archive.read(item))
                if member + 1 < len(members):
                    return Page(items, json.dumps([name, member + 1]), skipped=skipped)
        else:
            with file.open("rb") as stream:
                raw = stream.read(MAX_MEMBER_BYTES + 1)
            if len(raw) > MAX_MEMBER_BYTES:
                raise ValueError("Документ выгрузки больше 32 МиБ")
            items, skipped = self.convert(file.suffix.lower(), raw)

        if index + 1 < len(self.names):
            return Page(items, json.dumps([self.names[index + 1], 0]), skipped=skipped)
        return Page(items, skipped=skipped, success_cursor=json.dumps([name, -1]))


class EisAdapter(ExportDirectory):
    suffixes = {".xml", ".zip", ".json"}

    def convert(self, suffix, raw):
        if suffix == ".json":
            entries = json.loads(raw, parse_float=Decimal)
            if not isinstance(entries, list):
                raise ValueError("Ожидается JSON-массив событий закупок")
            convert = self.result
        else:
            root = document(raw)
            entries = [root] if root.tag == "contract" else root.findall("contract")
            if not entries:
                raise ValueError("Ожидается XML реестра контрактов 44-ФЗ")
            convert = self.contract

        items = []
        skipped = 0
        for entry in entries:
            try:
                items.append(convert(entry))
            except (ValueError, TypeError, InvalidOperation):
                skipped += 1
        return items, skipped

    def contract(self, entry):
        number = identifier(entry.findtext("regNum"))
        published = iso_date(entry.findtext("publishDate") or entry.findtext("signDate"))
        url = f"https://zakupki.gov.ru/epz/contract/contractCard/common-info.html?reestrNumber={number}"
        case_ref = f"eis:contract:{number}"
        if entry.findtext("currentContractStage") == "IN":
            return Collected(Publication(
                source=self.source, url=url, title=f"Аннулирован контракт № {number}",
                published=published, case_ref=case_ref,
            ), retracted=True)

        currency = entry.findtext("currency/code") or entry.findtext("currency/digitalCode")
        price = rubles(entry.findtext("price"), currency)
        suppliers = []
        for supplier in entry.findall("suppliers/supplier") + entry.findall("suppliersInfo/supplierInfo"):
            name, inn = self.supplier(supplier)
            suppliers.append(f"{name} (ИНН {inn})")
        if not suppliers:
            raise ValueError("Отсутствуют сведения о поставщиках")

        body = f"{', '.join(suppliers)} — поставщики по заключённому контракту № {number} на {price}."
        if len(suppliers) == 1:
            body = f"{suppliers[0]} заключил контракт № {number} на {price}."
        purchase = entry.findtext("foundation/fcsOrder/order/notificationNumber")
        if purchase:
            body += f" Извещение № {purchase}."
        title = f"Заключён контракт № {number}"
        return Collected(Publication(
            source=self.source, url=url, title=title, body=body,
            published=published, case_ref=case_ref,
        ))

    @staticmethod
    def supplier(supplier):
        entrepreneur = supplier.find("individualPersonRFIndEntr/EGRIPInfo")
        if entrepreneur is not None:
            parts = [entrepreneur.findtext(tag) for tag in ("lastName", "firstName", "middleName")]
            name = "ИП " + " ".join(part for part in parts if part)
            return required(name if parts[0] else None), identifier(entrepreneur.findtext("INN"), {12})

        details = supplier
        for path in ("legalEntityRF/EGRULInfo", "legalEntityRF", "organization", "supplierInfo"):
            node = supplier.find(path)
            if node is not None:
                details = node
                break
        name = required(next((
            value for tag in ("shortName", "fullName", "organizationName", "name")
            if (value := details.findtext(tag))
        ), None))
        inn = identifier(details.findtext("INN") or details.findtext("inn"), {10, 12})
        return name, inn

    def result(self, record):
        if not isinstance(record, dict):
            raise ValueError("Некорректная запись выгрузки ЕИС")
        stage = record.get("stage")
        published = iso_date(record.get("published"))
        if stage == "contract":
            number = identifier(record.get("contract_number"))
            case_ref = f"eis:contract:{number}"
            title = f"Заключён контракт № {number}"
            url = f"https://zakupki.gov.ru/epz/contract/contractCard/common-info.html?reestrNumber={number}"
            action = "заключил контракт"
        elif stage == "award":
            number = identifier(record.get("purchase_number"))
            lot = identifier(record.get("lot"))
            case_ref = f"eis:award:{number}:{lot}"
            title = f"Результаты закупки № {number}, лот {lot}"
            url = str(HttpUrl(required(record.get("record_url"))))
            action = "выиграл тендер"
        else:
            raise ValueError("Требуется стадия award или contract")

        retracted = record.get("retracted", False)
        if not isinstance(retracted, bool):
            raise ValueError("Некорректный признак отмены")
        if retracted:
            body = required(record.get("reason"))
            title = f"Отмена. {title}"
        else:
            name = required(record.get("supplier_name"))
            inn = identifier(record.get("supplier_inn"), {10, 12})
            price = rubles(record.get("price"), record.get("currency"))
            body = f"{name} (ИНН {inn}) {action} на {price}"
        return Collected(Publication(
            source=self.source, url=url, title=title, body=body,
            published=published, case_ref=case_ref,
        ), retracted=retracted)


class FnsAdapter(ExportDirectory):
    def convert(self, suffix, raw):
        root = document(raw)
        if root.tag != "EGRUL":
            raise ValueError("Ожидается XML ФНС с корневым элементом EGRUL")
        items = []
        skipped = 0
        for company in root.findall("СвЮЛ"):
            for entry in company.findall("СвЗапЕГРЮЛ"):
                try:
                    items.append(self.entry(company, entry))
                except ValueError:
                    skipped += 1
        return items, skipped

    def entry(self, company, entry):
        ogrn = identifier(company.get("ОГРН"), {13})
        inn = identifier(company.get("ИНН"), {10})
        grn = identifier(entry.get("ГРН"), {13})
        published = iso_date(entry.get("ДатаЗап"))
        names = company.find("СвНаимЮЛ")
        short = names.find("СвНаимЮЛСокр") if names is not None else None
        name = required(
            (short.get("НаимСокр") if short is not None else None)
            or ((names.get("НаимЮЛСокр") or names.get("НаимЮЛПолн")) if names is not None else None)
        )
        kind = entry.find("ВидЗап")
        operation = required(kind.get("НаимВидЗап") if kind is not None else None)
        title = f"ЕГРЮЛ. {operation}"
        return Collected(Publication(
            source=self.source,
            url=f"https://egrul.nalog.ru/index.html?ogrn={ogrn}&grn={grn}",
            title=title,
            body=f"{name} (ИНН {inn}, ОГРН {ogrn}). {operation}. ГРН {grn}.",
            published=published,
            case_ref=f"fns:egrul:{grn}",
        ))
