from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

import tongtu.model
from tongtu import processes
from tongtu.artifacts.common import Note, NotesFile, Session, StopReason
from tongtu.artifacts.precompile import PrecompileStatus
from tongtu.manifests import load_manifest, write_manifest
from tongtu.masking import TableEntry
from tongtu.model.config import FontFamily, FontsConfig, load_config
from tongtu.model.work import WorkOutcome
from tongtu.pipeline import outputs_present
from tongtu.processes import ProcessOutcome
from tongtu.stages import precompile
from tongtu.workdir import Workdir

PLAIN_PAPER = """\\documentclass[11pt]{article}
\\usepackage{graphicx}
\\begin{document}
Hello world.
\\end{document}
"""

LOG_OK = """Output written on main.xdv (7 pages, 12345 bytes).
Overfull \\hbox (10.0pt too wide) in paragraph
LaTeX Warning: Reference `fig:x' on page 1 undefined
LaTeX Warning: Citation `adam' on page 2 undefined
Missing character: There is no ж (U+0436) in font larm1000!
"""

LOG_ERROR = """! Undefined control sequence.
l.42 \\pdfoutput
Output written on main.xdv (0 pages, 8 bytes).
"""


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TONGTU_HOME", str(tmp_path / "home"))


MODES_TABLE = '[modes.fast]\nmodel = "claude-code/m"\n\n[modes.smart]\nmodel = "claude-code/m"\n\n'


def write_config_toml(tmp_path: Path, text: str) -> None:
    path = tmp_path / "home" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(MODES_TABLE + text, encoding="utf-8")


def make_workdir(tmp_path: Path, files: dict[str, str]) -> Workdir:
    workdir = Workdir(tmp_path / "paper")
    workdir.create()
    for name, content in files.items():
        path = workdir.src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return workdir


def wire_expand(
    monkeypatch: pytest.MonkeyPatch, returncode: int = 0, stderr: bytes = b"", timed_out: bool = False
) -> None:
    def run(command: list[str], cwd: Path, timeout: float, **kwargs: object) -> ProcessOutcome:
        stdout = (Path(cwd) / command[-1]).read_bytes() if returncode == 0 and not timed_out else b""
        return ProcessOutcome(
            returncode=returncode, stdout=stdout, stderr=stderr, timed_out=timed_out, duration_seconds=0.1
        )

    monkeypatch.setattr(processes, "run_in_process_group", run)


def wire_latexmk(monkeypatch: pytest.MonkeyPatch, specs: list[dict]) -> dict[str, int]:
    calls = {"compile": 0, "clean": 0}
    other = processes.run_in_process_group

    def run(command: list[str], cwd: Path, timeout: float, **kwargs: object) -> ProcessOutcome:
        if command[0] != "latexmk":
            return other(command, cwd, timeout, **kwargs)
        main = Path(command[-1])
        if "-C" in command:
            calls["clean"] += 1
            (cwd / main.with_suffix(".pdf")).unlink(missing_ok=True)
            (cwd / main.with_suffix(".log")).unlink(missing_ok=True)
            return ProcessOutcome(returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_seconds=0.1)
        spec = specs[min(calls["compile"], len(specs) - 1)]
        calls["compile"] += 1
        if spec.get("timeout"):
            return ProcessOutcome(returncode=-9, stdout=b"", stderr=b"", timed_out=True, duration_seconds=600.0)
        if spec.get("pdf", True):
            (cwd / main.with_suffix(".pdf")).write_bytes(b"%PDF-1.5 fake body")
        (cwd / main.with_suffix(".log")).write_text(spec.get("log", LOG_OK), encoding="utf-8")
        return ProcessOutcome(
            returncode=spec.get("returncode", 0), stdout=b"", stderr=b"", timed_out=False, duration_seconds=2.5
        )

    monkeypatch.setattr(processes, "run_in_process_group", run)
    return calls


FIX_NOTE = {"where": "main.tex:2", "problem": "p", "resolution": "r", "suggestion": "s"}


def wire_work(
    monkeypatch: pytest.MonkeyPatch,
    stop_reason: StopReason = StopReason.FINISHED,
    detail: str = "",
    edit=None,
) -> list[dict]:
    calls: list[dict] = []

    def fake_work(
        skill: str,
        session_dir: Path,
        *,
        mode: str,
        log_path: Path,
        agent_timeout: float | None = None,
        report=None,
        extra_prompt: str = "",
        tongtu_python: bool = False,
    ):
        calls.append({"role": skill, "workdir": session_dir, "trace_path": log_path, "mode": mode})
        if report is not None:
            report("Bash: ls")
        if edit is not None:
            edit(session_dir)
        (session_dir / "notes.json").write_text(json.dumps({"notes": [FIX_NOTE]}), encoding="utf-8")
        session = Session(
            stop_reason=stop_reason, model="claude-code/claude-sonnet-5", effort="low", duration_seconds=4.0
        )
        return WorkOutcome(session=session, detail=detail)

    monkeypatch.setattr(tongtu.model, "work", fake_work)
    return calls


def run_ok_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> tuple[Workdir, dict]:
    workdir = make_workdir(tmp_path, files)
    wire_expand(monkeypatch)
    calls = wire_latexmk(monkeypatch, [{}])
    return workdir, calls


def test_main_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"notes.tex": "no class here\n", "old.tex": "% \\documentclass{article}\n"})
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.MAIN_NOT_FOUND
    assert manifest.main_file == ""
    assert manifest.report is None
    assert "\\documentclass" in manifest.message
    assert workdir.manifest_path("precompile").is_file()
    assert not outputs_present(workdir, "precompile")


def test_main_ambiguous_lists_candidates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paper = PLAIN_PAPER
    workdir = make_workdir(tmp_path, {"a.tex": paper, "b.tex": paper})
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.MAIN_AMBIGUOUS
    assert "a.tex" in manifest.message
    assert "b.tex" in manifest.message


def test_main_selection_prefers_begin_document(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir, _ = run_ok_setup(
        tmp_path, monkeypatch, {"style.tex": "\\documentclass{article}\n", "paper.tex": PLAIN_PAPER}
    )
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert manifest.main_file == "paper.tex"


def test_main_selection_prefers_main_basename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER, "supplement.tex": PLAIN_PAPER})
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert manifest.main_file == "main.tex"


def test_expand_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": PLAIN_PAPER})
    wire_expand(monkeypatch, returncode=1, stderr=b"missing input file body.tex\n")
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.EXPAND_FAILED
    assert manifest.main_file == "main.tex"
    assert "exited with code 1" in manifest.message
    assert any("body.tex" in line for line in manifest.warnings)


def test_expand_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": PLAIN_PAPER})
    wire_expand(monkeypatch, returncode=-9, timed_out=True)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.EXPAND_FAILED
    assert manifest.main_file == "main.tex"
    assert str(precompile.LATEXPAND_TIMEOUT_SECONDS) in manifest.message
    assert "\\input{main}" in manifest.message


