from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .. import comments, compiling, fonts, pipeline, preamble, processes
from ..artifacts.common import Session
from ..artifacts.precompile import PrecompileManifest, PrecompileStatus
from ..conditionals import strip_dead_branches
from ..fonts import FONT_FILE_SUFFIXES, FONTS_DIR, family_files
from ..manifests import describe_error, write_manifest
from ..masking import (
    ABSTRACT_COMMANDS,
    ENVIRONMENTS_TABLE_PATH,
    MaskError,
    TableEntry,
    parse_environment_table,
    skip_optional_arguments,
    skip_verb,
)
from ..model.config import FontFamily, FontsConfig
from ..validation import read_control_sequence
from ..workdir import Workdir

STAGE_NAME = "precompile"

SKILL = "precompile_fix"

TREE_NAME = "tex"

LATEXPAND_COMMAND: tuple[str, ...] = ("latexpand", "--keep-comments", "--empty-comments", "--fatal")

LATEXPAND_TIMEOUT_SECONDS = 10.0

EXPAND_LOG_FILENAME = "precompile-expand.log"

MISSING_INPUT_RE = re.compile(r"^ERROR: Could not find file \[[^\]\n]+\]", re.MULTILINE)

SOURCE_INPUT_RE = re.compile(rb"\\(?:input|include)\b")

DOCUMENT_CLASS_MARKERS: tuple[bytes, ...] = (rb"\documentclass", rb"\documentstyle")

BEGIN_DOCUMENT_MARKER = rb"\begin{document}"

END_DOCUMENT_MARKER = rb"\end{document}"

MAIN_FILE_BASENAME = "main.tex"

ARXIV_README_FILENAME = "00README.json"

ARXIV_TOPLEVEL_USAGE = "toplevel"

INPUT_MARKERS: tuple[bytes, ...] = (rb"\input{", rb"\include{")

INPUT_COMMANDS = frozenset({"input", "include"})

INPUT_TARGET_RE = re.compile(r"\s*\{([^{}]*)\}|\s+([^\s{}%]+)")

KEPT_INPUT_MARK = rb"\TONGTUKEEP"

BIBLIOGRAPHY_COMMAND_RE = re.compile(rb"\\bibliography\s*\{[^}]*\}")

COMMENT_CHAR = b"%"

BACKSLASH = b"\\"

CJK_PACKAGES = frozenset({b"xeCJK", b"ctex", b"ctexcap"})

CTEX_CLASSES = frozenset({b"ctexart", b"ctexrep", b"ctexbook", b"ctexbeamer"})

PACKAGE_RE = re.compile(rb"\\(?:usepackage|RequirePackage)\s*(\[[^\]]*\])?\s*\{([^}]*)\}")

DOCUMENTCLASS_RE = re.compile(rb"\\(?:documentclass|documentstyle)\s*(\[[^\]]*\])?\s*\{([^}]*)\}")

FAKE_BOLD_FACTOR = 2

TU_FONT_SUBSTITUTES: dict[str, str] = {
    "ptm": "texgyretermes",
    "ppl": "texgyrepagella",
    "pplx": "texgyrepagella",
    "pplj": "texgyrepagella",
    "phv": "texgyreheros",
    "pcr": "texgyrecursor",
}

INJECTED_BEGIN = b"% ---- injected by tongtu (precompile) ----\n"

XECJK_HEAD = (
    INJECTED_BEGIN
    + rb"""\providecommand\pdfglyphtounicode[2]{}
\ifdefined\pdfsuppressptexinfo\else\newcount\pdfsuppressptexinfo\fi
\providecommand\DeclareUnicodeCharacter[2]{%
  \begingroup\lccode`\~="#1\relax\lowercase{\endgroup\gdef~}{#2}\catcode"#1=\active}
\PassOptionsToPackage{no-math}{fontspec}
\makeatletter
\edef\tongtu@author@rm{\rmdefault}\edef\tongtu@author@sf{\sfdefault}\edef\tongtu@author@tt{\ttdefault}
\makeatother
\usepackage[AutoFakeBold="""
    + str(FAKE_BOLD_FACTOR).encode("ascii")
    + rb"""]{xeCJK}
"""
)

DEFAULT_FONTS = FontsConfig()

