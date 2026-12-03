# Each doc, apply this to each block
import ast
import argparse
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
from pyexpat import features
import re
import sys

from typing import Any, Callable, Iterator, Optional
from dayamlchecker.task_guards import declared_daweb_names, find_unguarded_calls
from dayamlchecker.accessibility import (
    AccessibilityLintOptions,
    find_accessibility_findings,
    find_display_template_subject_findings,
)
from dayamlchecker.messages import (
    Finding,
    FindingClass,
    MessageId,
    Severity,
    draft,
    make_finding,
)
from dayamlchecker.style import (
    ParsedInterviewDocument,
    StyleLintOptions,
    find_style_findings,
    attach_repair_context,
)

from dayamlchecker.spelling import (
    SpellcheckOptions,
    find_spelling_findings,
    options_from_cli,
)
from mako import codegen as mako_codegen  # type: ignore[import-untyped]
from mako.lexer import Lexer as MakoLexer  # type: ignore[import-untyped]
from mako.template import Template as MakoTemplate  # type: ignore[import-untyped]
from mako.exceptions import (  # type: ignore[import-untyped]
    SyntaxException,
    CompileException,
    MakoException,
)
import esprima  # type: ignore[import-untyped]
from dayamlchecker._jinja import is_unknown_jinja_value, uses_jinja
from ruamel.yaml import YAML
from ruamel.yaml.scalarstring import LiteralScalarString
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import MarkedYAMLError
from dayamlchecker.check_questions_urls import (
    infer_package_dirs,
    infer_root as infer_url_check_root,
    parse_ignore_urls,
    print_url_check_report,
    run_url_check,
)
from dayamlchecker.docx_accessibility import (
    DocxAccessibilityOptions,
    check_docx_accessibility,
    check_docx_review_markup,
    collect_docx_files,
)

# TODO(brycew):
# * DA is fine with mixed case it looks like (i.e. Subquestion, vs subquestion)
# * what is "order"
# * can template and terms show up in same place?
# * can features and question show up in same place?
# * is "gathered" a valid attr?
# * handle "response"
# * labels above fields?


__all__ = [
    "find_errors_from_string",
    "find_errors",
    "_collect_yaml_files",
    "_collect_test_python_modules",
]

DEFAULT_LINT_MODE = "default"
ACCESSIBILITY_LINT_MODE = "accessibility"
_SUPPRESSION_RE = re.compile(
    r"#\s*no-dayc(?P<scope>-block)?\s*:\s*(?P<codes>[^#]+)",
    re.IGNORECASE,
)
_SUPPRESS_ALL_CODES = frozenset({"*", "ALL"})


def _parse_suppression_codes(raw_codes: str) -> frozenset[str]:
    return frozenset(
        code.strip().upper() for code in re.split(r"[\s,]+", raw_codes) if code.strip()
    )


def _finding_matches_suppression(finding: Finding, codes: frozenset[str]) -> bool:
    if not codes:
        return False
    if codes & _SUPPRESS_ALL_CODES:
        return True
    return (
        finding.code.upper() in codes
        or (finding.message_id == MessageId.STYLE_CONTRACTION and "WS727" in codes)
        or str(finding.message_id).upper() in codes
        or str(finding.finding_class).upper() in codes
    )


def _document_line_ranges(full_content: str) -> list[tuple[int, int]]:
    lines = full_content.splitlines()
    ranges: list[tuple[int, int]] = []
    start_line = 1

    for line_number, line in enumerate(lines, start=1):
        if document_match.match(line):
            if start_line <= line_number - 1:
                ranges.append((start_line, line_number - 1))
            start_line = line_number + 1

    if start_line <= len(lines):
        ranges.append((start_line, len(lines)))

    return ranges


def _parse_dayc_suppressions(
    full_content: str,
) -> tuple[dict[int, frozenset[str]], list[tuple[int, int, frozenset[str]]]]:
    inline_by_line: dict[int, frozenset[str]] = {}
    block_directives: list[tuple[int, frozenset[str]]] = []

    for line_number, line in enumerate(full_content.splitlines(), start=1):
        match = _SUPPRESSION_RE.search(line)
        if not match:
            continue

        codes = _parse_suppression_codes(match.group("codes"))
        if not codes:
            continue

        if match.group("scope"):
            block_directives.append((line_number, codes))
        else:
            inline_by_line[line_number] = (
                inline_by_line.get(line_number, frozenset()) | codes
            )

    block_ranges: list[tuple[int, int, frozenset[str]]] = []
    document_ranges = _document_line_ranges(full_content)

    for directive_line, codes in block_directives:
        for start_line, end_line in document_ranges:
            if start_line <= directive_line <= end_line:
                block_ranges.append((start_line, end_line, codes))
                break

    return inline_by_line, block_ranges


def _finding_is_suppressed(
    finding: Finding,
    suppressions: tuple[
        dict[int, frozenset[str]], list[tuple[int, int, frozenset[str]]]
    ],
) -> bool:
    inline_by_line, block_ranges = suppressions

    if finding.line_number is None:
        return any(
            _finding_matches_suppression(finding, codes) for _, _, codes in block_ranges
        )

    inline_codes = inline_by_line.get(finding.line_number)
    if inline_codes and _finding_matches_suppression(finding, inline_codes):
        return True

    return any(
        start_line <= finding.line_number <= end_line
        and _finding_matches_suppression(finding, codes)
        for start_line, end_line, codes in block_ranges
    )


def _apply_dayc_suppressions(
    findings: list[Finding], full_content: str
) -> list[Finding]:
    suppressions = _parse_dayc_suppressions(full_content)
    return [
        finding
        for finding in findings
        if not _finding_is_suppressed(finding, suppressions)
    ]


def _apply_dayc_suppressions_from_files(findings: list[Finding]) -> list[Finding]:
    suppressions_by_file: dict[
        str,
        tuple[
            dict[int, frozenset[str]],
            list[tuple[int, int, frozenset[str]]],
        ]
        | None,
    ] = {}
    filtered: list[Finding] = []

    for finding in findings:
        file_name = finding.file_name
        # A rendered-Jinja finding names a real file, but its line numbers are
        # generated ones: re-reading that source would match the wrong lines.
        if not file_name or file_name.startswith("<") or finding.rendered_jinja:
            filtered.append(finding)
            continue

        if file_name not in suppressions_by_file:
            try:
                suppressions_by_file[file_name] = _parse_dayc_suppressions(
                    Path(file_name).read_text(encoding="utf-8")
                )
            except (OSError, UnicodeDecodeError):
                suppressions_by_file[file_name] = None

        suppressions = suppressions_by_file[file_name]
        if suppressions is not None and _finding_is_suppressed(finding, suppressions):
            continue

        filtered.append(finding)

    return filtered


@dataclass(frozen=True)
class RuntimeOptions:
    accessibility_error_on_widgets: frozenset[str] = field(default_factory=frozenset)
    style_enabled: bool = False
    style_include_llm: bool = False
    style_vocabulary_only: bool = False
    style_require_custom_theme: bool = False
    style_review_level: str = "precision"
    style_openai_base_url: str | None = None
    style_openai_api_key: str | None = None
    style_openai_model: str | None = None
    docx_accessibility_severity: Severity = Severity.WARNING
    # None disables spellcheck.
    spellcheck: SpellcheckOptions | None = field(default_factory=SpellcheckOptions)

    def docx_accessibility_options(self) -> DocxAccessibilityOptions:
        return DocxAccessibilityOptions(max_severity=self.docx_accessibility_severity)

    def accessibility_options(self) -> AccessibilityLintOptions:
        return AccessibilityLintOptions(
            error_on_widgets=self.accessibility_error_on_widgets
        )

    def style_options(self) -> StyleLintOptions:
        return StyleLintOptions(
            enabled=self.style_enabled
            or self.style_include_llm
            or self.style_require_custom_theme,
            include_llm=self.style_include_llm,
            vocabulary_only=self.style_vocabulary_only,
            require_custom_theme=self.style_require_custom_theme,
            review_level=self.style_review_level,
            openai_base_url=self.style_openai_base_url,
            openai_api_key=self.style_openai_api_key,
            openai_model=self.style_openai_model,
        )


# Global identifiers for _extract_conditional_fields_from_doc below. Should cover all show/hide style modifiers
_IDENTIFIER_RE = re.compile(r"[A-Za-z_]\w*")
_SIMPLE_IDENTIFIER_RE = re.compile(r"^[A-Za-z_]\w*$")
_JS_VAL_RE = re.compile(
    r"""val\s*\(\s*["']([^"']+)["']\s*\)"""
)  # matches val("fieldName") or val('fieldName') and captures fieldName
_SHOW_STYLE_MODIFIERS = {
    "show if",
    "enable if",
    "js show if",
    "js enable if",
}
_HIDE_STYLE_MODIFIERS = {
    "hide if",
    "disable if",
    "js hide if",
    "js disable if",
}
_CONDITIONAL_MODIFIERS = _SHOW_STYLE_MODIFIERS | _HIDE_STYLE_MODIFIERS
_QUESTION_INPUT_KEYS = frozenset(
    {
        "fields",
        "field",
        "signature",
        "yesno",
        "noyes",
        "yesnomaybe",
        "noyesmaybe",
    }
)
_VARIABLE_TARGET_KEYS = frozenset(
    {
        "continue button field",
        "def",
        "event",
        "field",
        "generic object",
        "noyes",
        "noyesmaybe",
        "sets",
        "signature",
        "variable name",
        "yesno",
        "yesnomaybe",
    }
)

