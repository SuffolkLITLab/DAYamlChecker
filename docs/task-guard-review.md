# Review the task-guard warning (#108)

WG125 runs by default on top-level `code` and `validation code` strings. It warns
on direct `send_email` / `send_sms` calls and recognized requests/httpx writes
without a controlling task guard. Run
`PYTHONPATH=src python -m pytest -q tests/test_task_guards.py` to try the paired
examples, including branch, task-name, source-location, and suppression tests.

## Decision table

| Example | WG125? | Why |
| --- | --- | --- |
| `send_email(to=recipient)` | Yes | No task guard |
| `send_email(task="email", to=recipient)` | Yes | A task keyword does not guard execution |
| Call inside `if task_not_yet_performed("email"):` with `task="email"` | No | Matching guard dominates the call |
| Call inside `if ready and task_not_yet_performed("email"):` | No | Both conditions must be true |
| Call inside `if ready or task_not_yet_performed("email"):` | Yes | `ready` can bypass the guard |
| `task_not_yet_performed("email") and send_email(task="email")` | No | Short-circuit guard is evaluated first |
| Call before the guard, after its block, or in its `else` | Yes | Guard does not protect this call |
| Guard task `"other"`, send task `"email"` | Yes | Task keys differ |
| `if not task_performed("email"):` | No | Equivalent negative task check |
| `requests.post(url, json=payload)` | Yes | Potentially repeated external write |
| `requests.get(url)` | No | Read-only method; may be expensive but not the hazard targeted here |
| `cache.delete(key)` | No | An arbitrary method name is insufficient evidence of an API call |
| `x.send_email(...)` | No | Application object methods are outside the recognized call set |

## Messaging: warn / don't warn

```yaml
code: |
  sent = send_email(to=recipient, template=message)  # warns
---
code: |
  if task_not_yet_performed("receipt"):
    sent = send_email(to=recipient, template=message, task="receipt")
```

The second block does not warn. Guard and task arguments can also use the same
variable or structurally identical f-string. If a messaging call specifies a
`task=`, it must match a controlling guard. Without `task=`, any recognized task
guard is accepted, since the code may explicitly record success later.

## API calls: warn / don't warn

```yaml
code: |
  response = requests.post(endpoint, json=payload)  # warns
---
code: |
  if task_not_yet_performed("submit"):
    response = requests.post(endpoint, json=payload)
    response.raise_for_status()
    mark_task_as_performed("submit")
```

Recognition covers `requests` / `httpx` `post`, `put`, `patch`, `delete`, and
`request` unless its literal method is GET/HEAD/OPTIONS. Imports and aliases in
the same Python block are recognized. Unknown methods passed to `request` warn.

## Real repository cases to judge

All sources below are pinned to AssemblyLine commit
`fdc7c6e9355e7433e9acb8521a6e3202dc39759e`.

- [al_reminders.yml](https://github.com/SuffolkLITLab/docassemble-AssemblyLine/blob/fdc7c6e9355e7433e9acb8521a6e3202dc39759e/docassemble/AssemblyLine/data/questions/al_reminders.yml): nested guards, `and`, dynamic task names, and calls inside `if not send_email(...)`. Expected: no WG125.
- [al_code.yml](https://github.com/SuffolkLITLab/docassemble-AssemblyLine/blob/fdc7c6e9355e7433e9acb8521a6e3202dc39759e/docassemble/AssemblyLine/data/questions/al_code.yml): court-email and signature-SMS task guards. Expected: no WG125.
- [al_visual.yml](https://github.com/SuffolkLITLab/docassemble-AssemblyLine/blob/fdc7c6e9355e7433e9acb8521a6e3202dc39759e/docassemble/AssemblyLine/data/questions/al_visual.yml): four direct messaging calls in the share/tell-a-friend flow lack task guards. Expected: four WG125 warnings. This is a review candidate, not a confirmed defect: decide whether retries or deliberate repeated sharing require a per-action task key or suppression.
- [al_document.yml](https://github.com/SuffolkLITLab/docassemble-AssemblyLine/blob/fdc7c6e9355e7433e9acb8521a6e3202dc39759e/docassemble/AssemblyLine/data/questions/al_document.yml): explicit send actions call `x.send_email`. Expected: no WG125, because object wrappers are not inferred. This is a known coverage boundary, not proof those calls are guarded.

## Limits and review choices

This is a local syntactic check, not a proof of exactly-once delivery. It does not
verify successful task completion, model concurrency, follow wrappers or function
calls, infer session/client objects, or track aliases defined in another block.
A function body is checked without inheriting the guard around its definition.
Early-return guards, guard aliases, and comprehension filters are not proven;
those cases may warn even if safe. Aliased/redefined task functions and imported
helper shadowing are not resolved. Guard expressions and task keys are compared
syntactically, not by evaluating Python.

Review especially: should GET calls be included, should known object wrappers
be recognized, and should intentionally repeatable event actions have a special
exception? The current rule does not exempt `event` or `mandatory` blocks.

Suppress a deliberate repeat with `# no-dayc: WG125` on the call's opening line,
or `# no-dayc-block: WG125` for the YAML block. No automatic guard is inserted:
task identity, success criteria, and whether repetition is intentional need a
human decision. See docassemble's [task documentation](https://docassemble.org/docs/functions.html#task_not_yet_performed).
