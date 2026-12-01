from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

import tongtu.model
from tongtu import compiling, fonts, processes
from tongtu.artifacts.common import NotesFile, Session, StopReason
from tongtu.manifests import load_manifest
from tongtu.model.work import WorkOutcome
from tongtu.processes import ProcessOutcome

LOG_OK = "Output written on zh.xdv (7 pages, 12345 bytes).\n"

LOG_ERROR = "! Undefined control sequence.\nl.42 \\pdfoutput\nOutput written on zh.xdv (0 pages, 8 bytes).\n"


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TONGTU_HOME", str(tmp_path / "home"))


def wire_latexmk(
    monkeypatch: pytest.MonkeyPatch, specs: list[dict]
) -> tuple[list[list[str]], list[dict[str, str] | None]]:
    commands: list[list[str]] = []
    environments: list[dict[str, str] | None] = []
    compile_calls = {"n": 0}

    def run(
        command: list[str], cwd: Path, timeout: float, *, env: dict[str, str] | None = None, **kwargs: object
    ) -> ProcessOutcome:
        commands.append(command)
        environments.append(env)
        main = Path(command[-1])
        spec = specs[min(compile_calls["n"], len(specs) - 1)]
        if "-C" in command:
            if spec.get("clean_error"):
                raise OSError("latexmk vanished")
            return ProcessOutcome(
                returncode=spec.get("clean_returncode", 0),
                stdout=b"",
                stderr=b"",
                timed_out=spec.get("clean_timeout", False),
                duration_seconds=0.1,
            )
        compile_calls["n"] += 1
        if spec.get("error"):
            raise OSError("latexmk missing")
        if spec.get("timeout"):
            return ProcessOutcome(returncode=-9, stdout=b"", stderr=b"", timed_out=True, duration_seconds=600.0)
        if spec.get("pdf", True):
            (cwd / main.with_suffix(".pdf")).write_bytes(b"%PDF-1.5 fake body")
        (cwd / main.with_suffix(".log")).write_text(spec.get("log", LOG_OK), encoding="utf-8")
        return ProcessOutcome(
            returncode=spec.get("returncode", 0), stdout=b"", stderr=b"", timed_out=False, duration_seconds=2.5
        )

    monkeypatch.setattr(processes, "run_in_process_group", run)
    return commands, environments


def test_attempt_compile_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commands, _ = wire_latexmk(monkeypatch, [{}])
    attempt = compiling.attempt_compile(tmp_path, "zh.tex")
    assert attempt.passed
    assert attempt.report.pages == 7
    assert attempt.report.pdf_bytes > 0
    assert attempt.report.duration_seconds == 2.5
    assert attempt.log_path == tmp_path / "zh.log"
    assert attempt.pdf_name == "zh.pdf"
    assert commands == [["latexmk", "-norc", "-xelatex", "-interaction=nonstopmode", "-synctex=1", "zh.tex"]]


def test_attempt_compile_passes_the_font_search_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TTFONTS", raising=False)
    monkeypatch.delenv("OPENTYPEFONTS", raising=False)
    _, environments = wire_latexmk(monkeypatch, [{}])
    compiling.attempt_compile(tmp_path, "zh.tex")
    compiling.clean_tree(tmp_path, "zh.tex")
    compile_env, clean_env = environments
    assert compile_env is not None
    for variable in ("TTFONTS", "OPENTYPEFONTS"):
        assert compile_env[variable] == f"{fonts.FONTS_DIR}//:"
    assert compile_env["PATH"] == os.environ["PATH"]
    assert clean_env is None


def test_attempt_compile_nonzero_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}])
    attempt = compiling.attempt_compile(tmp_path, "zh.tex")
    assert not attempt.passed
    message = compiling.failure_message(attempt)
    assert "exited with code 1" in message
    assert "! Undefined control sequence." in message


def test_attempt_compile_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire_latexmk(monkeypatch, [{"timeout": True}])
    attempt = compiling.attempt_compile(tmp_path, "main.tex")
    assert attempt.outcome.timed_out
    assert not attempt.passed
    message = compiling.timeout_message(attempt, 450)
    assert "450s timeout" in message
    assert "--compile-timeout" in message


