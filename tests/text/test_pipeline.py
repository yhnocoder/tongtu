from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tongtu.artifacts.common import Note, NotesFile
from tongtu.manifests import load_manifest, write_manifest
from tongtu.pipeline import STAGES, clean, clean_from, completed, downstream, first_pending, outputs_present
from tongtu.workdir import Workdir, raw_log_path

OUTPUT_FILES: dict[str, tuple[str, ...]] = {
    "fetch": ("src/main.tex",),
    "reconstruct": (),
    "precompile": ("build/precompile.tex", "build/precompile.pdf"),
    "mask": ("build/masked.tex", "build/blocks.json"),
    "translate": ("build/translated.tex",),
    "compile": ("build/zh.tex", "out/paper.zh.pdf"),
}

SIDE_FILES: dict[str, tuple[str, ...]] = {
    "fetch": ("build/e-print.bin", "out/paper.meta.json"),
    "reconstruct": (
        "build/sandbox/reconstruct/main.tex",
        "build/sandbox/reconstruct_formula/rec.json",
        "build/sandbox/reconstruct_table/rec.json",
        "logs/reconstruct-formula.jsonl",
        "logs/reconstruct-formula.raw.jsonl",
        "logs/reconstruct-table.jsonl",
        "logs/reconstruct-table.raw.jsonl",
        "logs/reconstruct-fix.jsonl",
        "logs/reconstruct-fix.raw.jsonl",
    ),
    "precompile": (
        "build/sandbox/tex/main.tex",
        "logs/precompile-fix.jsonl",
        "logs/precompile-fix.raw.jsonl",
    ),
    "mask": (),
    "translate": (
        "build/sandbox/translate/zh.tex",
        "out/paper.glossary.json",
        "logs/translate.jsonl",
        "logs/translate.raw.jsonl",
    ),
    "compile": (
        "out/paper.zh.anchors.json",
        "build/zh.synctex.gz",
        "logs/compile-fix.jsonl",
        "logs/compile-fix.raw.jsonl",
    ),
}

NOTE_SESSIONS = (
    "reconstruct_formula",
    "reconstruct_table",
    "reconstruct_fix",
    "precompile_fix",
    "translate",
    "compile_fix",
)

RECONSTRUCT_SESSIONS = ["reconstruct_formula", "reconstruct_table", "reconstruct_fix"]


def note(session: str) -> Note:
    return Note(session=session, where="main.tex:1", problem="p", resolution="r", suggestion="")


def write_manifest_status(workdir: Workdir, name: str, status: str = "ok") -> None:
    manifest_path = workdir.manifest_path(name)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(f'{{"status": "{status}", "warnings": [], "message": ""}}\n', encoding="utf-8")


def write_outputs(root: Path, *stages: str) -> Workdir:
    workdir = Workdir(root / "paper")
    for name in stages:
        for relative in (*OUTPUT_FILES[name], *SIDE_FILES[name]):
            path = workdir.path / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name, encoding="utf-8")
        write_manifest_status(workdir, name)
    write_manifest(workdir.notes, NotesFile(notes=[note(session) for session in NOTE_SESSIONS]))
    return workdir


def noted_sessions(workdir: Workdir) -> list[str]:
    notes_file = load_manifest(workdir.notes, NotesFile)
    assert notes_file is not None
    return [entry.session for entry in notes_file.notes]


def test_stage_order() -> None:
    assert STAGES == ("fetch", "reconstruct", "precompile", "mask", "translate", "compile")


def test_downstream_starts_at_the_given_stage() -> None:
    assert downstream("translate") == ("translate", "compile")
    assert downstream("fetch") == STAGES


def test_raw_log_sits_next_to_the_event_log(tmp_path: Path) -> None:
    assert raw_log_path(tmp_path / "logs" / "translate.jsonl") == tmp_path / "logs" / "translate.raw.jsonl"


def test_first_pending_without_any_manifest(tmp_path: Path) -> None:
    assert first_pending(Workdir(tmp_path / "paper")) == "fetch"


def test_first_pending_resumes_after_the_stages_that_finished_ok(tmp_path: Path) -> None:
    workdir = write_outputs(tmp_path, "fetch", "reconstruct", "precompile")
    assert first_pending(workdir) == "mask"


