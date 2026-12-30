-- Run individually in the Cloudflare D1 Console.
SELECT * FROM cr_state;

SELECT (SELECT count(*) FROM cr_series) AS stored_series,
       (SELECT count(*) FROM cr_catalog) AS visible_series,
       count(*) AS seasons, sum(json_array_length(episodes)) AS episodes
FROM cr_seasons;

SELECT id,title,checked,issue,misses,blocked FROM cr_series
WHERE issue<>'' OR misses>0 OR blocked=1 ORDER BY issue LIMIT 80;

SELECT id,title,year,collected_seasons,collected_episodes FROM cr_catalog
WHERE search_key LIKE 'demon slayer%' LIMIT 20;

SELECT id,title FROM cr_catalog
WHERE EXISTS (SELECT 1 FROM json_each(doc,'$.audio_locales') WHERE value='te-IN') LIMIT 20;

SELECT season_id, number,title, json_extract(doc,'$.duration_ms') AS duration_ms
FROM cr_episodes WHERE series_id='G4PH0WXVJ' ORDER BY season_id,position LIMIT 25;

SELECT id,title,json_extract(doc,'$.tenant_categories') AS categories
FROM cr_catalog WHERE json_type(doc,'$.tenant_categories')='array' LIMIT 10;
