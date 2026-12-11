# cardmine

- 领域术语见 [GLOSSARY.md](GLOSSARY.md)，架构决策见 [docs/adr/](docs/adr/)，部署与本地启动见 [README.md](README.md)。
- 测试命令：`.venv/bin/python -m unittest discover -s tests`；前端检查：`npm run check:web`（或 `for f in app/web/*.js; do node --check "$f"; done`）。
- 关键模块导航：
  - `app/cardmine/db.py`、`app/cardmine/migrations/`：SQLite WAL 与按 `PRAGMA user_version` 递增的 SQL 迁移。
  - `app/cardmine/collect/`：`chunk.py`（分块）→ `extract.py`（AI 切题）→ `merge.py`（精确/向量去重）→ `service.py`（入库编排）。
  - `app/cardmine/review.py`：重复审核、合并、拆卡与 `review_action` 快照撤销（改表列时注意 `_restore` 兼容性）。
  - `app/cardmine/anki/`：多目标对等同步与 AnkiConnect 集成。
  - `app/cardmine/ai/`：LLM 客户端、AI 答案生成与多轮对话线程。
  - `app/cardmine/api/` 与 `app/web/`：FastAPI 接口与无构建原生 HTML/JS 页面。

## Agent skills

### Issue tracker

Local markdown files under `.scratch/`. See `docs/agents/issue-tracker.md`.

### Domain docs

Single-context (`GLOSSARY.md` + `docs/adr/`). See `docs/agents/domain.md`.
