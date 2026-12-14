#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p .ci-results
out="$PWD/.ci-results"
rm -f "$out/pytest.xml"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# Rebuild only in a disposable copy, without local credentials, logs or warehouse.
tar --exclude='__pycache__' --exclude='*.duckdb*' --exclude='*.jsonl' \
    --exclude='eval/reports' -cf - agent app data eval knowledge scripts security semantic tests \
    pyproject.toml uv.lock docker-compose.yml Dockerfile README.md | tar -xf - -C "$work"
cp eval/dataset.jsonl "$work/eval/"
cd "$work"
unset DEEPSEEK_API_KEY OPENAI_API_KEY LANGFUSE_SECRET_KEY LANGFUSE_PUBLIC_KEY DATA_AGENT_AUDIT_PATH DATA_AGENT_TRACE_PATH
uv sync --locked --python 3.12 --extra dev
.venv/bin/python data/init_warehouse.py
.venv/bin/python -m pytest -q --junitxml="$out/pytest.xml"
