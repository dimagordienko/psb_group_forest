# Хранилище

[Alembic](migrations.md) ведёт версию схемы в `alembic_version`. На ревизии `0008` модель содержит десять таблиц. Представления `stream` и `companies` показывают активную выдачу. Храните ИНН как текст, чтобы сохранить ведущие нули.

| Таблица | Что хранится |
|---|---|
| news | Публикация с уникальным URL и исходной датой published. Фильтр переводит new в accepted или сразу в parsed. После успешного разбора статус становится parsed. Возможен отзыв retracted |
| events | Факт с ключом (news_id, event_type, quote_hash). Сопоставление отражает map_status. После проверки pending сменяется на validated, rejected или needs_manual_review |
| triggers | Рекомендация с ключом (event_id, inn, kind, product). Один факт может дать несколько продуктов. active отвечает за видимость, notified_at фиксирует отправку |
| publication_revisions, publication_origins, collection_state | Версии публикаций, происхождение и состояние сбора |
| client_history | Накопленная клиентская лента |
| pipeline_runs, pipeline_errors | Прогоны конвейера и ошибки |
| company_contacts | Состояние проверки публичного контакта по ИНН |

Связи проходят через `events.news_id → news.id` и `triggers.event_id → events.id`. В `events.matches` и `events.approved` лежат JSON-снимки кандидатов и допущенных компаний. После валидации текстовое поле `events.reason` содержит JSON с ключами `reason_code`, `reason_text` и `evidence`. Реестр компаний читается из CSV.

Выберите схему из журнала в pgAdmin. Полезные запросы

```sql
SELECT status, count(*) FROM news GROUP BY status;
SELECT n.url,e.quote,e.map_status,e.reason,e.basis
FROM events e JOIN news n ON n.id=e.news_id WHERE e.status IN ('rejected', 'needs_manual_review');
SELECT inn,quote,product,rationale,url FROM stream;
SELECT * FROM companies ORDER BY priority DESC NULLS LAST, potential_rub DESC NULLS LAST, opportunities DESC NULLS LAST, inn;
SELECT current_schema();
```

Сбор фиксируется отдельно. Фильтр фиксируется отдельно. Каждая новость обрабатывается в своей транзакции. Представления изменяются миграциями. Перед изменением колонок остановите процесс, сделайте копию базы и подготовьте миграцию. CREATE TABLE IF NOT EXISTS существующие колонки не обновляет.

[Задачи команды и критерии готовности](team-roadmap.md)
