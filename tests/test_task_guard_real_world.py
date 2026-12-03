"""Real interview excerpts are parsed only: no API or docassemble code executes.

Fixtures retain pinned source URLs. Expected warnings identify guard-review
candidates, not confirmed defects in the originating projects.
"""

from pathlib import Path

import pytest

from dayamlchecker.messages import Finding
from dayamlchecker.yaml_structure import find_errors_from_string

FIXTURES = Path(__file__).parent / "fixtures" / "task_guards"


def task_findings(source: str) -> list[Finding]:
    return [
        finding
        for finding in find_errors_from_string(source)
        if finding.code == "WG125"
    ]


@pytest.mark.parametrize(
    "filename, expected_calls",
    [
        (
            "weaver_installer.yml",
            ["installer.delete", "installer.post", "installer.post"],
        ),
        ("clinic_fax.yml", ["web.post"]),
        (
            "assemblyline_sharing.yml",
            ["send_sms", "send_sms", "send_email", "send_email"],
        ),
        ("assemblyline_court_email.yml", []),
        ("assemblyline_reminders.yml", []),
    ],
)
def test_real_interview_guard_classification_and_locations(filename, expected_calls):
    source = (FIXTURES / filename).read_text()
    findings = task_findings(source)
    assert [finding.context["call_name"] for finding in findings] == expected_calls
    # Pin findings to the opening call, including multiline calls inside try/if.
    lines = source.splitlines()
    for finding in findings:
        assert f"{finding.context['call_name']}(" in lines[finding.line_number - 1]


def guard_code_blocks(source: str, task: str) -> str:
    """Synthetic counterpart: preserve real block bodies under a task guard.

    This tests guard recognition, not a proposed complete production fix. Task
    identity and successful completion still require application-specific design.
    """
    result = []
    inside_code = False
    for line in source.splitlines():
        if line and not line[0].isspace():
            inside_code = False
        result.append(("  " if inside_code and line else "") + line)
        if line == "code: |":
            result.append(f"  if task_not_yet_performed({task!r}):")
            inside_code = True
    return "\n".join(result) + "\n"


@pytest.mark.parametrize(
    "filename, task",
    [("weaver_installer.yml", "install package"), ("clinic_fax.yml", "fax")],
)
def test_guarded_counterpart_of_real_daweb_writes(filename, task):
    source = (FIXTURES / filename).read_text()
    assert task_findings(source)
    assert task_findings(guard_code_blocks(source, task)) == []


def test_weaver_task_keyword_must_match_the_controlling_guard():
    source = (FIXTURES / "weaver_installer.yml").read_text()
    guarded = guard_code_blocks(source, "unrelated task")
    findings = task_findings(guarded)
    # Only the package POST has an explicit task; cache clearing and deletion
    # have no task argument to compare against the enclosing guard.
    assert [finding.context["call_name"] for finding in findings] == ["installer.post"]
    assert 'task="install package"' in guarded.splitlines()[findings[0].line_number - 1]
