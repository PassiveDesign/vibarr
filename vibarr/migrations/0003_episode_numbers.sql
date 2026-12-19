-- M3 (v0.7.0): persisted Season 01 episode numbers for the plex-series share layout.
-- Forward-only.  SQLite adds the nullable column in place, so every existing column and row
-- survives untouched (no table rebuild).  Only already-placed (obtained) rows are numbered:
-- per artist in the deterministic order (published_at ascending with NULL/empty last, then
-- video_id).  Unplaced rows keep NULL until they are placed; a new placement appends
-- MAX(episode_number) + 1 for its artist and is never renumbered (idx_video_episode).

ALTER TABLE video ADD COLUMN episode_number INTEGER;

WITH ordered AS (
  SELECT video_id,
         ROW_NUMBER() OVER (
           PARTITION BY artist_id
           ORDER BY (published_at IS NULL OR published_at = ''), published_at, video_id
         ) AS rn
  FROM video
  WHERE status IN ('downloaded', 'unlinked')
    AND path IS NOT NULL AND path <> ''
)
UPDATE video
   SET episode_number = (SELECT rn FROM ordered WHERE ordered.video_id = video.video_id)
 WHERE video_id IN (SELECT video_id FROM ordered);

CREATE UNIQUE INDEX IF NOT EXISTS idx_video_episode
  ON video(artist_id, episode_number) WHERE episode_number IS NOT NULL;
