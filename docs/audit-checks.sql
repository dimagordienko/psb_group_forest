-- Только чтение. Для другого пути вывода замените имя схемы на значение из журнала app.
BEGIN READ ONLY;
SET LOCAL search_path TO msp_4e5229b608be4ef20f30;
SELECT current_database(), current_schema(), now(), version_num FROM alembic_version;
SELECT table_name, table_type FROM information_schema.tables
WHERE table_schema=current_schema() ORDER BY table_name;

-- Отделяем входные документы от синтетических. Признак фильтра восстановлен по тексту.
SELECT source,status,count(*) AS documents,
 count(*) FILTER (WHERE keywords LIKE 'Отсеяно%') AS filtered_out,
 count(*) FILTER (WHERE coalesce(keywords,'')='') AS unknown_filter,
 count(*) FILTER (WHERE source!='regional-demand' AND keywords<>'' AND keywords NOT LIKE 'Отсеяно%') AS marked_passed,
 count(*) FILTER (WHERE EXISTS (SELECT 1 FROM events e WHERE e.news_id=n.id)) AS with_events
FROM news n GROUP BY source,status ORDER BY 1,2;

SELECT n.source,e.event_type,e.map_status,e.status,e.is_valid,
 e.reason::jsonb->>'reason_code' AS main_reason,count(*) AS facts
FROM events e JOIN news n ON n.id=e.news_id GROUP BY 1,2,3,4,5,6 ORDER BY 7 DESC;
SELECT source,last_status,last_success_at,runs,successes,failures,interruptions FROM collection_state ORDER BY 1;
SELECT count(*) AS active_offers,count(DISTINCT inn) AS companies FROM stream;
SELECT category,origin,active,count(*) AS stored_rows,count(DISTINCT event_key) AS distinct_keys,
 count(DISTINCT payload->>'inn') AS distinct_inn FROM client_history GROUP BY 1,2,3 ORDER BY 1,2;
-- В общей ленте один продукт по одному событию учитывается один раз.
SELECT count(DISTINCT event_key) AS events,
 count(DISTINCT (event_key,payload->>'kind',payload->>'product')) AS offers
FROM client_history WHERE category='event';
WITH firms AS (
 SELECT payload->>'inn' AS inn,bool_or(category='prospect') AS candidate,
 bool_or(category='event') AS direct FROM client_history
 WHERE coalesce(payload->>'inn','')<>'' GROUP BY 1
)
SELECT count(*) AS total,count(*) FILTER (WHERE candidate) AS candidates,
 count(*) FILTER (WHERE direct) AS direct,count(*) FILTER (WHERE candidate AND direct) AS overlap
FROM firms;
-- Повторяем выбор предпочтительного снимка кандидата из engine/client_history.py.
WITH cards AS (
 SELECT DISTINCT ON (event_key) payload FROM client_history WHERE category='prospect'
 ORDER BY event_key,active DESC,origin DESC,id DESC
)
SELECT payload->'proof'->'channels' AS channels,
 count(DISTINCT payload->>'inn') AS firms,
 count(DISTINCT (payload->>'region',payload->'proof'->>'sector')) AS groups_found
FROM cards GROUP BY 1;
ROLLBACK;
