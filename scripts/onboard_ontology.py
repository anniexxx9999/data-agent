"""客户库表自动本体盘点命令行原型。

用法示例：
  uv run python scripts/onboard_ontology.py --db data/warehouse.duckdb --out semantic/ontology_draft.yaml
  uv run python scripts/onboard_ontology.py --db my_client.sqlite --doc business_rules.md --out draft.yaml
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from semantic.onboarding import discover_ontology_draft, write_ontology_draft


def main() -> None:
    parser = argparse.ArgumentParser(description="从 DuckDB/SQLite 库表与可选业务文档自动盘点候选本体草稿")
    parser.add_argument("--db", required=True, help="DuckDB (.duckdb) 或 SQLite (.db/.sqlite) 数据库路径")
    parser.add_argument("--doc", default=None, help="可选：业务规则/数据字典 Markdown 文档路径")
    parser.add_argument("--tables", nargs="*", default=None, help="可选：仅盘点指定表名（推荐 5-10 张核心表）")
    parser.add_argument("--out", default="semantic/ontology_draft.yaml", help="输出候选草稿 YAML 路径")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.is_absolute():
        db_path = ROOT_DIR / db_path
    doc_path = None
    if args.doc:
        doc_path = Path(args.doc)
        if not doc_path.is_absolute():
            doc_path = ROOT_DIR / doc_path
    out_path = Path(args.out)
    if not out_path.is_absolute():
        out_path = ROOT_DIR / out_path

    draft = discover_ontology_draft(db_path=db_path, tables=args.tables, doc_path=doc_path)
    saved = write_ontology_draft(draft, out_path)

    print(f"已生成候选本体草稿：{saved}")
    print(f"- 盘点对象数：{len(draft['objects'])}")
    print(f"- 发现跨表关联（高/中置信）：{len(draft['links'])}")
    for lk in draft["links"]:
        print(f"    * {lk['source']} -> {lk['target']} (key={lk['join_keys']}, match={lk['sample_match_rate']:.1%})")

    print("\n=== 待业务负责人 10 分钟确认的 3 张卡片 ===")
    print("1) 口径歧义确认：")
    for amb in draft["ambiguity_suggestions"]:
        print(f"   - 候选金额列：{amb['candidate_columns']}")
    print("2) 敏感列与安全确认：")
    for sec in draft["security_suggestions"]:
        print(f"   - {sec['table']}.{sec['column']} -> 建议 {sec['suggested_action']}")
    print("3) 脏数据/测试单提醒：")
    for al in draft["data_hygiene_alerts"]:
        print(f"   - {al['table']}.{al['column']} 检测到 test 值：{al['values']}")


if __name__ == "__main__":
    main()
