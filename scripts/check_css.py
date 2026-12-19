#!/usr/bin/env python3
"""静态检查 CSS：禁止新增重复选择器、禁止无 fallback 的未定义 var(--...)。

存量重复选择器登记在 scripts/css_duplicate_baseline.txt 中作为只减不增的基线，
风格与 scripts/file_size.py 保持一致。
"""

from __future__ import annotations

import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSS_PATH = ROOT / "app" / "web" / "style.css"
BASELINE_PATH = Path(__file__).resolve().with_name("css_duplicate_baseline.txt")
BASELINE_HEADER = (
    "# 存量 CSS 重复选择器基线：由 scripts/check_css.py --write-baseline 生成，请勿手工修改。\n"
    "# 新增同名选择器会直接阻断提交，避免误覆盖全局共享类（如 .button-link）。\n"
)

_COMMENT_RE = re.compile(r"/\*.*?\*/", flags=re.S)
_VAR_DEF_RE = re.compile(r"(--[a-zA-Z0-9_-]+)\s*:")
_VAR_USE_RE = re.compile(r"var\(\s*(--[a-zA-Z0-9_-]+)\s*([,)])")


def _strip_comments(text: str) -> str:
    return _COMMENT_RE.sub("", text)


def _split_selectors(header: str) -> list[str]:
    """按顶层逗号拆分选择器列表，忽略引号或括号内部的逗号。"""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    for ch in header:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            continue
        if ch in ("(", "["):
            depth += 1
        elif ch in (")", "]") and depth > 0:
            depth -= 1
        if ch == "," and depth == 0:
            part = re.sub(r"\s+", " ", "".join(buf)).strip()
            if part:
                parts.append(part)
            buf = []
            continue
        buf.append(ch)
    tail = re.sub(r"\s+", " ", "".join(buf)).strip()
    if tail:
        parts.append(tail)
    return parts


def collect_duplicates(css_text: str) -> dict[str, int]:
    """返回出现次数 > 1 的 (scope, selector) 键及其次数。"""
    clean = _strip_comments(css_text)
    scopes: list[str] = []
    buf: list[str] = []
    seen: dict[str, int] = defaultdict(int)
    for ch in clean:
        if ch == "{":
            header = re.sub(r"\s+", " ", "".join(buf)).strip()
            buf = []
            if header.startswith("@"):
                scopes.append(header)
                continue
            in_keyframes = any(scope.startswith("@keyframes") for scope in scopes)
            if not in_keyframes:
                scope_key = " | ".join(scopes) or "root"
                for sel in _split_selectors(header):
                    seen[f"{scope_key} :: {sel}"] += 1
            scopes.append("__RULE__")
        elif ch == "}":
            buf = []
            if scopes:
                scopes.pop()
        else:
            buf.append(ch)
    return {key: count for key, count in sorted(seen.items()) if count > 1}


def find_undefined_vars(css_text: str) -> list[str]:
    clean = _strip_comments(css_text)
    defined = set(_VAR_DEF_RE.findall(clean))
    missing: set[str] = set()
    for match in _VAR_USE_RE.finditer(clean):
        name, sep = match.group(1), match.group(2)
        if sep == ")" and name not in defined:
            missing.add(name)
    return sorted(missing)


def load_baseline(path: Path = BASELINE_PATH) -> dict[str, int]:
    baseline: dict[str, int] = {}
    if not path.exists():
        return baseline
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, _, count = line.rpartition(" ")
        baseline[key.strip()] = int(count.strip())
    return baseline


def write_baseline(
    css_path: Path = CSS_PATH, baseline_path: Path = BASELINE_PATH
) -> dict[str, int]:
    dups = collect_duplicates(css_path.read_text(encoding="utf-8"))
    body = "".join(f"{key} {count}\n" for key, count in sorted(dups.items()))
    baseline_path.write_text(BASELINE_HEADER + body, encoding="utf-8")
    return dups


def find_violations(
    css_path: Path = CSS_PATH, baseline_path: Path = BASELINE_PATH
) -> list[str]:
    css_text = css_path.read_text(encoding="utf-8")
    errors: list[str] = []
    missing_vars = find_undefined_vars(css_text)
    for var_name in missing_vars:
        errors.append(f"未定义的 CSS 变量（无 fallback）: {var_name}")

    dups = collect_duplicates(css_text)
    baseline = load_baseline(baseline_path)
    for key, count in sorted(dups.items()):
        limit = baseline.get(key, 1)
        if count > limit:
            errors.append(
                f"新增重复 CSS 选择器: {key}（出现 {count} 次，基线上限 {limit}）"
            )
    return errors


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--write-baseline"]:
        dups = write_baseline()
        print(f"已写入 CSS 重复选择器基线：{len(dups)} 项")
        return 0
    errors = find_violations()
    if errors:
        print("CSS 静态检查未通过：")
        for error in errors:
            print(f"  {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