def record_timeouts(monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    timeouts: list[float | None] = []
    wired = processes.run_in_process_group

    def run(command: list[str], cwd: Path, timeout: float | None, **kwargs: object) -> ProcessOutcome:
        if "-C" not in command:
            timeouts.append(timeout)
        return wired(command, cwd, timeout, **kwargs)

    monkeypatch.setattr(processes, "run_in_process_group", run)
    return timeouts


def test_attempt_compile_uses_the_default_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire_latexmk(monkeypatch, [{}])
    timeouts = record_timeouts(monkeypatch)
    compiling.attempt_compile(tmp_path, "zh.tex")
    assert timeouts == [compiling.DEFAULT_COMPILE_TIMEOUT_SECONDS] == [300]


def test_attempt_compile_passes_the_given_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire_latexmk(monkeypatch, [{}])
    timeouts = record_timeouts(monkeypatch)
    compiling.attempt_compile(tmp_path, "zh.tex", compile_timeout=1800)
    assert timeouts == [1800]


def test_attempt_compile_without_pdf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire_latexmk(monkeypatch, [{"pdf": False}])
    attempt = compiling.attempt_compile(tmp_path, "zh.tex")
    assert not attempt.passed
    assert "zh.pdf is missing or empty" in compiling.failure_message(attempt)


@pytest.mark.parametrize("spec", [{"clean_error": True}, {"clean_timeout": True}, {"clean_returncode": 3}])
def test_clean_tree_reports_each_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spec: dict) -> None:
    commands, _ = wire_latexmk(monkeypatch, [spec])
    warnings = compiling.clean_tree(tmp_path, "zh.tex")
    assert len(warnings) == 1
    assert commands == [["latexmk", "-norc", "-C", "zh.tex"]]


