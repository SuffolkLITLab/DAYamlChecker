from pathlib import Path

import pytest

from dayamlchecker.yaml_structure import RuntimeOptions, find_errors_from_string


def findings(source, broad=False):
    return [
        f
        for f in find_errors_from_string(
            source, runtime_options=RuntimeOptions(complexity_enabled=broad)
        )
        if f.code in {"WG314", "WG315", "WG316", "WG317"}
    ]


SETS = "question: Name\nfields:\n  - Name: name\nsets: name\n"


def test_redundant_sets_runs_by_default_without_duplicate_broad_warning():
    for broad in (False, True):
        result = findings(SETS, broad)
        assert [f.code for f in result] == ["WG315"]
        assert "ordinary field" in str(result[0])


@pytest.mark.parametrize(
    "source",
    [
        SETS.replace("sets: name", "sets: other_name"),
        SETS + "scan for variables: False\n",
        SETS + "validation code: name = name.strip()\n",
        SETS.replace("  - Name: name", "  - Name: name\n    show if: wants_name"),
        SETS.replace("  - Name: name", "  - code: get_fields()"),
        SETS.replace("  - Name: name", "  code: get_fields()"),
        SETS.replace("  - Name: name", "  - Name: name\n    code: get_choices()"),
        SETS + "generic object: Individual\n",
    ],
)
def test_sets_with_uncertain_answer_discovery_is_quiet(source):
    assert not findings(source)


NUMERIC = """question: Household
fields:
  - People: count
    datatype: integer
validation code: |
  if count < 2 and count > 7:
    validation_error("Check the size")
"""


def test_impossible_validation_is_concrete_default_warning():
    result = findings(NUMERIC)
    assert [f.code for f in result] == ["WG316"]
    assert "never be true" in str(result[0])


@pytest.mark.parametrize(
    "source",
    [
        NUMERIC.replace(" and ", " or "),
        NUMERIC.replace("count < 2 and count > 7", "count > 2 and count < 7"),
        NUMERIC.replace("count < 2 and count > 7", "count < 2"),
        NUMERIC.replace("datatype: integer", "datatype: object"),
        NUMERIC.replace("count > 7", "other_count > 7"),
        NUMERIC.replace("count > 7", "count > limit"),
    ],
)
def test_valid_or_uncertain_validation_is_quiet(source):
    assert not findings(source)


INTERMEDIATE = """question: Income
fields:
  - Monthly income: income
    datatype: currency
---
code: |
  annual = income * 12
---
code: |
  eligible = annual < 20000
"""


def test_small_intermediate_calculation_warns_by_default():
    result = findings(INTERMEDIATE)
    assert [f.code for f in result] == ["WG317"]
    assert "income * 12" in str(result[0])
    assert "read only once" in str(result[0])
    assert "WG317" not in {
        f.code
        for f in findings(
            INTERMEDIATE.replace("code: |", "code: |  # no-dayc: WG317", 1)
        )
    }


def test_two_reads_and_question_conditions():
    for consumer in (
        "code: |\n  eligible = annual > 0 and annual < 20000",
        "question: Review\nreview:\n  - Edit: income\n    show if: annual < 20000",
    ):
        source = INTERMEDIATE.rsplit("---", 1)[0] + "---\n" + consumer
        assert [f.code for f in findings(source)] == ["WG317"]


@pytest.mark.parametrize(
    "source",
    [
        INTERMEDIATE.replace("annual = income * 12", "annual = fetch_income()"),
        INTERMEDIATE.replace("annual = income * 12", "annual = object_reference"),
        INTERMEDIATE.replace("annual = income * 12", "annual = income * 12 + 100 - 50"),
        INTERMEDIATE.replace(
            "annual = income * 12", "annual = income * 12\n  other = 1"
        ),
        INTERMEDIATE.replace("code: |", "depends on: income\ncode: |", 1),
        INTERMEDIATE.replace("code: |", "reconsider: True\ncode: |", 1),
        INTERMEDIATE.replace("code: |", "mandatory: True\ncode: |", 1),
        INTERMEDIATE + "---\nquestion: ${ annual }\n",
        INTERMEDIATE.replace(
            "eligible = annual < 20000",
            "eligible = annual < 20000\n  label = annual + annual",
        ),
        INTERMEDIATE.replace(
            "eligible = annual < 20000", "income = 1\n  eligible = annual < 20000"
        ),
        INTERMEDIATE.replace(
            "eligible = annual < 20000", "def check(annual):\n    return annual < 20000"
        ),
        INTERMEDIATE.replace(
            "eligible = annual < 20000", "annual = 1\n  eligible = annual < 20000"
        ),
        INTERMEDIATE.replace("eligible = annual < 20000", "eligible = 'annual'"),
    ],
)
def test_no_intermediate_advice_when_inlining_is_uncertain(source):
    assert "WG317" not in {f.code for f in findings(source)}


@pytest.mark.parametrize(
    "filename,expected",
    [
        ("virtual_court_people.yml", []),
        ("immigration_aliases.yml", []),
        ("efsp_generated_fields.yml", []),
        ("ssa_dates.yml", []),
        ("recipe_signature.yml", []),
        ("related_cases.yml", ["WG314"]),
        ("rental_range.yml", ["WG316"]),
        ("court_sets.yml", ["WG315"]),
        ("guardian_intermediate.yml", []),
    ],
)
def test_real_world_default_results(filename, expected):
    source = (Path(__file__).parent / "fixtures" / "complexity" / filename).read_text()
    assert [f.code for f in findings(source)] == expected


