"""受限 Python 计算。

只允许读写上一次查询放进 rows 的值。写死的业务数字会被拒绝。
"""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout

from agent.frames import latest_frame

ALLOWED_NAMES = {
    "rows",
    "result",
    "abs",
    "round",
    "min",
    "max",
    "sum",
    "len",
    "sorted",
    "enumerate",
    "range",
    "float",
    "int",
    "str",
    "list",
    "dict",
    "tuple",
    "zip",
    "any",
    "all",
    "reversed",
    "True",
    "False",
    "None",
}
ALLOWED_ATTRS = {"get", "keys", "items", "values"}
ALLOWED_NUMBERS = {0, 1, -1, 2, 0.0, 1.0, -1.0, 2.0}
BANNED_NODES = (
    ast.Import,
    ast.ImportFrom,
    ast.Global,
    ast.Nonlocal,
    ast.ClassDef,
    ast.AsyncFunctionDef,
    ast.Await,
    ast.Yield,
    ast.YieldFrom,
    ast.With,
    ast.AsyncWith,
    ast.Try,
    ast.Raise,
    ast.Delete,
    ast.While,
    ast.AsyncFor,
    ast.Lambda,
    ast.JoinedStr,
    ast.FormattedValue,
)
MAX_CODE_CHARS = 2000
TIMEOUT_SECONDS = 1.0


class SandboxError(ValueError):
    pass


def run_analysis(code: str, rows: list[dict]) -> object:
    source = (code or "").strip()
    if not source:
        raise SandboxError("没有收到计算代码。")
    if len(source) > MAX_CODE_CHARS:
        raise SandboxError("计算代码过长。")
    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        raise SandboxError(f"代码无法解析：{exc.msg}") from exc
    _check(tree)
    safe_builtins = {
        "abs": abs,
        "round": round,
        "min": min,
        "max": max,
        "sum": sum,
        "len": len,
        "sorted": sorted,
        "enumerate": enumerate,
        "range": range,
        "float": float,
        "int": int,
        "str": str,
        "list": list,
        "dict": dict,
        "tuple": tuple,
        "zip": zip,
        "any": any,
        "all": all,
        "reversed": reversed,
        "True": True,
        "False": False,
        "None": None,
    }
    namespace = {"__builtins__": safe_builtins, "rows": rows, **safe_builtins}
    compiled = compile(tree, "<analysis>", "exec")

    def _invoke() -> None:
        exec(compiled, namespace, namespace)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_invoke)
        try:
            future.result(TIMEOUT_SECONDS)
        except FuturesTimeout as exc:
            raise SandboxError("计算超时。") from exc
        except SandboxError:
            raise
        except Exception as exc:
            raise SandboxError(f"计算失败：{exc}") from exc
    if "result" not in namespace:
        raise SandboxError("代码没有给 result 赋值。")
    return namespace["result"]


def analyze_latest(code: str) -> str:
    frame = latest_frame()
    if frame is None:
        return "还没有查询结果。请先调用 execute_sql。"
    try:
        value = run_analysis(code, frame.rows)
    except SandboxError as exc:
        return f"Python 沙箱拒绝执行：{exc}"
    rendered = _render(value)
    return f"沙箱结果（只使用了上一次查询的 {len(frame.rows)} 行）：\n{rendered}"


def _check(tree: ast.AST) -> None:
    assigned: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                _collect_target(target, assigned)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.For, ast.NamedExpr)):
            target = node.target
            _collect_target(target, assigned)
        elif isinstance(node, ast.FunctionDef):
            assigned.add(node.name)
            for arg in [*node.args.args, *node.args.kwonlyargs]:
                assigned.add(arg.arg)
        elif isinstance(node, ast.comprehension):
            _collect_target(node.target, assigned)

    for node in ast.walk(tree):
        if isinstance(node, BANNED_NODES):
            raise SandboxError(f"不能使用 {type(node).__name__}。")
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr not in ALLOWED_ATTRS:
                raise SandboxError(f"不能访问属性 {node.attr}。")
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id not in ALLOWED_NAMES and node.id not in assigned:
                raise SandboxError(f"不能使用名称 {node.id}。")
        if isinstance(node, ast.Constant):
            _check_constant(node.value)


def _collect_target(target: ast.AST, assigned: set[str]) -> None:
    if isinstance(target, ast.Name):
        assigned.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for item in target.elts:
            _collect_target(item, assigned)


def _check_constant(value: object) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        if value not in ALLOWED_NUMBERS:
            raise SandboxError("不能写死业务数字，请使用 rows 里的值。")
        return
    if isinstance(value, str) and _is_numeric_text(value):
        raise SandboxError("不能用字符串写死数字。")


def _is_numeric_text(value: str) -> bool:
    text = value.replace(",", "").replace("_", "").strip()
    if not text:
        return False
    try:
        float(text)
    except ValueError:
        return False
    return True


def _render(value: object) -> str:
    if isinstance(value, (dict, list, tuple)):
        import json

        return json.dumps(value, ensure_ascii=False, default=str)[:4000]
    return str(value)[:4000]