def test_expand_result_must_be_a_complete_document(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": "\\documentclass{article}\n\\begin{document}\ntruncated\n"})
    wire_expand(monkeypatch)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.EXPAND_FAILED
    assert "\\end{document}" in manifest.message


def test_ok_without_fix_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir, calls = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert manifest.main_file == "main.tex"
    assert manifest.fix_session is None
    assert manifest.message == ""
    assert manifest.report is not None
    assert manifest.report.pages == 7
    assert manifest.report.pdf_bytes > 0
    assert manifest.report.overfull_hboxes == 1
    assert manifest.report.undefined_references == 1
    assert manifest.report.undefined_citations == 1
    assert manifest.report.missing_characters == 1
    assert "1 missing character in the compiled PDF (font has no glyph): ж x1" in manifest.warnings
    assert manifest.report.duration_seconds > 0
    assert calls == {"compile": 1, "clean": 1}
    assert outputs_present(workdir, "precompile")
    tree = workdir.build / "sandbox" / "tex"
    assert (tree / "main.tex").read_bytes() == workdir.precompile_tex.read_bytes()
    assert sorted(path.name for path in tree.iterdir()) == ["main.tex"]
    assert workdir.precompile_pdf.read_bytes().startswith(b"%PDF")
    assert not (tree / "fonts").exists()
    assert not (workdir.build / "fonts").exists()
    written = json.loads(workdir.manifest_path("precompile").read_text(encoding="utf-8"))
    assert written["status"] == "ok"
    assert written["report"]["pages"] == 7


def test_injects_xecjk_after_documentclass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    precompile.run(workdir, mode="fast")
    output = (workdir.build / "precompile.tex").read_text(encoding="utf-8")
    assert (
        output.index("\\documentclass")
        < output.index("\\usepackage[AutoFakeBold=2]{xeCJK}")
        < output.index("\\begin{document}")
    )
    assert "% ---- injected by tongtu (precompile) ----" in output
    assert "\\setCJKmainfont{LXGWWenKai-Light}[Extension=.ttf," in output


def test_tu_font_substitutes_cover_the_psnfss_families() -> None:
    assert precompile.TU_FONT_SUBSTITUTES == {
        "ptm": "texgyretermes",
        "ppl": "texgyrepagella",
        "pplx": "texgyrepagella",
        "pplj": "texgyrepagella",
        "phv": "texgyreheros",
        "pcr": "texgyrecursor",
    }


def test_font_substitution_defines_one_gyre_font_per_family() -> None:
    fragment = precompile._font_substitution({"ptm": "texgyretermes", "pplx": "texgyrepagella"})
    assert fragment.startswith(precompile.FONT_SUBSTITUTION_HEAD)
    assert fragment.endswith(precompile.FONT_SUBSTITUTION_TAIL)
    definitions = fragment[len(precompile.FONT_SUBSTITUTION_HEAD) : -len(precompile.FONT_SUBSTITUTION_TAIL)]
    assert definitions == (
        b"\\@namedef{tongtu@gyre@ptm}{texgyretermes}\n\\@namedef{tongtu@gyre@pplx}{texgyrepagella}\n"
    )


def test_font_substitution_runs_at_begin_document_for_each_slot() -> None:
    tail = precompile.FONT_SUBSTITUTION_TAIL
    hook = tail[tail.index(b"\\AddToHook{begindocument/before}") :]
    assert b"\\ifx\\tongtu@encoding\\tongtu@tu" in hook
    assert hook.index(b"\\tongtu@substitute{rm}\\setmainfont") < hook.index(b"\\fi}")
    assert b"\\tongtu@substitute{sf}\\setsansfont" in hook
    assert b"\\tongtu@substitute{tt}\\setmonofont" in hook
    assert b"\\IfFileExists{tu\\tongtu@family.fd}" in tail


def test_author_font_families_are_captured_before_fontspec_resets_them() -> None:
    output = precompile._inject_cjk(PLAIN_PAPER.encode("utf-8"), [], FontsConfig())
    xecjk = output.index(b"\\usepackage[AutoFakeBold=2]{xeCJK}")
    assert output.index(b"\\documentclass") < output.index(b"\\edef\\tongtu@author@rm{\\rmdefault}") < xecjk
    assert xecjk < output.index(b"\\edef\\tongtu@fontspec@rm{\\rmdefault}") < output.index(b"\\begin{document}")
    assert output.index(b"\\@namedef{tongtu@gyre@ptm}{texgyretermes}") < output.index(b"\\XeTeXlinebreaklocale")


ACMART_GUARD = b"\\makeatletter\\let\\ACM@origbaselinestretch\\baselinestretch\\makeatother\n"


def test_acmart_keeps_the_line_spread_past_its_baselinestretch_check() -> None:
    paper = PLAIN_PAPER.replace("\\documentclass[11pt]{article}", "\\documentclass[sigconf]{acmart}")
    output = precompile._inject_cjk(paper.encode("utf-8"), [], FontsConfig())
    guard = output.index(ACMART_GUARD)
    assert output.index(b"\\linespread{1.4}") < guard < output.rindex(b"% ---- end tongtu (precompile) ----")
    assert guard < output.index(b"\\begin{document}")


def test_the_injected_block_starts_with_stand_ins_for_pdftex_commands() -> None:
    output = precompile._inject_cjk(PLAIN_PAPER.encode("utf-8"), [], FontsConfig())
    head = output.rindex(b"% ---- injected by tongtu (precompile) ----\n")
    stand_ins = (
        b"\\providecommand\\pdfglyphtounicode[2]{}\n",
        b"\\ifdefined\\pdfsuppressptexinfo\\else\\newcount\\pdfsuppressptexinfo\\fi\n",
        b"\\providecommand\\DeclareUnicodeCharacter[2]{",
    )
    positions = [output.index(stand_in) for stand_in in stand_ins]
    assert head < positions[0] < positions[1] < positions[2] < output.index(b"{xeCJK}")


def test_other_classes_do_not_touch_the_acmart_baselinestretch() -> None:
    output = precompile._inject_cjk(PLAIN_PAPER.encode("utf-8"), [], FontsConfig())
    assert b"\\linespread{1.4}\n" + precompile.SOUL_CJK + b"% ---- end tongtu (precompile) ----\n" in output
    assert b"ACM@origbaselinestretch" not in output


DEFAULT_MAIN_LINE = "\\setCJKmainfont{LXGWWenKai-Light}[Extension=.ttf,BoldFont=LXGWWenKai-Medium]"

DEFAULT_SANS_LINE = "\\setCJKsansfont{SourceHanSansSC-Regular}[Extension=.otf,BoldFont=SourceHanSansSC-Bold]"


def injected_output(workdir: Workdir) -> str:
    return (workdir.build / "precompile.tex").read_text(encoding="utf-8")


def fallback_warnings(warnings: list[str], slot: str) -> list[str]:
    return [line for line in warnings if f"the {slot} font family" in line and "used instead" in line]


def test_injects_default_fonts_without_config_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    manifest = precompile.run(workdir, mode="fast")
    output = injected_output(workdir)
    assert "\\usepackage[AutoFakeBold=2]{xeCJK}\n" in output
    assert f"{DEFAULT_MAIN_LINE}\n{DEFAULT_SANS_LINE}\n\\setCJKmonofont{{LXGWWenKai-Light}}[Extension=.ttf]\n" in output
    for leftover in ("Path=", "IfFontExistsTF", "Hiragino"):
        assert leftover not in output
    assert not any("config.toml" in line for line in manifest.warnings)


def test_fonts_config_rejects_system_font_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config_toml(tmp_path, '[fonts]\nmain = "Noto Serif CJK SC"\nsans = "Noto Sans CJK SC"\n')
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    manifest = precompile.run(workdir, mode="fast")
    output = injected_output(workdir)
    assert manifest.status is PrecompileStatus.OK
    assert DEFAULT_MAIN_LINE in output
    assert DEFAULT_SANS_LINE in output
    assert "Noto" not in output
    rejected = [line for line in manifest.warnings if "not a font file" in line]
    assert len(rejected) == 2
    assert any("main font Noto Serif CJK SC" in line for line in rejected)
    assert any("sans font Noto Sans CJK SC" in line for line in rejected)
    assert len(fallback_warnings(manifest.warnings, "main")) == 1
    assert len(fallback_warnings(manifest.warnings, "sans")) == 1


def test_fonts_config_string_family_has_no_bold_font(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config_toml(tmp_path, '[fonts]\nmain = "LXGWWenKai-Medium.ttf"\n')
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    manifest = precompile.run(workdir, mode="fast")
    output = injected_output(workdir)
    assert "\\setCJKmainfont{LXGWWenKai-Medium}[Extension=.ttf]\n" in output
    assert "\\setCJKmonofont{LXGWWenKai-Medium}[Extension=.ttf]\n" in output
    assert DEFAULT_SANS_LINE in output
    assert not any("config.toml" in line for line in manifest.warnings)


def test_fonts_config_family_table_sets_bold_font(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config_toml(
        tmp_path, '[fonts]\nmain = { regular = "LXGWWenKai-Medium.ttf", bold = "LXGWWenKai-Light.ttf" }\n'
    )
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    manifest = precompile.run(workdir, mode="fast")
    output = injected_output(workdir)
    assert "\\setCJKmainfont{LXGWWenKai-Medium}[Extension=.ttf,BoldFont=LXGWWenKai-Light]\n" in output
    assert "\\setCJKmonofont{LXGWWenKai-Medium}[Extension=.ttf]\n" in output
    assert not any("config.toml" in line for line in manifest.warnings)


def test_a_bold_font_with_another_extension_gets_its_own_extension() -> None:
    fonts = FontsConfig(main=FontFamily(regular="LXGWWenKai-Medium.ttf", bold="SourceHanSansSC-Bold.otf"))
    output = precompile._inject_cjk(PLAIN_PAPER.encode("utf-8"), [], fonts)
    assert (
        b"\\setCJKmainfont{LXGWWenKai-Medium}"
        b"[Extension=.ttf,BoldFont=SourceHanSansSC-Bold,BoldFeatures={Extension=.otf}]\n"
    ) in output


def test_fonts_config_external_file_is_referenced_by_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    font_path = tmp_path / "custom" / "MyFont.otf"
    font_path.parent.mkdir(parents=True)
    font_path.write_bytes(b"font-bytes")
    write_config_toml(tmp_path, f'[fonts]\nmain = "{font_path}"\n')
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    manifest = precompile.run(workdir, mode="fast")
    output = injected_output(workdir)
    assert manifest.status is PrecompileStatus.OK
    assert "\\setCJKmainfont{MyFont}[Extension=.otf]\n" in output
    assert str(font_path.parent) not in output
    assert not (workdir.build / "sandbox" / "tex" / "fonts").exists()


def test_fonts_config_family_with_missing_regular_falls_back_as_a_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config_toml(tmp_path, '[fonts]\nmain = { regular = "Ghost.ttf", bold = "LXGWWenKai-Medium.ttf" }\n')
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    manifest = precompile.run(workdir, mode="fast")
    output = injected_output(workdir)
    assert manifest.status is PrecompileStatus.OK
    assert DEFAULT_MAIN_LINE in output
    assert output.count("LXGWWenKai-Medium") == 1
    assert any("main.regular font file Ghost.ttf" in line and "skipped" in line for line in manifest.warnings)
    assert len(fallback_warnings(manifest.warnings, "main")) == 1


def test_fonts_config_family_with_missing_bold_falls_back_as_a_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config_toml(tmp_path, '[fonts]\nmain = { regular = "LXGWWenKai-Medium.ttf", bold = "Ghost.ttf" }\n')
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    manifest = precompile.run(workdir, mode="fast")
    output = injected_output(workdir)
    assert DEFAULT_MAIN_LINE in output
    assert "\\setCJKmainfont{LXGWWenKai-Medium}" not in output
    assert "\\setCJKmonofont{LXGWWenKai-Light}[Extension=.ttf]\n" in output
    assert any("main.bold font file Ghost.ttf" in line and "skipped" in line for line in manifest.warnings)
    assert len(fallback_warnings(manifest.warnings, "main")) == 1


def test_fonts_config_family_with_both_files_missing_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config_toml(tmp_path, '[fonts]\nsans = { regular = "Ghost.otf", bold = "Ghost-Bold.otf" }\n')
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    manifest = precompile.run(workdir, mode="fast")
    output = injected_output(workdir)
    assert DEFAULT_SANS_LINE in output
    assert "Ghost" not in output
    assert any("sans.regular font file Ghost.otf" in line for line in manifest.warnings)
    assert any("sans.bold font file Ghost-Bold.otf" in line for line in manifest.warnings)
    assert len(fallback_warnings(manifest.warnings, "sans")) == 1


def test_fonts_config_missing_string_file_falls_back_to_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config_toml(tmp_path, '[fonts]\nmain = "Ghost.ttf"\nsans = "Ghost.otf"\n')
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    manifest = precompile.run(workdir, mode="fast")
    output = injected_output(workdir)
    assert manifest.status is PrecompileStatus.OK
    assert DEFAULT_MAIN_LINE in output
    assert DEFAULT_SANS_LINE in output
    assert any("main font file Ghost.ttf" in line and "skipped" in line for line in manifest.warnings)
    assert any("sans font file Ghost.otf" in line and "skipped" in line for line in manifest.warnings)
    assert len(fallback_warnings(manifest.warnings, "main")) == 1
    assert len(fallback_warnings(manifest.warnings, "sans")) == 1


def test_fonts_config_list_is_rejected_and_defaults_apply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config_toml(tmp_path, '[fonts]\nmain = ["Source Han Serif SC", "LXGWWenKai-Light.ttf"]\n')
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    config, detail = load_config()
    assert config is None
    assert "main" in detail
    manifest = precompile.run(workdir, mode="fast")
    output = injected_output(workdir)
    assert manifest.status is PrecompileStatus.OK
    assert DEFAULT_MAIN_LINE in output
    assert DEFAULT_SANS_LINE in output


def test_fonts_config_old_bold_key_is_rejected_and_defaults_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config_toml(tmp_path, '[fonts]\nmain = "LXGWWenKai-Medium.ttf"\nbold = "LXGWWenKai-Light.ttf"\n')
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    config, detail = load_config()
    assert config is None
    assert "fonts.bold" in detail
    manifest = precompile.run(workdir, mode="fast")
    output = injected_output(workdir)
    assert manifest.status is PrecompileStatus.OK
    assert DEFAULT_MAIN_LINE in output


def test_fonts_config_overrides_sans_and_mono(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config_toml(tmp_path, '[fonts]\nsans = "LXGWWenKai-Medium.ttf"\nmono = "LXGWWenKai-Medium.ttf"\n')
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    precompile.run(workdir, mode="fast")
    output = injected_output(workdir)
    assert "\\setCJKsansfont{LXGWWenKai-Medium}[Extension=.ttf]\n" in output
    assert "\\setCJKmonofont{LXGWWenKai-Medium}[Extension=.ttf]\n" in output
    assert DEFAULT_MAIN_LINE in output
    assert "SourceHanSansSC" not in output


def test_fonts_config_missing_mono_falls_back_to_main_regular(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config_toml(tmp_path, '[fonts]\nmain = "LXGWWenKai-Medium.ttf"\nmono = "Ghost.ttf"\n')
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    manifest = precompile.run(workdir, mode="fast")
    output = injected_output(workdir)
    assert "\\setCJKmonofont{LXGWWenKai-Medium}[Extension=.ttf]\n" in output
    assert any("mono font file Ghost.ttf" in line and "skipped" in line for line in manifest.warnings)
    assert fallback_warnings(manifest.warnings, "main") == []


def test_inject_passes_through_existing_xecjk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paper = PLAIN_PAPER.replace("\\usepackage{graphicx}", "\\usepackage{graphicx}\n\\usepackage{xeCJK}")
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": paper})
    precompile.run(workdir, mode="fast")
    output = (workdir.build / "precompile.tex").read_text(encoding="utf-8")
    assert "AutoFakeBold" not in output
    assert output == BEFORE_CLASS_HOOKS + paper


def test_inject_passes_through_ctex_class(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paper = PLAIN_PAPER.replace("\\documentclass[11pt]{article}", "\\documentclass{ctexart}")
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": paper})
    precompile.run(workdir, mode="fast")
    output = (workdir.build / "precompile.tex").read_text(encoding="utf-8")
    assert "AutoFakeBold" not in output
    assert output == BEFORE_CLASS_HOOKS + paper


BEFORE_CLASS_HOOKS = (
    "% ---- injected by tongtu (precompile) ----\n"
    "\\AddToHook{package/microtype/after}{\\renewcommand*\\DisableLigatures[2][]{}}\n"
    "\\makeatletter\\AddToHook{shipout/after}{\\ifnum\\ReadonlyShipoutCounter>1500 "
    "\\errmessage{tongtu: the document passed 1500 pages; a float or a loop keeps adding empty pages}"
    "\\@@input tongtu-page-limit \\fi}\\makeatother\n"
    "% ---- end tongtu (precompile) ----\n"
)


def test_the_ligatures_and_page_limit_hooks_come_before_the_documentclass() -> None:
    paper = "\\newif\\iffinal\n" + PLAIN_PAPER
    output = precompile._inject_cjk(paper.encode("utf-8"), [], FontsConfig()).decode("utf-8")
    assert output.startswith("\\newif\\iffinal\n" + BEFORE_CLASS_HOOKS + "\\documentclass[11pt]{article}\n")
    assert output.index("\\documentclass") < output.index("\\usepackage[AutoFakeBold=2]{xeCJK}")


def test_the_class_hooks_come_before_a_documentclass_over_several_lines() -> None:
    paper = PLAIN_PAPER.replace("\\documentclass[11pt]{article}", "\\documentclass[11pt]{%\narticle}")
    output = precompile._inject_cjk(paper.encode("utf-8"), [], FontsConfig()).decode("utf-8")
    assert output.startswith(BEFORE_CLASS_HOOKS + "\\documentclass[11pt]{%\narticle}\n% ---- injected by tongtu")


def test_without_a_documentclass_the_class_hooks_open_the_file() -> None:
    paper = PLAIN_PAPER.replace("\\documentclass[11pt]{article}\n", "")
    output = precompile._inject_cjk(paper.encode("utf-8"), [], FontsConfig()).decode("utf-8")
    assert output.startswith(BEFORE_CLASS_HOOKS + "% ---- injected by tongtu (precompile) ----\n\\providecommand")


def test_the_injected_block_maps_soul_commands_to_xecjkfntef() -> None:
    output = precompile._inject_cjk(PLAIN_PAPER.encode("utf-8"), [], FontsConfig()).decode("utf-8")
    block = output[output.index("\\usepackage[AutoFakeBold=2]{xeCJK}") : output.index("\\begin{document}")]
    hook = block.index("\\AddToHook{package/soul/after}{%\n  \\RequirePackage{xeCJKfntef}%")
    assert block.index("\\linespread{1.4}") < hook < block.index("% ---- end tongtu (precompile) ----")
    assert "\\RenewDocumentCommand\\hl{m}{\\CJKunderanyline{0pt}{\\SOUL@hlcolor{" in block
    assert "\\RenewDocumentCommand\\ul{m}{\\CJKunderline{#1}}" in block
    assert "\\RenewDocumentCommand\\st{m}{\\CJKsout{#1}}" in block


def test_inject_replaces_cjkutf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paper = """\\documentclass{article}
\\usepackage{CJKutf8}
\\usepackage{amsmath,CJKspace}
\\begin{document}
\\begin{CJK*}{UTF8}{gbsn}
\\CJKfamily{gbsn}
正文保留。
\\end{CJK*}
\\end{document}
"""
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": paper})
    manifest = precompile.run(workdir, mode="fast")
    output = (workdir.build / "precompile.tex").read_text(encoding="utf-8")
    assert manifest.status is PrecompileStatus.OK
    assert "CJKutf8" not in output
    assert "\\begin{CJK*}" not in output
    assert "\\end{CJK*}" not in output
    assert "\\CJKfamily" not in output
    assert "\\usepackage{amsmath}" in output
    assert "\\usepackage[AutoFakeBold=2]{xeCJK}" in output
    assert "正文保留。" in output
    assert any("CJKutf8" in line for line in manifest.warnings)


def test_bbl_is_inlined_when_exactly_one_bibliography(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paper = PLAIN_PAPER.replace("Hello world.", "Hello world.\n\\bibliography{refs}")
    files = {"main.tex": paper, "main.bbl": "\\begin{thebibliography}{1}\n\\end{thebibliography}\n"}
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, files)
    manifest = precompile.run(workdir, mode="fast")
    output = (workdir.build / "precompile.tex").read_text(encoding="utf-8")
    assert "\\begin{thebibliography}" in output
    assert "\\bibliography{refs}" not in output
    assert any("main.bbl" in line and "inlined" in line for line in manifest.warnings)


def test_bbl_not_inlined_when_ambiguous(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paper = PLAIN_PAPER.replace("Hello world.", "\\bibliography{refs}\n\\bibliography{refs}")
    files = {"main.tex": paper, "main.bbl": "\\begin{thebibliography}{1}\n\\end{thebibliography}\n"}
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, files)
    manifest = precompile.run(workdir, mode="fast")
    output = (workdir.build / "precompile.tex").read_text(encoding="utf-8")
    assert "thebibliography" not in output
    assert any("not inlined" in line for line in manifest.warnings)


def test_first_failure_starts_a_fix_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": PLAIN_PAPER})
    wire_expand(monkeypatch)
    calls = wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}, {}])
    work_calls = wire_work(monkeypatch)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert manifest.fix_session is not None
    assert manifest.fix_session.stop_reason == "finished"
    assert manifest.fix_session.duration_seconds >= 0
    assert calls == {"compile": 2, "clean": 2}
    assert work_calls[0]["role"] == "precompile_fix"
    assert work_calls[0]["workdir"] == workdir.build / "sandbox" / "tex"
    assert work_calls[0]["trace_path"] == workdir.logs / "precompile-fix.jsonl"
    assert work_calls[0]["mode"] == "fast"
    assert load_manifest(workdir.notes, NotesFile) == NotesFile(notes=[Note(session="precompile_fix", **FIX_NOTE)])


def test_a_rerun_drops_the_notes_of_the_last_fix_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": PLAIN_PAPER})
    kept = Note(session="translate", **FIX_NOTE)
    write_manifest(workdir.notes, NotesFile(notes=[Note(session="precompile_fix", **FIX_NOTE), kept]))
    (workdir.logs / "precompile-fix.raw.jsonl").write_text("stale", encoding="utf-8")
    wire_expand(monkeypatch)
    wire_latexmk(monkeypatch, [{}])
    work_calls = wire_work(monkeypatch)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert work_calls == []
    assert load_manifest(workdir.notes, NotesFile) == NotesFile(notes=[kept])
    assert not (workdir.logs / "precompile-fix.raw.jsonl").exists()


def test_fix_session_error_still_goes_to_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": PLAIN_PAPER})
    wire_expand(monkeypatch)
    calls = wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}, {}])
    wire_work(monkeypatch, stop_reason=StopReason.ERROR, detail="运行时 claude_code 不在 PATH 里")
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert manifest.fix_session is not None
    assert manifest.fix_session.stop_reason == "error"
    assert any("the fix session ended with error" in line and "claude_code" in line for line in manifest.warnings)
    assert calls == {"compile": 2, "clean": 2}
    assert outputs_present(workdir, "precompile")


