-- 下掉 mention 的 topic、subtype、section 字段
ALTER TABLE mention DROP COLUMN section;
ALTER TABLE mention DROP COLUMN topic;
ALTER TABLE mention DROP COLUMN subtype;