FONT_SUBSTITUTION_HEAD = rb"""\makeatletter
\edef\tongtu@fontspec@rm{\rmdefault}\edef\tongtu@fontspec@sf{\sfdefault}\edef\tongtu@fontspec@tt{\ttdefault}
"""

FONT_SUBSTITUTION_TAIL = rb"""\def\tongtu@substitute#1#2{%
  \edef\tongtu@family{\csname #1default\endcsname}%
  \expandafter\ifx\csname tongtu@fontspec@#1\endcsname\tongtu@family
    \edef\tongtu@family{\csname tongtu@author@#1\endcsname}%
  \fi
  \ifcsname tongtu@gyre@\tongtu@family\endcsname
    \edef\tongtu@set{\noexpand#2{\csname tongtu@gyre@\tongtu@family\endcsname}}%
    \edef\tongtu@fd{\lowercase{\noexpand\IfFileExists{tu\tongtu@family.fd}}}%
    \tongtu@fd{}{\tongtu@set[Extension=.otf,UprightFont=*-regular,BoldFont=*-bold,ItalicFont=*-italic,BoldItalicFont=*-bolditalic]}%
  \fi}
\AddToHook{begindocument/before}{%
  \edef\tongtu@encoding{\encodingdefault}\def\tongtu@tu{TU}%
  \ifx\tongtu@encoding\tongtu@tu
    \tongtu@substitute{rm}\setmainfont
    \tongtu@substitute{sf}\setsansfont
    \tongtu@substitute{tt}\setmonofont
  \fi}
\makeatother
"""

XECJK_TAIL = rb"""\XeTeXlinebreaklocale "zh"
\XeTeXlinebreakskip = 0pt plus 1pt
\linespread{1.4}
"""

SOUL_CJK = rb"""\makeatletter
\AddToHook{package/soul/after}{%
  \RequirePackage{xeCJKfntef}%
  \RenewDocumentCommand\hl{m}{\CJKunderanyline{0pt}{\SOUL@hlcolor{\smash{\rule[-0.3em]{1.2pt}{1.15em}}}}{#1}}%
  \RenewDocumentCommand\ul{m}{\CJKunderline{#1}}%
  \RenewDocumentCommand\st{m}{\CJKsout{#1}}}
\makeatother
"""

ACMART_BASELINESTRETCH = rb"""\makeatletter\let\ACM@origbaselinestretch\baselinestretch\makeatother
"""

XECJK_END = b"% ---- end tongtu (precompile) ----\n"

PAGE_LIMIT = 1500

PAGE_LIMIT_HOOK = (
    rb"\makeatletter\AddToHook{shipout/after}{\ifnum\ReadonlyShipoutCounter>%d "
    rb"\errmessage{tongtu: the document passed %d pages; a float or a loop keeps adding empty pages}"
    rb"\@@input tongtu-page-limit \fi}\makeatother"
) % (PAGE_LIMIT, PAGE_LIMIT)

BEFORE_CLASS_HOOKS = (
    INJECTED_BEGIN
    + rb"\AddToHook{package/microtype/after}{\renewcommand*\DisableLigatures[2][]{}}"
    + b"\n"
    + PAGE_LIMIT_HOOK
    + b"\n"
    + XECJK_END
)


@dataclass(frozen=True)
class ArgumentInput:
    start: int
    command: str
    owner: str
    target: str


def run(
    paper_workdir: Workdir,
    *,
    mode: str,
    compile_timeout: float = compiling.DEFAULT_COMPILE_TIMEOUT_SECONDS,
    agent_timeout: float | None = None,
    report: Callable[[str, str], None] | None = None,
) -> PrecompileManifest:
    paper_workdir.create()
    pipeline.clean(paper_workdir, STAGE_NAME)
    manifest = _execute(paper_workdir, mode, compile_timeout, agent_timeout, report or (lambda status, summary: None))
    write_manifest(paper_workdir.manifest_path(STAGE_NAME), manifest)
    return manifest


