#!/usr/bin/env bash
# 运行 pytest 自测套件。
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m pytest tests/ -v "$@"
