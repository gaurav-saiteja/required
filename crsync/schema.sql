CREATE TABLE IF NOT EXISTS cr_state (id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL, region TEXT NOT NULL, ready INTEGER NOT NULL DEFAULT 0, last_scan INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS cr_series (
 id TEXT PRIMARY KEY, title TEXT NOT NULL, search_key TEXT NOT NULL, year INTEGER,
 doc TEXT NOT NULL CHECK(json_valid(doc)), fingerprint TEXT NOT NULL, signal TEXT NOT NULL,
 due INTEGER NOT NULL, checked INTEGER NOT NULL DEFAULT 0, issue TEXT NOT NULL DEFAULT '',
 misses INTEGER NOT NULL DEFAULT 0, missing_at INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cr_seasons (
 id TEXT PRIMARY KEY, series_id TEXT NOT NULL REFERENCES cr_series(id), title TEXT NOT NULL,
 doc TEXT NOT NULL CHECK(json_valid(doc)), episodes TEXT NOT NULL CHECK(json_type(episodes)='array'),
 fingerprint TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS cr_parent ON cr_seasons(series_id);
CREATE INDEX IF NOT EXISTS cr_title ON cr_series(search_key COLLATE NOCASE);
CREATE VIEW IF NOT EXISTS cr_catalog AS
 SELECT s.id,s.title,s.search_key,s.year,s.doc,s.issue,s.checked,
 (SELECT count(*) FROM cr_seasons t WHERE t.series_id=s.id AND t.active=1) AS collected_seasons,
 (SELECT sum(json_array_length(t.episodes)) FROM cr_seasons t WHERE t.series_id=s.id AND t.active=1) AS collected_episodes
 FROM cr_series s WHERE s.blocked=0 AND s.misses<2 AND EXISTS(SELECT 1 FROM cr_state WHERE ready=1)
 AND EXISTS(SELECT 1 FROM cr_seasons t WHERE t.series_id=s.id AND t.active=1 AND json_array_length(t.episodes)>0);
CREATE VIEW IF NOT EXISTS cr_episodes AS
 SELECT t.series_id,t.id AS season_id,json_extract(e.value,'$.id') AS id,
 json_extract(e.value,'$.title') AS title,json_extract(e.value,'$.episode') AS number,
 json_extract(e.value,'$.sequence_number') AS position,e.value AS doc
 FROM cr_seasons t JOIN cr_catalog s ON s.id=t.series_id, json_each(t.episodes) e WHERE t.active=1;
