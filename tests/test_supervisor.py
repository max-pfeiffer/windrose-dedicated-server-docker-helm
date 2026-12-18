"""Tests for the supervisor, run against tests/fake_server.py."""

import io
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from io import StringIO
from pathlib import Path

import pytest

from windrose_server.config import ConfigError, ServerConfig
from windrose_server.health import ServerState
from windrose_server.paths import RuntimePaths, ServerPaths
from windrose_server.supervisor import (
    EXIT_CONFIG_ERROR,
    EXIT_KILLED,
    EXIT_SAVE_FAILED,
    Supervisor,
    SupervisorOptions,
    exit_status,
    main,
)

FAKE_SERVER = Path(__file__).parent / "fake_server.py"
TIMEOUT = 15.0


class Harness:
    """A supervisor with a fake server in temporary directories."""

    def __init__(self, tmp_path: Path) -> None:
        """Create the server and runtime directories."""
        self.server_dir = tmp_path / "srv"
        (self.server_dir / "R5" / "Saved").mkdir(parents=True)
        self.runtime_dir = tmp_path / "run"
        self.args_file = tmp_path / "args.json"
        self.out = StringIO()

    @property
    def options(self) -> SupervisorOptions:
        """Return options that start the fake server."""
        return SupervisorOptions(
            server_paths=ServerPaths(self.server_dir),
            runtime_paths=RuntimePaths(self.runtime_dir),
            launcher=(sys.executable, str(FAKE_SERVER), "R5"),
            log_poll_interval=0.05,
        )

    def supervisor(self, config: ServerConfig, **env: str) -> Supervisor:
        """Return a supervisor for the fake server."""
        return Supervisor(
            config,
            self.options,
            env={**os.environ, "FAKE_ARGS_FILE": str(self.args_file), **env},
            out=self.out,
        )

    def state(self) -> ServerState | None:
        """Return the state file's content."""
        return ServerState.read(RuntimePaths(self.runtime_dir).state_file)

    def description(self) -> dict:
        """Return ServerDescription.json from the volume."""
        path = ServerPaths(self.server_dir).server_description
        return json.loads(path.read_text(encoding="utf-8"))


def run_in_thread(supervisor: Supervisor) -> tuple[threading.Thread, list[int]]:
    """Run the supervisor in a thread; the list receives the exit status."""
    result: list[int] = []
    thread = threading.Thread(
        target=lambda: result.append(supervisor.run()), daemon=True
    )
    thread.start()
    return thread, result


def wait_until_ready(harness: Harness) -> ServerState:
    """Wait for the ready state of the fake server."""
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        state = harness.state()
        if state is not None and state.ready:
            return state
        time.sleep(0.05)
    pytest.fail("the fake server did not get ready")


@pytest.fixture()
def harness(tmp_path: Path) -> Harness:
    """Provide a harness in a temporary directory."""
    return Harness(tmp_path)


def test_graceful_stop(harness: Harness) -> None:
    """A stop sends SIGTERM; the server saves, and the container exits with 0."""
    supervisor = harness.supervisor(
        ServerConfig(password="hunter2", server_name="Atlantis")
    )
    thread, result = run_in_thread(supervisor)

    state = wait_until_ready(harness)
    assert state.direct_connection_port is None
    supervisor.request_stop()
    thread.join(TIMEOUT)

    assert result == [0]
    output = harness.out.getvalue()
    assert "SaveBackupsSync" in output
    assert "Log file closed" in output
    assert harness.state() is None
    assert (harness.runtime_dir / "windrose-stopping").exists()


def test_log_is_streamed_with_password_redacted(harness: Harness) -> None:
    """The server logs the password; stdout must not show it."""
    supervisor = harness.supervisor(ServerConfig(password="hunter2"))
    thread, _ = run_in_thread(supervisor)
    wait_until_ready(harness)
    supervisor.request_stop()
    thread.join(TIMEOUT)

    output = harness.out.getvalue()
    assert '"Password": "***"' in output
    assert "hunter2" not in output
    assert "WaitingForFirstAccount" in output