def test_clean_tree_without_problems(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire_latexmk(monkeypatch, [{}])
    assert compiling.clean_tree(tmp_path, "zh.tex") == []


NOTES = '{"notes": [{"where": "zh.tex:3", "problem": "p", "resolution": "r", "suggestion": "s"}]}'


def wire_work(
    monkeypatch: pytest.MonkeyPatch, stop_reason: StopReason, edit=None, notes: str | None = '{"notes": []}'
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
        calls.append(
            {
                "skill": skill,
                "session_dir": session_dir,
                "mode": mode,
                "log_path": log_path,
                "report": report,
                "extra_prompt": extra_prompt,
            }
        )
        if edit is not None:
            edit(session_dir)
        if notes is not None:
            (session_dir / "notes.json").write_text(notes, encoding="utf-8")
        session = Session(stop_reason=stop_reason, model="rt/m1", effort="low", duration_seconds=3.0)
        return WorkOutcome(session=session, detail="runtime missing")

    monkeypatch.setattr(tongtu.model, "work", fake_work)
    return calls


def make_tree(tmp_path: Path) -> tuple[Path, Path]:
    src = tmp_path / "src"
    tree = tmp_path / "tree"
    src.mkdir()
    (src / "macros.sty").write_text("\\newcommand{\\x}{1}\n", encoding="utf-8")
    (src / "zh.tex").write_text("original main\n", encoding="utf-8")
    assert compiling.copy_src_tree(src, tree, "zh.tex") == []
    (tree / "zh.tex").write_text("\\documentclass{article}\n", encoding="utf-8")
    return src, tree


def fix(tmp_path: Path, tree: Path, warnings: list[str], **kwargs: object) -> Session:
    return compiling.fix(
        "compile_fix",
        tree,
        tmp_path / "compile-fix.jsonl",
        "zh.tex",
        warnings,
        mode="fast",
        notes_path=tmp_path / "out" / "paper.notes.json",
        **kwargs,
    )


def test_fix_passes_the_skill_mode_and_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, tree = make_tree(tmp_path)
    calls = wire_work(monkeypatch, StopReason.FINISHED)
    warnings: list[str] = []
    session = fix(tmp_path, tree, warnings)
    assert session == Session(stop_reason=StopReason.FINISHED, model="rt/m1", effort="low", duration_seconds=3.0)
    assert warnings == []
    assert calls == [
        {
            "skill": "compile_fix",
            "session_dir": tree,
            "mode": "fast",
            "log_path": tmp_path / "compile-fix.jsonl",
            "report": None,
            "extra_prompt": "主文件是 zh.tex，编译日志是 zh.log。",
        }
    ]


def test_fix_collects_the_notes_of_the_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, tree = make_tree(tmp_path)
    wire_work(monkeypatch, StopReason.FINISHED, notes=NOTES)
    warnings: list[str] = []
    fix(tmp_path, tree, warnings)
    notes_file = load_manifest(tmp_path / "out" / "paper.notes.json", NotesFile)
    assert notes_file is not None
    assert [(note.session, note.where) for note in notes_file.notes] == [("compile_fix", "zh.tex:3")]
    assert not (tree / "notes.json").exists()
    assert warnings == []


def test_fix_warns_when_the_session_wrote_no_notes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, tree = make_tree(tmp_path)
    wire_work(monkeypatch, StopReason.FINISHED, notes=None)
    warnings: list[str] = []
    session = fix(tmp_path, tree, warnings)
    assert session.stop_reason is StopReason.FINISHED
    assert len(warnings) == 1 and "notes.json" in warnings[0]
    notes_file = load_manifest(tmp_path / "out" / "paper.notes.json", NotesFile)
    assert notes_file == NotesFile(notes=[])


def test_fix_forwards_the_report_callback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, tree = make_tree(tmp_path)
    calls = wire_work(monkeypatch, StopReason.FINISHED)
    warnings: list[str] = []

    def report(action: str) -> None:
        return None

    fix(tmp_path, tree, warnings, report=report)
    assert calls[0]["report"] is report


@pytest.mark.parametrize("stop_reason", [StopReason.ERROR, StopReason.TIMEOUT])
def test_fix_warns_on_error_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_reason: StopReason
) -> None:
    src, tree = make_tree(tmp_path)
    wire_work(monkeypatch, stop_reason)
    warnings: list[str] = []
    session = fix(tmp_path, tree, warnings)
    assert session.stop_reason is stop_reason
    assert session.model == "rt/m1"
    assert len(warnings) == 1
    assert str(stop_reason) in warnings[0]
    assert ("--agent-timeout" in warnings[0]) is (stop_reason is StopReason.TIMEOUT)


def test_copy_src_tree_copies_every_file(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "sections").mkdir(parents=True)
    (src / "main.tex").write_text("x", encoding="utf-8")
    (src / "sections" / "intro.tex").write_text("y", encoding="utf-8")
    assert compiling.copy_src_tree(src, tmp_path / "tree", "main.tex") == []
    assert (tmp_path / "tree" / "main.tex").read_text(encoding="utf-8") == "x"
    assert (tmp_path / "tree" / "sections" / "intro.tex").read_text(encoding="utf-8") == "y"


def test_copy_src_tree_drops_shipped_outputs_of_the_jobname(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    for name in ("main.tex", "main.aux", "main.fdb_latexmk", "main.fls", "main.pdf", "main.bbl", "main.de.table"):
        (src / name).write_text(name, encoding="utf-8")
    (src / "sub" / "main.aux").write_text("nested", encoding="utf-8")
    tree = tmp_path / "tree"
    warnings = compiling.copy_src_tree(src, tree, "main.tex")
    assert len(warnings) == 1
    assert "main.aux, main.fdb_latexmk, main.fls, main.pdf" in warnings[0]
    assert sorted(path.name for path in tree.iterdir()) == ["main.bbl", "main.de.table", "main.tex", "sub"]
    assert (tree / "sub" / "main.aux").is_file()
    assert (src / "main.aux").is_file()


def call_compile_with_fix(
    tmp_path: Path, warnings: list[str], report: Callable[[str, str], None] | None = None
) -> tuple[compiling.CompileAttempt | None, Session | None, str]:
    src, tree = make_tree(tmp_path)
    return compiling.compile_with_fix(
        "compile_fix",
        tree,
        "zh.tex",
        tmp_path / "compile-fix.jsonl",
        warnings,
        report or (lambda status, summary: None),
        mode="smart",
        notes_path=tmp_path / "out" / "paper.notes.json",
    )


def test_compile_with_fix_passes_without_a_fix_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commands, _ = wire_latexmk(monkeypatch, [{}])
    warnings: list[str] = []
    events: list[tuple[str, str]] = []
    attempt, session, failure = call_compile_with_fix(
        tmp_path, warnings, lambda status, summary: events.append((status, summary))
    )
    assert failure == ""
    assert session is None
    assert attempt is not None and attempt.passed and attempt.report.pages == 7
    assert events == [("compiling", "zh.tex")]
    assert len(commands) == 1


def test_compile_with_fix_latexmk_not_runnable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire_latexmk(monkeypatch, [{"error": True}])
    attempt, session, failure = call_compile_with_fix(tmp_path, [])
    assert attempt is None and session is None
    assert "failed to run latexmk" in failure
    assert "tongtu doctor" in failure


def test_compile_with_fix_first_timeout_skips_the_fix_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire_latexmk(monkeypatch, [{"timeout": True}])
    calls = wire_work(monkeypatch, StopReason.FINISHED)
    attempt, session, failure = call_compile_with_fix(tmp_path, [])
    assert attempt is not None and session is None
    assert calls == []
    assert "300s timeout" in failure
    assert "--compile-timeout" in failure


def test_compile_with_fix_fix_then_verify_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commands, _ = wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}, {}])
    calls = wire_work(monkeypatch, StopReason.FINISHED)
    warnings: list[str] = []
    events: list[tuple[str, str]] = []
    attempt, session, failure = call_compile_with_fix(
        tmp_path, warnings, lambda status, summary: events.append((status, summary))
    )
    assert failure == ""
    assert session is not None and session.stop_reason is StopReason.FINISHED
    assert attempt is not None and attempt.passed and attempt.report.pages == 7
    assert len(calls) == 1
    assert calls[0]["mode"] == "smart"
    assert ["-C" in command for command in commands] == [False, True, False]
    assert events == [("compiling", "zh.tex"), ("fix session", "running"), ("verifying", "zh.tex")]


