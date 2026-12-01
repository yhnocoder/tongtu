from __future__ import annotations

import importlib
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import pymupdf
import pytest

from tongtu import masking, processes, synctex
from tongtu.model.work import SKILL_ROOT
from tongtu.processes import ProcessOutcome
from tongtu.reconstruct.crops import crop_path

REPO_ROOT = Path(__file__).resolve().parent.parent

PAPERS_DIR = REPO_ROOT / "examples" / "papers"

FIXTURE_PAPERS: tuple[str, ...] = ("article", "revtex", "conference")


@pytest.fixture(autouse=True)
def agentrun_download_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    work = importlib.import_module("tongtu.model.work")
    install_path = tmp_path / "local-bin" / "agentrun"
    monkeypatch.setattr(work, "AGENTRUN_INSTALL_PATH", install_path)

    def refuse(url: str, destination: Path) -> None:
        raise OSError(f"tests do not download {url}")

    monkeypatch.setattr(work, "_download_executable", refuse)
    work.agentrun_version_problem.cache_clear()
    return install_path


@pytest.fixture(scope="session")
def environments_table() -> Mapping[str, masking.TableEntry]:
    content = masking.ENVIRONMENTS_TABLE_PATH.read_text(encoding="utf-8")
    return masking.parse_environment_table(content)


def paper_dir(name: str) -> Path:
    return PAPERS_DIR / name


def tex_sources(name: str) -> list[Path]:
    return sorted(paper_dir(name).rglob("*.tex"))


def synctex_raw(points: float) -> int:
    return round(points * synctex.TEX_POINTS_PER_INCH / synctex.PDF_POINTS_PER_INCH * synctex.SCALED_POINTS_PER_POINT)


def synctex_record(kind: str, tag: int, line: int, x: float, y: float, *size: float) -> str:
    record = f"{kind}{tag},{line}:{synctex_raw(x)},{synctex_raw(y)}"
    if size:
        record += ":" + ",".join(str(synctex_raw(value)) for value in size)
    return record


def synctex_file(inputs: Mapping[int, str], pages: Sequence[Sequence[str]]) -> str:
    lines = [
        "SyncTeX Version:1",
        *(f"Input:{tag}:{path}" for tag, path in inputs.items()),
        "Output:pdf",
        "Magnification:1000",
        "Unit:1",
        "X Offset:0",
        "Y Offset:0",
        "Content:",
    ]
    for number, page in enumerate(pages, start=1):
        lines.extend([f"{{{number}", *page, f"}}{number}"])
    lines.append("Postamble:")
    return "\n".join(lines) + "\n"


def run_skill_check(session_dir: Path, skill: str, *keys: str) -> subprocess.CompletedProcess[str]:
    skill_copy = session_dir / ".skills" / skill
    shutil.copytree(SKILL_ROOT / skill, skill_copy, dirs_exist_ok=True)
    return subprocess.run(
        [sys.executable, str(skill_copy / "check.py"), *keys], cwd=session_dir, capture_output=True, text=True
    )


def record_compile_timeouts(monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    timeouts: list[float | None] = []

    def run(command: list[str], cwd: Path, timeout: float | None, **kwargs: object) -> ProcessOutcome:
        timeouts.append(timeout)
        return ProcessOutcome(returncode=-9, stdout=b"", stderr=b"", timed_out=True, duration_seconds=1.0)

    monkeypatch.setattr(processes, "run_in_process_group", run)
    return timeouts


def write_text_crop(tree: Path, key: str, text: str) -> None:
    path = tree / crop_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = pymupdf.open()
    document.new_page(width=120, height=40).insert_text((10, 25), text)
    document.save(path)
