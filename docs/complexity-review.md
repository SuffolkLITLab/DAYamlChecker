# Review the complexity checks (#93)

Broad advice requires `--complexity`. WG124 (shadowing a common helper) runs by
default. All are suppressible warnings, not proof that an interview is broken.
Run `PYTHONPATH=src python -m pytest -q tests/test_complexity.py` to exercise the
positive and negative examples. These tests are intended as editable review cases.

## Decision table

| Check | Warn | No warning | Judgment to review |
| --- | --- | --- | --- |
| WG314, opt-in | One locally declared `Individual` named `client`, plus `generic object: Individual` | Two instances; an indexed declaration; `x[i]` pattern; a collection with `object_type=Individual`; no local instance information | Is a single local instance enough evidence to suggest a concrete target? Imported objects and subclass relationships are not resolved. |
| WG315, opt-in | Question-level `if`, `need`, `sets`, `undefine`, or `reconsider` | Field-level `show if`; `depends on`; `sets` with generated `fields: - code:`; `need` on a review screen; `False` | Are the modifier list and exceptions right? No warning is added for ordinary display modifiers. |
| WG316, opt-in | Nonempty question-level `validation code` | Per-field `validate`, `min`, `max`, etc. | This deliberately includes legitimate cross-field checks and type updates as review prompts. Is that useful or too noisy? |
| WG124, default | Interview-scope binding named `comma_and_list`, `comma_list`, `list`, `str`, `dict`, or `set` | Calling a helper; a function-local variable; a class method; comprehension-local variables | Is this small name list appropriate? It does not infer that a differently named helper duplicates an existing function. |

## Generic object: warn / don't warn

With `--complexity`, this produces WG314:

```yaml
objects:
  - client: Individual
---
generic object: Individual
question: Name
fields:
  - Name: x.name.first
```

Add `- opponent: Individual` to `objects` and WG314 goes away. A reusable indexed
pattern (`x[i]`) or an object declared inside a generic block (such as
`x.service_address: ALAddress`) also does not warn. `ALPeopleList` counts as reuse of
`ALIndividual`, and `IndividualList` as reuse of `Individual`. Custom collection
classes and inheritance are not resolved. The message explicitly says *locally*
and leaves room for reuse outside this file.

## Question modifier: warn / don't warn

`if: client.is_eligible` on a question gets WG315. A field's
`show if: client.is_eligible` does not. These documented patterns also do not:

```yaml
question: Names
fields:
  - code: users.name_fields()
sets: users.name
---
question: Review
review:
  - Edit name: users[0].name.first
need: summary_template
```

## Validation: warn / don't warn

This gets WG316 only when explicitly reviewing complexity. It may be justified:

```yaml
question: Dates
fields:
  - Start: start
  - End: end
validation code: |
  if end < start:
    validation_error("End must follow start", field="end")
```

A single field with `min: 0` or `validate: my_validator` does not get WG316.
The suggestion preserves cross-field validation and necessary `DAUndefined` type
updates; it does not propose moving all validation into interview-order code.

## Helper shadowing: warn / don't warn

```yaml
code: |
  def comma_and_list(items):  # WG124; existing WG123 also applies
    return ", ".join(items)
---
code: |
  names_text = comma_and_list(names)  # no WG124
```

WG124 is anchored to the Python directive, so inline suppression belongs on
`code: | # no-dayc: WG124`; block suppression also works. No automatic rewrite is
provided: renaming shared variables or helpers requires understanding callers.

## Evidence from Suffolk LIT Lab

The [AssemblyLine style guide](https://github.com/SuffolkLITLab/AssemblyLine-docs/blob/502cc04f46796b4508b660d3f51b32e514bc83ee/docs/coding_style/yaml_dynamic.md)
explains the validation and modifier advice and its exceptions.
The [baseline question library](https://github.com/SuffolkLITLab/docassemble-AssemblyLine/blob/fdc7c6e9355e7433e9acb8521a6e3202dc39759e/docassemble/AssemblyLine/data/questions/ql_baseline.yml)
contains one explicit `plaintiff: ALIndividual` alongside many `ALPeopleList`
instances. It is an important negative case: those list elements make its generic
`ALIndividual` questions reusable. The checker accounts for this instead of
reporting each question as single-use.

These are bounded local heuristics. No imported interview files are fetched and
no Python is executed to infer types. Review the examples before broadening them.

A scan of `al_code.yml`, `al_document.yml`, `al_reminders.yml`, `al_visual.yml`,
and `ql_baseline.yml` at that commit found no WG314 or WG124 warnings. With
`--complexity`, `ql_baseline.yml` produced 10 WG316 validation-review prompts and
3 WG315 modifier-review prompts; the other four files produced none of these
new complexity findings. That review volume is intentional and worth judging.
