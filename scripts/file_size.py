"""单文件行数上限检查。

新文件不超过 THRESHOLD 行；存量超限文件登记在基线里，以基线行数为硬上限，
只许减少不许增加。
"""

import sys
from pathlib import Path

THRESHOLD = 800
ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = Path(__file__).resolve().with_name("file_size_baseline.txt")
SCAN_DIRS = ("app", "tests", "scripts")
SKIP_DIRS = {"vendor", "__pycache__", "node_modules", ".venv"}
SUFFIXES = {".py", ".js"}


def load_baseline(path: Path = BASELINE_PATH) -> dict[str, int]:
    baseline: dict[str, int] = {}
    if not path.exists():
        return baseline
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        rel, _, count = line.partition(" ")
        baseline[rel.strip()] = int(count.strip())
    return baseline


def count_lines(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def iter_source_files(root: Path = ROOT, scan_dirs=SCAN_DIRS):
    for name in scan_dirs:
        base = root / name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix not in SUFFIXES:
                continue
            if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
                continue
            yield path


def find_violations(
    root: Path = ROOT,
    baseline: dict[str, int] | None = None,
    threshold: int = THRESHOLD,
) -> list[str]:
    limits = baseline if baseline is not None else load_baseline()
    errors: list[str] = []
    for path in iter_source_files(root):
        rel = path.relative_to(root).as_posix()
        lines = count_lines(path)
        limit = max(threshold, limits.get(rel, 0))
        if lines > limit:
            errors.append(f"{rel}: {lines} 行，上限 {limit} 行")
    return errors


def main() -> int:
    errors = find_violations()
    if errors:
        print("单文件行数超限（请拆分文件，或下调 scripts/file_size_baseline.txt）：")
        for error in errors:
            print(f"  {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