def test_fix_session_error_then_verification_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": PLAIN_PAPER})
    wire_expand(monkeypatch)
    calls = wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}])
    wire_work(monkeypatch, stop_reason=StopReason.ERROR, detail="运行时 claude_code 不在 PATH 里")
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.COMPILE_FAILED
    assert manifest.fix_session is not None
    assert manifest.fix_session.stop_reason == "error"
    assert any("the fix session ended with error" in line for line in manifest.warnings)
    assert manifest.message.startswith("after the fix session the verify compile still fails the exit checks:")
    assert calls == {"compile": 2, "clean": 1}
    assert not outputs_present(workdir, "precompile")


def test_fix_session_timeout_still_goes_to_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": PLAIN_PAPER})
    wire_expand(monkeypatch)
    wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}, {}])
    wire_work(monkeypatch, stop_reason=StopReason.TIMEOUT)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert manifest.fix_session is not None
    assert manifest.fix_session.stop_reason == "timeout"
    assert any("timeout" in line for line in manifest.warnings)


def test_final_verification_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": PLAIN_PAPER})
    wire_expand(monkeypatch)
    wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}])
    wire_work(monkeypatch)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.COMPILE_FAILED
    assert manifest.report is None
    assert "verify" in manifest.message
    assert "! Undefined control sequence." in manifest.message
    assert not (workdir.build / "precompile.tex").exists()


