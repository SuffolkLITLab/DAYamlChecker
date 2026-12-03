"""Advisory complexity checks; these do not establish runtime correctness."""

import ast
import re
from typing import Any

from dayamlchecker.complexity_rules import intermediate_candidates, narrow_advice
from dayamlchecker.messages import Finding, MessageId, make_finding
from dayamlchecker.style import ParsedInterviewDocument

# Keep this deliberate and small: similarity to a helper is not a redefinition.
_HELPERS = {"comma_and_list", "comma_list", "list", "str", "dict", "set"}


def _normalized(doc: dict[str, Any]) -> dict[str, Any]:
    return {key.lower(): value for key, value in doc.items() if isinstance(key, str)}


_MODIFIER_ADVICE = {
    "if": "`if` chooses when this question can supply an answer. If you only need to control question order, consider putting that order in a code block. Keep `if` when choosing between different questions for the same answer.",
    "need": "`need` gets these values before showing the question. Consider putting the main interview steps in an interview-order code block. Keep `need` for preparation that belongs to this screen.",
    "sets": "`sets` tells docassemble which answers this question supplies. Ordinary fields already do this. Keep `sets` when answers come from generated fields or button code.",
    "undefine": "`undefine` forgets these answers before showing the question. Keep it if the user should answer again. For a calculated value that changes with another answer, consider `depends on` on its code block.",
    "reconsider": "`reconsider` refreshes these values before showing the question. For calculations based on other answers, consider `depends on` on their code blocks. Keep `reconsider` when the screen needs fresh data from elsewhere.",
}


def _declared_class(node: ast.AST) -> ast.AST:
    while (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "using"
    ):
        node = node.func.value
    return node


def _single_instances(docs: list[ParsedInterviewDocument]) -> dict[str, str]:
    instances: dict[str, set[str]] = {}
    repeated: set[str] = set()
    for parsed in docs:
        objects = _normalized(parsed.doc).get("objects", [])
        if not isinstance(objects, list):
            continue
        for declaration in objects:
            if not isinstance(declaration, dict):
                continue
            for variable, expression in declaration.items():
                if not isinstance(variable, str) or not isinstance(expression, str):
                    continue
                try:
                    node = ast.parse(expression, mode="eval").body
                except (SyntaxError, ValueError):
                    continue
                class_node = _declared_class(node)
                if isinstance(class_node, ast.Name):
                    collection_types = {
                        "ALPeopleList": "ALIndividual",
                        "PeopleList": "Individual",
                    }
                    if class_node.id in collection_types:
                        repeated.add(collection_types[class_node.id])
                    instances.setdefault(class_node.id, set()).add(variable)
                    if "[" in variable or "generic object" in _normalized(parsed.doc):
                        repeated.add(class_node.id)
                # A collection of a type is already reuse, even if declared once.
                while (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "using"
                ):
                    for keyword in node.keywords:
                        if keyword.arg == "object_type":
                            element = _declared_class(keyword.value)
                            if isinstance(element, ast.Name):
                                repeated.add(element.id)
                    node = node.func.value
    return {
        name: next(iter(values))
        for name, values in instances.items()
        if len(values) == 1 and name not in repeated
    }


def _python_line(
    parsed: ParsedInterviewDocument, key: str, line: int, column: int
) -> int:
    """Map an AST position through literal/folded YAML and inherited scalars."""
    from ruamel.yaml.nodes import MappingNode, ScalarNode, SequenceNode
    from dayamlchecker.yaml_structure import _make_yaml_parser

    root = _make_yaml_parser().compose(parsed.source_code)
    seen: set[int] = set()

    def scalar(mapping: Any) -> Any:
        if not isinstance(mapping, MappingNode) or id(mapping) in seen:
            return None
        seen.add(id(mapping))
        for name, value in reversed(mapping.value):
            if isinstance(name, ScalarNode) and name.value.lower() == key:
                return value
        for name, value in mapping.value:
            if name.value != "<<":
                continue
            for merged in value.value if isinstance(value, SequenceNode) else [value]:
                inherited = scalar(merged)
                if inherited is not None:
                    return inherited
        return None

    node = scalar(root)
    if not isinstance(node, ScalarNode):
        return parsed.line_for_key(key)
    start = parsed.document_start_line + node.start_mark.line
    if node.style not in ("|", ">"):
        return start
    decoded = node.value
    offset = (
        sum(len(part) for part in decoded.splitlines(keepends=True)[: line - 1])
        + column
    )
    cursor = 0
    raw = parsed.source_code.splitlines()
    for index in range(node.start_mark.line + 1, min(node.end_mark.line + 1, len(raw))):
        text = raw[index].strip()
        if not text:
            continue
        begin = decoded.find(text, cursor)
        if begin < 0:
            continue
        end = begin + len(text)
        if cursor <= offset < end:
            return parsed.document_start_line + index
        cursor = end
    return start


