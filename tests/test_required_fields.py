import pytest

from dayamlchecker.yaml_structure import find_errors_from_string


@pytest.mark.parametrize(
    "required",
    [
        "",
        "    required: True\n",
        "    required: False\n",
        "    required: wants_email\n",
    ],
)
def test_native_required_fields_do_not_need_manual_label_markers(required):
    source = "question: Your email\nfields:\n  - Email: email\n" + required
    findings = find_errors_from_string(source, lint_mode="accessibility")
    assert "WA525" not in {finding.code for finding in findings}


def test_retiring_required_warning_preserves_label_and_validation_checks():
    source = """question: Details
fields:
  - field: details
    required: True
    validate: 'lambda value: len(value) > 3'
    validation message: invalid
"""
    codes = {
        finding.code
        for finding in find_errors_from_string(source, lint_mode="accessibility")
    }
    assert "WA525" not in codes
    assert {"EA511", "WA527"} <= codes
