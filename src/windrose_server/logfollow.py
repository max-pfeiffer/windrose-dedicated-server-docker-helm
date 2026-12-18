"""Follow the server's log file (``tail -F`` for one file)."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from pathlib import Path

# The server logs ServerDescription.json, password included, whenever it saves it.
_PASSWORD = re.compile(r'("Password"\s*:\s*")(?:[^"\\]|\\.)*(")')


def redact(line: str) -> str:
    """Hide the server password in a log line."""
    return _PASSWORD.sub(r"\1***\2", line)


class LogFollower(threading.Thread):
    """Calls ``on_line`` for every line appended to ``path``.

    Waits for the file to appear. :meth:`stop` passes on what is left, including a
    final line without a line break, and ends the thread.
    """

    def __init__(
        self, path: Path, on_line: Callable[[str], None], poll_interval: float = 0.5
    ) -> None:
        """Follow ``path``, polling every ``poll_interval`` seconds."""
        super().__init__(name="log-follower", daemon=True)
        self.path = path
        self.on_line = on_line
        self.poll_interval = poll_interval
        self._stop_requested = threading.Event()

    def stop(self, timeout: float = 5.0) -> None:
        """Pass on the rest of the file and end the thread."""
        self._stop_requested.set()
        self.join(timeout)

    def run(self) -> None:
        """Copy lines until stopped."""
        while not self.path.exists():
            # On stop, look once more: the file may have appeared since the last poll.
            if self._stop_requested.wait(self.poll_interval) and not self.path.exists():
                return
        with self.path.open(encoding="utf-8", errors="replace") as log:
            pending = ""
            while True:
                stopping = self._stop_requested.is_set()
                chunk = log.readline()
                if chunk:
                    pending += chunk
                    if pending.endswith("\n"):
                        self.on_line(pending)
                        pending = ""
                    continue
                if stopping:
                    # Drained: everything written before stop() has been passed on.
                    if pending:
                        self.on_line(pending + "\n")
                    return
                self._stop_requested.wait(self.poll_interval)
