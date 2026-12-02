-- 向量来源绑定：记录生成向量时卡片的正面归一化文本，
-- 正面变化（含 Anki 拉取、冲突取目标）或卡片 id 被复用时据此自动重算。

CREATE TABLE IF NOT EXISTS kp_embedding_meta (
  kp_id      INTEGER PRIMARY KEY REFERENCES knowledge_point(id) ON DELETE CASCADE,
  front_norm TEXT NOT NULL
);
