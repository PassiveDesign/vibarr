-- M2: rebuild video so status may also be 'ignored' (SQLite cannot alter a CHECK), and add the
-- failure/ignore fields: error_message, failed_at, ignored_at, failure_count.  Forward-only;
-- every existing column, constraint, default and row is carried across.  No table references
-- video by foreign key, so the drop is safe.

CREATE TABLE video_new (
  video_id         TEXT PRIMARY KEY,               -- YouTube id
  artist_id        INTEGER NOT NULL REFERENCES artist(id) ON DELETE CASCADE,
  track_ref_id     INTEGER REFERENCES track_ref(id) ON DELETE SET NULL,
  match_confidence REAL,
  version_note     TEXT,
  content_type     TEXT NOT NULL DEFAULT 'music_video'
                   CHECK (content_type IN ('music_video','live','lyrics','concert','interview','behind_the_scenes')),
  title            TEXT NOT NULL,
  song_title       TEXT,
  album            TEXT,
  year             INTEGER,
  duration_s       INTEGER,
  published_at     TEXT,
  views            INTEGER,
  channel_id       TEXT,
  uploader         TEXT,
  thumb_url        TEXT,
  description      TEXT,
  status           TEXT NOT NULL
                   CHECK (status IN ('discovered','queued','downloading','downloaded','unlinked','failed','skipped','rejected','ignored')),
  score            INTEGER,
  signals_json     TEXT,
  decision         TEXT CHECK (decision IN ('auto','approved','rejected')),
  path             TEXT,
  size_bytes       INTEGER,
  quality          TEXT,
  error_class      TEXT,
  yt_dlp_version   TEXT,
  downloaded_at    TEXT,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL,
  error_message    TEXT,
  failed_at        TEXT,
  ignored_at       TEXT,
  failure_count    INTEGER NOT NULL DEFAULT 0
);

INSERT INTO video_new (
  video_id, artist_id, track_ref_id, match_confidence, version_note, content_type, title,
  song_title, album, year, duration_s, published_at, views, channel_id, uploader, thumb_url,
  description, status, score, signals_json, decision, path, size_bytes, quality, error_class,
  yt_dlp_version, downloaded_at, created_at, updated_at
)
SELECT
  video_id, artist_id, track_ref_id, match_confidence, version_note, content_type, title,
  song_title, album, year, duration_s, published_at, views, channel_id, uploader, thumb_url,
  description, status, score, signals_json, decision, path, size_bytes, quality, error_class,
  yt_dlp_version, downloaded_at, created_at, updated_at
FROM video;

DROP TABLE video;
ALTER TABLE video_new RENAME TO video;

CREATE INDEX IF NOT EXISTS idx_video_artist ON video(artist_id);
CREATE INDEX IF NOT EXISTS idx_video_status ON video(status);
CREATE INDEX IF NOT EXISTS idx_video_track  ON video(track_ref_id);