def test_first_pending_stops_at_a_failed_manifest_even_with_outputs(tmp_path: Path) -> None:
    workdir = write_outputs(tmp_path, *STAGES)
    write_manifest_status(workdir, "translate", "translate_failed")
    assert first_pending(workdir) == "translate"


def test_first_pending_ignores_outputs_without_a_manifest(tmp_path: Path) -> None:
    workdir = write_outputs(tmp_path, *STAGES)
    workdir.manifest_path("mask").unlink()
    assert outputs_present(workdir, "mask")
    assert first_pending(workdir) == "mask"


def test_first_pending_with_every_stage_ok(tmp_path: Path) -> None:
    assert first_pending(write_outputs(tmp_path, *STAGES)) is None


def test_empty_directory_counts_as_absent(tmp_path: Path) -> None:
    workdir = Workdir(tmp_path / "paper")
    workdir.src.mkdir(parents=True)
    assert not outputs_present(workdir, "fetch")


def test_clean_from_removes_stage_and_downstream(tmp_path: Path) -> None:
    workdir = write_outputs(tmp_path, *STAGES)
    clean_from(workdir, "translate")
    for name in ("fetch", "reconstruct", "precompile", "mask"):
        assert outputs_present(workdir, name)
        assert workdir.manifest_path(name).is_file()
        for relative in SIDE_FILES[name]:
            assert (workdir.path / relative).is_file()
    for name in ("translate", "compile"):
        assert not outputs_present(workdir, name)
        assert not workdir.manifest_path(name).exists()
        for relative in (*OUTPUT_FILES[name], *SIDE_FILES[name]):
            assert not (workdir.path / relative).exists()
    assert not workdir.sandbox("translate").exists()
    assert noted_sessions(workdir) == [*RECONSTRUCT_SESSIONS, "precompile_fix"]
    assert first_pending(workdir) == "translate"


@pytest.mark.parametrize(
    ("stage", "kept"),
    [
        ("reconstruct", ["precompile_fix", "translate", "compile_fix"]),
        ("precompile", [*RECONSTRUCT_SESSIONS, "translate", "compile_fix"]),
        ("translate", [*RECONSTRUCT_SESSIONS, "precompile_fix", "compile_fix"]),
        ("compile", [*RECONSTRUCT_SESSIONS, "precompile_fix", "translate"]),
        ("mask", list(NOTE_SESSIONS)),
    ],
)
def test_clean_removes_only_the_notes_of_its_own_session(tmp_path: Path, stage: str, kept: list[str]) -> None:
    workdir = write_outputs(tmp_path, *STAGES)
    clean(workdir, stage)
    assert noted_sessions(workdir) == kept
    for relative in (*OUTPUT_FILES[stage], *SIDE_FILES[stage]):
        assert not (workdir.path / relative).exists()


SESSION_LOGS: dict[str, tuple[str, ...]] = {
    "reconstruct": ("reconstruct-formula", "reconstruct-table", "reconstruct-fix"),
    "precompile": ("precompile-fix",),
    "translate": ("translate",),
    "compile": ("compile-fix",),
}

LOG_MODIFIED = datetime(2026, 11, 30, 3, 1, 54, tzinfo=UTC).timestamp()


@pytest.mark.parametrize("stage", sorted(SESSION_LOGS))
def test_clean_keeps_the_session_logs_under_timestamped_names(tmp_path: Path, stage: str) -> None:
    workdir = write_outputs(tmp_path, *STAGES)
    for path in workdir.logs.iterdir():
        os.utime(path, (LOG_MODIFIED, LOG_MODIFIED))
    others = sorted(path.name for path in workdir.logs.iterdir() if path.name.split(".")[0] not in SESSION_LOGS[stage])
    clean(workdir, stage)
    archived = [
        f"{name}.20261130T030154Z{suffix}" for name in SESSION_LOGS[stage] for suffix in (".jsonl", ".raw.jsonl")
    ]
    assert sorted(path.name for path in workdir.logs.iterdir()) == sorted([*others, *archived])
    for name in archived:
        assert (workdir.logs / name).read_text(encoding="utf-8") == stage


def test_clean_of_a_stage_without_sessions_keeps_every_log(tmp_path: Path) -> None:
    workdir = write_outputs(tmp_path, *STAGES)
    before = sorted(path.name for path in workdir.logs.iterdir())
    clean(workdir, "mask")
    assert sorted(path.name for path in workdir.logs.iterdir()) == before