def test_log_to_stdout_disabled(harness: Harness) -> None:
    """With WINDROSE_LOG_TO_STDOUT=false nothing of the log goes to stdout."""
    supervisor = harness.supervisor(ServerConfig(log_to_stdout=False))
    thread, result = run_in_thread(supervisor)
    wait_until_ready(harness)
    supervisor.request_stop()
    thread.join(TIMEOUT)

    assert result == [0]
    assert harness.out.getvalue() == ""


def test_command_line_and_environment(harness: Harness) -> None:
    """The server gets its own log file and extra args, but no password variables."""
    supervisor = harness.supervisor(
        ServerConfig(extra_args=("-FORCELOGFLUSH",)),
        PASSWORD="hunter2",
        PASSWORD_FILE="/run/secrets/password",
    )
    thread, _ = run_in_thread(supervisor)
    wait_until_ready(harness)
    supervisor.request_stop()
    thread.join(TIMEOUT)

    started = json.loads(harness.args_file.read_text(encoding="utf-8"))
    assert started["args"] == ["R5", f"-LOG={supervisor.log_name}", "-FORCELOGFLUSH"]
    assert "PASSWORD" not in started["env"]
    assert "PASSWORD_FILE" not in started["env"]
    assert (harness.server_dir / "R5" / "Saved" / "Logs" / supervisor.log_name).exists()


def test_server_description_is_written_before_start(harness: Harness) -> None:
    """The configuration reaches ServerDescription.json; the world ID survives."""
    config = ServerConfig(
        server_name="Atlantis",
        password="hunter2",
        use_direct_connection=True,
        direct_connection_server_port=28050,
    )
    supervisor = harness.supervisor(config)
    thread, result = run_in_thread(supervisor)
    state = wait_until_ready(harness)
    supervisor.request_stop()
    thread.join(TIMEOUT)

    assert result == [0]
    assert state.direct_connection_port == 28050
    persistent = harness.description()["ServerDescription_Persistent"]
    assert persistent["ServerName"] == "Atlantis"
    assert persistent["IsPasswordProtected"] is True
    world = persistent["WorldIslandId"]
    assert world

    # Second start: the world the server created is pinned.
    supervisor = harness.supervisor(config)
    thread, _ = run_in_thread(supervisor)
    wait_until_ready(harness)
    supervisor.request_stop()
    thread.join(TIMEOUT)
    assert (
        harness.description()["ServerDescription_Persistent"]["WorldIslandId"] == world
    )
    assert (
        harness.server_dir / "R5" / "Saved" / "world_island_id"
    ).read_text() == world


def test_crash_after_save_still_counts_as_clean_stop(harness: Harness) -> None:
    """The real server sometimes segfaults after "Log file closed": it saved."""
    supervisor = harness.supervisor(ServerConfig(), FAKE_EXIT_CODE="139")
    thread, result = run_in_thread(supervisor)
    wait_until_ready(harness)
    supervisor.request_stop()
    thread.join(TIMEOUT)

    assert result == [0]


def test_unexpected_exit_returns_server_status(harness: Harness) -> None:
    """A server that exits on its own fails the container, so it gets restarted."""
    supervisor = harness.supervisor(ServerConfig(), FAKE_CRASH="1")
    thread, result = run_in_thread(supervisor)
    thread.join(TIMEOUT)

    assert result == [1]
    assert "fake crash" in harness.out.getvalue()


def test_server_is_killed_after_shutdown_timeout(harness: Harness) -> None:
    """A server that ignores SIGTERM is killed after WINDROSE_SHUTDOWN_TIMEOUT."""
    supervisor = harness.supervisor(
        ServerConfig(shutdown_timeout=1), FAKE_IGNORE_TERM="1"
    )
    thread, result = run_in_thread(supervisor)
    wait_until_ready(harness)
    started = time.monotonic()
    supervisor.request_stop()
    thread.join(TIMEOUT)

    assert result == [EXIT_KILLED]
    assert time.monotonic() - started < 5


def test_stop_before_start(harness: Harness) -> None:
    """A stop during preparation never starts the server."""
    supervisor = harness.supervisor(ServerConfig())
    supervisor.request_stop()

    assert supervisor.run() == 0
    assert not harness.args_file.exists()