# Ensure that if there's a space in the str, it's between quotes.
space_in_str = re.compile("^[^ ]*['\"].* .*['\"][^ ]*$")
_MALFORMED_MARKDOWN_LINK_RE = re.compile(
    r"""
    \[[^\]\n]+\]\s+\(\s*https?://[^)\s]+\s*\)
    |
    \([^)\n]+\)\s*\[\s*https?://[^\]\s]+\s*\]
    |
    \[+[^\]\n]+\]\]\([^)\n]*\)
    |
    \[+[^\]\n]+\]\s+\([^)\n]*\)
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _malformed_markdown_link_errors(value: Any) -> list[Any]:
    if not isinstance(value, str):
        return []
    return [
        draft(
            MessageId.MAKO_MALFORMED_MARKDOWN_LINK,
            line_number=value.count("\n", 0, match.start()) + 1,
            snippet=match.group(0),
        )
        for match in _MALFORMED_MARKDOWN_LINK_RE.finditer(value)
    ]


class YAMLStr:
    """Should be a direct YAML string, not a list or dict"""

    def __init__(self, x):
        self.errors = []
        if not isinstance(x, str):
            self.errors = [draft(MessageId.YAML_STRING_REQUIRED, value_repr=repr(x))]


class MakoText:
    """A string that will be run through a Mako template from DA. Needs to have valid Mako template"""

    def __init__(self, x):
        self.errors = _malformed_markdown_link_errors(x)
        if not isinstance(x, str):
            # A null or structured value holds no Mako to compile, and
            # MakoTemplate raises RuntimeException rather than reporting it.
            # `question:` with no text reaches here, as does any key whose
            # value a Jinja server variable rendered away.
            return
        try:
            self.template = MakoTemplate(
                x, strict_undefined=True, input_encoding="utf-8"
            )
        except SyntaxException as ex:
            self.errors.append(
                draft(
                    MessageId.MAKO_SYNTAX_ERROR,
                    line_number=ex.lineno or 1,
                    error=str(ex),
                )
            )
        except CompileException as ex:
            self.errors.append(
                draft(
                    MessageId.MAKO_COMPILE_ERROR,
                    line_number=ex.lineno or 1,
                    error=str(ex),
                )
            )


class MakoMarkdownText(MakoText):
    """A string that will be run through a Mako template from DA, then through a markdown formatter. Needs to have valid Mako template"""

    def __init__(self, x):
        super().__init__(x)


class PythonText:
    """A full multiline python script. Should have valid python syntax. i.e. a code block

    This validator parses the Python using the stdlib ast module and reports
    SyntaxError with the line number from the parsed code so the caller can
    translate it into the YAML file line number.
    """

    def __init__(self, x):
        self.errors = []
        if not isinstance(x, str):
            self.errors = [
                draft(MessageId.PYTHON_CODE_TYPE, value_type=type(x).__name__)
            ]
            return
        try:
            tree = ast.parse(x)
        except SyntaxError as ex:
            # ex.lineno gives line number within the code block
            lineno = ex.lineno or 1
            msg = ex.msg or str(ex)
            self.errors = [
                draft(MessageId.PYTHON_SYNTAX_ERROR, line_number=lineno, error=msg)
            ]
            return

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.errors.append(
                    draft(
                        MessageId.PYTHON_CODE_FUNCTION_DEF,
                        line_number=getattr(node, "lineno", 1) or 1,
                        function_name=node.name,
                    )
                )
                break


class ValidationCode(PythonText):
    """Validator for question-level `validation code`.

    In addition to Python syntax checking (inherited from PythonText), this
    emits a *warning* if the code does not call `validation_error(...)`,
    because validation code should normally call that function to explain
    validation failures to the user.
    """

    def __init__(self, x):
        super().__init__(x)
        # If there are already syntax errors, skip the usage check
        if self.errors:
            return
        try:
            tree = ast.parse(x)
        except SyntaxError:
            return
        # Walk AST and search for a call to validation_error(...)
        calls_validation_error = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id == "validation_error":
                    calls_validation_error = True
                    break
        if not calls_validation_error:
            # Suppress warning for transformation-only code blocks.
            # This includes assignments (even behind conditionals) and common
            # mutation helpers like define(...), which are intentionally used to
            # normalize output in many interviews.
            has_assignment = any(
                isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign))
                for n in ast.walk(tree)
            )
            has_define_call = any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id == "define"
                for n in ast.walk(tree)
            )
            has_expr_call = any(
                isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)
                for n in ast.walk(tree)
            )
            has_raise_or_assert = any(
                isinstance(n, (ast.Raise, ast.Assert)) for n in ast.walk(tree)
            )
            if (
                has_assignment or has_define_call or has_expr_call
            ) and not has_raise_or_assert:
                return

            # Otherwise, emit a warning suggesting use of validation_error().
            # Use line number 1 because we don't have a more specific mapping here
            self.errors.append(
                draft(MessageId.VALIDATION_CODE_MISSING_VALIDATION_ERROR)
            )


class PythonBool:
    """Some text that needs to explicitly be a python bool, i.e. True, False, bool(1), but not 1"""

    def __init__(self, x):
        self.errors = []
        if isinstance(x, bool):
            return
        # number like 10 or 0 - not valid, even though Python treats them as truthy/falsy
        if isinstance(x, (int, float)):
            self.errors = [draft(MessageId.PYTHON_BOOL_NUMBER, value=x)]
            return
        # must be a string at this point
        if not isinstance(x, str):
            self.errors = [
                draft(MessageId.PYTHON_BOOL_TYPE, value_type=type(x).__name__)
            ]
            return
        # try parsing it as a Python expression - covers things like "user_age > 18"
        try:
            ast.parse(x)
        except SyntaxError as ex:
            msg = ex.msg or str(ex)
            self.errors = [draft(MessageId.PYTHON_BOOL_SYNTAX, value=x, error=msg)]


class JavascriptText:
    """Stuff that is considered Javascript, i.e. js show if"""

    def __init__(self, x):
        self.errors = []
        pass


class JSShowIf:
    """Validator for js show if/hide if/enable if/disable if field modifiers, checking:
    1) Valid JavaScript syntax (accounting for Mako expressions)
    2) Presence of at least one val() call
    3) That val() calls use quoted string literals for variable names
    """

    def __init__(self, x, modifier_key="js show if", screen_variables=None):
        self.errors = []
        self.screen_variables = screen_variables or set()
        if not isinstance(x, str):
            self.errors = [
                draft(
                    MessageId.JS_MODIFIER_TYPE,
                    modifier_key=modifier_key,
                    value_type=type(x).__name__,
                )
            ]
            return

        # Now check JavaScript syntax by removing Mako expressions first
        js_to_check = x
        mako_pattern = re.compile(r"\$\{[^}]*\}", re.DOTALL)
        js_to_check = mako_pattern.sub("true", js_to_check)

        try:
            parsed = esprima.parseScript(js_to_check, tolerant=False, loc=True).toDict()
        except esprima.Error as ex:
            self.errors.append(
                draft(
                    MessageId.JS_INVALID_SYNTAX,
                    line_number=getattr(ex, "lineNumber", 1) or 1,
                    modifier_key=modifier_key,
                    error=str(ex),
                )
            )
            return

        val_calls = []
        stack = [parsed]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if node.get("type") == "CallExpression":
                    callee = node.get("callee")
                    if (
                        isinstance(callee, dict)
                        and callee.get("type") == "Identifier"
                        and callee.get("name") == "val"
                    ):
                        val_calls.append(node)
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
            elif isinstance(node, list):
                stack.extend(node)

        if not val_calls:
            self.errors.append(
                draft(MessageId.JS_MISSING_VAL_CALL, modifier_key=modifier_key)
            )

        for call in val_calls:
            args = call.get("arguments") or []
            valid_arg = (
                len(args) == 1
                and isinstance(args[0], dict)
                and args[0].get("type") == "Literal"
                and isinstance(args[0].get("value"), str)
            )
            if valid_arg:
                var_name = args[0].get("value")
                if self.screen_variables and not self._references_screen_variable(
                    var_name
                ):
                    self.errors.append(
                        draft(
                            MessageId.JS_UNKNOWN_SCREEN_FIELD,
                            line_number=(
                                call.get("loc", {}).get("start", {}).get("line", 1) or 1
                            ),
                            modifier_key=modifier_key,
                            var_name=var_name,
                        )
                    )
                continue
            bad_arg = "<missing>"
            if args:
                first_arg = args[0]
                bad_arg = (
                    first_arg.get("raw")
                    or first_arg.get("name")
                    or first_arg.get("type", "<unknown>")
                )
            self.errors.append(
                draft(
                    MessageId.JS_VAL_ARG_NOT_QUOTED,
                    line_number=(
                        call.get("loc", {}).get("start", {}).get("line", 1) or 1
                    ),
                    bad_arg=bad_arg,
                )
            )

    def _references_screen_variable(self, var_expr):
        if not isinstance(var_expr, str):
            return False
        for candidate in self._variable_candidates(var_expr):
            if candidate in self.screen_variables:
                return True
        return False

    def _variable_candidates(self, var_expr):
        expr = var_expr.strip()
        candidates = {expr}
        if "." in expr:
            parts = expr.split(".")
            for i in range(len(parts), 0, -1):
                candidates.add(".".join(parts[:i]))
        expanded = set()
        for candidate in candidates:
            candidate = candidate.strip()
            if not candidate:
                continue
            expanded.add(candidate)
            # Accept both full indexed paths and their base paths, e.g.:
            # children[i].parents["Other"] -> children[i].parents
            while candidate.endswith("]") and "[" in candidate:
                candidate = candidate[: candidate.rfind("[")].strip()
                if candidate:
                    expanded.add(candidate)
        return expanded


class DAPythonVar:
    """Things that need to be defined as a docassemble var, i.e. abc or x.y['a']"""

    def __init__(self, x):
        self.errors = []
        if not isinstance(x, str):
            self.errors = [draft(MessageId.PYTHON_VAR_TYPE, value_repr=repr(x))]
        elif " " in x and not space_in_str.search(x):
            self.errors = [draft(MessageId.PYTHON_VAR_WHITESPACE, value=x)]


class DAType:
    """Needs to be able to be a python defined types that's found at runtime in an interview, i.e. DAObject, Individual"""

    def __init__(self, x):
        self.errors = []
        pass


class ObjectsAttrType:
    def __init__(self, x):
        # The full typing desc of the var: TODO: how to use this?
        self.errors = []
        if not (isinstance(x, list) or isinstance(x, dict)):
            self.errors = [draft(MessageId.OBJECTS_BLOCK_TYPE, value_repr=repr(x))]
        elif isinstance(x, dict):
            self.errors = [draft(MessageId.OBJECTS_BLOCK_DICTIONARY)]
        # for entry in x:
        #   ...
        # if not isinstance(x, Union[list[dict[DAPythonVar, DAType]], dict[DAPythonVar, DAType]]):
        #  self.errors = [(f"Not objectAttrType isinstance! {x}", 1)]


