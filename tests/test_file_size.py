import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "file_size", ROOT / "scripts" / "file_size.py"
)
file_size = importlib.util.module_from_spec(spec)
spec.loader.exec_module(file_size)


class FileSizeCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _write(self, rel: str, lines: int) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n" * lines, encoding="utf-8")

    def test_new_file_over_threshold_is_reported(self):
        self._write("app/ok.py", 800)
        self._write("app/web/big.js", 801)
        errors = file_size.find_violations(self.root, {}, threshold=800)
        self.assertEqual(len(errors), 1)
        self.assertIn("app/web/big.js: 801 行，超过上限 800 行", errors[0])

    def test_baseline_is_strict_ratchet(self):
        self._write("app/exact.py", 900)
        self._write("app/grown.py", 901)
        self._write("app/shrunk.py", 899)
        baseline = {
            "app/exact.py": 900,
            "app/grown.py": 900,
            "app/shrunk.py": 900,
        }
        errors = file_size.find_violations(self.root, baseline, threshold=800)
        self.assertEqual(len(errors), 2)
        self.assertIn("app/grown.py: 901 行，超过基线上限 900 行", errors[0])
        self.assertIn("app/shrunk.py: 899 行，低于基线 900 行", errors[1])

    def test_stale_baseline_entry_is_reported(self):
        self._write("app/ok.py", 100)
        errors = file_size.find_violations(
            self.root, {"app/gone.py": 900}, threshold=800
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("app/gone.py 已不存在", errors[0])

    def test_write_baseline_records_only_files_over_threshold(self):
        self._write("app/ok.py", 800)
        self._write("app/big.py", 1200)
        self._write("app/web/huge.js", 1500)
        self._write("app/web/vendor/lib.js", 2000)
        target = self.root / "baseline.txt"
        file_size.write_baseline(self.root, target, threshold=800, scan_dirs=("app",))
        self.assertEqual(
            target.read_text(encoding="utf-8"),
            file_size.BASELINE_HEADER
            + "app/big.py 1200\napp/web/huge.js 1500\n",
        )
        self.assertEqual(
            file_size.find_violations(self.root, file_size.load_baseline(target), 800),
            [],
        )

    def test_vendor_and_non_source_files_are_skipped(self):
        self._write("app/web/vendor/lib.js", 1200)
        self._write("app/web/style.css", 1200)
        self._write("app/web/note.md", 1200)
        self.assertEqual(file_size.find_violations(self.root, {}, 800), [])


if __name__ == "__main__":
    unittest.main()
