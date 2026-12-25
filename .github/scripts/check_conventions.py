"""Static checks for this repository's Python coding conventions.

Usage
-----
    python check_conventions.py <path> [<path> ...]

Each finding prints as ``path:line: rule: message`` and the process exits with
status 1 when at least one finding is reported.

Note
----
The checks are a filter, not a verdict. They cover the docstring contract and
rough size limits; a short function that still performs two different tasks is
not detectable statically and must be read for manually.
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from pathlib import Path
from typing import Iterator, NamedTuple, Sequence

# Order and names of the docstring sections, from the top of a docstring down.
SECTION_ORDER: tuple[str, ...] = ("Parameters", "Returns", "Raises", "Note")

# Directory names never entered when a target directory is scanned.
SKIP_DIRECTORIES = frozenset(
    {
        ".git",
        ".hg",
        ".venv",
        ".mypy_cache",
        ".ruff_cache",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
        "venv",
    }
)

# Statement count above which a function is reported as worth splitting.
MAX_STATEMENTS = 12

# Indentation levels above which a function is reported as worth splitting.
MAX_INDENT_LEVELS = 3

# Words a documenting comment must contain: what the constant is plus its use.
MIN_CONSTANT_WORDS = 3

# Package whose direct subpackages are providers, each owning its own constants.
PROVIDER_ROOT = "scrap_providers"

# Module that holds the constants several providers need, so none redeclares them.
COMMON_MODULE = str(Path(PROVIDER_ROOT) / "models.py")

# Directories under PROVIDER_ROOT that hold no provider constants.
NON_PROVIDER_DIRECTORIES = frozenset({"tests", "auxiliar_functions", "common_functions"})

_ENTRY_RE = re.compile(r"^(?P<name>\*{0,2}[A-Za-z_]\w*)\s*:\s*(?P<type>\S.*)$")
_NAME_RE = re.compile(r"^[A-Za-z_][\w.]*$")
_DASHES_RE = re.compile(r"^-+$")
_INSTANCE_PARAMETERS = frozenset({"self", "cls"})


class Finding(NamedTuple):
    """
    One convention violation.

    Parameters
    ----------
    path : str
        File the violation was found in.
    line : int
        1-based source line of the violation.
    rule : str
        Short identifier of the broken rule, such as ``missing-docstring``.
    message : str
        What is wrong and what to do about it.

    Note
    ----
    Findings never carry a fix: the checker reports, the author edits.
    """

    path: str
    line: int
    rule: str
    message: str


class Section(NamedTuple):
    """
    One parsed docstring section.

    Parameters
    ----------
    name : str
        Section header, for example ``Parameters``.
    line_index : int
        0-based offset of the header line inside the docstring.
    entries : dict[str, str]
        Documented ``name : type`` entries, in body order.
    lines : tuple[str, ...]
        Raw body lines between the header and the next section.

    Note
    ----
    The dashes line is consumed while parsing and is not part of the body.
    """

    name: str
    line_index: int
    entries: dict[str, str]
    lines: tuple[str, ...]


class ParsedDocstring(NamedTuple):
    """
    Structured view of one docstring.

    Parameters
    ----------
    lines : tuple[str, ...]
        Docstring split into lines.
    sections : tuple[Section, ...]
        Sections in the order they appear in the docstring.

    Note
    ----
    Lines are kept raw so spacing problems can still be reported.
    """

    lines: tuple[str, ...]
    sections: tuple[Section, ...]


def iter_python_files(paths: Sequence[str]) -> list[Path]:
    """
    Expand supplied files and directories into Python files.

    Parameters
    ----------
    paths : Sequence[str]
        Files or directories to inspect.

    Returns
    -------
    list[Path]
        Existing Python files, sorted and deduplicated.

    Raises
    ------
    FileNotFoundError
        If a supplied path does not exist.
    """
    found: set[Path] = set()
    for raw in paths:
        target = Path(raw)
        if not target.exists():
            raise FileNotFoundError(f"Path does not exist: {raw}")
        found.update(_python_files_under(target))
    return sorted(found)


def _python_files_under(target: Path) -> set[Path]:
    """
    Collect the Python files reachable from one supplied path.

    Parameters
    ----------
    target : Path
        File or directory to expand.

    Returns
    -------
    set[Path]
        The file itself when it is a file, otherwise every Python file found
        below the directory.

    Note
    ----
    Directories that are not source, such as ``.venv`` and ``__pycache__``, are
    never entered.
    """
    if target.is_file():
        return {target}
    return {
        candidate
        for candidate in target.rglob("*.py")
        if not any(part in SKIP_DIRECTORIES for part in candidate.parts)
    }


class Comment(NamedTuple):
    """
    One source comment, indexed by the line it starts on.

    Parameters
    ----------
    row : int
        1-based line the comment starts on.
    text : str
        Comment text, without the leading ``#``.
    standalone : bool
        True when the comment is the first non-whitespace text on its line.

    Note
    ----
    A standalone comment documents what follows; a trailing comment documents
    the line it sits on.
    """

    row: int
    text: str
    standalone: bool


class Constant(NamedTuple):
    """
    One public module-level constant declaration.

    Parameters
    ----------
    name : str
        Constant name: uppercase, without a leading underscore.
    file : str
        Display path of the module that declares it.
    provider : str | None
        Provider directory under PROVIDER_ROOT, or None outside one.
    line : int
        1-based line of the assignment.
    end_line : int
        1-based line the assignment ends on, which differs from ``line`` when
        the value spans several lines.
    literal : str | None
        ``repr`` of the assigned literal, or None when the value is computed.

    Note
    ----
    Only literal values can be compared across modules, so a computed value
    never triggers the shared-constant check.
    """

    name: str
    file: str
    provider: str | None
    line: int
    end_line: int
    literal: str | None


class FileResult(NamedTuple):
    """
    Outcome of checking one module.

    Parameters
    ----------
    findings : list[Finding]
        Every violation found in the file.
    constants : list[Constant]
        Public module-level constants of the file, for the cross-file checks.

    Note
    ----
    Constants are returned instead of parsed twice, so provider placement costs
    one pass over each file.
    """

    findings: list[Finding]
    constants: list[Constant]


def parse_docstring(docstring: str) -> ParsedDocstring:
    """
    Parse a docstring into its lines and sections.

    Parameters
    ----------
    docstring : str
        Raw docstring text, without the surrounding quotes.

    Returns
    -------
    ParsedDocstring
        Lines of the docstring plus every section found in it.

    Note
    ----
    Undersized or oversized dashes lines are still treated as section headers,
    so that the following section check can report the mismatch.
    """
    lines = tuple(docstring.splitlines())
    sections: list[Section] = []

    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped not in SECTION_ORDER:
            continue
        body = _section_body(lines, index)
        sections.append(
            Section(
                name=stripped,
                line_index=index,
                entries=_section_entries(stripped, body),
                lines=body,
            )
        )

    return ParsedDocstring(lines=lines, sections=tuple(sections))


def _section_body(lines: tuple[str, ...], header_index: int) -> tuple[str, ...]:
    """
    Collect the lines that belong to one section body.

    Parameters
    ----------
    lines : tuple[str, ...]
        All docstring lines.
    header_index : int
        0-based offset of the section header.

    Returns
    -------
    tuple[str, ...]
        Body lines up to the next section header.

    Note
    ----
    The dashes line right after the header is skipped, as is the blank line
    that follows it when one is present.
    """
    start = header_index + 2
    if start < len(lines) and not lines[start].strip():
        start += 1

    body: list[str] = []
    for line in lines[start:]:
        if line.strip() in SECTION_ORDER:
            break
        body.append(line)
    return tuple(body)


def _section_entries(name: str, body: Sequence[str]) -> dict[str, str]:
    """
    Read the entries of one section body.

    Parameters
    ----------
    name : str
        Section header, which decides the entry syntax.
    body : Sequence[str]
        Raw lines of the section body.

    Returns
    -------
    dict[str, str]
        Entry name mapped to its documented type, empty for names that carry
        no type.

    Note
    ----
    Parameters and Returns use ``name : type`` lines, while Raises lists the
    exception name alone, as in ``googleapiclient.errors.HttpError``.
    """
    if name == "Raises":
        return extract_name_entries(body)
    return extract_typed_entries(body)


def extract_typed_entries(body: Sequence[str]) -> dict[str, str]:
    """
    Read ``name : type`` entries from a section body.

    Parameters
    ----------
    body : Sequence[str]
        Raw lines of a section body.

    Returns
    -------
    dict[str, str]
        Entry name mapped to its documented type, in body order.

    Note
    ----
    Only lines at the body's minimum indentation are considered, so that
    indented description lines cannot be mistaken for entries.
    """
    indent = _base_indent(body)
    if indent is None:
        return {}

    entries: dict[str, str] = {}
    for line in body:
        if len(line) - len(line.lstrip()) != indent:
            continue
        match = _ENTRY_RE.match(line.strip())
        if match:
            entries.setdefault(match.group("name"), match.group("type").strip())
    return entries


def extract_name_entries(body: Sequence[str]) -> dict[str, str]:
    """
    Read bare names from a section body.

    Parameters
    ----------
    body : Sequence[str]
        Raw lines of a section body.

    Returns
    -------
    dict[str, str]
        Each documented name mapped to an empty string, in body order.

    Note
    ----
    Used for Raises sections, where entries are exception names without a type.
    """
    indent = _base_indent(body)
    if indent is None:
        return {}

    names = [
        line.strip()
        for line in body
        if len(line) - len(line.lstrip()) == indent and _NAME_RE.match(line.strip())
    ]
    return {name: "" for name in names}


def _base_indent(body: Sequence[str]) -> int | None:
    """
    Find the indentation of a section's entry lines.

    Parameters
    ----------
    body : Sequence[str]
        Raw lines of a section body.

    Returns
    -------
    int | None
        Indentation shared by the entry lines, or None when the body is blank.

    Note
    ----
    Entries sit at the shallowest indentation of the section, so the minimum is
    the entry level.
    """
    indents = [len(line) - len(line.lstrip()) for line in body if line.strip()]
    return min(indents) if indents else None


class FunctionContext(NamedTuple):
    """
    One function together with its place in the module.

    Parameters
    ----------
    func : ast.FunctionDef | ast.AsyncFunctionDef
        Function or method to check.
    class_docstring : str | None
        Raw docstring of the enclosing class, or None for module-level
        functions.
    is_method : bool
        True when the function is a direct member of a class.

    Note
    ----
    ``is_method`` decides whether a leading ``self`` or ``cls`` is the instance
    argument rather than a documented parameter. The class docstring matters
    only for ``__init__``, which may document its parameters there instead of a
    docstring of its own.
    """

    func: ast.FunctionDef | ast.AsyncFunctionDef
    class_docstring: str | None
    is_method: bool


def collect_functions(tree: ast.Module) -> list[FunctionContext]:
    """
    Collect every function and method defined in a module.

    Parameters
    ----------
    tree : ast.Module
        Parsed module source.

    Returns
    -------
    list[FunctionContext]
        Functions and methods in source order, each with the docstring of its
        enclosing class and whether it is a method.

    Note
    ----
    Lambdas are not returned: they cannot carry a docstring.
    """
    class_docstrings = _class_docstrings(tree)
    return [
        FunctionContext(
            func=node,
            class_docstring=class_docstrings.get(id(node)),
            is_method=id(node) in class_docstrings,
        )
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _class_docstrings(tree: ast.Module) -> dict[int, str | None]:
    """
    Map direct class members to their class docstring.

    Parameters
    ----------
    tree : ast.Module
        Parsed module source.

    Returns
    -------
    dict[int, str | None]
        Identity of each direct class member mapped to its class docstring.

    Note
    ----
    identity keys keep the mapping valid for nodes without a defined
    ``__eq__``.
    """
    mapping: dict[int, str | None] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            mapping.update(_documented_class_members(node))
    return mapping


def _documented_class_members(cls: ast.ClassDef) -> dict[int, str | None]:
    """
    Map the direct function members of one class to its docstring.

    Parameters
    ----------
    cls : ast.ClassDef
        Class whose members to collect.

    Returns
    -------
    dict[int, str | None]
        Identity of each direct function member mapped to the class docstring.

    Note
    ----
    Only direct members are mapped, so a nested class keeps its own docstring.
    """
    docstring = ast.get_docstring(cls, clean=False)
    return {
        id(member): docstring
        for member in cls.body
        if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def check_function(context: FunctionContext, path: str) -> list[Finding]:
    """
    Check one function against the repository conventions.

    Parameters
    ----------
    context : FunctionContext
        Function node plus the docstring of its enclosing class, if any.
    path : str
        Display path of the file that holds the function.

    Returns
    -------
    list[Finding]
        Every violation found in the function, empty when it is clean.

    Note
    ----
    Size findings are advisory: they point at functions worth splitting, and a
    long but genuinely single-purpose function can be left alone.
    """
    func = context.func
    docstring = ast.get_docstring(func, clean=False)
    if docstring is None:
        return _missing_docstring(path, context)

    body_line = func.body[0].lineno
    parsed = parse_docstring(docstring)
    findings = _check_summary(path, body_line, docstring)
    findings += check_docstring_sections(path, body_line, context, parsed)
    findings += check_size(path, func)
    return findings


def check_docstring_sections(
    path: str,
    body_line: int,
    context: FunctionContext,
    parsed: ParsedDocstring,
) -> list[Finding]:
    """
    Check every section of one docstring.

    Parameters
    ----------
    path : str
        Display path of the file that holds the docstring.
    body_line : int
        Source line of the docstring's opening quotes.
    context : FunctionContext
        Function whose docstring is checked, plus its class context.
    parsed : ParsedDocstring
        Parsed docstring to inspect.

    Returns
    -------
    list[Finding]
        Findings from the header, parameter, return, and raise checks.

    Note
    ----
    Split from ``check_function`` so each check stays a single-purpose step in
    the caller's story.
    """
    findings = check_sections(path, body_line, parsed)
    findings += check_parameters(path, body_line, context, parsed)
    findings += check_returns(path, body_line, context.func, parsed)
    findings += check_raises(path, body_line, context.func, parsed)
    return findings


def _missing_docstring(path: str, context: FunctionContext) -> list[Finding]:
    """
    Report a function that has no docstring.

    Parameters
    ----------
    path : str
        Display path of the file that holds the function.
    context : FunctionContext
        Function node plus the docstring of its enclosing class, if any.

    Returns
    -------
    list[Finding]
        One finding, or none when the constructor exception applies.

    Note
    ----
    An ``__init__`` that already documents all of its parameters in the class
    docstring's Parameters section is accepted without its own docstring.
    """
    if context.func.name == "__init__" and _class_documents_parameters(context):
        return []
    return [
        Finding(path, context.func.lineno, "missing-docstring", "add a docstring")
    ]


def _class_documents_parameters(context: FunctionContext) -> bool:
    """
    Tell whether the class docstring documents the constructor parameters.

    Parameters
    ----------
    context : FunctionContext
        Constructor node plus the docstring of its enclosing class, if any.

    Returns
    -------
    bool
        True when the class docstring has a Parameters section naming every
        constructor parameter.

    Note
    ----
    A constructor without parameters cannot borrow documentation this way.
    """
    names = parameter_names(context.func, context.is_method)
    if not names or context.class_docstring is None:
        return False

    parsed = parse_docstring(context.class_docstring)
    section = next((s for s in parsed.sections if s.name == "Parameters"), None)
    if section is None:
        return False
    return all(name in section.entries for name in names)


def _check_summary(path: str, body_line: int, docstring: str) -> list[Finding]:
    """
    Check the opening style and the summary line of a docstring.

    Parameters
    ----------
    path : str
        Display path of the file that holds the function.
    body_line : int
        Source line of the docstring's opening quotes.
    docstring : str
        Raw docstring text.

    Returns
    -------
    list[Finding]
        Spacing and summary findings, empty when the opening is well formed.

    Note
    ----
    The summary must sit on the line after the opening quotes and end with a
    period, as shown in the skill reference example.
    """
    findings: list[Finding] = []
    lines = docstring.splitlines()
    if lines and lines[0].strip():
        findings.append(
            Finding(
                path,
                body_line,
                "summary-own-line",
                "start the summary on the line after the opening quotes",
            )
        )
        return findings

    summary_index = 1 if len(lines) > 1 else 0
    summary = lines[summary_index].strip() if lines else ""
    if not summary:
        findings.append(Finding(path, body_line, "empty-summary", "add a summary line"))
    elif not summary.endswith("."):
        findings.append(
            Finding(
                path,
                body_line + summary_index,
                "summary-period",
                "end the summary line with a period",
            )
        )
    return findings


def check_sections(path: str, body_line: int, parsed: ParsedDocstring) -> list[Finding]:
    """
    Check the section headers of a docstring.

    Parameters
    ----------
    path : str
        Display path of the file that holds the docstring.
    body_line : int
        Source line of the docstring's opening quotes.
    parsed : ParsedDocstring
        Parsed docstring to inspect.

    Returns
    -------
    list[Finding]
        Header, underline, spacing, and ordering findings.

    Note
    ----
    Header order is fixed: Parameters, Returns, Raises, Note.
    """
    findings: list[Finding] = []
    order_indexes: list[int] = []

    for section in parsed.sections:
        findings += _check_header(path, body_line, parsed.lines, section)
        order_indexes.append(SECTION_ORDER.index(section.name))

    if order_indexes != sorted(order_indexes):
        findings.append(
            Finding(
                path,
                body_line,
                "section-order",
                f"sections must appear in the order {', '.join(SECTION_ORDER)}",
            )
        )
    return findings


def _check_header(
    path: str, body_line: int, lines: tuple[str, ...], section: Section
) -> list[Finding]:
    """
    Check one section header and its dashes line.

    Parameters
    ----------
    path : str
        Display path of the file that holds the docstring.
    body_line : int
        Source line of the docstring's opening quotes.
    lines : tuple[str, ...]
        All docstring lines.
    section : Section
        Section to inspect.

    Returns
    -------
    list[Finding]
        Findings for the header, empty when it is well formed.

    Note
    ----
    The dashes line must be exactly as long as its header word.
    """
    findings: list[Finding] = []
    index = section.line_index
    header_line = body_line + index

    if index > 0 and lines[index - 1].strip():
        findings.append(
            Finding(
                path,
                header_line,
                "section-spacing",
                "leave a blank line before a section header",
            )
        )

    underline = lines[index + 1].strip() if index + 1 < len(lines) else ""
    if not _DASHES_RE.match(underline) or len(underline) != len(section.name):
        findings.append(
            Finding(
                path,
                header_line + 1,
                "section-underline",
                f"underline {section.name} with exactly {len(section.name)} dashes",
            )
        )
    return findings


def check_parameters(
    path: str,
    body_line: int,
    context: FunctionContext,
    parsed: ParsedDocstring,
) -> list[Finding]:
    """
    Compare documented parameters with the signature.

    Parameters
    ----------
    path : str
        Display path of the file that holds the docstring.
    body_line : int
        Source line of the docstring's opening quotes.
    context : FunctionContext
        Function whose signature defines the parameters, plus its class
        context.
    parsed : ParsedDocstring
        Parsed docstring to inspect.

    Returns
    -------
    list[Finding]
        Missing, superfluous, or out-of-order parameter findings.

    Note
    ----
    The instance argument of a method is never documented, and positional-only,
    keyword-only, and variadic parameters are all listed the same way.
    """
    names = parameter_names(context.func, context.is_method)
    section = next((s for s in parsed.sections if s.name == "Parameters"), None)
    if section is None:
        return _missing_parameters_section(path, body_line, names)
    return _compare_parameter_names(
        path, body_line + section.line_index, names, section.entries
    )


def _missing_parameters_section(
    path: str, body_line: int, names: Sequence[str]
) -> list[Finding]:
    """
    Report a Parameters section that a function should have.

    Parameters
    ----------
    path : str
        Display path of the file that holds the function.
    body_line : int
        Source line of the docstring's opening quotes.
    names : Sequence[str]
        Documented parameters derived from the signature.

    Returns
    -------
    list[Finding]
        One finding when parameters exist, empty otherwise.

    Note
    ----
    A function without parameters needs no Parameters section.
    """
    if not names:
        return []
    return [
        Finding(
            path,
            body_line,
            "missing-parameters-section",
            "add a Parameters section listing the function parameters",
        )
    ]


def _compare_parameter_names(
    path: str, line: int, names: Sequence[str], entries: dict[str, str]
) -> list[Finding]:
    """
    Compare the Parameters entries with the signature.

    Parameters
    ----------
    path : str
        Display path of the file that holds the function.
    line : int
        Source line of the Parameters header.
    names : Sequence[str]
        Parameter names in signature order.
    entries : dict[str, str]
        Documented parameter names mapped to their types.

    Returns
    -------
    list[Finding]
        Missing, superfluous, or out-of-order parameter findings.

    Note
    ----
    Signature order is required so that a reader can compare the two lists
    without jumping around, and it is only reported once every parameter is
    documented at all.
    """
    findings: list[Finding] = []
    for name in names:
        if name not in entries:
            findings.append(
                Finding(
                    path,
                    line,
                    "undocumented-parameter",
                    f"document parameter '{name}' in Parameters",
                )
            )
    for name in entries:
        if name not in names:
            findings.append(
                Finding(
                    path,
                    line,
                    "unknown-parameter",
                    f"Parameters documents '{name}', which is not in the signature",
                )
            )
    documented = [name for name in entries if name in names]
    if set(documented) == set(names) and documented != list(names):
        findings.append(
            Finding(path, line, "parameter-order", "list parameters in signature order")
        )
    return findings


def parameter_names(
    func: ast.FunctionDef | ast.AsyncFunctionDef, is_method: bool = False
) -> list[str]:
    """
    List the documented parameters of a function signature.

    Parameters
    ----------
    func : ast.FunctionDef | ast.AsyncFunctionDef
        Function whose signature to read.
    is_method : bool
        True when the function is a direct member of a class, so that its
        leading instance argument is not documented.

    Returns
    -------
    list[str]
        Parameter names in signature order.

    Note
    ----
    Variadic names are reported without the leading asterisks, and a plain
    function keeps ``cls`` as a documented parameter.
    """
    args = func.args
    positional = [*args.posonlyargs, *args.args]
    if is_method and positional and positional[0].arg in _INSTANCE_PARAMETERS:
        positional = positional[1:]

    names = [arg.arg for arg in positional]
    if args.vararg:
        names.append(args.vararg.arg)
    names += [arg.arg for arg in args.kwonlyargs]
    if args.kwarg:
        names.append(args.kwarg.arg)
    return names


def check_returns(
    path: str,
    body_line: int,
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    parsed: ParsedDocstring,
) -> list[Finding]:
    """
    Compare the Returns section with the return annotation.

    Parameters
    ----------
    path : str
        Display path of the file that holds the docstring.
    body_line : int
        Source line of the docstring's opening quotes.
    func : ast.FunctionDef | ast.AsyncFunctionDef
        Function whose return annotation to read.
    parsed : ParsedDocstring
        Parsed docstring to inspect.

    Returns
    -------
    list[Finding]
        Findings about a missing or superfluous Returns section.

    Note
    ----
    The annotation decides: ``-> None`` needs no Returns section, and a function
    without an annotation is skipped because its return type is unknown.
    """
    if func.returns is None:
        return []

    has_section = any(section.name == "Returns" for section in parsed.sections)
    line = body_line + (
        next((s.line_index for s in parsed.sections if s.name == "Returns"), 0)
    )
    if _is_none_annotation(func.returns) and has_section:
        return [
            Finding(
                path,
                line,
                "unexpected-returns-section",
                "drop the Returns section; the function returns None",
            )
        ]
    if not _is_none_annotation(func.returns) and not has_section:
        return [
            Finding(
                path,
                body_line,
                "missing-returns-section",
                "document what the function returns",
            )
        ]
    return []


def _is_none_annotation(annotation: ast.expr) -> bool:
    """
    Tell whether a return annotation denotes ``None``.

    Parameters
    ----------
    annotation : ast.expr
        Return annotation node.

    Returns
    -------
    bool
        True when the annotation is ``None``, either as a constant or a name.

    Note
    ----
    ``None`` parses as a constant on Python 3.8 and later, and as a name on
    earlier versions.
    """
    if isinstance(annotation, ast.Constant):
        return annotation.value is None
    return isinstance(annotation, ast.Name) and annotation.id == "None"


def check_raises(
    path: str,
    body_line: int,
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    parsed: ParsedDocstring,
) -> list[Finding]:
    """
    Compare the Raises section with the exceptions raised in the body.

    Parameters
    ----------
    path : str
        Display path of the file that holds the docstring.
    body_line : int
        Source line of the docstring's opening quotes.
    func : ast.FunctionDef | ast.AsyncFunctionDef
        Function whose body to inspect.
    parsed : ParsedDocstring
        Parsed docstring to inspect.

    Returns
    -------
    list[Finding]
        Findings for exceptions raised but not documented.

    Note
    ----
    Only exceptions raised by this function count; exceptions that reach the
    caller from a called function are not traced.
    """
    raised = raised_exception_names(func)
    if not raised:
        return []

    section = next((s for s in parsed.sections if s.name == "Raises"), None)
    if section is None:
        return [
            Finding(
                path,
                body_line,
                "missing-raises-section",
                f"document the raised exceptions: {', '.join(sorted(raised))}",
            )
        ]
    return _compare_raise_names(
        path, body_line + section.line_index, raised, section.entries
    )


def _compare_raise_names(
    path: str, line: int, raised: set[str], entries: dict[str, str]
) -> list[Finding]:
    """
    Compare the Raises entries with the exceptions raised in a body.

    Parameters
    ----------
    path : str
        Display path of the file that holds the function.
    line : int
        Source line of the Raises header.
    raised : set[str]
        Exception names found in the function body.
    entries : dict[str, str]
        Documented exception names.

    Returns
    -------
    list[Finding]
        One finding per exception that is raised but not documented.

    Note
    ----
    Comparison ignores the module path, so a documented
    ``googleapiclient.errors.HttpError`` satisfies ``HttpError``.
    """
    documented = {_short_name(name) for name in entries}
    findings: list[Finding] = []
    for name in sorted(raised):
        if _short_name(name) not in documented:
            findings.append(
                Finding(
                    path,
                    line,
                    "undocumented-raises",
                    f"document that the function raises {name}",
                )
            )
    return findings


def raised_exception_names(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
) -> set[str]:
    """
    Collect the exception names raised by a function body.

    Parameters
    ----------
    func : ast.FunctionDef | ast.AsyncFunctionDef
        Function whose body to inspect.

    Returns
    -------
    set[str]
        Exception names as written in the source, nested definitions excluded.

    Note
    ----
    Bare ``raise`` statements re-raise the active exception and are ignored.
    """
    names: set[str] = set()
    for node in _iter_body_nodes(func):
        if not isinstance(node, ast.Raise) or node.exc is None:
            continue
        name = _exception_name(node.exc)
        if name:
            names.add(name)
    return names


def _exception_name(exc: ast.expr) -> str | None:
    """
    Derive the exception name from a raise target.

    Parameters
    ----------
    exc : ast.expr
        Expression after the ``raise`` keyword.

    Returns
    -------
    str | None
        Dotted name of the exception, or None when it cannot be derived.

    Note
    ----
    Calls keep the name of the called class, so ``raise ValueError("x")`` yields
    ``ValueError``.
    """
    if isinstance(exc, ast.Call):
        return _exception_name(exc.func)
    if isinstance(exc, ast.Name):
        return exc.id
    if isinstance(exc, ast.Attribute):
        return f"{_exception_name(exc.value) or ''}.{exc.attr}".lstrip(".")
    return None


def _short_name(dotted: str) -> str:
    """
    Reduce a dotted name to its last component.

    Parameters
    ----------
    dotted : str
        Possibly dotted name, for example ``errors.HttpError``.

    Returns
    -------
    str
        Last dotted component, lowercased.

    Note
    ----
    Used so a documented ``googleapiclient.errors.HttpError`` matches the raised
    ``HttpError``.
    """
    return dotted.split(".")[-1].lower()


def _iter_body_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """
    Walk a node's body without descending into nested definitions.

    Parameters
    ----------
    node : ast.AST
        Node whose children to walk.

    Returns
    -------
    Iterator[ast.AST]
        Child nodes, excluding the bodies of nested functions and classes.

    Note
    ----
    The traversal is lazy, so callers can stop early without parsing the rest.
    """
    for child in ast.iter_child_nodes(node):
        if isinstance(
            child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
        ):
            continue
        yield child
        yield from _iter_body_nodes(child)


def check_size(path: str, func: ast.FunctionDef | ast.AsyncFunctionDef) -> list[Finding]:
    """
    Report size and nesting signals that a function should be split.

    Parameters
    ----------
    path : str
        Display path of the file that holds the function.
    func : ast.FunctionDef | ast.AsyncFunctionDef
        Function to measure.

    Returns
    -------
    list[Finding]
        Findings for too many statements or too deep nesting.

    Note
    ----
    The thresholds are signals, not limits. Splitting is only right when the
    extracted part has a responsibility of its own.
    """
    findings: list[Finding] = []
    statements = statement_count(func)
    if statements > MAX_STATEMENTS:
        findings.append(
            Finding(
                path,
                func.lineno,
                "too-many-statements",
                f"{statements} statements (limit {MAX_STATEMENTS}); split by responsibility",
            )
        )

    levels = indent_levels(func)
    if levels > MAX_INDENT_LEVELS:
        findings.append(
            Finding(
                path,
                func.lineno,
                "too-deep-nesting",
                f"{levels} indentation levels (limit {MAX_INDENT_LEVELS}); extract the inner block",
            )
        )
    return findings


def statement_count(func: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """
    Count the statements in a function body.

    Parameters
    ----------
    func : ast.FunctionDef | ast.AsyncFunctionDef
        Function to measure.

    Returns
    -------
    int
        Number of statements, nested definitions counted as one each.

    Note
    ----
    The docstring is not a statement for this purpose and is excluded.
    """
    docstring_node = func.body[0] if ast.get_docstring(func, clean=False) else None
    return sum(
        1
        for node in _iter_body_nodes(func)
        if isinstance(node, ast.stmt) and node is not docstring_node
    )


def indent_levels(func: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """
    Measure the deepest relative indentation inside a function.

    Parameters
    ----------
    func : ast.FunctionDef | ast.AsyncFunctionDef
        Function to measure.

    Returns
    -------
    int
        Deepest body indentation in levels, relative to the function definition.

    Note
    ----
    A flat body reports level 1, and indentation inside nested definitions is
    attributed to those definitions instead.
    """
    base = func.col_offset
    depths = [
        (node.col_offset - base) // 4
        for node in _iter_body_nodes(func)
        if isinstance(node, ast.stmt)
    ]
    return max(depths, default=0)


def collect_comments(source: str) -> dict[int, list[Comment]]:
    """
    Index the comments of a module by the line they start on.

    Parameters
    ----------
    source : str
        Module source text.

    Returns
    -------
    dict[int, list[Comment]]
        Every comment keyed by its 1-based start line.

    Raises
    ------
    tokenize.TokenError
        If the source cannot be tokenized.

    Note
    ----
    Tokenizing skips ``#`` inside string literals, so a URL such as
    ``https://host/#/path`` is not mistaken for a comment.
    """
    lines = source.splitlines()
    comments: dict[int, list[Comment]] = {}
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT:
            continue
        row, column = token.start
        standalone = not lines[row - 1][:column].strip()
        comments.setdefault(row, []).append(
            Comment(row=row, text=token.string.lstrip("#").strip(), standalone=standalone)
        )
    return comments


def is_public_constant_name(name: str) -> bool:
    """
    Tell whether an assignment target is a public constant name.

    Parameters
    ----------
    name : str
        Assignment target name.

    Returns
    -------
    bool
        True for uppercase names that do not start with an underscore.

    Note
    ----
    Private names such as ``_ZERO`` are exempt, and ``__all__`` is a module
    attribute rather than a constant.
    """
    return name.isupper() and not name.startswith("_")


def collect_module_constants(tree: ast.Module, path: str) -> list[Constant]:
    """
    Collect the public module-level constants of a module.

    Parameters
    ----------
    tree : ast.Module
        Parsed module source.
    path : str
        Display path of the module.

    Returns
    -------
    list[Constant]
        Constants in source order, each with its provider and literal value.

    Note
    ----
    Only single-name assignments are collected, because a tuple-unpacking
    assignment has no one value to document or compare.
    """
    provider = provider_of(path)
    constants: list[Constant] = []
    for node in tree.body:
        target = _constant_target(node)
        if target is None:
            continue
        constants.append(
            Constant(
                name=target,
                file=path,
                provider=provider,
                line=node.lineno,
                end_line=node.end_lineno or node.lineno,
                literal=literal_repr(node),
            )
        )
    return constants


def _constant_target(node: ast.stmt) -> str | None:
    """
    Read the constant name from a module-level statement.

    Parameters
    ----------
    node : ast.stmt
        Candidate module-level statement.

    Returns
    -------
    str | None
        The public constant name, or None when the statement is not one.

    Note
    ----
    Annotated and bare assignments are both accepted; multiple targets are
    treated as not a single constant.
    """
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
    elif isinstance(node, ast.AnnAssign):
        target = node.target
    else:
        return None

    if isinstance(target, ast.Name) and is_public_constant_name(target.id):
        return target.id
    return None


def literal_repr(node: ast.stmt) -> str | None:
    """
    Render the literal value assigned by a statement.

    Parameters
    ----------
    node : ast.stmt
        Assignment whose value to render.

    Returns
    -------
    str | None
        ``repr`` of the literal value, or None when the value is computed when
        the module is imported.

    Note
    ----
    Comparing rendered text keeps the check free of imports, which could run
    module code or fail on a missing dependency.
    """
    value = getattr(node, "value", None)
    if value is None:
        return None
    try:
        return repr(ast.literal_eval(value))
    except (ValueError, SyntaxError):
        return None


def provider_of(path: str) -> str | None:
    """
    Read the provider directory from a display path.

    Parameters
    ----------
    path : str
        Display path of a module.

    Returns
    -------
    str | None
        Name of the provider package that holds the module, or None when the
        module sits directly in PROVIDER_ROOT or outside it.

    Note
    ----
    Directories such as ``tests`` are not providers and share no constants.
    """
    parts = Path(path).parts
    if PROVIDER_ROOT not in parts:
        return None

    index = parts.index(PROVIDER_ROOT)
    if len(parts) <= index + 2:
        return None
    name = parts[index + 1]
    if name == "providers":
        if len(parts) <= index + 3:
            return None
        name = parts[index + 2]
    return None if name in NON_PROVIDER_DIRECTORIES else name


def check_constant_docs(
    path: str, constants: Sequence[Constant], comments: dict[int, list[Comment]]
) -> list[Finding]:
    """
    Check that every constant states what it is and what it is used for.

    Parameters
    ----------
    path : str
        Display path of the module that declares the constants.
    constants : Sequence[Constant]
        Constants to check, in source order.
    comments : dict[int, list[Comment]]
        Comments of the module, keyed by line.

    Returns
    -------
    list[Finding]
        One finding per constant carrying fewer than MIN_CONSTANT_WORDS words
        of documentation.

    Note
    ----
    A comment block directly above the assignment, a trailing comment, and
    comments inside a structured literal all count; a blank line ends the
    block, a comment on a previous statement never counts, and one block above
    a run of constants documents the whole run.
    """
    findings: list[Finding] = []
    constant_lines = {item.end_line: item.line for item in constants}
    for item in constants:
        if documented_words(item, comments, constant_lines) >= MIN_CONSTANT_WORDS:
            continue
        findings.append(
            Finding(
                path,
                item.line,
                "undocumented-constant",
                f"document '{item.name}': what it is, the business rule it serves, "
                "and its units or format",
            )
        )
    return findings


def documented_words(
    constant: Constant,
    comments: dict[int, list[Comment]],
    constant_lines: dict[int, int],
) -> int:
    """
    Count the words documenting one constant.

    Parameters
    ----------
    constant : Constant
        Constant whose documentation to measure.
    comments : dict[int, list[Comment]]
        Comments of the module, keyed by line.
    constant_lines : dict[int, int]
        End line of a constant mapped to its start line, so one block can
        document a run of constants.

    Returns
    -------
    int
        Words in the comment block above the run plus comments inside the
        constant itself.

    Note
    ----
    Only the block and the constant's own lines count, so a trailing comment
    never documents the constant below it.
    """
    first = group_first_line(constant.line, constant_lines)
    rows = comment_block_rows(first, comments)
    rows += list(range(constant.line, constant.end_line + 1))
    return sum(len(comment.text.split()) for row in rows for comment in comments.get(row, ()))


def group_first_line(line: int, constant_lines: dict[int, int]) -> int:
    """
    Find the first constant of the run that ends at a given constant.

    Parameters
    ----------
    line : int
        1-based line of a constant.
    constant_lines : dict[int, int]
        End line of a constant mapped to its start line.

    Returns
    -------
    int
        Line of the first constant in the contiguous run, unchanged when
        nothing is declared directly above.

    Note
    ----
    Only constants with no blank line between them form a run, which is how one
    comment block shares a group such as jsonl and csv.
    """
    first = line
    while first - 1 in constant_lines:
        first = constant_lines[first - 1]
    return first


def comment_block_rows(line: int, comments: dict[int, list[Comment]]) -> list[int]:
    """
    Collect the lines of the comment block directly above a statement.

    Parameters
    ----------
    line : int
        1-based line of the statement.
    comments : dict[int, list[Comment]]
        Comments of the module, keyed by line.

    Returns
    -------
    list[int]
        Lines of the block, from its top down to the line above the statement.

    Note
    ----
    A blank line or a line of code ends the block, and a trailing comment never
    starts one.
    """
    rows: list[int] = []
    row = line - 1
    while _documents_next_line(row, comments):
        rows.append(row)
        row -= 1
    return rows


def _documents_next_line(row: int, comments: dict[int, list[Comment]]) -> bool:
    """
    Tell whether a line holds comments that document the following line.

    Parameters
    ----------
    row : int
        1-based line to inspect.
    comments : dict[int, list[Comment]]
        Comments of the module, keyed by line.

    Returns
    -------
    bool
        True when the line is a standalone comment, which continues a block.

    Note
    ----
    A blank line or a line of code ends the block.
    """
    found = comments.get(row, ())
    return bool(found) and all(comment.standalone for comment in found)


def check_constant_placement(constants: Sequence[Constant]) -> list[Finding]:
    """
    Flag provider constants that belong in the common module.

    Parameters
    ----------
    constants : Sequence[Constant]
        Every constant collected from the scanned files.

    Returns
    -------
    list[Finding]
        Findings for constants shared by two providers, and for provider
        constants that repeat a common one.

    Note
    ----
    Only identical literal values count as shared, so two providers keeping
    different selectors or URLs under the same name stay untouched.
    """
    findings = check_shared_constants(constants)
    findings += check_common_duplicates(constants)
    return findings


def check_shared_constants(constants: Sequence[Constant]) -> list[Finding]:
    """
    Report constants declared with the same value by several providers.

    Parameters
    ----------
    constants : Sequence[Constant]
        Every constant collected from the scanned files.

    Returns
    -------
    list[Finding]
        One finding per provider declaration another provider already has.

    Note
    ----
    Constants declared in the common module are excluded: their duplicates are
    reported by the common-duplicate check instead.
    """
    findings: list[Finding] = []
    for group in constants_by_value(constants).values():
        providers = sorted({item.provider for item in group if item.provider})
        if len(providers) < 2:
            continue
        findings += [
            _shared_constant_finding(item, providers) for item in group if item.provider
        ]
    return findings


def constants_by_value(
    constants: Sequence[Constant],
) -> dict[tuple[str, str], list[Constant]]:
    """
    Group constants by name and literal value.

    Parameters
    ----------
    constants : Sequence[Constant]
        Every constant collected from the scanned files.

    Returns
    -------
    dict[tuple[str, str], list[Constant]]
        Declarations keyed by name and rendered value.

    Note
    ----
    Constants without a literal value are left out, because comparing them
    would need the modules imported.
    """
    groups: dict[tuple[str, str], list[Constant]] = {}
    for item in constants:
        if item.literal is not None:
            groups.setdefault((item.name, item.literal), []).append(item)
    return groups


def _shared_constant_finding(item: Constant, providers: Sequence[str]) -> Finding:
    """
    Build the finding for one constant shared between providers.

    Parameters
    ----------
    item : Constant
        Provider declaration that duplicates another provider's constant.
    providers : Sequence[str]
        Providers declaring this name and value.

    Returns
    -------
    Finding
        Finding that names the other providers and the common module.

    Note
    ----
    The current provider is left out of the message so it reads as a location
    to move the constant to, not as one of the places to look.
    """
    others = sorted({name for name in providers if name != item.provider})
    return Finding(
        item.file,
        item.line,
        "shared-constant",
        f"'{item.name}' holds the same value in {', '.join(others)}; "
        f"move it to {COMMON_MODULE} and import it",
    )


def check_common_duplicates(constants: Sequence[Constant]) -> list[Finding]:
    """
    Report provider constants that repeat a constant of the common module.

    Parameters
    ----------
    constants : Sequence[Constant]
        Every constant collected from the scanned files.

    Returns
    -------
    list[Finding]
        One finding per provider declaration of a common constant name.

    Note
    ----
    The name alone decides, because a provider redeclaring a common name is
    either shadowing it or duplicating it.
    """
    common = {item.name for item in constants if item.provider is None}
    return [
        Finding(
            item.file,
            item.line,
            "duplicated-constant",
            f"'{item.name}' is already declared in {COMMON_MODULE}; import it instead",
        )
        for item in constants
        if item.provider and item.name in common
    ]


def check_file(path: Path) -> FileResult:
    """
    Check every function and constant in one Python file.

    Parameters
    ----------
    path : Path
        File to inspect.

    Returns
    -------
    FileResult
        Violations found in the file plus its public module constants.

    Raises
    ------
    SyntaxError
        If the file cannot be parsed.
    tokenize.TokenError
        If the file cannot be tokenized, which stops the comment checks.

    Note
    ----
    Paths in findings are relative to the current working directory when the
    file lives inside it.
    """
    display = display_path(path)
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    constants = collect_module_constants(tree, display)
    findings = check_constant_docs(display, constants, collect_comments(source))
    for context in collect_functions(tree):
        findings += check_function(context, display)
    return FileResult(findings=findings, constants=constants)


def display_path(path: Path) -> str:
    """
    Render a path for the report.

    Parameters
    ----------
    path : Path
        Path to render.

    Returns
    -------
    str
        Path relative to the working directory, or the absolute path when the
        file is outside it.

    Note
    ----
    Relative paths keep the report stable across machines.
    """
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def format_finding(finding: Finding) -> str:
    """
    Render one finding as a single report line.

    Parameters
    ----------
    finding : Finding
        Finding to render.

    Returns
    -------
    str
        Line in ``path:line: rule: message`` form.

    Note
    ----
    The format is greppable and matches what editors linkify.
    """
    return f"{finding.path}:{finding.line}: {finding.rule}: {finding.message}"


def check_paths(paths: Sequence[str]) -> list[Finding]:
    """
    Check every Python file found under the given paths.

    Parameters
    ----------
    paths : Sequence[str]
        Files or directories to inspect.

    Returns
    -------
    list[Finding]
        Every violation found, sorted by file and line.

    Raises
    ------
    FileNotFoundError
        If a supplied path does not exist.

    Note
    ----
    Files that fail to parse or tokenize are reported as a ``syntax-error``
    finding instead of aborting the run, and the cross-provider constant checks
    run once over every collected constant.
    """
    findings: list[Finding] = []
    constants: list[Constant] = []
    for path in iter_python_files(paths):
        try:
            result = check_file(path)
        except (SyntaxError, tokenize.TokenError) as error:
            findings.append(_syntax_finding(path, error))
            continue
        findings += result.findings
        constants += result.constants

    findings += check_constant_placement(constants)
    return sorted(findings, key=lambda item: (item.path, item.line))


def _syntax_finding(path: Path, error: Exception) -> Finding:
    """
    Build the finding for a file that could not be read.

    Parameters
    ----------
    path : Path
        File that failed to parse or tokenize.
    error : Exception
        Error raised while parsing, which may carry a line number.

    Returns
    -------
    Finding
        Finding reported at the offending line, or at line 1 when the error
        carries no line.

    Note
    ----
    Reporting the error keeps the remaining files checked in the same run.
    """
    line = getattr(error, "lineno", None) or 1
    return Finding(display_path(path), line, "syntax-error", str(error))
    return sorted(findings, key=lambda item: (item.path, item.line))


def main(argv: Sequence[str]) -> int:
    """
    Run the checker over the command-line paths.

    Parameters
    ----------
    argv : Sequence[str]
        Arguments after the script name.

    Returns
    -------
    int
        Process exit status: 0 when clean, 1 when findings exist, 2 on misuse.

    Note
    ----
    The default target is the whole repository when no path is given.
    """
    targets = list(argv) or ["."]
    try:
        findings = check_paths(targets)
    except FileNotFoundError as error:
        print(error, file=sys.stderr)
        return 2

    for finding in findings:
        print(format_finding(finding))
    print(f"{len(findings)} finding(s) in {len(targets)} target(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
