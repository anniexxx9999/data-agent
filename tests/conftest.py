import pytest


@pytest.fixture(autouse=True)
def redirect_local_logs(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_AGENT_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("DATA_AGENT_TRACE_PATH", str(tmp_path / "traces.jsonl"))
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_HOST", raising=False)
