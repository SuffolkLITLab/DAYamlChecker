"""Narrow complexity checks with evidence available in a single YAML file."""

import ast
import re
from typing import Any, cast

from dayamlchecker.accessibility import FIELD_NON_LABEL_KEYS
from dayamlchecker.style import ParsedInterviewDocument


def _keys(doc: dict[str, Any]) -> dict[str, Any]:
    return {str(k).lower(): v for k, v in doc.items()}


def _field_name(field: dict[str, Any]) -> str:
    for key in ("field", "no label"):
        if isinstance(field.get(key), str):
            return field[key].strip()
    # Require one unambiguous label, independent of YAML key order. Unknown
    # options make this conservative rather than silently selecting their value.
    options = FIELD_NON_LABEL_KEYS | {
        "object labeler",
        "css class",
        "save as",
        "address autocomplete",
        "input type",
        "under text",
        "rows",
        "disable others",
        "none of the above",
        "shuffle",
        "action",
        "image",
        "image width",
    }
    candidates = [
        value
        for key, value in field.items()
        if key not in options and isinstance(value, str)
    ]
    return candidates[0].strip() if len(candidates) == 1 else ""


def _mutates(tree: ast.AST, names: set[str]) -> bool:
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and node.id in names
        ):
            return True
        if (
            isinstance(
                node,
                (
                    ast.ExceptHandler,
                    ast.MatchAs,
                    ast.MatchStar,
                    ast.FunctionDef,
                    ast.AsyncFunctionDef,
                    ast.ClassDef,
                ),
            )
            and node.name in names
        ):
            return True
        if isinstance(node, ast.MatchMapping) and node.rest in names:
            return True
        if isinstance(node, (ast.Import, ast.ImportFrom)) and any(
            (a.asname or a.name.split(".")[0]) in names for a in node.names
        ):
            return True
    return False


