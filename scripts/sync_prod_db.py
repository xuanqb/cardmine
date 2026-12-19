#!/usr/bin/env python3
"""从生产 Docker 容器只读流式拉取 SQLite 生产快照到本地独立目录。

纯标准库实现，不硬编码个人 SSH 目标。配置优先级：CLI 参数 > 环境变量 > 本地 .env。

用法：
    python3 scripts/sync_prod_db.py --ssh-host user@host
    CARDMINE_PROD_SSH=user@host python3 scripts/sync_prod_db.py --with-media --keep 3
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import os
import posixpath
import shlex
import shutil
import sqlite3
import sys
import tarfile
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path, PurePosixPath
from subprocess import PIPE, Popen, TimeoutExpired
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = ROOT / "app" / "cardmine" / "migrations"
DEFAULT_CONTAINER = "cardmine-app"
DEFAULT_KEEP = 3
SNAPSHOT_PREFIX = "prod-"
READ_CHUNK_SIZE = 1024 * 1024

ENV_SSH_HOST = "CARDMINE_PROD_SSH"
ENV_CONTAINER = "CARDMINE_PROD_CONTAINER"
ENV_DATA_DIR = "CARDMINE_PROD_DATA_DIR"

REMOTE_BACKUP_SCRIPT = """\
import gzip
import os
import sqlite3
import sys

OVERRIDE_DATA_DIR = {override_data_dir}


def resolve_data_dir():
    if OVERRIDE_DATA_DIR:
        return OVERRIDE_DATA_DIR
    return os.environ.get("CARDMINE_DATA_DIR") or "/data"


def main():
    db_path = os.path.join(resolve_data_dir(), "cardmine.db")
    if not os.path.exists(db_path):
        sys.stderr.write("容器内未找到数据库文件: %s\\n" % db_path)
        return 2
    source = sqlite3.connect(db_path)
    memory = sqlite3.connect(":memory:")
    try:
        source.backup(memory)
        payload = memory.serialize()
    finally:
        memory.close()
        source.close()
    with gzip.GzipFile(fileobj=sys.stdout.buffer, mode="wb", compresslevel=6) as stream:
        stream.write(payload)
    return 0


sys.exit(main())
"""

REMOTE_MEDIA_SCRIPT = """\
import os
import sys
import tarfile

OVERRIDE_DATA_DIR = {override_data_dir}


def resolve_data_dir():
    if OVERRIDE_DATA_DIR:
        return OVERRIDE_DATA_DIR
    return os.environ.get("CARDMINE_DATA_DIR") or "/data"


def main():
    media_dir = os.path.join(resolve_data_dir(), "media")
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as archive:
        if not os.path.isdir(media_dir):
            return 0
        for root, dirs, files in os.walk(media_dir):
            dirs.sort()
            for name in sorted(files):
                full_path = os.path.join(root, name)
                if not os.path.isfile(full_path) or os.path.islink(full_path):
                    continue
                rel = os.path.relpath(full_path, media_dir).replace(os.sep, "/")
                archive.add(full_path, arcname=rel, recursive=False)
    return 0


