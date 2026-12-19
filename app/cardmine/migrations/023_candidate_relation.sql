-- 审核候选关系分类与差集预填字段。
-- relation 取值：equivalent / new_contains_existing / existing_contains_new / distinct / alias_suspect

ALTER TABLE dup_candidate ADD COLUMN relation TEXT;
ALTER TABLE dup_candidate ADD COLUMN residual_json TEXT;
ALTER TABLE dup_candidate ADD COLUMN matched_kp_ids_json TEXT;
