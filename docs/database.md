# Хранилище

[Alembic](migrations.md) ведёт служебную таблицу alembic_version и создаёт ровно три прикладные таблицы и два представления. Даты сбора и уведомления записываются в UTC. Дата публикации хранится как получена. ИНН всегда текст.

| Таблица | Единица записи | Состояние |
|---|---|---|
| news | Одна публикация с уникальным url, заголовком, текстом и источником | new → parsed либо accepted → parsed |
| events | Факт, уникальный по news_id, типу и цитате | pending → validated или rejected. map_status хранится отдельно |
| triggers | Один продукт или риск по паре event_id и inn | active, notified_at |

Связи news.id → events.news_id → triggers.event_id. matches и approved содержат JSON-снимки кандидатов и допущенных компаний. Это позволяет развернуть отраслевой факт на несколько ИНН без четвёртой таблицы. Внешний реестр остаётся CSV.

Выберите схему из журнала в pgAdmin. Полезные запросы

```sql
SELECT status, count(*) FROM news GROUP BY status;
SELECT n.url,e.quote,e.map_status,e.reason,e.basis
FROM events e JOIN news n ON n.id=e.news_id WHERE e.is_valid=0;
SELECT inn,quote,product,rationale,url FROM stream;
SELECT * FROM companies ORDER BY priority DESC,potential_rub DESC,opportunities DESC;
SELECT current_schema();
```

Сбор фиксируется отдельно. Фильтр фиксируется отдельно. Каждая новость обрабатывается в своей транзакции. Представления изменяются миграциями. Перед изменением колонок остановите процесс, сделайте копию базы и подготовьте миграцию. CREATE TABLE IF NOT EXISTS существующие колонки не обновляет.

[Задачи команды и критерии готовности](team-roadmap.md)