def test_first_compile_timeout_skips_the_fix_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": PLAIN_PAPER})
    wire_expand(monkeypatch)
    wire_latexmk(monkeypatch, [{"timeout": True}])
    work_calls = wire_work(monkeypatch)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.COMPILE_FAILED
    assert "timeout" in manifest.message
    assert work_calls == []
    assert manifest.fix_session is None


def test_timeouts_reach_latexmk_and_the_fix_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": PLAIN_PAPER})
    wire_expand(monkeypatch)
    wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}, {"timeout": True}])
    wire_work(monkeypatch)
    latexmk_timeouts: list[float | None] = []
    wired_run = processes.run_in_process_group

    def run(command: list[str], cwd: Path, timeout: float | None, **kwargs: object) -> ProcessOutcome:
        if command[0] == "latexmk" and "-C" not in command:
            latexmk_timeouts.append(timeout)
        return wired_run(command, cwd, timeout, **kwargs)

    agent_timeouts: list[float | None] = []
    wired_work = tongtu.model.work

    def work(*args: object, agent_timeout: float | None = None, **kwargs: object) -> object:
        agent_timeouts.append(agent_timeout)
        return wired_work(*args, agent_timeout=agent_timeout, **kwargs)

    monkeypatch.setattr(processes, "run_in_process_group", run)
    monkeypatch.setattr(tongtu.model, "work", work)
    manifest = precompile.run(workdir, mode="fast", compile_timeout=900, agent_timeout=5400)
    assert manifest.status is PrecompileStatus.COMPILE_FAILED
    assert latexmk_timeouts == [900, 900]
    assert agent_timeouts == [5400]
    assert "900s timeout" in manifest.message
    assert "--compile-timeout" in manifest.message


