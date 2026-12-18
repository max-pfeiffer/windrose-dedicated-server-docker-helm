"""Tests for the log follower and the password redaction."""

import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from windrose_server.housekeeping import log_file_name
from windrose_server.logfollow import LogFollower, redact


def follow(path: Path, writes: list[str], delay: float = 0.0) -> list[str]:
    """Follow ``path`` while ``writes`` are appended, return the lines passed on."""
    lines: list[str] = []
    follower = LogFollower(path, lines.append, poll_interval=0.01)
    follower.start()
    for text in writes:
        time.sleep(delay)
        with path.open("a", encoding="utf-8") as log:
            log.write(text)
    follower.stop()
    return lines


def test_lines_are_passed_on(tmp_path: Path) -> None:
    """Complete lines are passed on, also when split across writes."""
    lines = follow(tmp_path / "R5.log", ["first\nsec", "ond\n", "third\n"], delay=0.03)
    assert lines == ["first\n", "second\n", "third\n"]


def test_final_line_without_line_break(tmp_path: Path) -> None:
    """On stop, a last line without a line break is not lost."""
    assert follow(tmp_path / "R5.log", ["done\nunfinished"]) == [
        "done\n",
        "unfinished\n",
    ]


def test_file_created_late(tmp_path: Path) -> None:
    """The follower waits for the server to create the file."""
    assert follow(tmp_path / "R5.log", ["hello\n"], delay=0.05) == ["hello\n"]


def test_stop_without_file(tmp_path: Path) -> None:
    """Stopping before the file exists ends the thread."""
    follower = LogFollower(tmp_path / "missing.log", print, poll_interval=0.01)
    follower.start()
    follower.stop()
    assert not follower.is_alive()


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('\t\t"Password": "hunter2",\n', '\t\t"Password": "***",\n'),
        ('"Password":"with \\"quotes\\""', '"Password":"***"'),
        ('"Password": ""', '"Password": "***"'),
        ('"IsPasswordProtected": true,', '"IsPasswordProtected": true,'),
    ],
)
def test_redact(line: str, expected: str) -> None:
    """The password in the server's ServerDescription.json dump is hidden."""
    assert redact(line) == expected


def test_log_file_name() -> None:
    """Log names are unique per start and sort by time."""
    assert log_file_name(datetime(2026, 12, 18, 13, 5, 9, tzinfo=UTC)) == (
        "R5-2026.12.18-13.05.09.log"
    )