class DAFields:
    modifier_keys = {
        "code",
        "default",
        "default value",
        "hint",
        "help",
        "label",
        "datatype",
        "choices",
        "validate",
        "validation code",
        "validation messages",
        "note",
        "html",
        "raw html",
        "heading",
        "show if",
        "hide if",
        "js show if",
        "js hide if",
        "enable if",
        "disable if",
        "js enable if",
        "js disable if",
        "__line__",
    }

    mako_keys = {"default", "hint", "label", "note"}

    js_modifier_keys = ("js show if", "js hide if", "js enable if", "js disable if")
    py_modifier_keys = ("show if", "hide if", "enable if", "disable if")
    inequality_keys = frozenset({"is not", "isnt", "is_not", "not", "!="})

    def __init__(self, x):
        self.errors = []
        self.has_dynamic_fields_code = False
        self.dynamic_field_objects: set[str] = set()
        if isinstance(x, dict):
            if "code" not in x:
                self.errors = [draft(MessageId.FIELDS_DICT_KEYS, value_repr=repr(x))]
                return
            if not isinstance(x.get("code"), str):
                self.errors = [
                    draft(
                        MessageId.FIELDS_CODE_TYPE,
                        value_type=type(x.get("code")).__name__,
                    )
                ]
            return
        if not isinstance(x, list):
            self.errors = [draft(MessageId.FIELDS_TYPE, value_repr=repr(x))]
            return
        if not x:
            self.errors = [draft(MessageId.FIELDS_EMPTY)]
            return
        if not any(self._field_item_defines_input(item) for item in x):
            self.errors = [draft(MessageId.FIELDS_NO_INPUT)]
            return
        self._validate_field_modifiers(x)

    def _field_item_defines_input(self, field_item):
        if not isinstance(field_item, dict):
            return False
        if (
            "code" in field_item
            and len(set(field_item.keys()) - {"code", "__line__"}) == 0
        ):
            # Dynamic fields code may return one or more input definitions at runtime.
            return True
        return self._extract_field_name(field_item) is not None

    def _line_for(self, field_item, code_line=1):
        field_line = 1
        if isinstance(field_item, dict):
            field_line = field_item.get("__line__", 1)
        return field_line + max(code_line - 1, 0)

    def _extract_field_name(self, field_item):
        field_key = self._extract_field_key(field_item)
        if field_key is None:
            return None
        return field_item[field_key]

    def _extract_field_key(self, field_item):
        if not isinstance(field_item, dict):
            return None
        if "field" in field_item and isinstance(field_item["field"], str):
            return "field"

        possible_keys = []
        for key, value in field_item.items():
            if key in self.modifier_keys:
                continue
            if isinstance(value, str):
                possible_keys.append(key)

        # A field's arbitrary label key is not a modifier typo. Prefer a key that
        # does not resemble a modifier when deciding which key declares the field.
        for key in possible_keys:
            if not isinstance(key, str) or _suggest_known_field_modifier(key) is None:
                return key
        return possible_keys[0] if possible_keys else None

    def _validate_python_modifier(
        self, modifier_key, modifier_value, field_item, screen_variables
    ):
        def references_screen_variable(var_expr):
            if not isinstance(var_expr, str):
                return False
            if is_unknown_jinja_value(var_expr):
                # A placeholder stands in for a value the server supplies, so
                # there is no name here to resolve against this screen.
                return True
            candidates = self._variable_candidates(var_expr)
            if any(candidate in screen_variables for candidate in candidates):
                return True
            # In generic-object screens, x.<attr> often aliases another object path
            # like children[i].<attr>. Allow suffix match only when one side is x.<...>.
            for candidate in candidates:
                if candidate.startswith("x.") and any(
                    screen_var.endswith("." + candidate.split(".", 1)[1])
                    for screen_var in screen_variables
                ):
                    return True
            for screen_var in screen_variables:
                if screen_var.startswith("x.") and any(
                    candidate.endswith("." + screen_var.split(".", 1)[1])
                    for candidate in candidates
                ):
                    return True
            return False

        def report_unknown_variable(variable, message_id, partial_message_id):
            if self._is_on_dynamic_field_object(variable):
                return
            self.errors.append(
                draft(
                    (
                        partial_message_id
                        if self.has_dynamic_fields_code
                        else message_id
                    ),
                    line_number=self._line_for(field_item),
                    modifier_key=modifier_key,
                    variable=variable,
                )
            )

        if isinstance(modifier_value, dict):
            if "variable" in modifier_value and "code" not in modifier_value:
                ref_var = modifier_value.get("variable")
                if not isinstance(ref_var, str):
                    self.errors.append(
                        draft(
                            MessageId.FIELD_MODIFIER_VARIABLE_TYPE,
                            line_number=self._line_for(field_item),
                            modifier_key=modifier_key,
                            value_type=type(ref_var).__name__,
                        )
                    )
                elif not references_screen_variable(ref_var):
                    report_unknown_variable(
                        ref_var,
                        MessageId.FIELD_MODIFIER_UNKNOWN_VARIABLE_DICT,
                        MessageId.FIELD_MODIFIER_UNKNOWN_VARIABLE_DICT_PARTIAL,
                    )
                if "is" not in modifier_value:
                    displayed_keys = [
                        str(key) for key in modifier_value if key != "__line__"
                    ]
                    comparison_key = next(
                        (
                            key
                            for key in displayed_keys
                            if key.strip().lower() in self.inequality_keys
                        ),
                        None,
                    )
                    comparison_guidance = ""
                    if comparison_key is not None and isinstance(ref_var, str):
                        comparison_guidance = (
                            f' "{comparison_key}" is not supported. To test for a '
                            f"different value, use `js {modifier_key}:` with "
                            f'`val("{ref_var}") != ...` instead.'
                        )
                    self.errors.append(
                        draft(
                            MessageId.FIELD_MODIFIER_MISSING_IS,
                            line_number=self._line_for(field_item),
                            modifier_key=modifier_key,
                            keys=", ".join(displayed_keys),
                            comparison_guidance=comparison_guidance,
                        )
                    )
            elif "code" in modifier_value:
                code_text = modifier_value.get("code")
                validator = PythonText(code_text)
                for err in validator.errors:
                    self.errors.append(
                        draft(
                            MessageId.FIELD_MODIFIER_CODE_ERROR,
                            line_number=self._line_for(
                                field_item, err.line_number or 1
                            ),
                            modifier_key=modifier_key,
                            detail=err.message.lower(),
                        )
                    )
                if (
                    modifier_key == "show if"
                    and isinstance(code_text, str)
                    and not validator.errors
                ):
                    same_screen_refs = self._find_screen_variable_references_in_code(
                        code_text, screen_variables
                    )
                    if same_screen_refs:
                        refs = ", ".join(sorted(same_screen_refs))
                        self.errors.append(
                            draft(
                                MessageId.FIELD_MODIFIER_SAME_SCREEN_CODE,
                                line_number=self._line_for(field_item),
                                modifier_key=modifier_key,
                                variables=refs,
                            )
                        )
            else:
                self.errors.append(
                    draft(
                        MessageId.FIELD_MODIFIER_DICT_KEYS,
                        line_number=self._line_for(field_item),
                        modifier_key=modifier_key,
                    )
                )
        elif isinstance(modifier_value, str) and ":" not in modifier_value:
            if not references_screen_variable(modifier_value):
                report_unknown_variable(
                    modifier_value,
                    MessageId.FIELD_MODIFIER_UNKNOWN_VARIABLE_STRING,
                    MessageId.FIELD_MODIFIER_UNKNOWN_VARIABLE_STRING_PARTIAL,
                )

    def _find_screen_variable_references_in_code(self, code_text, screen_variables):
        try:
            tree = ast.parse(code_text)
        except SyntaxError:
            return set()

        name_refs = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        matches = set()
        for screen_var in screen_variables:
            if _SIMPLE_IDENTIFIER_RE.match(screen_var) and screen_var in name_refs:
                matches.add(screen_var)
                continue
            # For dotted/indexed vars, require explicit textual reference.
            if _find_variable_reference_lines(code_text, screen_var):
                matches.add(screen_var)
        return matches

    def _is_on_dynamic_field_object(self, var_expr):
        """Whether var_expr belongs to an object whose method builds fields here.

        `- code: person.name_fields()` can add `person.person_type` to the
        screen, so a condition on that variable cannot be called undefined.
        """
        return any(
            _normalize_expr(candidate) in self.dynamic_field_objects
            for candidate in self._variable_candidates(var_expr)
        )

    def _dynamic_field_method_receivers(self, code_text):
        try:
            tree = ast.parse(code_text)
        except SyntaxError:
            return set()
        return {
            _normalize_expr(ast.unparse(node.func.value))
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }

    def _validate_field_modifiers(self, fields_list):
        dynamic_field_items = [  # Note that there can be `code` and traditional non-code mixed in the same field list
            field_item
            for field_item in fields_list
            if isinstance(field_item, dict)
            and "code" in field_item
            and len(set(field_item.keys()) - {"code", "__line__"})
            == 0  # "code" is the only key other than __line__, so this is a dynamic fields block
        ]
        self.has_dynamic_fields_code = bool(dynamic_field_items)
        for field_item in dynamic_field_items:
            if isinstance(field_item["code"], str):
                self.dynamic_field_objects |= self._dynamic_field_method_receivers(
                    field_item["code"]
                )
        screen_variables = set()
        for field_item in fields_list:
            field_var_name = self._extract_field_name(field_item)
            if field_var_name:
                screen_variables.add(field_var_name)

        for field_item in fields_list:
            if not isinstance(field_item, dict):
                continue

            field_variable_key = self._extract_field_key(field_item)

            for field_key, field_value in field_item.items():
                if (
                    field_key not in self.modifier_keys
                    and isinstance(field_value, str)
                    and not field_value.strip()
                ):
                    self.errors.append(
                        draft(
                            MessageId.FIELD_EMPTY_VARIABLE_TARGET,
                            line_number=self._line_for(field_item),
                            field_label=str(field_key),
                        )
                    )

            for field_key in field_item:
                if isinstance(field_key, str) and field_key != "__line__":
                    if field_key not in self.modifier_keys:
                        for err in _malformed_markdown_link_errors(field_key):
                            self.errors.append(
                                draft(
                                    err.message_id,
                                    line_number=self._line_for(
                                        field_item, err.line_number or 1
                                    ),
                                    **dict(err.context),
                                )
                            )
                    suggested_key = None
                    if field_key not in self.modifier_keys:
                        modifier_case_key = field_key.lower()
                        if modifier_case_key in self.modifier_keys:
                            # Preserve the existing casing check even when the key
                            # could otherwise be interpreted as a shorthand label.
                            suggested_key = modifier_case_key
                        elif field_key != field_variable_key:
                            suggested_key = _suggest_known_field_modifier(field_key)
                    if suggested_key is not None:
                        self.errors.append(
                            draft(
                                MessageId.FIELD_MODIFIER_CASE,
                                line_number=self._line_for(field_item),
                                field_key=field_key,
                                suggested_key=suggested_key,
                            )
                        )
                    if field_key in self.mako_keys:
                        the_mako = MakoText(str(field_item[field_key]))
                        for err in the_mako.errors:
                            if err.message_id == MessageId.MAKO_SYNTAX_ERROR:
                                field_message_id = (
                                    MessageId.FIELD_VALUE_MAKO_SYNTAX_ERROR
                                )
                            elif err.message_id == MessageId.MAKO_COMPILE_ERROR:
                                field_message_id = (
                                    MessageId.FIELD_VALUE_MAKO_COMPILE_ERROR
                                )
                            else:
                                field_message_id = err.message_id
                            self.errors.append(
                                draft(
                                    field_message_id,
                                    line_number=self._line_for(
                                        field_item, err.line_number or 1
                                    ),
                                    field_key=field_key,
                                    **dict(err.context),
                                )
                            )

            for js_key in self.js_modifier_keys:
                if js_key in field_item:
                    validator = JSShowIf(
                        field_item[js_key],
                        modifier_key=js_key,
                        screen_variables=screen_variables,
                    )
                    for err in validator.errors:
                        if (
                            self.has_dynamic_fields_code
                            and err.message_id == MessageId.JS_UNKNOWN_SCREEN_FIELD
                        ):
                            self.errors.append(
                                draft(
                                    MessageId.JS_UNKNOWN_SCREEN_FIELD_PARTIAL,
                                    line_number=self._line_for(
                                        field_item, err.line_number or 1
                                    ),
                                    **dict(err.context),
                                )
                            )
                            continue
                        self.errors.append(
                            draft(
                                err.message_id,
                                line_number=self._line_for(
                                    field_item, err.line_number or 1
                                ),
                                **dict(err.context),
                            )
                        )

            for py_key in self.py_modifier_keys:
                if py_key in field_item:
                    self._validate_python_modifier(
                        py_key, field_item[py_key], field_item, screen_variables
                    )

    def _variable_candidates(self, var_expr):
        expr = var_expr.strip()
        candidates = {expr}
        if "." in expr:
            parts = expr.split(".")
            for i in range(len(parts), 0, -1):
                candidates.add(".".join(parts[:i]))
        expanded = set()
        for candidate in candidates:
            candidate = candidate.strip()
            if not candidate:
                continue
            expanded.add(candidate)
            # Accept both full indexed paths and their base paths, e.g.:
            # children[i].parents["Other"] -> children[i].parents
            while candidate.endswith("]") and "[" in candidate:
                candidate = candidate[: candidate.rfind("[")].strip()
                if candidate:
                    expanded.add(candidate)
        return expanded


# type notes what the value for that dictionary key is,

# More notes:
# mandatory can only be used on:
# question, code, objects, attachment, data, data from code

# TODO(brycew): composable validators! One validator that works with just lists of single entry dicts with a str as the key, and a DAPythonVar as the value, and another that expects a code block, then an OR validator that takes both and works with either.
# Works with smaller blocks, prevents a lot of duplicate nested code
big_dict: dict[str, dict[str, Any]] = {
    "question": {
        "type": MakoMarkdownText,
    },
    "subquestion": {
        "type": MakoMarkdownText,
    },
    "mandatory": {"type": PythonBool},
    "code": {"type": PythonText},
    "objects": {
        "type": ObjectsAttrType,
    },
    "id": {
        "type": YAMLStr,
    },
    "ga id": {
        "type": YAMLStr,
    },
    "segment id": {
        "type": YAMLStr,
    },
    "features": {},
    "terms": {},
    "auto terms": {},
    "help": {},
    "fields": {"type": DAFields},
    "buttons": {},
    "field": {"type": DAPythonVar},
    "template": {},
    "content": {},
    "reconsider": {},
    "depends on": {},
    "need": {},
    "attachment": {},
    "table": {},
    "rows": {},
    "allow reordering": {},
    "columns": {},
    "delete buttons": {},
    "validation code": {
        "type": ValidationCode,
    },
    "translations": {},
    "include": {},
    "default screen parts": {},
    "metadata": {},
    "modules": {},
    "imports": {},
    "sections": {},
    "language": {},
    "interview help": {},
    "def": {
        "type": DAPythonVar,
    },
    "mako": {
        "type": MakoText,
    },
    "usedefs": {},
    "default role": {},  # use with code
    "default language": {},
    "default validation messages": {},
    "machine learning storage": {},
    "scan for variables": {},
    "if": {},
    "sets": {},
    "initial": {"type": PythonBool},
    "event": {},
    "comment": {},
    "generic object": {"type": DAPythonVar},
    "variable name": {},
    "data from code": {},
    "back button label": {},
    "continue button label": {
        "type": YAMLStr,
    },
    "decoration": {},
    "yesno": {"type": DAPythonVar},
    "noyes": {"type": DAPythonVar},
    "yesnomaybe": {"type": DAPythonVar},
    "noyesmaybe": {"type": DAPythonVar},
    "reset": {},
    "on change": {},
    "image sets": {},
    "images": {},
    "interview help": {},
    "continue button field": {
        "type": DAPythonVar,
    },
    "disable others": {},
    "order": {},
}

# need a list of blocks; certain attributes imply certain blocks, and block out other things,
# like question and code

# Not all blocks are necessary: comment can be by itself, and attachment can be with question, or alone

# ordered by priority
# TODO: brycew: consider making required_attrs
types_of_blocks: dict[str, dict[str, Any]] = {
    "include": {
        "exclusive": True,
        "allowed_attrs": ["include", "id", "comment"],
    },
    "features": {  # don't get an error, but code and question attributes aren't recognized
        "exclusive": True,
        "allowed_attrs": [
            "features",
        ],
    },
    "objects": {
        "exclusive": True,
        "allowed_attrs": [
            "objects",
        ],
    },
    "objects from file": {
        "exclusive": True,
        "allowed_attrs": [
            "objects from file",
            "use objects",
        ],
    },
    "sections": {
        "exclusive": True,
        "allowed_attrs": [
            "sections",
        ],
    },
    "imports": {
        "exclusive": True,
        "allowed_attrs": [
            "imports",
        ],
    },
    "order": {
        "exclusive": True,
        "allowed_attrs": ["order"],
    },
    "attachment": {
        "exclusive": True,
        "partners": ["question"],
    },
    "attachments": {
        "exclusive": True,
        "partners": ["question"],
    },
    "template": {
        "exclusive": True,
        "allowed_attrs": [
            "template",
            "content",
            "language",
            "subject",
            "generic object",
            "content file",
            "reconsider",
        ],
        "partners": ["terms"],
    },
    "table": {
        "exclusive": True,
        "allowed_attrs": {
            "sort key",
            "filter",
        },
    },  # maybe?
    "translations": {},
    "modules": {},
    "mako": {},  # includes def
    "auto terms": {"exclusive": True, "partners": ["question"]},
    "terms": {"exclusive": True, "partners": ["question", "template"]},
    "variable name": {"exclusive:": True, "allowed_attrs": {"gathered", "data"}},
    "default language": {},
    "default validation messages": {},
    "reset": {},
    "on change": {},
    "images": {},
    "image sets": {},
    "default screen parts": {
        "allowed_attrs": [
            "default screen parts",
        ],
    },
    "metadata": {},
    "question": {
        "exclusive": True,
        "partners": ["auto terms", "terms", "attachment", "attachments"],
    },
    "response": {
        "exclusive": True,
        "allowed_attrs": [
            "event",
            "mandatory",
        ],
    },
    "code": {},
    "comment": {"exclusive": False},
    "interview help": {
        "exclusive": True,
    },
    "machine learning storage": {},
}

#######
# These things are from DA's source code. Since this should be lightweight,
# I don't want to directly include things from DA. We'll see if that works.
#
# Last updated: 1.7.7, 484736005270dd6107
#######

# From parse.py:89-91
document_match = re.compile(r"^--- *$", flags=re.MULTILINE)
remove_trailing_dots = re.compile(r"[\n\r]+\.\.\.$")
fix_tabs = re.compile(r"\t")

