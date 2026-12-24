-- 不可复用提问跳过标记：mention.status 新增 skipped，记录原因枚举与说明。
-- 未成卡唯一索引拆成「非跳过未成卡」与「被跳过提及」，使对齐失败的占位提及
-- 与被跳过提及可以共享同一 (post_id, unit_no, raw_text)。

ALTER TABLE mention ADD COLUMN skip_reason TEXT;
ALTER TABLE mention ADD COLUMN skip_detail TEXT;

DROP INDEX IF EXISTS ux_mention_post_text_unattached;
CREATE UNIQUE INDEX ux_mention_post_text_unattached
  ON mention(post_id, unit_no, raw_text)
  WHERE kp_id IS NULL AND status != 'skipped';

CREATE UNIQUE INDEX IF NOT EXISTS ux_mention_post_text_skipped
  ON mention(post_id, unit_no, raw_text)
  WHERE status = 'skipped' AND kp_id IS NULL;
