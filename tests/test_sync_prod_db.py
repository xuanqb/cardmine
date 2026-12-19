import base64
import gzip
import importlib.util
import io
import json
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "sync_prod_db.py"
SPEC = importlib.util.spec_from_file_location("sync_prod_db", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
sync_prod_db = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync_prod_db)


def _create_sample_db(
    path: Path, *, user_version: int = 21, enabled_targets: int = 0
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE item (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO item (name) VALUES ('hello')")
        conn.execute(
            "CREATE TABLE anki_target (id INTEGER PRIMARY KEY, enabled INTEGER)"
        )
        for index in range(enabled_targets):
            conn.execute("INSERT INTO anki_target (id, enabled) VALUES (?, 1)", (index + 1,))
        conn.execute("INSERT INTO anki_target (id, enabled) VALUES (99, 0)")
        conn.execute(f"PRAGMA user_version = {int(user_version)}")
        conn.commit()
    finally:
        conn.close()


def _build_tar_gz(entries: list[tuple[str, bytes, int]]) -> io.BytesIO:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name=name)
            info.type = bytes([kind])
            if kind == tarfile.REGTYPE[0]:
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            elif kind == tarfile.SYMTYPE[0]:
                info.linkname = "/etc/passwd"
                archive.addfile(info)
            else:
                archive.addfile(info)
    buf.seek(0)
    return buf


class TestConfigAndDotenv(unittest.TestCase):
    def test_load_dotenv_parses_comments_exports_and_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "# comment",
                        "",
                        'CARDMINE_PROD_SSH="alice@host.local"',
                        "export CARDMINE_PROD_CONTAINER='custom-app'",
                        "CARDMINE_PROD_DATA_DIR=/srv/data",
                    ]
                ),
                encoding="utf-8",
            )
            parsed = sync_prod_db.load_dotenv(env_file)
            self.assertEqual(
                parsed,
                {
                    "CARDMINE_PROD_SSH": "alice@host.local",
                    "CARDMINE_PROD_CONTAINER": "custom-app",
                    "CARDMINE_PROD_DATA_DIR": "/srv/data",
                },
            )

    def test_resolve_config_priority_and_missing_ssh_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "CARDMINE_PROD_SSH=from-dotenv\nCARDMINE_PROD_CONTAINER=c-dotenv\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as ctx:
                sync_prod_db.resolve_config(environ={}, dotenv_path=Path(tmp) / "none")
            self.assertIn("CARDMINE_PROD_SSH", str(ctx.exception))
            self.assertIn("--ssh-host", str(ctx.exception))

            cfg_dotenv = sync_prod_db.resolve_config(environ={}, dotenv_path=env_file)
            self.assertEqual(cfg_dotenv["ssh_host"], "from-dotenv")
            self.assertEqual(cfg_dotenv["container"], "c-dotenv")

            cfg_env = sync_prod_db.resolve_config(
                environ={
                    "CARDMINE_PROD_SSH": "from-env",
                    "CARDMINE_PROD_DATA_DIR": "/env/data",
                },
                dotenv_path=env_file,
            )
            self.assertEqual(cfg_env["ssh_host"], "from-env")
            self.assertEqual(cfg_env["container"], "c-dotenv")
            self.assertEqual(cfg_env["remote_data_dir"], "/env/data")

            cfg_cli = sync_prod_db.resolve_config(
                ssh_host="from-cli",
                container="c-cli",
                remote_data_dir="/cli/data",
                environ={"CARDMINE_PROD_SSH": "from-env"},
                dotenv_path=env_file,
            )
            self.assertEqual(cfg_cli["ssh_host"], "from-cli")
            self.assertEqual(cfg_cli["container"], "c-cli")
            self.assertEqual(cfg_cli["remote_data_dir"], "/cli/data")


