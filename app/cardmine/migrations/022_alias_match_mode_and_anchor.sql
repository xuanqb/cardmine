-- 别名匹配角色（full / exact_only / audit_only）与候选主卡锚定诊断字段。
-- 保留既有 embedding BLOB 不清空，便于后续调松阈值时零成本恢复。

ALTER TABLE kp_alias ADD COLUMN match_mode TEXT NOT NULL DEFAULT 'full';

ALTER TABLE dup_candidate ADD COLUMN trigger_alias_id INTEGER;
ALTER TABLE dup_candidate ADD COLUMN sim_primary REAL;
ALTER TABLE dup_candidate ADD COLUMN sim_alias REAL;
