-- 拆卡后同一句提及要同时挂在多张卡上，唯一性下沉到「同一句话 + 同一张卡」。
DROP INDEX IF EXISTS ux_mention_post_text;
CREATE UNIQUE INDEX ux_mention_post_text_unattached
  ON mention(post_id, raw_text) WHERE kp_id IS NULL;
CREATE UNIQUE INDEX ux_mention_post_text_kp
  ON mention(post_id, raw_text, kp_id) WHERE kp_id IS NOT NULL;