def test_stale_runtime_files_are_removed(harness: Harness) -> None:
    """/tmp survives a container restart: old markers must not confuse health checks."""
    harness.runtime_dir.mkdir()
    (harness.runtime_dir / "windrose-stopping").touch()
    ServerState(pid=1, ready=True).write(harness.runtime_dir / "windrose-server.json")
    supervisor = harness.supervisor(ServerConfig())

    supervisor.prepare()

    assert not (harness.runtime_dir / "windrose-stopping").exists()
    assert harness.state() is None
    assert (harness.runtime_dir / "windrose-sentry-native").is_dir()


def test_old_logs_are_deleted(harness: Harness) -> None:
    """Only the newest logs are kept."""
    logs = harness.server_dir / "R5" / "Saved" / "Logs"
    logs.mkdir()
    for day in range(1, 6):
        (logs / f"R5-2026.12.0{day}-10.00.00.log").touch()
    supervisor = harness.supervisor(ServerConfig(log_keep=3))

    supervisor.prepare()
    supervisor.housekeeping()

    assert sorted(path.name for path in logs.iterdir()) == [
        "R5-2026.12.04-10.00.00.log",
        "R5-2026.12.05-10.00.00.log",
    ]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_unwritable_volume(harness: Harness) -> None:
    """An unwritable volume exits with 64 and names the UID."""
    saved = harness.server_dir / "R5" / "Saved"
    (saved / "Logs").mkdir()
    saved.chmod(0o555)
    try:
        exit_code = main(
            {
                "WINDROSE_SERVER_DIR": str(harness.server_dir),
                "WINDROSE_RUNTIME_DIR": str(harness.runtime_dir),
            }
        )
    finally:
        saved.chmod(0o755)
    assert exit_code == EXIT_CONFIG_ERROR


