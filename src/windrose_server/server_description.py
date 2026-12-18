"""Write the server's ``ServerDescription.json`` from the configuration.

The file lives on the volume (``R5/Saved/ServerDescription.json``; the image links
``R5/ServerDescription.json`` to it). It is loaded if it exists, the configured
values are applied, and it is written back. Values the server fills in itself
(``InviteCode`` when none is configured, ``DeploymentId``) are kept that way.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from windrose_server.config import ConfigError, ServerConfig
from windrose_server.paths import ServerPaths

PERSISTENT = "ServerDescription_Persistent"

# A world backup, <id>_<game version>_<label>.zip: the label is "Latest" for the
# newest backup, which the server loads, and the creation time for older ones.
BACKUP_NAME = re.compile(
    r"(?P<id>[0-9A-Fa-f]{32})_(?P<version>\d+(?:\.\d+){1,3})_(?P<label>[^/\\]+)\.zip"
)
LATEST = "Latest"

# The server's own defaults (written by it on a first start without the file),
# except for CanLaunchMultipleServerInstances, which the container always disables.
DEFAULT_PERSISTENT: dict[str, Any] = {
    "PersistentServerId": "",
    "InviteCode": "",
    "IsPasswordProtected": False,
    "Password": "",
    "ServerName": "",
    "WorldIslandId": "",
    "MaxPlayerCount": 8,
    "UserSelectedRegion": "",
    "P2pProxyAddress": "127.0.0.1",
    "UseDirectConnection": False,
    "DirectConnectionServerAddress": "",
    "DirectConnectionServerPort": -1,
    "DirectConnectionProxyAddress": "0.0.0.0",
    "AutoLoadLatestBackupIfHasBroken": True,
    "CanLaunchMultipleServerInstances": False,
}

logger = logging.getLogger("windrose_server")


@dataclass(frozen=True)
class ServerDescription:
    """The written description, for logging and the health check."""

    data: dict[str, Any]

    @property
    def persistent(self) -> dict[str, Any]:
        """Return the ``ServerDescription_Persistent`` section."""
        return self.data[PERSISTENT]

    @property
    def direct_connection_port(self) -> int | None:
        """Return the port the server listens on, ``None`` in ICE/P2P mode."""
        if not self.persistent.get("UseDirectConnection"):
            return None
        return self.persistent.get("DirectConnectionServerPort")


def default_description() -> dict[str, Any]:
    """Return a new description with the server's defaults."""
    return {"Version": 1, PERSISTENT: dict(DEFAULT_PERSISTENT)}


def load_description(path: Path, now: datetime) -> dict[str, Any]:
    """Load the description from the volume, or start from the defaults.

    A damaged file (an interrupted write) is moved aside, so the server can start.
    The server ID survives in ``persistent_server_id``.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default_description()
    except OSError as error:
        raise ConfigError(f"cannot read {path}: {error.strerror}") from error
    if not text.strip():
        return default_description()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get(PERSISTENT), dict):
        broken = path.with_name(
            f"{path.name}.invalid-{now.astimezone(UTC):%Y%m%dT%H%M%SZ}"
        )
        path.replace(broken)
        logger.warning(
            "WARNING: %s is not a valid server description, moved it to %s",
            path,
            broken,
        )
        return default_description()
    # Keys added by newer server builds stay; missing ones get the defaults.
    data[PERSISTENT] = {**DEFAULT_PERSISTENT, **data[PERSISTENT]}
    return data


def read_id_file(path: Path) -> str | None:
    """Return the stripped content of an ID file; ``None`` if missing or empty.

    An empty file (an interrupted write) counts as missing.
    """
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None


def write_atomically(path: Path, text: str, mode: int = 0o644) -> None:
    """Write through a temporary file and rename it: never a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.unlink(missing_ok=True)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(text)
    temporary.replace(path)


def resolve_persistent_server_id(id_file: Path, current: str) -> str:
    """Return a stable ``PersistentServerId`` and persist it.

    The invite code resolves to the server through this ID, so it must be unique and
    never change. The game expects 32 upper-case hex characters. Order: the ID file
    (written by all image versions), the one in the description, a new one.
    """
    server_id = read_id_file(id_file) or current or uuid.uuid4().hex.upper()
    if read_id_file(id_file) != server_id:
        write_atomically(id_file, server_id)
    return server_id


def has_latest_backup(world_dir: Path) -> bool:
    """Return whether a world's backup folder holds the backup the server loads."""
    return any(
        (match := BACKUP_NAME.fullmatch(path.name))
        and match["id"].upper() == world_dir.name.upper()
        and match["label"] == LATEST
        for path in world_dir.glob("*.zip")
    )


