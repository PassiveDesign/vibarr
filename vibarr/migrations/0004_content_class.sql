-- VIBARR-8 (v0.8.0): content-type screening columns on video.
-- Forward-only and additive (no table rebuild): five nullable columns, no defaults, no
-- backfill UPDATE -- existing rows keep NULL in all five until `classify-content` runs.
--
--   content_class           one of the thirteen content.content.CLASSES values
--                           (official_music_video, official_visualizer, official_lyric,
--                           official_audio, live, concert, interview, behind_the_scenes,
--                           cover, remix, instrumental, karaoke, unmarked)
--   content_class_source    which evidence produced it: title | probe | info_json | description
--   content_class_evidence  JSON {marker, match, field} recorded by the classifier
--   probed_title            the YouTube oEmbed title when the probe succeeded (NULL on failure)
--   probed_at               UTC timestamp of the probe attempt (success or failure)

ALTER TABLE video ADD COLUMN content_class TEXT;
ALTER TABLE video ADD COLUMN content_class_source TEXT;
ALTER TABLE video ADD COLUMN content_class_evidence TEXT;
ALTER TABLE video ADD COLUMN probed_title TEXT;
ALTER TABLE video ADD COLUMN probed_at TEXT;
