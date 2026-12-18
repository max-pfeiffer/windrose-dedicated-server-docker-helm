"""Tests for windrose-healthcheck."""

import os
from pathlib import Path

import pytest

from windrose_server.health import ServerState, bound_ports, check, main
from windrose_server.paths import RuntimePaths

# /proc/net/tcp6 and /proc/net/udp of a running server with direct connection on
# port 28050 (0x6D92), captured in a container.
ANY6 = "0" * 32
LOCAL6 = "0000000000000000FFFF00000100007F"
TCP6 = (
    "  sl  local_address remote_address st\n"
    f"   0: {ANY6}:6D92 {ANY6}:0000 0A\n"
    f"   1: {LOCAL6}:8F2C {LOCAL6}:6D92 01\n"
)
UDP = "  sl  local_address rem_address   st\n  10: 00000000:6D92 00000000:0000 07\n"


@pytest.fixture()
def paths(tmp_path: Path) -> RuntimePaths:
    """Provide an empty runtime directory."""
    return RuntimePaths(tmp_path)


@pytest.fixture()
def proc_net(tmp_path: Path) -> Path:
    """Provide socket tables of a server listening on 28050."""
    directory = tmp_path / "net"
    directory.mkdir()
    (directory / "tcp6").write_text(TCP6, encoding="ascii")
    (directory / "udp").write_text(UDP, encoding="ascii")
    return directory


def test_not_started(paths: RuntimePaths, proc_net: Path) -> None:
    """Without a state file the server has not started yet."""
    assert check(paths, proc_net) == (False, "server not started yet")


def test_starting(paths: RuntimePaths, proc_net: Path) -> None:
    """Before the world is loaded the server is not healthy."""
    ServerState(pid=os.getpid()).write(paths.state_file)
    assert check(paths, proc_net) == (False, "server is starting, world not loaded yet")


def test_ready_without_direct_connection(paths: RuntimePaths, proc_net: Path) -> None:
    """In ICE/P2P mode, readiness is all there is to check."""
    ServerState(pid=os.getpid(), ready=True).write(paths.state_file)
    assert check(paths, proc_net) == (True, "server is ready")


def test_ready_and_listening(paths: RuntimePaths, proc_net: Path) -> None:
    """With direct connection the port must be bound, TCP and UDP."""
    ServerState(pid=os.getpid(), ready=True, direct_connection_port=28050).write(
        paths.state_file
    )
    assert check(paths, proc_net) == (True, "server is ready")


def test_not_listening(paths: RuntimePaths, proc_net: Path) -> None:
    """A server that stopped listening is not healthy."""
    ServerState(pid=os.getpid(), ready=True, direct_connection_port=28051).write(
        paths.state_file
    )
    assert check(paths, proc_net) == (False, "server does not listen on TCP port 28051")


def test_udp_not_bound(paths: RuntimePaths, proc_net: Path) -> None:
    """The UDP socket matters as much as the TCP one."""
    (proc_net / "udp").write_text(UDP.replace("6D92", "6D93"), encoding="ascii")
    ServerState(pid=os.getpid(), ready=True, direct_connection_port=28050).write(
        paths.state_file
    )
    assert check(paths, proc_net) == (False, "server does not listen on UDP port 28050")


def test_process_gone(paths: RuntimePaths, proc_net: Path) -> None:
    """A dead server process is not healthy."""
    ServerState(pid=2**22 + 1, ready=True).write(paths.state_file)
    healthy, reason = check(paths, proc_net)
    assert not healthy
    assert "is not running" in reason


def test_stopping(paths: RuntimePaths, proc_net: Path) -> None:
    """During a shutdown the check stands down, so the save is not interrupted."""
    paths.stopping_marker.touch()
    assert check(paths, proc_net) == (True, "stopping, check skipped")


def test_damaged_state_file(paths: RuntimePaths, proc_net: Path) -> None:
    """A damaged state file counts as no state."""
    paths.state_file.write_text("{", encoding="utf-8")
    assert check(paths, proc_net) == (False, "server not started yet")


def test_bound_ports(proc_net: Path) -> None:
    """Only sockets in the given state count; missing tables are skipped."""
    assert bound_ports(proc_net, "tcp", "0A") == {28050}
    assert bound_ports(proc_net, "udp", "07") == {28050}
    assert bound_ports(proc_net / "missing", "tcp", "0A") == set()


def test_main(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    """The console script prints the reason and exits 0 or 1."""
    env = {"WINDROSE_RUNTIME_DIR": str(paths.runtime_dir)}
    assert main(env) == 1
    paths.stopping_marker.touch()
    assert main(env) == 0
    assert (
        capsys.readouterr().out == "server not started yet\nstopping, check skipped\n"
    )
