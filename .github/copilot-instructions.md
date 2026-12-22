# Project coding conventions

Rules for all Python in this repository: every function does one thing, every
docstring follows one format, and every constant states its business use case
and lives in the right module. The style sample is
[examples/example_manager.py](examples/example_manager.py), and the rules are
checked by [scripts/check_conventions.py](scripts/check_conventions.py).

## One function, one responsibility

- A function does exactly one thing. If its purpose needs "and" to describe,
  split it.
- A **class** may group many small methods; each method still does one thing.
  The exception applies to classes, never to functions.
- Split by axis of change: validation, computation, persistence, presentation.
  Do not split into a thin delegation or into a helper that needs five
  parameters — pick a better seam instead.
- Keep `surebet/` pure (`Decimal` math, no I/O) and all network and file I/O in
  `scrap_providers/`. Never mix them in one function.
- Signals worth splitting: over ~12 statements, over ~40 lines, more than three
  indentation levels, or a block whose extracted name already explains a step.

## Docstring format

Use the NumPy-style sections, in this order: `Parameters`, `Returns`, `Raises`,
`Note`. Each header is followed by a line of dashes exactly as long as the
header word. The summary starts on the line after the opening `"""` and ends
with a period.

```python
def insert_text(self, document_id, text):
    """
    Insert text at the beginning of a Google Docs document.

    Parameters
    ----------
    document_id : str
        Unique identifier of the document.
    text : str
        Text to insert.

    Returns
    -------
    bool
        True if the operation completes successfully.

    Raises
    ------
    googleapiclient.errors.HttpError
        If the API request fails or the document cannot be edited.

    Note
    ----
    Google Docs uses index 1 as the beginning of the document
    body. Insertion can fail if the document structure does
    not permit the requested operation.
    """
```

- Document only what applies; never leave an empty section.
- Parameters in signature order as `name : type`, matching the annotations.
  Never document `self` or `cls`.
- An `__init__` whose parameters are already documented in the class docstring's
  `Parameters` section needs no docstring of its own.
- `Note` carries constraints that are not obvious from the body.

## Constants and their business use case

- Every public module-level constant (UPPER_CASE, no leading underscore) states
  in a comment block directly above it: what it is, the business rule or use
  case it serves, and its units or format. A blank line between the comment and
  the constant detaches the comment; a comment on a previous statement never
  documents the next one.
- Provider-specific constants stay in the provider package
  (`scrap_providers/<provider>/`): URLs, selectors, excluded tabs, tab-to-sport
  maps, market names, selection orders.
- Constants two providers need go in the common module
  `scrap_providers/models.py`, under its `Common constants` section, and
  providers import them. Never redeclare a common constant in a provider.
- The same name with the same value in two providers must be hoisted to the
  common module; the same name with different values is legitimate and stays
  provider-local.
- Do not inline a literal that carries business meaning: `index 1`, `45_000`,
  `"jsonl"`, `{"Casino", "Directo"}` are named constants.
- A trailing comment on the assignment line counts for short, obvious values,
  and one block above a run of constants with no blank line between them
  documents the whole run — that is how `FORMAT_JSONL` and `FORMAT_CSV` share a
  single block.

## Checklist before you report work as done

- [ ] Every function and method you added or changed does exactly one thing.
- [ ] Every such function and method has a docstring in the format above, with
      the header dashes matching the header length.
- [ ] Every parameter appears in `Parameters`, in signature order.
- [ ] Every raised exception appears in `Raises`, and non-obvious constraints
      are in `Note`.
- [ ] Every constant you added or changed documents what it is, the business
      rule it serves, and its units or format, directly above the assignment.
- [ ] Every constant sits in the right module: provider-specific in the
      provider, shared in the common module, imported rather than restated.
- [ ] No literal with business meaning is left inline at its point of use.
- [ ] Type hints on parameters and return values are present and match the
      documented types.
- [ ] The convention checker passes on the files you touched.

## Scope

Apply these rules to code you add or change. Do not rewrite documentation, add
comments to constants, or split functions you did not otherwise touch, and do
not reformat unrelated lines. When your change makes an existing docstring or
comment wrong, fix that one.

## Commands

```powershell
# Convention checker (prints path:line: rule: message, exits 1 on findings).
# Point it at the whole provider package so shared constants can be compared.
& .\.venv\Scripts\python.exe .github\scripts\check_conventions.py scrap_providers surebet

# Offline tests
& .\.venv\Scripts\python.exe -m unittest discover -s scrap_providers\tests -v
& .\.venv\Scripts\python.exe -m unittest discover -s surebet\tests -v
```

The checker is a filter, not a verdict: it cannot detect a function that does two
things while staying short, so read the code for the first rule as well.