def _execute(
    paper_workdir: Workdir,
    mode: str,
    compile_timeout: float,
    agent_timeout: float | None,
    report: Callable[[str, str], None],
) -> PrecompileManifest:
    src = paper_workdir.src
    warnings: list[str] = []
    candidates = _scan_candidates(src, warnings)
    declared_main_file = _declared_main_file(src, warnings)
    if declared_main_file is None and not candidates:
        return PrecompileManifest(
            status=PrecompileStatus.MAIN_NOT_FOUND,
            warnings=warnings,
            message="no .tex file under src/ contains \\documentclass outside comments; cannot pick a main file.",
        )
    main_file = declared_main_file or _select_main_file(candidates)
    if main_file is None:
        return PrecompileManifest(
            status=PrecompileStatus.MAIN_AMBIGUOUS,
            warnings=warnings,
            message=(
                "multiple main file candidates and the selection rules do not converge on one: "
                f"{', '.join(name for name, _ in candidates)}"
            ),
        )

    tree = paper_workdir.sandbox(TREE_NAME)
    fix_session = None
    expanded, failure, missing_diagnostic = _expand(src, main_file, warnings)
    if expanded is None and missing_diagnostic:
        warnings.extend(compiling.copy_src_tree(src, tree, main_file))
        _write_expand_diagnostic(tree, main_file, failure, missing_diagnostic, warnings)
        report("fix session", "running")
        fix_session = compiling.fix(
            SKILL,
            tree,
            paper_workdir.precompile_fix_log,
            main_file,
            warnings,
            mode=mode,
            notes_path=paper_workdir.notes,
            agent_timeout=agent_timeout,
            report=lambda action: report("fix session", action),
        )
        src = tree
        report("verifying", main_file)
        expanded, failure, _ = _expand(src, main_file, warnings)
    if expanded is None:
        return PrecompileManifest(
            status=PrecompileStatus.EXPAND_FAILED,
            main_file=main_file,
            fix_session=fix_session,
            warnings=warnings,
            message=failure,
        )
    expanded = _strip_dead_branches(expanded, warnings)
    expanded = _inline_bbl(expanded, src, main_file, warnings)
    exit_check = _exit_check_message(expanded)
    if exit_check:
        return PrecompileManifest(
            status=PrecompileStatus.EXPAND_FAILED,
            main_file=main_file,
            fix_session=fix_session,
            warnings=warnings,
            message=exit_check,
        )
    residual = _count_residual_input_lines(expanded)
    if residual:
        warnings.append(
            f"{residual} lines still contain \\input{{ or \\include{{ outside comments "
            "and outside command arguments after expansion; latexpand did not expand those files"
        )
    expanded = expanded.replace(KEPT_INPUT_MARK, BACKSLASH)
    warnings.extend(_kept_input_warnings(expanded))

    injected = _inject_cjk(expanded, warnings, fonts.configured())
    if fix_session is None:
        warnings.extend(compiling.copy_src_tree(src, tree, main_file))
    (tree / main_file).write_bytes(injected)

    final, fix_session, failure = compiling.compile_with_fix(
        SKILL,
        tree,
        main_file,
        paper_workdir.precompile_fix_log,
        warnings,
        report,
        mode=mode,
        notes_path=paper_workdir.notes,
        compile_timeout=compile_timeout,
        agent_timeout=agent_timeout,
        fix_session=fix_session,
    )
    if final is None or failure:
        return _compile_failed(main_file, warnings, failure, fix_session)

    paper_workdir.precompile_tex.write_bytes((tree / main_file).read_bytes())
    shutil.copyfile(tree / final.pdf_name, paper_workdir.precompile_pdf)
    warnings.extend(compiling.clean_tree(tree, main_file))
    return PrecompileManifest(
        status=PrecompileStatus.OK,
        main_file=main_file,
        report=final.report,
        fix_session=fix_session,
        warnings=warnings,
    )


def _compile_failed(
    main_file: str, warnings: list[str], message: str, fix_session: Session | None = None
) -> PrecompileManifest:
    return PrecompileManifest(
        status=PrecompileStatus.COMPILE_FAILED,
        main_file=main_file,
        fix_session=fix_session,
        warnings=warnings,
        message=message,
    )