@pytest.mark.parametrize(
    "statement",
    [
        "list = []",
        "values = [list := item for item in items]",
        "try:\n  work()\nexcept Exception as list:\n  pass",
        "match value:\n  case {**list}:\n    pass",
    ],
)
def test_helper_bindings_have_suppressible_python_locations(statement):
    source = "code: |\n  first = 1\n" + "\n".join(
        "  " + line for line in statement.splitlines()
    )
    found = [f for f in find_errors_from_string(source) if f.code == "WG124"]
    assert len(found) == 1
    assert found[0].line_number >= 3
    lines = source.splitlines()
    lines[found[0].line_number - 1] += "  # no-dayc: WG124"
    assert "WG124" not in {f.code for f in find_errors_from_string("\n".join(lines))}


def test_bare_annotation_does_not_overwrite_helper():
    assert "WG124" not in {
        f.code for f in find_errors_from_string("code: |\n  list: int")
    }


def test_temporary_calculated_in_consumer_block_is_not_a_cache_warning():
    source = INTERMEDIATE.replace(
        "  annual = income * 12\n---\ncode: |\n", "  annual = income * 12\n"
    )
    assert "WG317" not in {f.code for f in findings(source)}


@pytest.mark.parametrize("key", ["condition", "hide if"])
def test_unsupported_review_keys_are_not_treated_as_expressions(key):
    source = (
        INTERMEDIATE.rsplit("---", 1)[0]
        + "---\nquestion: Review\nreview:\n  - Edit: income\n    "
        + key
        + ": annual < 20000"
    )
    assert "WG317" not in {f.code for f in findings(source)}


def test_guardian_example_with_supported_show_if_warns():
    # The pinned real source uses unsupported `condition:`. This is an explicit
    # corrected variant, not a claim that the original review item works.
    source = (
        Path(__file__).parent / "fixtures" / "complexity" / "guardian_intermediate.yml"
    ).read_text()
    source = source.replace(
        "condition: mother_has_other_spouse", "show if: mother_has_other_spouse"
    )
    assert [f.code for f in findings(source)] == ["WG317"]


@pytest.mark.parametrize(
    "modifier",
    [
        "Depends on: income",
        "Reconsider: True",
        "Undefine: income",
        "Scan for variables: False",
        "Only sets: eligible",
    ],
)
def test_consumer_refresh_keys_are_case_insensitive(modifier):
    source = INTERMEDIATE.replace(
        "  eligible = annual < 20000", "  eligible = annual < 20000\n" + modifier
    )
    assert "WG317" not in {f.code for f in findings(source)}


@pytest.mark.parametrize(
    "statement",
    [
        "del income",
        "try:\n  work()\nexcept Exception as income:\n  pass",
        "match value:\n  case income:\n    pass",
        "from other import value as income",
    ],
)
def test_source_rebinding_prevents_inlining_advice(statement):
    source = INTERMEDIATE.replace(
        "  eligible = annual < 20000",
        "\n".join("  " + line for line in statement.splitlines())
        + "\n  eligible = annual < 20000",
    )
    assert "WG317" not in {f.code for f in findings(source)}


def test_source_changed_in_separate_block_prevents_inlining_advice():
    assert "WG317" not in {
        f.code for f in findings(INTERMEDIATE + "---\ncode: income = 1\n")
    }
    assert "WG317" not in {
        f.code
        for f in findings(
            INTERMEDIATE.replace(
                "datatype: currency",
                "datatype: currency\nvalidation code: income = max(0, income)",
            )
        )
    }


@pytest.mark.parametrize("modifier", ["show if", "hide if"])
def test_field_expression_requires_code_mapping(modifier):
    prefix = (
        INTERMEDIATE.rsplit("---", 1)[0]
        + "---\nquestion: Extra\nfields:\n  - Detail: detail\n    "
    )
    assert "WG317" not in {f.code for f in findings(prefix + modifier + ": annual")}
    assert "WG317" in {
        f.code for f in findings(prefix + modifier + ":\n      code: annual")
    }


@pytest.mark.parametrize(
    "statement",
    [
        "from builtins import list",
        "from builtins import list as list",
        "from docassemble.base.util import comma_and_list",
    ],
)
def test_importing_original_helper_is_not_shadowing(statement):
    assert "WG124" not in {
        f.code for f in find_errors_from_string("code: |\n  " + statement)
    }


@pytest.mark.parametrize(
    "source,line",
    [
        ("code: >\n  first = 1\n\n  list = []\n", 4),
        ("Code: 123\ncode: |\n  list = []\n", 3),
        ("base: &base\n  code: |\n    list = []\n<<: *base\n", 3),
        ("code: >\n  first = 1;\n  list = []\n", 3),
    ],
)
def test_helper_locations_in_folded_and_inherited_code(source, line):
    result = [f for f in find_errors_from_string(source) if f.code == "WG124"]
    assert [f.line_number for f in result] == [line]
    lines = source.splitlines()
    lines[line - 1] += "  # no-dayc: WG124"
    assert "WG124" not in {f.code for f in find_errors_from_string("\n".join(lines))}


@pytest.mark.parametrize(
    "code",
    [
        "def f(x=(list := [])):\n    return x",
        "type list = int",
        "from builtins import str as list",
    ],
)
def test_other_interview_scope_bindings_warn(code):
    source = "code: |\n" + "\n".join("  " + line for line in code.splitlines())
    assert "WG124" in {f.code for f in find_errors_from_string(source)}


def test_field_options_before_label_do_not_change_variable_discovery():
    source = "question: Court\nsets: court\nfields:\n  - object labeler: court_label\n    Court: court\n    datatype: object\n"
    assert [f.code for f in findings(source)] == ["WG315"]
    assert not findings(source.replace("sets: court\n", "sets: court_label\n"))