def test_zero_pages_fails_the_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": PLAIN_PAPER})
    wire_expand(monkeypatch)
    wire_latexmk(monkeypatch, [{"log": "Output written on main.xdv (0 pages, 8 bytes).\n"}])
    wire_work(monkeypatch)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.COMPILE_FAILED
    assert "page count" in manifest.message


def test_rerun_clears_previous_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"broken.tex": "no documentclass\n"})
    (workdir.build / "sandbox" / "tex").mkdir(parents=True)
    (workdir.build / "sandbox" / "tex" / "main.pdf").write_bytes(b"stale")
    (workdir.build / "precompile.tex").write_text("stale", encoding="utf-8")
    (workdir.logs / "precompile-fix.jsonl").write_text("stale", encoding="utf-8")
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.MAIN_NOT_FOUND
    assert not (workdir.build / "sandbox" / "tex").exists()
    assert not (workdir.build / "precompile.tex").exists()
    assert not (workdir.logs / "precompile-fix.jsonl").exists()


def test_report_traces_the_compile_actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER})
    actions: list[tuple[str, str]] = []
    manifest = precompile.run(workdir, mode="fast", report=lambda status, summary: actions.append((status, summary)))
    assert manifest.status is PrecompileStatus.OK
    assert actions == [("compiling", "main.tex")]


def test_report_traces_the_fix_session_and_verify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": PLAIN_PAPER})
    wire_expand(monkeypatch)
    wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}, {}])
    wire_work(monkeypatch)
    actions: list[tuple[str, str]] = []
    manifest = precompile.run(workdir, mode="fast", report=lambda status, summary: actions.append((status, summary)))
    assert manifest.status is PrecompileStatus.OK
    assert actions == [
        ("compiling", "main.tex"),
        ("fix session", "running"),
        ("fix session", "Bash: ls"),
        ("verifying", "main.tex"),
    ]