def static_fields(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Accept only explicit fields; skip screens with generated/conditional fields."""
    fields = doc.get("fields")
    if not isinstance(fields, list):
        return {}
    result = {}
    for raw in fields:
        if not isinstance(raw, dict):
            return {}
        field = {str(k).lower(): v for k, v in raw.items()}
        if any(
            k in field
            for k in (
                "code",
                "show if",
                "hide if",
                "js show if",
                "js hide if",
                "disable if",
                "enable if",
                "js disable if",
                "js enable if",
            )
        ):
            return {}
        if "note" in field or "html" in field:
            continue
        name = _field_name(field)
        if not name or name in result:
            return {}
        result[name] = field
    return result


def narrow_advice(
    doc: dict[str, Any], source: str, instance: str | None
) -> dict[str, str]:
    advice: dict[str, str] = {}
    if "question" not in doc:
        return advice
    fields = static_fields(doc)
    if not fields:
        return advice
    # A generic fallback using x may serve other files or subclasses. Only flag
    # blocks that name one concrete instance throughout and never mention x.
    if (
        instance
        and not re.search(r"\bx\b", source)
        and not any(
            k in doc for k in ("event", "code", "template", "table", "validation code")
        )
        and all(name.startswith((instance + ".", instance + "[")) for name in fields)
    ):
        advice["generic object"] = (
            f"This generic block names `{instance}` directly in every field and never uses `x`. Consider removing `generic object`; these fields already identify the object they belong to."
        )
    # `sets` can be necessary for generated fields, button code, conditional
    # answers, or disabled variable scanning. Do not infer redundancy there.
    declared = doc.get("sets")
    names = [declared] if isinstance(declared, str) else declared
    if (
        isinstance(names, list)
        and names
        and all(isinstance(n, str) and n in fields for n in names)
        and not any(
            k in doc
            for k in (
                "generic object",
                "scan for variables",
                "only sets",
                "event",
                "buttons",
                "validation code",
                "undefine",
                "reconsider",
            )
        )
    ):
        advice["sets"] = (
            "Every name in `sets` is already supplied by an ordinary field on this question. Consider removing `sets`; the fields tell docassemble which answers this question supplies."
        )
    code = doc.get("validation code")
    if not isinstance(code, str):
        return advice
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return advice
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.If):
        return advice
    check = tree.body[0]
    if check.orelse or len(check.body) != 1 or not isinstance(check.body[0], ast.Expr):
        return advice
    call = check.body[0].value
    if (
        not isinstance(call, ast.Call)
        or not isinstance(call.func, ast.Name)
        or call.func.id != "validation_error"
    ):
        return advice

    # Restrict to ordinary numeric inputs, not objects with overloaded comparisons.
    def bound(node: ast.AST) -> tuple[str, str, int | float] | None:
        if (
            not isinstance(node, ast.Compare)
            or len(node.ops) != 1
            or len(node.comparators) != 1
        ):
            return None
        name = ast.unparse(node.left)
        value = node.comparators[0]
        if name not in fields or fields[name].get("datatype") not in (
            "integer",
            "number",
            "float",
            "currency",
        ):
            return None
        if not isinstance(value, ast.Constant) or type(value.value) not in (int, float):
            return None
        op = (
            "min"
            if isinstance(node.ops[0], ast.Lt)
            else "max" if isinstance(node.ops[0], ast.Gt) else ""
        )
        return (name, op, cast(int | float, value.value)) if op else None

    test = check.test
    if (
        isinstance(test, ast.BoolOp)
        and isinstance(test.op, ast.And)
        and len(test.values) == 2
    ):
        a, b = (bound(v) for v in test.values)
        if a and b and a[0] == b[0]:
            low, high = (a, b) if a[1] == "min" else (b, a)
            if low[1] == "min" and high[1] == "max" and low[2] <= high[2]:
                advice["validation code"] = (
                    f"`{ast.unparse(test)}` can never be true for this numeric field, so this validation never rejects an answer. Check the intended range. If answers must fall within a range, use the field's `min` and `max` options."
                )
    # A custom error can be intentional; do not warn merely because a single
    # field validator or min/max could replace otherwise valid validation.
    return advice


def intermediate_candidates(
    docs: list[ParsedInterviewDocument],
) -> list[tuple[ParsedInterviewDocument, str, str, int]]:
    """Tiny scalar calculations with one or two visible executable reads.

    Ignore unknown uses rather than interpreting strings as executable Python.
    Includes and external modules remain outside this local analysis.
    """
    normalized = [_keys(parsed.doc) for parsed in docs]
    scalar_fields = set()
    for doc in normalized:
        fields = doc.get("fields", [])
        if not isinstance(fields, list):
            continue
        for raw_field in fields:
            if not isinstance(raw_field, dict):
                continue
            field = _keys(raw_field)
            if field.get("datatype") in (
                "integer",
                "number",
                "float",
                "currency",
                "text",
                "yesno",
                "yesnowide",
                "yesnoradio",
                "boolean",
            ):
                name = _field_name(field)
                if name.isidentifier():
                    scalar_fields.add(name)
    trees = {}
    mutation_trees = []
    for i, doc in enumerate(normalized):
        for key in ("code", "validation code"):
            if isinstance(doc.get(key), str):
                try:
                    mutation_trees.append(ast.parse(doc[key]))
                except (SyntaxError, ValueError):
                    pass
        if isinstance(doc.get("code"), str):
            try:
                trees[i] = ast.parse(doc["code"])
            except (SyntaxError, ValueError):
                pass

    def small(node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in scalar_fields
        if isinstance(node, ast.Constant):
            return type(node.value) in (int, float, bool)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return small(node.operand)
        if isinstance(node, ast.BoolOp):
            return len(node.values) == 2 and all(small(v) for v in node.values)
        if isinstance(node, ast.BinOp) and isinstance(
            node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)
        ):
            return small(node.left) and small(node.right)
        return False

    def conditions(doc: dict[str, Any]) -> list[ast.AST]:
        # Supported expression positions only. In particular, a review item
        # uses `show if`, not `condition` or `hide if`:
        # https://github.com/jhpyle/docassemble/blob/36d7bd4d27324a3cde2ea92ebd5afe074cdcfe2d/docassemble_base/docassemble/base/parse.py#L4487-L4505
        values = [doc.get("if")]
        for section, keys in (
            ("fields", ("show if", "hide if")),
            ("review", ("show if",)),
        ):
            items = doc.get(section, [])
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict):
                    item = _keys(item)
                    for key in keys:
                        value = item.get(key)
                        if section == "fields":
                            value = (
                                _keys(value).get("code")
                                if isinstance(value, dict)
                                else None
                            )
                        values.append(value)
        found: list[ast.AST] = []
        for value in values:
            expressions = value if isinstance(value, list) else [value]
            for expression in expressions:
                if isinstance(expression, str):
                    try:
                        found.append(ast.parse(expression, mode="eval"))
                    except (SyntaxError, ValueError):
                        pass
        return found

    result = []
    for i, tree in trees.items():
        doc = normalized[i]
        if set(doc) - {"code", "id", "comment", "__line__"} or len(tree.body) != 1:
            continue
        stmt = tree.body[0]
        if (
            not isinstance(stmt, ast.Assign)
            or len(stmt.targets) != 1
            or not isinstance(stmt.targets[0], ast.Name)
        ):
            continue
        name, expr = stmt.targets[0].id, stmt.value
        sources = {n.id for n in ast.walk(expr) if isinstance(n, ast.Name)}
        operations = sum(
            isinstance(n, (ast.BinOp, ast.BoolOp, ast.UnaryOp)) for n in ast.walk(expr)
        )
        if not sources or name in sources or operations > 2 or not small(expr):
            continue
        if any(_mutates(t, sources) for t in mutation_trees):
            continue
        consumers = []
        mentions = 0
        uncertain = False
        for j, parsed in enumerate(docs):
            if j == i:
                continue
            count = len(re.findall(rf"\b{re.escape(name)}\b", str(parsed.doc)))
            if not count:
                continue
            if any(
                k in normalized[j]
                for k in (
                    "depends on",
                    "reconsider",
                    "undefine",
                    "scan for variables",
                    "only sets",
                )
            ):
                uncertain = True
                break
            candidates = conditions(normalized[j])
            if j in trees:
                candidates.append(trees[j])
            nodes = [n for t in candidates for n in ast.walk(t)]
            # Nested scopes may bind the same spelling locally. Mutating a source
            # can make inlining change evaluation order, so do not advise it.
            if any(
                isinstance(
                    n,
                    (
                        ast.FunctionDef,
                        ast.AsyncFunctionDef,
                        ast.ClassDef,
                        ast.Lambda,
                        ast.comprehension,
                        ast.NamedExpr,
                    ),
                )
                or (
                    isinstance(n, ast.Name)
                    and isinstance(n.ctx, ast.Store)
                    and n.id in sources
                )
                for n in nodes
            ):
                uncertain = True
                break
            reads = sum(
                isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load)
                for n in nodes
            )
            if reads != count:
                uncertain = True
                break
            consumers.append(j)
            mentions += reads
        if not uncertain and len(consumers) == 1 and 1 <= mentions <= 2:
            result.append((docs[i], name, ast.unparse(expr), mentions))
    return result
