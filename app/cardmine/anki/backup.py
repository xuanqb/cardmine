"""同步前备份 Anki 集合与媒体，媒体优先硬链接，跨挂载点时回退 reflink，最后回退完整复制。"""

import errno
import logging
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

from .. import config

try:
    import fcntl
except ImportError:  # pragma: no cover - 仅非 POSIX 平台
    fcntl = None

logger = logging.getLogger(__name__)

# Linux <linux/fs.h>: _IOW(0x94, 9, int)
_FICLONE = 0x40049409

_HARDLINK_UNSUPPORTED_ERRNOS = frozenset(
    {errno.EXDEV, errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS, errno.EPERM}
)
_HARDLINK_FALLBACK_ERRNOS = _HARDLINK_UNSUPPORTED_ERRNOS | {errno.EMLINK}
_REFLINK_UNSUPPORTED_ERRNOS = frozenset(
    {
        errno.EXDEV,
        errno.EOPNOTSUPP,
        errno.ENOTSUP,
        errno.ENOSYS,
        errno.EINVAL,
        errno.ENOTTY,
        errno.EPERM,
    }
)


def _backup_collection_file(source: Path, dest: Path) -> None:
    """按文件复制集合主库与 WAL/SHM 边车。

    Anki 后端以 EXCLUSIVE 锁持有集合，外部 SQLite 连接即使成功，
    Connection.backup() 也可能无限期阻塞且不抛出异常，因此不做在线备份。
    三个文件必须一起复制，单独复制主库会丢失尚未 checkpoint 的数据。
    """
    shutil.copy2(source, dest)
    for suffix in ("-wal", "-shm"):
        sidecar = source.with_name(source.name + suffix)
        if not sidecar.exists():
            continue
        try:
            shutil.copy2(sidecar, dest.with_name(dest.name + suffix))
        except FileNotFoundError:
            # 备份期间 Anki 可能轮换/删除边车文件
            continue


def _reflink_copy(source: Path, dest: Path) -> None:
    """通过 Linux FICLONE ioctl 创建 CoW 克隆（同文件系统跨 bind mount 可用）。"""
    if fcntl is None or sys.platform != "linux":
        raise OSError(errno.ENOTSUP, "当前平台不支持 FICLONE")
    created = False
    ok = False
    try:
        with open(source, "rb") as src, open(dest, "wb") as dst:
            created = True
            fcntl.ioctl(dst.fileno(), _FICLONE, src.fileno())
        ok = True
    finally:
        if created and not ok:
            dest.unlink(missing_ok=True)
    try:
        shutil.copystat(source, dest)
    except FileNotFoundError:
        # 克隆已完成；源文件若在复制元数据前被删除，保留克隆副本
        pass


def _snapshot_media(source: Path, dest: Path) -> int:
    dest.mkdir(parents=True, exist_ok=True)
    count = 0
    hardlink_enabled = True
    reflink_enabled = True
    hardlink_err: OSError | None = None
    reflink_err: OSError | None = None
    reflink_count = 0
    copy_count = 0

    for item in source.iterdir():
        if not item.is_file() or item.name.endswith(("-wal", "-shm")):
            continue
        target = dest / item.name
        try:
            if hardlink_enabled:
                try:
                    os.link(item, target)
                    count += 1
                    continue
                except FileNotFoundError:
                    raise
                except OSError as exc:
                    if exc.errno not in _HARDLINK_FALLBACK_ERRNOS:
                        raise
                    if hardlink_err is None:
                        hardlink_err = exc
                    if exc.errno in _HARDLINK_UNSUPPORTED_ERRNOS:
                        hardlink_enabled = False

            if reflink_enabled:
                try:
                    _reflink_copy(item, target)
                    reflink_count += 1
                    count += 1
                    continue
                except FileNotFoundError:
                    raise
                except OSError as exc:
                    if exc.errno not in _REFLINK_UNSUPPORTED_ERRNOS:
                        raise
                    reflink_enabled = False
                    reflink_err = exc

            shutil.copy2(item, target)
            copy_count += 1
        except FileNotFoundError:
            # 备份期间 Anki 可能删除或替换媒体文件
            continue
        count += 1

    if copy_count:
        logger.warning(
            "Anki 媒体备份退化为完整复制（%d 个文件）；硬链接失败: %s；reflink 失败: %s",
            copy_count,
            hardlink_err,
            reflink_err,
        )
    elif reflink_count:
        logger.info(
            "Anki 媒体备份硬链接不可用（%s），已使用 reflink 快照 %d 个文件",
            hardlink_err,
            reflink_count,
        )
    return count


def backup_anki(keep: int = 7) -> dict:
    source = config.ANKI_DATA_DIR / "collection.anki2"
    if not source.exists():
        return {"skipped": "Anki 集合文件不存在，可能尚未初始化"}

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest = config.BACKUP_DIR / stamp
    dest.mkdir(parents=True, exist_ok=True)

    try:
        _backup_collection_file(source, dest / "collection.anki2")
        if (dest / "collection.anki2").stat().st_size == 0:
            raise RuntimeError("Anki 集合备份为空，已中止同步")

        media_source = source.parent / "collection.media"
        media_count = (
            _snapshot_media(media_source, dest / "collection.media")
            if media_source.exists()
            else 0
        )
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise

    backups = sorted(
        (path for path in config.BACKUP_DIR.iterdir() if path.is_dir()),
        key=lambda path: path.name,
    )
    for stale in backups[:-keep]:
        shutil.rmtree(stale, ignore_errors=True)

    return {
        "path": str(dest),
        "media": media_count,
        "collection_bytes": (dest / "collection.anki2").stat().st_size,
    }
