# cardmine

- 领域术语见 [GLOSSARY.md](GLOSSARY.md)，架构决策见 [docs/adr/](docs/adr/)，审查标准见 [CODING_STANDARDS.md](CODING_STANDARDS.md)，部署与本地启动见 [README.md](README.md)。
- 检查：`scripts/check.sh`（ruff / 单文件 800 行上限 / check_css.py / eslint + prettier / 单测 + 前端测试）；提交钩子：`git config core.hooksPath .githooks`。迭代期只跑相关单测，`.githooks/pre-commit` 会自动跑全量检查，无需提交前再手动双跑。
- 涉及未决设计选项、新表或跨模块交互时，先列明关键取舍并等确认后再写代码。
- 关键模块导航：
  - `app/cardmine/db.py`、`app/cardmine/migrations/`：SQLite WAL 与按 `PRAGMA user_version` 递增的 SQL 迁移；本地运行数据在 `data/cardmine.db`。
  - `app/cardmine/collect/`：`chunk.py`（分块）→ `extract.py`（AI 切题）→ `merge.py`（精确/向量去重）→ `service.py`（入库编排）；`manual://` 占位来源见 [ADR-0010](docs/adr/0010-manual-post-import.md)。
  - `app/cardmine/review.py`：重复审核、合并、拆卡与 `review_action` 快照撤销（改表列时注意 `_restore` 兼容性）。
  - `app/cardmine/anki/`：多目标对等同步与 AnkiConnect 集成。
  - `app/cardmine/ai/`：LLM 客户端、AI 答案生成与多轮对话线程。
  - `app/cardmine/api/` 与 `app/web/`：FastAPI 接口与无构建原生 HTML/JS 页面。
  - `scripts/`：`sync_prod_db.py`（SSH 拉取生产快照，目标读 `.env` 的 `CARDMINE_PROD_SSH`）与 `audit_aliases.py`（别名 `match_mode` 清洗，默认 `--dry-run`）。生产库挂载为容器 `/data/cardmine.db`；NAS 宿主机 `python3` 为 3.11（开发机 `.venv/bin/python` 需基于 `uv` 或 Homebrew Python 以支持 `sqlite-vec` 的 `load_extension`），生产侧导入 `app/` 的运维脚本优先走 `docker exec cardmine-app python3`。

## Agent skills

### Issue tracker

Local markdown files under `.scratch/`. See `docs/agents/issue-tracker.md`.

### Domain docs

Single-context (`GLOSSARY.md` + `docs/adr/`). See `docs/agents/domain.md`.

## 提交与推送

- 完成一个任务且检查通过后，自动 `git commit` 并 `git push` 到 `origin` 当前分支，无需逐次询问。
- 只暂存本次改动涉及的文件，不把无关的未提交改动一并提交。
- 提交信息沿用 Conventional Commits（`feat:` / `fix:` / `docs:` / `chore:` / `style:`），说明具体改动。
- 不跳过提交钩子（禁止 `--no-verify`），不改写已推送历史（禁止 `--amend`、强推）。
- 探索性、未完成或用户明确要求先不提交的改动不自动提交。