sys.exit(main())
"""


def _log(message: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)


def default_out_dir() -> Path:
    return ROOT / "data" / "snapshots"


def load_dotenv(path: Path) -> dict[str, str]:
    """用标准库读取简单 KEY=VALUE 格式的 .env 文件。"""
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def resolve_config(
    *,
    ssh_host: str | None = None,
    container: str | None = None,
    remote_data_dir: str | None = None,
    environ: Mapping[str, str] | None = None,
    dotenv_path: Path | None = None,
) -> dict[str, str | None]:
    """按 CLI > 环境变量 > .env 的优先级解析连接配置。"""
    env = dict(os.environ if environ is None else environ)
    dotenv_values = load_dotenv(dotenv_path or (ROOT / ".env"))

    def pick(cli_value: str | None, env_key: str) -> str | None:
        if cli_value is not None and cli_value.strip():
            return cli_value.strip()
        env_value = env.get(env_key, "").strip()
        if env_value:
            return env_value
        file_value = dotenv_values.get(env_key, "").strip()
        if file_value:
            return file_value
        return None

    resolved_ssh = pick(ssh_host, ENV_SSH_HOST)
    if not resolved_ssh:
        raise ValueError(
            f"缺少生产 SSH 目标：请通过 --ssh-host 参数、环境变量 {ENV_SSH_HOST} "
            f"或本地 .env 中的 {ENV_SSH_HOST} 配置（例如 user@192.0.2.10）"
        )
    resolved_container = pick(container, ENV_CONTAINER) or DEFAULT_CONTAINER
    resolved_data_dir = pick(remote_data_dir, ENV_DATA_DIR)
    return {
        "ssh_host": resolved_ssh,
        "container": resolved_container,
        "remote_data_dir": resolved_data_dir,
    }


def _build_remote_python_command(
    container: str, script_template: str, remote_data_dir: str | None
) -> str:
    source = script_template.format(override_data_dir=repr(remote_data_dir))
    encoded = base64.b64encode(source.encode("utf-8")).decode("ascii")
    bootstrap = (
        "import base64;"
        f"exec(compile(base64.b64decode('{encoded}'), '<sync_prod_db>', 'exec'))"
    )
    return f"docker exec {shlex.quote(container)} python3 -c {shlex.quote(bootstrap)}"


def build_remote_db_command(
    container: str, remote_data_dir: str | None = None
) -> str:
    return _build_remote_python_command(
        container, REMOTE_BACKUP_SCRIPT, remote_data_dir
    )


def build_remote_media_command(
    container: str, remote_data_dir: str | None = None
) -> str:
    return _build_remote_python_command(
        container, REMOTE_MEDIA_SCRIPT, remote_data_dir
    )


def build_ssh_command(ssh_host: str, remote_command: str) -> list[str]:
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        ssh_host,
        remote_command,
    ]


def build_snapshot_dir(out_dir: Path, now: datetime | None = None) -> Path:
    now = now or datetime.now()
    base = f"{SNAPSHOT_PREFIX}{now.strftime('%Y%m%d-%H%M%S')}"
    candidate = out_dir / base
    index = 2
    while candidate.exists():
        candidate = out_dir / f"{base}-{index}"
        index += 1
    return candidate


def format_size(size_bytes: int) -> str:
    value = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f}{unit}" if unit != "B" else f"{int(value)}B"
        value /= 1024
    return f"{size_bytes}B"


def _run_ssh_stream(command: list[str], consumer, label: str) -> Any:
    process = Popen(command, stdout=PIPE, stderr=PIPE)
    stderr_chunks: list[bytes] = []

    def _drain_stderr() -> None:
        if process.stderr is not None:
            stderr_chunks.append(process.stderr.read())

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    stream_error: Exception | None = None
    result: Any = None
    try:
        assert process.stdout is not None
        result = consumer(process.stdout)
    except Exception as exc:  # noqa: BLE001 - 清理管道与子进程后再统一抛错
        stream_error = exc
        if process.stdout is not None and not process.stdout.closed:
            process.stdout.close()
        if process.poll() is None:
            process.terminate()
    finally:
        if process.stdout is not None and not process.stdout.closed:
            process.stdout.close()

    try:
        returncode = process.wait(timeout=5 if stream_error is not None else None)
    except TimeoutExpired:
        process.kill()
        returncode = process.wait()
    stderr_thread.join(timeout=5)
    if process.stderr is not None and not process.stderr.closed and not stderr_thread.is_alive():
        process.stderr.close()
    stderr_text = b"".join(stderr_chunks).decode("utf-8", "replace").strip()

    if stream_error is not None:
        detail = f"（stderr: {stderr_text}）" if stderr_text else ""
        raise RuntimeError(f"{label}流读取失败: {stream_error}{detail}") from stream_error
    if returncode != 0:
        detail = stderr_text or "无错误输出"
        raise RuntimeError(f"远程{label}失败（ssh/docker 退出码 {returncode}）: {detail}")
    return result


def download_db_snapshot(
    ssh_host: str,
    container: str,
    dest_path: Path,
    remote_data_dir: str | None = None,
) -> tuple[int, str]:
    """流式拉取并解压生产数据库到 dest_path，返回 (字节数, sha256)。"""
    remote_cmd = build_remote_db_command(container, remote_data_dir)
    command = build_ssh_command(ssh_host, remote_cmd)

    def _consume(stdout) -> tuple[int, str]:
        digest = hashlib.sha256()
        size = 0
        last_report = time.monotonic()
        with open(dest_path, "wb") as raw:
            with gzip.GzipFile(fileobj=stdout, mode="rb") as stream:
                while True:
                    chunk = stream.read(READ_CHUNK_SIZE)
                    if not chunk:
                        break
                    raw.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
                    now = time.monotonic()
                    if now - last_report >= 1.0:
                        _log(f"已接收 {format_size(size)}（解压后）...")
                        last_report = now
        return size, digest.hexdigest()

    return _run_ssh_stream(command, _consume, "数据库快照")


def _safe_media_relpath(member_name: str) -> PurePosixPath:
    if "\\" in member_name or member_name.startswith("/"):
        raise ValueError(f"非法的媒体归档路径: {member_name!r}")
    normalized = posixpath.normpath(member_name)
    if normalized in ("", ".") or normalized.startswith("../") or normalized == "..":
        raise ValueError(f"非法的媒体归档路径: {member_name!r}")
    rel = PurePosixPath(normalized)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"非法的媒体归档路径: {member_name!r}")
    return rel


def extract_media_tar_stream(stream, media_dir: Path) -> tuple[int, int]:
    """安全解压 tar.gz 流到 media_dir，拦截路径穿越与非普通文件。"""
    media_dir.mkdir(parents=True, exist_ok=True)
    root_resolved = media_dir.resolve()
    file_count = 0
    total_bytes = 0

    with tarfile.open(fileobj=stream, mode="r|gz") as archive:
        for member in archive:
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError(f"媒体归档包含非普通文件条目: {member.name!r}")
            rel = _safe_media_relpath(member.name)
            target = (root_resolved / Path(*rel.parts)).resolve()
            if not target.is_relative_to(root_resolved):
                raise ValueError(f"媒体归档路径超出目标目录: {member.name!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            extracted = archive.extractfile(member)
            if extracted is None:
                continue
            with extracted, open(target, "wb") as out:
                shutil.copyfileobj(extracted, out)
            file_count += 1
            total_bytes += member.size
    return file_count, total_bytes


def download_media_snapshot(
    ssh_host: str,
    container: str,
    media_dir: Path,
    remote_data_dir: str | None = None,
) -> tuple[int, int]:
    """流式拉取容器 media 目录并安全解压到本地 media_dir。"""
    remote_cmd = build_remote_media_command(container, remote_data_dir)
    command = build_ssh_command(ssh_host, remote_cmd)
    return _run_ssh_stream(
        command,
        lambda stdout: extract_media_tar_stream(stdout, media_dir),
        "媒体同步",
    )


def inspect_snapshot(db_path: Path) -> dict[str, Any]:
    uri = f"file:{urllib.parse.quote(str(db_path))}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        row = connection.execute("PRAGMA integrity_check").fetchone()
        integrity_message = str(row[0]) if row else "无返回"
        user_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        tables = {
            item[0]
            for item in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        enabled_anki_targets = 0
        if "anki_target" in tables:
            enabled_anki_targets = int(
                connection.execute(
                    "SELECT COUNT(*) FROM anki_target WHERE enabled = 1"
                ).fetchone()[0]
            )
    finally:
        connection.close()
    return {
        "integrity_ok": integrity_message == "ok",
        "integrity_message": integrity_message,
        "user_version": user_version,
        "enabled_anki_targets": enabled_anki_targets,
    }


def load_local_schema_version(migrations_dir: Path = MIGRATIONS_DIR) -> int:
    versions: list[int] = []
    if not migrations_dir.is_dir():
        return 0
    for path in migrations_dir.glob("*.sql"):
        prefix = path.name.split("_", 1)[0]
        if prefix.isdigit():
            versions.append(int(prefix))
    return max(versions, default=0)


def build_schema_warnings(prod_version: int, local_version: int) -> list[str]:
    warnings: list[str] = []
    if prod_version < local_version:
        warnings.append(
            f"生产快照 user_version={prod_version} 低于本地迁移版本 {local_version}，"
            "本地启动会对快照自动执行迁移"
        )
    elif prod_version > local_version:
        warnings.append(
            f"生产快照 user_version={prod_version} 高于本地迁移版本 {local_version}，"
            "本地代码可能落后于生产"
        )
    return warnings


def prune_snapshots(out_dir: Path, keep: int) -> list[Path]:
    snapshots = sorted(
        (
            path
            for path in out_dir.glob(f"{SNAPSHOT_PREFIX}*")
            if path.is_dir()
        ),
        key=lambda path: path.name,
        reverse=True,
    )
    removed: list[Path] = []
    for stale in snapshots[keep:]:
        shutil.rmtree(stale)
        removed.append(stale)
    return removed


def build_start_command(snapshot_dir: Path) -> str:
    return (
        "cd app && "
        f"CARDMINE_DATA_DIR={shlex.quote(str(snapshot_dir.resolve()))} "
        "CARDMINE_SCHEDULER=0 "
        "../.venv/bin/uvicorn cardmine.main:app --reload --port 8080"
    )


def sync_snapshot(
    *,
    ssh_host: str,
    container: str = DEFAULT_CONTAINER,
    remote_data_dir: str | None = None,
    out_dir: Path | None = None,
    keep: int = DEFAULT_KEEP,
    with_media: bool = False,
    now: datetime | None = None,
    migrations_dir: Path = MIGRATIONS_DIR,
) -> dict[str, Any]:
    if keep < 1:
        raise ValueError("--keep 必须大于等于 1")
    target_dir = out_dir or default_out_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    part_dir = target_dir / f".prod-sync-{os.getpid()}.part"
    if part_dir.exists():
        shutil.rmtree(part_dir)
    part_dir.mkdir(parents=True, exist_ok=True)

    _log(
        f"开始同步生产快照：ssh={ssh_host} container={container} "
        f"输出目录={target_dir} with_media={with_media}"
    )
    try:
        db_part = part_dir / "cardmine.db"
        _log("正在流式拉取数据库（SQLite backup + gzip）...")
        started = time.monotonic()
        size, sha256 = download_db_snapshot(
            ssh_host, container, db_part, remote_data_dir=remote_data_dir
        )
        _log(
            f"数据库拉取完成：{format_size(size)}，"
            f"耗时 {time.monotonic() - started:.1f}s，sha256={sha256}"
        )

        _log("正在校验快照完整性（PRAGMA integrity_check）...")
        inspection = inspect_snapshot(db_part)
        if not inspection["integrity_ok"]:
            raise RuntimeError(
                f"快照 integrity_check 未通过: {inspection['integrity_message']}"
            )
        _log(
            f"完整性校验通过：integrity_check=ok，user_version={inspection['user_version']}"
        )

        media_files = 0
        media_bytes = 0
        if with_media:
            _log("正在流式拉取 media 目录...")
            media_started = time.monotonic()
            media_files, media_bytes = download_media_snapshot(
                ssh_host,
                container,
                part_dir / "media",
                remote_data_dir=remote_data_dir,
            )
            _log(
                f"媒体拉取完成：{media_files} 个文件，{format_size(media_bytes)}，"
                f"耗时 {time.monotonic() - media_started:.1f}s"
            )

        local_version = load_local_schema_version(migrations_dir)
        warnings = build_schema_warnings(inspection["user_version"], local_version)
        for warning in warnings:
            _log(f"警告：{warning}")
        if not warnings:
            _log(f"迁移版本与本地一致（user_version={local_version}）")

        if inspection["enabled_anki_targets"] > 0:
            _log(
                f"提醒：快照保留了 {inspection['enabled_anki_targets']} 个已启用的 Anki 同步目标与 "
                "setting 中的 API Key；启动请务必携带 CARDMINE_SCHEDULER=0，勿手动误点推送，"
                "且勿外传或提交快照"
            )

        snapshot_dir = build_snapshot_dir(target_dir, now=now)
        meta = {
            "snapshot": snapshot_dir.name,
            "pulled_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "ssh_host": ssh_host,
            "container": container,
            "remote_data_dir": remote_data_dir,
            "size_bytes": size,
            "sha256": sha256,
            "integrity_ok": True,
            "user_version": inspection["user_version"],
            "local_schema_version": local_version,
            "with_media": with_media,
            "media_files": media_files,
            "media_bytes": media_bytes,
            "enabled_anki_targets": inspection["enabled_anki_targets"],
        }
        (part_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(part_dir, snapshot_dir)
    except Exception:
        shutil.rmtree(part_dir, ignore_errors=True)
        raise

    removed = prune_snapshots(target_dir, keep)
    if removed:
        _log(
            f"已清理超出保留份数（{keep}）的旧快照："
            + ", ".join(path.name for path in removed)
        )
    else:
        _log(f"保留最近 {keep} 份快照，无需清理")

    return {
        "path": snapshot_dir,
        "meta": meta,
        "warnings": warnings,
        "removed": removed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="从生产 Docker 容器只读流式拉取 cardmine 生产快照到本地"
    )
    parser.add_argument(
        "--ssh-host",
        default=None,
        help=f"生产宿主机 SSH 目标（也可用环境变量 {ENV_SSH_HOST}）",
    )
    parser.add_argument(
        "--container",
        default=None,
        help=f"应用容器名（默认 {DEFAULT_CONTAINER}，也可用 {ENV_CONTAINER}）",
    )
    parser.add_argument(
        "--remote-data-dir",
        default=None,
        help=f"容器内数据目录（默认读取容器 CARDMINE_DATA_DIR，回退 /data；也可用 {ENV_DATA_DIR}）",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=DEFAULT_KEEP,
        help=f"保留最近多少份快照（默认 {DEFAULT_KEEP}）",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="快照输出目录（默认 data/snapshots）",
    )
    parser.add_argument(
        "--with-media",
        action="store_true",
        help="同时拉取容器内 media 目录",
    )
    args = parser.parse_args(argv)
    if args.keep < 1:
        parser.error("--keep 必须大于等于 1")

    try:
        cfg = resolve_config(
            ssh_host=args.ssh_host,
            container=args.container,
            remote_data_dir=args.remote_data_dir,
        )
        result = sync_snapshot(
            ssh_host=str(cfg["ssh_host"]),
            container=str(cfg["container"]),
            remote_data_dir=cfg["remote_data_dir"],
            out_dir=args.out_dir,
            keep=args.keep,
            with_media=args.with_media,
        )
    except Exception as exc:  # noqa: BLE001 - CLI 入口统一输出失败原因
        stamp = datetime.now().strftime("%H:%M:%S")
        print(f"[{stamp}] 同步失败: {exc}", file=sys.stderr, flush=True)
        return 1

    snapshot_dir: Path = result["path"]
    meta = result["meta"]
    _log(f"快照已保存：{snapshot_dir}（数据库 {format_size(meta['size_bytes'])}）")
    print("启动命令:")
    print(build_start_command(snapshot_dir))
    return 0


if __name__ == "__main__":
    sys.exit(main())