def test_invalid_configuration_exits_with_64(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A configuration error exits with 64 and a clear message."""
    assert main({"MAX_PLAYER_COUNT": "many"}) == EXIT_CONFIG_ERROR
    assert "MAX_PLAYER_COUNT must be an integer" in capsys.readouterr().out


def test_sigterm_to_entrypoint(tmp_path: Path) -> None:
    """The console script stops the server gracefully on SIGTERM and exits 0."""
    harness = Harness(tmp_path)
    env = {
        **os.environ,
        "WINDROSE_SERVER_DIR": str(harness.server_dir),
        "WINDROSE_RUNTIME_DIR": str(harness.runtime_dir),
        "WINDROSE_LAUNCHER": f"{sys.executable} {FAKE_SERVER} R5",
        "SERVER_NAME": "Atlantis",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "windrose_server.supervisor"],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        wait_until_ready(harness)
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=TIMEOUT)
    finally:
        process.kill()
    assert process.returncode == 0
    assert "[supervisor] Server is ready, invite code: fake1234" in output
    assert "[supervisor] Server stopped (exit code 143), the world was saved" in output


@pytest.mark.parametrize(
    ("returncode", "expected"), [(0, 0), (1, 1), (-9, 137), (-15, 143)]
)
def test_exit_status(returncode: int, expected: int) -> None:
    """Signals map to 128+N like in a shell."""
    assert exit_status(returncode) == expected


def test_options_from_env() -> None:
    """Test overrides come from the process environment."""
    options = SupervisorOptions.from_env(
        {"WINDROSE_SERVER_DIR": "/x", "WINDROSE_LAUNCHER": "python3 fake.py R5"}
    )
    assert options.server_paths.server_dir == Path("/x")
    assert options.command == ("python3", "fake.py", "R5")
    assert SupervisorOptions.from_env({}).command == (
        "/srv/windrose/R5/Binaries/Linux/WindroseServer-Linux-Shipping",
        "R5",
    )


def test_server_binary_missing(harness: Harness) -> None:
    """A missing server binary is reported, not a traceback."""
    options = SupervisorOptions(
        server_paths=ServerPaths(harness.server_dir),
        runtime_paths=RuntimePaths(harness.runtime_dir),
    )
    supervisor = Supervisor(ServerConfig(), options, env={}, out=harness.out)
    with pytest.raises(ConfigError, match="cannot start the server"):
        supervisor.run()


def test_server_stdout_never_reaches_the_container_log(tmp_path: Path) -> None:
    """The server's own stdout never reaches the container log.

    Regression: with WINDROSE_LOG_TO_STDOUT=false it was passed through, password
    included.
    """
    harness = Harness(tmp_path)
    env = {
        **os.environ,
        "WINDROSE_SERVER_DIR": str(harness.server_dir),
        "WINDROSE_RUNTIME_DIR": str(harness.runtime_dir),
        "WINDROSE_LAUNCHER": f"{sys.executable} {FAKE_SERVER} R5",
        "WINDROSE_LOG_TO_STDOUT": "false",
        "PASSWORD": "hunter2",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "windrose_server.supervisor"],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        wait_until_ready(harness)
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=TIMEOUT)
    finally:
        process.kill()
    assert process.returncode == 0
    assert "[supervisor] Server is ready" in output
    assert "hunter2" not in output
    assert "Password" not in output


def test_failed_save_on_stop(harness: Harness) -> None:
    """A stop whose save the server reports as failed must not look clean."""
    supervisor = harness.supervisor(ServerConfig(), FAKE_SAVE_FAILS="1")
    thread, result = run_in_thread(supervisor)
    wait_until_ready(harness)
    supervisor.request_stop()
    thread.join(TIMEOUT)

    assert result == [EXIT_SAVE_FAILED]


def test_clean_stop_reports_the_save(harness: Harness) -> None:
    """The exit message names the save only when the server confirmed it."""
    supervisor = harness.supervisor(ServerConfig())
    thread, _ = run_in_thread(supervisor)
    wait_until_ready(harness)
    supervisor.request_stop()
    thread.join(TIMEOUT)

    assert supervisor.last_save_ok is True


def test_ready_note_never_touches_a_half_written_description(
    harness: Harness,
) -> None:
    """Reading the invite code never changes ServerDescription.json.

    Regression: a half-written file (the server rewriting it) was moved aside.
    """
    supervisor = harness.supervisor(ServerConfig())
    path = ServerPaths(harness.server_dir).server_description
    path.write_text('{"Version": 1, "ServerDesc', encoding="utf-8")

    assert supervisor._invite_code_note() == ""
    assert path.read_text(encoding="utf-8") == '{"Version": 1, "ServerDesc'
    assert list(path.parent.glob("*.invalid-*")) == []


def test_staged_import_is_applied_before_start(
    harness: Harness,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """windrose-import stages a world; the next start installs and loads it."""
    monkeypatch.setattr(logging.getLogger("windrose_server"), "propagate", True)
    caplog.set_level(logging.INFO, logger="windrose_server")
    from tests.test_save_import import WORLD, backup_bytes, latest
    from windrose_server.save_import import stage

    paths = ServerPaths(harness.server_dir)
    stage(io.BytesIO(backup_bytes()), paths.import_dir, name=latest())
    supervisor = harness.supervisor(ServerConfig())
    thread, result = run_in_thread(supervisor)
    wait_until_ready(harness)
    assert RuntimePaths(harness.runtime_dir).supervisor_pid_file.read_text() == str(
        os.getpid()
    )
    supervisor.request_stop()
    thread.join(TIMEOUT)

    assert result == [0]
    assert harness.description()["ServerDescription_Persistent"]["WorldIslandId"] == (
        WORLD
    )
    assert (paths.world_backups_dir / WORLD / latest()).is_file()
    assert f"Imported world {WORLD} 'Archipelago'" in caplog.text


def test_failed_import_exits_64_once(harness: Harness) -> None:
    """An import that cannot be applied is set aside; the world stays unchanged."""
    from tests.test_save_import import backup_bytes, latest
    from windrose_server.save_import import stage

    paths = ServerPaths(harness.server_dir)
    stage(io.BytesIO(backup_bytes()), paths.import_dir, name=latest(version="9.0.0"))
    supervisor = harness.supervisor(
        ServerConfig(), WINDROSE_SERVER_VERSION="0.10.0.9.32-22d39a16"
    )

    with pytest.raises(ConfigError, match=r"cannot import the world: .*would delete"):
        supervisor.run()
    assert [p.name for p in paths.import_dir.glob("failed-*.zip")]
    assert not (paths.import_dir / "pending.zip").exists()
