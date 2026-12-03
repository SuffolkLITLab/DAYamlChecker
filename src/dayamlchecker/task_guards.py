"""Conservative, intrablock checks for repeatable external side effects."""

import ast

_HTTP_MODULES = {"requests", "httpx"}
_WRITE_METHODS = {"post", "put", "patch", "delete"}


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_name(node.value)}.{node.attr}"
    return ""


def _task_guards(node: ast.AST, truth: bool = True) -> set[str]:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return _task_guards(node.operand, not truth)
    if (
        isinstance(node, ast.Call)
        and _name(node.func)
        in {
            "task_not_yet_performed",
            "task_performed",
        }
        and len(node.args) == 1
    ):
        if truth == (_name(node.func) == "task_not_yet_performed"):
            return {ast.dump(node.args[0])}
    if isinstance(node, ast.BoolOp):
        parts = [_task_guards(value, truth) for value in node.values]
        if isinstance(node.op, ast.And) == truth:
            return set().union(*parts)
        return set.intersection(*parts)
    return set()


def find_unguarded_calls(code: str) -> list[tuple[int, str]]:
    """Return Python line/name pairs, without executing code or following imports.

    Recognizes send_email/send_sms and requests/httpx write methods. Read-only
    HTTP calls and arbitrary application helper functions are outside this rule.
    """
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return []
    aliases = {name: name for name in _HTTP_MODULES}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                if item.name in _HTTP_MODULES:
                    aliases[item.asname or item.name] = item.name
        elif isinstance(node, ast.ImportFrom) and node.module in _HTTP_MODULES:
            for item in node.names:
                aliases[item.asname or item.name] = f"{node.module}.{item.name}"
    findings: list[tuple[int, str]] = []

    def visit(node: ast.AST, guards: set[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            # The caller's guard is not established when defining a function.
            # Defaults and decorators execute now; bodies execute later.
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if default is not None:
                    visit(default, guards)
            if isinstance(node, ast.Lambda):
                visit(node.body, set())
            else:
                for decorator in node.decorator_list:
                    visit(decorator, guards)
                for stmt in node.body:
                    visit(stmt, set())
            return
        if isinstance(node, (ast.If, ast.IfExp, ast.While)):
            visit(node.test, guards)
            body = [node.body] if isinstance(node, ast.IfExp) else node.body
            other = [node.orelse] if isinstance(node, ast.IfExp) else node.orelse
            for child in body:
                visit(child, guards | _task_guards(node.test))
            for child in other:
                # A loop can also finish via break: do not infer its else guard.
                extra = (
                    set()
                    if isinstance(node, ast.While)
                    else _task_guards(node.test, False)
                )
                visit(child, guards | extra)
            return
        if isinstance(node, ast.BoolOp):
            active = guards.copy()
            for child in node.values:
                visit(child, active)
                active |= _task_guards(child, isinstance(node.op, ast.And))
            return
        if isinstance(node, ast.Call):
            name = _name(node.func)
            root, _, tail = name.partition(".")
            resolved = aliases.get(root, root) + (f".{tail}" if tail else "")
            is_message = name in {"send_email", "send_sms"}
            is_write = resolved in {
                f"{module}.{method}"
                for module in _HTTP_MODULES
                for method in _WRITE_METHODS
            }
            if resolved in {f"{module}.request" for module in _HTTP_MODULES}:
                method = (
                    node.args[0]
                    if node.args
                    else next(
                        (kw.value for kw in node.keywords if kw.arg == "method"), None
                    )
                )
                is_write = not (
                    isinstance(method, ast.Constant)
                    and isinstance(method.value, str)
                    and method.value.lower() in {"get", "head", "options"}
                )
            if is_message or is_write:
                task = next(
                    (kw.value for kw in node.keywords if kw.arg == "task"), None
                )
                guarded = (
                    ast.dump(task) in guards
                    if is_message and task is not None
                    else bool(guards)
                )
                if not guarded:
                    findings.append((node.lineno, name))
        for descendant in ast.iter_child_nodes(node):
            visit(descendant, guards)

    visit(tree, set())
    return findings