class TestRemoteScriptsAndCommands(unittest.TestCase):
    def test_embedded_db_and_media_scripts_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            _create_sample_db(data_dir / "cardmine.db", user_version=7)
            media_dir = data_dir / "media"
            media_dir.mkdir()
            (media_dir / "a.png").write_bytes(b"png-bytes")
            (media_dir / "nested").mkdir()
            (media_dir / "nested" / "b.mp3").write_bytes(b"mp3-bytes")

            db_source = sync_prod_db.REMOTE_BACKUP_SCRIPT.format(
                override_data_dir=repr(str(data_dir))
            )
            db_proc = subprocess.run(
                [sys.executable, "-c", db_source],
                check=True,
                capture_output=True,
            )
            restored_db = data_dir / "restored.db"
            restored_db.write_bytes(gzip.decompress(db_proc.stdout))
            info = sync_prod_db.inspect_snapshot(restored_db)
            self.assertTrue(info["integrity_ok"])
            self.assertEqual(info["user_version"], 7)

            media_source = sync_prod_db.REMOTE_MEDIA_SCRIPT.format(
                override_data_dir=repr(str(data_dir))
            )
            media_proc = subprocess.run(
                [sys.executable, "-c", media_source],
                check=True,
                capture_output=True,
            )
            out_media = data_dir / "out-media"
            count, total = sync_prod_db.extract_media_tar_stream(
                io.BytesIO(media_proc.stdout), out_media
            )
            self.assertEqual(count, 2)
            self.assertEqual(total, len(b"png-bytes") + len(b"mp3-bytes"))
            self.assertEqual((out_media / "a.png").read_bytes(), b"png-bytes")
            self.assertEqual((out_media / "nested" / "b.mp3").read_bytes(), b"mp3-bytes")

    def test_build_ssh_command_quotes_container_and_encodes_script(self) -> None:
        remote = sync_prod_db.build_remote_db_command("cardmine app", "/custom/data")
        self.assertIn("'cardmine app'", remote)
        cmd = sync_prod_db.build_ssh_command("bob@example.com", remote)
        self.assertEqual(cmd[:5], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"])
        self.assertEqual(cmd[5], "bob@example.com")
        self.assertIn("base64.b64decode('", cmd[6])
        b64 = cmd[6].split("base64.b64decode('", 1)[1].split("')", 1)[0]
        decoded = base64.b64decode(b64).decode("utf-8")
        self.assertIn("'/custom/data'", decoded)


class TestTarSafety(unittest.TestCase):
    def test_rejects_traversal_absolute_backslash_and_symlink(self) -> None:
        cases = [
            ("../escape.png", tarfile.REGTYPE[0]),
            ("sub/../../escape.png", tarfile.REGTYPE[0]),
            ("/etc/passwd", tarfile.REGTYPE[0]),
            ("sub\\escape.png", tarfile.REGTYPE[0]),
            ("link.png", tarfile.SYMTYPE[0]),
        ]
        for name, kind in cases:
            with self.subTest(name=name, kind=kind):
                stream = _build_tar_gz([(name, b"x", kind)])
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(ValueError):
                        sync_prod_db.extract_media_tar_stream(stream, Path(tmp) / "media")

    def test_accepts_empty_tar_gz(self) -> None:
        stream = _build_tar_gz([])
        with tempfile.TemporaryDirectory() as tmp:
            count, total = sync_prod_db.extract_media_tar_stream(
                stream, Path(tmp) / "media"
            )
            self.assertEqual((count, total), (0, 0))


class TestSyncWorkflow(unittest.TestCase):
    def test_schema_warnings_and_local_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mig = Path(tmp)
            (mig / "001_init.sql").write_text("", encoding="utf-8")
            (mig / "012_next.sql").write_text("", encoding="utf-8")
            (mig / "README.txt").write_text("", encoding="utf-8")
            self.assertEqual(sync_prod_db.load_local_schema_version(mig), 12)

        self.assertEqual(sync_prod_db.build_schema_warnings(21, 21), [])
        older = sync_prod_db.build_schema_warnings(19, 21)
        self.assertTrue(any("低于本地迁移版本" in w for w in older))
        newer = sync_prod_db.build_schema_warnings(23, 21)
        self.assertTrue(any("高于本地迁移版本" in w for w in newer))

    def test_sync_snapshot_success_collision_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "snapshots"
            mig_dir = Path(tmp) / "migrations"
            mig_dir.mkdir()
            (mig_dir / "021_latest.sql").write_text("", encoding="utf-8")

            def fake_db(_host, _container, dest_path: Path, remote_data_dir=None):
                _create_sample_db(dest_path, user_version=20, enabled_targets=2)
                return dest_path.stat().st_size, "deadbeef"

            def fake_media(_host, _container, media_dir: Path, remote_data_dir=None):
                media_dir.mkdir(parents=True, exist_ok=True)
                (media_dir / "img.png").write_bytes(b"img")
                return 1, 3

            fixed = datetime(2026, 12, 19, 12, 0, 0)
            with (
                mock.patch.object(sync_prod_db, "download_db_snapshot", fake_db),
                mock.patch.object(sync_prod_db, "download_media_snapshot", fake_media),
            ):
                first = sync_prod_db.sync_snapshot(
                    ssh_host="alice@host",
                    out_dir=out_dir,
                    keep=1,
                    with_media=True,
                    now=fixed,
                    migrations_dir=mig_dir,
                )
                second = sync_prod_db.sync_snapshot(
                    ssh_host="alice@host",
                    out_dir=out_dir,
                    keep=1,
                    with_media=False,
                    now=fixed,
                    migrations_dir=mig_dir,
                )

            self.assertEqual(first["path"].name, "prod-20261219-120000")
            self.assertEqual(second["path"].name, "prod-20261219-120000-2")
            self.assertFalse(first["path"].exists())
            self.assertTrue(second["path"].exists())
            self.assertEqual([p.name for p in second["removed"]], ["prod-20261219-120000"])
            self.assertTrue(any("低于本地迁移版本" in w for w in first["warnings"]))

            meta = json.loads((second["path"] / "meta.json").read_text(encoding="utf-8"))
            self.assertTrue(meta["integrity_ok"])
            self.assertEqual(meta["user_version"], 20)
            self.assertEqual(meta["local_schema_version"], 21)
            self.assertEqual(meta["enabled_anki_targets"], 2)
            self.assertEqual(meta["sha256"], "deadbeef")

            cmd = sync_prod_db.build_start_command(second["path"])
            self.assertIn("CARDMINE_DATA_DIR=", cmd)
            self.assertIn("CARDMINE_SCHEDULER=0", cmd)
            self.assertIn("uvicorn cardmine.main:app", cmd)

    def test_sync_snapshot_cleans_part_dir_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "snapshots"

            def fake_corrupt(_host, _container, dest_path: Path, remote_data_dir=None):
                dest_path.write_bytes(b"not-a-sqlite-database")
                return 21, "bad"

            with mock.patch.object(sync_prod_db, "download_db_snapshot", fake_corrupt):
                with self.assertRaises(Exception):
                    sync_prod_db.sync_snapshot(ssh_host="alice@host", out_dir=out_dir)

            self.assertEqual(list(out_dir.iterdir()), [])

    def test_run_ssh_stream_terminates_writer_on_consumer_error(self) -> None:
        cmd = [
            sys.executable,
            "-c",
            (
                "import sys\n"
                "chunk = b'x' * 65536\n"
                "while True:\n"
                "    sys.stdout.buffer.write(chunk)\n"
                "    sys.stdout.buffer.flush()\n"
            ),
        ]

        def failing_consumer(stdout):
            stdout.read(1024)
            raise ValueError("模拟归档路径非法")

        with self.assertRaises(RuntimeError) as ctx:
            sync_prod_db._run_ssh_stream(cmd, failing_consumer, "媒体同步")
        self.assertIn("模拟归档路径非法", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
