"""Advisory complexity checks; these do not establish runtime correctness."""

import ast
import re
from typing import Any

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


def find_complexity_findings(
    docs: list[ParsedInterviewDocument], *, input_file: str, enabled: bool
) -> list[Finding]:
    findings: list[Finding] = []
    single_instances = _single_instances(docs) if enabled else {}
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
            def bindings(node: ast.AST) -> set[str]:
                if isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                ):
                    return {node.name}
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    return {node.id}
                if isinstance(
                    node,
                    (
                        ast.Lambda,
                        ast.ListComp,
                        ast.SetComp,
                        ast.DictComp,
                        ast.GeneratorExp,
                    ),
                ):
                    return set()
                return set().union(
                    *(bindings(child) for child in ast.iter_child_nodes(node))
                )

            for name in sorted(bindings(tree) & _HELPERS):
                emit(MessageId.SHADOWED_COMMON_HELPER, key, name=name)

        if not enabled:
            continue
        generic = doc.get("generic object")
        if isinstance(generic, str) and generic in single_instances:
            # x[i] handles repeated objects rather than a single concrete target.
            if not re.search(r"\bx(?:\s*\.\s*\w+)*\s*\[", parsed.source_code):
                emit(
                    MessageId.SINGLE_USE_GENERIC_OBJECT,
                    "generic object",
                    class_name=generic,
                    instance=single_instances[generic],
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
            if key not in doc or doc[key] is False:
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
            isinstance(doc.get("validation code"), str)
            and doc["validation code"].strip()
        ):
            emit(MessageId.COMPLEX_VALIDATION_CODE, "validation code")
    return findings
