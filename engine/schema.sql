PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS news(
 id INTEGER PRIMARY KEY, source TEXT NOT NULL, url TEXT UNIQUE NOT NULL,
 title TEXT NOT NULL, body TEXT NOT NULL, published TEXT, collected TEXT DEFAULT CURRENT_TIMESTAMP,
 status TEXT DEFAULT 'new', keywords TEXT, case_ref TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS queue ON news(status);
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY, news_id INTEGER NOT NULL REFERENCES news(id),
 event_type TEXT NOT NULL, subject TEXT, object TEXT, quote TEXT NOT NULL,
 claimed_inn TEXT, sector TEXT, amount_rub INTEGER, weight INTEGER, basis TEXT,
 warning TEXT, map_status TEXT DEFAULT 'pending', inn TEXT, matches TEXT DEFAULT '[]',
 status TEXT DEFAULT 'pending', is_valid INTEGER, reason TEXT, approved TEXT DEFAULT '[]',
 UNIQUE(news_id,event_type,quote)
);
CREATE INDEX IF NOT EXISTS facts ON events(news_id);
CREATE TABLE IF NOT EXISTS triggers(
 id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL REFERENCES events(id),
 inn TEXT NOT NULL, company TEXT NOT NULL, okved TEXT, region TEXT,
 event_type TEXT NOT NULL, kind TEXT NOT NULL, product TEXT NOT NULL, rationale TEXT,
 active INTEGER DEFAULT 1, notified_at TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(event_id,inn,kind,product)
);
BEGIN;
DROP VIEW IF EXISTS companies;
DROP VIEW IF EXISTS stream;
CREATE VIEW stream AS
 SELECT t.*,e.quote,e.weight,e.basis,n.url,n.source,n.published
 ,CASE WHEN t.kind='risk' THEN NULL
       WHEN e.event_type IN ('tender','contract') THEN 2 ELSE 1 END AS priority
 FROM triggers t JOIN events e ON e.id=t.event_id JOIN news n ON n.id=e.news_id
 WHERE t.active=1 AND e.is_valid=1;
CREATE VIEW companies AS
 SELECT inn,company,region,okved,
 max(priority) AS priority,
 max(CASE WHEN kind='sale' THEN weight END) AS potential_rub,
 count(DISTINCT CASE WHEN kind='sale' THEN event_id END) AS opportunities,
 group_concat(DISTINCT CASE WHEN kind='sale' THEN product END) AS offers,
 group_concat(DISTINCT CASE WHEN kind='risk' THEN product END) AS risks
 FROM stream GROUP BY inn,company,region,okved;
COMMIT;