def wire_missing_inputs(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []

    def run(command: list[str], cwd: Path, timeout: float, **kwargs: object) -> ProcessOutcome:
        assert command[:-1] == list(precompile.LATEXPAND_COMMAND)
        calls.append((cwd / command[-1]).resolve().parent)
        source = (cwd / command[-1]).read_bytes()
        for name in ("macros_new", "new_cmds", "wrong/body", "sections/body"):
            marker = b"\\include{" + name.encode() + b"}"
            if marker not in [line.strip() for line in source.splitlines()]:
                continue
            path = cwd / (name + ".tex")
            if not path.is_file():
                return ProcessOutcome(
                    returncode=2,
                    stdout=b"incomplete expansion must never become the main file",
                    stderr=f"ERROR: Could not find file [{name}.tex]\n".encode(),
                    timed_out=False,
                    duration_seconds=0.1,
                )
            source = source.replace(marker, path.read_bytes())
        return ProcessOutcome(returncode=0, stdout=source, stderr=b"", timed_out=False, duration_seconds=0.1)

    monkeypatch.setattr(processes, "run_in_process_group", run)
    return calls


def missing_input_paper() -> str:
    return PLAIN_PAPER.replace("\\begin{document}", "\\include{macros_new}\n\\include{new_cmds}\n\\begin{document}")


@pytest.mark.parametrize("main_file", ["main.tex", "subword.tex"])
@pytest.mark.parametrize("stop_reason", [StopReason.FINISHED, StopReason.ERROR, StopReason.TIMEOUT])
def test_arxiv_1905_12322v3_missing_legacy_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_reason: StopReason, main_file: str
) -> None:
    source = missing_input_paper().replace("Hello world.", "Hello world.\n\\bibliography{refs}")
    workdir = make_workdir(
        tmp_path,
        {main_file: source, str(Path(main_file).with_suffix(".bbl")): "Bibliography content\n", "local.sty": "old"},
    )
    expansions = wire_missing_inputs(monkeypatch)
    latexmk = wire_latexmk(monkeypatch, [{}])

    def edit(tree: Path) -> None:
        diagnostic = (tree / precompile.EXPAND_LOG_FILENAME).read_text()
        assert f"Main file: {main_file}" in diagnostic
        assert f"{main_file}:3: " + r"\include{macros_new}" in diagnostic
        assert f"{main_file}:4: " + r"\include{new_cmds}" in diagnostic
        assert "ERROR: Could not find file [macros_new.tex]" in diagnostic
        assert (tree / main_file).read_text() == source
        (tree / main_file).write_text(source.replace("\\include{", "%\\include{"))
        (tree / "local.sty").write_text("repaired")
        workdir.precompile_fix_log.write_text("one session\n")

    calls = wire_work(monkeypatch, stop_reason, edit=edit)
    manifest = precompile.run(workdir, mode="fast")
    tree = workdir.sandbox("tex")
    assert manifest.status is PrecompileStatus.OK
    assert manifest.fix_session is not None and manifest.fix_session.stop_reason == str(stop_reason)
    assert manifest.report is not None and manifest.report.pdf_bytes > 0
    assert len(calls) == 1
    assert expansions == [workdir.src.resolve(), tree.resolve()]
    assert latexmk == {"compile": 1, "clean": 2}
    assert (workdir.src / main_file).read_text() == source
    assert (workdir.src / "local.sty").read_text() == "old"
    assert (tree / "local.sty").read_text() == "repaired"
    assert not (tree / "macros_new.tex").exists() and not (tree / "new_cmds.tex").exists()
    output = workdir.precompile_tex.read_text()
    assert "Hello world." in output and "Bibliography content" in output
    assert "\\usepackage[AutoFakeBold=2]{xeCJK}" in output
    assert "incomplete expansion" not in output
    assert outputs_present(workdir, "precompile")
    assert workdir.precompile_fix_log.read_text() == "one session\n"
    written = json.loads(workdir.manifest_path("precompile").read_text())
    assert written["fix_session"]["stop_reason"] == str(stop_reason)
    assert written["status"] == "ok"


def test_missing_input_path_repair_inlines_body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = PLAIN_PAPER.replace("Hello world.", "\\include{wrong/body}")
    workdir = make_workdir(tmp_path, {"main.tex": source, "sections/body.tex": "Essential body content."})
    wire_missing_inputs(monkeypatch)
    wire_latexmk(monkeypatch, [{}])

    def edit(tree: Path) -> None:
        (tree / "main.tex").write_text(source.replace("wrong/body", "sections/body"))

    calls = wire_work(monkeypatch, edit=edit)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert len(calls) == 1
    assert "Essential body content." in workdir.precompile_tex.read_text()
    assert "\\include{sections/body}" not in workdir.precompile_tex.read_text()
    assert (workdir.src / "main.tex").read_text() == source


@pytest.mark.parametrize("stop_reason", [StopReason.FINISHED, StopReason.ERROR, StopReason.TIMEOUT])
@pytest.mark.parametrize("partial_repair", [False, True])
def test_missing_input_unresolved_fails_strict_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_reason: StopReason, partial_repair: bool
) -> None:
    source = missing_input_paper()
    workdir = make_workdir(tmp_path, {"main.tex": source})
    expansions = wire_missing_inputs(monkeypatch)
    latexmk = wire_latexmk(monkeypatch, [{}])

    def edit(tree: Path) -> None:
        if partial_repair:
            (tree / "main.tex").write_text(source.replace("\\include{macros_new}", "%\\include{macros_new}"))
        (tree / "expanded.tex").write_text(PLAIN_PAPER)
        (tree / "main.pdf").write_bytes(b"%PDF agent result cannot bypass strict expansion")

    calls = wire_work(monkeypatch, stop_reason, edit=edit)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.EXPAND_FAILED
    assert manifest.fix_session is not None and manifest.fix_session.stop_reason == str(stop_reason)
    assert manifest.report is None
    assert ("new_cmds.tex" if partial_repair else "macros_new.tex") in manifest.message
    assert len(calls) == 1 and len(expansions) == 2
    assert latexmk == {"compile": 0, "clean": 0}
    assert (workdir.src / "main.tex").read_text() == source
    assert not workdir.precompile_tex.exists() and not workdir.precompile_pdf.exists()
    assert not outputs_present(workdir, "precompile")
    written = json.loads(workdir.manifest_path("precompile").read_text())
    assert written["status"] == "expand_failed"
    assert written["fix_session"]["stop_reason"] == str(stop_reason)


@pytest.mark.parametrize("spec", [{"returncode": 1, "log": LOG_ERROR}, {"timeout": True}, {"pdf": False}])
def test_expansion_fix_does_not_start_second_compile_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spec: dict
) -> None:
    source = missing_input_paper()
    workdir = make_workdir(tmp_path, {"main.tex": source})
    wire_missing_inputs(monkeypatch)
    latexmk = wire_latexmk(monkeypatch, [spec])

    def edit(tree: Path) -> None:
        (tree / "main.tex").write_text(source.replace("\\include{", "%\\include{"))
        (tree / "main.pdf").write_bytes(b"%PDF stale agent output")
        (tree / "main.log").write_text(LOG_OK)
        workdir.precompile_fix_log.write_text("original session\n")

    calls = wire_work(monkeypatch, edit=edit)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.COMPILE_FAILED
    assert manifest.fix_session is not None and manifest.fix_session.stop_reason == "finished"
    assert manifest.report is None
    assert len(calls) == 1
    assert latexmk == {"compile": 1, "clean": 1}
    assert not workdir.precompile_tex.exists() and not workdir.precompile_pdf.exists()
    assert workdir.precompile_fix_log.read_text() == "original session\n"
    assert json.loads(workdir.manifest_path("precompile").read_text())["fix_session"] is not None


