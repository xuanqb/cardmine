#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

.venv/bin/ruff check app tests
.venv/bin/python -m unittest discover -s tests
npm run check:web
