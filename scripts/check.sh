#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

.venv/bin/ruff check app tests scripts
.venv/bin/python scripts/file_size.py
.venv/bin/python scripts/check_css.py
.venv/bin/python -m unittest discover -s tests
npm run check:web