def find_complexity_findings(
    docs: list[ParsedInterviewDocument], *, input_file: str, enabled: bool
) -> list[Finding]:
    findings: list[Finding] = []
    single_instances = _single_instances(docs)
    for parsed in docs:
        doc = _normalized(parsed.doc)

        def emit(message_id: MessageId, key: str, **context: Any) -> None:
            findings.append(
                make_finding(
                    message_id,
                    file_name=input_file,
                    line_number=parsed.line_for_key(key),
                    **context,
                )
            )

        for key in ("code", "validation code"):
            code = doc.get(key)
            if not isinstance(code, str):
                continue
            try:
                tree = ast.parse(code)
            except (SyntaxError, ValueError):
                continue

            # Only bindings in the interview scope shadow its helpers. Function
            # locals and class methods are deliberately excluded.
            def bindings(node: ast.AST) -> set[tuple[str, int, int]]:
                if isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                ):
                    outer = list(node.decorator_list)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        outer.extend(node.args.defaults)
                        outer.extend(v for v in node.args.kw_defaults if v is not None)
                    else:
                        outer.extend(node.bases)
                        outer.extend(k.value for k in node.keywords)
                    return {(node.name, node.lineno, node.col_offset)}.union(
                        *(bindings(v) for v in outer)
                    )
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    return {(node.id, node.lineno, node.col_offset)}
                if isinstance(node, ast.Lambda):
                    return set()
                if isinstance(node, ast.AnnAssign) and node.value is None:
                    return set()
                if isinstance(
                    node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
                ):
                    # Comprehension loop targets are local, but walrus targets
                    # bind in the enclosing scope. Do not enter nested lambdas.
                    def walruses(part: ast.AST) -> set[tuple[str, int, int]]:
                        if isinstance(part, ast.Lambda):
                            return set()
                        if isinstance(part, ast.NamedExpr):
                            return bindings(part)
                        return set().union(
                            *(walruses(c) for c in ast.iter_child_nodes(part))
                        )

                    return walruses(node)
                found = set().union(
                    *(bindings(child) for child in ast.iter_child_nodes(node))
                )
                if (
                    isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar))
                    and node.name
                ):
                    found.add((node.name, node.lineno, node.col_offset))
                if isinstance(node, ast.MatchMapping) and node.rest:
                    found.add((node.rest, node.lineno, node.col_offset))
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in node.names:
                        if (
                            isinstance(node, ast.ImportFrom)
                            and node.module in {"builtins", "docassemble.base.util"}
                            and (alias.asname is None or alias.asname == alias.name)
                        ):
                            continue
                        found.add(
                            (
                                alias.asname or alias.name.split(".")[0],
                                node.lineno,
                                node.col_offset,
                            )
                        )
                return found

            for name, line, column in sorted(bindings(tree)):
                if name not in _HELPERS:
                    continue
                line_number = _python_line(parsed, key, line, column)
                findings.append(
                    make_finding(
                        MessageId.SHADOWED_COMMON_HELPER,
                        file_name=input_file,
                        line_number=line_number,
                        name=name,
                    )
                )

        generic = doc.get("generic object")
        narrow = narrow_advice(
            doc,
            parsed.source_code,
            single_instances.get(generic) if isinstance(generic, str) else None,
        )
        for key, advice in narrow.items():
            message_id = {
                "generic object": MessageId.SINGLE_USE_GENERIC_OBJECT,
                "sets": MessageId.QUESTION_LOGIC_MODIFIER,
                "validation code": MessageId.COMPLEX_VALIDATION_CODE,
            }[key]
            emit(message_id, key, advice=advice, modifier=key)
        if not enabled:
            continue
        if (
            "generic object" not in narrow
            and isinstance(generic, str)
            and generic in single_instances
        ):
            # x[i] handles repeated objects rather than a single concrete target.
            if not re.search(r"\bx(?:\s*\.\s*\w+)*\s*\[", parsed.source_code):
                emit(
                    MessageId.SINGLE_USE_GENERIC_OBJECT,
                    "generic object",
                    class_name=generic,
                    instance=single_instances[generic],
                    advice=f"Only one `{generic}` (`{single_instances[generic]}`) is listed in this file’s `objects:` blocks. If this block is only for that instance and is not meant as a fallback, consider writing it for the instance directly. Keep `generic object` for shared patterns, subclasses, repeated items, or objects from other files.",
                )
        if "question" not in doc:
            continue
        fields = doc.get("fields")
        dynamic_fields = (
            isinstance(fields, dict) and "code" in _normalized(fields)
        ) or (
            isinstance(fields, list)
            and any(
                isinstance(field, dict)
                and set(_normalized(field)) - {"__line__"} == {"code"}
                for field in fields
            )
        )
        for key in ("if", "need", "sets", "undefine", "reconsider"):
            if key in narrow or key not in doc or doc[key] is False:
                continue
            if key == "sets" and dynamic_fields:
                continue
            if key == "need" and "review" in doc:
                continue
            emit(
                MessageId.QUESTION_LOGIC_MODIFIER,
                key,
                modifier=key,
                advice=_MODIFIER_ADVICE[key],
            )
        if (
            "validation code" not in narrow
            and isinstance(doc.get("validation code"), str)
            and doc["validation code"].strip()
        ):
            emit(
                MessageId.COMPLEX_VALIDATION_CODE,
                "validation code",
                advice="Check whether field options can handle this check. Keep question-level validation when it compares answers or prepares an object for the submitted values. Review code here that sets unrelated variables or sends data elsewhere.",
            )
    for parsed, name, expression, uses in intermediate_candidates(docs):
        findings.append(
            make_finding(
                MessageId.INTERMEDIATE_VARIABLE,
                file_name=input_file,
                line_number=parsed.line_for_key("code"),
                name=name,
                expression=expression,
                uses=uses,
                usage="once" if uses == 1 else "twice",
            )
        )
    return findings
