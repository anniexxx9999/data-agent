"""SQL 执行失败和空结果枚举的重试上限。不调用模型。"""

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent.graph import ENUM_LOOKUP_STOP, SQL_RETRY_STOP, build_agent_graph

BAD_COLUMN = "SELECT no_such_column FROM dws_sales_daily"
DROP_TABLE = "DROP TABLE dws_sales_daily"
EMPTY_SQL = "SELECT channel FROM dws_sales_daily WHERE channel = 'not-a-real-channel'"
OK_SQL = "SELECT COUNT(*) AS cnt FROM dws_sales_daily"
SAMPLE = {"table_name": "dws_sales_daily", "column_name": "channel"}


class RepeatSql:
    def __init__(self, sqls: list[str]):
        self.sqls = sqls
        self.calls = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        sql = self.sqls[min(self.calls, len(self.sqls) - 1)]
        self.calls += 1
        return AIMessage(
            content="",
            tool_calls=[{"id": f"call-{self.calls}", "name": "execute_sql", "args": {"sql": sql}}],
        )


def _run(monkeypatch, sqls: list[str], thread_id: str):
    fake = RepeatSql(sqls)
    monkeypatch.setattr("agent.graph._build_llm", lambda: fake)
    app = build_agent_graph()
    seen = list(
        app.stream(
            {
                "messages": [HumanMessage(content="查一下订单量")],
                "step_count": 0,
                "user_id": "tester",
                "role": "national_director",
            },
            {"configurable": {"thread_id": thread_id}},
            stream_mode="updates",
        )
    )
    tool_texts = []
    finals = []
    for event in seen:
        for payload in event.values():
            if not isinstance(payload, dict):
                continue
            for message in payload.get("messages") or []:
                if isinstance(message, ToolMessage):
                    tool_texts.append(message.content)
                elif isinstance(message, AIMessage) and not message.tool_calls:
                    finals.append(message.content)
    return fake, tool_texts, finals


def test_execution_errors_stop_after_three(monkeypatch):
    fake, tool_texts, finals = _run(monkeypatch, [BAD_COLUMN], "heal-errors")
    failures = [text for text in tool_texts if "SQL 执行失败" in text]
    assert len(failures) == 3
    assert fake.calls == 3
    assert finals[-1] == SQL_RETRY_STOP


def test_gateway_denials_do_not_consume_the_execution_error_budget(monkeypatch):
    fake, tool_texts, finals = _run(
        monkeypatch,
        [DROP_TABLE, DROP_TABLE, BAD_COLUMN, DROP_TABLE, BAD_COLUMN, BAD_COLUMN, BAD_COLUMN],
        "heal-denials",
    )
    failures = [text for text in tool_texts if "SQL 执行失败" in text]
    denials = [text for text in tool_texts if "仅允许执行 SELECT" in text]
    assert len(failures) == 3
    assert len(denials) == 3
    assert fake.calls == 6
    assert finals[-1] == SQL_RETRY_STOP


class ScriptedTools:
    def __init__(self, planned: list[tuple[str, dict]]):
        self.planned = planned
        self.calls = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        name, args = self.planned[min(self.calls, len(self.planned) - 1)]
        self.calls += 1
        return AIMessage(
            content="",
            tool_calls=[{"id": f"call-{self.calls}", "name": name, "args": args}],
        )


def _run_script(monkeypatch, planned: list[tuple[str, dict]], thread_id: str):
    fake = ScriptedTools(planned)
    monkeypatch.setattr("agent.graph._build_llm", lambda: fake)
    app = build_agent_graph()
    seen = list(
        app.stream(
            {
                "messages": [HumanMessage(content="查一下订单量")],
                "step_count": 0,
                "user_id": "tester",
                "role": "national_director",
            },
            {"configurable": {"thread_id": thread_id}},
            stream_mode="updates",
        )
    )
    tools = []
    finals = []
    for event in seen:
        for payload in event.values():
            if not isinstance(payload, dict):
                continue
            for message in payload.get("messages") or []:
                if isinstance(message, ToolMessage):
                    tools.append((message.name, message.content))
                elif isinstance(message, AIMessage) and not message.tool_calls:
                    finals.append(message.content)
    return fake, tools, finals


def test_empty_result_allows_only_one_more_enum_lookup(monkeypatch):
    fake, tools, finals = _run_script(
        monkeypatch,
        [("execute_sql", {"sql": EMPTY_SQL}), ("sample_column_values", SAMPLE), ("sample_column_values", SAMPLE)],
        "heal-empty-enum",
    )
    enums = [text for name, text in tools if name == "sample_column_values"]
    empties = [text for name, text in tools if name == "execute_sql" and "返回 0 行" in text]
    assert len(empties) == 1
    assert len(enums) == 1
    assert "wx_mini" in enums[0]
    assert fake.calls == 3
    assert finals[-1] == ENUM_LOOKUP_STOP


def test_enum_lookup_before_an_empty_result_does_not_spend_the_one_lookup(monkeypatch):
    fake, tools, finals = _run_script(
        monkeypatch,
        [
            ("sample_column_values", SAMPLE),
            ("execute_sql", {"sql": EMPTY_SQL}),
            ("sample_column_values", SAMPLE),
            ("sample_column_values", SAMPLE),
        ],
        "heal-enum-before-empty",
    )
    enums = [text for name, text in tools if name == "sample_column_values"]
    assert len(enums) == 2
    assert fake.calls == 4
    assert finals[-1] == ENUM_LOOKUP_STOP


def test_sql_still_runs_after_the_one_enum_lookup(monkeypatch):
    fake, tools, finals = _run_script(
        monkeypatch,
        [
            ("execute_sql", {"sql": EMPTY_SQL}),
            ("sample_column_values", SAMPLE),
            ("execute_sql", {"sql": OK_SQL}),
            ("sample_column_values", SAMPLE),
        ],
        "heal-sql-after-enum",
    )
    names = [name for name, _ in tools]
    assert names == ["execute_sql", "sample_column_values", "execute_sql"]
    assert "执行成功" in tools[2][1]
    assert "返回 0 行" not in tools[2][1]
    assert fake.calls == 4
    assert finals[-1] == ENUM_LOOKUP_STOP