# All of the known dictionary keys: from docassemble/base/parse.py:2186, in Question.__init__
all_dict_keys = (
    "features",
    "scan for variables",
    "only sets",
    "question",
    "code",
    "event",
    "translations",
    "default language",
    "on change",
    "sections",
    "progressive",
    "auto open",
    "section",
    "machine learning storage",
    "language",
    "prevent going back",
    "back button",
    "usedefs",
    "continue button label",
    "continue button color",
    "resume button label",
    "resume button color",
    "back button label",
    "corner back button label",
    "skip undefined",
    "list collect",
    "mandatory",
    "attachment options",
    "script",
    "css",
    "initial",
    "default role",
    "command",
    "objects from file",
    "use objects",
    "data",
    "variable name",
    "data from code",
    "objects",
    "id",
    "ga id",
    "segment id",
    "segment",
    "supersedes",
    "order",
    "image sets",
    "images",
    "def",
    "mako",
    "interview help",
    "default screen parts",
    "default validation messages",
    "generic object",
    "generic list object",
    "comment",
    "metadata",
    "modules",
    "reset",
    "imports",
    "terms",
    "auto terms",
    "role",
    "include",
    "action buttons",
    "if",
    "validation code",
    "require",
    "orelse",
    "attachment",
    "attachments",
    "attachment code",
    "attachments code",
    "allow emailing",
    "allow downloading",
    "email subject",
    "email body",
    "email template",
    "email address default",
    "progress",
    "zip filename",
    "action",
    "backgroundresponse",
    "response",
    "binaryresponse",
    "all_variables",
    "response filename",
    "content type",
    "redirect url",
    "null response",
    "sleep",
    "include_internal",
    "css class",
    "table css class",
    "response code",
    "subquestion",
    "reload",
    "help",
    "audio",
    "video",
    "decoration",
    "signature",
    "under",
    "pre",
    "post",
    "right",
    "check in",
    "yesno",
    "noyes",
    "yesnomaybe",
    "noyesmaybe",
    "sets",
    "event",
    "choices",
    "buttons",
    "dropdown",
    "combobox",
    "field",
    "shuffle",
    "review",
    "need",
    "depends on",
    "target",
    "table",
    "rows",
    "columns",
    "require gathered",
    "allow reordering",
    "edit",
    "delete buttons",
    "confirm",
    "read only",
    "edit header",
    "confirm",
    "show if empty",
    "template",
    "content file",
    "content",
    "subject",
    "reconsider",
    "undefine",
    "continue button field",
    "fields",
    "indent",
    "url",
    "default",
    "datatype",
    "extras",
    "allowed to set",
    "show incomplete",
    "not available label",
    "required",
    "always include editable files",
    "question metadata",
    "include attachment notice",
    "include download tab",
    "describe file types",
    "manual attachment list",
    "breadcrumb",
    "tabular",
    "hide continue button",
    "disable continue button",
    "pen color",
    "gathered",
    "show if",
    "hide if",
    "js show if",
    "js hide if",
    "enable if",
    "disable if",
    "js enable if",
    "js disable if",
    "disable others",
) + (  # things that are only present in tables, features, etc., i.e. non question blocks.
    "filter",
    "sort key",
    "sort reverse",
)


def _normalize_key_for_similarity(key: str) -> str:
    """Case-fold a key and remove whitespace and punctuation."""
    return "".join(character for character in key.casefold() if character.isalnum())


_KNOWN_DICT_KEYS_BY_NORMALIZED: dict[str, set[str]] = {}
for _known_dict_key in all_dict_keys:
    _KNOWN_DICT_KEYS_BY_NORMALIZED.setdefault(
        _normalize_key_for_similarity(_known_dict_key), set()
    ).add(_known_dict_key)
_MAX_NORMALIZED_DICT_KEY_LENGTH = max(map(len, _KNOWN_DICT_KEYS_BY_NORMALIZED))

_KNOWN_FIELD_MODIFIER_KEYS_BY_NORMALIZED: dict[str, set[str]] = {}
for _field_modifier_key in DAFields.modifier_keys - {"__line__"}:
    _KNOWN_FIELD_MODIFIER_KEYS_BY_NORMALIZED.setdefault(
        _normalize_key_for_similarity(_field_modifier_key), set()
    ).add(_field_modifier_key)
_MAX_NORMALIZED_FIELD_MODIFIER_KEY_LENGTH = max(
    map(len, _KNOWN_FIELD_MODIFIER_KEYS_BY_NORMALIZED)
)


def _damerau_levenshtein_distance(left: str, right: str) -> int:
    """Return edit distance, treating an adjacent transposition as one edit."""
    previous_previous_row: list[int] | None = None
    previous_row = list(range(len(right) + 1))

    for left_index, left_character in enumerate(left, start=1):
        current_row = [left_index]
        for right_index, right_character in enumerate(right, start=1):
            current_row.append(
                min(
                    current_row[right_index - 1] + 1,
                    previous_row[right_index] + 1,
                    previous_row[right_index - 1] + (left_character != right_character),
                )
            )
            if (
                previous_previous_row is not None
                and left_index > 1
                and right_index > 1
                and left_character == right[right_index - 2]
                and left[left_index - 2] == right_character
            ):
                current_row[right_index] = min(
                    current_row[right_index],
                    previous_previous_row[right_index - 2] + 1,
                )
        previous_previous_row, previous_row = previous_row, current_row

    return previous_row[-1]


def _suggest_known_key(
    invalid_key: str,
    known_keys_by_normalized: dict[str, set[str]],
    max_known_key_length: int,
) -> str | None:
    """Return a unique, conservatively close known key."""
    normalized_key = _normalize_key_for_similarity(invalid_key)
    exact_matches = known_keys_by_normalized.get(normalized_key, set())
    if len(exact_matches) == 1:
        return next(iter(exact_matches))

    # Short keys are too easy to match accidentally. Longer keys can tolerate two
    # edits while still requiring one unique best match.
    if len(normalized_key) < 5:
        return None
    max_distance = 1 if len(normalized_key) < 9 else 2
    if len(normalized_key) > max_known_key_length + max_distance:
        return None

    best_distance = max_distance + 1
    best_matches: set[str] = set()
    for known_normalized, known_keys in known_keys_by_normalized.items():
        if abs(len(normalized_key) - len(known_normalized)) > max_distance:
            continue
        distance = _damerau_levenshtein_distance(normalized_key, known_normalized)
        if distance < best_distance:
            best_distance = distance
            best_matches = set(known_keys)
        elif distance == best_distance:
            best_matches.update(known_keys)

    if best_distance <= max_distance and len(best_matches) == 1:
        return next(iter(best_matches))
    return None


def _suggest_known_dict_key(invalid_key: str) -> str | None:
    return _suggest_known_key(
        invalid_key,
        _KNOWN_DICT_KEYS_BY_NORMALIZED,
        _MAX_NORMALIZED_DICT_KEY_LENGTH,
    )


def _suggest_known_field_modifier(invalid_key: str) -> str | None:
    return _suggest_known_key(
        invalid_key,
        _KNOWN_FIELD_MODIFIER_KEYS_BY_NORMALIZED,
        _MAX_NORMALIZED_FIELD_MODIFIER_KEY_LENGTH,
    )


def _lowercase_key_map(mapping: dict[Any, Any]) -> dict[str, str]:
    return {
        key.lower(): key
        for key in mapping.keys()
        if isinstance(key, str) and key != "__line__"
    }


def _get_case_insensitive(
    mapping: dict[Any, Any], key: str, default: Any = None
) -> Any:
    original_key = _lowercase_key_map(mapping).get(key.lower())
    if original_key is None:
        return default
    return mapping.get(original_key, default)


YAMLError = Finding


def _yaml_error_message_id(error_text: str) -> str:
    lowered = error_text.lower()
    if "duplicate key" in lowered or "found duplicate key" in lowered:
        return MessageId.YAML_DUPLICATE_KEY
    return MessageId.YAML_PARSE_ERROR


def _yaml_error_line_number(
    error: MarkedYAMLError, full_content: str, default_line_number: int
) -> int:
    lines = full_content.splitlines()
    for mark in (error.problem_mark, error.context_mark):
        if mark is None:
            continue
        if 0 <= mark.line < len(lines) and lines[mark.line].strip():
            return mark.line + 1
    for mark in (error.problem_mark, error.context_mark):
        if mark is not None:
            return mark.line + 1
    return default_line_number


def _make_yaml_parser() -> YAML:
    yaml = YAML()
    yaml.allow_duplicate_keys = False
    return yaml


def _with_line_metadata(value: Any) -> Any:
    if isinstance(value, CommentedMap):
        converted: dict[Any, Any] = {
            key: _with_line_metadata(item) for key, item in value.items()
        }
        converted["__line__"] = value.lc.line + 1
        return converted
    if isinstance(value, CommentedSeq):
        return [_with_line_metadata(item) for item in value]
    return value


def _normalize_expr(expr: str) -> str:
    normalized = re.sub(r"\s+", "", expr or "")
    return normalized.replace('"', "'")


def _contains_interview_order_marker(value: Any) -> bool:
    if isinstance(value, str):
        lowered = value.lower()
        return "interview_order" in lowered or "interview order" in lowered
    return False


def _is_interview_order_style_block(doc: dict[str, Any]) -> bool:
    mandatory = _get_case_insensitive(doc, "mandatory")
    mandatory_true = mandatory is True or (
        isinstance(mandatory, str) and mandatory.strip().lower() == "true"
    )
    if mandatory_true:
        return True
    if _contains_interview_order_marker(_get_case_insensitive(doc, "id")):
        return True
    if _contains_interview_order_marker(_get_case_insensitive(doc, "comment")):
        return True
    return False


def _extract_field_var_name(field_item: Any) -> Optional[str]:
    if not isinstance(field_item, dict):
        return None
    modifier_keys = DAFields.modifier_keys
    for key, value in field_item.items():
        if key in modifier_keys:
            continue
        if isinstance(value, str):
            return value
    return None


def _extract_names_from_python_expr(expr: str) -> set[str]:
    names: set[str] = set()
    try:
        tree = ast.parse(expr)
    except SyntaxError:
        return names
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
    return names


def _extract_controller_vars_for_field_modifier(modifier_value: Any) -> set[str]:
    if isinstance(modifier_value, str):
        return set(_IDENTIFIER_RE.findall(modifier_value))
    if isinstance(modifier_value, dict):
        vars_found: set[str] = set()
        ref_var = modifier_value.get("variable")
        if isinstance(ref_var, str):
            vars_found.update(_IDENTIFIER_RE.findall(ref_var))
        code = modifier_value.get("code")
        if isinstance(code, str):
            vars_found.update(_extract_names_from_python_expr(code))
        return vars_found
    return set()


def _extract_vars_from_js_condition(cond: str) -> set[str]:
    if not isinstance(cond, str):
        return set()
    return {m.group(1) for m in _JS_VAL_RE.finditer(cond)}


def _invert_simple_comparison(cond: str) -> Optional[str]:
    m = re.match(r"^\s*(.+?)\s*(==|!=)\s*(.+?)\s*$", cond or "")
    if not m:
        return None
    left, op, right = m.groups()
    inv_op = "!=" if op == "==" else "=="
    return f"{left.strip()} {inv_op} {right.strip()}"


def _guard_candidates_for_modifier(modifier_key: str, modifier_value: Any) -> list[str]:
    is_hide = modifier_key in _HIDE_STYLE_MODIFIERS
    is_js = modifier_key.startswith("js ")
    guards: list[str] = []

    if is_js and isinstance(modifier_value, str):
        vars_found = sorted(_extract_vars_from_js_condition(modifier_value))
        for var_name in vars_found:
            if is_hide:
                guards.append(f"not ({var_name})")
                guards.append(f"not {var_name}")
            else:
                guards.append(var_name)
        # Keep raw condition as a fallback for textual matching
        guards.append(modifier_value.strip())
        return [guard for guard in guards if guard]

    if isinstance(modifier_value, str):
        cond = modifier_value.strip()
        if not cond:
            return guards
        if is_hide:
            guards.append(f"not ({cond})")
            guards.append(f"not {cond}")
            inverted = _invert_simple_comparison(cond)
            if inverted:
                guards.append(inverted)
        else:
            guards.append(cond)
        return guards

    if not isinstance(modifier_value, dict):
        return guards

    ref_var = modifier_value.get("variable")
    has_is = "is" in modifier_value
    is_val = modifier_value.get("is")
    code = modifier_value.get("code")

    if isinstance(ref_var, str):
        if has_is:
            if is_hide:
                guards.append(f"{ref_var} != {repr(is_val)}")
                guards.append(f"not ({ref_var} == {repr(is_val)})")
            else:
                guards.append(f"{ref_var} == {repr(is_val)}")
        else:
            if is_hide:
                guards.append(f"not ({ref_var})")
                guards.append(f"not {ref_var}")
            else:
                guards.append(ref_var)
    elif isinstance(code, str):
        if is_hide:
            guards.append(f"not ({code.strip()})")
        else:
            guards.append(code.strip())

    return [guard for guard in guards if guard]


def _extract_conditional_fields_from_doc(
    doc: dict[str, Any], line_number: int
) -> list[dict[str, Any]]:
    fields = _get_case_insensitive(doc, "fields")
    if not isinstance(fields, list):
        return []

    conditional_fields: list[dict[str, Any]] = []
    for field_item in fields:
        field_var = _extract_field_var_name(field_item)
        if not field_var or not isinstance(field_item, dict):
            continue

        for modifier_key in _CONDITIONAL_MODIFIERS:
            if modifier_key not in field_item:
                continue
            modifier_value = field_item[modifier_key]
            guards = _guard_candidates_for_modifier(modifier_key, modifier_value)
            if not guards:
                continue
            conditional_fields.append(
                {
                    "field_var": field_var,
                    "guards": guards,
                    "line_number": line_number + field_item.get("__line__", 1),
                }
            )
    return conditional_fields


