"""``windrose-healthcheck``: check that the server is up and accepts players.

The server has no admin or query channel. So the check combines:

- the supervisor's state file: the server process is alive, and its log reached
  ``WaitingForFirstAccount``, which it does once the world is loaded;
- with direct connection, the kernel's socket tables: the server listens on the
  configured port, TCP and UDP.

While the supervisor stops the server, the check succeeds without looking, so that
Kubernetes does not restart the container in the middle of saving.

Exit codes: 0 healthy, 1 not (yet) healthy.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from windrose_server.paths import RuntimePaths

PROC_NET = Path("/proc/net")
TCP_LISTEN = "0A"
UDP_UNCONNECTED = "07"


@dataclass(frozen=True)
class ServerState:
    """What the supervisor knows about the running server."""

    pid: int
    ready: bool = False
    direct_connection_port: int | None = None

    def write(self, path: Path) -> None:
        """Write the state atomically."""
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_text(json.dumps(asdict(self)), encoding="utf-8")
        temporary.replace(path)

    @classmethod
    def read(cls, path: Path) -> ServerState | None:
        """Return the state; ``None`` if there is none (yet)."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(**data)
        except (OSError, ValueError, TypeError):
            return None


def process_alive(pid: int) -> bool:
    """Return whether a process with this PID exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def bound_ports(proc_net: Path, protocol: str, state: str) -> set[int]:
    """Return the local ports in ``state`` from ``/proc/net/<protocol>{,6}``."""
    ports: set[int] = set()
    for name in (protocol, f"{protocol}6"):
        try:
            lines = (proc_net / name).read_text(encoding="ascii").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) > 3 and fields[3] == state:
                ports.add(int(fields[1].rsplit(":", 1)[1], 16))
    return ports


def check(paths: RuntimePaths, proc_net: Path = PROC_NET) -> tuple[bool, str]:
    """Return whether the server is healthy, and why (not)."""
    if paths.stopping_marker.exists():
        return True, "stopping, check skipped"
    state = ServerState.read(paths.state_file)
    if state is None:
        return False, "server not started yet"
    if not process_alive(state.pid):
        return False, f"server process {state.pid} is not running"
    if not state.ready:
        return False, "server is starting, world not loaded yet"
    port = state.direct_connection_port
    if port is not None:
        if port not in bound_ports(proc_net, "tcp", TCP_LISTEN):
            return False, f"server does not listen on TCP port {port}"
        if port not in bound_ports(proc_net, "udp", UDP_UNCONNECTED):
            return False, f"server does not listen on UDP port {port}"
    return True, "server is ready"


def main(env: Mapping[str, str] | None = None) -> int:
    """Print the result and exit 0 when healthy."""
    healthy, reason = check(RuntimePaths.from_env(os.environ if env is None else env))
    print(reason)
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
