# 密度感知三级切题、合集子篇与块级断点续切

- 状态：已接受
- 日期：2026-12-07

## 背景

线上 `abandoned` 样本显示，失败并非单纯由正文字符数超过 `16000` 引起，而是「单次输出密度爆炸 + 推理网关黑盒行为 + 全篇整包重跑」三者叠加：

1. `#143`（约 1,400 字、48 条列表项）仍以 `finish_reason=length` 返回空 `content`；
2. `#121`（8,749 字、23 篇合集、319 条列表项）以 `finish_reason=stop` 返回空 `content`；
3. 客户端 `chat_json` 剥离全部 `response_format` 后仍得空 `content`，说明在 `18080` 网关下思考开关或默认 `max_tokens` 预算未有效受控，且全篇单次调用无法承载数百个考点的 JSON 输出。

## 决策

- **AI 调用层与网关兼容**：
  - 统一 `_build_chat_client` 工厂方法，修复手动导入 `_manual_client` 漏传 `disable_thinking` 的问题。
  - `chat_json` 显式传入 `max_tokens`（切题 `8192`、去重复核 `512`），记录 `finish_reason`、`usage`、`reasoning_len`、`elapsed_ms` 等诊断日志，并在启用关闭思考仍产生 `reasoning_content` / `reasoning_tokens` 时输出告警。
  - 新增 `ai_thinking_param_mode` 配置项（支持 `chat_template_kwargs`、`reasoning_effort_none`、`thinking_disabled`、`none`），网页设置页提供对应下拉切换。
  - `finish_reason=length` 且 `content` 为空时直接报错上抛，不再做 `json_object → none` 的无效降级重试。
- **三级确定性切分**（`collect/chunk.py`）：
  - **Level 1（合集子篇）**：识别 `面经 N` / `第 N 篇` 等子篇头，命中至少 2 个时启用合集模式（`unit_no = 1..N`），否则为单篇（`unit_no = 0`）。
  - **Level 2（轮次分段）**：在子篇内按扩展后的 `SECTION_RE` 划分环节并传递粘性 `section`。
  - **Level 3（密度微切分）**：绑定顶级列表项及其缩进子行（追问）为原子块，每块达到 `12` 条原子块或 `1500` 字即切块；仅在同 `(unit_no, section)` 切块时注入不超过 `200` 字的只读上文 `<context_readonly>`，提示词严禁从上文抽题并约束 `context` 精简在 50 字以内。
  - 取消 `16000` 字静默截断，改为 `MAX_INPUT_CHARS = 60000`、`MAX_CHUNKS = 50` 守卫（含手动导入与网页输入框）。
- **合集子篇语义与数据库迁移（`018_extract_chunk_and_unit_no.sql`）**：
  - 保持「1 条 RSS = 1 篇 `post`」，在 `mention` 表增加 `unit_no`，同时将 `ux_mention_post_text_unattached` 与 `ux_mention_post_text_kp` 两条唯一索引均扩展为包含 `unit_no`；拆卡复制提及同步保留 `unit_no`。
  - `/api/posts` 列表提及数按 `(unit_no, raw_text)` 去重统计，卡片列表、详情与 Anki 高频榜单维持 `COUNT(mention)` 不变。
- **块级断点续切**：
  - 新增 `extract_chunk` 表按 `(post_id, content_hash, chunk_index)` 落盘已完成块的结果；重试自动跳过 `status = 'done'` 的块。
  - 任一块失败即中止本轮、累加 `post.ai_attempts`，不写入 `mention`；全部块完成后在单事务内原子写入 `mention`、更新 `post.ai_status = 'done'` 并清理 `extract_chunk`。

## 后果

- 高密度单篇与百题合集切题单次输出体积稳定可控，块级失败重跑不再重复消耗已完成分块的额度。
- 合集内不同子篇的同名考点各自保留提及，不失真高频统计，同时避免将合集拆成多条 `post` 带来的界面与去重复杂度。
- 在 Phase 2 解耦 `_run_lock` 与批量向量化之前，超大合集切完后的串行 `embed` 归并仍会较长时间持有 `_run_lock`。
