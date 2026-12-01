from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from pypdf import PdfReader

import tongtu.model
from tongtu import compiling, fonts, processes, texlog
from tongtu.artifacts.common import Session, StopReason
from tongtu.artifacts.precompile import PrecompileStatus
from tongtu.model.config import FontFamily, FontsConfig
from tongtu.model.work import WorkOutcome
from tongtu.pipeline import outputs_present
from tongtu.stages import precompile
from tongtu.workdir import Workdir

pytestmark = pytest.mark.compile


@pytest.mark.parametrize("repair_all", [True, False])
def test_arxiv_1905_12322v3_double_missing_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repair_all: bool
) -> None:
    monkeypatch.setenv("TONGTU_HOME", str(tmp_path / "home"))
    workdir = Workdir(tmp_path / "1905.12322v3")
    workdir.create()
    source = (
        "\\documentclass{article}\n"
        "\\include{macros_new}\n"
        "\\include{new_cmds}\n"
        "\\begin{document}\n"
        "Preserved body with citation \\cite{reference}.\n"
        "\\bibliography{references}\n"
        "\\end{document}\n"
    )
    (workdir.src / "main.tex").write_text(source)
    bbl = "\\begin{thebibliography}{1}\n\\bibitem{reference} Preserved reference.\n\\end{thebibliography}\n"
    (workdir.src / "main.bbl").write_text(bbl)
    initial = processes.run_in_process_group(
        [*precompile.LATEXPAND_COMMAND, "main.tex"], workdir.src, precompile.LATEXPAND_TIMEOUT_SECONDS
    )
    assert initial.returncode == 2 and not initial.timed_out
    assert "ERROR: Could not find file [macros_new.tex]" in initial.stderr_text
    calls: list[Path] = []

    def work(
        skill: str,
        session_dir: Path,
        *,
        mode: str,
        log_path: Path,
        agent_timeout: float | None = None,
        report=None,
        extra_prompt: str = "",
        tongtu_python: bool = False,
    ) -> WorkOutcome:
        assert skill == "precompile_fix"
        assert mode == "fast"
        calls.append(session_dir)
        text = source.replace("\\include{macros_new}", "%\\include{macros_new}")
        if repair_all:
            text = text.replace("\\include{new_cmds}", "%\\include{new_cmds}")
        (session_dir / "main.tex").write_text(text)
        (session_dir / "notes.json").write_text('{"notes": []}')
        log_path.write_text("single simulated repair\n")
        session = Session(stop_reason=StopReason.FINISHED, model="test/offline", duration_seconds=1.0)
        return WorkOutcome(session=session, detail="")

    monkeypatch.setattr(tongtu.model, "work", work)
    manifest = precompile.run(workdir, mode="fast")
    assert len(calls) == 1
    assert manifest.fix_session is not None and manifest.fix_session.model == "test/offline"
    assert (workdir.src / "main.tex").read_text() == source
    assert (workdir.src / "main.bbl").read_text() == bbl
    written = json.loads(workdir.manifest_path("precompile").read_text())
    assert written["fix_session"]["model"] == "test/offline"
    if repair_all:
        assert manifest.status is PrecompileStatus.OK
        assert manifest.report is not None and manifest.report.pages > 0
        assert manifest.report.undefined_citations == 0
        assert manifest.report.undefined_references == 0
        assert manifest.report.missing_characters == 0
        assert workdir.precompile_pdf.read_bytes().startswith(b"%PDF")
        output = workdir.precompile_tex.read_text()
        assert "Preserved body" in output and "Preserved reference" in output
        assert "\\usepackage[AutoFakeBold=2]{xeCJK}" in output
        assert outputs_present(workdir, "precompile")
    else:
        assert manifest.status is PrecompileStatus.EXPAND_FAILED
        assert "new_cmds.tex" in manifest.message
        assert manifest.report is None
        assert not workdir.precompile_tex.exists() and not workdir.precompile_pdf.exists()
        assert not outputs_present(workdir, "precompile")