def test_compile_with_fix_verify_not_runnable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}, {"error": True}])
    wire_work(monkeypatch, StopReason.FINISHED)
    attempt, session, failure = call_compile_with_fix(tmp_path, [])
    assert attempt is None
    assert session is not None
    assert "verify compile" in failure


def test_compile_with_fix_verify_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}, {"timeout": True}])
    wire_work(monkeypatch, StopReason.FINISHED)
    attempt, session, failure = call_compile_with_fix(tmp_path, [])
    assert attempt is not None and session is not None
    assert "300s timeout" in failure
    assert "--compile-timeout" in failure


def test_compile_with_fix_passes_both_timeouts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}, {"timeout": True}])
    timeouts = record_timeouts(monkeypatch)
    agent_timeouts: list[float | None] = []

    def fake_work(skill: str, session_dir: Path, *, agent_timeout: float | None = None, **kwargs: object):
        agent_timeouts.append(agent_timeout)
        return WorkOutcome(session=Session(stop_reason=StopReason.FINISHED, model="rt/m1", duration_seconds=1.0))

    monkeypatch.setattr(tongtu.model, "work", fake_work)
    src, tree = make_tree(tmp_path)
    attempt, session, failure = compiling.compile_with_fix(
        "compile_fix",
        tree,
        "zh.tex",
        tmp_path / "compile-fix.jsonl",
        [],
        lambda status, summary: None,
        mode="smart",
        notes_path=tmp_path / "out" / "paper.notes.json",
        compile_timeout=900.5,
        agent_timeout=5400,
    )
    assert timeouts == [900.5, 900.5]
    assert agent_timeouts == [5400]
    assert "900.5s timeout" in failure


def test_compile_with_fix_verify_still_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}])
    wire_work(monkeypatch, StopReason.FINISHED)
    warnings: list[str] = []
    attempt, session, failure = call_compile_with_fix(tmp_path, warnings)
    assert attempt is not None and not attempt.passed
    assert session is not None
    assert failure.startswith("after the fix session the verify compile still fails the exit checks:")


def missing_log(characters: str) -> str:
    lines = [
        f'Missing character: There is no {character} ("{ord(character):X}) in font larm1000!\n'
        for index, character in enumerate(characters)
        for _ in range(len(characters) - index)
    ]
    return "".join(lines) + LOG_OK


def test_compile_with_fix_lists_the_missing_characters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire_latexmk(monkeypatch, [{"log": missing_log("он")}])
    warnings: list[str] = []
    attempt, _, failure = call_compile_with_fix(tmp_path, warnings)
    assert failure == ""
    assert attempt is not None and attempt.report.missing_characters == 3
    assert warnings == ["3 missing characters in the compiled PDF (font has no glyph): о x2, н x1"]


def test_compile_with_fix_truncates_the_missing_character_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    characters = "абвгдежзийклм"
    wire_latexmk(monkeypatch, [{"returncode": 1, "log": LOG_ERROR}, {"log": missing_log(characters)}])
    wire_work(monkeypatch, StopReason.FINISHED)
    warnings: list[str] = []
    attempt, session, failure = call_compile_with_fix(tmp_path, warnings)
    assert failure == "" and session is not None
    assert attempt is not None and attempt.report.missing_characters == 91
    listed = ", ".join(f"{character} x{13 - index}" for index, character in enumerate(characters[:10]))
    assert f"91 missing characters in the compiled PDF (font has no glyph): {listed}, and 3 more" in warnings


def test_compile_with_fix_without_missing_characters_adds_no_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire_latexmk(monkeypatch, [{}])
    warnings: list[str] = []
    call_compile_with_fix(tmp_path, warnings)
    assert warnings == []
