-- 切题失败的可观测性与重试上限
ALTER TABLE post ADD COLUMN ai_error TEXT;
ALTER TABLE post ADD COLUMN ai_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE post ADD COLUMN ai_last_attempt_at TEXT;

-- 同 feed 同 URL 的重复面经（较晚入库、且从未产出提及）直接放弃切题，
-- 避免与成功的那条一起被每个抓取周期反复重试。
UPDATE post
   SET ai_status = 'abandoned',
       ai_error = '与同 URL 的较早面经重复，已跳过切题'
 WHERE ai_status IN ('pending', 'failed')
   AND id NOT IN (SELECT MIN(id) FROM post GROUP BY feed_id, url)
   AND NOT EXISTS (SELECT 1 FROM mention WHERE mention.post_id = post.id);