def find_worlds(save_profile_dir: Path) -> list[str]:
    """Return the IDs of the worlds the server can load.

    At every start the server restores each world from its newest backup,
    ``RocksDB_v2_Backups/Worlds/<id>/<id>_<game version>_Latest.zip``: only worlds
    with that file count. The runtime database ``RocksDB_v2/<game version>/Worlds/<id>``
    does not, because the server ignores it without the backup and creates a new
    world (it is also left behind when the server deletes a world).

    Worlds of game versions up to 0.10.0.4, ``RocksDB/<game version>/Worlds/<id>``,
    count only while there are no current backups: the server migrates them only
    then.
    """
    worlds = {
        path.name
        for path in save_profile_dir.glob("RocksDB_v2_Backups/Worlds/*")
        if path.is_dir() and has_latest_backup(path)
    }
    if not worlds:
        worlds = {
            path.name
            for path in save_profile_dir.glob("RocksDB/*/Worlds/*")
            if path.is_dir()
        }
    return sorted(worlds)


def resolve_world_island_id(
    requested: str | None, id_file: Path, current: str, worlds: list[str]
) -> str | None:
    """Return the world the server should load; ``None`` lets the server create one.

    Order:

    1. ``WORLD_ISLAND_ID``: switches to another world, e.g. an imported save.
    2. The world pinned in the ID file at an earlier start.
    3. The world in the description, which the server writes when it creates one.
    4. The only world, if there is exactly one.

    The result is pinned in the ID file, so the server keeps loading the same world
    when more worlds are imported or the variable is removed.
    """
    available = f"Available worlds: {', '.join(worlds) or 'none'}"
    pinned = read_id_file(id_file)
    if requested:
        if requested not in worlds:
            raise ConfigError(
                f"WORLD_ISLAND_ID {requested} does not exist. {available}"
            )
        world: str | None = requested
    elif pinned:
        if pinned not in worlds:
            raise ConfigError(
                f"the pinned world {pinned} ({id_file}) does not exist anymore. "
                f"{available}. Set WORLD_ISLAND_ID to choose a world"
            )
        world = pinned
    elif current in worlds:
        world = current
    elif not worlds:
        return None
    elif len(worlds) == 1:
        world = worlds[0]
    else:
        raise ConfigError(
            f"there are several worlds and none is pinned. {available}. "
            "Set WORLD_ISLAND_ID to choose a world"
        )
    if pinned != world:
        write_atomically(id_file, world)
    return world


def apply_config(persistent: dict[str, Any], config: ServerConfig) -> None:
    """Set the configured values; unconfigured ones keep their current value."""
    settings: dict[str, Any] = {
        "InviteCode": config.invite_code,
        "ServerName": config.server_name,
        "MaxPlayerCount": config.max_player_count,
        "UserSelectedRegion": config.user_selected_region,
        "P2pProxyAddress": config.p2p_proxy_address,
        "UseDirectConnection": config.use_direct_connection,
        "DirectConnectionServerAddress": config.direct_connection_server_address,
        "DirectConnectionServerPort": config.direct_connection_server_port,
        "DirectConnectionProxyAddress": config.direct_connection_proxy_address,
        "AutoLoadLatestBackupIfHasBroken": config.auto_load_latest_backup_if_has_broken,
    }
    persistent.update(
        {key: value for key, value in settings.items() if value is not None}
    )
    # The password always comes from the environment: no password, no protection.
    persistent["IsPasswordProtected"] = bool(config.password)
    persistent["Password"] = config.password
    # One server per volume: the container never launches several instances.
    persistent["CanLaunchMultipleServerInstances"] = False


def configure(
    paths: ServerPaths, config: ServerConfig, now: datetime
) -> ServerDescription:
    """Write ``ServerDescription.json`` for the next server start and return it."""
    data = load_description(paths.server_description, now)
    persistent = data[PERSISTENT]
    apply_config(persistent, config)

    persistent["PersistentServerId"] = resolve_persistent_server_id(
        config.persistent_server_id_file or paths.persistent_server_id_file,
        persistent.get("PersistentServerId") or "",
    )
    world = resolve_world_island_id(
        config.world_island_id,
        config.world_island_id_file or paths.world_island_id_file,
        persistent.get("WorldIslandId") or "",
        find_worlds(paths.save_profile_dir),
    )
    # Empty: the server creates a new world and writes its ID back.
    persistent["WorldIslandId"] = world or ""

    if persistent["UseDirectConnection"] and not (
        isinstance(persistent["DirectConnectionServerPort"], int)
        and 1 <= persistent["DirectConnectionServerPort"] <= 65535
    ):
        raise ConfigError(
            "USE_DIRECT_CONNECTION is true: set DIRECT_CONNECTION_SERVER_PORT to "
            "the port the clients connect to"
        )

    # Mode 0600: the file holds the password.
    write_atomically(
        paths.server_description, json.dumps(data, indent="\t") + "\n", mode=0o600
    )
    return ServerDescription(data)
