"""One publication, in an isolated schema. Only progress leaves the transaction."""

import json
import os
from datetime import datetime
from threading import Lock
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from pydantic import Field

from . import collector, filter, mapper, parser, registry_update, rules, validator
from .contracts import Contract, NonEmpty, Publication, Settings
from .database import ROOT, database_url, schema_for, upgrade
from .scoring import explain_score

busy = Lock()

# Summary of the reviewed RBC auction from the project archive. The INN comes
# from the registry. Only this exact input can reuse the historical review.
EXAMPLE = Publication(
    source="rbc",
    url="https://chr.rbc.ru/chr/freenews/69c64d5d9a7947bc1f55e1f2",
    title="Благоустройство набережной в Задонске",
    body="ООО «СК Руссград» (ИНН 4824064673) выиграло тендер на благоустройство "
    "набережной в Задонске, предложив выполнить работы за 88,7 млн рублей.",
    published="2026-03-27T11:52:45+00:00",
)


class Input(Contract):
    text: NonEmpty = Field(max_length=30000)
    title: str = Field(default="", max_length=500)
    published: str = ""
    demo: bool = False
    trusted: bool = False
    # Older clients omit this field and expect automatic replay of the example.
    at_publication: bool | None = None

    def publication(self, now):
        if self.at_publication and not self.published:
            raise ValueError("Publication date required for replay")
        date = datetime.fromisoformat(self.published) if self.published else now
        if date.tzinfo is None:
            raise ValueError("Timezone required")
        if (
            not self.demo
            and self.published
            and self.title.strip() == EXAMPLE.title
            and self.text == EXAMPLE.body
            and date == datetime.fromisoformat(EXAMPLE.published)
        ):
            return EXAMPLE.model_copy()
        return Publication(
            source="manual-preview",
            url=f"https://example.invalid/{uuid4().hex}",
            title=self.title.strip() or "Ручная публикация",
            body=self.text,
            published=date.isoformat(),
        )


