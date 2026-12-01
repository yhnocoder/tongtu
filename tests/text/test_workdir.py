from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tongtu.workdir import Workdir, WorkdirError, archive_log, normalize_arxiv_id, raw_log_path, resolve


def test_resolve_without_env_lands_under_default_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TONGTU_HOME", raising=False)
    assert resolve("2002.05202") == Path("~/.tongtu/papers/2002.05202").expanduser()


def test_home_env_overrides_default_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TONGTU_HOME", str(tmp_path))
    assert resolve("2002.05202") == tmp_path / "papers" / "2002.05202"


def test_workdir_argument_wins_over_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TONGTU_HOME", str(tmp_path / "home"))
    assert resolve("2002.05202", tmp_path / "elsewhere") == tmp_path / "elsewhere"


def test_resolve_requires_id_or_workdir() -> None:
    with pytest.raises(WorkdirError):
        resolve()


def test_slash_in_the_id_becomes_underscore() -> None:
    assert normalize_arxiv_id("hep-th/9901001") == "hep-th_9901001"


@pytest.mark.parametrize("bad", ["", "  ", "a b", "../x", "~x", "/abs", ".hidden", "a\\b"])
def test_invalid_ids_are_rejected(bad: str) -> None:
    with pytest.raises(WorkdirError):
        normalize_arxiv_id(bad)


def test_pdf_is_named_after_the_paper_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TONGTU_HOME", str(tmp_path))
    workdir = Workdir(resolve("hep-th/9901001"))
    assert workdir.zh_pdf == tmp_path / "papers" / "hep-th_9901001" / "out" / "hep-th_9901001.zh.pdf"
    assert workdir.zh_anchors == tmp_path / "papers" / "hep-th_9901001" / "out" / "hep-th_9901001.zh.anchors.json"


START_LINE = '{"schema":1,"type":"start","time":"2026-11-30T03:01:54.120Z","runtime":"claude-code"}\n'


def write_log(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def set_modified(path: Path, moment: datetime) -> None:
    os.utime(path, (moment.timestamp(), moment.timestamp()))


def test_archive_log_names_the_pair_after_the_start_time(tmp_path: Path) -> None:
    log = tmp_path / "logs" / "translate.jsonl"
    write_log(log, START_LINE + '{"type":"end"}\n')
    write_log(raw_log_path(log), "raw\n")
    archive_log(log)
    assert sorted(path.name for path in log.parent.iterdir()) == [
        "translate.20261130T030154Z.jsonl",
        "translate.20261130T030154Z.raw.jsonl",
    ]
    assert (log.parent / "translate.20261130T030154Z.jsonl").read_text(encoding="utf-8").startswith(START_LINE)
    assert (log.parent / "translate.20261130T030154Z.raw.jsonl").read_text(encoding="utf-8") == "raw\n"


def test_archive_log_converts_an_offset_start_time_to_utc(tmp_path: Path) -> None:
    log = tmp_path / "logs" / "compile-fix.jsonl"
    write_log(log, '{"type":"start","time":"2026-11-30T11:01:54+08:00"}\n')
    archive_log(log)
    assert [path.name for path in log.parent.iterdir()] == ["compile-fix.20261130T030154Z.jsonl"]


@pytest.mark.parametrize(
    "first_line",
    ["not json\n", '{"type":"tool","summary":"Read"}\n', '{"type":"start"}\n', '{"type":"start","time":"x"}\n', ""],
)
def test_archive_log_without_a_start_time_uses_the_modification_time(tmp_path: Path, first_line: str) -> None:
    log = tmp_path / "logs" / "precompile-fix.jsonl"
    write_log(log, first_line)
    set_modified(log, datetime(2026, 11, 29, 8, 30, 5, tzinfo=UTC))
    archive_log(log)
    assert [path.name for path in log.parent.iterdir()] == ["precompile-fix.20261129T083005Z.jsonl"]


def test_archive_log_adds_a_counter_when_the_name_is_taken(tmp_path: Path) -> None:
    log = tmp_path / "logs" / "translate.jsonl"
    write_log(log.parent / "translate.20261130T030154Z.jsonl", "first\n")
    write_log(log.parent / "translate.20261130T030154Z-2.raw.jsonl", "second raw\n")
    write_log(log, START_LINE)
    archive_log(log)
    assert (log.parent / "translate.20261130T030154Z-3.jsonl").read_text(encoding="utf-8") == START_LINE
    assert (log.parent / "translate.20261130T030154Z.jsonl").read_text(encoding="utf-8") == "first\n"
    assert (log.parent / "translate.20261130T030154Z-2.raw.jsonl").read_text(encoding="utf-8") == "second raw\n"
    assert not log.exists()


def test_archive_log_moves_a_raw_log_without_an_event_log(tmp_path: Path) -> None:
    log = tmp_path / "logs" / "translate.jsonl"
    raw = raw_log_path(log)
    write_log(raw, "raw\n")
    set_modified(raw, datetime(2026, 11, 28, 23, 59, 59, tzinfo=UTC))
    archive_log(log)
    assert [path.name for path in log.parent.iterdir()] == ["translate.20261128T235959Z.raw.jsonl"]


def test_archive_log_without_any_log_does_nothing(tmp_path: Path) -> None:
    archive_log(tmp_path / "logs" / "translate.jsonl")
    assert not (tmp_path / "logs").exists()
