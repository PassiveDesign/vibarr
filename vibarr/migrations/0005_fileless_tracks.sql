-- VIBARR-17 (v0.9.0): the catalogue also holds tracks that have no file.
-- Forward-only and additive.  track_ref is NOT rebuilt: video and candidate reference it with
-- ON DELETE SET NULL, and dropping it with foreign keys on would clear every link.
-- Every existing row was imported with a file, so the default 1 is correct for all of them.
-- A fileless track has has_file = 0 and an empty filename and path.

ALTER TABLE track_ref ADD COLUMN has_file INTEGER NOT NULL DEFAULT 1;

-- The track-match rule looks candidates up by video id alone.
CREATE INDEX IF NOT EXISTS idx_candidate_video ON candidate(video_id);