def _find_variable_reference_lines(code: str, variable_expr: str) -> list[int]:
    lines = code.splitlines()
    if _SIMPLE_IDENTIFIER_RE.match(variable_expr):
        pattern = re.compile(rf"\b{re.escape(variable_expr)}\b")
    else:
        # Avoid prefix false positives like matching "foo.bar" inside "foo.bar2".
        pattern = re.compile(rf"{re.escape(variable_expr)}(?!\w)")
    return [i + 1 for i, line in enumerate(lines) if pattern.search(line)]


def _python_reference_lines(code: str) -> dict[str, list[int]]:
    """Index real Python variable reads, excluding comments and literal text."""
    references: dict[str, list[int]] = {}
    try:
        tree = ast.parse(code)
    except SyntaxError:
        # Invalid Python is reported separately; do not interpret it as code.
        return references
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)) and isinstance(
            node.ctx, ast.Load
        ):
            references.setdefault(ast.unparse(node), []).append(node.lineno)
        elif isinstance(node, ast.AugAssign):
            # Augmented assignment reads its target before writing it, although
            # Python marks that target with Store context.
            references.setdefault(ast.unparse(node.target), []).append(
                node.target.lineno
            )
    return references


def _statement_span(stmts: list[ast.stmt]) -> Optional[tuple[int, int]]:
    if not stmts:
        return None
    starts = [getattr(stmt, "lineno", None) for stmt in stmts]
    ends = [
        getattr(stmt, "end_lineno", getattr(stmt, "lineno", None)) for stmt in stmts
    ]
    valid_starts = [x for x in starts if isinstance(x, int)]
    valid_ends = [x for x in ends if isinstance(x, int)]
    if not valid_starts or not valid_ends:
        return None
    return (min(valid_starts), max(valid_ends))


def _extract_branch_guards_by_line(code: str) -> dict[int, list[str]]:
    guards_by_line: dict[int, list[str]] = {}
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return guards_by_line

    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        cond = ast.get_source_segment(code, node.test)
        if not cond:
            try:
                cond = ast.unparse(node.test)
            except Exception:
                cond = ""
        if not cond:
            continue

        # The condition line itself is a guard context for references inside
        # the test expression (e.g., if showifdef("x") and x: ...).
        if isinstance(getattr(node, "lineno", None), int):
            guards_by_line.setdefault(node.lineno, []).append(cond)

        body_span = _statement_span(node.body)
        if body_span:
            for line in range(body_span[0], body_span[1] + 1):
                guards_by_line.setdefault(line, []).append(cond)

        orelse_span = _statement_span(node.orelse)
        if orelse_span:
            negated = f"not ({cond})"
            for line in range(orelse_span[0], orelse_span[1] + 1):
                guards_by_line.setdefault(line, []).append(negated)

    return guards_by_line


def _has_showifdef_guard(active_guards: list[str], field_var: str) -> bool:
    quoted_var = re.escape(field_var)
    showifdef_pattern = re.compile(rf"showifdef\s*\(\s*['\"]{quoted_var}['\"]\s*\)")
    return any(showifdef_pattern.search(guard or "") for guard in active_guards)


def _has_matching_guard(active_guards: list[str], expected_guards: list[str]) -> bool:
    expected_norm = [_normalize_expr(guard) for guard in expected_guards if guard]
    if not expected_norm:
        return True
    for guard in active_guards:
        guard_norm = _normalize_expr(guard)
        if any(expected in guard_norm for expected in expected_norm):
            return True
    return False


