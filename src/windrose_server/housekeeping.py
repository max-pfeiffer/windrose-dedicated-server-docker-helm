"""Clean-up before the server starts."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

# Only the supervisor's own log names; the server's default "R5.log" and its
# "R5-backup-*.log" copies from earlier image versions are left alone.
LOG_PATTERN = "R5-[0-9][0-9][0-9][0-9].[0-9][0-9].[0-9][0-9]-*.log"


def log_file_name(now: datetime) -> str:
    """Return the name of the log file for a server started at ``now``.

    A new name per start: the server never has to rotate, and the supervisor never
    follows a file of an earlier start.
    """
    return f"R5-{now.astimezone(UTC):%Y.%m.%d-%H.%M.%S}.log"


def delete_old_logs(logs_dir: Path, keep: int) -> int:
    """Delete the oldest logs so that ``keep`` remain including the next one.

    ``keep`` 0 keeps all. Returns the number of deleted files.
    """
    if keep == 0:
        return 0
    logs = sorted(logs_dir.glob(LOG_PATTERN), reverse=True)
    old = logs[keep - 1 :]
    for log in old:
        log.unlink()
    return len(old)
