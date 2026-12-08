-- 修复历史合并别名 group_id 缺失/自冲突，以及孤立卡死的 pending 提及。

CREATE TEMP TABLE _alias_resolved AS
WITH RECURSIVE chain(alias_id, cur_id, depth) AS (
  SELECT id, owner_kp_id, 0 FROM kp_alias
  UNION ALL
  SELECT c.alias_id, e.survivor_kp_id, c.depth + 1
  FROM chain c
  JOIN kp_merge_edge e ON e.source_kp_id = c.cur_id
  WHERE c.depth < 32
),
resolved AS (
  SELECT c.alias_id, c.cur_id AS final_kp_id, kp.group_id AS target_group_id,
         kp.front_norm AS owner_front_norm
  FROM chain c
  JOIN knowledge_point kp ON kp.id = c.cur_id
  WHERE NOT EXISTS (
    SELECT 1 FROM kp_merge_edge e WHERE e.source_kp_id = c.cur_id
  )
)
SELECT a.id AS alias_id, a.group_id AS cur_group_id, a.front_norm,
       r.final_kp_id, r.target_group_id, r.owner_front_norm
FROM kp_alias a
LEFT JOIN resolved r ON r.alias_id = a.id;

-- 删除断链别名、与最终所属卡片自身正面重复的自冲突别名
DELETE FROM kp_alias
WHERE id IN (
  SELECT alias_id FROM _alias_resolved
  WHERE final_kp_id IS NULL
     OR front_norm = owner_front_norm
);

-- 删除回迁目标组时会冲突的重复别名（优先保留已在正确组、其次 id 更大的行）
DELETE FROM kp_alias
WHERE id IN (
  SELECT a1.alias_id
  FROM _alias_resolved a1
  JOIN _alias_resolved a2
    ON a1.target_group_id IS a2.target_group_id
   AND a1.front_norm = a2.front_norm
   AND a1.alias_id != a2.alias_id
  WHERE a1.final_kp_id IS NOT NULL
    AND a2.final_kp_id IS NOT NULL
    AND a1.front_norm != a1.owner_front_norm
    AND a2.front_norm != a2.owner_front_norm
    AND (
      (a1.cur_group_id IS NOT a1.target_group_id AND a2.cur_group_id IS a2.target_group_id)
      OR ((a1.cur_group_id IS a1.target_group_id) = (a2.cur_group_id IS a2.target_group_id)
          AND a1.alias_id < a2.alias_id)
    )
);

-- 修复剩余可归并别名的 group_id（例如因历史多级合并链遗漏而为 NULL 的行）
UPDATE kp_alias
SET group_id = (
  SELECT ar.target_group_id FROM _alias_resolved ar WHERE ar.alias_id = kp_alias.id
)
WHERE id IN (
  SELECT alias_id FROM _alias_resolved
  WHERE final_kp_id IS NOT NULL
    AND cur_group_id IS NOT target_group_id
);

DROP TABLE _alias_resolved;

-- 将已无待确认候选对应的孤立 pending 提及收敛为 attached
UPDATE mention
SET status = 'attached'
WHERE kp_id IS NOT NULL
  AND status = 'pending'
  AND NOT EXISTS (
    SELECT 1 FROM dup_candidate c
    WHERE c.status = 'pending' AND c.mention_id = mention.id
  );