def _scan_candidates(src: Path, warnings: list[str]) -> list[tuple[str, bool]]:
    candidates: list[tuple[str, bool]] = []
    tex_paths = sorted(
        (path for path in src.rglob("*.tex") if path.is_file() and not path.is_symlink()),
        key=lambda path: path.relative_to(src).as_posix(),
    )
    for path in tex_paths:
        relative = path.relative_to(src).as_posix()
        try:
            content = path.read_bytes()
        except OSError as error:
            warnings.append(f"cannot read {relative} while picking the main file: {describe_error(error)}")
            continue
        has_document_class = False
        has_begin_document = False
        for line in content.splitlines():
            code = _code_before_comment(line)
            has_document_class = has_document_class or any(marker in code for marker in DOCUMENT_CLASS_MARKERS)
            has_begin_document = has_begin_document or BEGIN_DOCUMENT_MARKER in code
        if has_document_class:
            candidates.append((relative, has_begin_document))
    return candidates


def _declared_main_file(src: Path, warnings: list[str]) -> str | None:
    path = src / ARXIV_README_FILENAME
    if not path.is_file():
        return None
    try:
        declared = _toplevel_files(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        warnings.append(
            f"cannot parse {ARXIV_README_FILENAME}, picking the main file without it: {describe_error(error)}"
        )
        return None
    if len(declared) != 1:
        return None
    main_file = posixpath.normpath(declared[0])
    if posixpath.isabs(main_file) or main_file.split("/")[0] == ".." or not main_file.endswith(".tex"):
        return None
    path = src / main_file
    if path.is_symlink() or not path.is_file():
        return None
    return main_file


def _toplevel_files(readme: str) -> list[str]:
    document = json.loads(readme)
    sources = document.get("sources") if isinstance(document, dict) else None
    if not isinstance(sources, list):
        raise ValueError('"sources" is not a list')
    if not all(isinstance(entry, dict) for entry in sources):
        raise ValueError('an entry of "sources" is not an object')
    declared = [entry.get("filename") for entry in sources if entry.get("usage") == ARXIV_TOPLEVEL_USAGE]
    if not all(isinstance(filename, str) for filename in declared):
        raise ValueError('the "filename" of a toplevel entry is not a string')
    return [PurePosixPath(filename).as_posix() for filename in declared]


def _select_main_file(candidates: list[tuple[str, bool]]) -> str | None:
    if len(candidates) == 1:
        return candidates[0][0]
    remaining = [name for name, _ in candidates]
    with_document = [name for name, has_begin in candidates if has_begin]
    if len(with_document) == 1:
        return with_document[0]
    if with_document:
        remaining = with_document
    named_main = [name for name in remaining if PurePosixPath(name).name == MAIN_FILE_BASENAME]
    if len(named_main) == 1:
        return named_main[0]
    return None


def _expand(src: Path, main_file: str, warnings: list[str]) -> tuple[bytes | None, str, str]:
    command = [*LATEXPAND_COMMAND, main_file]
    table = parse_environment_table(ENVIRONMENTS_TABLE_PATH.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as scratch:
        shadow = Path(scratch) / TREE_NAME
        shutil.copytree(src.resolve(), shadow, symlinks=True, copy_function=os.symlink)
        _hide_argument_inputs_in_tree(shadow, table, warnings)
        try:
            outcome = processes.run_in_process_group(command, shadow, LATEXPAND_TIMEOUT_SECONDS)
        except OSError as error:
            return (
                None,
                (
                    f"failed to run latexpand ({describe_error(error)}). latexpand ships with TeX Live; "
                    "run tongtu doctor to see how to install it."
                ),
                "",
            )
    stderr_text = outcome.stderr_text
    warnings.extend(line for line in stderr_text.splitlines() if line.strip())
    if outcome.timed_out:
        return (
            None,
            (
                f"latexpand did not finish within {LATEXPAND_TIMEOUT_SECONDS}s and its process group was terminated; "
                "the common cause is a self-reference in the source, "
                "for example main.tex containing \\input{main}."
            ),
            "",
        )
    if outcome.returncode != 0:
        return (
            None,
            (
                f"latexpand exited with code {outcome.returncode}; "
                f"stderr: {stderr_text.strip()[: processes.OUTPUT_EXCERPT_CHARS]}"
            ),
            stderr_text if MISSING_INPUT_RE.search(stderr_text) else "",
        )
    return comments.strip_comment_text(outcome.stdout, table), "", ""


def _hide_argument_inputs_in_tree(tree: Path, table: Mapping[str, TableEntry], warnings: list[str]) -> None:
    for path in sorted(tree.rglob("*")):
        if not path.is_file():
            continue
        try:
            content = path.read_bytes()
        except OSError as error:
            warnings.append(
                f"cannot read {path.relative_to(tree)} while locating \\input in command arguments: "
                f"{describe_error(error)}"
            )
            continue
        if not SOURCE_INPUT_RE.search(content):
            continue
        hidden = hide_argument_inputs(content, table)
        if hidden != content:
            path.unlink()
            path.write_bytes(hidden)


def hide_argument_inputs(source: bytes, table: Mapping[str, TableEntry]) -> bytes:
    text = source.decode(comments.BYTE_TEXT_ENCODING)
    mark = KEPT_INPUT_MARK.decode(comments.BYTE_TEXT_ENCODING)
    for found in reversed(argument_inputs(text, table)):
        text = text[: found.start] + mark + text[found.start + 1 :]
    return text.encode(comments.BYTE_TEXT_ENCODING)


def argument_inputs(text: str, table: Mapping[str, TableEntry]) -> list[ArgumentInput]:
    found: list[ArgumentInput] = []
    groups: list[str | None] = []
    owner: str | None = None
    position = 0
    while position < len(text):
        character = text[position]
        if character == "%":
            newline = text.find("\n", position)
            position = len(text) if newline < 0 else newline + 1
            continue
        if character in " \t\n":
            if character == "\n":
                owner = None
            position += 1
            continue
        if character == "{":
            groups.append(owner)
            owner = None
            position += 1
            continue
        if character == "}":
            owner = groups.pop() if groups else None
            position += 1
            continue
        if character == "[" and owner is not None:
            try:
                position = skip_optional_arguments(text, position)
            except MaskError:
                owner = None
                position += 1
            continue
        if character != "\\":
            owner = None
            position += 1
            continue
        name, after = read_control_sequence(text, position)
        if name == "verb":
            owner = None
            position = skip_verb(text, after)
            continue
        if name == "begin":
            owner = None
            position = comments.skip_code_block(text, after, table)
            continue
        if name in INPUT_COMMANDS:
            if groups and groups[-1] is not None and groups[-1] not in ABSTRACT_COMMANDS:
                found.append(ArgumentInput(position, name, groups[-1], _input_target(text, after)))
            owner = None
            position = after
            continue
        owner = name if name.isalpha() else None
        position = after
    return found


def _input_target(text: str, position: int) -> str:
    match = INPUT_TARGET_RE.match(text, position)
    if match is None:
        return ""
    return match.group(1) if match.group(1) is not None else match.group(2)


def _kept_input_warnings(output: bytes) -> list[str]:
    table = parse_environment_table(ENVIRONMENTS_TABLE_PATH.read_text(encoding="utf-8"))
    text = output.decode(comments.BYTE_TEXT_ENCODING)
    return [
        f"\\{found.command}{{{found.target}}} in an argument of \\{found.owner} is not expanded; "
        "TeX reads the file at compile time and its text is not translated, "
        f"at line {text.count(chr(10), 0, found.start) + 1}"
        for found in argument_inputs(text, table)
    ]


def _write_expand_diagnostic(tree: Path, main_file: str, failure: str, stderr: str, warnings: list[str]) -> None:
    references: list[str] = []
    for path in sorted(tree.rglob("*.tex")):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            content = path.read_bytes()
        except OSError as error:
            warning = f"cannot read {path.relative_to(tree)} while locating source inputs: {describe_error(error)}"
            warnings.append(warning)
            references.append(warning)
            continue
        for number, line in enumerate(content.splitlines(), start=1):
            if SOURCE_INPUT_RE.search(_code_before_comment(line)):
                references.append(f"{path.relative_to(tree)}:{number}: {line.decode('utf-8', errors='replace')}")
    diagnostic = tree / EXPAND_LOG_FILENAME
    diagnostic.unlink(missing_ok=True)
    diagnostic.write_text(
        f"Main file: {main_file}\n"
        f"Command: {' '.join((*LATEXPAND_COMMAND, main_file))}\n"
        f"Failure: {failure}\n\nFull stderr:\n{stderr}\n"
        "Source input/include locations (inspect the tree for subsequent missing references):\n"
        + "\n".join(references)
        + "\n",
        encoding="utf-8",
    )


def _inline_bbl(output: bytes, src: Path, main_file: str, warnings: list[str]) -> bytes:
    bbl_relative = str(PurePosixPath(main_file).with_suffix(".bbl"))
    bbl_path = src / bbl_relative
    if not bbl_path.is_file():
        return output
    lines = output.splitlines(keepends=True)
    matches: list[tuple[int, re.Match[bytes]]] = []
    for index, line in enumerate(lines):
        code = _code_before_comment(line)
        matches.extend((index, match) for match in BIBLIOGRAPHY_COMMAND_RE.finditer(code))
    if len(matches) != 1:
        warnings.append(
            f"{bbl_relative} sits next to the main file, but the expansion has {len(matches)} "
            "\\bibliography commands outside comments (inlining requires exactly one); not inlined"
        )
        return output
    index, match = matches[0]
    line = lines[index]
    lines[index] = line[: match.start()] + bbl_path.read_bytes() + line[match.end() :]
    warnings.append(f"inlined {bbl_relative} at the \\bibliography command")
    return b"".join(lines)


def _strip_dead_branches(output: bytes, warnings: list[str]) -> bytes:
    try:
        text = output.decode("utf-8")
    except UnicodeDecodeError as error:
        warnings.append(f"the expansion is not valid UTF-8 ({error}); constant switch branches are not removed")
        return output
    table = parse_environment_table(ENVIRONMENTS_TABLE_PATH.read_text(encoding="utf-8"))
    try:
        return strip_dead_branches(text, table, warnings).encode("utf-8")
    except MaskError as error:
        warnings.append(f"{error}; constant switch branches are not removed")
        return output


def _exit_check_message(output: bytes) -> str:
    if not output:
        return "latexpand produced empty output."
    missing = [marker.decode() for marker in (BEGIN_DOCUMENT_MARKER, END_DOCUMENT_MARKER) if marker not in output]
    if missing:
        return f"the expansion is missing {', '.join(missing)}; not a complete document."
    return ""


def _count_residual_input_lines(output: bytes) -> int:
    return sum(
        1 for line in output.splitlines() if any(marker in _code_before_comment(line) for marker in INPUT_MARKERS)
    )


def _code_before_comment(line: bytes) -> bytes:
    index = line.find(COMMENT_CHAR)
    while index != -1:
        if index == 0 or line[index - 1 : index] != BACKSLASH:
            return line[:index]
        index = line.find(COMMENT_CHAR, index + 1)
    return line


def _inject_cjk(source: bytes, warnings: list[str], fonts: FontsConfig) -> bytes:
    source = _adapt_preamble(source, warnings)
    lines = source.splitlines(keepends=True)
    document_index = _line_index_of(lines, BEGIN_DOCUMENT_MARKER)
    preamble_end = document_index if document_index is not None else len(lines)
    packages = _preamble_packages(lines[:preamble_end])
    documentclass, class_start_index, class_end_index = _find_documentclass(lines, preamble_end)
    hook_at = class_start_index if class_start_index is not None else 0
    before_class = b"".join(lines[:hook_at]) + BEFORE_CLASS_HOOKS
    if packages & CJK_PACKAGES or documentclass in CTEX_CLASSES:
        return before_class + b"".join(lines[hook_at:])
    if class_end_index is None:
        warnings.append(
            "no \\documentclass outside comments in the expansion; "
            "the Chinese typesetting setup is injected at the top of the file"
        )
        insert_at = 0
    else:
        insert_at = class_end_index + 1
    return (
        before_class
        + b"".join(lines[hook_at:insert_at])
        + _xecjk_block(fonts, warnings, documentclass)
        + b"".join(lines[insert_at:])
    )


def _adapt_preamble(output: bytes, warnings: list[str]) -> bytes:
    try:
        text = output.decode("utf-8")
    except UnicodeDecodeError as error:
        warnings.append(f"the expansion is not valid UTF-8 ({error}); pdflatex leftovers are not rewritten")
        return output
    return preamble.adapt(text, warnings).encode("utf-8")


def _xecjk_block(fonts: FontsConfig, warnings: list[str], documentclass: bytes | None) -> bytes:
    main_regular, main_bold = _resolve_family("main", fonts.main, DEFAULT_FONTS.main, warnings)
    sans_regular, sans_bold = _resolve_family("sans", fonts.sans, DEFAULT_FONTS.sans, warnings)
    mono = (_resolve_font("mono", fonts.mono, warnings) if fonts.mono else None) or main_regular
    return b"".join(
        (
            XECJK_HEAD,
            _font_command(rb"\setCJKmainfont", main_regular, main_bold) + b"\n",
            _font_command(rb"\setCJKsansfont", sans_regular, sans_bold) + b"\n",
            _font_command(rb"\setCJKmonofont", mono, None) + b"\n",
            _font_substitution(TU_FONT_SUBSTITUTES),
            XECJK_TAIL,
            SOUL_CJK,
            ACMART_BASELINESTRETCH if documentclass == b"acmart" else b"",
            XECJK_END,
        )
    )


def _font_substitution(substitutes: dict[str, str]) -> bytes:
    definitions = b"".join(
        rb"\@namedef{tongtu@gyre@" + family.encode("ascii") + b"}{" + font.encode("ascii") + b"}\n"
        for family, font in substitutes.items()
    )
    return FONT_SUBSTITUTION_HEAD + definitions + FONT_SUBSTITUTION_TAIL


def _resolve_family(
    slot: str, family: str | FontFamily, default: str | FontFamily, warnings: list[str]
) -> tuple[str, str | None]:
    regular, bold = family_files(family)
    regular_slot = slot if isinstance(family, str) else f"{slot}.regular"
    resolved_regular = _resolve_font(regular_slot, regular, warnings)
    resolved_bold = _resolve_font(f"{slot}.bold", bold, warnings) if bold else None
    if resolved_regular is not None and (bold is None or resolved_bold is not None):
        return resolved_regular, resolved_bold
    default_regular, default_bold = family_files(default)
    warnings.append(
        f"the {slot} font family in config.toml is not usable; the bundled {default_regular} family is used instead"
    )
    return default_regular, default_bold


def _resolve_font(slot: str, value: str, warnings: list[str]) -> str | None:
    if not value.lower().endswith(FONT_FILE_SUFFIXES):
        warnings.append(
            f"the {slot} font {value} in config.toml is not a font file (.ttf / .otf / .ttc); "
            "system font names are not accepted; skipped"
        )
        return None
    path = Path(value).expanduser()
    if len(path.parts) > 1:
        if path.is_file():
            return path.name
        warnings.append(f"the {slot} font file {value} in config.toml does not exist; skipped")
        return None
    if (FONTS_DIR / value).is_file():
        return value
    warnings.append(f"the {slot} font file {value} in config.toml is not under {FONTS_DIR}; skipped")
    return None


def _font_command(command: bytes, name: str, bold: str | None) -> bytes:
    regular = Path(name)
    options = [f"Extension={regular.suffix}"]
    if bold is not None:
        bold_file = Path(bold)
        options.append(f"BoldFont={bold_file.stem}")
        if bold_file.suffix != regular.suffix:
            options.append(f"BoldFeatures={{Extension={bold_file.suffix}}}")
    return command + f"{{{regular.stem}}}[{','.join(options)}]".encode()


def _line_index_of(lines: list[bytes], marker: bytes) -> int | None:
    for index, line in enumerate(lines):
        if marker in _code_before_comment(line):
            return index
    return None


def _preamble_packages(lines: list[bytes]) -> set[bytes]:
    packages: set[bytes] = set()
    for line in lines:
        for match in PACKAGE_RE.finditer(_code_before_comment(line)):
            packages.update(name.strip() for name in match.group(2).split(b",") if name.strip())
    return packages


def _find_documentclass(lines: list[bytes], preamble_end: int) -> tuple[bytes | None, int | None, int | None]:
    for index, line in enumerate(lines[:preamble_end]):
        code = _code_before_comment(line)
        match = DOCUMENTCLASS_RE.search(code)
        if match is not None:
            return match.group(2).strip(), index, index
        if any(marker in code for marker in DOCUMENT_CLASS_MARKERS):
            return None, index, _brace_balance_end(lines, index, preamble_end)
    return None, None, None


def _brace_balance_end(lines: list[bytes], start: int, preamble_end: int) -> int:
    depth = 0
    seen_open = False
    for index in range(start, preamble_end):
        code = _code_before_comment(lines[index])
        for byte in code:
            if byte == ord("{"):
                depth += 1
                seen_open = True
            elif byte == ord("}"):
                depth -= 1
        if seen_open and depth <= 0:
            return index
    return start
