FROM python:3.12-slim

RUN pip install --no-cache-dir uv

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY agent ./agent
COPY app ./app
COPY data/init_warehouse.py ./data/init_warehouse.py
COPY eval ./eval
COPY knowledge ./knowledge
COPY scripts ./scripts
COPY security ./security
COPY semantic ./semantic
COPY README.md ./

ENV DATA_AGENT_HOST=0.0.0.0
EXPOSE 8765

CMD ["sh", "-c", "/app/.venv/bin/python data/init_warehouse.py && exec /app/.venv/bin/python scripts/run_sprint4.py --serve"]