@pytest.mark.parametrize("failure", ["missing_tool", "timeout", "other"])
def test_non_missing_expansion_failures_do_not_start_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": PLAIN_PAPER})

    def run(command: list[str], cwd: Path, timeout: float, **kwargs: object) -> ProcessOutcome:
        if failure == "missing_tool":
            raise FileNotFoundError("latexpand")
        return ProcessOutcome(
            returncode=2,
            stdout=b"partial",
            stderr=b"ERROR: Could not find file [missing.tex]\n" if failure == "timeout" else b"ERROR: broken syntax\n",
            timed_out=failure == "timeout",
            duration_seconds=0.1,
        )

    monkeypatch.setattr(processes, "run_in_process_group", run)
    calls = wire_work(monkeypatch)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.EXPAND_FAILED
    assert manifest.fix_session is None and manifest.report is None
    assert calls == []
    assert not workdir.precompile_tex.exists() and not workdir.precompile_pdf.exists()


def test_missing_essential_body_remains_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = PLAIN_PAPER.replace("Hello world.", "\\include{sections/body}")
    workdir = make_workdir(tmp_path, {"main.tex": source})
    wire_missing_inputs(monkeypatch)
    calls = wire_work(monkeypatch)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.EXPAND_FAILED
    assert "sections/body.tex" in manifest.message
    assert manifest.fix_session is not None and len(calls) == 1
    assert (workdir.src / "main.tex").read_text() == source
    assert not workdir.precompile_tex.exists() and not workdir.precompile_pdf.exists()
    assert not (workdir.sandbox("tex") / "sections/body.tex").exists()


def test_expand_diagnostic_preserves_full_stderr_and_nested_locations(tmp_path: Path) -> None:
    (tmp_path / "main.tex").write_text(PLAIN_PAPER)
    (tmp_path / "sections").mkdir()
    (tmp_path / "sections/body.tex").write_text("%\\input{ignored}\n\\input missing\n")
    stderr = "diagnostic context\n" * processes.OUTPUT_EXCERPT_CHARS + "ERROR: Could not find file [missing.tex]\n"
    precompile._write_expand_diagnostic(tmp_path, "main.tex", "failed", stderr, [])
    diagnostic = (tmp_path / precompile.EXPAND_LOG_FILENAME).read_text()
    assert stderr in diagnostic
    assert "sections/body.tex:2: \\input missing" in diagnostic
    assert "ignored" not in diagnostic


def test_unreadable_auxiliary_source_still_enters_fix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir = make_workdir(tmp_path, {"main.tex": missing_input_paper(), "unreadable.tex": "auxiliary"})
    original = Path.read_bytes

    def read_bytes(path: Path) -> bytes:
        if path.name == "unreadable.tex":
            raise PermissionError("unreadable auxiliary source")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    wire_missing_inputs(monkeypatch)
    calls = wire_work(monkeypatch)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.EXPAND_FAILED
    assert manifest.fix_session is not None and len(calls) == 1
    assert any("unreadable.tex" in warning for warning in manifest.warnings)
    assert workdir.manifest_path("precompile").is_file()
    assert not workdir.precompile_tex.exists() and not workdir.precompile_pdf.exists()


def test_strip_invalid_utf8_is_kept_with_warning() -> None:
    warnings: list[str] = []
    output = precompile._strip_dead_branches(b"\\iffalse\n\xff\n\\fi\n", warnings)
    assert output == b"\\iffalse\n\xff\n\\fi\n"
    assert any("UTF-8" in line for line in warnings)


def test_latexpand_keeps_comments_for_tongtu_to_empty() -> None:
    assert "--empty-comments" in precompile.LATEXPAND_COMMAND
    assert "--keep-comments" in precompile.LATEXPAND_COMMAND


def test_expansion_empties_comments_outside_code_environments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paper = (
        "\\documentclass{article}\n\\begin{document}\nText % note\n"
        "\\begin{lstlisting}\nx[i % n] = 1\n\\end{lstlisting}\n\\end{document}\n"
    )
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": paper})
    manifest = precompile.run(workdir, mode="fast")
    output = workdir.precompile_tex.read_text(encoding="utf-8")
    assert manifest.status is PrecompileStatus.OK
    assert "Text %\n" in output
    assert "x[i % n] = 1\n" in output


def test_injects_xecjk_after_the_live_documentclass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paper = (
        "\\newif\\ifarxiv\n\\arxivtrue\n\\ifarxiv\n\\documentclass{article}\n\\else\n"
        "\\documentclass{revtex4-2}\n\\fi\n\\begin{document}\nHello\n\\end{document}\n"
    )
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": paper})
    manifest = precompile.run(workdir, mode="fast")
    output = (workdir.build / "precompile.tex").read_text(encoding="utf-8")
    assert manifest.status is PrecompileStatus.OK
    assert output.count("\\documentclass") == 1
    assert "revtex4-2" not in output
    assert "\\documentclass{article}\n% ---- injected by tongtu (precompile) ----\n" in output
    assert "constant switch \\ifarxiv is true: removed 1 dead branches, kept 0" in manifest.warnings


def test_strip_unterminated_code_environment_is_kept_with_warning() -> None:
    warnings: list[str] = []
    source = b"\\begin{verbatim}\n\\iffalse x\\fi\n"
    assert precompile._strip_dead_branches(source, warnings) == source
    assert warnings == [
        "environment verbatim has no matching \\end{verbatim} before end of file; constant switch branches are not removed"
    ]


def kept(text: str, table: Mapping[str, TableEntry]) -> list[tuple[str, str, str]]:
    return [(found.command, found.owner, found.target) for found in precompile.argument_inputs(text, table)]


def test_arxiv_2607_24653_inputs_in_command_arguments_are_found(environments_table: Mapping[str, TableEntry]) -> None:
    text = (
        "\\resizebox{0.95\\textwidth}{!}{\\input{figures/benchmark0727-fixed}}\n"
        "\\resizebox{\\columnwidth}{!}{\\input{figures/case-study-kernel-optimization.tex}}\n"
        "\\fbox{\\include{part}}\n"
        "\\scalebox{0.5}[1]{\\input fig.pdf_t }\n"
        "\\resizebox{1pt}{!}%\n  {\n  \\input{commented_newline}\n}\n"
    )
    assert kept(text, environments_table) == [
        ("input", "resizebox", "figures/benchmark0727-fixed"),
        ("input", "resizebox", "figures/case-study-kernel-optimization.tex"),
        ("include", "fbox", "part"),
        ("input", "scalebox", "fig.pdf_t"),
        ("input", "resizebox", "commented_newline"),
    ]


def test_inputs_outside_command_arguments_are_not_found(environments_table: Mapping[str, TableEntry]) -> None:
    text = (
        "\\input{top}\n"
        "{\\small \\input{bare}}\n"
        "Text {\\input{after_text}}\n"
        "\\begin{figure}\n\\centering\n\\input{figure_body}\n\\end{figure}\n"
        "\\begin{multicols}{4}\n{\n\\small\n\\input{contributors}\n}\n\\end{multicols}\n"
        "\\section{A}\n\n{\\input{after_paragraph}}\n"
        "\\section{B}\n{\\input{after_line_break}}\n"
        "\\input{first} {\\input{after_input}}\n"
        "\\fbox{\\{ \\}} \\input{after_escaped_braces}\n"
        "\\fbox{% {\n\\textbf{x}} \\input{after_comment_brace}\n"
        "\\fbox{\\verb|}|} \\input{after_verb}\n"
        "\\begin{verbatim}\n\\fbox{\n\\end{verbatim}\n\\input{after_code}\n"
    )
    assert kept(text, environments_table) == []


