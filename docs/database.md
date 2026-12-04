# Хранилище

engine/schema.sql создаёт ровно три прикладные таблицы и два представления. Даты сбора и уведомления записываются в UTC. Дата публикации хранится как получена. ИНН всегда текст.

| Таблица | Единица записи | Состояние |
|---|---|---|
| news | Одна публикация с уникальным url, заголовком, текстом и источником | new → filtered либо accepted → parsed |
| events | Факт, уникальный по news_id, типу и цитате | pending → validated или rejected. map_status хранится отдельно |
| triggers | Один продукт или риск по паре event_id и inn | active, notified_at |

Связи news.id → events.news_id → triggers.event_id. matches и approved содержат JSON-снимки кандидатов и допущенных компаний. Это позволяет развернуть отраслевой факт на несколько ИНН без четвёртой таблицы. Внешний реестр остаётся CSV.

Откройте events.sqlite любым SQLite-клиентом. Полезные запросы

```sql
SELECT status, count(*) FROM news GROUP BY status;
SELECT n.url,e.quote,e.map_status,e.reason,e.basis
FROM events e JOIN news n ON n.id=e.news_id WHERE e.is_valid=0;
SELECT inn,quote,product,rationale,url FROM stream;
SELECT * FROM companies ORDER BY priority DESC,potential_rub DESC,opportunities DESC;
PRAGMA integrity_check;
```

Сбор фиксируется отдельно. В полном цикле обработка от фильтра до правил атомарна. Представления пересоздаются при открытии, таблицы сохраняются. Перед изменением колонок остановите процесс, сделайте копию базы и подготовьте миграцию. CREATE TABLE IF NOT EXISTS существующие колонки не обновляет.
