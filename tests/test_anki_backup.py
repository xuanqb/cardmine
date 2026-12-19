import errno
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine.anki import backup  # noqa: E402


class AnkiBackupTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.media_src = root / "anki" / "collection.media"
        self.media_dst = root / "backups" / "collection.media"
        self.media_src.mkdir(parents=True)
        (self.media_src / "a.png").write_bytes(b"alpha")
        (self.media_src / "b.png").write_bytes(b"beta")
        (self.media_src / "ignored.db-wal").write_bytes(b"wal")
        (self.media_src / "ignored.db-shm").write_bytes(b"shm")

    def test_same_mount_uses_hardlink_without_fallback_logs(self):
        with (
            mock.patch.object(backup.logger, "warning") as warn_log,
            mock.patch.object(backup.logger, "info") as info_log,
        ):
            count = backup._snapshot_media(self.media_src, self.media_dst)

        self.assertEqual(count, 2)
        self.assertEqual(
            os.stat(self.media_src / "a.png").st_ino,
            os.stat(self.media_dst / "a.png").st_ino,
        )
        self.assertFalse((self.media_dst / "ignored.db-wal").exists())
        self.assertFalse((self.media_dst / "ignored.db-shm").exists())
        warn_log.assert_not_called()
        info_log.assert_not_called()

    def test_exdev_falls_back_to_reflink_once_and_logs_info(self):
        link_calls = []
        reflink_calls = []

        def fake_link(src, dst):
            link_calls.append((src, dst))
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        def fake_reflink(src, dst):
            reflink_calls.append((src, dst))
            shutil.copy2(src, dst)

        with (
            mock.patch.object(backup.os, "link", side_effect=fake_link),
            mock.patch.object(backup, "_reflink_copy", side_effect=fake_reflink),
            self.assertLogs(backup.logger, level="INFO") as logs,
        ):
            count = backup._snapshot_media(self.media_src, self.media_dst)

        self.assertEqual(count, 2)
        self.assertEqual(len(link_calls), 1)
        self.assertEqual(len(reflink_calls), 2)
        self.assertEqual((self.media_dst / "a.png").read_bytes(), b"alpha")
        self.assertEqual((self.media_dst / "b.png").read_bytes(), b"beta")
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(logs.records[0].levelname, "INFO")
        self.assertIn("reflink", logs.records[0].getMessage())
        self.assertIn("Invalid cross-device link", logs.records[0].getMessage())
        self.assertIn("2 个文件", logs.records[0].getMessage())

    def test_exdev_and_reflink_unsupported_falls_back_to_copy_and_warns_once(self):
        link_calls = []
        reflink_calls = []

        def fake_link(src, dst):
            link_calls.append((src, dst))
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        def fake_reflink(src, dst):
            reflink_calls.append((src, dst))
            raise OSError(errno.EOPNOTSUPP, "Operation not supported")

        with (
            mock.patch.object(backup.os, "link", side_effect=fake_link),
            mock.patch.object(backup, "_reflink_copy", side_effect=fake_reflink),
            self.assertLogs(backup.logger, level="WARNING") as logs,
        ):
            count = backup._snapshot_media(self.media_src, self.media_dst)

        self.assertEqual(count, 2)
        self.assertEqual(len(link_calls), 1)
        self.assertEqual(len(reflink_calls), 1)
        self.assertEqual((self.media_dst / "a.png").read_bytes(), b"alpha")
        self.assertEqual((self.media_dst / "b.png").read_bytes(), b"beta")
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(logs.records[0].levelname, "WARNING")
        message = logs.records[0].getMessage()
        self.assertIn("完整复制", message)
        self.assertIn("2 个文件", message)
        self.assertIn("Invalid cross-device link", message)
        self.assertIn("Operation not supported", message)

    def test_emlink_falls_back_per_file_and_records_reason(self):
        real_link = os.link
        calls = 0

        def fake_link(src, dst):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError(errno.EMLINK, "Too many links")
            real_link(src, dst)

        with (
            mock.patch.object(backup.os, "link", side_effect=fake_link),
            mock.patch.object(
                backup, "_reflink_copy", side_effect=lambda src, dst: shutil.copy2(src, dst)
            ),
            self.assertLogs(backup.logger, level="INFO") as logs,
        ):
            count = backup._snapshot_media(self.media_src, self.media_dst)

        self.assertEqual(count, 2)
        self.assertEqual(calls, 2)
        self.assertIn("Too many links", logs.records[0].getMessage())
        self.assertIn("1 个文件", logs.records[0].getMessage())

    def test_missing_file_during_link_skips_without_disabling_hardlink(self):
        real_link = os.link
        calls = 0

        def fake_link(src, dst):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FileNotFoundError(errno.ENOENT, "vanished", str(src))
            real_link(src, dst)

        with (
            mock.patch.object(backup.os, "link", side_effect=fake_link),
            mock.patch.object(backup.logger, "warning") as warn_log,
            mock.patch.object(backup.logger, "info") as info_log,
        ):
            count = backup._snapshot_media(self.media_src, self.media_dst)

        self.assertEqual(count, 1)
        self.assertEqual(calls, 2)
        warn_log.assert_not_called()
        info_log.assert_not_called()

    def test_unexpected_oserror_is_not_swallowed(self):
        with (
            mock.patch.object(
                backup.os, "link", side_effect=OSError(errno.ENOSPC, "No space left")
            ),
            self.assertRaises(OSError) as ctx,
        ):
            backup._snapshot_media(self.media_src, self.media_dst)

        self.assertEqual(ctx.exception.errno, errno.ENOSPC)

    def test_reflink_copy_calls_ficlone_and_cleans_up_on_failure(self):
        src = self.media_src / "a.png"
        dst = self.media_dst / "a.png"
        self.media_dst.mkdir(parents=True)

        fake_fcntl = mock.Mock()
        fake_fcntl.ioctl.side_effect = OSError(errno.EOPNOTSUPP, "Operation not supported")
        with (
            mock.patch.object(backup, "fcntl", fake_fcntl),
            mock.patch.object(backup.sys, "platform", "linux"),
            self.assertRaises(OSError) as ctx,
        ):
            backup._reflink_copy(src, dst)

        self.assertEqual(ctx.exception.errno, errno.EOPNOTSUPP)
        fake_fcntl.ioctl.assert_called_once()
        _, request, _ = fake_fcntl.ioctl.call_args.args
        self.assertEqual(request, backup._FICLONE)
        self.assertFalse(dst.exists())

    def test_reflink_copy_keeps_file_when_source_vanishes_before_copystat(self):
        src = self.media_src / "a.png"
        dst = self.media_dst / "a.png"
        self.media_dst.mkdir(parents=True)

        def fake_ioctl(dst_fd, request, src_fd):
            self.assertEqual(request, backup._FICLONE)
            os.lseek(src_fd, 0, os.SEEK_SET)
            os.write(dst_fd, os.read(src_fd, 1024))

        fake_fcntl = mock.Mock()
        fake_fcntl.ioctl.side_effect = fake_ioctl
        with (
            mock.patch.object(backup, "fcntl", fake_fcntl),
            mock.patch.object(backup.sys, "platform", "linux"),
            mock.patch.object(backup.shutil, "copystat", side_effect=FileNotFoundError),
        ):
            backup._reflink_copy(src, dst)

        self.assertEqual(dst.read_bytes(), b"alpha")
