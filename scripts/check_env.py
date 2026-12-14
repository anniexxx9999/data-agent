"""
Sprint 0 连通性自检脚本：
1. 检查本地 DuckDB 数仓是否就绪
2. 检查 .env 中的 DeepSeek API 配置是否可用
"""

from __future__ import annotations

import os
from pathlib import Path

import duckdb
from dotenv import load_dotenv
from langchain_openai import ChatOpenAI


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    load_dotenv(root / ".env")

    db_path = root / os.getenv("DUCKDB_PATH", "data/warehouse.duckdb")
    print("1) 检查 DuckDB 数仓...")
    if not db_path.exists():
        print(f"   [失败] 未找到 {db_path}，请先运行: uv run python data/init_warehouse.py")
        return

    con = duckdb.connect(str(db_path), read_only=True)
    tables = [r[0] for r in con.execute("SHOW TABLES").fetchall()]
    print(f"   [成功] 已连接 {db_path.name}，包含表：{tables}")
    con.close()

    print("\n2) 检查 DeepSeek LLM 连通性...")
    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
    model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip()

    if not api_key or api_key.startswith("sk-your-"):
        print("   [跳过] 尚未在 .env 中填入真实的 DEEPSEEK_API_KEY。")
        print("   请执行: cp .env.example .env  然后填入你的 Key 再重跑本脚本。")
        return

    llm = ChatOpenAI(
        model=model,
        api_key=api_key,
        base_url=base_url,
        temperature=0,
        max_tokens=64,
    )
    resp = llm.invoke("用一句话回复：DeepSeek Data Agent 环境已就绪。")
    print(f"   [成功] 模型回复：{resp.content}")


if __name__ == "__main__":
    main()
