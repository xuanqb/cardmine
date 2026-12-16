"""单文件行数上限检查。

新文件不超过 THRESHOLD 行；存量超限文件登记在基线里，以基线行数为硬上限，
只许减少不许增加。基线必须与当前行数严格相等：文件变短后需要运行
`scripts/file_size.py --write-baseline` 收紧上限。
"""

import sys
from pathlib import Path

THRESHOLD = 800
ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = Path(__file__).resolve().with_name("file_size_baseline.txt")
SCAN_DIRS = ("app", "tests", "scripts")
SKIP_DIRS = {"vendor", "__pycache__", "node_modules", ".venv"}
SUFFIXES = {".py", ".js"}
BASELINE_HEADER = (
    "# 单文件行数基线：由 scripts/file_size.py --write-baseline 生成，请勿手工修改。\n"
    "# 这些存量文件已超过脚本阈值，以记录的行数作为硬上限，只许减不许增。\n"
)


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
    seen: set[str] = set()
    for path in iter_source_files(root):
        rel = path.relative_to(root).as_posix()
        lines = count_lines(path)
        if rel in limits:
            seen.add(rel)
            limit = max(threshold, limits[rel])
            if lines > limit:
                errors.append(f"{rel}: {lines} 行，超过基线上限 {limit} 行")
            elif lines < limits[rel]:
                errors.append(
                    f"{rel}: {lines} 行，低于基线 {limits[rel]} 行，"
                    "请运行 scripts/file_size.py --write-baseline 收紧基线"
                )
        elif lines > threshold:
            errors.append(f"{rel}: {lines} 行，超过上限 {threshold} 行")
    for rel in sorted(set(limits) - seen):
        errors.append(f"基线中的 {rel} 已不存在或不再是源文件，请运行 --write-baseline")
    return errors


def write_baseline(
    root: Path = ROOT,
    baseline_path: Path = BASELINE_PATH,
    threshold: int = THRESHOLD,
    scan_dirs=SCAN_DIRS,
) -> dict[str, int]:
    baseline: dict[str, int] = {}
    for path in iter_source_files(root, scan_dirs):
        lines = count_lines(path)
        if lines > threshold:
            baseline[path.relative_to(root).as_posix()] = lines
    body = "".join(f"{rel} {count}\n" for rel, count in sorted(baseline.items()))
    baseline_path.write_text(BASELINE_HEADER + body, encoding="utf-8")
    return baseline


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--write-baseline"]:
        baseline = write_baseline()
        print(f"已写入基线：{len(baseline)} 个文件")
        return 0
    errors = find_violations()
    if errors:
        print("单文件行数检查未通过：")
        for error in errors:
            print(f"  {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
