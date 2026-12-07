-- 合集子篇序号与块级断点续切暂存表
ALTER TABLE mention ADD COLUMN unit_no INTEGER NOT NULL DEFAULT 0;

DROP INDEX IF EXISTS ux_mention_post_text_unattached;
CREATE UNIQUE INDEX ux_mention_post_text_unattached
  ON mention(post_id, unit_no, raw_text) WHERE kp_id IS NULL;

DROP INDEX IF EXISTS ux_mention_post_text_kp;
CREATE UNIQUE INDEX ux_mention_post_text_kp
  ON mention(post_id, unit_no, raw_text, kp_id) WHERE kp_id IS NOT NULL;

CREATE TABLE extract_chunk (
  id           INTEGER PRIMARY KEY,
  post_id      INTEGER NOT NULL REFERENCES post(id) ON DELETE CASCADE,
  content_hash TEXT NOT NULL,
  chunk_index  INTEGER NOT NULL,
  unit_no      INTEGER NOT NULL DEFAULT 0,
  section      TEXT,
  status       TEXT NOT NULL DEFAULT 'pending',
  result_json  TEXT,
  error_msg    TEXT,
  attempts     INTEGER NOT NULL DEFAULT 0,
  updated_at   TEXT NOT NULL
);

CREATE UNIQUE INDEX ux_extract_chunk_post_hash_idx
  ON extract_chunk(post_id, content_hash, chunk_index);
