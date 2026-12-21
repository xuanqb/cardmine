-- 背面分块向量索引（独立于 vec_kp，仅供卡片详情页「相似卡」只读检索）。

CREATE TABLE IF NOT EXISTS kp_back_chunk (
  id          INTEGER PRIMARY KEY,
  kp_id       INTEGER NOT NULL REFERENCES knowledge_point(id) ON DELETE CASCADE,
  chunk_index INTEGER NOT NULL,
  heading     TEXT NOT NULL DEFAULT '',
  text        TEXT NOT NULL,
  back_hash   TEXT NOT NULL,
  UNIQUE(kp_id, chunk_index)
);

CREATE INDEX IF NOT EXISTS ix_kp_back_chunk_kp ON kp_back_chunk(kp_id);

CREATE TABLE IF NOT EXISTS kp_back_embedding (
  chunk_id INTEGER PRIMARY KEY REFERENCES kp_back_chunk(id) ON DELETE CASCADE,
  dim      INTEGER NOT NULL,
  vector   BLOB NOT NULL
);
