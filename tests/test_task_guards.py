import pytest

from dayamlchecker.task_guards import find_unguarded_calls
from dayamlchecker.yaml_structure import find_errors_from_string


@pytest.mark.parametrize(
    "code",
    [
        "send_email(to=recipient)",
        'send_sms(task="sms", to=recipient)',
        "requests.post(url, json=payload)",
        "import httpx as http\nhttp.delete(url)",
        "from requests import post as submit\nsubmit(url)",
        'requests.request("POST", url)',
        "httpx.request(method=method, url=url)",
        'if task_not_yet_performed("other"):\n    send_email(task="email")',
        'if task_not_yet_performed("email") or override:\n    send_email(task="email")',
        'if not task_not_yet_performed("email"):\n    send_email()',
        'if task_not_yet_performed("email"):\n    pass\nsend_email()',
        'if task_not_yet_performed("email"):\n    pass\nelse:\n    send_email()',
        'send_email() and task_not_yet_performed("email")',
        'if task_not_yet_performed("email"):\n    def later():\n        send_email()',
        '# task_not_yet_performed("email")\nsend_email()',
    ],
)
def test_warn(code):
    assert len(find_unguarded_calls(code)) == 1


@pytest.mark.parametrize(
    "code",
    [
        'if task_not_yet_performed("email"):\n    send_email(task="email")',
        'if wants_email and task_not_yet_performed("email"):\n    if recipient:\n        send_email(task="email")',
        'if task_performed("email"):\n    pass\nelse:\n    send_email(task="email")',
        'if not task_performed("email"):\n    send_email(task="email")',
        'task_not_yet_performed("email") and send_email(task="email")',
        'task_performed("email") or send_email(task="email")',
        'send_email() if task_not_yet_performed("email") else None',
        'if task_not_yet_performed("submit"):\n    requests.post(url)\n    mark_task_as_performed("submit")',
        'for reminder in reminders:\n    if wants_sms and task_not_yet_performed(f"{reminder}_sms"):\n        if not send_sms(task=f"{reminder}_sms"):\n            log("failed")',
        "requests.get(url)",
        "httpx.head(url)",
        'requests.request("GET", url)',
        "local_cache.delete(key)",
        "post(url)",
        'text = "send_email()"',
        "send_email(",
    ],
)
def test_no_warning(code):
    assert find_unguarded_calls(code) == []


def test_yaml_locations_multiple_documents_and_suppression():
    source = (
        "comment: First\n---\ncode: |\n  send_email()\n  send_sms()  # no-dayc: WG125\n"
    )
    findings = [f for f in find_errors_from_string(source) if f.code == "WG125"]
    assert [(f.line_number, f.severity) for f in findings] == [(4, "warning")]
    assert not [
        f
        for f in find_errors_from_string(
            source.replace("code: |", "# no-dayc-block: WG125\ncode: |")
        )
        if f.code == "WG125"
    ]


@pytest.mark.parametrize("key", ["code", "Code", "validation code"])
def test_yaml_integration(key):
    assert any(
        f.code == "WG125"
        for f in find_errors_from_string(f"{key}: |\n  send_email()\n")
    )
