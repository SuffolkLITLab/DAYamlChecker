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


@pytest.mark.parametrize(
    "code",
    [
        'web = DAWeb(base_url=url)\nweb.post("faxes", data=payload)',
        'web = DAWeb.using(base_url=url)\nweb.delete("package")',
        "from docassemble.base.util import DAWeb as Web\nweb = Web()\nweb.put(url)",
        "DAWeb().patch(url)",
        "session = requests.Session()\nsession.post(url)",
        "with httpx.Client() as client:\n    client.post(url)",
        'with requests.Session() as session:\n    session.request("POST", url)',
        "send_fax(recipient, document)",
        "create_session(interview_filename)",
        "from docassemble.base.util import send_fax as fax\nfax(recipient, document)",
    ],
)
def test_additional_known_effects_warn(code):
    assert len(find_unguarded_calls(code)) == 1


@pytest.mark.parametrize(
    "code",
    [
        'web = DAWeb()\nweb.get("status")',
        'with requests.Session() as session:\n    session.request("GET", url)',
        "client = httpx.Client()\nclient.head(url)",
        "web = DAWeb()\nweb = cache\nweb.delete(key)",
        "web = DAWeb()\nif ready:\n    web = cache\nweb.delete(key)",
        "web = DAWeb()\ndef remove(web):\n    web.delete(key)",
        "web = DAWeb()\ndef remove():\n    web = cache\n    web.delete(key)",
        "if ready:\n    web = DAWeb()\nweb.delete(key)",
        "store_variables_snapshot(data=stats)",
        'background_action("list_fonts")',
        "get_session_variables(filename, session_id)",
        "cache.post(key)",
        'if task_not_yet_performed("fax"):\n    send_fax(recipient, document)',
        'if task_not_yet_performed("session"):\n    create_session(filename)',
    ],
)
def test_read_only_unknown_or_guarded_effects_do_not_warn(code):
    assert find_unguarded_calls(code) == []


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_daweb_task_must_match_guard(method):
    code = f'if task_not_yet_performed("fax"):\n    web.{method}(url, task="fax")'
    assert find_unguarded_calls(code, daweb_names={"web"}) == []
    assert (
        len(
            find_unguarded_calls(
                code.replace('task="fax"', 'task="other"'), daweb_names={"web"}
            )
        )
        == 1
    )
    assert (
        len(find_unguarded_calls(f'web.{method}(url, task="fax")', daweb_names={"web"}))
        == 1
    )


def test_daweb_declarations_apply_across_yaml_blocks_in_either_order():
    declarations = "objects:\n  - installer: DAWeb.using(base_url=api_url)\n"
    code = 'code: |\n  installer.post("package", task="install")\n  installer.get("status")\n'
    for source, line in [
        (declarations + "---\n" + code, 5),
        (code + "---\n" + declarations, 2),
    ]:
        findings = [f for f in find_errors_from_string(source) if f.code == "WG125"]
        assert [f.line_number for f in findings] == [line]


def test_generic_daweb_is_scoped_to_its_block():
    source = (
        "generic object: DAWeb\ncode: |\n  x.post(url)\n---\ncode: |\n  x.post(url)\n"
    )
    assert [
        f.line_number for f in find_errors_from_string(source) if f.code == "WG125"
    ] == [3]


def test_conflicting_or_unknown_object_types_do_not_infer_daweb():
    for declarations in [
        "  - web: DADict",
        "  - web: CustomAPI",
        "  - web: DAWeb\n  - web: DADict",
    ]:
        source = f"objects:\n{declarations}\n---\ncode: |\n  web.delete(key)\n"
        assert not [f for f in find_errors_from_string(source) if f.code == "WG125"]


def test_daweb_suppression_and_malformed_code():
    source = (
        "objects:\n  - web: DAWeb\n---\ncode: |\n  web.post(url) # no-dayc: WG125\n"
    )
    assert not [f for f in find_errors_from_string(source) if f.code == "WG125"]
    source = source.replace("web.post(url) # no-dayc: WG125", "web.post(")
    assert not [f for f in find_errors_from_string(source) if f.code == "WG125"]


def test_loop_target_masks_declared_web_object():
    assert (
        find_unguarded_calls(
            "for web in caches:\n    web.delete(key)", daweb_names={"web"}
        )
        == []
    )


def test_context_body_reassignment_invalidates_receiver():
    assert (
        find_unguarded_calls(
            "with lock:\n    web = cache\nweb.delete(key)", daweb_names={"web"}
        )
        == []
    )


def test_async_http_client_write():
    code = "async def submit():\n    async with httpx.AsyncClient() as client:\n        await client.post(url)"
    assert find_unguarded_calls(code) == [(3, "client.post")]
