"""自动本体盘点引擎（Schema + 抽样统计 + 可选业务文档 -> 候选本体草稿）。

支持任意本地 DuckDB（.duckdb）或 SQLite（.db / .sqlite）数据库，
不依赖大模型即可完成 80% 的确定性盘点，输出带「待业务确认清单」的候选 YAML 草稿。
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

import duckdb
import yaml

SENSITIVE_PATTERNS = ("phone", "mobile", "email", "cost", "profit", "salary", "id_card", "password")
AMOUNT_PATTERNS = ("amount", "gmv", "pay", "revenue", "sales", "price")
NUMERIC_TYPE_HINTS = ("INT", "DOUBLE", "FLOAT", "DECIMAL", "NUMERIC", "REAL", "BIGINT", "HUGEINT")
DATE_TYPE_HINTS = ("DATE", "TIME")
ASCII_CODE_RE = re.compile(r"^[a-z0-9_\-]+$")


class _Inspector:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.kind = "duckdb" if db_path.suffix.lower() == ".duckdb" else "sqlite"
        if self.kind == "duckdb":
            self.con: Any = duckdb.connect(str(db_path), read_only=True)
        else:
            self.con = sqlite3.connect(str(db_path))

    def close(self) -> None:
        self.con.close()

    def tables(self) -> list[str]:
        if self.kind == "duckdb":
            return sorted(r[0] for r in self.con.execute("SHOW TABLES").fetchall())
        rows = self.con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return [r[0] for r in rows]

    def columns(self, table: str) -> list[tuple[str, str]]:
        if self.kind == "duckdb":
            return [(r[0], str(r[1])) for r in self.con.execute(f'DESCRIBE "{table}"').fetchall()]
        return [(r[1], str(r[2] or "TEXT")) for r in self.con.execute(f'PRAGMA table_info("{table}")').fetchall()]

    def row_count(self, table: str) -> int:
        return int(self.con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])

    def distinct_count(self, table: str, col: str) -> int:
        return int(self.con.execute(f'SELECT COUNT(DISTINCT "{col}") FROM "{table}"').fetchone()[0])

    def sample_distinct(self, table: str, col: str, limit: int = 12) -> list[str]:
        rows = self.con.execute(
            f'SELECT DISTINCT "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL ORDER BY 1 LIMIT {int(limit)}'
        ).fetchall()
        return [str(r[0]) for r in rows]

    def join_match_rate(self, left: str, right: str, key: str) -> float:
        sql = (
            f'SELECT '
            f'(SELECT COUNT(DISTINCT a."{key}") FROM "{left}" a '
            f' INNER JOIN "{right}" b ON a."{key}" = b."{key}"), '
            f'(SELECT COUNT(DISTINCT "{key}") FROM "{left}" WHERE "{key}" IS NOT NULL)'
        )
        matched, total = self.con.execute(sql).fetchone()
        if not total:
            return 0.0
        return round(float(matched) / float(total), 4)


def _camel_object_name(table: str) -> str:
    cleaned = re.sub(r"^(ods|dwd|dws|ads|dim|fact)_", "", table.lower())
    return "".join(part.capitalize() for part in cleaned.split("_") if part) or table


def _is_numeric(col_type: str) -> bool:
    upper = col_type.upper()
    return any(tok in upper for tok in NUMERIC_TYPE_HINTS)


def _is_date(col_name: str, col_type: str) -> bool:
    upper = col_type.upper()
    lower = col_name.lower()
    return any(tok in upper for tok in DATE_TYPE_HINTS) or lower in {"dt", "date", "order_month", "month"}


def _extract_doc_hints(doc_path: Path | None) -> list[str]:
    if doc_path is None or not doc_path.exists():
        return []
    text = doc_path.read_text(encoding="utf-8", errors="ignore")
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("```")]
    return lines[:200]


def discover_ontology_draft(
    db_path: Path,
    tables: list[str] | None = None,
    doc_path: Path | None = None,
) -> dict[str, Any]:
    """扫描数据库与可选业务文档，生成候选本体草稿（需业务负责人确认后发布）。"""
    inspector = _Inspector(db_path)
    doc_lines = _extract_doc_hints(doc_path)
    try:
        all_tables = inspector.tables()
        selected = [t for t in all_tables if (not tables or t in tables)]

        table_meta: dict[str, dict[str, Any]] = {}
        objects: list[dict[str, Any]] = []
        dimensions: list[dict[str, Any]] = []
        amount_cols_seen: list[tuple[str, str]] = []
        sensitive_findings: list[dict[str, str]] = []
        test_value_alerts: list[dict[str, Any]] = []

        for tbl in selected:
            cols = inspector.columns(tbl)
            cnt = inspector.row_count(tbl)
            col_names = [c[0] for c in cols]

            pk_candidates: list[str] = []
            sensitive_cols: list[str] = []
            date_cols: list[str] = []
            metric_cols: list[str] = []

            for cname, ctype in cols:
                lower = cname.lower()
                if any(p in lower for p in SENSITIVE_PATTERNS):
                    sensitive_cols.append(cname)
                    action = "mask" if any(k in lower for k in ("phone", "mobile", "email")) else "deny"
                    sensitive_findings.append({"table": tbl, "column": cname, "suggested_action": action})
                if _is_date(cname, ctype):
                    date_cols.append(cname)
                if _is_numeric(ctype):
                    if any(p in lower for p in AMOUNT_PATTERNS):
                        amount_cols_seen.append((tbl, cname))
                        metric_cols.append(cname)
                    elif lower.endswith(("_cnt", "_count", "_rate", "_qty", "qty")):
                        metric_cols.append(cname)
                elif lower.endswith("_id") and cnt > 0:
                    if inspector.distinct_count(tbl, cname) == cnt:
                        pk_candidates.append(cname)

                # 低基数维度列探查（检测英文代码缩写或 test 测试值）
                if not _is_numeric(ctype) and not _is_date(cname, ctype) and not lower.endswith("_id") and cname not in sensitive_cols:
                    dist = inspector.distinct_count(tbl, cname)
                    if 2 <= dist <= 15:
                        vals = inspector.sample_distinct(tbl, cname, limit=15)
                        has_ascii_codes = any(ASCII_CODE_RE.match(v) for v in vals)
                        if any(v.lower() == "test" for v in vals):
                            test_value_alerts.append({"table": tbl, "column": cname, "values": vals})
                        dimensions.append(
                            {
                                "table": tbl,
                                "column": cname,
                                "sample_values": vals,
                                "needs_business_label_mapping": has_ascii_codes,
                            }
                        )

            matched_doc = [ln for ln in doc_lines if tbl in ln or any(c in ln for c in metric_cols)][:3]
            table_meta[tbl] = {
                "columns": set(col_names),
                "row_count": cnt,
                "object_name": _camel_object_name(tbl),
            }
            objects.append(
                {
                    "name": _camel_object_name(tbl),
                    "backing_table": tbl,
                    "row_count": cnt,
                    "primary_key_candidates": pk_candidates,
                    "time_columns": date_cols,
                    "metric_columns": metric_cols,
                    "sensitive_properties": sensitive_cols,
                    "doc_hints": matched_doc,
                }
            )

        # 发现跨表候选 Links（基于 *_id 外键抽样匹配率）
        links: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str, str]] = set()
        for i, t1 in enumerate(selected):
            for t2 in selected[i + 1 :]:
                shared = sorted(table_meta[t1]["columns"] & table_meta[t2]["columns"])
                id_keys = [k for k in shared if k.lower().endswith("_id")]
                for key in id_keys:
                    rate_lr = inspector.join_match_rate(t1, t2, key)
                    rate_rl = inspector.join_match_rate(t2, t1, key)
                    best_rate = max(rate_lr, rate_rl)
                    if best_rate >= 0.30 and (t1, t2, key) not in seen_pairs:
                        seen_pairs.add((t1, t2, key))
                        src, tgt = (t2, t1) if rate_rl >= rate_lr else (t1, t2)
                        links.append(
                            {
                                "name": f"{src}_to_{tgt}_by_{key}",
                                "source": table_meta[src]["object_name"],
                                "target": table_meta[tgt]["object_name"],
                                "source_table": src,
                                "target_table": tgt,
                                "join_keys": [key],
                                "sample_match_rate": best_rate,
                                "confidence": "high" if best_rate >= 0.80 else "medium",
                            }
                        )

        # 识别疑似金额口径歧义组
        unique_amount_names = sorted({col for _, col in amount_cols_seen})
        ambiguity_suggestions: list[dict[str, Any]] = []
        if len(unique_amount_names) >= 2:
            ambiguity_suggestions.append(
                {
                    "id": "revenue_or_sales_ambiguity",
                    "candidate_columns": unique_amount_names,
                    "question": "检测到多个金额类字段，请业务确认常用「销售额」默认口径或是否需要强制反问澄清。",
                }
            )

        return {
            "status": "pending_human_confirmation",
            "source_database": str(db_path.name),
            "engine": inspector.kind,
            "objects": objects,
            "links": links,
            "dimensions": dimensions,
            "ambiguity_suggestions": ambiguity_suggestions,
            "security_suggestions": sensitive_findings,
            "data_hygiene_alerts": test_value_alerts,
        }
    finally:
        inspector.close()


def write_ontology_draft(draft: dict[str, Any], out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# 自动盘点生成的候选业务本体草稿（pending_human_confirmation）\n"
        "# 请业务负责人核对：1) 金额口径歧义组  2) 跨表关联关系  3) 敏感列脱敏与行级权限\n\n"
    )
    body = yaml.safe_dump(draft, allow_unicode=True, sort_keys=False)
    out_path.write_text(header + body, encoding="utf-8")
    return out_path
