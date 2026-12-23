#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

# 先跑秒级静态检查（fail-fast），全部通过后再跑单测
.venv/bin/ruff check app tests scripts
.venv/bin/python scripts/file_size.py
.venv/bin/python scripts/check_css.py
find app/web -name '*.js' ! -path 'app/web/vendor/*' -exec node --check {} +
npm run lint:web
npm run lint:format

.venv/bin/python -m unittest discover -s tests
npm run test:web
