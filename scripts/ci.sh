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
    --exclude='eval/reports' --exclude='actions.db*' -cf - actions agent app data eval knowledge scripts security semantic tests \
    mcp_server.py pyproject.toml uv.lock docker-compose.yml Dockerfile README.md | tar -xf - -C "$work"
cp eval/dataset.jsonl "$work/eval/"
cd "$work"
unset DEEPSEEK_API_KEY OPENAI_API_KEY LANGFUSE_SECRET_KEY LANGFUSE_PUBLIC_KEY DATA_AGENT_AUDIT_PATH DATA_AGENT_TRACE_PATH DATA_AGENT_ACTIONS_DB DATA_AGENT_ACTION_AUDIT_PATH \
    ACTION_WEBHOOK_URL ACTION_WEBHOOK_SECRET ACTION_WEBHOOK_TIMEOUT_SECONDS ACTION_WEBHOOK_MAX_RETRIES
uv sync --locked --python 3.12 --extra dev
.venv/bin/python -m data.init_warehouse
.venv/bin/python -m pytest -q --junitxml="$out/pytest.xml"
