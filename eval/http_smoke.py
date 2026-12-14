"""Run the live smoke scenarios against a running Data Agent HTTP service."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4

import duckdb

from eval.live import GMV_TURNS, NET_TURN, ROOT, amount_present, attribution_checks, business_checks, gold, reporting_text


def smoke(base_url):
    def post(path, payload):
        req = Request(base_url + path, data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(req, timeout=150) as response:
            return json.load(response)

    with urlopen(base_url + "/", timeout=5) as response:
        if response.status != 200:
            raise RuntimeError(f"Homepage returned HTTP {response.status}")

    checks = []
    for metric, turns in (("gmv", GMV_TURNS), ("net_pay_amount", (NET_TURN,))):
        thread_id = None
        user_id = f"http-smoke-{uuid4().hex[:12]}"
        with duckdb.connect(str(ROOT / "data/warehouse.duckdb"), read_only=True) as db:
            for index, (question, month, region, dimension) in enumerate(turns):
                result = post("/api/ask", {"question": question, "thread_id": thread_id, "user_id": user_id})
                expected_clarification = metric == "gmv" and index == 0
                if expected_clarification:
                    options = (result.get("clarify") or {}).get("options", [])
                    checks.append({
                        "case": "gmv-clarify", "trace_id": result.get("trace_id"),
                        "trace_export": result.get("trace_export"),
                        "clarification": result["status"] == "clarify" and
                        {option["id"] for option in options} == {"gmv", "net_pay_amount"},
                    })
                    if result["status"] == "clarify":
                        result = post(f"/api/sessions/{result['thread_id']}/resume", {"choice": metric})
                same_thread = not thread_id or result["thread_id"] == thread_id
                thread_id = result["thread_id"]
                row = {
                    "case": f"{metric}-{index + 1}", "trace_id": result.get("trace_id"),
                    "trace_export": result.get("trace_export"), "answer_status": result["status"] == "answer",
                    "same_thread": same_thread,
                }
                expected = gold(db, metric, month, region, dimension)
                answer = result.get("answer") or ""
                if month:
                    row["amount"] = amount_present(reporting_text(answer), next(iter(expected.values())))
                else:
                    attribution, _ = attribution_checks(result.get("chart"), dimension, expected, reporting_text(answer))
                    row.update(attribution)
                    if dimension == "channel":
                        business, _ = business_checks(expected, answer)
                        row.update(business)
                checks.append(row)
    return checks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8765")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--require-export", action="store_true")
    args = parser.parse_args()
    results = smoke(args.base_url.rstrip("/"))
    rendered = json.dumps(results, ensure_ascii=False, indent=2)
    print(rendered)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    passed = all(
        row["trace_id"]
        and (not args.require_export or row["trace_export"] == "accepted")
        and all(value for value in row.values() if isinstance(value, bool))
        for row in results
    )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