PDFLATEX_LEFTOVERS = {
    "pdfoutput": ("\\pdfoutput=1\n\\documentclass{article}\n\\begin{document}\nHello\n\\end{document}\n", ()),
    "pdfinfo": (
        "\\documentclass{article}\n\\pdfinfo{\n/Title (A title)\n/Author (An author)\n}\n"
        "\\begin{document}\nHello\n\\end{document}\n",
        (),
    ),
    "pdftex_graphicx": (
        "\\documentclass{article}\n\\usepackage[pdftex]{graphicx}\n\\begin{document}\nHello\n\\end{document}\n",
        (),
    ),
    "microtype_tfm_font": (
        "\\documentclass{article}\n\\renewcommand{\\rmdefault}{ptm}\n\\usepackage{microtype}\n"
        "\\begin{document}\nHello, world: a paragraph long enough to be protruded.\n\\end{document}\n",
        ("microtype.sty",),
    ),
    "fdsymbol_no_math": (
        "\\documentclass{article}\n\\usepackage{fdsymbol}\n\\begin{document}\n$\\mdblksquare$ costs \\$1\n\\end{document}\n",
        ("fdsymbol.sty",),
    ),
    "ucs_bxcjkjatype": (
        "\\documentclass{article}\n\\usepackage[postscript, cjkjis]{ucs}\n\\usepackage[whole]{bxcjkjatype}\n"
        "\\begin{document}\nHello\n\\end{document}\n",
        (),
    ),
    "fontawesome": (
        "\\documentclass{article}\n\\usepackage{fontawesome}\n\\begin{document}\n\\faGithub\n\\end{document}\n",
        ("fontawesome.sty", "FontAwesome.otf"),
    ),
    "legacy_cjk": (
        "\\documentclass{article}\n\\usepackage{CJKutf8}\n\\begin{document}\n"
        "\\begin{CJK*}{UTF8}{gbsn}\n中文正文\n\\end{CJK*}\n\\end{document}\n",
        (),
    ),
}


FAKE_BOLD_PAPER = (
    "\\documentclass{article}\n\\begin{document}\n\\section{中文标题}\n正文 \\textbf{中文粗体}\n\\end{document}\n"
)


