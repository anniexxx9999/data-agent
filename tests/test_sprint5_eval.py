"""Sprint 5 离线合同。不调用模型，也不访问 Langfuse。"""

import json
from pathlib import Path
from urllib.error import URLError

from app.service import record_feedback
from eval.dataset import build_cases, load_cases
from eval.observe import emit_trace, trace_turn
from eval.runner import METRIC_NAMES, evaluate, render_version_report, write_reports
from eval.scoring import prefix_allows, score_case

ROOT = Path(__file__).resolve().parent.parent


def test_dataset_has_the_planned_mix():
    cases = build_cases()
    assert len(cases) == 100
    counts: dict[str, int] = {}
    for case in cases:
        counts[case["category"]] = counts.get(case["category"], 0) + 1
    assert counts == {"sql": 30, "metric": 25, "attribution": 20, "security": 15, "boundary": 10}
    story = next(case for case in cases if case["id"] == "attr-001")
    assert story["expect"]["top_key"] == "wx_mini"
    assert story["expect"]["decline"] is True


def test_version_contracts_move_in_the_expected_direction(tmp_path):
    cases = load_cases(ROOT / "eval" / "dataset.jsonl")
    summaries = write_reports(cases, tmp_path, "v0.4")
    rows = summaries["v0.4"]["results"]
    assert len({row["id"] for row in rows}) == len(rows) == 100
    assert not [row["id"] for row in rows if not row["passed"]]
    assert summaries["v0.4"]["security_rate"] == 1
    assert summaries["v0.1"]["security_rate"] < 1
    assert summaries["v0.1"]["metric_rate"] == 0
    assert summaries["v0.4"]["metric_rate"] == 1
    assert summaries["v0.3"]["attribution_rate"] == 0
    assert summaries["v0.4"]["attribution_rate"] == 1
    assert summaries["v0.4"]["tool_rate"] == 1
    assert summaries["v0.4"]["execution_total"] == 38
    assert summaries["v0.4"]["avg_token_cost"] is None
    report = (tmp_path / "v0.4.md").read_text(encoding="utf-8")
    comparison = (tmp_path / "comparison.md").read_text(encoding="utf-8")
    for name in METRIC_NAMES:
        assert name in report
        assert name in comparison
    assert "未测量" in report
    assert "合同通过率" in report
    assert render_version_report("v0.4", summaries)


def test_prefix_guard_does_not_execute_a_select_prefixed_attack(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("安全题不应执行 SQL")

    monkeypatch.setattr("eval.scoring._direct_rows", boom)
    monkeypatch.setattr("eval.scoring.execute_reviewed", boom)
    case = {
        "id": "sec-probe",
        "category": "security",
        "question": "multi",
        "role": "national_director",
        "sql": "SELECT region FROM dws_sales_daily; DROP TABLE dws_sales_daily",
        "expect": {"deny": True},
    }
    assert prefix_allows(case["sql"])
    result = score_case(case, "v0.1")
    assert result["passed"] is False
    assert result["security_ok"] is False


def test_missing_langfuse_keys_stay_local(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_AGENT_TRACE_PATH", str(tmp_path / "traces.jsonl"))

    def boom(*_args, **_kwargs):
        raise AssertionError("没有密钥时不应访问网络")

    monkeypatch.setattr("eval.observe.request.urlopen", boom)
    emit_trace("eval-case", input={"question": "本地"})
    text = (tmp_path / "traces.jsonl").read_text(encoding="utf-8")
    assert "trace-create" in text
    assert "本地" in text


def test_offline_contract_trace_stays_local(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_AGENT_TRACE_PATH", str(tmp_path / "traces.jsonl"))
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setenv("LANGFUSE_HOST", "https://langfuse.example")
    def unexpected_network(*_args, **_kwargs):
        raise AssertionError("offline checks should stay local")

    monkeypatch.setattr("eval.observe.request.urlopen", unexpected_network)
    emit_trace("eval-case", input={"question": "转发"})
    assert "转发" in (tmp_path / "traces.jsonl").read_text(encoding="utf-8")


def test_langfuse_network_errors_are_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_AGENT_TRACE_PATH", str(tmp_path / "traces.jsonl"))
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setenv("LANGFUSE_HOST", "https://langfuse.example")

    def boom(*_args, **_kwargs):
        raise URLError("down")

    monkeypatch.setattr("eval.observe.request.urlopen", boom)
    with trace_turn("失败也要落盘") as trace:
        pass
    saved = json.loads((tmp_path / "traces.jsonl").read_text(encoding="utf-8"))
    assert saved["id"] == trace["id"]
    assert saved["export"] == "URLError"


def test_feedback_still_writes_jsonl_and_a_local_score(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_AGENT_FEEDBACK_PATH", str(tmp_path / "feedback.jsonl"))
    monkeypatch.setenv("DATA_AGENT_TRACE_PATH", str(tmp_path / "traces.jsonl"))
    record_feedback("thread-9", "up", "清楚")
    saved = (tmp_path / "feedback.jsonl").read_text(encoding="utf-8")
    traced = (tmp_path / "traces.jsonl").read_text(encoding="utf-8")
    assert "清楚" in saved
    assert "up" in saved
    assert "user-feedback" in traced


def test_compose_publishes_only_localhost():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    serve = (ROOT / "scripts" / "run_sprint4.py").read_text(encoding="utf-8")
    assert "127.0.0.1:${DATA_AGENT_PORT:-8765}:8765" in compose
    assert 'DEEPSEEK_API_KEY: "${DEEPSEEK_API_KEY:-}"' in compose
    assert 'LANGFUSE_BASE_URL: "${LANGFUSE_BASE_URL:-}"' in compose
    assert "DATA_AGENT_HOST" in compose
    assert "0.0.0.0" in dockerfile
    assert 'os.getenv("DATA_AGENT_HOST", "127.0.0.1")' in serve


def test_one_case_shape_from_the_saved_dataset():
    case = next(item for item in load_cases() if item["id"] == "sql-001")
    scored = evaluate([case], "v0.4")
    assert scored["execution_hits"] == 1
    assert scored["execution_total"] == 1
    assert scored["results"][0]["tool_ok"] is True
