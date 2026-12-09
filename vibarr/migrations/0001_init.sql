-- M0 schema: the complete v0.1.0 schema. Forward-only; later milestones add no tables.
-- Timestamps are TEXT ISO-8601 UTC.  Booleans are INTEGER 0/1.  JSON lives in *_json columns.

CREATE TABLE IF NOT EXISTS artist (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  mbid              TEXT,                          -- MusicBrainz foreignArtistId
  name              TEXT NOT NULL,
  sort_name         TEXT,
  lidarr_artist_id  INTEGER,
  plex_rating_key   TEXT,
  monitored         INTEGER NOT NULL DEFAULT 1,
  enabled           INTEGER NOT NULL DEFAULT 1,     -- per-artist control
  has_track_files    INTEGER NOT NULL DEFAULT 0,
  overview           TEXT,
  content_types      TEXT NOT NULL DEFAULT '{"music_video":true,"live":false,"lyrics":false,"concert":false,"interview":false,"behind_the_scenes":false}',
  max_videos        INTEGER,                       -- NULL = no per-artist cap
  only_matched_track INTEGER NOT NULL DEFAULT 0,
  backfill_depth     INTEGER,                      -- NULL = use VIBARR_BACKFILL_DEPTH
  quality_cap        INTEGER,                       -- NULL = use VIBARR_MAX_HEIGHT
  last_synced_at     TEXT,
  created_at         TEXT NOT NULL,
  updated_at         TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_artist_mbid   ON artist(mbid) WHERE mbid IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_artist_lidarr ON artist(lidarr_artist_id) WHERE lidarr_artist_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_artist_name   ON artist(name);

CREATE TABLE IF NOT EXISTS artist_channel (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  artist_id   INTEGER NOT NULL REFERENCES artist(id) ON DELETE CASCADE,
  channel_id  TEXT NOT NULL,
  url         TEXT,
  role        TEXT NOT NULL CHECK (role IN ('official','vevo','topic','label','inferred')),
  verified    INTEGER NOT NULL DEFAULT 0,
  source      TEXT NOT NULL CHECK (source IN ('lidarr_links','musicbrainz','search','override')),
  approved_by TEXT,                                -- NULL until a human approves; 'auto' for trusted seeds
  added_at    TEXT NOT NULL,
  UNIQUE (artist_id, channel_id)
);
CREATE INDEX IF NOT EXISTS idx_channel_artist ON artist_channel(artist_id);
CREATE INDEX IF NOT EXISTS idx_channel_cid    ON artist_channel(channel_id);

CREATE TABLE IF NOT EXISTS track_ref (
  id                     INTEGER PRIMARY KEY AUTOINCREMENT,
  artist_id              INTEGER NOT NULL REFERENCES artist(id) ON DELETE CASCADE,
  lidarr_track_id        INTEGER UNIQUE,
  lidarr_album_id        INTEGER,
  mbid                   TEXT,                     -- foreignRecordingId
  title                  TEXT NOT NULL,
  title_variants         TEXT NOT NULL DEFAULT '[]',
  album_title            TEXT,
  album_year             INTEGER,
  duration_ms            INTEGER,                  -- as Lidarr reports it (brief: milliseconds)
  absolute_track_number  INTEGER,
  filename               TEXT NOT NULL,            -- exact basename from trackFile.path — never re-derived
  path                   TEXT NOT NULL,             -- absolute container path from trackFile.path
                                                -- NOT NULL by design: only tracks WITH a file are imported (§M1.1 filter)
  created_at             TEXT NOT NULL,
  updated_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_track_artist ON track_ref(artist_id);
CREATE INDEX IF NOT EXISTS idx_track_path   ON track_ref(path);
CREATE INDEX IF NOT EXISTS idx_track_title ON track_ref(title);

CREATE TABLE IF NOT EXISTS candidate (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  artist_id     INTEGER NOT NULL REFERENCES artist(id) ON DELETE CASCADE,
  video_id      TEXT NOT NULL,                     -- YouTube id
  track_ref_id  INTEGER REFERENCES track_ref(id) ON DELETE SET NULL,
  title         TEXT NOT NULL,                     -- raw upload title
  song_title    TEXT,
  album         TEXT,
  year          INTEGER,
  duration_s    INTEGER,
  published_at  TEXT,
  channel_id    TEXT,
  channel_role  TEXT,
  thumb_url     TEXT,
  source        TEXT NOT NULL CHECK (source IN ('ytmusic_omv','imvdb','channel_enum','search')),
  views         INTEGER,                          -- view count at discovery; NULL = source reports none (median rule §0.5)
  score         INTEGER NOT NULL,
  signals_json  TEXT NOT NULL,                     -- ONE shape with video.signals_json (§0.5)
  status        TEXT NOT NULL CHECK (status IN ('pending','auto','approved','rejected')),
  decided_at    TEXT,
  decided_by    TEXT,                              -- 'auto' | 'user'
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  UNIQUE (artist_id, video_id)
);
CREATE INDEX IF NOT EXISTS idx_candidate_status ON candidate(status);
CREATE INDEX IF NOT EXISTS idx_candidate_score  ON candidate(score);

CREATE TABLE IF NOT EXISTS video (
  video_id         TEXT PRIMARY KEY,               -- YouTube id
  artist_id        INTEGER NOT NULL REFERENCES artist(id) ON DELETE CASCADE,
  track_ref_id     INTEGER REFERENCES track_ref(id) ON DELETE SET NULL,
  match_confidence REAL,                          -- §0.5 matching formula
  version_note     TEXT,
  content_type     TEXT NOT NULL DEFAULT 'music_video'
                   CHECK (content_type IN ('music_video','live','lyrics','concert','interview','behind_the_scenes')),
  title            TEXT NOT NULL,
  song_title       TEXT,                          -- cleaned song title, never the raw upload title
  album            TEXT,
  year             INTEGER,
  duration_s       INTEGER,
  published_at     TEXT,
  views            INTEGER,                       -- copied from candidate at promote time; NULL = unknown (§0.5 rule 6)
  channel_id       TEXT,
  uploader         TEXT,
  thumb_url        TEXT,
  description      TEXT,
  status           TEXT NOT NULL
                   CHECK (status IN ('discovered','queued','downloading','downloaded','unlinked','failed','skipped','rejected')),
  score            INTEGER,
  signals_json     TEXT,
  decision         TEXT CHECK (decision IN ('auto','approved','rejected')),
  path             TEXT,                          -- absolute container path of the placed file
  size_bytes       INTEGER,
  quality          TEXT,                          -- e.g. "1080p"
  error_class      TEXT,                          -- §M3 failure classes
  yt_dlp_version   TEXT,                          -- recorded per download (brief: download engine)
  downloaded_at    TEXT,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_video_artist ON video(artist_id);
CREATE INDEX IF NOT EXISTS idx_video_status ON video(status);
CREATE INDEX IF NOT EXISTS idx_video_track  ON video(track_ref_id);

CREATE TABLE IF NOT EXISTS job (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  type            TEXT NOT NULL
                  CHECK (type IN ('sync_artists','sync_tracks','resolve_channels','discover','download','plex_refresh','cleanup')),
  payload_json    TEXT NOT NULL DEFAULT '{}',
  state           TEXT NOT NULL CHECK (state IN ('queued','running','done','failed','cancelled','dead')),
  attempts        INTEGER NOT NULL DEFAULT 0,
  max_attempts    INTEGER NOT NULL DEFAULT 3,
  priority        INTEGER NOT NULL DEFAULT 0,     -- higher runs first
  next_attempt_at TEXT,
  log_path        TEXT,
  error           TEXT,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_state ON job(state, next_attempt_at);

CREATE TABLE IF NOT EXISTS setting (
  key         TEXT PRIMARY KEY,
  value_json  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);                                                -- runtime UI state: pause flag, debounce timestamps, per-run values

CREATE TABLE IF NOT EXISTS event (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  ts        TEXT NOT NULL,
  kind      TEXT NOT NULL,                        -- e.g. 'file_placed','file_removed','candidate_rejected','plex_refresh'
  artist_id INTEGER,
  video_id  TEXT,
  job_id    INTEGER,
  payload_json TEXT NOT NULL DEFAULT '{}'
);                                                -- audit: every misname/delete-capable decision with its inputs
CREATE INDEX IF NOT EXISTS idx_event_ts    ON event(ts);
CREATE INDEX IF NOT EXISTS idx_event_kind  ON event(kind);
CREATE INDEX IF NOT EXISTS idx_event_video ON event(video_id);

CREATE TABLE IF NOT EXISTS schema_migrations (
  version    INTEGER PRIMARY KEY,
  applied_at TEXT NOT NULL
);