def _extract_mako_guards_by_line(content: str) -> dict[int, list[str]]:
    """Extract Mako % if conditions active at each line of a content string"""
    guards_by_line: dict[int, list[str]] = {}
    guard_stack: list[str] = []

    for i, line in enumerate(content.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("% if ") or stripped.startswith("%if "):
            cond = re.sub(r"^%\s*if\s+", "", stripped).rstrip(":")
            guard_stack.append(cond)
        elif stripped.startswith("% elif ") or stripped.startswith("%elif "):
            if guard_stack:
                guard_stack.pop()
            cond = re.sub(r"^%\s*elif\s+", "", stripped).rstrip(":")
            guard_stack.append(cond)
        elif stripped in ("% endif", "%endif", "% endfor", "%endfor"):
            if guard_stack:
                guard_stack.pop()

        if guard_stack:
            guards_by_line[i] = list(guard_stack)

    return guards_by_line


def _find_unmatched_attachment_content_references(
    doc: dict[str, Any], conditional_fields: list[dict[str, Any]]
) -> list[tuple[str, int]]:
    """Check attachment/attachments content blocks for unconditional references to variables that are only conditionally asked"""
    if not conditional_fields:
        return []

    content_blocks: list[str] = []

    attachment = _get_case_insensitive(doc, "attachment")
    attachments = _get_case_insensitive(doc, "attachments")

    if isinstance(attachment, dict):
        skip = attachment.get("skip undefined")
        if not (skip is True or (isinstance(skip, str) and skip.lower() == "true")):
            content = attachment.get("content")
            if isinstance(content, str):
                content_blocks.append(content)
    elif isinstance(attachment, list):
        for item in attachment:
            if isinstance(item, dict):
                skip = item.get("skip undefined")
                if not (
                    skip is True or (isinstance(skip, str) and skip.lower() == "true")
                ):
                    content = item.get("content")
                    if isinstance(content, str):
                        content_blocks.append(content)

    if isinstance(attachments, list):
        for item in attachments:
            if isinstance(item, dict):
                skip = item.get("skip undefined")
                if not (
                    skip is True or (isinstance(skip, str) and skip.lower() == "true")
                ):
                    content = item.get("content")
                    if isinstance(content, str):
                        content_blocks.append(content)

    if not content_blocks:
        return []

    unmatched: list[tuple[str, int]] = []
    for content in content_blocks:
        mako_guards_by_line = _extract_mako_guards_by_line(content)
        for conditional in conditional_fields:
            field_var = conditional["field_var"]
            expected_guards = conditional["guards"]
            ref_lines = _find_variable_reference_lines(content, field_var)
            for ref_line in ref_lines:
                active_guards = mako_guards_by_line.get(ref_line, [])
                if _has_matching_guard(active_guards, expected_guards):
                    continue
                unmatched.append((field_var, ref_line))

    return unmatched


# Attachment properties docassemble builds TextObjects from. The others hold file
# references, Python, or plain options. See process_attachment in docassemble's parse.py.
_ATTACHMENT_MAKO_KEYS = frozenset(
    {
        "checkbox export value",
        "content",
        "decimal places",
        "description",
        "fields",
        "filename",
        "hyperlink style",
        "metadata",
        "name",
        "owner password",
        "password",
        "rendering font",
        "template password",
    }
)
# docassemble's match_mako: other text is never compiled, so a PDF field value of
# "% of income" is plain text even though Mako would reject it as a control line.
_DOCASSEMBLE_MAKO_RE = re.compile(r"<%|\${|% if|% for|% while|##")


def _compile_mako_without_running(text: str) -> None:
    """Compile Mako as Template() does, without Template()'s exec of the module.

    That exec would run any `<%! %>` block in the interview being checked.
    """
    node = MakoLexer(text, input_encoding="utf-8").parse()
    source = mako_codegen.compile(
        node,
        "attachment",
        default_filters=["str"],
        strict_undefined=True,
        reserved_names=mako_codegen.RESERVED_NAMES,
    )
    compile(source, "<attachment mako>", "exec")


def _attachment_mako_failure(
    text: str,
) -> Optional[tuple[MessageId, Optional[int], str]]:
    """Return (message, line in text if known, diagnostic), or None if text compiles."""
    try:
        _compile_mako_without_running(text)
    except SyntaxException as ex:
        return MessageId.ATTACHMENT_MAKO_SYNTAX_ERROR, ex.lineno or 1, str(ex)
    except CompileException as ex:
        return MessageId.ATTACHMENT_MAKO_COMPILE_ERROR, ex.lineno or 1, str(ex)
    except MakoException as ex:
        return MessageId.ATTACHMENT_MAKO_UNLOCATED_ERROR, None, str(ex)
    except SyntaxError as ex:
        # Rejected in Mako's generated module, so ex.lineno is not a line of text.
        return MessageId.ATTACHMENT_MAKO_UNLOCATED_ERROR, None, str(ex.msg)
    return None


def _iter_text_values(
    value: Any, path: tuple[Any, ...]
) -> Iterator[tuple[tuple[Any, ...], str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            if key != "__line__":
                yield from _iter_text_values(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _iter_text_values(item, (*path, index))


def _iter_attachment_mako_text(
    doc: dict[str, Any],
) -> Iterator[tuple[tuple[Any, ...], str]]:
    for block_key in ("attachment", "attachments"):
        original_key = _lowercase_key_map(doc).get(block_key)
        if original_key is None:
            continue
        block = doc[original_key]
        attachments: list[tuple[tuple[Any, ...], Any]] = [((original_key,), block)]
        if isinstance(block, list):
            attachments = [
                ((original_key, index), item) for index, item in enumerate(block)
            ]
        for path, attachment in attachments:
            if not isinstance(attachment, dict):
                continue
            for key, value in attachment.items():
                if isinstance(key, str) and key.lower() in _ATTACHMENT_MAKO_KEYS:
                    yield from _iter_text_values(value, (*path, key))


def _yaml_path_label(root: Any, path: tuple[Any, ...]) -> str:
    label = str(path[0])
    node = root[path[0]]
    for part in path[1:]:
        # Mappings can have integer keys, so only the container identifies an index.
        label += f"[{part}]" if isinstance(node, list) else f".{part}"
        node = node[part]
    return label


def _yaml_path_line(root: Any, path: tuple[Any, ...], text_line: Optional[int]) -> int:
    """Return the 0-based line of a text line in the value at path.

    Without a text line, this is the line that starts the value.
    """
    parent = root
    for part in path[:-1]:
        parent = parent[part]
    last = path[-1]
    try:
        if isinstance(parent, CommentedSeq):
            value_line = parent.lc.item(last)[0]
        else:
            value_line = parent.lc.value(last)[0]
    except (KeyError, TypeError):
        # A key inherited through `<<:` has no position of its own.
        return parent.lc.line
    if text_line is not None and isinstance(parent[last], LiteralScalarString):
        return value_line + text_line
    return value_line


def _find_attachment_mako_errors(
    doc: dict[str, Any], source_code: str, document_start_line: int, input_file: str
) -> list[YAMLError]:
    failures = []
    for path, text in _iter_attachment_mako_text(doc):
        if _DOCASSEMBLE_MAKO_RE.search(text):
            failure = _attachment_mako_failure(text)
            if failure is not None:
                failures.append((path, text, *failure))
    if not failures:
        return []

    # Only failures need source positions, which the parsed document no longer has.
    root = _make_yaml_parser().load(source_code)
    findings = []
    for path, text, message_id, text_line, error in failures:
        context: dict[str, Any] = {
            "location": _yaml_path_label(root, path),
            "error": error,
        }
        if text_line is not None:
            lines = text.splitlines()
            expression = lines[text_line - 1] if text_line <= len(lines) else text
            context["expression"] = _shorten(expression.strip())
        findings.append(
            make_finding(
                message_id,
                file_name=input_file,
                line_number=document_start_line
                + _yaml_path_line(root, path, text_line),
                **context,
            )
        )
    return findings


def _find_unmatched_interview_order_references(
    doc: dict[str, Any], conditional_fields: list[dict[str, Any]]
) -> list[tuple[str, int]]:
    code = _get_case_insensitive(doc, "code")
    if not isinstance(code, str):
        return []
    if not _is_interview_order_style_block(doc):
        return []

    guards_by_line = _extract_branch_guards_by_line(code)
    references = _python_reference_lines(code)
    unmatched: list[tuple[str, int]] = []
    seen_fields: set[str] = set()
    for conditional in conditional_fields:
        field_var = conditional["field_var"]
        if field_var in seen_fields:
            continue
        expected_guards = conditional["guards"]
        try:
            reference_key = ast.unparse(ast.parse(field_var, mode="eval").body)
        except SyntaxError:
            continue
        for ref_line in sorted(set(references.get(reference_key, []))):
            active_guards = guards_by_line.get(ref_line, [])
            if _has_showifdef_guard(active_guards, field_var):
                continue
            if not _has_matching_guard(active_guards, expected_guards):
                seen_fields.add(field_var)
                unmatched.append((field_var, ref_line))
                break
    return unmatched


def _max_screen_visibility_nesting_depth(doc: dict[str, Any]) -> int:
    fields = _get_case_insensitive(doc, "fields")
    if not isinstance(fields, list):
        return 0

    screen_vars = {
        field_var
        for field_var in (_extract_field_var_name(item) for item in fields)
        if field_var
    }
    if not screen_vars:
        return 0

    adjacency: dict[str, set[str]] = {var: set() for var in screen_vars}
    for field_item in fields:
        if not isinstance(field_item, dict):
            continue
        target_var = _extract_field_var_name(field_item)
        if not target_var:
            continue
        for modifier_key in ("show if", "hide if"):
            if modifier_key not in field_item:
                continue
            controllers = _extract_controller_vars_for_field_modifier(
                field_item[modifier_key]
            )
            for controller in controllers:
                if controller in screen_vars:
                    adjacency.setdefault(controller, set()).add(target_var)

    visiting: set[str] = set()
    memo: dict[str, int] = {}

    def depth(var_name: str) -> int:
        if var_name in memo:
            return memo[var_name]
        if var_name in visiting:
            return 0
        visiting.add(var_name)
        max_child = 0
        for child in adjacency.get(var_name, set()):
            max_child = max(max_child, 1 + depth(child))
        visiting.remove(var_name)
        memo[var_name] = max_child
        return max_child

    return max((depth(var) for var in adjacency.keys()), default=0)


def _apply_jinja_suppressions(
    findings: list[Finding], source: str, input_file: str | None
) -> list[Finding]:
    """Jinja diagnostics refer to template source, not generated YAML."""
    result = []
    for finding in findings:
        if finding.file_name == input_file:
            result.extend(_apply_dayc_suppressions([finding], source))
        else:
            result.extend(_apply_dayc_suppressions_from_files([finding]))
    return result


def find_errors_from_string(
    full_content: str,
    input_file: Optional[str] = None,
    lint_mode: str = DEFAULT_LINT_MODE,
    runtime_options: Optional[RuntimeOptions] = None,
) -> list[YAMLError]:
    """Preprocess opted-in Jinja templates, then run normal YAML validation."""
    return _check_with_jinja(
        full_content,
        input_file,
        lambda content: _find_errors_from_yaml(
            content, input_file, lint_mode, runtime_options
        ),
    )


def _check_with_jinja(
    full_content: str,
    input_file: Optional[str],
    check_yaml: Callable[[str], list[YAMLError]],
) -> list[YAMLError]:
    """Render opted-in Jinja templates, then run check_yaml on the YAML."""
    # Match the universal newlines that find_errors() gets from open(): a "---\r"
    # separator would otherwise not split, collapsing the file into one block.
    full_content = full_content.replace("\r\n", "\n").replace("\r", "\n")
    partial_findings: list[YAMLError] = []
    if uses_jinja(full_content):
        from dayamlchecker._jinja import render_yaml

        source_content = full_content
        try:
            full_content, missing_includes, unknown_values = render_yaml(
                full_content, input_file
            )
        except Exception as exc:
            # Rendering can also raise Python errors (e.g. division by zero).
            return _apply_jinja_suppressions(
                [
                    make_finding(
                        MessageId.JINJA_RENDER_ERROR,
                        file_name=getattr(exc, "filename", None) or input_file,
                        line_number=getattr(exc, "lineno", None),
                        error=str(exc),
                    )
                ],
                source_content,
                input_file,
            )
        partial_findings = [
            make_finding(
                MessageId.JINJA_MISSING_INCLUDE,
                file_name=missing.file_name or input_file,
                line_number=missing.line_number,
                missing=missing.description,
            )
            for missing in missing_includes
        ] + [
            make_finding(
                MessageId.JINJA_UNKNOWN_VALUE,
                file_name=unknown.file_name or input_file,
                line_number=unknown.line_number,
                name=unknown.name,
            )
            for unknown in unknown_values
        ]
        partial_findings = _apply_jinja_suppressions(
            partial_findings, source_content, input_file
        )
        # Generated lines need not correspond to template lines, so mark these
        # findings rather than renaming the file they came from: the path stays
        # usable, while suppression and annotation stay off the source lines.
        return partial_findings + [
            replace(finding, rendered_jinja=True)
            for finding in check_yaml(full_content)
        ]
    return partial_findings + check_yaml(full_content)


def _iter_yaml_documents(
    full_content: str, input_file: str
) -> Iterator[tuple[int, str, Any, Optional[YAMLError]]]:
    """Split and parse each YAML document.

    Yield (start line, normalized source, document, parse error finding).
    """
    yaml_parser = _make_yaml_parser()
    line_number = 1
    for source_code in document_match.split(full_content):
        lines_in_code = sum(l == "\n" for l in source_code)
        source_code = remove_trailing_dots.sub("", source_code)
        source_code = fix_tabs.sub("  ", source_code)
        try:
            doc = _with_line_metadata(yaml_parser.load(source_code))
        except Exception as errMess:
            error_line_number = line_number
            if isinstance(errMess, MarkedYAMLError):
                if errMess.context_mark is not None:
                    errMess.context_mark.line += line_number - 1
                if errMess.problem_mark is not None:
                    errMess.problem_mark.line += line_number - 1
                error_line_number = _yaml_error_line_number(
                    errMess, full_content, line_number
                )
            rendered_error = str(errMess)
            yield line_number, source_code, None, make_finding(
                _yaml_error_message_id(rendered_error),
                line_number=error_line_number,
                file_name=input_file,
                error=rendered_error,
            )
        else:
            yield line_number, source_code, doc, None
        line_number += lines_in_code


def parse_interview_documents(
    full_content: str, input_file: str = "<string input>"
) -> tuple[list[ParsedInterviewDocument], list[YAMLError]]:
    """Parse the YAML documents of an interview, without running any checks."""
    docs: list[ParsedInterviewDocument] = []
    errors: list[YAMLError] = []
    for line_number, source_code, doc, error in _iter_yaml_documents(
        full_content, input_file
    ):
        if error is not None:
            errors.append(error)
        elif isinstance(doc, dict):
            docs.append(
                ParsedInterviewDocument(
                    doc=doc,
                    source_code=source_code,
                    document_start_line=line_number,
                    index=len(docs),
                )
            )
    return docs, errors


def _find_errors_from_yaml(
    full_content: str,
    input_file: Optional[str] = None,
    lint_mode: str = DEFAULT_LINT_MODE,
    runtime_options: Optional[RuntimeOptions] = None,
) -> list[YAMLError]:
    """Return list of findings found in the given full_content string

    Args:
        full_content (str): Full YAML content as a string.
    Returns:
        list[YAMLError]: List of findings found in the content.
    """
    all_errors: list[YAMLError] = []
    runtime_options = runtime_options or RuntimeOptions()

    if not input_file:
        input_file = "<string input>"

    exclusive_keys = [
        key
        for key in types_of_blocks.keys()
        if types_of_blocks[key].get("exclusive", True)
    ]
    prior_conditional_fields: list[dict[str, Any]] = []
    seen_ids: dict[str, int] = {}
    skip_undefined = False
    parsed_docs: list[ParsedInterviewDocument] = []
    has_yaml_parse_errors = False
    for line_number, source_code, doc, parse_error in _iter_yaml_documents(
        full_content, input_file
    ):
        if parse_error is not None:
            all_errors.append(parse_error)
            has_yaml_parse_errors = True
            continue
        # None is a comment-only document, which is fine.
        if not isinstance(doc, dict):
            continue

        if lint_mode == ACCESSIBILITY_LINT_MODE:
            accessibility_findings = find_accessibility_findings(
                doc=doc,
                source_code=source_code,
                document_start_line=line_number,
                input_file=input_file,
                options=runtime_options.accessibility_options(),
            )
            all_errors.extend(accessibility_findings)

        doc_keys_lower = _lowercase_key_map(doc)
        non_meta_keys_lower = {
            key.lower()
            for key in doc.keys()
            if isinstance(key, str) and key != "__line__"
        }
        if non_meta_keys_lower == {"comment"}:
            # docassemble ignores comment-only blocks, but once another attribute
            # is present the block still needs a real question/directive type.
            pass
        else:
            any_types = [
                block
                for block in types_of_blocks.keys()
                if block in doc_keys_lower and block != "comment"
            ]
            if len(any_types) == 0:
                all_errors.append(
                    make_finding(
                        MessageId.NO_POSSIBLE_TYPES,
                        line_number=line_number,
                        file_name=input_file,
                    )
                )
        posb_types = [block for block in exclusive_keys if block in doc_keys_lower]
        if len(posb_types) > 1:
            if len(posb_types) == 2 and posb_types[1] in (
                types_of_blocks[posb_types[0]].get("partners") or []
            ):
                pass
            else:
                all_errors.append(
                    make_finding(
                        MessageId.TOO_MANY_TYPES,
                        line_number=line_number,
                        file_name=input_file,
                        block_types=", ".join(posb_types),
                    )
                )

        if "question" in doc_keys_lower and "event" in doc_keys_lower:
            input_keys = sorted(_QUESTION_INPUT_KEYS.intersection(doc_keys_lower))
            if input_keys:
                all_errors.append(
                    make_finding(
                        MessageId.EVENT_WITH_INPUT,
                        line_number=line_number,
                        file_name=input_file,
                        input_keys=", ".join(input_keys),
                    )
                )

        if "question" in doc_keys_lower:
            for choice_key in ("buttons", "choices"):
                choice_value = _get_case_insensitive(doc, choice_key)
                if isinstance(choice_value, list) and not choice_value:
                    all_errors.append(
                        make_finding(
                            MessageId.EMPTY_CHOICE_LIST,
                            line_number=line_number,
                            file_name=input_file,
                            choice_key=choice_key,
                        )
                    )

        for target_key in sorted(_VARIABLE_TARGET_KEYS.intersection(doc_keys_lower)):
            target_value = _get_case_insensitive(doc, target_key)
            if isinstance(target_value, str) and not target_value.strip():
                all_errors.append(
                    make_finding(
                        MessageId.EMPTY_VARIABLE_TARGET,
                        line_number=line_number,
                        file_name=input_file,
                        target_key=target_key,
                    )
                )

        if "generic object" in doc_keys_lower:
            for directive in ("mandatory", "initial"):
                directive_value = _get_case_insensitive(doc, directive)
                if directive_value is True or (
                    isinstance(directive_value, str)
                    and directive_value.strip().lower() == "true"
                ):
                    all_errors.append(
                        make_finding(
                            MessageId.GENERALIZED_BLOCK_ALWAYS_RUNS,
                            line_number=line_number,
                            file_name=input_file,
                            directive=directive,
                        )
                    )

        weird_keys = []
        key_suggestions = []
        for attr in doc.keys():
            if attr == "__line__":
                continue
            if not isinstance(attr, str):
                # Non-string keys (e.g., bools) are not expected in DA interview files
                weird_keys.append(str(attr))
            elif attr.lower() not in all_dict_keys:
                weird_keys.append(attr)
                suggested_key = _suggest_known_dict_key(attr)
                if suggested_key is not None:
                    key_suggestions.append(
                        f'"{attr}" should likely be "{suggested_key}"'
                    )
        if len(weird_keys) > 0:
            suggestions = ""
            if key_suggestions:
                suggestions = ". Did you mean: " + "; ".join(key_suggestions) + "?"
            all_errors.append(
                make_finding(
                    MessageId.UNKNOWN_KEYS,
                    line_number=line_number,
                    file_name=input_file,
                    keys=", ".join(weird_keys),
                    suggestions=suggestions,
                )
            )
        for key in doc.keys():
            if not isinstance(key, str):
                continue
            lower_key = key.lower()
            if lower_key in big_dict and "type" in big_dict[lower_key]:
                test = big_dict[lower_key]["type"](doc[key])
                for err in test.errors:
                    all_errors.append(
                        err.to_finding(
                            file_name=input_file,
                            line_number=(err.line_number or 1)
                            + doc["__line__"]
                            + line_number,
                        )
                    )

        all_errors.extend(
            _find_attachment_mako_errors(doc, source_code, line_number, input_file)
        )

        block_id = _get_case_insensitive(doc, "id")
        if isinstance(block_id, str) and block_id.strip():
            block_id_clean = block_id.strip()
            block_start = line_number + 1 if line_number > 1 else line_number
            if block_id_clean in seen_ids:
                all_errors.append(
                    make_finding(
                        MessageId.YAML_DUPLICATE_BLOCK_ID,
                        file_name=input_file,
                        line_number=block_start,
                        block_id=block_id_clean,
                        first_line=seen_ids[block_id_clean],
                    )
                )
            else:
                seen_ids[block_id_clean] = block_start

        unmatched_refs = _find_unmatched_interview_order_references(
            doc, prior_conditional_fields
        )
        for field_var, ref_line in unmatched_refs:
            all_errors.append(
                make_finding(
                    MessageId.INTERVIEW_ORDER_UNMATCHED_GUARD,
                    line_number=doc["__line__"] + line_number + ref_line,
                    file_name=input_file,
                    field_name=field_var,
                )
            )

        features = _get_case_insensitive(doc, "features")
        if isinstance(features, dict):
            skip_val = features.get("skip undefined")
            if skip_val is True or (
                isinstance(skip_val, str) and skip_val.lower() == "true"
            ):
                skip_undefined = True

        if not skip_undefined:
            unmatched_content_refs = _find_unmatched_attachment_content_references(
                doc, prior_conditional_fields
            )
            for field_var, ref_line in unmatched_content_refs:
                all_errors.append(
                    make_finding(
                        MessageId.ATTACHMENT_CONDITIONAL_VARIABLE,
                        file_name=input_file,
                        line_number=doc["__line__"] + line_number + ref_line,
                        field_var=field_var,
                    )
                )

        nesting_depth = _max_screen_visibility_nesting_depth(doc)
        if nesting_depth > 2:
            all_errors.append(
                make_finding(
                    MessageId.NESTED_VISIBILITY_LOGIC,
                    line_number=doc["__line__"] + line_number,
                    file_name=input_file,
                    nesting_depth=nesting_depth,
                )
            )

        prior_conditional_fields.extend(
            _extract_conditional_fields_from_doc(doc, line_number)
        )
        parsed_docs.append(
            ParsedInterviewDocument(
                doc=doc,
                source_code=source_code,
                document_start_line=line_number,
                index=len(parsed_docs),
            )
        )

    web_names = declared_daweb_names(parsed.doc for parsed in parsed_docs)
    for parsed in parsed_docs:
        doc = parsed.doc
        doc_keys_lower = _lowercase_key_map(doc)
        source_code = parsed.source_code
        line_number = parsed.document_start_line
        block_web_names = web_names.copy()
        if _get_case_insensitive(doc, "generic object") == "DAWeb":
            block_web_names.add("x")
        for python_key in ("code", "validation code"):
            actual_key = doc_keys_lower.get(python_key)
            python_code = doc.get(actual_key) if actual_key is not None else None
            if isinstance(python_code, str):
                unguarded = find_unguarded_calls(
                    python_code, daweb_names=block_web_names
                )
                if unguarded:
                    positioned_doc = _make_yaml_parser().load(source_code)
                    for python_line, call_name in unguarded:
                        all_errors.append(
                            make_finding(
                                MessageId.UNGUARDED_SIDE_EFFECT,
                                file_name=input_file,
                                line_number=line_number
                                + _yaml_path_line(
                                    positioned_doc, (actual_key,), python_line
                                ),
                                call_name=call_name,
                            )
                        )

    if not has_yaml_parse_errors:
        all_errors.extend(
            _find_interview_level_findings(parsed_docs, input_file=input_file)
        )
        if lint_mode == ACCESSIBILITY_LINT_MODE:
            all_errors.extend(
                find_display_template_subject_findings(
                    parsed_docs=parsed_docs,
                    input_file=input_file,
                )
            )
    style_options = runtime_options.style_options()
    if style_options.enabled and not has_yaml_parse_errors:
        all_errors.extend(
            find_style_findings(
                docs=parsed_docs,
                input_file=input_file,
                options=style_options,
            )
        )
    if runtime_options.spellcheck and not has_yaml_parse_errors:
        all_errors.extend(
            find_spelling_findings(
                docs=parsed_docs,
                input_file=input_file,
                options=runtime_options.spellcheck,
            )
        )
    return _apply_dayc_suppressions(
        attach_repair_context(all_errors, parsed_docs), full_content
    )


_COMMON_COURTFORMSONLINE_METADATA_FIELDS = (
    "title",
    "short title",
    "description",
    "can_I_use_this_form",
    "before_you_start",
    "LIST_topics",
    "jurisdiction",
)


def _find_interview_level_findings(
    parsed_docs: list[ParsedInterviewDocument], *, input_file: str
) -> list[Finding]:
    findings: list[Finding] = []
    findings.extend(_check_missing_question_ids(parsed_docs, input_file=input_file))
    findings.extend(
        _check_multiple_mandatory_blocks(parsed_docs, input_file=input_file)
    )
    findings.extend(_check_metadata_fields(parsed_docs, input_file=input_file))
    return findings


def _check_missing_question_ids(
    parsed_docs: list[ParsedInterviewDocument], *, input_file: str
) -> list[Finding]:
    if not _looks_like_interview_file(parsed_docs):
        return []
    findings: list[Finding] = []
    for parsed_doc in parsed_docs:
        question = str(parsed_doc.doc.get("question") or "").strip()
        if not question or str(parsed_doc.doc.get("id") or "").strip():
            continue
        findings.append(
            make_finding(
                MessageId.MISSING_QUESTION_ID,
                file_name=input_file,
                line_number=parsed_doc.line_for_key("question"),
                snippet=_shorten(question),
            )
        )
    return findings


def _check_multiple_mandatory_blocks(
    parsed_docs: list[ParsedInterviewDocument], *, input_file: str
) -> list[Finding]:
    mandatory_docs = [
        parsed_doc
        for parsed_doc in parsed_docs
        if _is_truthy(parsed_doc.doc.get("mandatory"))
    ]
    if len(mandatory_docs) < 2:
        return []
    labels = []
    for parsed_doc in mandatory_docs[:4]:
        label = str(
            parsed_doc.doc.get("id") or parsed_doc.doc.get("question") or ""
        ).strip()
        labels.append(_shorten(label or parsed_doc.screen_id))
    return [
        make_finding(
            MessageId.MULTIPLE_MANDATORY_BLOCKS,
            file_name=input_file,
            line_number=mandatory_docs[1].line_for_key("mandatory"),
            labels=", ".join(labels),
        )
    ]


def _check_metadata_fields(
    parsed_docs: list[ParsedInterviewDocument], *, input_file: str
) -> list[Finding]:
    file_stem = Path(input_file).stem.lower()
    if file_stem.startswith("test_") or file_stem.endswith("_test"):
        return []

    metadata_doc: Optional[ParsedInterviewDocument] = None
    metadata: dict[str, Any] = {}
    for parsed_doc in parsed_docs:
        block = parsed_doc.doc.get("metadata")
        if not isinstance(block, dict):
            continue
        if metadata_doc is None:
            metadata_doc = parsed_doc
        metadata.update(block)
    if metadata_doc is None:
        return []
    if not metadata.get("description"):
        return []
    missing = [
        field
        for field in _COMMON_COURTFORMSONLINE_METADATA_FIELDS
        if not metadata.get(field)
    ]
    if not missing:
        return []
    return [
        make_finding(
            MessageId.MISSING_METADATA_FIELDS,
            file_name=input_file,
            line_number=metadata_doc.line_for_key("metadata"),
            fields=", ".join(missing),
        )
    ]


def _looks_like_interview_file(parsed_docs: list[ParsedInterviewDocument]) -> bool:
    if len(parsed_docs) > 1:
        return True
    for parsed_doc in parsed_docs:
        if parsed_doc.doc.get("metadata") is not None:
            return True
        if parsed_doc.doc.get("include") is not None:
            return True
        if parsed_doc.doc.get("mandatory") is not None:
            return True
    return False


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "1", "on"}
    return False


def _shorten(value: Any, limit: int = 160) -> str:
    rendered = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(rendered) <= limit:
        return rendered
    return rendered[: limit - 3] + "..."


def find_errors(
    input_file: str,
    lint_mode: str = DEFAULT_LINT_MODE,
    runtime_options: Optional[RuntimeOptions] = None,
) -> list[YAMLError]:
    """Return list of findings found in the given input_file

    Files beginning with ``# use jinja`` are rendered before validation.

    Args:
        input_file (str): Path to the YAML file to check.

    Returns:
        list[YAMLError]: List of findings found in the file.
    """
    with open(input_file, "r") as f:
        full_content = f.read()

    return find_errors_from_string(
        full_content,
        input_file=input_file,
        lint_mode=lint_mode,
        runtime_options=runtime_options,
    )


def find_style_findings_from_string(
    full_content: str,
    *,
    input_file: str | None = None,
    lint_mode: str = DEFAULT_LINT_MODE,
    runtime_options: Optional[RuntimeOptions] = None,
) -> list[Finding]:
    resolved_options = replace(runtime_options or RuntimeOptions(), spellcheck=None)
    if not resolved_options.style_enabled and not resolved_options.style_include_llm:
        resolved_options = replace(resolved_options, style_enabled=True)
    return [
        finding
        for finding in find_errors_from_string(
            full_content,
            input_file=input_file,
            lint_mode=lint_mode,
            runtime_options=resolved_options,
        )
        if finding.finding_class in {FindingClass.STYLE, FindingClass.TRANSLATABILITY}
    ]


def find_spelling_findings_from_string(
    full_content: str,
    *,
    input_file: str | None = None,
    runtime_options: Optional[RuntimeOptions] = None,
) -> list[Finding]:
    """Return only spelling findings, with normal preprocessing and suppressions."""
    options = (runtime_options or RuntimeOptions()).spellcheck or SpellcheckOptions()
    file_name = input_file or "<string input>"

    def check_yaml(content: str) -> list[YAMLError]:
        docs, parse_errors = parse_interview_documents(content, file_name)
        if parse_errors:
            return []
        return _apply_dayc_suppressions(
            find_spelling_findings(docs=docs, input_file=file_name, options=options),
            content,
        )

    return [
        finding
        for finding in _check_with_jinja(full_content, input_file, check_yaml)
        if finding.finding_class == FindingClass.SPELLING
    ]


def _collect_yaml_files(
    paths: list[Path], include_default_ignores: bool = True
) -> list[Path]:
    from dayamlchecker.code_formatter import _collect_yaml_files as _formatter_collect

    return _formatter_collect(paths, include_default_ignores=include_default_ignores)


_DO_NOT_PRELOAD_DIRECTIVE = b"# do not pre-load"


def _is_default_ignored_python_dir(dirname: str) -> bool:
    return (
        dirname.startswith(".git")
        or dirname.startswith(".github")
        or dirname.startswith(".venv")
        or dirname in {"build", "dist", "node_modules"}
    )


def _is_docassemble_python_module(path: Path) -> bool:
    return "docassemble" in path.resolve().parts


def _collect_test_python_modules(
    paths: list[Path],
    yaml_files: list[Path] | None = None,
    include_default_ignores: bool = True,
) -> list[Path]:
    """Find test_*.py modules under the docassemble namespace.

    Package roots inferred from selected question files are included so that a
    command targeting an individual YAML file still checks sibling modules.
    Ordinary pytest files outside ``docassemble`` are intentionally excluded.
    """

    candidates: list[Path] = []
    search_roots = [path for path in paths if path.is_dir()]
    if yaml_files:
        search_roots.extend(infer_package_dirs(yaml_files))

    for path in paths:
        if (
            path.is_file()
            and path.match("test_*.py")
            and _is_docassemble_python_module(path)
        ):
            candidates.append(path)

    for search_root in search_roots:
        for root, dirnames, filenames in os.walk(search_root, topdown=True):
            if include_default_ignores and _is_default_ignored_python_dir(
                Path(root).name
            ):
                dirnames[:] = []
                continue
            if include_default_ignores:
                dirnames[:] = [
                    dirname
                    for dirname in dirnames
                    if not _is_default_ignored_python_dir(dirname)
                ]

            root_path = Path(root)
            if not _is_docassemble_python_module(root_path):
                continue
            candidates.extend(
                root_path / filename
                for filename in filenames
                if filename.startswith("test_") and filename.endswith(".py")
            )

    unique_modules: dict[Path, Path] = {}
    for candidate in candidates:
        unique_modules.setdefault(candidate.resolve(), candidate)
    return sorted(unique_modules.values())


def _find_test_module_preload_findings(paths: list[Path]) -> list[Finding]:
    findings: list[Finding] = []
    for path in paths:
        try:
            with path.open("rb") as test_module:
                first_line = test_module.readline().rstrip(b"\r\n")
        except OSError:
            first_line = b""

        if not first_line.startswith(_DO_NOT_PRELOAD_DIRECTIVE):
            findings.append(
                make_finding(
                    MessageId.PYTHON_TEST_MODULE_MISSING_NO_PRELOAD,
                    file_name=str(path),
                    line_number=1,
                )
            )
    return findings


def process_file(
    input_file,
    lint_mode: str = DEFAULT_LINT_MODE,
    runtime_options: Optional[RuntimeOptions] = None,
) -> list[Finding]:
    """
    Returns:
        list[Finding]: the list of findings found in the input_file
    """
    for dumb_da_file in [
        "pgcodecache.yml",
        "title_documentation.yml",
        "documentation.yml",
        "docstring.yml",
        "example-list.yml",
        "examples.yml",
    ]:
        if input_file.endswith(dumb_da_file):
            return []

    all_errors = find_errors(
        input_file, lint_mode=lint_mode, runtime_options=runtime_options
    )
    return all_errors


_SEVERITY_SORT_ORDER = {"error": 0, "warning": 1, "info": 2}


def _findings_summary(findings: list[Finding]) -> str:
    if not findings:
        return "No issues found."
    counts = {
        label: sum(1 for f in findings if f.severity == severity)
        for label, severity in (
            ("errors", "error"),
            ("warnings", "warning"),
            ("infos", "info"),
        )
    }
    counted = ", ".join(f"{count} {label}" for label, count in counts.items() if count)
    return f"Found {len(findings)} issues ({counted})."


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate Docassemble YAML files",
    )
    parser.add_argument(
        "files",
        nargs="*",
        type=Path,
        help=(
            "YAML/Python files or directories to validate "
            "(directories are searched recursively)"
        ),
    )
    parser.add_argument(
        "--readiness",
        action="store_true",
        help="Run publication pre-flight on one repository (default: current directory); outputs JSON with exit 0=pass, 1=blocked, 2=needs_review.",
    )
    parser.add_argument(
        "--readiness-evidence",
        "--evidence",
        type=Path,
        help="Review evidence JSON for --readiness.",
    )
    parser.add_argument(
        "--suppress",
        action="append",
        default=[],
        help="Suppress a finding by ID or class. Can be a comma-separated list or passed multiple times.",
    )
    parser.add_argument(
        "--check-all",
        action="store_true",
        help=(
            "Do not ignore default directories during recursive search "
            "(.git*, .github*, build, dist, node_modules, sources)"
        ),
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help=(
            "Apply safe, deterministic YAML fixes before checking; "
            "the remaining findings are still reported"
        ),
    )
    parser.add_argument(
        "--no-wcag",
        dest="wcag",
        action="store_false",
        help="Disable WCAG-style accessibility lint checks.",
    )
    parser.set_defaults(wcag=True)
    parser.add_argument(
        "--accessibility-error-on-widget",
        dest="accessibility_error_on_widgets",
        action="append",
        default=[],
        metavar="WIDGET",
        help=(
            "Treat a specific accessibility-sensitive widget as an error. "
            "Repeat to enable multiple widgets. Default: none"
        ),
    )
    parser.add_argument(
        "--style",
        action="store_true",
        help="Enable Assembly Line style lint checks.",
    )
    parser.add_argument(
        "--spellcheck",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Check visible text for possible spelling mistakes (enabled by default; offline US English).",
    )
    parser.add_argument(
        "--spellcheck-severity",
        choices=[level.value for level in Severity],
        default=Severity.WARNING.value,
        help="Severity for spelling findings: info, warning or error (default: warning).",
    )
    parser.add_argument(
        "--spellcheck-wordlist",
        type=Path,
        action="append",
        default=[],
        help="Allow words from a UTF-8 file, one per line (# comments); repeatable.",
    )
    parser.add_argument(
        "--spellcheck-ignore-word",
        action="append",
        default=[],
        help="Suppress a word, case insensitive; repeatable.",
    )
    parser.add_argument(
        "--spellcheck-language",
        action="append",
        default=[],
        help="Dictionary language code (default: en/US English); repeat for mixed languages.",
    )
    parser.add_argument(
        "--spellcheck-dictionary",
        action="append",
        default=[],
        metavar="LANG=PATH",
        help="Custom Hunspell dictionary prefix (without .aff/.dic); repeatable.",
    )
    parser.add_argument(
        "--style-require-custom-theme",
        action="store_true",
        help="Require an explicit custom theme. Also enables --style.",
    )
    parser.add_argument(
        "--style-review-level",
        choices=("precision", "thorough"),
        default="precision",
        help="Precision omits unconfirmed vocabulary advice and unknown field counts; thorough includes them.",
    )
    parser.add_argument(
        "--style-llm",
        action="store_true",
        help=(
            "Enable LLM-backed style findings. This also enables --style and "
            "uses an OpenAI-compatible API key from flags or environment."
        ),
    )
    parser.add_argument(
        "--openai-base-url",
        default=None,
        help=(
            "Base URL for an OpenAI-compatible API used by --style-llm "
            "(default: OPENAI_BASE_URL environment variable or the standard OpenAI API)"
        ),
    )
    parser.add_argument(
        "--openai-api-key",
        default=None,
        help="API key for --style-llm (default: OPENAI_API_KEY environment variable)",
    )
    parser.add_argument(
        "--openai-model",
        default=None,
        help="Model name for --style-llm (default: OPENAI_MODEL env var or gpt-4o-mini)",
    )
    parser.add_argument(
        "--url-check",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Check URLs in the selected question files and related "
            "template files (default: on)"
        ),
    )
    parser.add_argument(
        "--url-check-root",
        type=Path,
        default=None,
        help=(
            "Repository root for related template URL scanning "
            "(default: inferred from the YAML paths)"
        ),
    )
    parser.add_argument(
        "--url-check-timeout",
        type=int,
        default=10,
        help="HTTP timeout in seconds for each URL check (default: 10)",
    )
    parser.add_argument(
        "--url-check-ignore-urls",
        default="",
        help="Comma/newline-separated absolute URLs to ignore during URL checking",
    )
    parser.add_argument(
        "--url-check-skip-templates",
        dest="url_check_skip_documents",
        action="store_true",
        help="Skip checking URLs in related data/templates files",
    )
    parser.add_argument(
        "--url-check-skip-documents",
        dest="url_check_skip_documents",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--question-url-severity",
        "--yaml-url-severity",
        dest="yaml_url_severity",
        choices=("error", "warning", "ignore"),
        default="error",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--template-url-severity",
        dest="document_url_severity",
        choices=("error", "warning", "ignore"),
        default="warning",
        help="How to report broken or malformed URLs in template files (default: warning)",
    )
    parser.add_argument(
        "--document-url-severity",
        dest="document_url_severity",
        choices=("error", "warning", "ignore"),
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--unreachable-url-severity",
        choices=("error", "warning", "ignore"),
        default="warning",
        help="How to report URLs that could not be reached at all (default: warning)",
    )
    parser.add_argument(
        "--docx-accessibility",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Check DOCX templates for static accessibility problems " "(default: on)"
        ),
    )
    parser.add_argument(
        "--docx-accessibility-severity",
        choices=("error", "warning"),
        default="warning",
        help=(
            "Highest severity a DOCX finding may be reported at. The default, "
            "warning, reports every finding without failing the command; use "
            "error to fail on documents with accessibility errors"
        ),
    )
    parser.add_argument(
        "--docx-review-markup",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Fail when DOCX templates contain comments or tracked changes "
            "(default: on)"
        ),
    )
    parser.add_argument(
        "--format",
        choices=("text", "github"),
        default="text",
        help="Output format for findings (default: text)",
    )
    parser.add_argument(
        "--max-warnings",
        type=int,
        default=None,
        help="Maximum number of warnings allowed before failing with a non-zero exit code",
    )
    from dayamlchecker.readiness_research import (
        add_research_arguments,
        options_from_args,
    )

    from dayamlchecker.readiness import (
        add_readiness_arguments,
        readiness_options_from_args,
        run_cli,
    )

    add_research_arguments(parser)
    add_readiness_arguments(parser)
    args = parser.parse_args(argv)

    if args.research_strict_unverified and not args.readiness_research:
        parser.error("--research-strict-unverified requires --readiness-research")
    if args.readiness_research and not args.readiness:
        parser.error("--readiness-research requires --readiness")
    readiness_only_options = (
        "readiness_ai_review",
        "readiness_entrypoint",
        "readiness_evidence",
        "readiness_format",
        "readiness_github",
        "readiness_review_max_candidates",
        "readiness_review_model",
        "readiness_review_timeout",
        "long_interview_screens",
        "playground_server",
        "playground_user",
        "playground_project",
        "github_repository",
        "github_ref",
    )
    if not args.readiness and any(
        getattr(args, name) != parser.get_default(name)
        for name in readiness_only_options
    ):
        parser.error("Readiness options require --readiness")
    if args.readiness:
        if args.playground_server and args.files:
            parser.error("Choose a local directory or --playground-server, not both")
        if len(args.files) > 1:
            parser.error("--readiness accepts one repository directory")
        if args.fix:
            parser.error("--readiness cannot be combined with --fix")
        if args.format != "text":
            parser.error(
                "Use --readiness-format json or markdown instead of --format with --readiness"
            )
        return run_cli(
            args.files[0] if args.files else Path.cwd(),
            args.readiness_evidence,
            parser,
            options_from_args(args, parser),
            **readiness_options_from_args(args, parser),
        )
    if args.readiness_evidence is not None:
        parser.error("--readiness-evidence requires --readiness")
    if not args.files:
        parser.error(
            "at least one file or directory is required unless using --readiness"
        )

    spellcheck: SpellcheckOptions | None = None
    if args.spellcheck:
        try:
            spellcheck = options_from_cli(
                languages=args.spellcheck_language,
                dictionary_specs=args.spellcheck_dictionary,
                wordlists=args.spellcheck_wordlist,
                ignore_words=args.spellcheck_ignore_word,
                severity=args.spellcheck_severity,
            )
        except ValueError as exc:
            parser.error(str(exc))

    lint_mode = ACCESSIBILITY_LINT_MODE if args.wcag else DEFAULT_LINT_MODE
    runtime_options = RuntimeOptions(
        accessibility_error_on_widgets=frozenset(
            widget.strip().lower()
            for widget in args.accessibility_error_on_widgets
            if widget.strip()
        ),
        style_enabled=args.style or args.style_llm or args.style_require_custom_theme,
        style_include_llm=args.style_llm,
        style_review_level=args.style_review_level,
        style_require_custom_theme=args.style_require_custom_theme,
        style_openai_base_url=args.openai_base_url,
        style_openai_api_key=args.openai_api_key,
        style_openai_model=args.openai_model,
        docx_accessibility_severity=Severity(args.docx_accessibility_severity),
        spellcheck=spellcheck,
    )

    yaml_files = _collect_yaml_files(
        args.files, include_default_ignores=not args.check_all
    )
    test_python_modules = _collect_test_python_modules(
        args.files,
        yaml_files=yaml_files,
        include_default_ignores=not args.check_all,
    )
    docx_files = (
        collect_docx_files(args.files, include_default_ignores=not args.check_all)
        if args.docx_accessibility
        else []
    )
    if not yaml_files and not test_python_modules and not docx_files:
        print(
            "No YAML files, test Python modules, or DOCX templates found.",
            file=sys.stderr,
        )
        return 1

    if args.fix and yaml_files:
        from dayamlchecker.fixer import FixOptions
        from dayamlchecker.fixer import run as run_fixes

        # The fixer must see the same findings this run will report, or it
        # rewrites source for rules the user turned off.
        fix_result = run_fixes(
            yaml_files,
            write=True,
            include_default_ignores=not args.check_all,
            options=FixOptions(
                lint_mode=lint_mode,
                suppressed_codes=(
                    _parse_suppression_codes(",".join(args.suppress))
                    if args.suppress
                    else frozenset()
                ),
                runtime_options=runtime_options,
            ),
        )
        print(
            "Fix mode: scanned {yaml_files} YAML files; wrote changes in "
            "{files_with_changes}; skipped {files_skipped}; rejected "
            "{files_rejected}.".format(**fix_result)
        )
        if fix_result["changes_by_code"]:
            print(f"Fixes by rule: {fix_result['changes_by_code']}")
        for plan in fix_result["plans"]:
            if plan["skipped_reason"]:
                print(
                    f"Fix skipped {plan['file']}: {plan['skipped_reason']}",
                    file=sys.stderr,
                )
            if plan["validation_error"]:
                print(
                    f"Fix rejected {plan['file']}: {plan['validation_error']}",
                    file=sys.stderr,
                )

    from dayamlchecker.messages import print_github_annotation

    all_findings = []
    for input_file in yaml_files:
        findings = process_file(
            str(input_file),
            lint_mode=lint_mode,
            runtime_options=runtime_options,
        )
        all_findings.extend(findings)

    all_findings.extend(_find_test_module_preload_findings(test_python_modules))

    docx_options = runtime_options.docx_accessibility_options()
    for docx_file in docx_files:
        all_findings.extend(check_docx_accessibility(docx_file, docx_options))
        if args.docx_review_markup:
            all_findings.extend(check_docx_review_markup(docx_file))

    if args.url_check and yaml_files:
        url_check_root = (
            args.url_check_root.resolve()
            if args.url_check_root is not None
            else infer_url_check_root(yaml_files, fallback=Path.cwd())
        )
        url_check_result = run_url_check(
            root=url_check_root,
            question_files=yaml_files,
            package_dirs=infer_package_dirs(yaml_files),
            timeout=args.url_check_timeout,
            check_documents=not args.url_check_skip_documents,
            ignore_urls=parse_ignore_urls(args.url_check_ignore_urls),
            yaml_severity=args.yaml_url_severity,
            document_severity=args.document_url_severity,
            unreachable_severity=args.unreachable_url_severity,
        )
        all_findings.extend(url_check_result.issues)

    all_findings = _apply_dayc_suppressions_from_files(all_findings)
    if args.suppress:
        cli_suppressed_codes = _parse_suppression_codes(",".join(args.suppress))
        all_findings = [
            f
            for f in all_findings
            if not _finding_matches_suppression(f, cli_suppressed_codes)
        ]

    # A file the fixer could not rewrite is a limitation of the fixer, not a
    # finding in the user's interview: it is reported on stderr above and must
    # not by itself fail the run.
    had_error = False
    warning_count = sum(1 for f in all_findings if f.severity == "warning")

    if args.format == "github":
        # Sort so that when GitHub truncates (it keeps only the first 10
        # annotations per level per check run) the survivors are the most
        # severe ones rather than whatever happened to be collected first.
        for finding in sorted(
            all_findings, key=lambda f: _SEVERITY_SORT_ORDER.get(f.severity, 3)
        ):
            if finding.severity == "error":
                had_error = True
            print_github_annotation(finding)
        # Workflow commands are consumed by the runner, so nothing above
        # reaches the job log -- and past the annotation cap it reaches
        # nowhere at all. Print the full report too so the log stays complete.
        print(_findings_summary(all_findings))
        if all_findings:
            print()
            print("\n\n".join(str(finding) for finding in all_findings))
    else:
        error_count = sum(1 for f in all_findings if f.severity == "error")
        info_count = sum(1 for f in all_findings if f.severity == "info")

        if len(all_findings) == 0:
            print("No issues found.")
        else:
            if info_count > 0:
                print(
                    f"Found {len(all_findings)} issues ({error_count} errors, {warning_count} warnings, {info_count} infos):"
                )
            elif warning_count > 0:
                print(
                    f"Found {len(all_findings)} issues ({error_count} errors, {warning_count} warnings):"
                )
            else:
                print(f"Found {len(all_findings)} errors:")
            print("\n\n".join(str(finding) for finding in all_findings))

        if error_count > 0:
            had_error = True

    if args.max_warnings is not None and warning_count > args.max_warnings:
        msg = f"Too many warnings: {warning_count} (max allowed is {args.max_warnings})"
        if args.format == "github":
            print(f"::error::{msg}")
        else:
            print(f"Error: {msg}", file=sys.stderr)
        had_error = True

    return 1 if had_error else 0


if __name__ == "__main__":
    sys.exit(main())