def test_hide_argument_inputs_marks_only_argument_inputs(environments_table: Mapping[str, TableEntry]) -> None:
    source = b"\\input{top}\n\\resizebox{1pt}{!}{\\input{fig}}\n"
    hidden = precompile.hide_argument_inputs(source, environments_table)
    assert hidden == b"\\input{top}\n\\resizebox{1pt}{!}{" + precompile.KEPT_INPUT_MARK + b"input{fig}}\n"
    assert hidden.replace(precompile.KEPT_INPUT_MARK, b"\\") == source


def test_argument_inputs_stay_in_the_expansion_with_warnings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = PLAIN_PAPER.replace(
        "Hello world.", "Hello world.\n\\resizebox{\\columnwidth}{!}{\\input{figures/plot.tex}}\n\\input{missing}"
    )
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {"main.tex": source, "figures/plot.tex": "x y\n1 2\n"})
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert (workdir.src / "main.tex").read_text() == source
    output = workdir.precompile_tex.read_text()
    assert "\\resizebox{\\columnwidth}{!}{\\input{figures/plot.tex}}\n" in output
    assert precompile.KEPT_INPUT_MARK.decode() not in output
    assert [line for line in manifest.warnings if "figures/plot.tex" in line] == [
        "\\input{figures/plot.tex} in an argument of \\resizebox is not expanded; "
        "TeX reads the file at compile time and its text is not translated, at line 5"
    ]
    assert [line for line in manifest.warnings if "lines still contain" in line] == [
        "1 lines still contain \\input{ or \\include{ outside comments and outside command arguments "
        "after expansion; latexpand did not expand those files"
    ]


def test_arxiv_2603_26164_inputs_in_an_abstract_argument_are_not_kept(
    environments_table: Mapping[str, TableEntry],
) -> None:
    assert kept("\\abstract{\\input{a}}\n", environments_table) == []
    assert kept("\\abstract{\n\\input{sections/0_abstract}\n}\n", environments_table) == []
    assert kept("\\resizebox{1}{!}{\\input{fig}}\n", environments_table) == [("input", "resizebox", "fig")]
    assert kept("\\abstract{\\resizebox{1}{!}{\\input{fig}}}\n", environments_table) == [("input", "resizebox", "fig")]


TOPLEVEL_README = {
    "sources": [{"usage": "toplevel", "filename": "paper.tex"}, {"usage": "ignore", "filename": "cite.bib"}],
    "spec_version": 1,
}

COPIED_TREE = {"paper.tex": PLAIN_PAPER, "hfmtmnyzhjnffgycyhgdqcxszcmqhxjn/paper.tex": PLAIN_PAPER}


def test_arxiv_2604_03128_readme_toplevel_picks_the_main_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {**COPIED_TREE, "00README.json": json.dumps(TOPLEVEL_README)})
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert manifest.main_file == "paper.tex"
    assert not any("00README.json" in line for line in manifest.warnings)


def test_copied_tree_without_readme_stays_ambiguous(tmp_path: Path) -> None:
    manifest = precompile.run(make_workdir(tmp_path, COPIED_TREE), mode="fast")
    assert manifest.status is PrecompileStatus.MAIN_AMBIGUOUS


CONFIG_INPUT_MAIN = "\\input{config}\n\\begin{document}\nHello world.\n\\end{document}\n"


def toplevel_readme(filename: str) -> str:
    return json.dumps({"sources": [{"usage": "toplevel", "filename": filename}]})


def test_arxiv_2602_02338_readme_toplevel_without_documentclass_is_picked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "main.tex": CONFIG_INPUT_MAIN,
        "config.tex": "\\documentclass{article}\n\\usepackage{graphicx}\n",
        "00README.json": toplevel_readme("main.tex"),
    }
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, files)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert manifest.main_file == "main.tex"
    assert not any("00README.json" in line for line in manifest.warnings)


def test_readme_toplevel_is_picked_when_no_file_has_documentclass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "main.tex": CONFIG_INPUT_MAIN,
        "config.ltx": "\\documentclass{article}\n",
        "00README.json": toplevel_readme("./main.tex"),
    }
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, files)
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert manifest.main_file == "main.tex"


def test_readme_toplevel_outside_src_with_no_candidates_is_main_not_found(tmp_path: Path) -> None:
    files = {"../x.tex": CONFIG_INPUT_MAIN, "00README.json": toplevel_readme("../x.tex")}
    manifest = precompile.run(make_workdir(tmp_path, files), mode="fast")
    assert manifest.status is PrecompileStatus.MAIN_NOT_FOUND


@pytest.mark.parametrize(
    "readme",
    [
        {"sources": [{"usage": "toplevel", "filename": "missing.tex"}]},
        {"sources": [{"usage": "toplevel", "filename": "notes.txt"}]},
        {"sources": [{"usage": "toplevel", "filename": "../x.tex"}]},
        {"sources": [{"usage": "toplevel", "filename": "/tmp/x.tex"}]},
        {"sources": [{"usage": "toplevel", "filename": "link.tex"}]},
        {"sources": [{"usage": "toplevel", "filename": "a.tex"}, {"usage": "toplevel", "filename": "b.tex"}]},
        {"sources": [{"usage": "ignore", "filename": "a.tex"}]},
    ],
    ids=["missing-file", "not-tex", "outside-src", "absolute", "symlink", "two-toplevel", "no-toplevel"],
)
def test_unusable_readme_falls_back_without_a_warning(
    readme: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "notes.txt": CONFIG_INPUT_MAIN,
        "../x.tex": CONFIG_INPUT_MAIN,
        "style.tex": CONFIG_INPUT_MAIN,
        "a.tex": PLAIN_PAPER,
        "b.tex": PLAIN_PAPER,
        "main.tex": PLAIN_PAPER,
    }
    workdir, _ = run_ok_setup(tmp_path, monkeypatch, {**files, "00README.json": json.dumps(readme)})
    (workdir.src / "link.tex").symlink_to(workdir.src / "style.tex")
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert manifest.main_file == "main.tex"
    assert not any("00README.json" in line for line in manifest.warnings)


@pytest.mark.parametrize(
    ("readme", "reason"),
    [
        ("{not json", "JSONDecodeError"),
        (json.dumps([1, 2]), '"sources" is not a list'),
        (json.dumps({"sources": {"usage": "toplevel"}}), '"sources" is not a list'),
        (json.dumps({"sources": ["paper.tex"]}), 'an entry of "sources" is not an object'),
        (json.dumps({"sources": [{"usage": "toplevel", "filename": 3}]}), "is not a string"),
    ],
    ids=["invalid-json", "not-an-object", "sources-not-a-list", "entry-not-an-object", "filename-not-a-string"],
)
def test_malformed_readme_falls_back_with_a_warning(
    readme: str, reason: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workdir, _ = run_ok_setup(
        tmp_path, monkeypatch, {"main.tex": PLAIN_PAPER, "other.tex": PLAIN_PAPER, "00README.json": readme}
    )
    manifest = precompile.run(workdir, mode="fast")
    assert manifest.status is PrecompileStatus.OK
    assert manifest.main_file == "main.tex"
    [warning] = [line for line in manifest.warnings if "00README.json" in line]
    assert warning.startswith("cannot parse 00README.json, picking the main file without it: ")
    assert reason in warning