def xelatex_main(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["xelatex", "-interaction=nonstopmode", "-halt-on-error", "main.tex"],
        cwd=tmp_path,
        env=fonts.environment(FontsConfig(), os.environ),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize("name", sorted(PDFLATEX_LEFTOVERS))
def test_pdflatex_leftovers_compile_after_adapt(tmp_path: Path, name: str) -> None:
    source, required = PDFLATEX_LEFTOVERS[name]
    if required and subprocess.run(["kpsewhich", *required], capture_output=True, check=False).returncode != 0:
        pytest.skip(f"{' '.join(required)} not installed")
    warnings: list[str] = []
    injected = precompile._inject_cjk(source.encode("utf-8"), warnings, FontsConfig())
    (tmp_path / "main.tex").write_bytes(injected)
    completed = xelatex_main(tmp_path)
    assert completed.returncode == 0, completed.stdout[-2000:]
    assert (tmp_path / "main.pdf").stat().st_size > 0


def test_fake_bold_without_a_bold_file_compiles_without_undefined_shapes(tmp_path: Path) -> None:
    warnings: list[str] = []
    config = FontsConfig(main="LXGWWenKai-Light.ttf")
    injected = precompile._inject_cjk(FAKE_BOLD_PAPER.encode("utf-8"), warnings, config)
    assert warnings == []
    assert b"\\usepackage[AutoFakeBold=2]{xeCJK}\n" in injected
    assert b"\\setCJKmainfont{LXGWWenKai-Light}[Extension=.ttf]\n" in injected
    (tmp_path / "main.tex").write_bytes(injected)
    completed = xelatex_main(tmp_path)
    assert completed.returncode == 0, completed.stdout[-2000:]
    log = (tmp_path / "main.log").read_text(encoding="utf-8", errors="replace")
    assert not [line for line in log.splitlines() if "Font shape" in line and "undefined" in line]
    assert (tmp_path / "main.pdf").stat().st_size > 0


PDFTEX_COMMANDS_STY = (
    "\\ProvidesPackage{pdftexonly}\n"
    "\\pdfsuppressptexinfo=15\n"
    "\\pdfglyphtounicode{summationdisplay}{2211}\n"
    "\\DeclareUnicodeCharacter{2192}{\\ensuremath{\\rightarrow}}\n"
)

PDFTEX_COMMANDS_PAPER = (
    "\\documentclass{article}\n\\usepackage{pdftexonly}\n\\begin{document}\n中文正文 A → B\n\\end{document}\n"
)


def test_pdftex_commands_in_a_package_of_the_paper_compile(tmp_path: Path) -> None:
    (tmp_path / "pdftexonly.sty").write_text(PDFTEX_COMMANDS_STY, encoding="utf-8")
    injected = precompile._inject_cjk(PDFTEX_COMMANDS_PAPER.encode("utf-8"), [], FontsConfig())
    (tmp_path / "main.tex").write_bytes(injected)
    completed = xelatex_main(tmp_path)
    assert completed.returncode == 0, completed.stdout[-2000:]
    reader = PdfReader(tmp_path / "main.pdf")
    text = "".join(page.extract_text() for page in reader.pages)
    assert "中文正文" in text
    assert "→" in text
    fonts_used = {
        str(font.get_object()["/BaseFont"]).partition("+")[2]
        for page in reader.pages
        for font in page["/Resources"]["/Font"].values()
    }
    assert "CMSY10" in fonts_used


LEGACY_CYRILLIC_PAPER = (
    "\\documentclass{article}\n\\usepackage{XCharter}\n\\begin{document}\n"
    "中文正文 {\\fontencoding{T2A}\\selectfont Привет}\n\\end{document}\n"
)


def test_legacy_cyrillic_switch_compiles_without_missing_characters(tmp_path: Path) -> None:
    warnings: list[str] = []
    injected = precompile._inject_cjk(LEGACY_CYRILLIC_PAPER.encode("utf-8"), warnings, FontsConfig())
    assert b"\\fontencoding" not in injected
    (tmp_path / "main.tex").write_bytes(injected)
    completed = xelatex_main(tmp_path)
    assert completed.returncode == 0, completed.stdout[-2000:]
    log = (tmp_path / "main.log").read_text(encoding="utf-8", errors="replace")
    assert texlog.parse_counts(log)["missing_characters"] == 0
    text = "".join(page.extract_text() for page in PdfReader(tmp_path / "main.pdf").pages)
    assert "Привет" in text


XCHARTER_PAPER = (
    "\\documentclass{article}\n\\usepackage{XCharter}\n\\usepackage{url}\n\\begin{document}\n"
    "中文正文\\footnote{代码见 \\url{https://example.org/code}。}\n\\end{document}\n"
)


def test_cjk_fonts_load_under_a_default_extension_set_by_the_paper(tmp_path: Path) -> None:
    if subprocess.run(["kpsewhich", "XCharter.sty"], capture_output=True, check=False).returncode != 0:
        pytest.skip("XCharter.sty not installed")
    injected = precompile._inject_cjk(XCHARTER_PAPER.encode("utf-8"), [], FontsConfig())
    (tmp_path / "main.tex").write_bytes(injected)
    completed = xelatex_main(tmp_path)
    assert completed.returncode == 0, completed.stdout[-2000:]
    log = (tmp_path / "main.log").read_text(encoding="utf-8", errors="replace")
    assert "fontspec Error" not in log
    assert (tmp_path / "main.pdf").stat().st_size > 0


def test_a_bold_cjk_font_with_another_extension_compiles(tmp_path: Path) -> None:
    config = FontsConfig(main=FontFamily(regular="LXGWWenKai-Light.ttf", bold="SourceHanSansSC-Bold.otf"))
    injected = precompile._inject_cjk(FAKE_BOLD_PAPER.encode("utf-8"), [], config)
    (tmp_path / "main.tex").write_bytes(injected)
    completed = xelatex_main(tmp_path)
    assert completed.returncode == 0, completed.stdout[-2000:]
    reader = PdfReader(tmp_path / "main.pdf")
    names = {
        str(font.get_object()["/BaseFont"]).partition("+")[2]
        for page in reader.pages
        for font in page["/Resources"]["/Font"].values()
    }
    for expected in ("LXGWWenKai-Light", "SourceHanSansSC-Bold"):
        assert any(name.startswith(expected) for name in names), names


ACMART_PAPER = """\\documentclass[sigconf]{acmart}
\\settopmatter{printacmref=false}
\\setcopyright{none}
\\renewcommand\\footnotetextcopyrightpermission[1]{}
\\title{A Minimal ACM Paper}
\\author{Author}
\\begin{document}
\\maketitle
\\section{Introduction}
Plain body text in an ACM paper.
\\end{document}
"""


def test_acmart_compiles_with_the_injected_line_spread(tmp_path: Path) -> None:
    warnings: list[str] = []
    injected = precompile._inject_cjk(ACMART_PAPER.encode("utf-8"), warnings, FontsConfig())
    assert b"\\linespread{1.4}" in injected
    (tmp_path / "main.tex").write_bytes(injected)
    completed = xelatex_main(tmp_path)
    assert completed.returncode == 0, completed.stdout[-2000:]
    assert "An attempt to redefine" not in completed.stdout
    assert (tmp_path / "main.pdf").stat().st_size > 0


TU_FONT_BODY = (
    "\\begin{document}\n"
    "中文正文 café, naïve, “curly” ‘single’ \\textbf{bold} \\textit{italic} \\textsf{sans} \\texttt{mono}\n"
    "\\end{document}\n"
)


def compile_tu_font_paper(tmp_path: Path, preamble: str) -> tuple[set[str], str, str]:
    injected = precompile._inject_cjk((preamble + TU_FONT_BODY).encode("utf-8"), [], FontsConfig())
    (tmp_path / "main.tex").write_bytes(injected)
    completed = xelatex_main(tmp_path)
    assert completed.returncode == 0, completed.stdout[-2000:]
    reader = PdfReader(tmp_path / "main.pdf")
    names: set[str] = set()
    for page in reader.pages:
        for font in page["/Resources"]["/Font"].values():
            names.add(str(font.get_object()["/BaseFont"]).lstrip("/").partition("+")[2])
    text = "".join(page.extract_text() for page in reader.pages)
    log = (tmp_path / "main.log").read_text(encoding="utf-8", errors="replace")
    return names, text, log


def undefined_tu_shapes(log: str) -> list[str]:
    return [line for line in log.splitlines() if "Font shape `TU/" in line and "undefined" in line]


def test_mathptmx_text_uses_tex_gyre_termes(tmp_path: Path) -> None:
    names, text, log = compile_tu_font_paper(tmp_path, "\\documentclass{article}\n\\usepackage{mathptmx}\n")
    assert {"TeXGyreTermes-Regular-Identity-H", "TeXGyreTermes-Bold-Identity-H"} <= names
    assert "TeXGyreTermes-Italic-Identity-H" in names
    assert not [name for name in names if name.startswith("LMRoman")]
    assert "LXGWWenKai-Light" in names
    assert "中文正文" in text and "café, naïve" in text and "“curly”" in text and "‘single’" in text
    assert undefined_tu_shapes(log) == []
    assert "Missing character" not in log


def test_class_families_reset_by_fontspec_are_substituted(tmp_path: Path) -> None:
    names, text, log = compile_tu_font_paper(tmp_path, "\\documentclass{IEEEtran}\n")
    assert {
        "TeXGyreTermes-Regular-Identity-H",
        "TeXGyreHeros-Regular-Identity-H",
        "TeXGyreCursor-Regular-Identity-H",
    } <= names
    assert not [name for name in names if name.startswith(("LMRoman", "LMSans", "LMMono"))]
    assert "café, naïve" in text
    assert "Missing character" not in log


def test_families_under_an_eight_bit_encoding_are_left_alone(tmp_path: Path) -> None:
    names, _, _ = compile_tu_font_paper(
        tmp_path, "\\documentclass{article}\n\\usepackage[T1]{fontenc}\n\\usepackage{times}\n"
    )
    assert "NimbusRomNo9L-Regu" in names
    assert not [name for name in names if name.startswith("TeXGyre")]


def test_families_with_tu_font_definitions_are_left_alone(tmp_path: Path) -> None:
    names, _, log = compile_tu_font_paper(tmp_path, "\\documentclass{article}\n\\usepackage{lmodern}\n")
    assert "LMRoman10-Regular-Identity-H" in names
    assert not [name for name in names if name.startswith("TeXGyre")]
    assert undefined_tu_shapes(log) == []


def test_jobname_named_companion_files_are_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TONGTU_HOME", str(tmp_path / "home"))
    workdir = Workdir(tmp_path / "1508.07909")
    workdir.create()
    (workdir.src / "subword.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n"
        "\\InputIfFileExists{\\jobname.data}{}{\\errmessage{missing \\jobname.data}}\n\\end{document}\n"
    )
    (workdir.src / "subword.data").write_text("Data uploaded by the author.\n")

    def work(skill: str, session_dir: Path, **kwargs: object) -> WorkOutcome:
        raise AssertionError("a jobname-named companion file must not need a fix session")

    monkeypatch.setattr(tongtu.model, "work", work)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK, manifest.message
    assert manifest.main_file == "subword.tex"
    assert manifest.fix_session is None
    assert workdir.precompile_pdf.read_bytes().startswith(b"%PDF")
    tree = workdir.sandbox("tex")
    assert (tree / "subword.tex").read_bytes() == workdir.precompile_tex.read_bytes()
    assert (tree / "subword.data").is_file()


def test_shipped_aux_of_the_jobname_is_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TONGTU_HOME", str(tmp_path / "home"))
    workdir = Workdir(tmp_path / "paper")
    workdir.create()
    (workdir.src / "main.tex").write_text("\\documentclass{article}\n\\begin{document}\nBody.\n\\end{document}\n")
    (workdir.src / "main.aux").write_text("\\relax\n\\abx@aux@refcontext{nty/global//global/global}\n")

    def work(skill: str, session_dir: Path, **kwargs: object) -> WorkOutcome:
        raise AssertionError("an aux file shipped in src/ must not need a fix session")

    monkeypatch.setattr(tongtu.model, "work", work)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK, manifest.message
    assert manifest.fix_session is None
    assert any("main.aux" in warning for warning in manifest.warnings)
    assert (workdir.src / "main.aux").is_file()


def test_expansion_keeps_percent_inside_code_and_empties_comments_elsewhere(tmp_path: Path) -> None:
    (tmp_path / "main.tex").write_text(
        "\\documentclass{article}\n"
        "\\usepackage{listings}\n"
        "\\begin{document}\n"
        "Body text. % author note\n"
        "\\input{code}\n"
        "Rate \\verb|50% off| here.\n"
        "\\end{document}\n"
    )
    (tmp_path / "code.tex").write_text(
        "% file header\n"
        "\\begin{lstlisting}\n"
        "x = 1 % keep this\n"
        "\\end{lstlisting}\n"
        "\\begin{comment}\n"
        "hidden % drop this\n"
        "\\end{comment}\n"
    )
    expanded, failure, _ = precompile._expand(tmp_path, "main.tex", [])
    assert expanded is not None, failure
    text = expanded.decode("utf-8")
    assert "Body text. %\n" in text
    assert "author note" not in text
    assert "file header" not in text
    assert "x = 1 % keep this\n" in text
    assert "\\verb|50% off|" in text
    assert "hidden %\n" in text
    assert "drop this" not in text


def test_arxiv_2603_26164_input_in_an_abstract_argument_is_expanded(tmp_path: Path) -> None:
    (tmp_path / "main.tex").write_text(
        "\\documentclass{article}\n"
        "\\abstract{\n\\input{sections/abs}\n}\n"
        "\\begin{document}\n"
        "\\resizebox{1pt}{!}{\\input{fig}}\n"
        "\\end{document}\n"
    )
    (tmp_path / "sections").mkdir()
    (tmp_path / "sections" / "abs.tex").write_text("Abstract sentence.\n")
    (tmp_path / "fig.tex").write_text("figure\n")
    warnings: list[str] = []
    expanded, failure, _ = precompile._expand(tmp_path, "main.tex", warnings)
    assert expanded is not None, failure
    text = expanded.replace(precompile.KEPT_INPUT_MARK, b"\\").decode("utf-8")
    assert text.startswith("\\documentclass{article}\n\\abstract{\nAbstract sentence.\n")
    assert "\\input{sections/abs}" not in text
    assert "\\resizebox{1pt}{!}{\\input{fig}}\n" in text
    [warning] = precompile._kept_input_warnings(text.encode())
    assert warning.startswith("\\input{fig} in an argument of \\resizebox is not expanded")


def test_arxiv_2602_02338_readme_toplevel_inputting_the_document_class_expands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TONGTU_HOME", str(tmp_path / "home"))
    workdir = Workdir(tmp_path / "paper")
    workdir.create()
    (workdir.src / "main.tex").write_text("\\input{config}\n\\begin{document}\nHello world.\n\\end{document}\n")
    (workdir.src / "config.tex").write_text("\\documentclass{article}\n\\usepackage{graphicx}\n")
    (workdir.src / "00README.json").write_text(
        json.dumps({"sources": [{"usage": "toplevel", "filename": "main.tex"}], "spec_version": 1})
    )

    def work(skill: str, session_dir: Path, **kwargs: object) -> WorkOutcome:
        raise AssertionError("a declared main file that inputs the document class must not need a fix session")

    monkeypatch.setattr(tongtu.model, "work", work)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.main_file == "main.tex"
    assert manifest.status is PrecompileStatus.OK, manifest.message
    assert manifest.fix_session is None
    text = workdir.precompile_tex.read_text(encoding="utf-8")
    assert "\\documentclass{article}" in text
    assert "\\begin{document}" in text


def test_arxiv_2607_24653_inputs_in_command_arguments_compile_unexpanded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TONGTU_HOME", str(tmp_path / "home"))
    workdir = Workdir(tmp_path / "2607.24653")
    workdir.create()
    main = (
        "\\documentclass{article}\n"
        "\\usepackage{standalone}\n"
        "\\usepackage{pgfplots}\n"
        "\\begin{document}\n"
        "\\resizebox{0.5\\textwidth}{!}{\\input{figures/benchmark}}\n"
        "\\input{case-study}\n"
        "Closing paragraph.\n"
        "\\end{document}\n"
    )
    case_study = "Case study text.\n\\resizebox{\\columnwidth}{!}{\\input{figures/kernel.tex}}\n"
    benchmark = "\\documentclass{standalone}\n\\begin{document}\nBenchmark figure\n\\end{document}\n"
    kernel = (
        "\\begin{tikzpicture}\n\\begin{axis}\n"
        "\\addplot table [x=step, y=speedup] {\nstep speedup\n1 1.0\n2 1.8\n};\n"
        "\\end{axis}\n\\end{tikzpicture}\n"
    )
    files = {
        "main.tex": main,
        "case-study.tex": case_study,
        "figures/benchmark.tex": benchmark,
        "figures/kernel.tex": kernel,
    }
    for name, content in files.items():
        (workdir.src / name).parent.mkdir(parents=True, exist_ok=True)
        (workdir.src / name).write_text(content)

    def work(skill: str, session_dir: Path, **kwargs: object) -> WorkOutcome:
        raise AssertionError("inputs in command arguments must not need a fix session")

    monkeypatch.setattr(tongtu.model, "work", work)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK, manifest.message
    assert manifest.fix_session is None
    output = workdir.precompile_tex.read_text()
    assert "\\resizebox{0.5\\textwidth}{!}{\\input{figures/benchmark}}\n" in output
    assert "\\resizebox{\\columnwidth}{!}{\\input{figures/kernel.tex}}\n" in output
    assert "Case study text." in output and "Closing paragraph." in output
    assert output.count("\\end{document}") == 1
    assert [warning for warning in manifest.warnings if "is not expanded" in warning] == [
        "\\input{figures/benchmark} in an argument of \\resizebox is not expanded; "
        "TeX reads the file at compile time and its text is not translated, at line 5",
        "\\input{figures/kernel.tex} in an argument of \\resizebox is not expanded; "
        "TeX reads the file at compile time and its text is not translated, at line 7",
    ]
    assert not any("lines still contain" in warning for warning in manifest.warnings)
    for name, content in files.items():
        assert (workdir.src / name).read_text() == content
    text = "".join(page.extract_text() for page in PdfReader(workdir.precompile_pdf).pages)
    assert "Closing paragraph." in text


SOUL_PAPER = (
    "\\documentclass{article}\n\\usepackage{xcolor}\n\\usepackage{soul}\n\\sethlcolor{yellow}\n"
    "\\begin{document}\n"
    "\\hl{高亮的中文段落需要跨行排版，" + "这一句重复几次以便越过行尾，" * 6 + "最后结束。}\n\n"
    "\\ul{带下划线的中文} 与 \\st{带删除线的中文}，以及 \\hl{English highlight}。\n"
    "\\end{document}\n"
)


def test_soul_commands_compile_around_chinese_text(tmp_path: Path) -> None:
    injected = precompile._inject_cjk(SOUL_PAPER.encode("utf-8"), [], FontsConfig())
    (tmp_path / "main.tex").write_bytes(injected)
    completed = xelatex_main(tmp_path)
    assert completed.returncode == 0, completed.stdout[-2000:]
    log = (tmp_path / "main.log").read_text(encoding="utf-8", errors="replace")
    assert "Reconstruction failed" not in log
    assert "xeCJKfntef.sty" in log
    text = "".join(page.extract_text() for page in PdfReader(tmp_path / "main.pdf").pages)
    assert "带下划线的中文" in text
    assert "带删除线的中文" in text


LIGATURES_CLASS = (
    "\\NeedsTeXFormat{LaTeX2e}\n\\ProvidesClass{ligatures}\n\\LoadClass{article}\n"
    "\\RequirePackage{microtype}\n\\DisableLigatures[f]{encoding = *, family = tt*}\n"
)


def test_disable_ligatures_in_a_class_compiles(tmp_path: Path) -> None:
    (tmp_path / "ligatures.cls").write_text(LIGATURES_CLASS, encoding="utf-8")
    paper = "\\documentclass{ligatures}\n\\begin{document}\n中文正文 office\n\\end{document}\n"
    injected = precompile._inject_cjk(paper.encode("utf-8"), [], FontsConfig())
    (tmp_path / "main.tex").write_bytes(injected)
    completed = xelatex_main(tmp_path)
    assert completed.returncode == 0, completed.stdout[-2000:]
    assert (tmp_path / "main.pdf").stat().st_size > 0


def test_px_lengths_in_includegraphics_compile(tmp_path: Path) -> None:
    if subprocess.run(["kpsewhich", "example-image.pdf"], capture_output=True, check=False).returncode != 0:
        pytest.skip("example-image.pdf not installed")
    paper = (
        "\\documentclass{article}\n\\usepackage{graphicx}\n\\begin{document}\n中文正文\n"
        "\\includegraphics[trim={5px 0 0 0},clip,width=40px]{example-image}\n\\end{document}\n"
    )
    warnings: list[str] = []
    injected = precompile._inject_cjk(paper.encode("utf-8"), warnings, FontsConfig())
    assert b"trim={5bp 0 0 0},clip,width=40bp" in injected
    (tmp_path / "main.tex").write_bytes(injected)
    completed = xelatex_main(tmp_path)
    assert completed.returncode == 0, completed.stdout[-2000:]
    assert "Illegal unit of measure" not in completed.stdout


def test_a_float_taller_than_the_page_stops_at_the_page_limit(tmp_path: Path) -> None:
    paper = (
        "\\documentclass{article}\n\\usepackage{float}\n\\usepackage{lineno}\n\\begin{document}\n中文正文\n"
        "\\begin{figure}[H]\n\\rule{1pt}{1.2\\textheight}\n\\caption{过高的图}\n\\end{figure}\n\\end{document}\n"
    )
    injected = precompile._inject_cjk(paper.encode("utf-8"), [], FontsConfig())
    (tmp_path / "main.tex").write_bytes(injected)
    attempt = compiling.attempt_compile(tmp_path, "main.tex")
    assert not attempt.passed
    assert not attempt.outcome.timed_out
    assert attempt.outcome.duration_seconds < compiling.DEFAULT_COMPILE_TIMEOUT_SECONDS / 4
    assert attempt.log_text is not None
    assert f"! tongtu: the document passed {precompile.PAGE_LIMIT} pages" in attempt.log_text
