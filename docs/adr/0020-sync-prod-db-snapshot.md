# 生产快照通过 SSH 流式拉取为独立数据目录，零硬编码配置

- 状态：已接受
- 日期：2026-12-19

上下文：本地开发与生产排查需要把生产 SQLite 数据拉回本地复现问题，但 `cardmine` 是开源仓库，不能把个人 SSH 主机、用户名或部署路径硬编码进代码；同时应用已有无鉴权的 `GET /api/export/backup/db` 导出接口，数据目录除 `cardmine.db` 外还包含 `media/` 与 `backups/anki/`。

决定：

- **走 SSH + `docker exec` 只读流式拉取**（容器内 `source.backup(memory)` + `memory.serialize()` + gzip），通过 `scripts/sync_prod_db.py`（纯标准库）拉回本地，不在生产写临时文件、不依赖暴露 HTTP 导出端口、不改产线代码。
- **代码零硬编码**：连接目标 `CARDMINE_PROD_SSH` 无默认值，按「CLI 参数 > 进程环境变量 > 本地 `.env`」读取，缺失即报错并给出配置示例；容器名默认 `cardmine-app`（与 `docker-compose.yml` 一致），容器内数据目录默认读取容器环境 `CARDMINE_DATA_DIR` 并回退 `/data`。
- **按目录存快照并复用现有环境变量**：落盘到 `data/snapshots/prod-YYYYMMDD-HHMMSS/`（`cardmine.db`、`meta.json`，以及可选 `--with-media` 通过 `tar` 流式拉取并做路径穿越校验的 `media/`），通过 `PRAGMA integrity_check` 后原子 `os.replace`，默认保留最近 3 份。本地启动直接复用 `CARDMINE_DATA_DIR=<快照目录> CARDMINE_SCHEDULER=0`，不新增 `CARDMINE_DB_PATH`。
- **不改写快照内容**：保留生产 `setting` 与 `anki_target` 原样作为忠实调试副本；脚本输出启用的 `anki_target` 数量提醒，文档提示快照含明文 API Key、勿外传或提交。
- **明确不做（v1）**：不复用 HTTP 备份接口、不做宿主机无 Docker（`--no-docker`）模式、不同步 `data/anki/`、不对快照自动脱敏。

## Considered Options

- 复用 `GET /api/export/backup/db`：会在生产容器写入临时文件、不压缩传输，且要求本机能直连无鉴权的 HTTP 接口；对只读排障来说暴露面和侵入性都更大。
- 硬编码个人默认 SSH 主机（类似内部私有项目）：会泄露私有部署信息，不适合开源仓库。
- 单文件快照 + 新增 `CARDMINE_DB_PATH`：需要侵入应用配置，且难以收纳可选的 `media/` 与 `meta.json`。
- 自动清空 `setting` 中的 API Key 或禁用 `anki_target`：静默改写待排查数据可能掩盖真实问题，改为只打印风险提醒并关闭调度器。

## Consequences

- `cardmine.db` 内的 `vec_kp`（`sqlite-vec` 虚拟表）在不加载扩展时也能完成 `source.backup(memory)`、`memory.serialize()` 与 `PRAGMA integrity_check`（已本地验证返回 `ok`）。
- 内存 `serialize()` 会占用与数据库文件等量的容器内存；库体积达到数百 MB 以上时需评估改为流式分块或受控临时文件方案。
- 本地加载快照启动后，若在界面手动点击「立即推送」或「立即抓取」，仍可能请求快照里记录的生产 AnkiConnect 或 LLM 接口，需要依赖 `CARDMINE_SCHEDULER=0` 与操作者注意。
- 对比 `PRAGMA user_version` 与本地 `app/cardmine/migrations/*.sql` 最大前缀只打印警告，不阻断落盘。
