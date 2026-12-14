-- 清理过期合并链：卡片 id 是普通 INTEGER PRIMARY KEY，删除后会被新卡片复用。
-- 合并删除的卡片没有外键约束的 kp_merge_edge 会留到复用 id 的新卡片上，
-- 使别名与新卡片被错认成同一条合并链。

-- source 卡仍存在：合并会在同一事务内删除 source，说明该 id 已被复用
DELETE FROM kp_merge_edge
WHERE source_kp_id IN (SELECT id FROM knowledge_point);

-- 终点卡片已不存在：链路断掉，保留只会让别名归属解析失败
DELETE FROM kp_merge_edge
WHERE survivor_kp_id NOT IN (SELECT id FROM knowledge_point);
