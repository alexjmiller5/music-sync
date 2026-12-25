CREATE VIEW playlist_members AS
-- Which songs belong in each playlist, worked out from the facts in Soma.
-- Curated and archive playlists hold what was put there by hand (their saved rows).
-- A smart playlist holds the songs its rule matches; New songs holds the songs that
-- most recently came your way. Music Sync evaluates this same text over its own copy
-- of the catalog (core/rules.py), so Soma and the app cannot disagree about a rule.
-- Rule references nest at most two deep (smart.py refuses deeper ones).
-- This file starts with CREATE so `soma sql` logs it as a schema change.
WITH
rule AS MATERIALIZED (
  SELECT id AS pid, rule AS r,
         json_extract(rule, '$.latest_arrivals') AS arrivals,
         json_extract(rule, '$.latest_likes') AS likes
  FROM playlists
  WHERE deleted_at IS NULL AND kind IN ('smart', 'inbox') AND json_valid(rule)
),
ref AS MATERIALIZED (
  -- The rules a rule refers to: wanted = 1 must match one of them, 0 must match none.
  SELECT r.pid, w.value AS other, 1 AS wanted
  FROM rule r, json_each(r.r, '$.matches_rule_ids_any') w
  UNION ALL
  SELECT r.pid, w.value, 0 FROM rule r, json_each(r.r, '$.not_matches_rule_ids') w
),
hit AS MATERIALIZED (
  -- Per rule, the songs found in the playlists it names (k is the rule key naming
  -- them) and the songs captured the way it asks, gathered once so each song is
  -- looked up instead of searched for. Three terms: the hub allows five per compound.
  SELECT r.pid, k.value AS k, ps.song_id AS sid
  FROM rule r,
       json_each('["$.genre_any.playlist_ids","$.in_playlist_ids_any","$.not_in_playlist_ids"]') k,
       json_each(r.r, k.value) w
  JOIN playlist_songs ps ON ps.playlist_id = w.value AND ps.deleted_at IS NULL
  UNION
  -- Rules written before playlists were referenced by ID name them instead.
  SELECT r.pid, k.value, ps.song_id
  FROM rule r, json_each('["$.in_playlist_any","$.not_in_playlist"]') k, json_each(r.r, k.value) w
  JOIN playlists p ON p.name = w.value AND p.deleted_at IS NULL
  JOIN playlist_songs ps ON ps.playlist_id = p.id AND ps.deleted_at IS NULL
  UNION
  SELECT r.pid, 'captured', e.to_ref
  FROM rule r JOIN provenance e
    ON e.from_kind = json_extract(r.r, '$.captured_by') AND e.to_kind = 'songs'
   AND e.rel = 'imported_from' AND e.deleted_at IS NULL
),
curated AS (
  -- When a song first entered a curated playlist, removed rows included.
  SELECT ps.song_id, min(julianday(ps.added_at)) AS at
  FROM playlist_songs ps
  JOIN playlists p ON p.id = ps.playlist_id AND p.kind = 'curated' AND p.deleted_at IS NULL
  WHERE ps.added_at IS NOT NULL
  GROUP BY ps.song_id
),
gone AS (
  -- When a song last left New songs, for rows removed before songs recorded it.
  SELECT ps.song_id, max(ps.deleted_at) AS at
  FROM playlist_songs ps
  JOIN playlists p ON p.id = ps.playlist_id AND p.kind = 'inbox' AND p.deleted_at IS NULL
  WHERE ps.deleted_at IS NOT NULL
  GROUP BY ps.song_id
),
song AS MATERIALIZED (
  -- came: when you first said you want the song, the later of its latest Shazam and
  -- your own find. Only a song with neither stands at its like, and a like on or after
  -- the song entered a curated playlist does not count.
  SELECT s.id, s.liked, s.liked_at, s.first_year, s.deezer_genres, s.mb_tags, s.artists, s.first_seen,
         s.spotify_ids, coalesce(s.new_songs_left_at, g.at) AS new_songs_left_at,
         coalesce(nullif(max(coalesce(julianday(s.shazam_last_at), 0),
                             coalesce(julianday(s.found_at), 0)), 0),
                  CASE WHEN s.liked = 1 AND s.liked_at IS NOT NULL
                            AND (c.at IS NULL OR c.at > julianday(s.liked_at))
                       THEN julianday(s.liked_at) END) AS came
  FROM songs s LEFT JOIN curated c ON c.song_id = s.id LEFT JOIN gone g ON g.song_id = s.id
  WHERE s.deleted_at IS NULL
),
own AS MATERIALIZED (
  -- A rule's own conditions, before the rules it refers to.
  SELECT r.pid, s.id AS sid
  FROM rule r JOIN song s
  WHERE r.arrivals IS NULL
    AND (json_extract(r.r, '$.first_year.lt') IS NULL
         OR s.first_year < json_extract(r.r, '$.first_year.lt'))
    AND (json_extract(r.r, '$.first_year.gte') IS NULL
         OR s.first_year >= json_extract(r.r, '$.first_year.gte'))
    AND (json_extract(r.r, '$.first_year.between') IS NULL
         OR s.first_year BETWEEN json_extract(r.r, '$.first_year.between[0]')
                             AND json_extract(r.r, '$.first_year.between[1]'))
    AND (json_extract(r.r, '$.liked_after') IS NULL
         OR s.liked_at >= json_extract(r.r, '$.liked_after'))
    AND (json_extract(r.r, '$.not_isrcs') IS NULL
         OR upper(s.id) NOT IN (SELECT upper(value) FROM json_each(r.r, '$.not_isrcs')))
    AND (json_extract(r.r, '$.artists_any') IS NULL
         OR EXISTS (SELECT 1 FROM json_each(s.artists) a
                    JOIN json_each(r.r, '$.artists_any') w ON w.value = a.value))
    AND (json_extract(r.r, '$.deezer_genres_any') IS NULL
         OR EXISTS (SELECT 1 FROM json_each(s.deezer_genres) g
                    JOIN json_each(r.r, '$.deezer_genres_any') w ON w.value = g.value))
    AND (json_extract(r.r, '$.mb_tags_any') IS NULL
         OR EXISTS (SELECT 1 FROM json_each(s.mb_tags) g
                    JOIN json_each(r.r, '$.mb_tags_any') w ON lower(w.value) = g.value))
    AND (json_extract(r.r, '$.genre_any') IS NULL
         OR EXISTS (SELECT 1 FROM json_each(s.deezer_genres) g
                    JOIN json_each(r.r, '$.genre_any.deezer') w ON w.value = g.value)
         OR EXISTS (SELECT 1 FROM json_each(s.mb_tags) g
                    JOIN json_each(r.r, '$.genre_any.mb_tags_contain') w
                      ON instr(lower(g.value), lower(w.value)) > 0)
         OR EXISTS (SELECT 1 FROM json_each(s.mb_tags) g
                    JOIN json_each(r.r, '$.genre_any.mb_tags_exact') w
                      ON lower(w.value) = g.value)
         OR EXISTS (SELECT 1 FROM hit h WHERE h.pid = r.pid AND h.k = '$.genre_any.playlist_ids' AND h.sid = s.id))
    AND (json_extract(r.r, '$.in_playlist_ids_any') IS NULL
         OR EXISTS (SELECT 1 FROM hit h WHERE h.pid = r.pid AND h.k = '$.in_playlist_ids_any' AND h.sid = s.id))
    AND (json_extract(r.r, '$.not_in_playlist_ids') IS NULL
         OR NOT EXISTS (SELECT 1 FROM hit h
                        WHERE h.pid = r.pid AND h.k = '$.not_in_playlist_ids' AND h.sid = s.id))
    AND (json_extract(r.r, '$.in_playlist_any') IS NULL
         OR EXISTS (SELECT 1 FROM hit h WHERE h.pid = r.pid AND h.k = '$.in_playlist_any' AND h.sid = s.id))
    AND (json_extract(r.r, '$.not_in_playlist') IS NULL
         OR NOT EXISTS (SELECT 1 FROM hit h
                        WHERE h.pid = r.pid AND h.k = '$.not_in_playlist' AND h.sid = s.id))
    AND (json_extract(r.r, '$.captured_by') IS NULL
         OR EXISTS (SELECT 1 FROM hit h
                    WHERE h.pid = r.pid AND h.k = 'captured' AND h.sid = s.id))
),
-- A "latest N likes" rule keeps the N most recently liked of its matches. m0, m1 and m2
-- are the matches with references resolved zero, one and two levels deep.
m0 AS MATERIALIZED (
  SELECT pid, sid FROM (
    SELECT o.pid, o.sid, r.likes, s.liked, s.liked_at,
           row_number() OVER (PARTITION BY o.pid
             ORDER BY (s.liked = 1 AND s.liked_at IS NOT NULL) DESC,
                      julianday(s.liked_at) DESC, s.id DESC) AS n
    FROM own o JOIN rule r ON r.pid = o.pid JOIN song s ON s.id = o.sid)
  WHERE likes IS NULL OR (liked = 1 AND liked_at IS NOT NULL AND n <= likes)
),
m1 AS MATERIALIZED (
  SELECT pid, sid FROM (
    SELECT o.pid, o.sid, r.likes, s.liked, s.liked_at,
           row_number() OVER (PARTITION BY o.pid
             ORDER BY (s.liked = 1 AND s.liked_at IS NOT NULL) DESC,
                      julianday(s.liked_at) DESC, s.id DESC) AS n
    FROM own o JOIN rule r ON r.pid = o.pid JOIN song s ON s.id = o.sid
    WHERE (NOT EXISTS (SELECT 1 FROM ref f WHERE f.pid = o.pid AND f.wanted = 1)
           OR EXISTS (SELECT 1 FROM ref f JOIN m0 m ON m.pid = f.other AND m.sid = o.sid
                      WHERE f.pid = o.pid AND f.wanted = 1))
      AND NOT EXISTS (SELECT 1 FROM ref f JOIN m0 m ON m.pid = f.other AND m.sid = o.sid
                      WHERE f.pid = o.pid AND f.wanted = 0))
  WHERE likes IS NULL OR (liked = 1 AND liked_at IS NOT NULL AND n <= likes)
),
m2 AS MATERIALIZED (
  SELECT pid, sid FROM (
    SELECT o.pid, o.sid, r.likes, s.liked, s.liked_at,
           row_number() OVER (PARTITION BY o.pid
             ORDER BY (s.liked = 1 AND s.liked_at IS NOT NULL) DESC,
                      julianday(s.liked_at) DESC, s.id DESC) AS n
    FROM own o JOIN rule r ON r.pid = o.pid JOIN song s ON s.id = o.sid
    WHERE (NOT EXISTS (SELECT 1 FROM ref f WHERE f.pid = o.pid AND f.wanted = 1)
           OR EXISTS (SELECT 1 FROM ref f JOIN m1 m ON m.pid = f.other AND m.sid = o.sid
                      WHERE f.pid = o.pid AND f.wanted = 1))
      AND NOT EXISTS (SELECT 1 FROM ref f JOIN m1 m ON m.pid = f.other AND m.sid = o.sid
                      WHERE f.pid = o.pid AND f.wanted = 0))
  WHERE likes IS NULL OR (liked = 1 AND liked_at IS NOT NULL AND n <= likes)
),
ruled AS (
  -- Smart playlists: liked matches, newest first by when each came your way (a latest
  -- likes rule by like time); songs with no such time follow, newest catalogued first.
  SELECT m.pid, m.sid,
         row_number() OVER (PARTITION BY m.pid ORDER BY
           CASE WHEN r.likes IS NOT NULL THEN julianday(s.liked_at) ELSE s.came END DESC NULLS LAST,
           CASE WHEN r.likes IS NULL AND s.came IS NULL THEN s.first_seen END DESC,
           CASE WHEN r.likes IS NULL AND s.came IS NULL THEN s.id END ASC,
           s.id DESC) AS position
  FROM m2 m JOIN rule r ON r.pid = m.pid JOIN song s ON s.id = m.sid
  WHERE s.liked = 1 OR json_extract(r.r, '$.include_unliked')
  UNION ALL
  -- New songs: the latest arrivals with a Spotify recording, minus those that left the
  -- playlist since they last came your way.
  SELECT pid, sid, position FROM (
    SELECT r.pid, s.id AS sid, r.arrivals,
           row_number() OVER (PARTITION BY r.pid ORDER BY s.came DESC, s.id DESC) AS position
    FROM rule r JOIN song s
    WHERE r.arrivals IS NOT NULL AND s.came IS NOT NULL
      AND json_array_length(coalesce(s.spotify_ids, '[]')) > 0
      AND (s.new_songs_left_at IS NULL OR julianday(s.new_songs_left_at) < s.came))
  WHERE position <= arrivals
)
SELECT pid || ':' || sid AS id, pid AS playlist_id, sid AS song_id, position FROM ruled
UNION ALL
SELECT ps.id, ps.playlist_id, ps.song_id, NULL
FROM playlist_songs ps
JOIN playlists p ON p.id = ps.playlist_id AND p.deleted_at IS NULL
                AND p.kind NOT IN ('smart', 'inbox')
WHERE ps.deleted_at IS NULL;
