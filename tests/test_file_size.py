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
        self.assertIn("app/web/big.js: 801 行，上限 800 行", errors[0])

    def test_baseline_grants_ratchet_ceiling_only(self):
        self._write("app/legacy.py", 1000)
        self._write("app/grown.py", 1001)
        baseline = {"app/legacy.py": 1000, "app/grown.py": 1000}
        errors = file_size.find_violations(self.root, baseline, threshold=800)
        self.assertEqual(len(errors), 1)
        self.assertIn("app/grown.py: 1001 行，上限 1000 行", errors[0])

    def test_vendor_and_non_source_files_are_skipped(self):
        self._write("app/web/vendor/lib.js", 1200)
        self._write("app/web/style.css", 1200)
        self._write("app/web/note.md", 1200)
        self.assertEqual(file_size.find_violations(self.root, {}, 800), [])


if __name__ == "__main__":
    unittest.main()
