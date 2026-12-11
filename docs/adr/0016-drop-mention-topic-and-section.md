# 下掉切题入口的 topic/subtype/section 识别与个人题去重特例

- 状态：已接受（补充 [ADR-0014](0014-chunked-extraction-and-unit-checkpoint.md)）
- 日期：2026-12-11

上下文：此前 AI 切题阶段会为每条 `mention` 输出 `topic`（技术/算法/非技术）、`subtype`（模板题/个人题）与 `section`（面试环节），写入数据库并在面经详情页以徽章展示；其中 `subtype == "personal"` 还在去重归并阶段跳过向量相似检索与重复审核，避免个人经历题互相合并。实际使用中，面经详情页更关注卡片全库的「出现次数」（`mention_count`），而 `topic`、`subtype`、`section` 属于无感噪音字段。决定从 AI 切题入口与模型彻底下掉这三项属性，并通过数据库迁移删除 `mention` 表的 `topic`、`subtype`、`section` 列；同时不再保留 `subtype == "personal"` 的向量去重跳过特例，所有抽出的题目统一走精确匹配 + 向量检索/人工审核。

## Considered Options

- 仅前端隐藏徽章，入口继续由 AI 抽取并保留 `subtype == "personal"` 特例：会持续在每篇面经切题时消耗 AI 输出 token 与分类注意力，且保留未使用的数据库列与展示分支。
- 只下掉 `topic` 与 `section`，在入口保留 `is_personal` 布尔标记：增加额外的模型判断字段；用户更倾向统一由向量检索与审核队列决定是否合并，出现过细聚合时可在审核页直接忽略或保持独立。
- 连同 `chunk.py` 的按轮次正则分块一起去掉：会破坏 ADR-0014 中跨轮次 `<context_readonly>` 上文隔离边界，导致前一轮次的代词上下文污染下一轮次。

## Consequences

- `collect/chunk.py` 继续保留按面试轮次正则切块的边界逻辑（`ExtractChunkSpec.section` 仅用于分块隔离与 `extract_chunk` 断点记录），不再流入 AI 输出或 `mention` 记录。
- 个人经历类问题（`GLOSSARY.md` 中仍用于指导 `ai/answer.py` 结合候选人背景作答）在切题入库时不再自动跳过向量匹配；审核队列按常规相似度与人工判断处理。
- `mention` 表删除 `topic`、`subtype`、`section` 列；`review._restore` 撤销快照恢复在 `INSERT` 路径同样按当前表结构过滤列名，避免历史 `review_action` 快照包含已删列时报错。
