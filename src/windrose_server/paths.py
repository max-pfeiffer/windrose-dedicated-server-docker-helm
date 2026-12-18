"""File system locations used by the supervisor and the health check."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_SERVER_DIR = Path("/srv/windrose")
# One user per container; files with secrets in it are created with mode 0600.
DEFAULT_RUNTIME_DIR = Path("/tmp")


@dataclass(frozen=True)
class ServerPaths:
    """Locations inside the server installation (``/srv/windrose`` in the image)."""

    server_dir: Path = DEFAULT_SERVER_DIR

    @property
    def executable(self) -> Path:
        """Return the native Linux server binary."""
        return (
            self.server_dir
            / "R5"
            / "Binaries"
            / "Linux"
            / "WindroseServer-Linux-Shipping"
        )

    @property
    def saved_dir(self) -> Path:
        """Return ``R5/Saved``: all persistent state, the volume mount point."""
        return self.server_dir / "R5" / "Saved"

    @property
    def logs_dir(self) -> Path:
        """Return the directory the server writes its log files to."""
        return self.saved_dir / "Logs"

    @property
    def server_description(self) -> Path:
        """Return ``ServerDescription.json`` on the volume.

        The image links ``R5/ServerDescription.json``, where the server reads and
        writes it, to this file. So the values the server fills in itself
        (``InviteCode``, ``WorldIslandId``, ``DeploymentId``) survive a new container.
        """
        return self.saved_dir / "ServerDescription.json"

    @property
    def persistent_server_id_file(self) -> Path:
        """Return the file holding the ``PersistentServerId`` (older volumes)."""
        return self.saved_dir / "persistent_server_id"

    @property
    def world_island_id_file(self) -> Path:
        """Return the file pinning the world the server loads."""
        return self.saved_dir / "world_island_id"

    @property
    def save_profile_dir(self) -> Path:
        """Return the RocksDB save profile of the dedicated server."""
        return self.saved_dir / "SaveProfiles" / "Default"

    @property
    def world_backups_dir(self) -> Path:
        """Return ``RocksDB_v2_Backups/Worlds``: the worlds the server loads.

        One folder per world, ``<id>/<id>_<game version>_Latest.zip``: at every start
        the server restores ``RocksDB_v2`` from these archives (``SaveWorkflow.md``).
        """
        return self.save_profile_dir / "RocksDB_v2_Backups" / "Worlds"

    @property
    def import_dir(self) -> Path:
        """Return the directory of a staged world import (``windrose-import``)."""
        return self.saved_dir / "Import"

    @property
    def backups_dir(self) -> Path:
        """Return the directory of the backups taken before an import."""
        return self.saved_dir / "Backups"


@dataclass(frozen=True)
class RuntimePaths:
    """Files shared at run time by the supervisor and the health check."""

    runtime_dir: Path = DEFAULT_RUNTIME_DIR

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> RuntimePaths:
        """Use ``WINDROSE_RUNTIME_DIR`` if set (tests)."""
        return cls(Path(env.get("WINDROSE_RUNTIME_DIR", "") or DEFAULT_RUNTIME_DIR))

    @property
    def state_file(self) -> Path:
        """Return the supervisor's state (PID, readiness, port) for health checks."""
        return self.runtime_dir / "windrose-server.json"

    @property
    def supervisor_pid_file(self) -> Path:
        """Return the supervisor's PID, for ``windrose-import --restart``."""
        return self.runtime_dir / "windrose-supervisor.pid"

    @property
    def stopping_marker(self) -> Path:
        """Return the marker that exists while a graceful shutdown runs."""
        return self.runtime_dir / "windrose-stopping"

    @property
    def sentry_dir(self) -> Path:
        """Return the crash reporter's database.

        The server writes it to ``R5/.sentry-native``, which the image links here: the
        server files are read-only.
        """
        return self.runtime_dir / "windrose-sentry-native"