def test_clean_from_fetch_removes_all_outputs(tmp_path: Path) -> None:
    workdir = write_outputs(tmp_path, *STAGES)
    clean_from(workdir, "fetch")
    for name in STAGES:
        assert not outputs_present(workdir, name)
        assert not workdir.manifest_path(name).exists()
    assert noted_sessions(workdir) == []
    assert first_pending(workdir) == "fetch"


def test_clean_from_fetch_keeps_the_run_record(tmp_path: Path) -> None:
    workdir = write_outputs(tmp_path, *STAGES)
    workdir.last_run.write_text("{}", encoding="utf-8")
    clean_from(workdir, "fetch")
    assert workdir.last_run.read_text(encoding="utf-8") == "{}"


def test_clean_from_tolerates_a_missing_workdir(tmp_path: Path) -> None:
    workdir = Workdir(tmp_path / "absent")
    clean_from(workdir, "fetch")
    assert not workdir.path.exists()


def write_pdf_route(workdir: Workdir) -> None:
    manifest_path = workdir.manifest_path("fetch")
    manifest_path.write_text(
        '{"status": "ok", "source": "paper.pdf", "kind": "local_pdf", "route": "pdf"}\n', encoding="utf-8"
    )
    workdir.original_pdf.write_bytes(b"%PDF-1.5")


def test_clean_reconstruct_keeps_src_of_a_tex_route(tmp_path: Path) -> None:
    workdir = write_outputs(tmp_path, *STAGES)
    clean(workdir, "reconstruct")
    assert (workdir.src / "main.tex").is_file()
    assert outputs_present(workdir, "fetch")
    assert outputs_present(workdir, "reconstruct")


def test_clean_reconstruct_empties_src_of_a_pdf_route(tmp_path: Path) -> None:
    workdir = write_outputs(tmp_path, *STAGES)
    write_pdf_route(workdir)
    assert outputs_present(workdir, "fetch")
    assert outputs_present(workdir, "reconstruct")
    clean(workdir, "reconstruct")
    assert not workdir.src.exists()
    assert not workdir.sandbox("reconstruct").exists()
    assert not workdir.reconstruct_fix_log.exists()
    assert not raw_log_path(workdir.reconstruct_fix_log).exists()
    assert workdir.original_pdf.is_file()
    assert outputs_present(workdir, "fetch")
    assert not outputs_present(workdir, "reconstruct")


def test_pdf_route_fetch_output_is_the_original_pdf(tmp_path: Path) -> None:
    workdir = write_outputs(tmp_path, "fetch")
    write_pdf_route(workdir)
    workdir.original_pdf.unlink()
    assert not outputs_present(workdir, "fetch")


def test_clean_fetch_removes_the_original_pdf(tmp_path: Path) -> None:
    workdir = write_outputs(tmp_path, *STAGES)
    write_pdf_route(workdir)
    clean_from(workdir, "fetch")
    assert not workdir.original_pdf.exists()
    assert not workdir.src.exists()


def write_pre_reconstruct_manifests(workdir: Workdir, route: str) -> None:
    workdir.create()
    route_field = "" if route == "tex" else f', "route": "{route}"'
    fetched = '{"status": "ok", "source": "2002.05202v1", "kind": "tar.gz"' + route_field + "}"
    workdir.manifest_path("fetch").write_text(fetched, encoding="utf-8")
    for name in ("precompile", "mask", "translate", "compile"):
        write_manifest_status(workdir, name)


def test_workdir_from_before_reconstruct_has_nothing_pending(tmp_path: Path) -> None:
    workdir = Workdir(tmp_path / "paper")
    write_pre_reconstruct_manifests(workdir, "tex")
    assert completed(workdir, "reconstruct")
    assert first_pending(workdir) is None


def test_missing_reconstruct_manifest_of_a_pdf_route_is_pending(tmp_path: Path) -> None:
    workdir = Workdir(tmp_path / "paper")
    write_pre_reconstruct_manifests(workdir, "pdf")
    assert not completed(workdir, "reconstruct")
    assert first_pending(workdir) == "reconstruct"


def test_failed_fetch_does_not_imply_reconstruct(tmp_path: Path) -> None:
    workdir = Workdir(tmp_path / "paper")
    write_pre_reconstruct_manifests(workdir, "tex")
    workdir.manifest_path("fetch").write_text('{"status": "empty", "source": "x"}', encoding="utf-8")
    assert not completed(workdir, "reconstruct")
