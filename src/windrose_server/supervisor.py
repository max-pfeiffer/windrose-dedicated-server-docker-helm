"""Container entrypoint: configures the server, runs it and owns its lifecycle.

- reads the configuration from environment variables and the Helm chart's files
- writes ``ServerDescription.json`` and pins the world to load
- starts the native Linux server with a log file of its own, and streams that log
  to stdout, with the password redacted
- tracks readiness from the log for ``windrose-healthcheck``
- on SIGTERM/SIGINT: passes SIGTERM on to the server, which saves the world and
  exits; kills it when it does not exit within ``WINDROSE_SHUTDOWN_TIMEOUT``

Exit codes: 0 after a requested, clean shutdown; 64 for an invalid configuration
or an unwritable volume; 137 when the server had to be killed; 65 when the server
reported that saving the world on shutdown failed; otherwise the server's own exit
code (128+N when it died from signal N).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import TextIO

from windrose_server.config import ConfigError, ServerConfig, load_environment
from windrose_server.health import ServerState
from windrose_server.housekeeping import delete_old_logs, log_file_name
from windrose_server.logfollow import LogFollower, redact
from windrose_server.paths import DEFAULT_SERVER_DIR, RuntimePaths, ServerPaths
from windrose_server.save_import import (
    ImportBusyError,
    IncompleteImportError,
    SaveImportError,
    apply_pending,
    server_save_version,
    set_aside,
)
from windrose_server.server_description import (
    PERSISTENT,
    ServerDescription,
    configure,
)

EXIT_CONFIG_ERROR = 64
EXIT_SAVE_FAILED = 65
EXIT_KILLED = 128 + signal.SIGKILL

# Reached once the world is loaded, on every start (verified with 0.10.0.9).
READY_PATTERN = re.compile(r"Server\. Change state \S+ => WaitingForFirstAccount")
# The server's last log line after a regular exit. After it, the server sometimes
# crashes while unloading (exit 139): the world was saved anyway.
LOG_CLOSED_PATTERN = re.compile(r"\]Log file closed, ")
# The synchronous save on shutdown (and on other occasions): its result.
SAVE_RESULT_PATTERN = re.compile(
    r"SaveBackupsSync\s.*Finished sync backups\..*Result (?P<result>true|false)"
)

# Variables the server process does not need to see.
HIDDEN_VARIABLES = ("PASSWORD", "PASSWORD_FILE")

logger = logging.getLogger("windrose_server")


@dataclass(frozen=True, kw_only=True)
class SupervisorOptions:
    """How the server is started and stopped: fixed in the image, set in tests."""

    server_paths: ServerPaths = field(default_factory=ServerPaths)
    runtime_paths: RuntimePaths = field(default_factory=RuntimePaths)
    launcher: tuple[str, ...] | None = None
    log_poll_interval: float = 0.5

    @property
    def command(self) -> tuple[str, ...]:
        """Return the server command line without the per-start arguments."""
        if self.launcher is not None:
            return self.launcher
        # "R5" is the project name, as in the official WindroseServer.sh.
        return (str(self.server_paths.executable), "R5")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> SupervisorOptions:
        """Read the test and debugging overrides from the process environment.

        ``WINDROSE_SERVER_DIR``, ``WINDROSE_LAUNCHER`` and ``WINDROSE_RUNTIME_DIR``.
        Never from the Helm chart's files: whoever can edit a ConfigMap must not be
        able to run any command in the container.
        """
        launcher = tuple(shlex.split(env.get("WINDROSE_LAUNCHER", ""))) or None
        return cls(
            server_paths=ServerPaths(
                Path(env.get("WINDROSE_SERVER_DIR", "") or DEFAULT_SERVER_DIR)
            ),
            runtime_paths=RuntimePaths.from_env(env),
            launcher=launcher,
        )


def exit_status(returncode: int) -> int:
    """Map a ``Popen.returncode`` to a shell-style exit status (signal N -> 128+N)."""
    return 128 - returncode if returncode < 0 else returncode


class Supervisor:
    """Runs one server process from start to exit."""

    def __init__(
        self,
        config: ServerConfig,
        options: SupervisorOptions,
        *,
        env: Mapping[str, str],
        out: TextIO | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Prepare a supervisor; :meth:`run` starts the server."""
        self.config = config
        self.options = options
        self.paths = options.server_paths
        self.runtime = options.runtime_paths
        self.env = env
        self.out = out if out is not None else sys.stdout
        self.now = now
        self.stop_requested = threading.Event()
        self.log_name = log_file_name(now())
        self.description: ServerDescription | None = None
        self.state: ServerState | None = None
        self.log_closed = False
        # Result of the last synchronous save the server logged; None: none yet.
        self.last_save_ok: bool | None = None
        self.killed = False

    @property
    def log_path(self) -> Path:
        """Return the log file of this start."""
        return self.paths.logs_dir / self.log_name

    def request_stop(self) -> None:
        """Ask for a graceful shutdown; safe to call from signal handlers."""
        self.stop_requested.set()

    def server_environment(self) -> dict[str, str]:
        """Return the server's environment: ours without the secrets."""
        return {
            key: value for key, value in self.env.items() if key not in HIDDEN_VARIABLES
        }

    def prepare(self) -> None:
        """Clear the files of an earlier start and check that the volume is writable.

        ``/tmp`` survives a container restart.
        """
        runtime = self.runtime
        runtime.runtime_dir.mkdir(parents=True, exist_ok=True)
        runtime.stopping_marker.unlink(missing_ok=True)
        runtime.state_file.unlink(missing_ok=True)
        runtime.sentry_dir.mkdir(mode=0o700, exist_ok=True)
        # For windrose-import --restart.
        runtime.supervisor_pid_file.write_text(str(os.getpid()), encoding="ascii")

        saved = self.paths.saved_dir
        try:
            self.paths.logs_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise self._unwritable(error.filename, error.strerror) from error
        for directory in (saved, self.paths.logs_dir):
            if not os.access(directory, os.W_OK | os.X_OK):
                raise self._unwritable(directory, "no write permission")

    @staticmethod
    def _unwritable(path: object, reason: str | None) -> ConfigError:
        return ConfigError(
            f"the volume is not writable for UID {os.getuid()}, GID {os.getgid()}: "
            f"{path}: {reason}. Change the owner of the volume, "
            "or set securityContext.fsGroup on Kubernetes"
        )

    def housekeeping(self) -> None:
        """Delete old logs. A failure must not keep the server down."""
        try:
            deleted = delete_old_logs(self.paths.logs_dir, self.config.log_keep)
        except OSError as error:
            logger.warning("WARNING: could not delete old logs: %s", error)
            return
        if deleted:
            logger.info("Deleted %d old log files", deleted)

    def apply_import(self) -> None:
        """Install a world staged by ``windrose-import`` before the server starts.

        A failed import is moved aside and stops the container once: the next start
        runs the current world, and nothing pending can replace it later.
        """
        now = self.now()
        try:
            applied = apply_pending(
                self.paths,
                server_save_version(self.env, self.paths),
                now,
                self.config.world_island_id_file or self.paths.world_island_id_file,
            )
        except ImportBusyError:
            logger.warning(
                "WARNING: an import is being uploaded right now: it is applied at the "
                "next start"
            )
            return
        except IncompleteImportError as error:
            raise ConfigError(f"cannot import the world: {error}") from error
        except (SaveImportError, OSError) as error:
            try:
                failed = set_aside(self.paths.import_dir, now)
            except OSError:
                failed = None
            raise ConfigError(
                f"cannot import the world: {error}. The current world is unchanged"
                + (f"; the import was moved to {failed}" if failed else "")
            ) from error
        if applied is None:
            return
        logger.info("Imported %s", applied.archive.describe())
        if applied.backup is not None:
            logger.info("The world's previous files are in %s", applied.backup)
        if (
            self.config.world_island_id
            and self.config.world_island_id.upper() != applied.archive.world_id
        ):
            logger.warning(
                "WARNING: WORLD_ISLAND_ID is set to %s: the server loads that world, "
                "not the imported one",
                self.config.world_island_id,
            )

    def configure_server(self) -> ServerDescription:
        """Write ServerDescription.json and log what the server will run with."""
        try:
            description = configure(self.paths, self.config, self.now())
        except OSError as error:
            raise ConfigError(
                f"cannot write the server description: {error}"
            ) from error
        persistent = description.persistent
        port = description.direct_connection_port
        logger.info(
            "Server name: %s, max players: %s, region: %s, password: %s",
            persistent["ServerName"] or "(none)",
            persistent["MaxPlayerCount"],
            persistent["UserSelectedRegion"] or "automatic",
            "set" if persistent["IsPasswordProtected"] else "none",
        )
        logger.info(
            "Connection: %s",
            f"direct, port {port} TCP and UDP" if port else "ICE/P2P (dynamic ports)",
        )
        logger.info(
            "World: %s",
            persistent["WorldIslandId"] or "none yet, the server creates one",
        )
        logger.info("ServerDescription.json written")
        return description

    def run(self) -> int:
        """Configure, start and supervise the server; return the exit status."""
        self.prepare()
        self.housekeeping()
        self.apply_import()
        self.description = self.configure_server()
        if self.stop_requested.is_set():
            logger.info("Stop requested before the server started, exiting")
            return 0

        command = [
            *self.options.command,
            f"-LOG={self.log_name}",
            *self.config.extra_args,
        ]
        logger.info("Starting: %s", shlex.join(command))
        follower = LogFollower(
            self.log_path, self.on_log_line, self.options.log_poll_interval
        )
        try:
            process = subprocess.Popen(
                command,
                cwd=self.paths.server_dir,
                env=self.server_environment(),
                # The server prints its log to stdout too: block-buffered (lines are
                # late, the last ones get lost) and with the password in plain text.
                # Never pass it on; the log file is complete and gets redacted.
                stdout=subprocess.DEVNULL,
                # Own session and process group: a terminal Ctrl+C (SIGINT to the
                # foreground process group) reaches only us, and the server is
                # stopped gracefully. The group also holds its crash reporter.
                start_new_session=True,
            )
        except OSError as error:
            raise ConfigError(f"cannot start the server: {error}") from error
        self.state = ServerState(
            pid=process.pid,
            direct_connection_port=self.description.direct_connection_port,
        )
        self.state.write(self.runtime.state_file)
        follower.start()

        while process.poll() is None:
            if self.stop_requested.wait(0.2):
                self.shutdown(process)
                break
        returncode = process.wait()
        # Leftovers of the server's process group, e.g. the crash reporter.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGTERM)
        follower.stop()
        self.runtime.state_file.unlink(missing_ok=True)
        return self.exit_status(returncode)

    def exit_status(self, returncode: int) -> int:
        """Return the container's exit status."""
        status = exit_status(returncode)
        if self.killed:
            logger.info("Server exited with code %d after it was killed", status)
            return EXIT_KILLED
        if self.stop_requested.is_set() and self.last_save_ok is False:
            logger.error(
                "ERROR: server stopped (exit code %d), but saving the world failed",
                status,
            )
            return EXIT_SAVE_FAILED
        if self.stop_requested.is_set() and (self.log_closed or status == 0):
            if self.last_save_ok:
                logger.info(
                    "Server stopped (exit code %d), the world was saved", status
                )
            else:
                logger.info("Server stopped (exit code %d)", status)
            return 0
        logger.info("Server exited with code %d", status)
        return status

    def on_log_line(self, line: str) -> None:
        """Pass a log line on to stdout and track the server's state."""
        if self.config.log_to_stdout:
            self.out.write(redact(line))
            self.out.flush()
        if LOG_CLOSED_PATTERN.search(line):
            self.log_closed = True
        elif match := SAVE_RESULT_PATTERN.search(line):
            self.last_save_ok = match["result"] == "true"
        elif (
            self.state is not None
            and not self.state.ready
            and READY_PATTERN.search(line)
        ):
            self.state = ServerState(
                pid=self.state.pid,
                ready=True,
                direct_connection_port=self.state.direct_connection_port,
            )
            self.state.write(self.runtime.state_file)
            logger.info("Server is ready%s", self._invite_code_note())

    def _invite_code_note(self) -> str:
        """Return the invite code the server registered, as far as it is known.

        Only reads: the running server may be rewriting the file right now, so a
        half-written file must be ignored, never moved aside or repaired.
        """
        try:
            data = json.loads(self.paths.server_description.read_text(encoding="utf-8"))
            code = data[PERSISTENT]["InviteCode"]
        except (OSError, ValueError, TypeError, KeyError):
            return ""
        return f", invite code: {code}" if isinstance(code, str) and code else ""

    def shutdown(self, process: subprocess.Popen[bytes]) -> None:
        """Graceful shutdown: on SIGTERM the server saves the world and exits."""
        # Health checks stand down while the server saves.
        self.runtime.stopping_marker.touch()
        logger.info("Stop requested, stopping the server (it saves the world)")
        with suppress(ProcessLookupError):
            process.send_signal(signal.SIGTERM)
        try:
            process.wait(self.config.shutdown_timeout)
        except subprocess.TimeoutExpired:
            logger.warning(
                "WARNING: server did not exit within %ds, killing it",
                self.config.shutdown_timeout,
            )
            self.killed = True
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def configure_logging() -> None:
    """Log the supervisor's own messages to stdout, marked as such."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("[supervisor] %(message)s"))
    logger.handlers[:] = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False


def main(env: Mapping[str, str] | None = None) -> int:
    """``windrose-server``: the container's entrypoint (behind tini)."""
    env = os.environ if env is None else env
    configure_logging()
    logger.info("Starting Windrose dedicated server")
    try:
        config = ServerConfig.from_env(load_environment(env))
    except ConfigError as error:
        logger.error("ERROR: %s", error)
        return EXIT_CONFIG_ERROR
    supervisor = Supervisor(config, SupervisorOptions.from_env(env), env=env)

    def on_signal(signum: int, frame: FrameType | None) -> None:
        supervisor.request_stop()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    try:
        return supervisor.run()
    except ConfigError as error:
        logger.error("ERROR: %s", error)
        return EXIT_CONFIG_ERROR
    finally:
        supervisor.runtime.supervisor_pid_file.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
