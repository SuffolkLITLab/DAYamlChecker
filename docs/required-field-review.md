# Review removal of WA525 (#107)

The old rule warned for `required: True` unless the author manually wrote
“required” or `*` in the field label, hint, or help. Omitting `required` bypassed
the rule even though it has the same runtime behavior. Docassemble supplies its
own required-field indicators, so YAML label text cannot establish their absence.

| Field configuration | Before | After |
| --- | --- | --- |
| `- Email: email` | No WA525 | No WA525 |
| Same field plus `required: True` | WA525 | No WA525 |
| Same field plus `required: False` | No WA525 | No WA525 |
| Same field plus `required: wants_email` | Could warn based on truthiness | No WA525 |
| Missing label, generic validation error | Other accessibility findings | Other accessibility findings remain |

Run `PYTHONPATH=src python -m pytest -q tests/test_required_fields.py`.
The message identifier stays reserved so existing integrations and suppression
lists remain compatible. This retires the check rather than expanding it to every
implicitly required field. Actual rendered accessibility remains a browser review
concern.

References: [docassemble required fields](https://docassemble.org/docs/fields.html#required)
and [AssemblyLine advice on validation](https://github.com/SuffolkLITLab/AssemblyLine-docs/blob/502cc04f46796b4508b660d3f51b32e514bc83ee/docs/coding_style/yaml_dynamic.md).
