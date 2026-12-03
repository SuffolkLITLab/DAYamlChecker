"""Conservative, intrablock checks for repeatable external side effects."""

import ast
from collections.abc import Iterable
from typing import Any

_HTTP_MODULES = {"requests", "httpx"}
_WRITE_METHODS = {"post", "put", "patch", "delete"}


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_name(node.value)}.{node.attr}"
    return ""


def declared_daweb_names(documents: Iterable[dict[str, Any]]) -> set[str]:
    """Recognize explicit, unambiguous DAWeb declarations in this YAML file."""
    declarations: dict[str, set[bool]] = {}
    for document in documents:
        doc = {str(key).lower(): value for key, value in document.items()}
        if "generic object" in doc:
            continue
        objects = doc.get("objects")
        if not isinstance(objects, list):
            continue
        for item in objects:
            if not isinstance(item, dict):
                continue
            for name, value in item.items():
                if not isinstance(name, str) or name == "__line__":
                    continue
                try:
                    expression = (
                        ast.parse(value, mode="eval").body
                        if isinstance(value, str)
                        else None
                    )
                except (SyntaxError, ValueError):
                    expression = None
                constructor = (
                    expression.func if isinstance(expression, ast.Call) else expression
                )
                declarations.setdefault(name, set()).add(
                    constructor is not None
                    and _name(constructor)
                    in {
                        "DAWeb",
                        "DAWeb.using",
                        "docassemble.base.util.DAWeb",
                        "docassemble.base.util.DAWeb.using",
                    }
                )
    return {name for name, kinds in declarations.items() if kinds == {True}}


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


def find_unguarded_calls(
    code: str, *, daweb_names: Iterable[str] = ()
) -> list[tuple[int, str]]:
    """Return Python line/name pairs, without executing code or following imports.

    Recognizes messaging, session creation, DAWeb and requests/httpx writes.
    Read-only calls and arbitrary application helpers are outside this rule.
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
        elif isinstance(node, ast.ImportFrom) and node.module in _HTTP_MODULES | {
            "docassemble.base.util"
        }:
            for item in node.names:
                aliases[item.asname or item.name] = f"{node.module}.{item.name}"
    findings: list[tuple[int, str]] = []

    def resolve(node: ast.AST) -> str:
        name = _name(node)
        root, _, tail = name.partition(".")
        return aliases.get(root, root) + (f".{tail}" if tail else "")

    def receiver_kind(node: ast.AST, receivers: dict[str, str]) -> str | None:
        if isinstance(node, ast.Call):
            constructor = resolve(node.func)
            if constructor in {
                "DAWeb",
                "DAWeb.using",
                "docassemble.base.util.DAWeb",
                "docassemble.base.util.DAWeb.using",
            }:
                return "daweb"
            if constructor in {
                "requests.Session",
                "requests.session",
                "httpx.Client",
                "httpx.AsyncClient",
            }:
                return "http"
        return receivers.get(_name(node))

    def visit(node: ast.AST, guards: set[str], receivers: dict[str, str]) -> None:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            if node.value is not None:
                visit(node.value, guards, receivers)
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            kind = (
                receiver_kind(node.value, receivers) if node.value is not None else None
            )
            for target in targets:
                visit(target, guards, receivers)
                name = _name(target)
                if kind and name:
                    receivers[name] = kind
                else:
                    receivers.pop(name, None)
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            visit(node.iter, guards, receivers)
            local = receivers.copy()
            for loop_binding in ast.walk(node.target):
                if isinstance(loop_binding, ast.Name):
                    local.pop(loop_binding.id, None)
            for stmt in (*node.body, *node.orelse):
                visit(stmt, guards, local)
            for name in list(receivers):
                if local.get(name) != receivers[name]:
                    receivers.pop(name)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            local = receivers.copy()
            for item in node.items:
                visit(item.context_expr, guards, local)
                kind = receiver_kind(item.context_expr, local)
                if item.optional_vars is not None:
                    name = _name(item.optional_vars)
                    local.pop(name, None)
                    if kind:
                        local[name] = kind
            for stmt in node.body:
                visit(stmt, guards, local)
            # A context manager may rebind names; do not retain stale type facts.
            for name in list(receivers):
                if local.get(name) != receivers[name]:
                    receivers.pop(name)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            # The caller's guard is not established when defining a function.
            # Defaults and decorators execute now; bodies execute later.
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if default is not None:
                    visit(default, guards, receivers)
            local = receivers.copy()
            for argument in ast.walk(node.args):
                if isinstance(argument, ast.arg):
                    local.pop(argument.arg, None)
            # Local bindings mask interview objects even before assignment.
            for binding in ast.walk(node):
                if isinstance(binding, ast.Name) and isinstance(binding.ctx, ast.Store):
                    local.pop(binding.id, None)
            if isinstance(node, ast.Lambda):
                visit(node.body, set(), local)
            else:
                for decorator in node.decorator_list:
                    visit(decorator, guards, receivers)
                for stmt in node.body:
                    visit(stmt, set(), local)
            return
        if isinstance(node, (ast.If, ast.IfExp, ast.While)):
            visit(node.test, guards, receivers)
            body = [node.body] if isinstance(node, ast.IfExp) else node.body
            other = [node.orelse] if isinstance(node, ast.IfExp) else node.orelse
            body_receivers = receivers.copy()
            other_receivers = receivers.copy()
            for child in body:
                visit(child, guards | _task_guards(node.test), body_receivers)
            for child in other:
                # A loop can also finish via break: do not infer its else guard.
                extra = (
                    set()
                    if isinstance(node, ast.While)
                    else _task_guards(node.test, False)
                )
                visit(child, guards | extra, other_receivers)
            for name in list(receivers):
                if (
                    body_receivers.get(name) != receivers[name]
                    or other_receivers.get(name) != receivers[name]
                ):
                    receivers.pop(name)
            return
        if isinstance(node, ast.BoolOp):
            active = guards.copy()
            for child in node.values:
                visit(child, active, receivers)
                active |= _task_guards(child, isinstance(node.op, ast.And))
            return
        if isinstance(node, ast.Call):
            name = _name(node.func)
            root, _, tail = name.partition(".")
            resolved = aliases.get(root, root) + (f".{tail}" if tail else "")
            builtin = resolved.removeprefix("docassemble.base.util.")
            is_message = builtin in {"send_email", "send_sms"}
            is_other_effect = builtin in {"send_fax", "create_session"}
            kind = (
                receiver_kind(node.func.value, receivers)
                if isinstance(node.func, ast.Attribute)
                else None
            )
            method_name = node.func.attr if isinstance(node.func, ast.Attribute) else ""
            is_daweb_write = kind == "daweb" and method_name in _WRITE_METHODS
            is_write = resolved in {
                f"{module}.{method}"
                for module in _HTTP_MODULES
                for method in _WRITE_METHODS
            }
            is_write = is_write or (kind is not None and method_name in _WRITE_METHODS)
            if resolved in {f"{module}.request" for module in _HTTP_MODULES} or (
                kind == "http" and method_name == "request"
            ):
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
            if is_message or is_write or is_other_effect:
                task = next(
                    (kw.value for kw in node.keywords if kw.arg == "task"), None
                )
                guarded = (
                    ast.dump(task) in guards
                    if (is_message or is_daweb_write) and task is not None
                    else bool(guards)
                )
                if not guarded:
                    findings.append((node.lineno, ast.unparse(node.func)))
        for descendant in ast.iter_child_nodes(node):
            visit(descendant, guards, receivers)

    visit(tree, set(), {name: "daweb" for name in daweb_names})
    return findings