def run(runtime, item, options, now, show):
    # Alembic provisions the same tables/views as the scheduler, even before
    # the first live collection. No filesystem writes to the mounted runtime.
    folder = runtime / "manual-preview"
    show("collect", "running", "Подготовка отдельной схемы PostgreSQL")
    upgrade(folder)
    with (
        psycopg.connect(database_url(), row_factory=dict_row) as db,
        db.transaction(force_rollback=True),
    ):
        db.execute(
            sql.SQL("SET LOCAL search_path TO {}").format(
                sql.Identifier(schema_for(folder))
            )
        )
        policy = rules.current_policy()
        cfg = Settings.model_validate_json(
            (ROOT / "config/settings.json").read_text(encoding="utf-8-sig")
        ).model_dump()
        archived = item == EXAMPLE
        replay = archived if options.at_publication is None else options.at_publication
        if replay:
            now = datetime.fromisoformat(item.published)
        if archived:
            cfg["confirmed_urls"].append(item.url)
            trust = "РБК · публикация подтверждена в архиве."
        elif options.trusted:
            cfg["trusted_sources"].append(item.source)
            trust = "Источник условно доверенный"
        else:
            trust = "Ручной источник без подтверждения"
        collector.save(db, item.model_dump())
        show(
            "collect",
            "ok",
            item.title,
            [f"Публикация {item.published}", f"Проверка {now.isoformat()}", trust],
        )

        show("filter", "running")
        filter.run(db, policy)
        news = db.execute("SELECT status,keywords FROM news").fetchone()
        passed = news["status"] == "accepted"
        show(
            "filter",
            "ok" if passed else "warning",
            "Пройдён" if passed else "Отсеяно",
            [news["keywords"]],
        )
        if not passed:
            return "Фильтр отсеял публикацию."

        mode = "LLM" if os.getenv("LLM_URL") else "Локальные шаблоны"
        show("parse", "running", mode)
        failed = parser.run(db, policy, now=now)
        news = db.execute("SELECT status,parse_error FROM news").fetchone()
        if failed or news["status"] != "parsed":
            show(
                "parse",
                "error",
                mode,
                [news["parse_error"] or "Не удалось извлечь события"],
            )
            return "Ошибка разбора. Для повторной попытки запустите проверку ещё раз."

        def events():
            return db.execute("SELECT * FROM events ORDER BY id").fetchall()

        facts = events()
        labels = {e["id"]: f"№{i} · {e['event_type']}" for i, e in enumerate(facts, 1)}
        show(
            "parse",
            "ok" if facts else "warning",
            f"{mode} · событий {len(facts)}",
            [
                " · ".join(
                    filter_value
                    for filter_value in (
                        labels[e["id"]],
                        e["subject"],
                        e["claimed_inn"],
                        e["object"],
                        e["quote"],
                        f"{e['amount_rub']} ₽" if e["amount_rub"] is not None else None,
                        e["warning"],
                    )
                    if filter_value
                )
                for e in facts
            ],
        )
        if not facts:
            return "Парсер не выделил событий."

        registry = (
            ROOT / "data/demo.csv"
            if options.demo
            else registry_update.active_registry(
                runtime / "registry", ROOT / "data/registry.csv"
            )
        )
        name = "Демореестр" if options.demo else f"Рабочий реестр · {registry.name}"
        if archived:
            with registry.open(encoding="utf-8-sig") as stream:
                stream.readline()
                if not stream.readline():
                    registry = ROOT / "data/preview-registry.csv"
                    name = "Рабочий реестр пуст. Использована выписка МСП от 10.11.2026 для примера РБК."
        show("map", "running", name)
        mapper.run(db, registry)
        mapped = events()
        statuses = {
            "mapped": "Найдено",
            "not_found": "Нет совпадений",
            "ambiguous": "Несколько кандидатов",
            "conflict": "Противоречие",
        }
        lines = []
        for e in mapped:
            matches = json.loads(e["matches"] or "[]")
            companies = [
                f"{c['name']} · ИНН {c['inn']} · {c.get('method', '')}"
                for c in matches[:10]
            ]
            if len(matches) > 10:
                companies.append(f"Показаны 10 из {len(matches)}")
            lines.append(
                "\n".join(
                    [
                        labels[e["id"]]
                        + " · "
                        + statuses.get(e["map_status"], e["map_status"]),
                        *companies,
                    ]
                )
            )
        show(
            "map",
            "ok" if all(e["map_status"] == "mapped" for e in mapped) else "warning",
            name,
            lines,
        )

        show("validate", "running")
        validator.run(db, cfg, now)
        checked = events()
        valid = [e for e in checked if e["status"] == "validated"]
        date_rejected = any(
            json.loads(e["reason"])["reason_code"] == "invalid_date" for e in checked
        )
        date_hint = (
            f"Дата публикации вне допустимого срока ({cfg['max_age_days']} дн.). "
            "Для исторического прогона выберите «Проверять на дату публикации»."
        )
        decisions = {
            "validated": "Подтверждено",
            "rejected": "Отклонено",
            "needs_manual_review": "Нужна ручная проверка",
        }
        show(
            "validate",
            "ok" if len(valid) == len(checked) else "warning",
            f"Подтверждено {len(valid)} из {len(checked)}"
            + (f". {date_hint}" if date_rejected else ""),
            [
                f"{labels[e['id']]} · {decisions[e['status']]} · {json.loads(e['reason'])['reason_text']}"
                for e in checked
            ],
        )
        if not valid:
            if date_rejected:
                return date_hint
            return "Нет подтверждённых событий для скоринга и подбора продуктов."

        show("score", "running")
        lines = []
        for e in valid:
            score = explain_score(e)
            detail = (
                (
                    f"{score['base_weight']} × {score['amount_adjustment']:g} = {score['score']:g}. "
                    + score["evidence"]["amount_basis"]
                )
                if score
                else "Нет оценки"
            )
            lines.append(labels[e["id"]] + " · " + detail)
        show("score", "ok", "Баллы подтверждённых событий", lines)

        show("rules", "running")
        rules.run(db, policy)
        products = db.execute(
            "SELECT * FROM triggers WHERE active=1 ORDER BY id"
        ).fetchall()
        show(
            "rules",
            "ok" if products else "warning",
            f"Сработало правил по продуктам и рискам · {len(products)}",
            [
                f"{labels[t['event_id']]} · {t['product']}\n{t['rationale']}"
                for t in products
            ],
        )
        show("output", "running")
        rows = db.execute("SELECT * FROM stream ORDER BY id").fetchall()
        show(
            "output",
            "ok",
            "Предпросмотр ленты без отправки",
            [
                f"{labels[t['event_id']]} · {t['company']} · ИНН {t['inn']}\n{t['product']}"
                for t in rows
            ],
        )
        return f"Проверка завершена. Сигналов для ленты · {len(rows)}."
