import pytest

from dayamlchecker.yaml_structure import RuntimeOptions, find_errors_from_string


def codes(source, enabled=True):
    return {
        f.code
        for f in find_errors_from_string(
            source, runtime_options=RuntimeOptions(complexity_enabled=enabled)
        )
    }


SINGLE = """objects:
  - client: Individual
---
generic object: Individual
question: Name
fields:
  - Name: x.name.first
"""


def test_generic_only_warns_for_single_locally_declared_instance():
    assert "WG314" in codes(SINGLE)
    assert "WG314" not in codes(SINGLE, enabled=False)
    assert "WG314" not in codes(
        SINGLE.replace(
            "  - client: Individual", "  - client: Individual\n  - opponent: Individual"
        )
    )
    assert "WG314" not in codes(SINGLE.split("---\n")[1])
    assert "WG314" not in codes(
        SINGLE.replace("client: Individual", "clients[i]: Individual")
    )
    assert "WG314" not in codes(SINGLE.replace("x.name.first", "x[i].name.first"))
    assert "WG314" in codes(
        SINGLE.replace(
            "client: Individual", 'client: Individual.using(person_type="individual")'
        )
    )


def test_collection_types_and_object_type_are_reuse():
    assert "WG314" not in codes(
        SINGLE.replace(
            "  - client: Individual",
            "  - client: Individual\n  - parties: DAList.using(object_type=Individual)",
        )
    )
    assert "WG314" not in codes(
        SINGLE.replace("Individual", "ALIndividual").replace(
            "  - client: ALIndividual",
            "  - client: ALIndividual\n  - users: ALPeopleList",
        )
    )


@pytest.mark.parametrize(
    "modifier",
    [
        "if: eligible",
        "need: details",
        "undefine: cached_result",
        "reconsider: True",
    ],
)
def test_question_modifiers_are_opt_in(modifier):
    source = f"question: Name\nfields:\n  - Name: client.name\n{modifier}\n"
    assert "WG315" in codes(source)
    assert "WG315" not in codes(source, enabled=False)


@pytest.mark.parametrize(
    "source",
    [
        "question: Name\nfields:\n  - code: users.name_fields()\nsets: users.name",
        "question: Review\nreview:\n  - Edit: users\nneed: summary",
        "question: Name\nfields:\n  - Name: name\n    show if: wants_name",
        "code: result = value\ndepends on: value",
        "question: Name\nfields:\n  - Name: name\nreconsider: False",
    ],
)
def test_normal_modifiers_and_documented_exceptions(source):
    assert "WG315" not in codes(source)


def test_validation_review_is_opt_in():
    source = 'question: Dates\nfields:\n  - Start: start\n  - End: end\nvalidation code: |\n  if end < start:\n    validation_error("End must follow start", field="end")\n'
    assert "WG316" in codes(source)
    assert "WG316" not in codes(source, enabled=False)
    assert "WG316" not in codes(
        "question: Name\nfields:\n  - Name: name\n    minlength: 1"
    )


@pytest.mark.parametrize(
    "code",
    [
        "def comma_and_list(items):\n    return str(items)",
        "list = []",
        "if ready:\n    comma_list = formatter",
    ],
)
def test_helper_shadowing_is_on_by_default(code):
    source = "code: |\n" + "\n".join("  " + line for line in code.splitlines())
    assert "WG124" in codes(source, enabled=False)


@pytest.mark.parametrize(
    "code",
    [
        "names = comma_and_list(items)",
        "def format_names(items):\n    list = []\n    return list",
        "class Formatter:\n    def comma_list(self):\n        pass",
        "values = [list for list in items]",
        'text = "def comma_and_list(items):"',
        "def broken(",
    ],
)
def test_unrelated_scopes_and_syntax_errors_do_not_shadow_helpers(code):
    source = "code: |\n" + "\n".join("  " + line for line in code.splitlines())
    assert "WG124" not in codes(source)


def test_location_and_suppression():
    source = SINGLE.replace(
        "generic object: Individual", "generic object: Individual  # no-dayc: WG314"
    )
    assert "WG314" not in codes(source)
    findings = [
        f
        for f in find_errors_from_string(
            SINGLE, runtime_options=RuntimeOptions(complexity_enabled=True)
        )
        if f.code == "WG314"
    ]
    assert [f.line_number for f in findings] == [4]


def test_object_declared_by_generic_pattern_is_not_a_single_instance():
    source = """generic object: ALIndividual
objects:
  - x.service_address: ALAddress
---
generic object: ALAddress
question: Address
fields:
  - Street: x.address
"""
    assert "WG314" not in codes(source)


def test_complexity_cli_is_opt_in(tmp_path, monkeypatch, capsys):
    import sys
    from dayamlchecker.yaml_structure import main

    path = tmp_path / "single.yml"
    path.write_text(SINGLE)
    for extra, expected in [([], False), (["--complexity"], True)]:
        monkeypatch.setattr(
            sys, "argv", ["dayamlchecker", str(path), "--no-url-check", *extra]
        )
        main()
        assert ("WG314" in capsys.readouterr().out) is expected


@pytest.mark.parametrize(
    "declaration",
    [
        "parties: PeopleList",
        "parties: DAList.using(object_type=Individual).using(there_are_any=True)",
        "parties: DAList.using(object_type=Individual.using(gathered=True))",
        "opponent: Individual.using(a=1).using(b=2)",
    ],
)
def test_chained_declarations_are_reuse(declaration):
    assert "WG314" not in codes(
        SINGLE.replace(
            "  - client: Individual", "  - client: Individual\n  - " + declaration
        )
    )


def test_dynamic_choices_do_not_hide_sets_review():
    assert "WG315" in codes(
        "question: Color\nfields:\n  - Color: color\n    code: get_colors()\nsets: other_var"
    )


@pytest.mark.parametrize(
    "filename,code,expected",
    [
        ("virtual_court_people.yml", "WG314", False),
        ("immigration_aliases.yml", "WG314", False),
        ("related_cases.yml", "WG314", True),
        ("efsp_generated_fields.yml", "WG315", False),
        ("ssa_dates.yml", "WG316", True),
        ("recipe_signature.yml", "WG315", True),
    ],
)
def test_real_interview_patterns(filename, code, expected):
    # Dates demonstrate a justified match: this advisory still needs human review.
    from pathlib import Path

    source = (Path(__file__).parent / "fixtures" / "complexity" / filename).read_text()
    assert (code in codes(source)) is expected
    assert (code in codes(source, enabled=False)) is (filename == "related_cases.yml")
