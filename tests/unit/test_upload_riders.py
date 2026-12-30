"""Tests for uploading the rider list."""

import json
from pathlib import Path

import pytest

from scripts import aws_setup

HEADINGS = "Name,ZwiftPower ID,Handicap Group,Gender,Guest\n"


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    """Run in an empty folder, and collect the AWS commands instead of running them."""
    run: list[list[str]] = []

    def record(command: list[str], capture: bool = False) -> str:
        run.append(command)
        return ""

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(aws_setup, "run_command", record)
    return run


def upload(text: str) -> bool:
    path = Path("list.csv")
    path.write_text(text, encoding="utf-8")
    return aws_setup.upload_riders("bucket", path)


def test_good_list_is_uploaded(commands: list[list[str]]) -> None:
    assert upload(HEADINGS + "Pat,11,A3,M,N\n")
    assert len(commands) == 1
    riders = json.loads(Path("data/riders.json").read_text())["riders"]
    assert [(r["name"], r["gender"], r["guest"]) for r in riders] == [
        ("Pat", "M", False)
    ]


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("Pat,11,A3,M,N\n", "Missing: Name, ZwiftPower ID, Handicap Group"),
        ("Name,ID,Handicap Group\nPat,11,A3\n", "Missing: ZwiftPower ID"),
        ("", "Missing: Name"),
        (HEADINGS, "no riders"),
        (HEADINGS + "Pat,11,A9,M,N\n", "no riders"),
    ],
)
def test_list_with_no_riders_is_refused(
    commands: list[list[str]], caplog: pytest.LogCaptureFixture, text: str, reason: str
) -> None:
    assert not upload(text)
    assert reason in caplog.text
    assert commands == []
    assert not Path("data/riders.json").exists()


def test_lines_left_out_are_listed(
    commands: list[list[str]], caplog: pytest.LogCaptureFixture
) -> None:
    assert upload(HEADINGS + "Pat,11,A3,M,N\nLee,22,,F,N\nSam,,B1,M,N\n")
    assert len(commands) == 1
    assert "Line 3 left out" in caplog.text
    assert "Line 4 left out" in caplog.text
    assert "Line 2" not in caplog.text
